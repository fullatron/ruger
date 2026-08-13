"""Step 1 proof: drop 5 files, run twice, second run adds zero rows.

    .venv/bin/python scratch/test_ingest.py

Uses a temp inbox and an in-memory DB — touches neither ~/.pkm nor your real
board.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pkm import db, episodes  # noqa: E402
from pkm.connectors import inbox  # noqa: E402

FIXTURES = {
    # 1. Full frontmatter, the documented shape.
    "weekly-maya.md": """---
title: Weekly with Maya
date: 2026-08-03
participants: [Alex, Maya]
id: fixture-weekly-maya
---

Alex: I'll audit all the team LinkedIn profiles by Friday.
Maya: Great. I'll send you the Beacon login today.
""",
    # 2. Granola paste with no frontmatter: date on its own line, title in the
    #    filename (with a leading "# " that survived the paste).
    "# Northwind GTM strategy with founder.md": """
Sat, 01 Aug 26

### Next Steps

- **Audit all team LinkedIn profiles and align messaging by vertical**Target: 3-4 days.
- **Connect with Iris and Maya for Lisbon office logistics**Intro email already sent.
""",
    # 3. Title from an H1, ISO datetime in frontmatter.
    "standup.md": """---
date: 2026-08-04T09:30:00
---

# Monday standup

Theo: I'm going to take over the Sendline inbox warmup this week.
""",
    # 4. Participants as a comma string, not a list.
    "vendor-call.md": """---
title: Vendor call — Sendline
date: 2026-08-04
attendees: Alex, Nina
---

Nina: Let me get you the enterprise pricing sheet by Wednesday.
""",
    # 5. No date anywhere — must fall back to mtime, not crash.
    "undated-note.md": """# Coffee with Omar

Omar said he'd make the intro to two design agencies next week.
""",
}


def write_fixtures(root: Path) -> None:
    for name, body in FIXTURES.items():
        (root / name).write_text(body, encoding="utf-8")


def counts(conn) -> dict:
    return {
        table: conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
        for table in ("events", "episodes", "episode_events", "commitments")
    }


def check(label: str, actual, expected) -> None:
    ok = actual == expected
    print(f"  {'PASS' if ok else 'FAIL'}  {label}: {actual!r}" + ("" if ok else f" != {expected!r}"))
    if not ok:
        raise SystemExit(1)


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        write_fixtures(root)
        conn = db.connect(":memory:")

        print(f"inbox: {root}  ({len(FIXTURES)} files)\n")

        print("parse:")
        records, problems = inbox.scan(root)
        check("files parsed", len(records), 5)
        check("problems", problems, [])
        for r in sorted(records, key=lambda r: r["occurred_at"]):
            print(
                f"        {r['occurred_at']}  ({r['date_source']:>18})  "
                f"{r['title'][:44]:<44}  participants={r['participants']}"
            )

        by_title = {r["title"]: r for r in records}
        check(
            "title from filename, '# ' stripped",
            "Northwind GTM strategy with founder" in by_title,
            True,
        )
        check("date parsed from body line", by_title["Northwind GTM strategy with founder"]["occurred_at"], "2026-08-01")
        check("title from H1", by_title["Monday standup"]["occurred_at"], "2026-08-04")
        check("participants from comma string", by_title["Vendor call — Sendline"]["participants"], ["Alex", "Nina"])
        check("undated falls back to mtime", by_title["Coffee with Omar"]["date_source"], "mtime")
        check("frontmatter id wins over path", by_title["Weekly with Maya"]["external_id"], "fixture-weekly-maya")

        print("\n§24 — when it was captured, and where it came from:")
        # A file somebody dropped in the inbox is exactly that, and its bare date
        # is not turned into a clock time.
        check("a plain file has no capture time",
              by_title["Monday standup"]["captured_at"], None)
        check("and its route is what the file proves, nothing more",
              by_title["Monday standup"]["via"], "inbox")

        (root / "timed.md").write_text(
            "---\ntitle: Timed call\ndate: 2026-08-05\n"
            "captured_at: 2026-08-05T16:36:12+05:30\n"
            "ended_at: 2026-08-05T17:11:04+05:30\nvia: wispr\n---\n\nAlex: I'll send it.\n",
            encoding="utf-8")
        (root / "2026-08-06-capture-20260806-091503-123456.md").write_text(
            "---\ntitle: \"Capture · book the banner\"\ndate: 2026-08-06\n"
            "kind: capture\nid: capture-20260806-091503-123456\n---\n\nbook the banner\n",
            encoding="utf-8")
        again = {r["title"]: r for r in inbox.scan(root)[0]}
        check("frontmatter gives the instant",
              again["Timed call"]["captured_at"], "2026-08-05T16:36:12+05:30")
        check("and the span", again["Timed call"]["ended_at"],
              "2026-08-05T17:11:04+05:30")
        check("and the route", again["Timed call"]["via"], "wispr")
        # The older captures have no `captured_at:` and never will. Their id is
        # the only record of when they happened, and it is exact.
        stamp = again["Capture · book the banner"]["captured_at"]
        check("a capture with no field recovers its time from its id",
              (stamp or "")[:19], "2026-08-06T09:15:03")
        check("and claims no device, because its id does not prove one",
              again["Capture · book the banner"]["via"], "capture")

        stored = db.connect(":memory:")
        episodes.ingest_inbox(stored, root)
        row = stored.execute(
            "SELECT captured_at, ended_at, via, started_at FROM episodes "
            "WHERE title = 'Timed call'").fetchone()
        check("it reaches the episode", row["captured_at"],
              "2026-08-05T16:36:12+05:30")
        check("with its end", row["ended_at"], "2026-08-05T17:11:04+05:30")
        check("and its route", row["via"], "wispr")
        # `started_at` stays a calendar date: relative due dates resolve against
        # it, so widening it would change how "by Friday" is read.
        check("the date column is untouched", row["started_at"], "2026-08-05")

        print("\n  provenance is refreshed even when the note's body did not change:")
        # The trap: `upsert_episode` only rewrites on a changed content hash, so a
        # note that has *gained* a captured_at while its body stayed identical
        # would silently keep nothing — which is how this data went missing.
        (root / "timed.md").write_text(
            "---\ntitle: Timed call\ndate: 2026-08-05\n"
            "captured_at: 2026-08-05T18:00:00+05:30\nvia: board\n---\n"
            "\nAlex: I'll send it.\n", encoding="utf-8")
        episodes.ingest_inbox(stored, root)
        row = stored.execute(
            "SELECT captured_at, via FROM episodes WHERE title = 'Timed call'").fetchone()
        check("the new time was picked up", row["captured_at"],
              "2026-08-05T18:00:00+05:30")
        check("and the new route", row["via"], "board")
        stored.close()
        (root / "timed.md").unlink()
        (root / "2026-08-06-capture-20260806-091503-123456.md").unlink()

        print("\nrun 1 (cold):")
        first = episodes.ingest_inbox(conn, root)
        after_first = counts(conn)
        check("events_new", first["events_new"], 5)
        check("episodes_new", first["episodes_new"], 5)
        check("row counts", after_first, {"events": 5, "episodes": 5, "episode_events": 5, "commitments": 0})
        check("all episodes await extraction", len(db.episodes_needing_extraction(conn)), 5)

        print("\nrun 2 (same files, unchanged):")
        second = episodes.ingest_inbox(conn, root)
        after_second = counts(conn)
        check("events_new", second["events_new"], 0)
        check("events_updated", second["events_updated"], 0)
        check("episodes_new", second["episodes_new"], 0)
        check("episodes_changed", second["episodes_changed"], 0)
        check("row counts unchanged", after_second, after_first)

        print("\nrun 3 (one file edited):")
        (root / "standup.md").write_text(
            FIXTURES["standup.md"] + "\nAlex: I'll write the Reddit seeding plan tomorrow.\n",
            encoding="utf-8",
        )
        third = episodes.ingest_inbox(conn, root)
        check("events_new", third["events_new"], 0)
        check("events_updated", third["events_updated"], 1)
        check("row counts still 5/5", counts(conn) | {"commitments": 0}, after_first)

        # Pretend the edited episode had already been extracted, so we can prove
        # a content change is what re-queues it.
        for ep in conn.execute("SELECT id FROM episodes").fetchall():
            db.mark_extracted(conn, ep["id"], "fixture")
        check("nothing queued once all extracted", len(db.episodes_needing_extraction(conn)), 0)
        (root / "standup.md").write_text(
            FIXTURES["standup.md"] + "\nMaya: I'll review it Thursday.\n", encoding="utf-8"
        )
        episodes.ingest_inbox(conn, root)
        queued = db.episodes_needing_extraction(conn)
        check("edited episode re-queued", [q["title"] for q in queued], ["Monday standup"])

        print("\nconcurrent writers do not lose writes:")
        # Found by the stress harness: a plain `BEGIN` is deferred, so a
        # connection that reads then writes must upgrade its lock, and SQLite
        # refuses to wait for that — nine of twelve writes were lost to
        # "database is locked". `transaction()` uses BEGIN IMMEDIATE now.
        import threading
        from contextlib import closing as _closing

        dbfile = root / "concurrent.db"
        with _closing(db.connect(dbfile)):
            pass
        errors: list[str] = []

        def writer(n: int) -> None:
            try:
                with _closing(db.connect(dbfile)) as c:
                    with db.transaction(c):
                        db.log_event(c, "captured", f"note {n}")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        check("no writer failed", errors, [])
        with _closing(db.connect(dbfile)) as c:
            check("all twelve writes landed",
                  c.execute("SELECT COUNT(*) AS n FROM sync_events").fetchone()["n"], 12)

        print("\nOK — 5 files in, 5 events, 5 episodes, zero duplicates on re-run.")


if __name__ == "__main__":
    main()
