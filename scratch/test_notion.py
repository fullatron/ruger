"""The Notion push/pull connector, against a fake Notion.

    .venv/bin/python scratch/test_notion.py

Costs nothing and needs no token: a stdlib HTTP server stands in for
api.notion.com and records every request, so the assertions can be about what
we *sent*, not only about what came back.

The load-bearing case is `push never re-sends Status`. Content flows out and
status flows back; if a push ever included Status it would drag a card out of
Done the moment you moved it, which is the same class of bug that
`sync.reextract_episode` exists to prevent.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp())

DB_ID = "11111111-1111-4111-8111-111111111111"
PARENT_ID = "22222222-2222-4222-8222-222222222222"

# Real env vars, not just .env: config.reload() would otherwise repoint the
# database at ~/.pkm and this test would chew on real data.
os.environ.update(
    PKM_DB=str(TMP / "t.db"), PKM_INBOX=str(TMP / "inbox"),
    PKM_TRASH=str(TMP / "trash"), PKM_ENV_FILE=str(TMP / ".env"),
    PKM_ME="Alex",
    PKM_NOTION_TOKEN="ntn_faketoken_for_tests", PKM_NOTION_DB=DB_ID,
)
for _k in ("PKM_PROVIDER", "PKM_MODEL", "PKM_API_KEY", "PKM_BASE_URL"):
    os.environ.pop(_k, None)

sys.path.insert(0, str(ROOT))

from pkm import config, db, extract, sync  # noqa: E402
from pkm.connectors import notion  # noqa: E402

config.ENV_FILE = TMP / ".env"
config.reload()

PASSES = {"n": 0}


def check(label, actual, expected):
    ok = actual == expected
    PASSES["n"] += 1
    print(f"  {'PASS' if ok else 'FAIL'}  {label}: {actual!r}"
          + ("" if ok else f" != {expected!r}"))
    if not ok:
        raise SystemExit(1)


# --- the fake Notion ---------------------------------------------------------

STATE: dict = {}


def reset_state():
    STATE.clear()
    STATE.update({
        "pages": {},
        "databases": {DB_ID: {"id": DB_ID, "properties": dict(notion.SCHEMA)}},
        "patches": [],      # every PATCH body received
        "creates": [],      # every POST /pages body received
        "requests": [],     # (method, path)
        "next": 0,
        "fail_next": None,  # (status_code, body) served once, then cleared
        "title_prop": "Task",
        # Databases that answer 200 to a PATCH and change nothing. Notion really
        # does this: a `status` property applies an options change and silently
        # ignores a groups change, so "it returned 200" is not evidence.
        "read_only": set(),
    })
    STATE["databases"][DB_ID]["properties"]["Task"] = {"title": {}}


def new_id() -> str:
    STATE["next"] += 1
    return f"{STATE['next']:08d}-0000-4000-8000-000000000000"


def as_returned(name: str, spec: dict) -> dict:
    """A property as Notion *returns* it, not as you create it.

    Easy to get wrong in a double and it matters: `{"title": {}}` is the shape
    you POST, but a GET comes back carrying `id`, `name` and `type`, and
    `title_property` keys off `type`. A double that omits it would let a real
    bug through.
    """
    kind = next(iter(spec), "rich_text")
    return {"id": f"p{abs(hash(name)) % 10000:04d}", "name": name,
            "type": kind, **spec}


class Fake(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # -- plumbing
    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def _send(self, status: int, payload: dict, headers: dict | None = None):
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _error(self, status: int, message: str):
        self._send(status, {"object": "error", "status": status,
                            "code": "test_error", "message": message})

    def _guard(self) -> bool:
        """Every real Notion call carries these two. Prove we send them."""
        if not (self.headers.get("Authorization") or "").startswith("Bearer "):
            self._error(401, "API token is invalid.")
            return False
        if self.headers.get("Notion-Version") != notion.VERSION:
            self._error(400, "Notion-Version header missing or unsupported.")
            return False
        return True

    def _intercept(self) -> bool:
        pending = STATE.get("fail_next")
        if not pending:
            return False
        STATE["fail_next"] = None
        status, headers = pending
        self._send(status, {"object": "error", "status": status,
                            "code": "rate_limited", "message": "slow down"},
                   headers)
        return True

    # -- routes
    def do_GET(self):
        STATE["requests"].append(("GET", self.path))
        if not self._guard() or self._intercept():
            return
        if self.path == "/v1/users/me":
            return self._send(200, {
                "object": "user", "name": "Ruger test",
                "bot": {"workspace_name": "Test workspace", "owner": {}},
            })
        if self.path.startswith("/v1/databases/"):
            dbid = self.path.rsplit("/", 1)[-1]
            database = STATE["databases"].get(dbid)
            if not database:
                return self._error(404, "Could not find database.")
            props = dict(database["properties"])
            # Model a renamed title column.
            if STATE["title_prop"] != "Task":
                props.pop("Task", None)
                props[STATE["title_prop"]] = {"title": {}}
            return self._send(200, {"object": "database", "id": dbid,
                                    "properties": {n: as_returned(n, s)
                                                   for n, s in props.items()}})
        return self._error(404, "no such route")

    def do_POST(self):
        body = self._body()
        STATE["requests"].append(("POST", self.path))
        if not self._guard() or self._intercept():
            return

        if self.path == "/v1/search":
            return self._send(200, {"results": [{
                "object": "page", "id": PARENT_ID,
                "url": f"https://notion.so/{PARENT_ID}",
                "properties": {"title": {"type": "title", "title": [
                    {"plain_text": "Work"}]}},
            }]})

        if self.path == "/v1/databases":
            dbid = new_id()
            STATE["databases"][dbid] = {"id": dbid,
                                        "properties": dict(body["properties"])}
            return self._send(200, {"object": "database", "id": dbid,
                                    "url": f"https://notion.so/{dbid}"})

        if self.path == "/v1/pages":
            STATE["creates"].append(body)
            pid = new_id()
            STATE["pages"][pid] = {
                "object": "page", "id": pid,
                "url": f"https://notion.so/{pid.replace('-', '')}",
                "archived": False,
                "database_id": body["parent"]["database_id"],
                "properties": dict(body["properties"]),
                "children": body.get("children", []),
            }
            return self._send(200, STATE["pages"][pid])

        if self.path.endswith("/query"):
            dbid = self.path.split("/")[3]
            live = [p for p in STATE["pages"].values()
                    if p["database_id"] == dbid and not p["archived"]]
            size = int(body.get("page_size") or 100)
            start = int(body.get("start_cursor") or 0)
            chunk = live[start:start + size]
            nxt = start + size
            return self._send(200, {
                "object": "list", "results": chunk,
                "has_more": nxt < len(live),
                "next_cursor": str(nxt) if nxt < len(live) else None,
            })

        return self._error(404, "no such route")

    def do_PATCH(self):
        body = self._body()
        STATE["requests"].append(("PATCH", self.path))
        if not self._guard() or self._intercept():
            return

        if self.path.startswith("/v1/pages/"):
            pid = self.path.rsplit("/", 1)[-1]
            page = STATE["pages"].get(pid)
            if not page:
                return self._error(404, "Could not find page.")
            STATE["patches"].append({"page": pid, "body": body})
            if "archived" in body:
                page["archived"] = bool(body["archived"])
            page["properties"].update(body.get("properties") or {})
            return self._send(200, page)

        if self.path.startswith("/v1/databases/"):
            dbid = self.path.rsplit("/", 1)[-1]
            database = STATE["databases"].get(dbid)
            if not database:
                return self._error(404, "Could not find database.")
            STATE["patches"].append({"database": dbid, "body": body})
            if dbid not in STATE["read_only"]:
                for name, spec in (body.get("properties") or {}).items():
                    kind = next(iter(spec), "")
                    if kind in ("status", "select") and name in database["properties"]:
                        # Merge, so a partial payload models Notion's own
                        # behaviour rather than replacing the whole property.
                        database["properties"][name][kind].update(spec[kind])
                    else:
                        database["properties"][name] = spec
            return self._send(200, {"object": "database", "id": dbid})

        return self._error(404, "no such route")


# --- local fixture -----------------------------------------------------------

NOTE = """---
title: Weekly with Maya
date: 2026-08-03
---

Alex: I'll audit all the team LinkedIn profiles by Friday.
Maya: I'll send you the Beacon login today.
Maya: I'll book the trade show banner next week.
"""

ITEMS = [
    {"task": "Audit the team LinkedIn profiles", "direction": "mine", "owner": "me",
     "due_date": "2026-08-07",
     "quote": "I'll audit all the team LinkedIn profiles by Friday.",
     "speaker": "Alex"},
    {"task": "Send the Beacon login", "direction": "theirs", "owner": "Maya",
     "due_date": None, "quote": "I'll send you the Beacon login today.",
     "speaker": "Maya"},
    {"task": "Book the trade show banner", "direction": "theirs", "owner": "Maya",
     "due_date": None, "quote": "I'll book the trade show banner next week.",
     "speaker": "Maya"},
]


def fake_extract(episode):
    kept, dropped = extract.validate({"commitments": ITEMS}, episode)
    return {"kept": kept, "dropped": dropped,
            "usage": {"model": "fake", "structured": "fake",
                      "input_tokens": 1, "output_tokens": 1}}


def status_of(page: dict) -> str | None:
    prop = (page.get("properties") or {}).get("Status") or {}
    return ((prop.get("select") or {}) or {}).get("name")


def prop_text(page: dict, name: str) -> str:
    prop = (page.get("properties") or {}).get(name) or {}
    items = prop.get("rich_text") or prop.get("title") or []
    return "".join(i.get("text", {}).get("content", "") for i in items)


# --- the tests ---------------------------------------------------------------


def test_id_parsing():
    print("config.notion_id — take whatever the user pasted:")
    check("bare 32 hex", config.notion_id("11111111111141118111111111111111"),
          "11111111-1111-4111-8111-111111111111")
    check("dashed uuid", config.notion_id(DB_ID), DB_ID)
    check("pasted url with a slug",
          config.notion_id("https://www.notion.so/me/Ruger-Board-"
                           "11111111111141118111111111111111"),
          "11111111-1111-4111-8111-111111111111")
    # The ?v= id is a *view*, a different object. Taking it would 404 forever.
    check("view id in the query string is ignored",
          config.notion_id("https://notion.so/me/Board-"
                           "11111111111141118111111111111111"
                           "?v=99999999999949998999999999999999"),
          "11111111-1111-4111-8111-111111111111")
    check("empty", config.notion_id(""), "")
    check("no id in it", config.notion_id("https://notion.so/my-page"), "")
    check("None", config.notion_id(None), "")


def test_property_mapping():
    print("\ncontent_properties — what push is allowed to own:")
    row = {"id": 7, "task": "Audit the profiles", "direction": "mine", "owner": "me",
           "due_date": "2026-08-07", "mention_count": 2, "quote": "I'll audit them.",
           "speaker": "Alex", "meeting": "Weekly", "meeting_date": "2026-08-03",
           "origin": "extracted", "status": "doing"}
    props = notion.content_properties(row)

    # The whole design in one assertion.
    check("Status is NOT in a content push", "Status" in props, False)
    check("title", props["Task"]["title"][0]["text"]["content"], "Audit the profiles")
    check("direction chip", props["Direction"]["select"]["name"], "Mine")
    check("due date", props["Due"]["date"], {"start": "2026-08-07"})
    check("mention count", props["Raised"]["number"], 2)
    check("ruger id", props["Ruger ID"]["number"], 7)
    check("evidence carries the quote and who said it",
          props["Evidence"]["rich_text"][0]["text"]["content"],
          "“I'll audit them.” — Alex")
    # §24. A note with no recorded route still says something true: this row's id
    # is a plain inbox filename, which proves a file somebody put there and
    # nothing more.
    check("source names the route it came in by",
          props["Source"]["select"]["name"], "Dropped into the inbox")
    check("and Met on falls back to the date when there is no clock time",
          props["Met on"]["date"], {"start": "2026-08-03"})

    print("\n  §24 — the clock time and the route, when the note carries them:")
    timed = notion.content_properties({
        **row, "via": "wispr", "captured_at": "2026-08-11T00:19:12+05:30",
        "ended_at": "2026-08-11T00:27:32+05:30"})
    check("Met on carries the real instant, not a bare date",
          timed["Met on"]["date"], {"start": "2026-08-11T00:19:12+05:30"})
    check("and Source names the app", timed["Source"]["select"]["name"],
          "Wispr Flow call")
    check("a phone capture says so",
          notion.content_properties({**row, "via": "telegram"})["Source"]["select"]["name"],
          "Telegram capture")
    check("an unknown route is never invented from a wispr id",
          notion.source_option({"episode_external_id": "wispr-abc", "kind": "meeting"}),
          "Wispr Flow call")
    # The honest half: a `capture-` id proves a capture and NOT which device, so
    # it must not resolve to "Menu bar" or "Telegram".
    check("and a bare capture id claims no device",
          notion.source_option({"episode_external_id": "capture-20260812-002502",
                                "kind": "capture"}),
          "Capture (route unknown)")

    check("no due date clears rather than omits",
          notion.content_properties({**row, "due_date": None})["Due"]["date"], None)
    check("theirs",
          notion.content_properties({**row, "direction": "theirs"})["Direction"]["select"]["name"],
          "Theirs")
    check("a hand-added row says so",
          notion.content_properties({**row, "origin": "manual"})["Source"]["select"]["name"],
          "Added by hand")
    check("a hand-added row has no quote to show",
          notion.content_properties({**row, "origin": "manual", "quote": "",
                                     "speaker": None})["Evidence"]["rich_text"],
          [])

    print("\n  text is folded and truncated to Notion's per-item limit:")
    check("whitespace collapsed", notion._text("  a \n\n b  ")[0]["text"]["content"], "a b")
    long = notion._text("x" * 5000)[0]["text"]["content"]
    check("truncated", len(long), notion.TEXT_LIMIT)
    check("marked as truncated", long.endswith("…"), True)
    check("empty gives an empty list, not a blank item", notion._text(""), [])


def test_status_reading():
    print("\nread_status — tolerate a renamed column:")
    def page(name, kind="select"):
        return {"properties": {"Status": {kind: {"name": name}}}}

    check("To do", notion.read_status(page("To do")), "todo")
    check("In progress", notion.read_status(page("In progress")), "doing")
    check("Done", notion.read_status(page("Done")), "done")
    check("Not started", notion.read_status(page("Not started")), "todo")
    check("WIP", notion.read_status(page("WIP")), "doing")
    check("Completed", notion.read_status(page("Completed")), "done")
    check("case and padding", notion.read_status(page("  dOnE ")), "done")
    check("a real status-type property also works",
          notion.read_status(page("Done", "status")), "done")
    check("something we do not know is left alone, not guessed",
          notion.read_status(page("Blocked")), None)
    check("no status set at all", notion.read_status({"properties": {}}), None)

    print("\nread_ruger_id:")
    check("number", notion.read_ruger_id({"properties": {"Ruger ID": {"number": 12}}}), 12)
    check("absent", notion.read_ruger_id({"properties": {}}), None)
    check("cleared by hand",
          notion.read_ruger_id({"properties": {"Ruger ID": {"number": None}}}), None)


def test_push_and_pull(conn):
    print("\npush — first run creates a page per commitment:")
    stats = notion.push(conn)
    check("nothing failed", stats["failed"], 0)
    check("created", stats["created"], 3)
    check("updated", stats["updated"], 0)
    check("pages now in Notion", len(STATE["pages"]), 3)

    rows = db.commitments_to_push(conn)
    check("every row remembers its page", all(r["external_id"] for r in rows), True)
    check("and its url", all(r["external_url"] for r in rows), True)
    check("and when it went", all(r["pushed_at"] for r in rows), True)

    created = STATE["creates"][0]
    check("status IS set on create",
          "Status" in created["properties"], True)
    check("the body carries the quote as a block",
          created["children"][0]["type"], "quote")
    check("and a provenance line",
          "Weekly with Maya" in json.dumps(created["children"][1]), True)

    print("\n  a second push touches nothing at all (§12):")
    # Notion owns a page once it exists, so a re-push is not an update — it is a
    # skip. Before this, push re-sent content every run and reverted anything
    # edited in Notion within five minutes.
    STATE["creates"].clear()
    STATE["patches"].clear()
    stats = notion.push(conn)
    check("created", stats["created"], 0)
    check("updated", stats["updated"], 0)
    check("skipped instead", stats["skipped"], 3)
    check("no new pages", len(STATE["creates"]), 0)
    check("and no writes of any kind", len(STATE["patches"]), 0)
    check("page count unchanged", len(STATE["pages"]), 3)

    print("\n  an edit made in Notion survives a push:")
    page_id = next(iter(STATE["pages"]))
    title_prop = STATE["databases"][DB_ID]["title_prop"] if "title_prop" in \
        STATE["databases"][DB_ID] else "Task"
    STATE["pages"][page_id]["properties"]["Task"] = {
        "title": [{"type": "text", "text": {"content": "Renamed by hand in Notion"},
                   "plain_text": "Renamed by hand in Notion"}]}
    STATE["pages"][page_id]["properties"]["Status"] = {"select": {"name": "Done"}}
    notion.push(conn)
    kept = STATE["pages"][page_id]["properties"]["Task"]["title"][0]["plain_text"]
    check("the rename stuck", kept, "Renamed by hand in Notion")
    check("and so did the status", status_of(STATE["pages"][page_id]), "Done")

    print("\n  --resend is the deliberate override:")
    STATE["patches"].clear()
    stats = notion.push(conn, resend=True)
    check("every page rewritten", stats["updated"], 3)
    check("nothing skipped", stats["skipped"], 0)
    bodies = [p["body"].get("properties", {}) for p in STATE["patches"]]
    check("content went out", any("Task" in b for b in bodies), True)
    check("but even a resend leaves Status alone",
          any("Status" in b for b in bodies), False)
    check("so the card is still Done", status_of(STATE["pages"][page_id]), "Done")

    print("\n  ...except for an id an instruction explicitly moved (§11):")
    # `force_status` is the override D9 anticipated: a person said "mark it done",
    # so Notion is told. It has to stay this narrow — one id, asked for by name.
    moved = notion.read_ruger_id(STATE["pages"][page_id])
    db.set_status(conn, moved, "todo")
    STATE["patches"].clear()
    notion.push(conn, only={moved}, force_status={moved})
    bodies = [p["body"].get("properties", {}) for p in STATE["patches"]]
    check("one page was touched", len(bodies), 1)
    check("and this time Status went with it", "Status" in bodies[0], True)
    check("carrying the local value", status_of(STATE["pages"][page_id]), "To do")

    print("\n  a forced push still leaves every other card alone:")
    STATE["patches"].clear()
    notion.push(conn, force_status={moved})
    forced = [p for p in STATE["patches"]
              if "Status" in p["body"].get("properties", {})]
    check("only the named id carried Status", len(forced), 1)

    # Put back what the pull tests below expect to find: the card dragged to Done
    # in Notion while the local row still says todo.
    db.set_status(conn, moved, "todo")
    STATE["pages"][page_id]["properties"]["Status"] = {"select": {"name": "Done"}}

    print("\npull — Notion's status comes back:")
    stats = notion.pull(conn)
    check("pages read", stats["pages"], 3)
    check("one moved", stats["changed"], 1)
    check("the rest were already in step", stats["unchanged"], 2)
    moved_id = stats["moves"][0]["id"]
    check("from todo", stats["moves"][0]["from"], "todo")
    check("to done", stats["moves"][0]["to"], "done")
    check("stored locally", db.get_commitment(conn, moved_id)["status"], "done")

    print("\n  pulling again is a no-op:")
    stats = notion.pull(conn)
    check("nothing changed", stats["changed"], 0)
    check("all in step", stats["unchanged"], 3)

    print("\n  a status Ruger does not recognise is left alone, not reset:")
    STATE["pages"][page_id]["properties"]["Status"] = {"select": {"name": "Blocked"}}
    stats = notion.pull(conn)
    check("reported as unreadable", stats["unreadable"], 1)
    check("nothing changed", stats["changed"], 0)
    check("local status untouched",
          db.get_commitment(conn, moved_id)["status"], "done")
    STATE["pages"][page_id]["properties"]["Status"] = {"select": {"name": "Done"}}

    print("\na card you deleted in Notion is deleted here too (§14):")
    # Not `page_id`: the status assertions below still need that one alive.
    victim = next(k for k in STATE["pages"] if k != page_id)
    victim_id = notion.read_ruger_id(STATE["pages"][victim])
    victim_task = db.get_commitment(conn, victim_id)["task"]
    del STATE["pages"][victim]

    stats = notion.pull(conn)
    check("reported as missing", [m["id"] for m in stats["missing"]], [victim_id])
    check("and forgotten", stats["forgotten"], 1)
    check("the row is gone", db.get_commitment(conn, victim_id), None)
    events = [e for e in db.recent_events(conn) if e["action"] == "deleted"]
    check("the log kept the record", events[0]["task"], victim_task)
    check("and says who did it", events[0]["detail"],
          "you deleted the card in Notion")

    print("\n  but a query that returns nothing is a bug, not a decision:")
    kept_pages = dict(STATE["pages"])
    STATE["pages"].clear()
    stats = notion.pull(conn)
    check("nothing was removed", stats["forgotten"], 0)
    check("and it says why", "query problem" in (stats["kept"] or [""])[0], True)
    check("the board survives",
          conn.execute("SELECT COUNT(*) AS n FROM commitments").fetchone()["n"], 2)
    STATE["pages"].update(kept_pages)

    print("\n  --keep-missing opts out:")
    another = next(k for k in STATE["pages"] if k != page_id)
    another_id = notion.read_ruger_id(STATE["pages"][another])
    stashed = STATE["pages"].pop(another)
    stats = notion.pull(conn, forget_missing=False)
    check("reported", [m["id"] for m in stats["missing"]], [another_id])
    check("not forgotten", stats["forgotten"], 0)
    check("and still here", db.get_commitment(conn, another_id) is not None, True)
    STATE["pages"][another] = stashed          # put the fake back as it was

    print("\n  dry runs touch nothing:")
    STATE["patches"].clear()
    STATE["creates"].clear()
    plan = notion.push(conn, dry_run=True)
    # Two, not three: one row went with the card deleted in Notion above.
    check("plan covers every row", len(plan["plan"]), 2)
    check("all of them skips, because Notion owns them now",
          {p["action"] for p in plan["plan"]}, {"skip"})
    check("no writes were sent", len(STATE["patches"]) + len(STATE["creates"]), 0)

    STATE["pages"][page_id]["properties"]["Status"] = {"select": {"name": "To do"}}
    stats = notion.pull(conn, dry_run=True)
    check("pull dry-run reports the move", stats["changed"], 1)
    check("but does not apply it",
          db.get_commitment(conn, moved_id)["status"], "done")
    STATE["pages"][page_id]["properties"]["Status"] = {"select": {"name": "Done"}}
    notion.pull(conn)

    print("\n§22 — parking a card by hand, and taking it back out:")
    # The subtle part: Someday aliases to `todo`, so dragging a card from
    # "To do" into "Someday" is NOT a status change as far as `read_status` can
    # see. Both read `todo`. Only the option's NAME can tell, which is why the
    # membership check runs on every open row rather than only on a change.
    open_row = next(r for r in db.commitments_to_push(conn)
                    if r["external_id"] and r["status"] != "done")
    oid, opage = int(open_row["id"]), open_row["external_id"]
    # This one is Maya's, so push opened it under Dependency (§23) and it is
    # already out of the to-do count for that reason. §22 is about work of YOURS
    # that you park, so clear that stamp first — otherwise the two buckets are
    # measuring each other and the assertion below proves nothing.
    with db.transaction(conn):
        conn.execute("UPDATE commitments SET dependency_at = NULL WHERE id = ?", (oid,))
    STATE["pages"][opage]["properties"]["Status"] = {
        "select": {"name": notion.DEFERRED_OPTION}}

    before = db.board_summary(conn)
    stats = notion.pull(conn)
    after = db.board_summary(conn)
    row = db.get_commitment(conn, oid)

    check("it is stamped as parked", bool(row["deferred_at"]), True)
    check("pull counted it", stats["parked"], 1)
    check("but the local status is still an open one", row["status"], "todo")
    check("it is not read as unreadable", stats["unreadable"], 0)
    # The point of the bucket: it stops inflating the number you look at.
    check("and it drops out of the to-do count", after["todo"], before["todo"] - 1)
    check("counted separately instead", after["deferred"], 1)
    check("the total is unchanged, so nothing went missing",
          after["total"], before["total"])
    check("the log says what happened",
          any("parked" in (e["detail"] or "")
              for e in db.recent_events(conn, 10)), True)

    print("\n  a second pull is not a second parking:")
    stamp = row["deferred_at"]
    again = notion.pull(conn)
    check("nothing new to park", again["parked"], 0)
    check("and the stamp is not restarted",
          db.get_commitment(conn, oid)["deferred_at"], stamp)

    print("\n  dragged back out, it is ordinary open work again:")
    STATE["pages"][opage]["properties"]["Status"] = {"select": {"name": "To do"}}
    out = notion.pull(conn)
    check("pull noticed", out["unparked"], 1)
    check("the stamp is cleared",
          db.get_commitment(conn, oid)["deferred_at"], None)
    check("and it counts as to do again", db.board_summary(conn)["todo"],
          before["todo"])

    print("\n  a parked card is never overdue:")
    with db.transaction(conn):
        db.update_commitment(conn, oid, {"due_date": "2020-01-01"})
    check("overdue while it is ordinary work",
          db.board_summary(conn)["overdue"] >= 1, True)
    overdue_before = db.board_summary(conn)["overdue"]
    with db.transaction(conn):
        db.set_deferred(conn, oid)
    check("and not overdue once parked",
          db.board_summary(conn)["overdue"], overdue_before - 1)
    with db.transaction(conn):
        db.clear_deferred(conn, oid)
        db.update_commitment(conn, oid, {"due_date": None})
    STATE["pages"][opage]["properties"]["Status"] = {"select": {"name": "To do"}}
    notion.pull(conn)


def test_dependencies(conn):
    """§23 — somebody else's promise, filed out of the column you read.

    The two cases carrying the most weight. First, **nothing of yours may ever
    reach that column**: Dependency aliases to `todo`, so a board offering it
    would otherwise have `status_payload` file your own work as somebody else's —
    the same trap §22 names for Someday. Second, **the sweep must never fight
    you**: it runs on a tick, so a card you drag back out has to stay out, which
    is why `dependency_at` records that a card WAS filed rather than where it
    sits.
    """
    print("\n§23 — the column is found by name, in this board's own spelling:")
    check("ours", notion.dependency_option(
        {"status_options": ["To do", "Dependency"]}), "Dependency")
    check("a synonym", notion.dependency_option(
        {"status_options": ["Waiting on", "Done"]}), "Waiting on")
    check("none at all", notion.dependency_option(
        {"status_options": ["To do", "Done"]}), "")

    print("\n  a dependency is OPEN work, so it reads back rather than as junk:")
    filed = {"properties": {"Status": {"select": {"name": "Dependency"}}}}
    check("Dependency aliases to todo",
          notion.STATUS_ALIASES.get(notion.DEPENDENCY_OPTION.lower()), "todo")
    check("reads as todo", notion.read_status(filed), "todo")
    check("and is known to be a dependency", notion.is_dependency(filed), True)
    check("To do is not", notion.is_dependency("To do"), False)
    check("nor Someday", notion.is_dependency(notion.DEFERRED_OPTION), False)
    check("nor Archive", notion.is_dependency(notion.ARCHIVE_OPTION), False)
    # Deliberately excluded: your own task can be blocked on a decision or a
    # build. Reading that column as "somebody else's" would file your work away.
    check("and NOT Blocked", notion.is_dependency("Blocked"), False)

    print("\n  NOTHING of yours is ever opened there:")
    for label, options in (
        ("alongside the usual ones", [notion.DEPENDENCY_OPTION, "Not started",
                                      "In progress", "Done"]),
        ("Ruger's own vocabulary", [notion.DEPENDENCY_OPTION, "To do", "Done"]),
        ("hostile: the ONLY todo-ish option", [notion.DEPENDENCY_OPTION, "Done"]),
        ("hostile: with Someday and nothing else",
         [notion.DEPENDENCY_OPTION, notion.DEFERRED_OPTION]),
    ):
        payload = notion.status_payload(
            "todo", {"status_prop": "Status", "status_type": "status",
                     "status_options": options})
        picked = (payload or {}).get("Status", {}).get("status", {}).get("name")
        check(f"todo never resolves to it ({label})",
              picked is not None and notion.is_dependency(picked), False)
    check("with no usable option it sends no Status at all",
          notion.status_payload("todo", {"status_prop": "Status",
                                         "status_type": "status",
                                         "status_options": [notion.DEPENDENCY_OPTION]}),
          None)

    print("\n  the rule for what gets filed lives in one place:")
    # Push applies it to a page that does not exist yet and the sweep applies it
    # to every page that does. The two disagreeing would put a card in a
    # different column depending on which path reached it first.
    base = {"direction": "theirs", "status": "todo"}
    check("somebody else's open promise", notion.files_as_dependency(base), True)
    check("your own work, never",
          notion.files_as_dependency({**base, "direction": "mine"}), False)
    check("not once you have started it",
          notion.files_as_dependency({**base, "status": "doing"}), False)
    check("nor when it is finished",
          notion.files_as_dependency({**base, "status": "done"}), False)
    check("a card parked in Someday stays parked",
          notion.files_as_dependency({**base, "deferred_at": "2026-08-01T00:00:00"}),
          False)
    check("and one already filed is never filed twice",
          notion.files_as_dependency({**base, "dependency_at": "2026-08-01T00:00:00"}),
          False)

    print("\nensure_dependency_option puts it beside the parked bucket:")
    board = new_id()
    STATE["databases"][board] = {"id": board, "properties": {
        "Name": {"title": {}},
        "Status": {"status": {"options": [
            {"id": "d1", "name": notion.DEFERRED_OPTION, "color": "purple"},
            {"id": "d2", "name": "Not started", "color": "gray"},
            {"id": "d3", "name": "In progress", "color": "blue"},
            {"id": "d4", "name": "Done", "color": "green"}]}},
    }}
    got = notion.ensure_dependency_option(board)
    options = STATE["databases"][board]["properties"]["Status"]["status"]["options"]
    check("the option is created", got["created"], True)
    check("named the way we spell it", got["option"], notion.DEPENDENCY_OPTION)
    # Both buckets you do not work through, together, to the left of your own
    # work. Split them and one ends up on either side of the list you read.
    check("second, right after Someday", [o["name"] for o in options],
          [notion.DEFERRED_OPTION, notion.DEPENDENCY_OPTION, "Not started",
           "In progress", "Done"])
    # The bug this pins: a select REPLACES the option list it is sent, so an
    # option left out is deleted and every card sitting in it loses its status.
    check("existing ids survive, so nothing was recreated",
          [o.get("id") for o in options if o.get("id")], ["d1", "d2", "d3", "d4"])
    check("it reports the position it actually got", got["position"], 2)
    check("and what it landed behind", got["after"], notion.DEFERRED_OPTION)
    check("so there is nothing to warn about", got["note"], "")
    again = notion.ensure_dependency_option(board)
    check("a second call adds nothing", again["created"], False)
    check("and still finds it", again["option"], notion.DEPENDENCY_OPTION)

    print("\n  with no parked bucket it goes first:")
    plain = new_id()
    STATE["databases"][plain] = {"id": plain, "properties": {
        "Name": {"title": {}},
        "Status": {"status": {"options": [
            {"id": "e1", "name": "Not started"}, {"id": "e2", "name": "Done"}]}},
    }}
    first = notion.ensure_dependency_option(plain)
    check("position 1", first["position"], 1)
    check("nothing behind it", first["after"], "")
    check("and the rest are intact",
          [o["name"] for o in
           STATE["databases"][plain]["properties"]["Status"]["status"]["options"]],
          [notion.DEPENDENCY_OPTION, "Not started", "Done"])

    print("\n  a 200 that changed nothing raises, rather than reporting success:")
    deaf = new_id()
    STATE["databases"][deaf] = {"id": deaf, "properties": {
        "Name": {"title": {}},
        "Status": {"status": {"options": [{"id": "z", "name": "Done"}]}}}}
    STATE["read_only"].add(deaf)
    try:
        notion.ensure_dependency_option(deaf)
        check("a silent no-op raised", False, True)
    except notion.NotionError as exc:
        check("a silent no-op raised", "by hand in Notion" in str(exc), True)
    finally:
        STATE["read_only"].discard(deaf)

    print("\npush opens somebody else's promise in the Dependency column:")
    # At creation, not afterwards: a card that has to be moved later has already
    # been in the way once, which is the whole complaint the column answers.
    with db.transaction(conn):
        db.clear_push_state(conn)
    STATE["pages"].clear()
    STATE["creates"].clear()
    stats = notion.push(conn)
    rows = {int(r["id"]): r for r in db.commitments_to_push(conn)}
    theirs_ids = [i for i, r in rows.items() if r["direction"] == "theirs"]
    mine_ids = [i for i, r in rows.items() if r["direction"] == "mine"]
    opened = {int(c["properties"]["Ruger ID"]["number"]):
              c["properties"]["Status"]["select"]["name"] for c in STATE["creates"]}
    check("theirs opened under Dependency",
          {opened[i] for i in theirs_ids}, {notion.DEPENDENCY_OPTION})
    check("and yours opened where it always did",
          {opened[i] for i in mine_ids}, {"To do"})
    check("push counted them", stats["filed"], len(theirs_ids))
    check("and stamped them locally",
          all(rows[i]["dependency_at"] for i in theirs_ids), True)
    check("yours carries no stamp",
          any(rows[i]["dependency_at"] for i in mine_ids), False)
    check("the log names who owes it",
          any("owed by" in (e["detail"] or "") for e in db.recent_events(conn, 10)),
          True)

    print("\nthe sweep files the cards that were already on the board:")
    victim = rows[theirs_ids[0]]
    vid, vpage = int(victim["id"]), victim["external_id"]
    with db.transaction(conn):
        conn.execute("UPDATE commitments SET dependency_at = NULL WHERE id = ?", (vid,))
    STATE["pages"][vpage]["properties"]["Status"] = {"select": {"name": "To do"}}

    STATE["patches"].clear()
    plan = notion.file_dependencies(conn, dry_run=True)
    check("one candidate", plan["candidates"], 1)
    check("and it is that card", plan["moved"][0]["id"], vid)
    check("a dry run sends nothing", STATE["patches"], [])

    stats = notion.file_dependencies(conn)
    check("it was filed", stats["filed"], 1)
    check("under the option this database offers", stats["option"],
          notion.DEPENDENCY_OPTION)
    check("one PATCH, to one page", len(STATE["patches"]), 1)
    sent = STATE["patches"][0]["body"]["properties"]
    check("and it carried only Status", list(sent), ["Status"])
    check("set to Dependency", sent["Status"]["select"]["name"],
          notion.DEPENDENCY_OPTION)
    check("the page moved", status_of(STATE["pages"][vpage]), notion.DEPENDENCY_OPTION)
    check("stamped locally", bool(db.get_commitment(conn, vid)["dependency_at"]), True)

    STATE["patches"].clear()
    STATE["requests"].clear()
    check("re-running files nothing twice",
          notion.file_dependencies(conn)["filed"], 0)
    check("and costs no HTTP at all", STATE["requests"], [])

    print("\n  dragging one back out is final — the tick never re-files it:")
    # The archive solves this by restarting a clock; here there is no clock, so
    # the stamp is the answer: it records that the card WAS filed, and is never
    # cleared. Leave it clearable and the next tick undoes your drag.
    STATE["pages"][vpage]["properties"]["Status"] = {"select": {"name": "To do"}}
    notion.pull(conn)
    check("the stamp stays, because it records the filing not the column",
          bool(db.get_commitment(conn, vid)["dependency_at"]), True)
    STATE["patches"].clear()
    check("so nothing considers it again",
          notion.file_dependencies(conn)["candidates"], 0)
    check("and no card was touched", STATE["patches"], [])

    print("\n  a card YOU drag in is recorded too, exactly once:")
    mine_row = rows[mine_ids[0]]
    mid, mpage = int(mine_row["id"]), mine_row["external_id"]
    STATE["pages"][mpage]["properties"]["Status"] = {
        "select": {"name": notion.DEPENDENCY_OPTION}}
    before = db.board_summary(conn)
    stats = notion.pull(conn)
    after = db.board_summary(conn)
    check("pull counted it", stats["depends"], 1)
    check("it is not read as unreadable", stats["unreadable"], 0)
    check("the status did not move", db.get_commitment(conn, mid)["status"], "todo")
    check("stamped", bool(db.get_commitment(conn, mid)["dependency_at"]), True)
    # The point of the column: it stops inflating the number you read.
    check("it leaves the to-do count", after["todo"], before["todo"] - 1)
    check("counted as a dependency instead", after["depends"], before["depends"] + 1)
    check("and the total is unchanged, so nothing went missing",
          after["total"], before["total"])
    check("the log says what happened",
          any(f"filed under {notion.DEPENDENCY_OPTION}" in (e["detail"] or "")
              for e in db.recent_events(conn, 10)), True)
    again = notion.pull(conn)
    check("a second pull is not a second filing", again["depends"], 0)

    print("\n  a dependency can still be overdue, and that is on purpose:")
    # Someday is excluded from overdue because "whenever" has no deadline. A
    # dependency has a date somebody actually gave you, and an overdue one is
    # what you chase at the stand-up — the most actionable line on the board.
    with db.transaction(conn):
        db.update_commitment(conn, vid, {"due_date": "2020-01-01"})
    counts = db.board_summary(conn)
    check("out of the to-do count", counts["todo"], after["todo"])
    check("and still counted overdue, because chasing it is your job",
          counts["overdue"] >= 1, True)
    with db.transaction(conn):
        db.update_commitment(conn, vid, {"due_date": None})

    print("\n  a board with no Dependency option is refused, not improvised:")
    saved = STATE["databases"][DB_ID]["properties"]["Status"]
    STATE["databases"][DB_ID]["properties"]["Status"] = {"select": {"options": [
        {"name": "To do"}, {"name": "In progress"}, {"name": "Done"}]}}
    with db.transaction(conn):
        conn.execute("UPDATE commitments SET dependency_at = NULL WHERE id = ?", (vid,))
    STATE["patches"].clear()
    try:
        blocked = notion.file_dependencies(conn)
        check("it says it is not ready", blocked["ready"], False)
        check("names the fix", "--setup" in blocked["note"], True)
        check("and moved nothing", STATE["patches"], [])
    finally:
        STATE["databases"][DB_ID]["properties"]["Status"] = saved

    print("\n  unlink forgets the filing with the page it was about:")
    with db.transaction(conn):
        db.clear_push_state(conn)
    check("no stamp survives a forgotten card",
          any(r["dependency_at"] for r in db.commitments_to_push(conn)), False)
    STATE["pages"].clear()
    rebuilt = notion.push(conn)
    check("so the rebuilt board files them again", rebuilt["filed"], len(theirs_ids))

    # Hand the board back the way the tests below expect it: every row open and
    # pushed, and the one card a human filed by hand put back where it was.
    with db.transaction(conn):
        for row in db.commitments_to_push(conn):
            db.set_status(conn, int(row["id"]), "todo")
    check("board restored for the tests that follow",
          all(r["external_id"] for r in db.commitments_to_push(conn)), True)


def test_provenance(conn):
    """§24 — when a note was captured, and where it came from.

    The load-bearing pair. **A route is never invented**: the vocabulary is closed
    and a near miss returns nothing, the same rule `tags.normalise` follows, and a
    `capture-` id resolves to "Capture" rather than to a device nobody recorded.
    And **the backfill sends two fields only** — 120 cards existed before these
    fields did, and filling them in with `push --resend` would rewrite every
    content property and revert anything renamed in Notion (§12).
    """
    from pkm import provenance

    print("\n§24 — the route vocabulary is closed, like the tag one:")
    check("a value in the list", provenance.normalise("wispr"), "wispr")
    check("case and quotes are packaging", provenance.normalise(' "Telegram" '),
          "telegram")
    check("a spelling we accept", provenance.normalise("Wispr Flow"), "wispr")
    # Every label reads back to its own code, which is what lets a rename happen
    # without stranding the cards written under the old name.
    for code, shown in provenance.VIA.items():
        check(f"the label {shown!r} reads back", provenance.normalise(shown), code)
    check("and the word the owner used for it",
          provenance.normalise("menu widget"), "menubar")
    # "Extracted" was the old Source value for a Wispr call AND a phone capture,
    # so reading it as either would be inventing the answer.
    check("the old catch-all resolves to nothing, not to a guess",
          provenance.normalise("Extracted"), None)
    check("a near miss is nothing, not the nearest option",
          provenance.normalise("wisper"), None)
    check("and neither is a word we never agreed",
          provenance.normalise("granola"), None)
    check("empty", provenance.normalise(""), None)
    check("None", provenance.normalise(None), None)
    check("a label for a card", provenance.label("menubar"), "Menu bar capture")
    check("nothing to show for an unknown route", provenance.label("nope"), "")
    # Spelled the way the Source column has always spelled it: renaming the option
    # would strand every card already sitting in it.
    check("hand still says what it is", provenance.VIA["hand"], "Added by hand")
    check("and every capture route says which box it was",
          [provenance.VIA[c] for c in ("menubar", "telegram", "cli")],
          ["Menu bar capture", "Telegram capture", "Terminal capture"])

    print("\n  what an id proves, and what it does not:")
    check("a wispr id has exactly one writer",
          provenance.infer("wispr-370318f3", "meeting"), "wispr")
    check("a capture id proves a capture and no more",
          provenance.infer("capture-20260812-002502", "capture"), "capture")
    check("a filename means somebody put a file there",
          provenance.infer("2026-08-03-weekly.md", "meeting"), "inbox")
    check("and a manual row has no note at all",
          provenance.infer(None, None, "manual"), "hand")

    print("\n  the time comes out of a capture id, which is all the old ones have:")
    stamp = provenance.stamp_from_id("capture-20260812-002502-609731")
    check("parsed to the second", stamp[:19], "2026-08-12T00:25:02")
    check("and carries an offset, so it is an instant", len(stamp) > 19, True)
    check("a filename with no stamp gives nothing",
          provenance.stamp_from_id("2026-08-03-weekly.md"), None)

    print("\n  a bare date is never promoted to a clock time:")
    # Midnight is a time nobody established. It has to read as "date only".
    check("date refused", provenance.parse("2026-08-11"), None)
    check("timestamp accepted",
          provenance.parse("2026-08-11T00:19:12+05:30").hour, 0)
    check("so `when` falls back to the date it was given",
          provenance.when(None, None, "2026-08-11"), "2026-08-11")

    print("\n  and a span reads as a span:")
    line = provenance.when("2026-08-11T00:19:12+05:30", "2026-08-11T00:27:32+05:30")
    check("start and end", "00:19–00:27" in line or "–" in line, True)
    check("with a zone, because a bare 00:19 is not actionable",
          line.strip().split()[-1] != "00:19", True)
    same = provenance.when("2026-08-11T00:19:12+05:30", "2026-08-11T00:19:40+05:30")
    check("a span under a minute collapses to one time", "–" in same, False)
    check("an end before the start is not rendered backwards",
          "–" in provenance.when("2026-08-11T10:00:00+05:30",
                                 "2026-08-11T09:00:00+05:30"), False)

    print("\n  the provenance line, which is what the page body carries:")
    described = provenance.describe({
        "captured_at": "2026-08-11T00:19:12+05:30",
        "ended_at": "2026-08-11T00:27:32+05:30", "via": "wispr",
        "meeting": "LinkedIn Profile Optimization",
        "participants": ["Saransh Anand", "Rahul Goel"]})
    for bit in ("Captured", "via Wispr Flow", "LinkedIn Profile Optimization",
                "with Saransh Anand, Rahul Goel"):
        check(f"says {bit!r}", bit in described, True)
    check("a row that knows nothing says nothing rather than 'None'",
          provenance.describe({}), "")

    print("\n  the body line goes out with a created page:")
    body = notion.page_body({
        "quote": "let's operationalize it", "speaker": "Rahul Goel",
        "meeting": "LinkedIn Profile Optimization", "meeting_date": "2026-08-11",
        "captured_at": "2026-08-11T00:19:12+05:30", "via": "wispr"})
    trail = body[-1]["paragraph"]["rich_text"][0]["text"]["content"]
    check("the quote is still the first block", body[0]["type"], "quote")
    check("who said it comes first on the trail", trail.startswith("Rahul Goel"), True)
    check("then when it was said", "Captured" in trail, True)
    check("and by what route", "Wispr Flow" in trail, True)

    print("\nthe backfill patches two fields and nothing else:")
    with db.transaction(conn):
        conn.execute("""UPDATE episodes SET captured_at = ?, ended_at = ?, via = ?""",
                     ("2026-08-03T16:36:12+05:30", "2026-08-03T17:11:04+05:30",
                      "wispr"))
    STATE["patches"].clear()
    plan = notion.send_provenance(conn, dry_run=True)
    check("every pushed card is a candidate", plan["candidates"],
          len([r for r in db.commitments_to_push(conn) if r["external_id"]]))
    check("a dry run sends nothing", STATE["patches"], [])
    check("and it reports what would change", plan["changed"][0]["via"],
          "Wispr Flow call")

    stats = notion.send_provenance(conn)
    check("every card updated", stats["sent"], plan["candidates"])
    check("nothing failed", stats["failed"], 0)
    bodies = [p["body"]["properties"] for p in STATE["patches"]]
    check("two properties per PATCH, no more", {k for b in bodies for k in b},
          {"Met on", "Source"})
    # The §12 rule this has to respect: a resend would revert a title fixed in
    # Notion, and Status must never ride along.
    check("no title went out", any("Task" in b for b in bodies), False)
    check("and no Status", any("Status" in b for b in bodies), False)
    check("the card now carries the instant",
          bodies[0]["Met on"]["date"]["start"], "2026-08-03T16:36:12+05:30")
    check("and the route", bodies[0]["Source"]["select"]["name"], "Wispr Flow call")

    print("\n  a board missing the columns is a no-op, not a 400 per card:")
    saved = dict(STATE["databases"][DB_ID]["properties"])
    STATE["databases"][DB_ID]["properties"].pop("Met on", None)
    STATE["databases"][DB_ID]["properties"].pop("Source", None)
    STATE["patches"].clear()
    try:
        thin = notion.send_provenance(conn)
        check("nothing was sent", STATE["patches"], [])
        check("and it says so rather than failing", thin["sent"], 0)
    finally:
        STATE["databases"][DB_ID]["properties"] = saved

    print("\n  and a note with no clock time keeps its date:")
    with db.transaction(conn):
        conn.execute("UPDATE episodes SET captured_at = NULL, ended_at = NULL")
    STATE["patches"].clear()
    notion.send_provenance(conn, limit=1)
    sent = STATE["patches"][0]["body"]["properties"]
    check("the date, not a fictional midnight", len(sent["Met on"]["date"]["start"]), 10)

    print("\na rename leaves an empty option behind, and it is measured before removal:")
    # Renaming a label writes a NEW option and leaves the old one in every filter
    # dropdown. Deleting one deletes the value on every card inside it (§18), so
    # emptiness is counted from the pages themselves and never assumed.
    STATE["databases"][DB_ID]["properties"]["Source"] = {"select": {"options": [
        {"id": "s1", "name": "Wispr Flow call", "color": "blue"},
        {"id": "s2", "name": "Capture", "color": "yellow"},        # nothing in it
        {"id": "s3", "name": "Extracted", "color": "default"},     # a card sits here
    ]}}
    page = next(iter(STATE["pages"].values()))
    page["properties"]["Source"] = {"select": {"name": "Extracted"}}

    found = notion.stale_source_options()
    check("the empty leftover is named", found["stale"], ["Capture"])
    check("the one with a card in it is NOT", "Extracted" in found["stale"], False)
    check("and is reported as kept instead", found["kept"], ["Extracted"])
    check("with the count that saved it", found["held"]["Extracted"], 1)

    gone = notion.drop_source_options({"Capture"})
    check("it was removed", gone, ["Capture"])
    left = [o["name"] for o in
            STATE["databases"][DB_ID]["properties"]["Source"]["select"]["options"]]
    check("and every other option survived", left,
          ["Wispr Flow call", "Extracted"])
    check("ids intact, so nothing was recreated",
          [o.get("id") for o in
           STATE["databases"][DB_ID]["properties"]["Source"]["select"]["options"]],
          ["s1", "s3"])
    check("dropping nothing is a no-op", notion.drop_source_options(set()), [])


def test_edge_cases(conn):
    print("\na page added in Notion by hand is ignored, never adopted:")
    stray = new_id()
    STATE["pages"][stray] = {
        "object": "page", "id": stray, "url": "https://notion.so/stray",
        "archived": False, "database_id": DB_ID,
        "properties": {"Task": {"title": notion._text("Someone else's task")},
                       "Status": {"select": {"name": "To do"}}},
    }
    before = len(db.commitments_to_push(conn))
    stats = notion.pull(conn)
    check("counted as unlinked", stats["unlinked"], 1)
    check("no local row invented", len(db.commitments_to_push(conn)), before)

    print("\na page whose commitment is gone here:")
    rows = db.commitments_to_push(conn)
    victim = rows[-1]
    victim_page = victim["external_id"]
    with db.transaction(conn):
        db.delete_commitment(conn, int(victim["id"]))

    stats = notion.pull(conn)
    check("reported as orphaned", stats["orphaned"], 1)
    check("not archived without being asked", stats["archived"], 0)
    check("still live in Notion", STATE["pages"][victim_page]["archived"], False)

    stats = notion.pull(conn, prune=True)
    check("archived on --prune", stats["archived"], 1)
    check("gone from Notion", STATE["pages"][victim_page]["archived"], True)

    print("\na page deleted in Notion is reported, never deleted here:")
    rows = db.commitments_to_push(conn)
    gone = rows[0]
    STATE["pages"].pop(gone["external_id"])
    stats = notion.pull(conn)
    check("reported as missing", [m["id"] for m in stats["missing"]],
          [int(gone["id"])])
    check("kept locally", db.get_commitment(conn, int(gone["id"])) is not None, True)

    print("\nunlink — forget every page id, then rebuild:")
    with db.transaction(conn):
        cleared = db.clear_push_state(conn)
    check("links cleared", cleared, len(rows))
    check("no row has a page",
          any(r["external_id"] for r in db.commitments_to_push(conn)), False)
    STATE["pages"].clear()
    stats = notion.push(conn)
    check("recreated from scratch", stats["created"], len(rows))
    check("and nothing was updated", stats["updated"], 0)


def test_archive(conn):
    """§18 — Done for three days, then filed away.

    The two cases worth the most here: `ensure_archive_option` must not drop the
    options it is adding to (a select replaces the list it is sent, so a lost
    option takes every card sitting in it), and the sweep must never fight the
    human — a card dragged back out of Archive gets its three days over again
    rather than being re-filed on the next tick.
    """
    from datetime import datetime, timedelta, timezone

    print("\nan archive column is found by name, in this database's own spelling:")
    check("ours", notion.archive_option({"status_options": ["To do", "Archive"]}),
          "Archive")
    check("a synonym", notion.archive_option({"status_options": ["Done", "Archived"]}),
          "Archived")
    check("none at all", notion.archive_option({"status_options": ["To do", "Done"]}), "")

    print("\n  archived is still done, so it reads back rather than counting as junk:")
    filed = {"properties": {"Status": {"select": {"name": "Archive"}}}}
    check("reads as done", notion.read_status(filed), "done")
    check("and is known to be filed", notion.is_archived(filed), True)
    check("a plain done page is not", notion.is_archived(
        {"properties": {"Status": {"select": {"name": "Done"}}}}), False)

    print("\n  and a finished card never opens straight into it:")
    only_archive = {"status_prop": "Status", "status_type": "status",
                    "status_options": ["Not started", "Archive"]}
    check("done finds no home rather than the archive",
          notion.status_payload("done", only_archive), None)

    print("\n§22 — the Someday bucket:")
    parked = new_id()
    STATE["databases"][parked] = {"id": parked, "properties": {
        "Name": {"title": {}},
        "Status": {"status": {"options": [
            {"id": "p1", "name": "Not started", "color": "gray"},
            {"id": "p2", "name": "In progress", "color": "blue"},
            {"id": "p3", "name": "Done", "color": "green"}]}},
    }}
    got = notion.ensure_deferred_option(parked)
    check("the option is created", got["created"], True)
    check("named the way we spell it", got["option"], notion.DEFERRED_OPTION)
    names = [o["name"] for o in
             STATE["databases"][parked]["properties"]["Status"]["status"]["options"]]
    # It has to go FIRST, because option order is column order and the whole ask
    # was for it to be the leftmost column.
    check("and it goes first", names[0], notion.DEFERRED_OPTION)
    check("without dropping anything that was there", names,
          [notion.DEFERRED_OPTION, "Not started", "In progress", "Done"])
    check("existing ids survive, so no option was recreated",
          [o.get("id") for o in
           STATE["databases"][parked]["properties"]["Status"]["status"]["options"]][1:],
          ["p1", "p2", "p3"])
    check("it reports the position it actually got", got["position"], 1)
    check("so `first` is true", got["first"], True)
    check("and there is nothing to warn about", got["note"], "")
    again = notion.ensure_deferred_option(parked)
    check("a second call adds nothing", again["created"], False)
    check("and still finds it", again["option"], notion.DEFERRED_OPTION)

    print("\n  it is read back as OPEN work, never as unreadable:")
    check("Someday aliases to todo",
          notion.STATUS_ALIASES.get(notion.DEFERRED_OPTION.lower()), "todo")
    check("and is recognised as parked", notion.is_deferred(notion.DEFERRED_OPTION), True)
    check("while To do is not", notion.is_deferred("To do"), False)
    check("nor is Archive", notion.is_deferred(notion.ARCHIVE_OPTION), False)

    print("\n  NOTHING Ruger creates is ever put there:")
    # The guard that matters. Someday aliases to `todo`, so without it a board
    # whose only todo-ish option was Someday would park every new task on arrival.
    for label, options in (
        ("alongside the usual ones", [notion.DEFERRED_OPTION, "Not started",
                                      "In progress", "Done"]),
        ("Ruger's own vocabulary", [notion.DEFERRED_OPTION, "To do", "Done"]),
        ("hostile: the ONLY todo-ish option", [notion.DEFERRED_OPTION, "Done"]),
        ("hostile: with Archive only", [notion.DEFERRED_OPTION,
                                        notion.ARCHIVE_OPTION]),
    ):
        payload = notion.status_payload(
            "todo", {"status_prop": "Status", "status_type": "status",
                     "status_options": options})
        picked = (payload or {}).get("Status", {}).get("status", {}).get("name")
        check(f"todo never resolves to it ({label})",
              picked is not None and notion.is_deferred(picked), False)
    # And when there is genuinely nothing else, Status is omitted rather than
    # guessed: a card in the default column is recoverable.
    check("with no usable option it sends no Status at all",
          notion.status_payload("todo", {"status_prop": "Status",
                                         "status_type": "status",
                                         "status_options": [notion.DEFERRED_OPTION]}),
          None)

    print("\nensure_archive_option adds the option and keeps the ones it had:")
    theirs = new_id()
    STATE["databases"][theirs] = {"id": theirs, "properties": {
        "Name": {"title": {}},
        "Status": {"status": {"options": [
            {"id": "o1", "name": "Not started", "color": "gray"},
            {"id": "o2", "name": "In progress", "color": "blue"},
            {"id": "o3", "name": "Done", "color": "green"}]}},
    }}
    got = notion.ensure_archive_option(theirs)
    check("it says it created one", got["created"], True)
    check("named the way we spell it", got["option"], notion.ARCHIVE_OPTION)
    names = [o["name"] for o in
             STATE["databases"][theirs]["properties"]["Status"]["status"]["options"]]
    # The bug this pins: sending a partial option list to a select deletes the
    # rest, and every card sitting in a deleted option loses its status.
    check("nothing was dropped on the way", names,
          ["Not started", "In progress", "Done", "Archive"])
    check("ids were preserved, so no option was recreated",
          [o.get("id") for o in
           STATE["databases"][theirs]["properties"]["Status"]["status"]["options"]][:3],
          ["o1", "o2", "o3"])

    again = notion.ensure_archive_option(theirs)
    check("a second call adds nothing", again["created"], False)
    check("and still reports the option", again["option"], notion.ARCHIVE_OPTION)

    print("\n  Notion accepting the change is not evidence it applied it:")
    # Measured against a real workspace: a `status` property accepts an options
    # PATCH and applies it, and accepts a `groups` PATCH and silently ignores it.
    # Anything that answers 200 and changes nothing must raise, not report success.
    deaf = new_id()
    STATE["databases"][deaf] = {"id": deaf, "properties": {
        "Name": {"title": {}},
        "Status": {"status": {"options": [{"id": "x", "name": "Done"}]}}}}
    STATE["read_only"].add(deaf)
    try:
        notion.ensure_archive_option(deaf)
        check("a silent no-op raised", False, True)
    except notion.NotionError as exc:
        check("a silent no-op raised", "by hand in Notion" in str(exc), True)
    finally:
        STATE["read_only"].discard(deaf)

    print("\nthe sweep files what has been done long enough, and nothing else:")
    with db.transaction(conn):
        db.clear_push_state(conn)
    STATE["pages"].clear()
    notion.push(conn)
    rows = db.commitments_to_push(conn)
    old, fresh = rows[0], rows[1]
    # A third row that is finished but was never pushed. Archiving means moving
    # a card, and this one has none to move.
    with db.transaction(conn):
        never = db.insert_manual_commitment(conn, {
            "episode_id": int(old["episode_id"]), "event_id": None,
            "task": "Cancel the old Northwind trial", "task_norm": "cancel old trial",
            "direction": "mine", "owner": "me", "owner_norm": "me",
            "due_date": None, "occurred_at": "2026-08-03",
        })
    unpushed = db.get_commitment(conn, never)

    # Real `now`, offset backwards. A fixed date in the future would sit ahead of
    # the stamps `db.now()` writes, and the clock-restart assertion below would
    # compare the two and read backwards.
    now = datetime.now(timezone.utc)
    long_ago = (now - timedelta(days=9)).isoformat(timespec="seconds")
    yesterday = (now - timedelta(days=1)).isoformat(timespec="seconds")
    with db.transaction(conn):
        for row, when in ((old, long_ago), (fresh, yesterday), (unpushed, long_ago)):
            db.set_status(conn, int(row["id"]), "done")
            conn.execute("UPDATE commitments SET done_at = ? WHERE id = ?",
                         (when, int(row["id"])))

    STATE["patches"].clear()
    stats = notion.sweep(conn, days=3, dry_run=True, now=now)
    check("one card is old enough", stats["candidates"], 1)
    check("and it is the old one", stats["moved"][0]["id"], int(old["id"]))
    check("a dry run sends nothing", STATE["patches"], [])

    stats = notion.sweep(conn, days=3, now=now)
    check("it was filed", stats["archived"], 1)
    check("under the option this database offers", stats["option"], "Archive")
    check("one PATCH, to one page", len(STATE["patches"]), 1)
    sent = STATE["patches"][0]["body"]["properties"]
    check("and it carried only Status", list(sent), ["Status"])
    check("set to Archive", sent["Status"]["select"]["name"], "Archive")
    check("the page moved", status_of(STATE["pages"][old["external_id"]]), "Archive")
    check("stamped locally",
          bool(db.get_commitment(conn, int(old["id"]))["archived_at"]), True)
    check("the log says so", db.recent_events(conn, 1)[0]["action"], "archived")

    print("\n  yesterday's is left alone, and so is one that was never pushed:")
    check("still done, not archived",
          db.get_commitment(conn, int(fresh["id"]))["archived_at"], None)
    check("no card to move, so no attempt",
          db.get_commitment(conn, int(unpushed["id"]))["archived_at"], None)

    STATE["patches"].clear()
    STATE["requests"].clear()
    stats = notion.sweep(conn, days=3, now=now)
    check("re-running files nothing twice", stats["archived"], 0)
    check("and costs no HTTP at all", STATE["requests"], [])

    print("\n  the window is real elapsed time, so days=1 means 24 hours:")
    # Pinned because `days=1` is the setting someone reaches for when they want
    # "archive it tomorrow", and a refactor that rounded to calendar days would
    # file a card finished at 23:00 an hour later. 23h stays, 25h goes.
    def age(hours):
        with db.transaction(conn):
            conn.execute("UPDATE commitments SET done_at = ?, archived_at = NULL "
                         "WHERE id = ?",
                         ((now - timedelta(hours=hours)).isoformat(timespec="seconds"),
                          int(fresh["id"])))

    age(23)
    check("done 23 hours ago is not old enough",
          notion.sweep(conn, days=1, dry_run=True, now=now)["candidates"], 0)
    age(25)
    stats = notion.sweep(conn, days=1, now=now)
    check("done 25 hours ago is", stats["archived"], 1)
    check("and it is that card", stats["moved"][0]["id"], int(fresh["id"]))
    check("the page moved", status_of(STATE["pages"][fresh["external_id"]]), "Archive")
    # Hand `fresh` back un-archived: the checks below reuse it as the one card a
    # sweep should still be considering.
    age(23)
    STATE["pages"][fresh["external_id"]]["properties"]["Status"] = {
        "select": {"name": "Done"}}

    print("\n  zero days means off, not 'file everything today':")
    off = notion.sweep(conn, days=0, now=now)
    check("reported as off", off["off"], True)
    check("nothing considered", off["candidates"], 0)

    print("\n  a card with no Archive column to move to is refused, not forced:")
    saved = STATE["databases"][DB_ID]["properties"]["Status"]
    STATE["databases"][DB_ID]["properties"]["Status"] = {"select": {"options": [
        {"name": "To do"}, {"name": "In progress"}, {"name": "Done"}]}}
    with db.transaction(conn):
        conn.execute("UPDATE commitments SET done_at = ? WHERE id = ?",
                     (long_ago, int(fresh["id"])))
    STATE["patches"].clear()
    try:
        blocked = notion.sweep(conn, days=3, now=now)
        check("it says it is not ready", blocked["ready"], False)
        check("names the fix", "--setup" in blocked["note"], True)
        check("and moved nothing", STATE["patches"], [])
    finally:
        STATE["databases"][DB_ID]["properties"]["Status"] = saved

    print("\npull tracks the archive column by name, because it aliases to done:")
    page = STATE["pages"][fresh["external_id"]]
    page["properties"]["Status"] = {"select": {"name": "Archive"}}
    stats = notion.pull(conn)
    check("filed by hand, noticed here", stats["filed"], 1)
    check("without pretending the status moved", stats["changed"], 0)
    row = db.get_commitment(conn, int(fresh["id"]))
    check("still done locally", row["status"], "done")
    check("and now stamped", bool(row["archived_at"]), True)

    print("\n  dragging one back out restarts its three days:")
    page["properties"]["Status"] = {"select": {"name": "Done"}}
    stats = notion.pull(conn)
    check("noticed", stats["unfiled"], 1)
    row = db.get_commitment(conn, int(fresh["id"]))
    check("stamp cleared", row["archived_at"], None)
    # The bug this pins: keep the old done_at and the next tick re-files it, so
    # the drag undoes itself five minutes later and the board fights you.
    check("clock restarted", row["done_at"] > long_ago, True)
    STATE["patches"].clear()
    check("so the very next sweep leaves it alone",
          notion.sweep(conn, days=3, now=now)["archived"], 0)

    print("\n  and reopening a filed card clears everything:")
    page["properties"]["Status"] = {"select": {"name": "Archive"}}
    notion.pull(conn)
    check("filed again", bool(db.get_commitment(conn, int(fresh["id"]))["archived_at"]),
          True)
    page["properties"]["Status"] = {"select": {"name": "In progress"}}
    notion.pull(conn)
    row = db.get_commitment(conn, int(fresh["id"]))
    check("status came back", row["status"], "doing")
    check("no longer archived", row["archived_at"], None)
    check("and not done either", row["done_at"], None)

    print("\n  the counts split archived out:")
    summary = db.board_summary(conn)
    check("one filed away", summary["archived"], 1)
    check("which is still counted as done", summary["done"] >= 1, True)

    # Put the board back the way the tests after this one expect to find it:
    # every row open and pushed, no archive stamps, and the scratch row gone.
    # The count matters — `pull`'s FORGET_LIMIT guard is a fraction of the board,
    # so an extra row left behind here changes what a later test measures.
    with db.transaction(conn):
        db.delete_commitment(conn, never)
        for row in db.commitments_to_push(conn):
            db.set_status(conn, int(row["id"]), "todo")
        db.clear_push_state(conn)
    STATE["pages"].clear()
    notion.push(conn)
    check("board restored for the tests that follow",
          all(r["external_id"] and not r["archived_at"]
              for r in db.commitments_to_push(conn)), True)


def test_transport(conn):
    print("\ntransport — the failures worth retrying:")
    STATE["fail_next"] = (429, {"Retry-After": "0"})
    who = notion.whoami()
    check("429 is retried, not raised", who["workspace"], "Test workspace")

    STATE["fail_next"] = (503, {})
    check("503 is retried too", notion.whoami()["name"], "Ruger test")

    print("\n  and the ones that must not be retried:")
    STATE["fail_next"] = (400, {})
    try:
        notion.whoami()
        check("400 raised", False, True)
    except notion.NotionError as exc:
        check("400 surfaces its message", "slow down" in str(exc), True)

    print("\n  a missing token fails before any request:")
    saved = config.NOTION_TOKEN
    config.NOTION_TOKEN = ""
    try:
        notion.whoami()
        check("raised", False, True)
    except notion.NotionError as exc:
        check("says where to get one", "my-integrations" in str(exc), True)
    config.NOTION_TOKEN = saved

    print("\n  a missing database is a clear error, not a crash:")
    saved_db = config.NOTION_DB
    config.NOTION_DB = ""
    try:
        notion.push(conn)
        check("raised", False, True)
    except notion.NotionError as exc:
        check("names the fix", "notion setup" in str(exc), True)
    config.NOTION_DB = saved_db


def test_schema_and_pagination(conn):
    print("\nensure_schema — adopt a database that already exists:")
    thin = new_id()
    STATE["databases"][thin] = {"id": thin, "properties": {
        "Task": {"title": {}},
        # Already renamed and recoloured by hand: must survive untouched.
        "Status": {"select": {"options": [{"name": "Shipped", "color": "pink"}]}},
    }}
    added = notion.ensure_schema(thin)
    check("added the missing ones", "Owner" in added and "Ruger ID" in added, True)
    check("never tries to add a second title", "Task" in added, False)
    check("left the existing Status alone",
          STATE["databases"][thin]["properties"]["Status"]["select"]["options"][0]["name"],
          "Shipped")
    check("a second call adds nothing", notion.ensure_schema(thin), [])

    print("\n  a renamed title column is detected and used:")
    STATE["title_prop"] = "Name"
    check("found", notion.title_property(DB_ID), "Name")
    STATE["creates"].clear()
    with db.transaction(conn):
        db.clear_push_state(conn)
    STATE["pages"].clear()
    notion.push(conn)
    sent = STATE["creates"][0]["properties"]
    check("push used the real title column", "Name" in sent, True)
    check("and not the assumed one", "Task" in sent, False)
    STATE["title_prop"] = "Task"

    print("\nall_pages follows pagination:")
    saved = notion.PAGE_SIZE
    notion.PAGE_SIZE = 1
    try:
        check("every page came back", len(notion.all_pages(DB_ID)), len(STATE["pages"]))
    finally:
        notion.PAGE_SIZE = saved


def test_adopted_database(conn):
    """The shape a real Notion task template gives you, which is not ours.

    Title called "Name", Status a real `status` column whose options cannot be
    created over the API. Assuming our own shape here is a 400 per page.
    """
    print("\nadopting a database built by hand in Notion:")
    theirs = new_id()
    STATE["databases"][theirs] = {"id": theirs, "properties": {
        "Name": {"title": {}},
        "Status": {"status": {"options": [
            {"name": "Not started"}, {"name": "In progress"}, {"name": "Done"}]}},
        "Assign": {"people": {}},
    }}

    profile = notion.board_profile(theirs)
    check("title column found", profile["title"], "Name")
    check("status column found", profile["status_prop"], "Status")
    check("and its real type", profile["status_type"], "status")
    check("with its own vocabulary", profile["status_options"],
          ["Not started", "In progress", "Done"])

    print("\n  local status maps onto options that actually exist:")
    check("todo -> Not started, in status shape",
          notion.status_payload("todo", profile),
          {"Status": {"status": {"name": "Not started"}}})
    check("doing -> In progress",
          notion.status_payload("doing", profile)["Status"]["status"]["name"],
          "In progress")
    check("done -> Done",
          notion.status_payload("done", profile)["Status"]["status"]["name"], "Done")

    print("\n  a column with no usable option is skipped, not forced:")
    check("no status column at all",
          notion.status_payload("todo", {"status_prop": "", "status_type": ""}), None)
    check("options we cannot interpret",
          notion.status_payload("todo", {"status_prop": "Status",
                                         "status_type": "status",
                                         "status_options": ["Icebox", "Shipped"]}),
          None)

    print("\n  ensure_schema fills the gaps and leaves theirs alone:")
    added = notion.ensure_schema(theirs)
    props = STATE["databases"][theirs]["properties"]
    check("Ruger ID added", "Ruger ID" in added, True)
    check("Status left as their status type", props["Status"].get("status") is not None, True)
    check("their people column untouched", "Assign" in props, True)
    check("no second title added", "Task" in props, False)

    print("\n  and a real push fits itself to that database:")
    saved_db = config.NOTION_DB
    config.NOTION_DB = theirs
    STATE["creates"].clear()
    with db.transaction(conn):
        db.clear_push_state(conn)
    try:
        stats = notion.push(conn)
        check("nothing failed", stats["failed"], 0)
        sent = STATE["creates"][0]["properties"]
        check("used their title column", "Name" in sent, True)
        check("not ours", "Task" in sent, False)

        # Every card must open in the column matching its own local status,
        # spelled the way *this* database spells it.
        theirs_for = {"todo": "Not started", "doing": "In progress", "done": "Done"}
        opened = {c["properties"]["Ruger ID"]["number"]:
                  c["properties"]["Status"]["status"]["name"]
                  for c in STATE["creates"]}
        expected = {int(r["id"]): theirs_for[r["status"]]
                    for r in db.commitments_to_push(conn)}
        check("every card opened in the right column", opened, expected)
        check("and only ever in an option that exists",
              set(opened.values()) <= set(profile["status_options"]), True)
    finally:
        config.NOTION_DB = saved_db


def test_create_database():
    print("\ncreate_database:")
    created = notion.create_database(
        f"https://notion.so/Work-{PARENT_ID.replace('-', '')}", "Ruger — commitments")
    check("returns an id", bool(created["id"]), True)
    props = STATE["databases"][created["id"]]["properties"]
    check("has the full schema", set(props) >= set(notion.SCHEMA), True)
    check("mine is purple, theirs is green (D3 survives the trip)",
          [o["color"] for o in props["Direction"]["select"]["options"]],
          ["purple", "green"])

    try:
        notion.create_database("not a notion url")
        check("bad parent raised", False, True)
    except notion.NotionError as exc:
        check("bad parent rejected", "parent page id" in str(exc), True)

    print("\nshared_pages:")
    pages = notion.shared_pages()
    check("lists what the integration can see", pages[0]["title"], "Work")


def main() -> None:
    reset_state()
    notion.GAP = 0.0            # no need to be polite to a fake

    inbox = Path(os.environ["PKM_INBOX"])
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / "weekly.md").write_text(NOTE, encoding="utf-8")

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    notion.API = f"http://127.0.0.1:{httpd.server_address[1]}/v1"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    print(f"fake notion on {notion.API}\n")

    try:
        with closing(db.connect()) as conn:
            sync.run_sync(conn, extract_fn=fake_extract, inbox_path=inbox)
            check("fixture built", len(db.commitments_to_push(conn)), 3)

            test_id_parsing()
            test_property_mapping()
            test_status_reading()
            test_push_and_pull(conn)
            test_archive(conn)
            test_dependencies(conn)
            test_provenance(conn)
            test_edge_cases(conn)
            test_transport(conn)
            test_schema_and_pagination(conn)
            test_adopted_database(conn)
            test_create_database()

            print("\nevery request carried auth and a pinned API version:")
            check("requests made", len(STATE["requests"]) > 20, True)
    finally:
        httpd.shutdown()
        httpd.server_close()

    print(f"\nOK — {PASSES['n']} assertions. Content goes out, status comes back, "
          f"and neither direction overwrites the other.")


if __name__ == "__main__":
    main()
