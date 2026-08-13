"""Manual tasks, editing, deleting, and merge-refresh.

    .venv/bin/python scratch/test_tasks.py

The refresh cases are the important ones: re-extraction must not undo work
already done on the board.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp())
os.environ.update(PKM_DB=str(TMP / "t.db"), PKM_INBOX=str(TMP / "inbox"),
                  PKM_TRASH=str(TMP / "trash"), PKM_ENV_FILE=str(TMP / ".env"),
                  PKM_ME="Alex")
for _k in ("PKM_PROVIDER", "PKM_MODEL", "PKM_API_KEY", "PKM_BASE_URL"):
    os.environ.pop(_k, None)

sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scratch"))

from pkm import config, db, dedup, extract, notes, server, sync  # noqa: E402

config.ENV_FILE = TMP / ".env"
config.reload()

BASE = None

NOTE = """---
title: Weekly with Maya
date: 2026-08-03
id: t1
---

Alex: I'll audit all the team LinkedIn profiles by Friday.
Maya: I'll send you the Beacon login today.
Maya: I'll book the trade show banner next week.
"""

# Two extraction rounds. The second finds one more commitment and rewords one.
ROUND = {"n": 0}
ROUNDS = [
    [
        {"task": "Audit the team LinkedIn profiles", "direction": "mine", "owner": "me",
         "due_date": "2026-08-07",
         "quote": "I'll audit all the team LinkedIn profiles by Friday.", "speaker": "Alex"},
        {"task": "Send the Beacon login", "direction": "theirs", "owner": "Maya",
         "due_date": None,
         "quote": "I'll send you the Beacon login today.", "speaker": "Maya"},
    ],
    [
        # same first task, reworded and with a date
        {"task": "Audit all team LinkedIn profiles and align messaging", "direction": "mine",
         "owner": "me", "due_date": "2026-08-07",
         "quote": "I'll audit all the team LinkedIn profiles by Friday.", "speaker": "Alex"},
        {"task": "Send the Beacon login", "direction": "theirs", "owner": "Maya",
         "due_date": "2026-08-03",
         "quote": "I'll send you the Beacon login today.", "speaker": "Maya"},
        # newly found on the second pass
        {"task": "Book the trade show banner", "direction": "theirs", "owner": "Maya",
         "due_date": None,
         "quote": "I'll book the trade show banner next week.", "speaker": "Maya"},
    ],
]


def fake_extract(episode):
    items = ROUNDS[min(ROUND["n"], len(ROUNDS) - 1)]
    kept, dropped = extract.validate({"commitments": items}, episode)
    return {"kept": kept, "dropped": dropped,
            "usage": {"model": "fake", "structured": "fake",
                      "input_tokens": 1, "output_tokens": 1}}


def request(method, path, payload=None):
    body = json.dumps(payload).encode() if payload is not None else None
    headers = {} if method == "GET" else {"X-Ruger": "1"}
    if body:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            raw = res.read()
            return res.status, (json.loads(raw) if "json" in res.headers.get("Content-Type", "") else raw.decode())
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, raw.decode()


def check(label, actual, expected):
    ok = actual == expected
    print(f"  {'PASS' if ok else 'FAIL'}  {label}: {actual!r}" + ("" if ok else f" != {expected!r}"))
    if not ok:
        raise SystemExit(1)


def by_task(tasks, needle):
    return next((t for t in tasks if needle.lower() in t["task"].lower()), None)


def main() -> None:
    global BASE
    original = sync.reextract_episode

    def stubbed(conn, episode, **kw):
        kw.setdefault("extract_fn", fake_extract)
        return original(conn, episode, **kw)

    sync.reextract_episode = stubbed

    inbox = Path(os.environ["PKM_INBOX"])
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / "t1.md").write_text(NOTE, encoding="utf-8")
    with closing(db.connect()) as conn:
        sync.run_sync(conn, extract_fn=fake_extract, inbox_path=inbox)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    BASE = f"http://127.0.0.1:{httpd.server_address[1]}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    print(f"server on {BASE}\n")

    try:
        print("GET /api/notes/{id} — the source, its transcript and its tasks:")
        note_id = request("GET", "/api/notes")[1]["notes"][0]["id"]
        status, detail = request("GET", f"/api/notes/{note_id}")
        check("status", status, 200)
        check("transcript returned verbatim",
              "I'll book the trade show banner next week." in detail["note"]["transcript"], True)
        check("its tasks come with it", len(detail["tasks"]), 2)
        check("participants parsed to a list", isinstance(detail["note"]["participants"], list), True)
        status, _ = request("GET", "/api/notes/999999")
        check("unknown source -> 400", status, 400)

        print("\nPOST /api/tasks — adding one by hand:")
        status, body = request("POST", "/api/tasks", {
            "episode_id": note_id, "task": "Chase Iris about the office",
            "direction": "theirs", "owner": "Iris", "due_date": "2026-08-12"})
        check("status", status, 200)
        manual = body["task"]
        check("marked manual", manual["origin"], "manual")
        check("no quote, because nobody said it", manual["quote"], "")
        check("owner kept", manual["owner"], "Iris")
        check("shows on the board", len(request("GET", "/api/tasks")[1]["tasks"]), 3)

        print("\n  rejections:")
        check("empty task", request("POST", "/api/tasks",
              {"episode_id": note_id, "task": "  "})[0], 400)
        check("theirs with no owner", request("POST", "/api/tasks",
              {"episode_id": note_id, "task": "x", "direction": "theirs"})[0], 400)
        check("bad direction", request("POST", "/api/tasks",
              {"episode_id": note_id, "task": "x", "direction": "sideways"})[0], 400)
        check("unknown meeting", request("POST", "/api/tasks",
              {"episode_id": 999999, "task": "x"})[0], 400)
        check("no episode_id", request("POST", "/api/tasks", {"task": "x"})[0], 400)

        print("\nthe board cannot edit anything any more (§12):")
        tasks = request("GET", "/api/tasks")[1]["tasks"]
        audit = by_task(tasks, "audit")
        for field in ({"status": "doing"}, {"task": "Something else"},
                      {"due_date": "2026-08-20"}, {"owner": "Theo"}):
            check(f"PATCH {list(field)[0]} refused",
                  request("PATCH", f"/api/tasks/{audit['id']}", field)[0], 405)
        after = by_task(request("GET", "/api/tasks")[1]["tasks"], "audit")
        check("nothing changed", (after["status"], after["task"]),
              (audit["status"], audit["task"]))

        print("\n  editing still exists, but it belongs to an instruction now:")
        # `update_commitment` is what `instruct.py` calls. The refresh-protection
        # tests below depend on a row being human-edited, and this is the path
        # that now sets that flag.
        with closing(db.connect()) as conn:
            with db.transaction(conn):
                db.update_commitment(conn, audit["id"], {
                    "task": "Audit the LinkedIn profiles myself",
                    "due_date": "2026-08-20"})
                db.set_status(conn, audit["id"], "doing")
            row = db.get_commitment(conn, audit["id"])
            check("text changed", row["task"], "Audit the LinkedIn profiles myself")
            check("flagged as edited", row["edited"], 1)
            check("due date changed", row["due_date"], "2026-08-20")
            check("status moved", row["status"], "doing")

        print("\n  a renamed task still dedups (derived keys moved with it):")
        with closing(db.connect()) as conn:
            row = db.get_commitment(conn, audit["id"])
            check("task_norm recomputed", "linkedin" in row["task_norm"], True)
            check("owner_norm recomputed", row["owner_norm"], "me")

        print("\nPOST /api/notes/{id}/reextract — refresh must not undo my work:")
        ROUND["n"] = 1
        status, r = request("POST", f"/api/notes/{note_id}/reextract")
        check("status", status, 200)
        check("the new commitment was added", r["created"], 1)
        check("my edited task kept its wording", r["protected"], 1)
        check("the untouched one was updated", r["updated"], 1)

        after = request("GET", "/api/tasks")[1]["tasks"]
        check("board grew by exactly one", len(after), 4)
        edited = next(t for t in after if t["id"] == audit["id"])
        check("edited wording survived", edited["task"], "Audit the LinkedIn profiles myself")
        check("edited status survived", edited["status"], "doing")
        check("my due date survived", edited["due_date"], "2026-08-20")
        check("its evidence was refreshed", edited["quote"].startswith("I'll audit all"), True)

        beacon = by_task(after, "beacon")
        check("unedited task took the model's new date", beacon["due_date"], "2026-08-03")
        check("manual task untouched by refresh",
              by_task(after, "iris")["task"], "Chase Iris about the office")
        check("manual task still manual", by_task(after, "iris")["origin"], "manual")
        check("newly found task present", by_task(after, "banner") is not None, True)

        print("\n  refreshing again changes nothing:")
        status, r2 = request("POST", f"/api/notes/{note_id}/reextract")
        check("nothing created", r2["created"], 0)
        check("board size stable", len(request("GET", "/api/tasks")[1]["tasks"]), 4)
        check("still one protected", r2["protected"], 1)

        print("\n  a task the model stops returning is kept, not deleted:")
        ROUND["n"] = 0          # back to the two-item round
        status, r3 = request("POST", f"/api/notes/{note_id}/reextract")
        check("reported as no longer found", r3["unmatched"], 1)
        check("but still on the board", len(request("GET", "/api/tasks")[1]["tasks"]), 4)

        print("\n§25 — a REWRITTEN transcript must not duplicate the note:")
        # The failure this pins, measured on episode 40 of the real board: Wispr's
        # refine pass rewrites the transcript when you press summarize, so the
        # quote a commitment was matched by changes — "right, including the
        # positioning document, uh, the headlines" becomes "right? Including the
        # positioning document, the headlines". Identity was EXACT quote equality,
        # so one note extracted twice produced two parallel sets of cards. 15 of
        # them, on one note.
        # Not named `original`: `main` closes over a variable of that name for the
        # reextract stub, and rebinding it here would have the stub call a dict.
        beacon_row = by_task(request("GET", "/api/tasks")[1]["tasks"], "beacon")
        rewritten = beacon_row["quote"].replace(",", "").replace("I'll", "I will")
        check("the rewrite really is a different string",
              rewritten == beacon_row["quote"], False)
        check("but it still reads as the same evidence",
              sync._same_evidence(beacon_row["quote"], rewritten), True)
        check("and two unrelated lines do not",
              sync._same_evidence("I'll send Maya the deck tomorrow",
                                  "Book the trade show banner next week"), False)

        print("\n  the merge claims the BEST-matching quote, not the first one:")
        # A rewritten transcript can leave two rows plausibly close to one line,
        # and taking whichever came first out of a dict is a coin flip.
        scores = sorted(
            sync.evidence_score(beacon_row["quote"], t["quote"])
            for t in request("GET", "/api/tasks")[1]["tasks"] if t["quote"])
        check("its own quote scores highest", scores[-1], 1.0)
        check("and the threshold sits above every unrelated pair",
              scores[-2] < sync.QUOTE_MATCH, True)

        print("\n  and the owner filter no longer hides a match inside one note:")
        # One note's two passes spelled the same person `Raul` and
        # `Rahul Balakavi`, which made an exact-owner filter skip a pair scoring
        # 0.70 on task text — over the threshold, never compared.
        left = {"task": "Share the slides and contacts for the Boston conference",
                "task_norm": dedup.normalise_text(
                    "Share the slides and contacts for the Boston conference"),
                "owner_norm": "raul"}
        right = [{"id": 1, "task_norm": dedup.normalise_text(
                    "Share Boston conference slides and the contacts"),
                  "owner_norm": "rahul balakavi"}]
        match, score = dedup.find_match(left, right)
        check("compared regardless of how the owner was spelled",
              match is not None, True)
        check("on a real score", score >= config.DEDUP_THRESHOLD, True)

        print("\nDELETE /api/tasks/{id}:")
        victim = by_task(request("GET", "/api/tasks")[1]["tasks"], "banner")
        check("deleted", request("DELETE", f"/api/tasks/{victim['id']}")[0], 200)
        check("gone from the board", len(request("GET", "/api/tasks")[1]["tasks"]), 3)
        check("unknown id -> 404", request("DELETE", "/api/tasks/999999")[0], 404)
        with closing(db.connect()) as conn:
            check("its mentions went too",
                  conn.execute("SELECT COUNT(*) AS n FROM commitment_mentions WHERE commitment_id = ?",
                               (victim["id"],)).fetchone()["n"], 0)

        print("\nPOST /api/config/reveal:")
        status, body = request("POST", "/api/config/reveal")
        check("status", status, 200)
        check("returns a field", "api_key" in body, True)
        check("GET /api/config still hides it", "api_key" in request("GET", "/api/config")[1], False)

        print("\nDELETE /api/notes/{id}/tasks — a note that was never my work (§17):")
        # The case: feedback on somebody else's product reads exactly like a list
        # of things to do, and one recording put seven of them on the board.
        before = len(request("GET", "/api/tasks")[1]["tasks"])
        check("there are tasks to clear", before > 0, True)

        archived: list[str] = []
        from pkm.connectors import notion as notion_mod

        original_request = notion_mod._request

        def fake_request(method, path, payload=None, **kw):
            if method == "PATCH" and payload == {"archived": True}:
                archived.append(path)
                return {}
            raise AssertionError(f"unexpected call {method} {path}")

        # Pretend the rows reached Notion, so the archive path is exercised.
        with closing(db.connect()) as conn:
            with db.transaction(conn):
                for row in db.commitments_for_episode(conn, note_id):
                    db.mark_pushed(conn, int(row["id"]), f"page-{row['id']}",
                                   f"https://notion.so/{row['id']}")

        notion_mod._request = fake_request
        try:
            status, r = request("DELETE", f"/api/notes/{note_id}/tasks")
        finally:
            notion_mod._request = original_request

        check("status", status, 200)
        check("every task went", r["deleted"], before)
        check("and every Notion page was archived", r["archived"], before)
        check("each archive call named a page", len(archived), before)
        check("and every one was a page path",
              all(p.startswith("/pages/page-") for p in archived), True)
        check("the board is empty", len(request("GET", "/api/tasks")[1]["tasks"]), 0)

        print("\n  the note is kept, and muted so it is not read again:")
        check("the note survives", r["detail"]["note"]["title"] is not None, True)
        check("its transcript survives",
              "audit" in r["detail"]["note"]["transcript"], True)
        check("it is muted", r["muted"], True)
        with closing(db.connect()) as conn:
            check("and muted in the database",
                  db.get_commitment(conn, 1) is None
                  and conn.execute("SELECT muted FROM episodes WHERE id = ?",
                                   (note_id,)).fetchone()["muted"], 1)
            check("so a changed transcript does not hand them back",
                  [int(e["id"]) for e in db.episodes_needing_extraction(conn)], [])

        print("\n  and the log records every one:")
        # Only the bulk ones: an earlier section of this file deletes a task too.
        events = [e for e in request("GET", "/api/events")[1]["events"]
                  if e["action"] == "deleted" and "not my work" in (e["detail"] or "")]
        check("one event per task", len(events), before)
        check("naming the note it came from",
              "cleared from" in events[0]["detail"], True)

        print("\n  refreshing un-mutes it, because you asked for it to be read:")
        ROUND["n"] = 0
        request("POST", f"/api/notes/{note_id}/reextract")
        with closing(db.connect()) as conn:
            check("no longer muted",
                  conn.execute("SELECT muted FROM episodes WHERE id = ?",
                               (note_id,)).fetchone()["muted"], 0)

        print("\npage wiring:")
        html = request("GET", "/")[1]
        for needle in ("data-source=", "src-refresh", "src-add", "provider-pick",
                       "s-reveal", "transcript", "data-del-task", "/api/events",
                       "ev-task", "day-head"):
            check(f"page references {needle}", needle in html, True)

        # The removed half. `pk-status` is deliberately not checked here: it still
        # matches `pk-status-msg`, so it would pass while meaning nothing.
        for gone in ('data-check="', 'class="drop"', 'draggable="true"',
                     'id="pk-due"', 'data-group='):
            check(f"page no longer has {gone}", gone in html, False)
        print("\na capture and a tick reaching one note do not duplicate it:")
        # The real incident, 2026-08-06. A capture ingested a note and started
        # extracting; the tick woke mid-call, read `extracted_at IS NULL` and so
        # aimed at the clearing path; the capture then finished, stored 7 rows
        # and pushed them to Notion; the tick's own call returned 90s later and
        # cleared those 7 rows, dropping the page id off every one. The next push
        # made a second card for each. SQLite reused the freed rowids, so the
        # ids on the orphaned pages then pointed at other people's tasks.
        #
        # The competing write is done INSIDE the model call, which is exactly
        # where it happened: the routing decision is older than the answer.
        race_note = """---
title: Positioning sync
date: 2026-08-04
id: race1
---

Alex: I'll discuss wealth messaging with Rahul.
Alex: I'll discuss aviation messaging with Jeromy.
"""
        (inbox / "race1.md").write_text(race_note, encoding="utf-8")
        with closing(db.connect()) as conn:
            from pkm import episodes as _episodes
            _episodes.ingest_inbox(conn, inbox)
            ep = next(e for e in db.episodes_needing_extraction(conn)
                      if e["title"] == "Positioning sync")
            check("it starts unextracted", ep["extracted_at"], None)

            winner = [{"task": "Discuss wealth messaging with Rahul",
                       "direction": "mine", "owner": "me", "due_date": None,
                       "quote": "I'll discuss wealth messaging with Rahul.",
                       "speaker": "Alex"}]
            loser = winner + [{"task": "Discuss aviation messaging with Jeromy",
                               "direction": "mine", "owner": "me", "due_date": None,
                               "quote": "I'll discuss aviation messaging with Jeromy.",
                               "speaker": "Alex"}]

            won = {}

            def slow_extract(episode):
                """The other process wins while this one is still 'calling'."""
                other = db.connect()
                try:
                    kept, dropped = extract.validate({"commitments": winner}, episode)
                    sync.extract_episode(other, episode,
                                         extract_fn=lambda e: {"kept": kept,
                                                               "dropped": dropped,
                                                               "usage": {"model": "fake"}})
                    # …and pushes what it stored, so these rows now have cards.
                    with db.transaction(other):
                        for r in db.commitments_for_episode(other, int(episode["id"])):
                            db.mark_pushed(other, int(r["id"]), f"page-{r['id']}",
                                           f"https://notion.so/page-{r['id']}")
                    won.update({int(r["id"]): r["external_id"] for r in
                                db.commitments_for_episode(other, int(episode["id"]))})
                finally:
                    other.close()
                kept, dropped = extract.validate({"commitments": loser}, episode)
                return {"kept": kept, "dropped": dropped, "usage": {"model": "fake"}}

            before = {int(r["id"]): r["external_id"]
                      for r in db.commitments_for_episode(conn, int(ep["id"]))}
            check("nothing stored yet", before, {})

            outcome = sync.extract_episode(conn, ep, extract_fn=slow_extract)
            check("it noticed it lost the race", outcome["raced"], True)

            rows = db.commitments_for_episode(conn, int(ep["id"]))
            check("both tasks are on the board", len(rows), 2)
            check("the other process had stored and pushed one", len(won), 1)
            # The invariant that was violated: the winner's rows come through
            # with the same ids AND the same page ids. Either one changing is a
            # duplicate card on the next push.
            check("its row survives untouched, id and page id together",
                  {int(r["id"]): r["external_id"]
                   for r in rows if r["external_id"]}, won)
            check("the one it did not have was added, not duplicated",
                  sorted(r["task"] for r in rows),
                  ["Discuss aviation messaging with Jeromy",
                   "Discuss wealth messaging with Rahul"])

        print("\n  and an uncontested first extraction still takes the clearing path:")
        with closing(db.connect()) as conn:
            # Deliberately different work from the note above: identical tasks
            # would dedup into it as restatements (D4) and create nothing, which
            # would pass this check for the wrong reason.
            (inbox / "race2.md").write_text("""---
title: Positioning solo
date: 2026-08-04
id: race2
---

Alex: I'll rewrite the pricing page intro.
""", encoding="utf-8")
            from pkm import episodes as _episodes
            _episodes.ingest_inbox(conn, inbox)
            ep2 = next(e for e in db.episodes_needing_extraction(conn)
                       if e["title"] == "Positioning solo")
            solo = [{"task": "Rewrite the pricing page intro", "direction": "mine",
                     "owner": "me", "due_date": None,
                     "quote": "I'll rewrite the pricing page intro.", "speaker": "Alex"}]

            def solo_extract(e):
                kept, dropped = extract.validate({"commitments": solo}, e)
                return {"kept": kept, "dropped": dropped, "usage": {"model": "fake"}}

            out2 = sync.extract_episode(conn, ep2, extract_fn=solo_extract)
            check("no race, so no merge", out2["raced"], False)
            check("and it stored the task", out2["created"], 1)

    finally:
        sync.reextract_episode = original
        httpd.shutdown()
        httpd.server_close()

    print("\nOK — manual tasks, editing, deleting, and a refresh that preserves work.")


if __name__ == "__main__":
    main()
