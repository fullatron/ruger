"""Tag commitments that are already on the board (§21).

`pkm tag`. Extraction tags new work as it arrives; this is for the rows that were
extracted before tags existed, and for anything the model left untagged that you
want it to look at again.

Three things make this cheap and safe:

- **One call carries many tasks.** Tagging a board one row at a time would be
  one request per task, which is what makes people not run it. Same reasoning as
  `similar.py` sending every duplicate candidate in a single call.
- **There is no quote to check, so it is fenced instead.** Exactly the position
  `instruct.py` is in: the model may only return ids it was offered, only the
  three axes may move, and every value goes through `tags.normalise`. An id it
  invented is discarded rather than looked up.
- **It never re-decides a row.** `tagged_at` records that something looked, so a
  task the model deliberately left untagged is not re-asked on the next run.
  Without that, every backfill would spend calls to produce the same nothing.

The output does not reach Notion by itself. Push creates and does not overwrite
(§12, D21), and these cards already exist — so `notion.send_tags` PATCHes just
the three tag properties. Sending the whole card would revert anything renamed
in Notion, which is the cost `--resend` carries and is far too high for a tag.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from . import config, db, extract, tags

PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "tag_tasks.md"

# How many tasks go in one call. Small enough that a weak model does not lose
# track of which id it is on, large enough that a board is one or two calls.
# Measured concern rather than a limit: MiniMax reasoned for 1300 tokens on a
# single note, so a 60-task prompt is where a small model starts renumbering.
BATCH = 25

TAG_SCHEMA = {
    "type": "object",
    "properties": {
        "tags": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "area": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                    "type": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                    "priority": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                },
                "required": ["id"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["tags"],
    "additionalProperties": False,
}


class TagError(Exception):
    pass


def render_tasks(rows) -> str:
    """The task list as the model sees it.

    The meeting title goes on the line because it is often the only thing that
    says which account a task belongs to, and `area` depends on that: "Send a doc
    today" is unreadable alone and obviously work under a client meeting.
    """
    lines = []
    for row in rows:
        meeting = str(row["meeting"] or "").strip()
        kind = str(row["kind"] or "meeting").strip()
        where = f" · {'dictated note' if kind == 'capture' else meeting}" if meeting or kind else ""
        lines.append(f"{row['id']}. {row['task']}{where}")
    return "\n".join(lines)


def validate(raw: dict, offered: dict) -> tuple[list[dict], list[str]]:
    """Check a response against the ids that were actually sent.

    Returns (changes, refusals). A change carries only axes that resolved to a
    real value or to None, and only for a task in `offered` — an id the model
    invented has nothing to write to, and looking it up anyway is how a tag lands
    on someone else's task.
    """
    items = raw.get("tags")
    if not isinstance(items, list):
        return [], ["response had no tags array"]

    vocab = tags.load()
    changes: list[dict] = []
    refused: list[str] = []
    seen: set[int] = set()

    for item in items:
        if not isinstance(item, dict):
            refused.append("not an object")
            continue
        try:
            task_id = int(item.get("id"))
        except (TypeError, ValueError):
            refused.append(f"unusable id {item.get('id')!r}")
            continue
        if task_id not in offered:
            refused.append(f"id {task_id} was not offered")
            continue
        if task_id in seen:
            refused.append(f"id {task_id} answered twice")
            continue
        seen.add(task_id)

        values = {axis: tags.normalise(axis, item.get(axis), vocab)
                  for axis in tags.AXES if axis in item}
        # Nothing survived the vocabulary. Still a decision — the row is stamped
        # so it is not asked about again — but say so, because a model answering
        # with invented values on every row is a prompt problem worth seeing.
        bad = [f"{axis}={item[axis]!r}" for axis in tags.AXES
               if axis in item and item[axis] and values.get(axis) is None]
        if bad:
            refused.append(f"id {task_id}: not in the vocabulary: " + ", ".join(bad))

        changes.append({"id": task_id, "task": offered[task_id],
                        **{axis: values.get(axis) for axis in tags.AXES}})

    return changes, refused


def ask(rows, *, provider=None) -> dict:
    """One model call for one batch. Returns the parsed object."""
    from .providers import ProviderError, get_provider

    system, user_template = extract.load_prompt(PROMPT_PATH)
    body = extract.fill(user_template, {"COUNT": len(rows), "TASKS": render_tasks(rows)})
    system = extract.fill(system, {"TAG_VOCAB": tags.for_prompt()})

    try:
        parsed, _usage = (provider or get_provider()).complete_json(
            system, body, TAG_SCHEMA)
    except ProviderError as exc:
        raise TagError(str(exc)) from exc
    if not isinstance(parsed, dict):
        raise TagError("the model did not return an object")
    return parsed


def run(conn: sqlite3.Connection, *, dry_run: bool = False, limit: int | None = None,
        only: set[int] | None = None, include_done: bool = False,
        ask_fn=None, push: bool = True, retag: bool = False,
        axes: set[str] | None = None) -> dict:
    """Tag every commitment nothing has decided tags for yet.

    `only` re-tags specific ids even when they already carry a stamp, which is the
    escape hatch for a vocabulary that changed underneath existing rows.

    `retag` is that escape hatch for the whole board, and adding an AXIS is what
    needs it (§26): every row already carries a `tagged_at`, so the ordinary run
    would report "every task already has tags decided" and leave the new axis empty
    on every card.

    `axes` narrows what is WRITTEN — not what is asked, since the model reads the
    task once and answering four axes costs no more than one. Filling in a newly
    added axis across a board that is already tagged is the case it exists for: a
    blanket re-tag would also re-decide `area` and `type` on every row, including
    the ones a person set by hand, and quietly overwrite them. `set_tags` only
    writes the keys it is given, so this stays surgical.
    """
    if retag:
        rows = _all_rows(conn, include_done)
    elif only:
        rows = [r for r in _all_rows(conn, include_done) if int(r["id"]) in only]
    else:
        rows = db.commitments_needing_tags(conn, include_done=include_done)
    if limit:
        rows = rows[:limit]

    stats = {"considered": len(rows), "tagged": 0, "untagged": 0, "batches": 0,
             "changes": [], "refused": [], "pushed": 0, "push_error": None,
             "error": None}
    if not rows:
        return stats

    asker = ask_fn or (lambda batch: ask(batch))

    for start in range(0, len(rows), BATCH):
        batch = rows[start:start + BATCH]
        offered = {int(r["id"]): r["task"] for r in batch}
        stats["batches"] += 1
        try:
            parsed = asker(batch)
        except TagError as exc:
            # Report and stop. Whatever earlier batches wrote is already
            # committed and correct: a provider dying halfway is a reason to
            # leave the rest untagged, not to undo good work.
            stats["error"] = str(exc)
            break

        changes, refused = validate(parsed, offered)
        stats["refused"].extend(refused)

        answered = {c["id"] for c in changes}
        for row in batch:
            if int(row["id"]) not in answered:
                # The model returned nothing for it, which the prompt allows and
                # means "no tag fits". Stamped anyway, or every run re-asks.
                changes.append({"id": int(row["id"]), "task": row["task"],
                                **{axis: None for axis in tags.AXES}})

        writing = tuple(a for a in tags.AXES if not axes or a in axes)
        for change in changes:
            got = {axis: change[axis] for axis in writing}
            if any(got.values()):
                stats["tagged"] += 1
            else:
                stats["untagged"] += 1
            # Only what is actually being written, so a `--axis` run does not
            # print `area` and `type` values it is going to leave alone.
            stats["changes"].append({"id": change["id"], "task": change["task"], **got})
            if dry_run:
                continue
            with db.transaction(conn):
                _stamp(conn, change["id"], got)

    if not dry_run and push and stats["changes"]:
        from .connectors import notion

        try:
            stats["pushed"] = notion.send_tags(
                conn, {c["id"] for c in stats["changes"]})
        except Exception as exc:  # noqa: BLE001
            # Same rule as capture: the tags are on the local board and the next
            # run carries them. A Notion outage must not lose the work.
            stats["push_error"] = str(exc)

    return stats


def _stamp(conn: sqlite3.Connection, commitment_id: int, values: dict) -> None:
    """Write the axes and the stamp, even when every axis is None.

    `set_tags` returns early on an empty dict, and an all-None answer has to
    leave a stamp or the row is re-asked forever — so the axes are always sent.
    """
    db.set_tags(conn, commitment_id, values, mark_edited=False)
    conn.execute("UPDATE commitments SET tagged_at = ? WHERE id = ?",
                 (db.now(), commitment_id))


def _all_rows(conn: sqlite3.Connection, include_done: bool) -> list[sqlite3.Row]:
    clause = "" if include_done else " WHERE c.status != 'done'"
    return conn.execute(
        f"""SELECT c.id, c.task, c.area, c.type, c.priority, c.project,
                   e.title AS meeting, e.kind
              FROM commitments c JOIN episodes e ON e.id = c.episode_id{clause}
          ORDER BY c.id"""
    ).fetchall()


def summarise(stats: dict) -> str:
    if stats.get("error"):
        return f"stopped: {stats['error']}"
    if not stats["considered"]:
        return "every task already has tags decided"
    return (f"{stats['tagged']} tagged, {stats['untagged']} left untagged, "
            f"{stats['batches']} model call(s)")
