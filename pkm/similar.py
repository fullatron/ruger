"""D4's LLM tie-break: is this the same job, worded differently? (§11)

Jaccard over stopworded tokens catches a restatement that reused the wording. It
cannot catch "Send Nila the KT doc" against "Share the handover sheet with Nila",
which share almost nothing after stopwording and are one errand. That gap was
recorded in the PRD with a real example, and this closes it.

Three properties this has to keep, in order:

  1. **It never blocks ingest.** A provider outage falls back to the lexical
     answer. Losing a meeting because a tie-break call timed out would be a far
     worse bug than the duplicate it was trying to prevent.
  2. **It is only asked when the answer might change something** — no lexical
     match, but overlap high enough to be plausible. Below the band, everything on
     the board would be a candidate and every extraction would cost N calls.
  3. **It merges only on a confident, unambiguous yes.** A wrong merge hides a
     real commitment inside another card; a wrong split leaves two cards, which you
     can see and fix.
"""

from __future__ import annotations

import sqlite3

from . import config, dedup, extract

PROMPT = extract.PROMPTS / "same_task.md"

# Measured, not guessed: on a real board the paraphrase pairs worth asking about
# scored 0.08 and 0.09, because two descriptions of one errand often share only the
# person's name after stopwording. A floor of 0.2 meant the judge was never
# consulted and the sweep reported "no duplicates" without having asked anything.
#
# This can be low because `resolve` asks ONE question with every candidate in it,
# not one per pair — so the floor only decides whether that single call happens at
# all, and 0.0 overlap still skips it.
AMBIGUOUS_FLOOR = 0.05

# More than this and the prompt turns into a haystack, which is where a judge
# starts guessing. Most recently raised first: an old promise is less likely to be
# what someone just repeated.
MAX_CANDIDATES = 12

SCHEMA = {
    "type": "object",
    "properties": {
        "same_as": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
        "confidence": {"type": "string", "enum": ["high", "low"]},
        "why": {"type": "string"},
    },
    "required": ["same_as", "confidence", "why"],
    "additionalProperties": False,
}


def enabled() -> bool:
    """Off with `PKM_FUZZY_DEDUP=0`, for a run that must cost nothing."""
    return str(config.env("PKM_FUZZY_DEDUP", "1")).strip().lower() not in (
        "0", "false", "no", "off")


def _lines(rows: list) -> str:
    out = []
    for row in rows:
        due = row["due_date"] or "no date"
        out.append(f"  id {int(row['id'])}: {row['task']}  ({row['status']}, {due})")
    return "\n".join(out)


def judge(task: str, owner: str, rows: list, *, ask=None) -> tuple[object | None, str]:
    """Which row is the same job as `task`? Returns (row, why) or (None, why).

    `ask` is injectable so the decision path can be exercised without a model.
    """
    if not rows:
        return None, "no candidates"

    shortlist = rows[:MAX_CANDIDATES]
    caller = ask or (lambda values: extract.ask_json(PROMPT, values, SCHEMA))

    try:
        answer = caller({
            "TASK": task,
            "OWNER": owner or "me",
            "CANDIDATES": _lines(shortlist),
        })
    except Exception as exc:                    # noqa: BLE001 — see property 1
        return None, f"judge unavailable: {exc}"

    if not isinstance(answer, dict):
        return None, "judge returned the wrong shape"
    if str(answer.get("confidence", "")).strip().lower() != "high":
        return None, f"low confidence: {answer.get('why') or 'no reason given'}"

    raw = answer.get("same_as")
    if raw is None:
        return None, str(answer.get("why") or "judged different")

    # The id has to be one we offered. A model naming a row that was not in the
    # shortlist is hallucinating, and merging into it would be unrecoverable.
    try:
        wanted = int(raw)
    except (TypeError, ValueError):
        return None, f"unusable id {raw!r}"

    for row in shortlist:
        if int(row["id"]) == wanted:
            return row, str(answer.get("why") or "judged the same")
    return None, f"id {wanted} was not among the candidates"


def resolve(candidate: dict, existing: list, *, ask=None) -> tuple[object | None, float, str]:
    """Lexical first, then the judge. Returns (row, score, how).

    `how` is 'lexical' | 'llm' | 'none', which is what the CLI reports so a merge
    is never a mystery.
    """
    match, score = dedup.find_match(candidate, existing)
    if match is not None:
        return match, score, "lexical"

    if not enabled() or score < AMBIGUOUS_FLOOR:
        return None, score, "none"

    match, _why = judge(candidate["task"], candidate.get("owner", ""),
                        rank(candidate, existing), ask=ask)
    return (match, score, "llm") if match is not None else (None, score, "none")


def rank(candidate: dict, existing: list) -> list:
    """Candidates most worth asking about, best first.

    **By overlap, then by recency** — and the order is the fix, not a detail (§25).
    Ranking by id alone meant `MAX_CANDIDATES` cut from the bottom by age: with 25
    open tasks the 13 oldest were never shown to the judge, so a task restated
    weeks after it was first promised — exactly the case this exists for — could
    not be recognised. Its wording is what makes a candidate plausible; how long it
    has been sitting there is only a tie-break.
    """
    return sorted(
        existing,
        key=lambda r: (dedup.jaccard(candidate.get("task_norm") or "", r["task_norm"]),
                       int(r["id"])),
        reverse=True,
    )


# --- sweeping a board that already has duplicates on it ----------------------


def open_rows(conn: sqlite3.Connection, include_done: bool = False) -> list:
    """Rows the sweep may consider. Open work only, unless asked otherwise.

    `include_done` exists for the §25 repair. A note extracted twice leaves pairs
    where one side has since been finished in Notion and the other is still open —
    and that open twin is the one that makes you do the work again, so it is worth
    finding even though the pair is half-closed.
    """
    clause = "" if include_done else " WHERE status IN ('todo', 'doing')"
    return conn.execute(
        f"SELECT * FROM commitments{clause} ORDER BY owner_norm, id"
    ).fetchall()


def pairs_for_review(conn: sqlite3.Connection, floor: float = 0.0) -> list[tuple]:
    """Open rows sharing an owner, ordered so the survivor comes first.

    The survivor is the row already pushed to Notion when only one is, else the
    older one: it carries the history, and keeping it means the Notion card people
    may already have opened is the one that stays.

    `floor` defaults to 0 because this only enumerates and scores — no model call
    happens here, so filtering early would just hide pairs from the judge.
    """
    rows = open_rows(conn)

    out = []
    for i, left in enumerate(rows):
        for right in rows[i + 1:]:
            if left["owner_norm"] != right["owner_norm"]:
                continue
            score = dedup.jaccard(left["task_norm"], right["task_norm"])
            if score < floor:
                continue
            keep, drop = _order(left, right)
            out.append((keep, drop, score))
    return out


def _order(left, right) -> tuple:
    # A finished row wins: the work happened, and keeping the open twin as the
    # survivor would put a card you have already done back on the board (§25).
    done_left, done_right = left["status"] == "done", right["status"] == "done"
    if done_left != done_right:
        return (left, right) if done_left else (right, left)

    pushed_left, pushed_right = bool(left["external_id"]), bool(right["external_id"])
    if pushed_left != pushed_right:
        return (left, right) if pushed_left else (right, left)
    # A wording a human edited is the one worth keeping.
    if bool(left["edited"]) != bool(right["edited"]):
        return (left, right) if left["edited"] else (right, left)
    return (left, right) if int(left["id"]) <= int(right["id"]) else (right, left)


def review(conn: sqlite3.Connection, *, ask=None, include_done: bool = False,
           same_note_only: bool = False) -> list[dict]:
    """Every pair the judge calls the same job. Reads only; changes nothing.

    One question per row, with every same-owner sibling as a candidate — not one
    per pair. On a board of n rows that is n calls rather than n², and it is why
    this can afford to consider pairs with no token overlap at all, which is where
    the real paraphrases turned out to be.
    """
    rows = open_rows(conn, include_done)
    claimed: set[int] = set()
    found: list[dict] = []

    for row in rows:
        row_id = int(row["id"])
        if row_id in claimed:
            continue
        # Siblings worth considering: the same owner anywhere, **or any row from
        # the same note** (§25). The owner filter alone hid a real pair scoring
        # 0.70, because one note's two extraction passes spelled the same person
        # `Raul` and `Rahul Balakavi`. Inside one note the shared transcript is
        # the context that makes a comparison meaningful.
        others = [r for r in rows
                  if (int(r["episode_id"]) == int(row["episode_id"])
                      if same_note_only
                      else (r["owner_norm"] == row["owner_norm"]
                            or int(r["episode_id"]) == int(row["episode_id"])))
                  and int(r["id"]) != row_id and int(r["id"]) not in claimed]
        if not others:
            continue

        candidate = {"task": row["task"], "task_norm": row["task_norm"],
                     "owner": row["owner"]}
        match, score = dedup.find_match(candidate, others)
        how, why = "lexical", "near-identical wording"

        # Two rows in one note quoting the same line of transcript are the same
        # promise extracted twice — the case a rewritten transcript creates, which
        # no amount of task-text comparison can see.
        if match is None:
            from . import sync as sync_mod

            quoted = sorted(
                ((sync_mod.evidence_score(row["quote"], r["quote"]), r)
                 for r in others if int(r["episode_id"]) == int(row["episode_id"])),
                key=lambda pair: (pair[0], int(pair[1]["id"])), reverse=True)
            if quoted and quoted[0][0] >= sync_mod.QUOTE_MATCH:
                match, score = quoted[0][1], quoted[0][0]
                how, why = "quote", "the same line of the transcript"

        if match is None:
            match, why = judge(row["task"], row["owner"],
                               rank(candidate, others), ask=ask)
            how = "llm"
            if match is not None:
                score = dedup.jaccard(row["task_norm"], match["task_norm"])

        if match is None:
            continue

        keep, drop = _order(row, match)
        claimed.update({int(keep["id"]), int(drop["id"])})
        found.append({"keep": keep, "drop": drop, "score": score,
                      "how": how, "why": why,
                      # Reported so a merge across two different owners is never
                      # silent: folding somebody else's promise into yours would
                      # hide a dependency (§23) inside your own work.
                      "same_note": int(keep["episode_id"]) == int(drop["episode_id"]),
                      "owner_differs": keep["owner_norm"] != drop["owner_norm"]})
    return found
