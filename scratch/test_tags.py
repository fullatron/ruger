"""Tags: a closed vocabulary, a fenced backfill, and no tag reaching the store raw.

    .venv/bin/python scratch/test_tags.py

No model and no network. Canned tag responses go through the real validator, the
real store and the real filter. Temp dirs and temp SQLite throughout.

What is actually being protected here:

  - a value outside the vocabulary becomes None, and is never repaired to the
    nearest option;
  - a bad tag never costs the commitment it came with;
  - the backfill can only tag ids it offered, so an invented id cannot land a tag
    on somebody else's task;
  - a row the model deliberately left untagged is stamped, so it is not re-asked
    on every run and the command stays free to re-run;
  - an unrelated patch does not clear a tag, the same trap `due_date` fell into;
  - `tag_counts` refuses an axis name it does not recognise, because that name
    reaches a query.
"""

from __future__ import annotations

import os
import sys
import tempfile
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp())
os.environ.update(PKM_DB=str(TMP / "t.db"), PKM_INBOX=str(TMP / "inbox"),
                  PKM_TRASH=str(TMP / "trash"), PKM_ENV_FILE=str(TMP / ".env"),
                  PKM_ME="Alex")
for _k in ("PKM_PROVIDER", "PKM_MODEL", "PKM_API_KEY", "PKM_BASE_URL"):
    os.environ.pop(_k, None)

sys.path.insert(0, str(ROOT))

from pkm import config, db, extract, tagger, tags  # noqa: E402

config.ENV_FILE = TMP / ".env"
config.reload()

PASSES = {"n": 0}


def check(label, actual, expected):
    ok = actual == expected
    PASSES["n"] += 1
    print(f"  {'PASS' if ok else 'FAIL'}  {label}: {actual!r}"
          + ("" if ok else f"  != {expected!r}"))
    if not ok:
        PASSES["failed"] = True


TRANSCRIPT = ("I'll write the P0 pricing blogs this week. Also sell saatvik "
              "green energy stock, and add Saransh to the GitHub team.")


def episode():
    return {"title": "Planning", "started_at": "2026-08-09", "kind": "meeting",
            "transcript": TRANSCRIPT, "participants": []}


_SEEDS = {"n": 0}


def seed(conn):
    """One episode and three commitments, none of them tagged.

    A fresh `external_id` each call: the database file outlives each `connect()`
    here, so reusing one trips the UNIQUE that stops a meeting being ingested
    twice — which is the constraint working, not a test fixture problem.
    """
    _SEEDS["n"] += 1
    marker = f"e{_SEEDS['n']}"
    with db.transaction(conn):
        conn.execute(
            """INSERT INTO episodes (source, external_id, kind, title, started_at,
                                     transcript, content_hash)
               VALUES ('meeting',?,'meeting','Planning','2026-08-09',?,?)""",
            (marker, TRANSCRIPT, f"h{_SEEDS['n']}"))
        episode_id = conn.execute(
            "SELECT id FROM episodes WHERE external_id = ?", (marker,)).fetchone()["id"]
        ids = []
        for task, quote in (
            ("Write the P0 pricing blogs", "I'll write the P0 pricing blogs this week."),
            ("Sell Saatvik Green Energy stock", "sell saatvik green energy stock"),
            ("Add Saransh to the GitHub team", "add Saransh to the GitHub team"),
        ):
            ids.append(db.insert_commitment(conn, dict(
                episode_id=episode_id, task=task, task_norm=task.lower(),
                direction="mine", owner="me", owner_norm="me", quote=quote,
                occurred_at="2026-08-09")))
    return ids


def main():
    print("Tags\n")

    print("the vocabulary is a closed list:")
    vocab = tags.load()
    check("area", list(vocab["area"]), ["personal", "work"])
    check("type", list(vocab["type"]), ["content", "research", "ops", "positioning"])
    check("priority", list(vocab["priority"]), ["P0", "P1", "P2"])
    check("the file parses without falling back", tags.problems(), [])

    print("\ncase and packaging are repaired, meaning is never guessed:")
    check("Work -> work", tags.normalise("area", "Work"), "work")
    check("`p0` -> P0", tags.normalise("priority", "p0"), "P0")
    check("quotes stripped", tags.normalise("area", '"work"'), "work")
    check("a near miss is NOT repaired",
          tags.normalise("type", "positioning-strategy"), None)
    check("an invented value is dropped", tags.normalise("type", "errands"), None)
    check("so is a plausible synonym", tags.normalise("area", "professional"), None)
    check("'none' is not a value", tags.normalise("area", "none"), None)
    check("nor is empty", tags.normalise("area", "   "), None)
    check("None stays None", tags.normalise("priority", None), None)

    print("\na custom vocabulary file is honoured:")
    custom = TMP / "tags.md"
    custom.write_text("## area\n\n| `home` | x |\n| `office` | x |\n", encoding="utf-8")
    mine = tags.load(path=custom)
    check("its own area values", list(mine["area"]), ["home", "office"])
    check("a value from the built-in list is now invalid",
          tags.normalise("area", "work", mine), None)
    check("an axis the file omits falls back rather than emptying",
          list(mine["priority"]), ["P0", "P1", "P2"])
    check("and that fallback is reported",
          any("type" in p for p in tags.problems(path=custom)), True)

    print("\n§26 — the project axis, and why its fallback is EMPTY:")
    check("it is a fourth axis", list(tags.AXES),
          ["area", "type", "priority", "project"])
    check("the file supplies real projects", len(vocab["project"]) > 3, True)
    check("a listed one normalises", tags.normalise("project", "LinkedIn"), "linkedin")
    # The §21 rule, which matters more here than anywhere: a project list is the
    # one vocabulary a human edits often, so a near miss must not snap to a value.
    check("a near miss is not repaired",
          tags.normalise("project", "linkedin-posts"), None)
    check("nor is something plausible but unlisted",
          tags.normalise("project", "website"), None)

    # No built-in list of somebody's projects can be right, so a file with no
    # `## project` section switches the axis OFF rather than tagging every card.
    empty = TMP / "no-project.md"
    empty.write_text("## area\n\n| `work` | x |\n", encoding="utf-8")
    off = tags.load(path=empty)
    check("no section means no vocabulary", list(off["project"]), [])
    check("so every value is refused",
          tags.normalise("project", "linkedin", off), None)
    check("and the axis is left out of the prompt entirely, not left blank",
          "`project`" in tags.for_prompt(off), False)
    check("which `doctor` says out loud",
          any("project" in p and "nothing is tagged" in p
              for p in tags.problems(path=empty)), True)

    print("\n  EVERY axis must be writable, or a backfill lies about its work:")
    # The bug this pins, and it cost a whole backfill: `project` was added to the
    # column list, the vocabulary, the prompt and the Notion schema — but not to
    # `EDITABLE_FIELDS`. So `update_commitment` dropped every value **while still
    # stamping `tagged_at`**: the run reported "35 tagged", pushed 35 empty selects
    # to Notion, and marked every row decided so it would never be asked again.
    # Three layers of silence over one missing string.
    for axis in tags.AXES:
        check(f"{axis} is writable", axis in db.EDITABLE_FIELDS, True)

    print("\nextraction: a bad tag costs the tag, never the commitment:")
    kept, dropped = extract.validate({"commitments": [
        {"task": "Write the P0 pricing blogs", "direction": "mine", "owner": "me",
         "due_date": None, "quote": "I'll write the P0 pricing blogs this week.",
         "speaker": None, "area": "Work", "type": "content", "priority": "p0"},
        {"task": "Sell Saatvik Green Energy stock", "direction": "mine", "owner": "me",
         "due_date": None, "quote": "sell saatvik green energy stock", "speaker": None,
         "area": "personal", "type": "errands", "priority": "URGENT"},
        {"task": "Add Saransh to the GitHub team", "direction": "mine", "owner": "me",
         "due_date": None, "quote": "add Saransh to the GitHub team", "speaker": None},
    ]}, episode())
    check("all three commitments survived", len(kept), 3)
    check("nothing was dropped over a tag", dropped, [])
    check("normalised on the way in", [kept[0]["area"], kept[0]["priority"]],
          ["work", "P0"])
    check("the invented type became None", kept[1]["type"], None)
    check("so did the invented priority", kept[1]["priority"], None)
    check("but its good tag survived", kept[1]["area"], "personal")
    check("an omitted tag reads as untagged",
          [kept[2]["area"], kept[2]["type"], kept[2]["priority"]], [None, None, None])

    print("\nthe prompts show the model the same list the validator accepts:")
    for name, path in (("meeting", extract.PROMPT_PATH),
                       ("capture", extract.CAPTURE_PROMPT_PATH),
                       ("backfill", tagger.PROMPT_PATH)):
        system, _user = extract.load_prompt(path)
        rendered = extract.fill(system, {"TAG_VOCAB": tags.for_prompt()})
        check(f"{name} prompt renders the vocabulary",
              "`personal` | `work`" in rendered, True)
        check(f"{name} prompt leaves no placeholder",
              "{{TAG_VOCAB}}" in rendered, False)

    print("\nthe store never takes a tag on trust:")
    with closing(db.connect()) as conn:
        ids = seed(conn)
        episode_id = db.get_commitment(conn, ids[0])["episode_id"]
        with db.transaction(conn):
            cid = db.insert_commitment(conn, dict(
                episode_id=episode_id, task="Tagged at insert", task_norm="tagged",
                direction="mine", owner="me", owner_norm="me",
                quote="add Saransh to the GitHub team", occurred_at="2026-08-09",
                area="WORK", type="nonsense", priority="p0"))
        row = db.get_commitment(conn, cid)
        check("insert normalises", row["area"], "work")
        check("insert drops nonsense", row["type"], None)
        check("insert normalises priority", row["priority"], "P0")
        check("and stamps that something decided", bool(row["tagged_at"]), True)

        with db.transaction(conn):
            plain = db.insert_commitment(conn, dict(
                episode_id=episode_id, task="No tags", task_norm="no tags",
                direction="mine", owner="me", owner_norm="me",
                quote="sell saatvik green energy stock", occurred_at="2026-08-09"))
        pending = {r["id"] for r in db.commitments_needing_tags(conn)}
        check("an untagged insert is asked about", plain in pending, True)
        check("a tagged one is not", cid in pending, False)

        print("\n  and an unrelated patch does not clear one:")
        with db.transaction(conn):
            db.update_commitment(conn, cid, {"task": "Tagged at insert, renamed"})
        row = db.get_commitment(conn, cid)
        check("area survives", row["area"], "work")
        check("priority survives", row["priority"], "P0")

        print("\n  an empty string clears an axis on purpose:")
        with db.transaction(conn):
            db.set_tags(conn, cid, {"area": ""})
        check("cleared", db.get_commitment(conn, cid)["area"], None)
        check("and the other axis is untouched",
              db.get_commitment(conn, cid)["priority"], "P0")

        print("\n  set_tags does not mark the row human-edited:")
        # A fresh row, because the rename above deliberately DID mark that one.
        # Machine-decided tags must not flag a row as human-touched, or
        # re-extraction would stop refreshing its wording for good.
        with db.transaction(conn):
            db.set_tags(conn, plain, {"area": "work"})
        check("edited stays 0, so refresh can still fix the wording",
              db.get_commitment(conn, plain)["edited"], 0)
        check("the tag still landed", db.get_commitment(conn, plain)["area"], "work")
        print("\n  but the board passing mark_edited=True does flag it:")
        with db.transaction(conn):
            db.set_tags(conn, plain, {"type": "ops"}, mark_edited=True)
        check("edited is 1 when a person decided",
              db.get_commitment(conn, plain)["edited"], 1)

    print("\nthe backfill can only tag what it offered:")
    with closing(db.connect()) as conn:
        ids = seed(conn)
        offered = {i: f"task {i}" for i in ids}
        changes, refused = tagger.validate({"tags": [
            {"id": ids[0], "area": "work", "type": "content", "priority": "P0"},
            {"id": 99999, "area": "work", "type": "ops", "priority": None},
            {"id": ids[1], "area": "personal", "type": "errands", "priority": None},
            {"id": ids[0], "area": "work", "type": "research", "priority": None},
            "not an object",
            {"id": "abc", "area": "work"},
        ]}, offered)
        check("only real ids changed", sorted(c["id"] for c in changes),
              sorted([ids[0], ids[1]]))
        check("the invented id was refused",
              any("99999" in r and "not offered" in r for r in refused), True)
        check("the repeat was refused",
              any("answered twice" in r for r in refused), True)
        check("the non-object was refused", any("not an object" in r for r in refused), True)
        check("the unusable id was refused", any("unusable id" in r for r in refused), True)
        check("a value outside the vocabulary is reported",
              any("not in the vocabulary" in r for r in refused), True)
        check("but its good axis still landed",
              next(c for c in changes if c["id"] == ids[1])["area"], "personal")
        check("and the bad one is None",
              next(c for c in changes if c["id"] == ids[1])["type"], None)

    print("\nthe backfill run, end to end against a canned model:")
    with closing(db.connect()) as conn:
        # Stamp whatever earlier blocks left pending, so this exercises the real
        # `commitments_needing_tags` path against a known-empty queue rather than
        # against however many rows happen to be lying around.
        tagger.run(conn, ask_fn=lambda batch: {"tags": []}, push=False)
        check("the queue starts empty", db.commitments_needing_tags(conn), [])
        ids = seed(conn)

        def answer(batch):
            out = []
            for row in batch:
                if "stock" in row["task"]:
                    out.append({"id": int(row["id"]), "area": "personal",
                                "type": None, "priority": None})
                elif "pricing" in row["task"]:
                    out.append({"id": int(row["id"]), "area": "work",
                                "type": "content", "priority": "P0"})
                # The GitHub row is answered with NOTHING, which the prompt allows.
            return {"tags": out}

        stats = tagger.run(conn, ask_fn=answer, push=False)
        check("all three considered", stats["considered"], 3)
        check("two tagged", stats["tagged"], 2)
        check("one left untagged", stats["untagged"], 1)
        check("one model call", stats["batches"], 1)

        rows = {r["id"]: r for r in (db.get_commitment(conn, i) for i in ids)}
        check("the personal one", rows[ids[1]]["area"], "personal")
        check("with no type", rows[ids[1]]["type"], None)
        check("the P0", [rows[ids[0]]["area"], rows[ids[0]]["type"],
                         rows[ids[0]]["priority"]], ["work", "content", "P0"])

        print("\n  the unanswered row is STAMPED, or every run re-asks it:")
        check("stamped", bool(rows[ids[2]]["tagged_at"]), True)
        check("still untagged", rows[ids[2]]["area"], None)
        check("nothing is left needing tags", db.commitments_needing_tags(conn), [])

        print("\n  so a second run is free:")
        calls = {"n": 0}

        def counted(batch):
            calls["n"] += 1
            return {"tags": []}

        again = tagger.run(conn, ask_fn=counted, push=False)
        check("nothing considered", again["considered"], 0)
        check("no model call spent", calls["n"], 0)

        print("\n  --only re-decides a row that was already stamped:")
        forced = tagger.run(conn, ask_fn=lambda b: {"tags": [
            {"id": int(b[0]["id"]), "area": "work", "type": "ops", "priority": None}]},
            only={ids[2]}, push=False)
        check("one considered", forced["considered"], 1)
        check("and rewritten", db.get_commitment(conn, ids[2])["type"], "ops")

        print("\n  a dry run writes nothing:")
        dry = tagger.run(conn, ask_fn=lambda b: {"tags": [
            {"id": int(b[0]["id"]), "area": "personal"}]},
            only={ids[2]}, dry_run=True, push=False)
        check("it reports the change", len(dry["changes"]), 1)
        check("and the row is unchanged",
              db.get_commitment(conn, ids[2])["area"], "work")

        print("\n  a provider failure stops, and keeps what already landed:")
        seed_more = seed(conn)

        def die(batch):
            raise tagger.TagError("the provider is down")

        broke = tagger.run(conn, ask_fn=die, push=False)
        check("reported", broke["error"], "the provider is down")
        check("nothing tagged in that run", broke["tagged"], 0)
        check("the earlier rows kept their tags",
              db.get_commitment(conn, ids[0])["priority"], "P0")
        check("and the new rows are still pending, so a retry picks them up",
              len(db.commitments_needing_tags(conn)) >= len(seed_more), True)

    print("\nbatching splits a big board:")
    with closing(db.connect()) as conn:
        with db.transaction(conn):
            conn.execute(
                """INSERT INTO episodes (source, external_id, kind, title,
                                         started_at, transcript, content_hash)
                   VALUES ('meeting','many','meeting','Many','2026-08-09',?,'h2')""",
                (TRANSCRIPT,))
            episode_id = conn.execute(
                "SELECT id FROM episodes WHERE external_id='many'").fetchone()["id"]
            for n in range(tagger.BATCH + 3):
                db.insert_commitment(conn, dict(
                    episode_id=episode_id, task=f"Task number {n}",
                    task_norm=f"task {n}", direction="mine", owner="me",
                    owner_norm="me", quote="add Saransh to the GitHub team",
                    occurred_at="2026-08-09"))
        sizes = []

        def record(batch):
            sizes.append(len(batch))
            return {"tags": [{"id": int(r["id"]), "area": "work"} for r in batch]}

        stats = tagger.run(conn, ask_fn=record, push=False)
        # Derived, not hardcoded: earlier blocks leave their own untagged rows
        # behind, and a fixed "two calls" would break the moment one is added.
        expected = -(-stats["considered"] // tagger.BATCH)
        check("split into whole batches", len(sizes), expected)
        check("more than one call was needed", expected > 1, True)
        check("none exceeds the batch size", max(sizes) <= tagger.BATCH, True)
        check("the first is a full batch", sizes[0], tagger.BATCH)
        check("nothing was dropped between them", sum(sizes), stats["considered"])

    print("\ncounts, and the axis name that reaches a query:")
    with closing(db.connect()) as conn:
        seed(conn)
        with db.transaction(conn):
            db.set_tags(conn, 1, {"area": "work"})
        check("counted", dict(db.tag_counts(conn, "area")).get("work", 0) >= 1, True)
        try:
            db.tag_counts(conn, "area) --")
            check("a bad axis is refused", False, True)
        except ValueError as exc:
            check("a bad axis is refused, not interpolated",
                  "not a tag axis" in str(exc), True)

    print("\nthe Notion column names are stable, because the board is built on them:")
    from pkm.connectors import notion
    check("Area", notion.TAG_PROPS["area"], "Area")
    check("Type", notion.TAG_PROPS["type"], "Type")
    check("Priority", notion.TAG_PROPS["priority"], "Priority")
    for prop in notion.TAG_PROPS.values():
        check(f"{prop} is in the schema push creates", prop in notion.SCHEMA, True)
        check(f"{prop} is a select, which Notion CAN create options for",
              "select" in notion.SCHEMA[prop], True)

    print("\ncontent_properties carries the tags, and clears rather than omits:")
    row = {"id": 1, "task": "T", "direction": "mine", "owner": "me", "due_date": None,
           "quote": "q", "speaker": None, "mention_count": 1, "meeting": "M",
           "meeting_date": "2026-08-09", "origin": "extracted",
           "area": "work", "type": "ops", "priority": None}
    props = notion.content_properties(row)
    check("area goes out", props["Area"]["select"], {"name": "work"})
    check("type goes out", props["Type"]["select"], {"name": "ops"})
    check("an unset axis sends null, so removing a tag reaches Notion",
          props["Priority"]["select"], None)

    print("\nfit drops a column the target database does not have:")
    thin = {"title": "Task", "properties": ["Task", "Status", "Ruger ID"]}
    fitted = notion.fit(props, thin)
    check("the tag columns are gone", [p for p in notion.TAG_PROPS.values()
                                       if p in fitted], [])
    check("the title survives", "Task" in fitted, True)
    check("so a board that predates tags gets cards, not a 400",
          "Ruger ID" in fitted, True)
    full = {"title": "Task", "properties": sorted(notion.SCHEMA)}
    check("and a board that has them keeps them",
          sorted(p for p in notion.TAG_PROPS.values() if p in notion.fit(props, full)),
          ["Area", "Priority", "Project", "Type"])
    check("an unknown profile sends everything, which is what --dry-run produces",
          "Area" in notion.fit(props, {"title": "Task", "properties": []}), True)

    if PASSES.get("failed"):
        print(f"\nFAILED — {PASSES['n']} assertions run")
        sys.exit(1)
    print(f"\nOK — {PASSES['n']} assertions. The vocabulary is closed, a bad tag "
          f"costs only the tag, and the backfill cannot touch what it was not shown.")


if __name__ == "__main__":
    main()
