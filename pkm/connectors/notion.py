"""Push commitments to a Notion database, and read status back.

Ruger's job ends at a commitment that survived the verbatim-quote check. Where
you *work* that list is a separate question, and a Notion database is a better
board than anything this repo should build: it already has views, filters,
mobile, reminders and sharing.

So this is a two-way sync where each direction owns different fields:

    push   local content  ->  Notion    task, owner, direction, due, evidence
    pull   Notion status  ->  local     which column the human dragged it to

Status is written exactly **once**, when the page is created. After that Notion
owns it. A push that re-sent status would undo the drag you just did, which is
the same class of mistake `sync.reextract_episode` exists to avoid: an automated
refresh must never quietly discard human work.

Nothing here is on the ingest path, so a Notion outage cannot stop a meeting
being extracted. The local database stays the source of truth for content, and
the Notion database is derived from it and rebuildable.
"""

from __future__ import annotations

import json
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from .. import config, db, provenance

API = "https://api.notion.com/v1"

# Pinned deliberately. Later API versions split a database into "data sources"
# and change the shape of a page's `parent`, so the version is part of the
# contract this file implements, not an incidental header. Bump it and the
# create/query calls need revisiting together.
VERSION = "2022-06-28"

TIMEOUT = 30.0
PAGE_SIZE = 100

# Notion allows roughly three requests a second and answers 429 above that.
# A gap this size keeps a push of a few hundred tasks inside the budget without
# needing the retry path at all.
GAP = 0.34
MAX_RETRIES = 4

# A single rich_text item caps at 2000 characters.
TEXT_LIMIT = 2000

TITLE_PROP = "Task"
ID_PROP = "Ruger ID"
STATUS_PROP = "Status"

# §21. The tag axes, as they read on a Notion card. Capitalised because these are
# column headings a person looks at, while the stored values stay lowercase.
AREA_PROP = "Area"
TYPE_PROP = "Type"
PRIORITY_PROP = "Priority"
PROJECT_PROP = "Project"
TAG_PROPS = {"area": AREA_PROP, "type": TYPE_PROP, "priority": PRIORITY_PROP,
             "project": PROJECT_PROP}

STATUS_TO_NOTION = {"todo": "To do", "doing": "In progress", "done": "Done"}

# §18. Where a finished card goes once it has stopped being interesting. This is
# a Status option, not a fourth local status: locally an archived commitment is
# simply done, with an `archived_at` stamp, which is why the aliases below fold
# it back to `done` when it is read.
ARCHIVE_OPTION = "Archive"
ARCHIVE_NAMES = {"archive", "archived", "filed"}

# §22. Work that is real but not urgent: do it when the opportunity turns up.
# "Someday" is the GTD term for exactly this bucket and it is one word, which a
# column header needs. NOT "Backlog" — `STATUS_ALIASES` already folds that to
# todo, so the two would be indistinguishable on the way back in.
#
# Locally a deferred commitment is simply `todo` with a `deferred_at` stamp, for
# the same reason Archive is not a fourth status: `commitments.status` has a
# CHECK and widening one means rebuilding the table under a live database.
#
# **Nothing Ruger creates is ever put here.** It is a bucket the human fills by
# hand; see the guard in `status_payload`.
DEFERRED_OPTION = "Someday"
DEFERRED_NAMES = {"someday", "some day", "later", "eventually", "opportunistic",
                  "when i can"}

# §23. Somebody else's promise. One stand-up puts ten of them on the board and
# they arrive in the same column as your own work, which is where a list stops
# being read. So they are filed here on the way in, from `direction = 'theirs'` —
# a fact extraction already decided and stored, not a tag re-guessed every run.
#
# Locally it is a `dependency_at` stamp on a row that stays `todo`, the third
# time for the same reason: the status CHECK cannot be widened under a live
# database.
#
# "Blocked" is deliberately NOT one of the names below. Your own task can be
# blocked — on a decision, on a build, on nothing in particular — and folding
# that column in here would quietly file your work as somebody else's.
DEPENDENCY_OPTION = "Dependency"
DEPENDENCY_NAMES = {"dependency", "dependencies", "waiting on", "waiting for",
                    "waiting", "waiting on them"}

# How long a card sits in Done before it is filed away.
ARCHIVE_AFTER_DAYS = 3

# Read back generously: renaming a column in Notion is a normal thing to do, and
# it must not silently stop status syncing. Anything unrecognised is left alone.
STATUS_ALIASES = {
    "to do": "todo", "todo": "todo", "to-do": "todo", "not started": "todo",
    "backlog": "todo", "open": "todo", "next": "todo", "inbox": "todo",
    "in progress": "doing", "doing": "doing", "in-progress": "doing",
    "wip": "doing", "started": "doing", "active": "doing",
    "done": "done", "complete": "done", "completed": "done", "shipped": "done",
    "closed": "done",
    # Archived is still done. Without these three a card this very code moved
    # into Archive would read back as unrecognised and be counted `unreadable`
    # forever, which is the feature reporting itself as broken.
    "archive": "done", "archived": "done", "filed": "done",
    # §22. Deferred work is still OPEN work, so it folds to todo — otherwise
    # `pull` would count every parked card as `unreadable` forever and the
    # feature would report itself as broken. The distinction survives in
    # `deferred_at`, tracked by option name, exactly as Archive is.
    "someday": "todo", "some day": "todo", "later": "todo",
    "eventually": "todo", "opportunistic": "todo", "when i can": "todo",
    # §23. A dependency is open work too — it is just not yours. Same reasoning:
    # without these, every card this code files would read back as unrecognised
    # and be counted `unreadable` on every pull.
    "dependency": "todo", "dependencies": "todo", "waiting on": "todo",
    "waiting for": "todo", "waiting": "todo", "waiting on them": "todo",
}

# D3's mine/theirs survives the trip as Notion's own chip colours.
SCHEMA = {
    TITLE_PROP: {"title": {}},
    STATUS_PROP: {"select": {"options": [
        # §22 first, because option order is column order in a board view and
        # the parked bucket belongs at the left edge where it is glanced at
        # rather than worked through.
        {"name": DEFERRED_OPTION, "color": "purple"},
        # §23 next, and to the LEFT of your own work: the point of the column is
        # that you can see it without reading through it. Brown because the two
        # colours that would read better are taken and mean something else —
        # green is Done and red is overdue — and a bucket you glance at must not
        # be the loudest thing on the board.
        {"name": DEPENDENCY_OPTION, "color": "brown"},
        {"name": "To do", "color": "default"},
        {"name": "In progress", "color": "blue"},
        {"name": "Done", "color": "green"},
        {"name": ARCHIVE_OPTION, "color": "gray"},
    ]}},
    "Direction": {"select": {"options": [
        {"name": "Mine", "color": "purple"},
        {"name": "Theirs", "color": "green"},
    ]}},
    "Owner": {"rich_text": {}},
    "Due": {"date": {}},
    "Raised": {"number": {"format": "number"}},
    "Evidence": {"rich_text": {}},
    "Meeting": {"rich_text": {}},
    "Met on": {"date": {}},
    # §24. Where the note came in from, which used to be a two-value column
    # ("Extracted" or not) and now names the actual route. Options are declared
    # for the colours only: a `select` — unlike a `status` — creates a missing
    # option on first write, so a card is never blocked on this list being
    # current. "Extracted" stays out on a new board and stays valid on an old
    # one, where cards still sit in it until the §24 backfill runs.
    "Source": {"select": {"options": [
        {"name": provenance.VIA["wispr"], "color": "blue"},
        {"name": provenance.VIA["telegram"], "color": "green"},
        {"name": provenance.VIA["menubar"], "color": "purple"},
        {"name": provenance.VIA["board"], "color": "pink"},
        {"name": provenance.VIA["cli"], "color": "brown"},
        {"name": provenance.VIA["capture"], "color": "yellow"},
        {"name": provenance.VIA["inbox"], "color": "default"},
        {"name": provenance.VIA["hand"], "color": "orange"},
    ]}},
    # §21. `select` rather than `multi_select`: each axis holds at most one value,
    # and a single select is what Notion can group a board view by. Unlike
    # `status`, a select's options CAN be created over the API, so these arrive
    # fully populated and need no manual step — the opposite of ensure_archive_option.
    #
    # The option lists here mirror pkm/prompts/tags.md. They are not read from it:
    # colours are a Notion concern with no place in a vocabulary a human edits,
    # and a value added to the file still works because Notion creates a missing
    # select option on first write. `pkm notion setup` reports any drift.
    AREA_PROP: {"select": {"options": [
        {"name": "work", "color": "blue"},
        {"name": "personal", "color": "yellow"},
    ]}},
    TYPE_PROP: {"select": {"options": [
        {"name": "content", "color": "purple"},
        {"name": "research", "color": "brown"},
        {"name": "ops", "color": "gray"},
        {"name": "positioning", "color": "pink"},
    ]}},
    PRIORITY_PROP: {"select": {"options": [
        {"name": "P0", "color": "red"},
        {"name": "P1", "color": "orange"},
        {"name": "P2", "color": "default"},
    ]}},
    # §26. Declared with NO options, unlike the three above. A project list is a
    # picture of current work that a human edits in tags.md, and a select creates
    # a missing option on first write — so pinning colours here would mean editing
    # code every time a project starts. Notion picks the colours.
    PROJECT_PROP: {"select": {}},
    ID_PROP: {"number": {"format": "number"}},
}


class NotionError(Exception):
    """Anything that stopped a sync. Message is safe to show a user."""


# --- transport ---------------------------------------------------------------


def _token() -> str:
    token = (config.NOTION_TOKEN or "").strip()
    if not token:
        raise NotionError(
            "no Notion token. Create an internal integration at "
            "notion.so/my-integrations, then set PKM_NOTION_TOKEN."
        )
    return token


def _request(method: str, path: str, payload: dict | None = None,
             *, base: str | None = None) -> dict:
    """One Notion call, with backoff for the two failures worth retrying.

    429 is expected under normal use and carries `Retry-After`; 5xx is a bad
    minute at Notion's end. Everything else is a bug in our request and is
    raised straight away rather than hammered.
    """
    url = f"{(base or API).rstrip('/')}{path}"
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {_token()}",
        "Notion-Version": VERSION,
        "Accept": "application/json",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"

    last = ""
    for attempt in range(MAX_RETRIES):
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
                return json.loads(res.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            detail = _error_message(raw) or raw[:200]
            if exc.code == 401:
                raise NotionError(
                    "Notion rejected the token (401). Check PKM_NOTION_TOKEN."
                ) from exc
            if exc.code == 404:
                raise NotionError(
                    f"Notion says that object does not exist, or the integration "
                    f"has not been given access to it (404). {detail}"
                ) from exc
            if exc.code == 429 or exc.code >= 500:
                last = f"{exc.code}: {detail}"
                wait = _retry_after(exc) or (GAP * (2 ** attempt))
                if attempt == MAX_RETRIES - 1:
                    break
                time.sleep(min(wait, 10.0))
                continue
            raise NotionError(f"Notion {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            last = f"could not reach Notion: {exc.reason}"
            if attempt == MAX_RETRIES - 1:
                break
            time.sleep(GAP * (2 ** attempt))
        except json.JSONDecodeError as exc:
            raise NotionError(f"Notion sent a non-JSON reply: {exc}") from exc

    raise NotionError(f"Notion is not answering. Last error: {last}")


def _error_message(raw: str) -> str:
    try:
        return " ".join(str(json.loads(raw).get("message", "")).split())[:300]
    except (json.JSONDecodeError, AttributeError):
        return ""


def _retry_after(exc: urllib.error.HTTPError) -> float:
    try:
        return float(exc.headers.get("Retry-After") or 0)
    except (TypeError, ValueError):
        return 0.0


# --- property mapping --------------------------------------------------------


def _text(value: str | None) -> list:
    """A rich_text / title payload, truncated to Notion's per-item limit."""
    body = " ".join(str(value or "").split())
    if not body:
        return []
    if len(body) > TEXT_LIMIT:
        body = body[: TEXT_LIMIT - 1] + "…"
    return [{"type": "text", "text": {"content": body}}]


def _date(value: str | None) -> dict | None:
    value = (value or "").strip()
    return {"start": value} if value else None


def source_option(row: sqlite3.Row | dict) -> str:
    """Which route this card came in by, spelled for the Source column (§24).

    A task typed into the board has no note and no route, so `origin` answers it.
    Everything else prefers the recorded `via` and falls back to what the note's
    id proves — never to a guess, so a capture from before routes were recorded
    reads as "Capture" rather than claiming a device.
    """
    row = dict(row)
    route = provenance.normalise(row.get("via")) or provenance.infer(
        row.get("episode_external_id"), row.get("kind"), row.get("origin"))
    return provenance.label(route) or provenance.VIA["inbox"]


def provenance_properties(row: sqlite3.Row | dict) -> dict:
    """The two fields that say when a note happened and where it came from.

    Split out of `content_properties` because the §24 backfill sends exactly
    these and nothing else: 120 cards already existed when the fields arrived,
    and a `push --resend` to fill them in would rewrite every content property
    and revert anything renamed in Notion (§12). Same reasoning as `send_tags`.
    """
    row = dict(row)
    return {
        # The clock time when we have it, the calendar date when we do not. A
        # Notion date property stores either, so the column stays sortable and a
        # card that only ever knew a date is not given a fictional 00:00.
        "Met on": {"date": _date(row.get("captured_at") or row.get("meeting_date"))},
        "Source": {"select": {"name": source_option(row)}},
    }


def content_properties(row: sqlite3.Row | dict) -> dict:
    """Everything push owns. Deliberately excludes Status (Notion owns that)."""
    row = dict(row)
    quote = row.get("quote") or ""
    return {
        TITLE_PROP: {"title": _text(row.get("task"))},
        "Direction": {"select": {"name": "Mine" if row.get("direction") == "mine"
                                 else "Theirs"}},
        "Owner": {"rich_text": _text(row.get("owner"))},
        "Due": {"date": _date(row.get("due_date"))},
        "Raised": {"number": int(row.get("mention_count") or 1)},
        # D5: the evidence travels with the task, so a wrong extraction is still
        # obvious at a glance in its new home.
        "Evidence": {"rich_text": _text(
            f"“{quote}”" + (f" — {row['speaker']}" if row.get("speaker") else "")
            if quote else ""
        )},
        "Meeting": {"rich_text": _text(row.get("meeting"))},
        # §24. `Met on` and `Source` live in one place now, because the backfill
        # sends them on their own and two copies would drift.
        **provenance_properties(row),
        ID_PROP: {"number": int(row["id"])},
        # §21. `{"select": None}` is how Notion clears a select, and it is the
        # right payload for an untagged row: an omitted key would leave whatever
        # the card already had, which on a resend would make a tag you removed
        # locally reappear.
        **{prop: {"select": ({"name": row.get(axis)} if row.get(axis) else None)}
           for axis, prop in TAG_PROPS.items()},
    }


def fit(properties: dict, profile: dict) -> dict:
    """Drop any property this database does not have.

    Push is O(board), so one unknown property name is a 400 on *every* card. The
    board this was first pointed at predates the tag columns (§21), and a person
    who has not run `pkm notion setup` again should get cards without tags, not
    no cards at all — the same trade `status_payload` makes when no option
    matches: landing incomplete is recoverable, never arriving is not.

    An empty `properties` list in the profile means "unknown, send everything",
    which is what `--dry-run` produces since it never reads the database.
    """
    known = set(profile.get("properties") or ())
    if not known:
        return dict(properties)
    title = profile.get("title") or TITLE_PROP
    return {name: value for name, value in properties.items()
            if name in known or name == title}


def page_body(row: sqlite3.Row | dict) -> list:
    """Blocks written once, when the page is created.

    The quote goes in the body as well as the property so the page reads as a
    record of what was actually said, not just a task someone typed.
    """
    row = dict(row)
    blocks = []
    if row.get("quote"):
        blocks.append({
            "object": "block", "type": "quote",
            "quote": {"rich_text": _text(row["quote"])},
        })
    else:
        blocks.append({
            "object": "block", "type": "paragraph",
            "paragraph": {"rich_text": _text(
                "Added by hand in Ruger. Nobody said this in a meeting, so it "
                "carries no quote."
            )},
        })

    # §24. Who said it, then when it was said, by what route, in which note, with
    # whom. The old line was speaker · meeting · date, which could not answer
    # "what was this conversation" without opening the transcript — the question
    # that prompted all of this.
    trail = " · ".join(filter(None, [
        row.get("speaker"), provenance.describe(row),
    ]))
    blocks.append({
        "object": "block", "type": "paragraph",
        "paragraph": {"rich_text": _text(trail or "Source unknown")},
    })
    return blocks


def append_subtasks(page_id: str, texts: list[str]) -> list[str]:
    """Append to-do blocks to a page body. Returns the new block ids, in order.

    §13: steps live in the page body rather than as sub-item relations, because
    sub-items must be enabled on the database and the API cannot enable them —
    the same class of assumption that put seven untitled cards on the first live
    board. A checklist works on any database, including a stock template.

    This appends. It never rewrites the body, so a step you added in Notion by
    hand is not disturbed.
    """
    children = [{"object": "block", "type": "to_do",
                 "to_do": {"rich_text": _text(t), "checked": False}}
                for t in texts if str(t or "").strip()]
    if not children:
        return []
    result = _request("PATCH", f"/blocks/{page_id}/children", {"children": children})
    return [b.get("id", "") for b in result.get("results", [])]


def _prop(page: dict, name: str) -> dict:
    return (page.get("properties") or {}).get(name) or {}


def read_status_name(page: dict) -> str:
    """The Status option exactly as Notion spells it, before any aliasing.

    Needed as well as `read_status` because Archive collapses to `done` on the
    way in (§18) and the two cases have to be told apart: a card sitting in
    Archive must not be swept again, and a card dragged out of it must start its
    three days over.
    """
    prop = _prop(page, STATUS_PROP)
    chosen = prop.get("select") or prop.get("status") or {}
    return ((chosen or {}).get("name") or "").strip()


def read_status(page: dict) -> str | None:
    """Which local status a Notion page is sitting in, if we can tell."""
    return STATUS_ALIASES.get(read_status_name(page).lower())


def is_archived(page_or_name: dict | str) -> bool:
    name = (page_or_name if isinstance(page_or_name, str)
            else read_status_name(page_or_name))
    return name.strip().lower() in ARCHIVE_NAMES


def is_deferred(page_or_name: dict | str) -> bool:
    """Is this option (or page) sitting in the §22 parked bucket?

    By name, never by status: Someday aliases to `todo`, so `read_status` cannot
    tell a parked card from an ordinary one. Same reason `is_archived` exists.
    """
    name = (page_or_name if isinstance(page_or_name, str)
            else read_status_name(page_or_name))
    return name.strip().lower() in DEFERRED_NAMES


def is_dependency(page_or_name: dict | str) -> bool:
    """Is this option (or page) sitting in the §23 someone-else column?

    By name, for the third time and the same reason: Dependency aliases to `todo`
    on the way in, so `read_status` cannot tell it from Not started. See
    `is_archived` and `is_deferred`.
    """
    name = (page_or_name if isinstance(page_or_name, str)
            else read_status_name(page_or_name))
    return name.strip().lower() in DEPENDENCY_NAMES


def archive_option(profile: dict) -> str:
    """This database's own word for the archive column, or '' if it has none."""
    for option in profile.get("status_options") or []:
        if option.strip().lower() in ARCHIVE_NAMES:
            return option
    return ""


def dependency_option(profile: dict) -> str:
    """This database's own word for the dependency column, or '' if it has none."""
    for option in profile.get("status_options") or []:
        if is_dependency(option):
            return option
    return ""


def dependency_payload(profile: dict) -> dict | None:
    """The Status write that files a card under Dependency, in this board's shape.

    None when the board has no such option, and every caller then falls back to
    the ordinary status: a card that lands in Not started is a card you can move,
    and a card that 400'd never arrived at all. Same trade as `status_payload`.
    """
    prop, kind = profile.get("status_prop"), profile.get("status_type")
    option = dependency_option(profile)
    if not prop or not kind or not option:
        return None
    return {prop: {kind: {"name": option}}}


def read_ruger_id(page: dict) -> int | None:
    value = _prop(page, ID_PROP).get("number")
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# --- setup -------------------------------------------------------------------


def whoami() -> dict:
    """Prove the token works without writing anything."""
    bot = _request("GET", "/users/me")
    owner = ((bot.get("bot") or {}).get("owner") or {}).get("user") or {}
    return {
        "name": bot.get("name") or "(unnamed integration)",
        "workspace": (bot.get("bot") or {}).get("workspace_name") or "",
        "user": owner.get("name") or "",
    }


def shared_pages(limit: int = 25) -> list[dict]:
    """Pages the integration can see. Empty means nothing was shared with it."""
    found = _request("POST", "/search", {
        "filter": {"value": "page", "property": "object"},
        "page_size": min(limit, PAGE_SIZE),
    })
    pages = []
    for item in found.get("results", []):
        if item.get("object") != "page":
            continue
        title = ""
        for prop in (item.get("properties") or {}).values():
            if prop.get("type") == "title":
                title = "".join(t.get("plain_text", "") for t in prop.get("title", []))
                break
        pages.append({"id": item.get("id"), "title": title or "(untitled)",
                      "url": item.get("url")})
    return pages


def create_database(parent_page_id: str, title: str = "Ruger — commitments") -> dict:
    """Create the board. Returns {'id', 'url'}."""
    parent = config.notion_id(parent_page_id)
    if not parent:
        raise NotionError("need a parent page id to create the database in")
    created = _request("POST", "/databases", {
        "parent": {"type": "page_id", "page_id": parent},
        "title": _text(title),
        "description": _text(
            "Pushed by Ruger from meeting notes. Move a card between Status "
            "options and `pkm pull` brings that back."
        ),
        "properties": SCHEMA,
    })
    return {"id": created.get("id", ""), "url": created.get("url", "")}


def ensure_schema(database_id: str) -> list[str]:
    """Add any missing property to an existing database. Returns what it added.

    Lets you point Ruger at a database you already have rather than only one it
    created. Existing properties are never modified, so a Status column you have
    renamed or recoloured survives.
    """
    database_id = config.notion_id(database_id)
    current = _request("GET", f"/databases/{database_id}")
    have = set((current.get("properties") or {}).keys())

    missing = {name: spec for name, spec in SCHEMA.items() if name not in have}
    # The title property always exists under some name; never try to add one.
    missing.pop(TITLE_PROP, None)
    if not missing:
        return []
    _request("PATCH", f"/databases/{database_id}", {"properties": missing})
    return sorted(missing)


def _status_spec(database_id: str) -> tuple[str, str, dict]:
    """The Status column exactly as Notion stores it: name, type, raw spec."""
    props = (_request("GET", f"/databases/{database_id}").get("properties") or {})
    chosen: tuple[str, str, dict] | None = None
    for name, spec in props.items():
        kind = spec.get("type")
        if kind not in ("status", "select"):
            continue
        if name == STATUS_PROP:
            chosen = (name, kind, spec.get(kind) or {})
        elif chosen is None and kind == "status":
            chosen = (name, kind, spec.get(kind) or {})
    if not chosen:
        raise NotionError(
            "that database has no Status column, so there is nowhere to archive "
            "to. Add a Status or Select property called Status in Notion."
        )
    return chosen


def ensure_archive_option(database_id: str | None = None) -> dict:
    """Make sure the board has somewhere to file finished work (§18).

    Notion's documentation says a `status` property cannot be edited over the
    API. Measured against a real workspace on 2026-08-06 that is only half true:
    **adding an option is accepted and applied; moving it between groups is
    accepted and silently ignored.** So this adds the option and then *reads the
    database back* to find out what actually happened, rather than believing the
    200 — the same rule the providers follow for a schema that was requested but
    perhaps not honoured.

    Returns {'option', 'created', 'group', 'grouped', 'note'}. `grouped` is False
    when Notion filed the new option under an unfinished group, which is cosmetic
    but visible: on a grouped board view the archive would sit next to To-do.
    Nothing here can fix that, so it is reported instead of hidden.
    """
    database_id = config.notion_id(database_id) or _database()
    prop, kind, spec = _status_spec(database_id)

    existing = next((o.get("name", "") for o in spec.get("options") or []
                     if is_archived(o.get("name", ""))), "")
    created = False
    if not existing:
        # Send the options back before adding to them. A select **replaces** the
        # list it is given, so an option omitted here is deleted, and every card
        # sitting in it loses its status. Identify by id where there is one and
        # by name otherwise; never drop an entry for want of a field.
        options = [{k: v for k, v in (("id", o.get("id")), ("name", o.get("name")),
                                      ("color", o.get("color"))) if v}
                   for o in spec.get("options") or []]
        _request("PATCH", f"/databases/{database_id}", {"properties": {
            prop: {kind: {"options": options + [{"name": ARCHIVE_OPTION,
                                                 "color": "gray"}]}}}})
        prop, kind, spec = _status_spec(database_id)
        existing = next((o.get("name", "") for o in spec.get("options") or []
                         if is_archived(o.get("name", ""))), "")
        if not existing:
            raise NotionError(
                f"Notion accepted the change but the {prop} column still has no "
                f"{ARCHIVE_OPTION} option. Add one by hand in Notion: open the "
                f"{prop} property, then Edit property, then + Add option."
            )
        created = True

    group, grouped = "", True
    if kind == "status":
        by_id = {o.get("id"): o.get("name", "") for o in spec.get("options") or []}
        for candidate in spec.get("groups") or []:
            if any(is_archived(by_id.get(oid, ""))
                   for oid in candidate.get("option_ids") or []):
                group = candidate.get("name", "")
                break
        # Notion decides which group a new option lands in and will not let the
        # API move it. Anything that is not the completed group reads wrong.
        grouped = STATUS_ALIASES.get(group.strip().lower()) == "done" if group else True

    note = ""
    if not grouped:
        note = (f"Notion put “{existing}” in the “{group}” group. Drag it into "
                f"“Complete” in the {prop} property to keep the board tidy — the "
                f"API cannot move it, and nothing else depends on it.")
    return {"option": existing, "created": created, "group": group,
            "grouped": grouped, "note": note, "property": prop, "type": kind}


def ensure_deferred_option(database_id: str | None = None) -> dict:
    """Give the board a parked bucket, and try to put it first (§22).

    Adding a Status option works over the API — measured, against Notion's own
    documentation saying otherwise (§18). **Position is the open question**, and
    it differs by property type:

      - a `select` stores a flat ordered list, and a board view groups in that
        order, so sending the list with this option at the front should place it
        at the left edge;
      - a `status` stores options *and* groups, and a `groups` PATCH is accepted
        and silently ignored. Column order there follows the groups, so the API
        very likely cannot move it.

    So this asks, then **reads the database back and reports the position it
    actually got** rather than believing the 200. `first` is False when the
    option did not land at the front, and `note` says what to drag. Claiming a
    success the board does not show would be worse than saying so.

    Returns {'option', 'created', 'first', 'position', 'options', 'note',
             'property', 'type'}.
    """
    database_id = config.notion_id(database_id) or _database()
    prop, kind, spec = _status_spec(database_id)

    def names() -> list[str]:
        _p, _k, current = _status_spec(database_id)
        return [o.get("name", "") for o in current.get("options") or []]

    existing = next((o.get("name", "") for o in spec.get("options") or []
                     if is_deferred(o.get("name", ""))), "")
    created = False
    if not existing:
        # The whole existing list goes back with it, and this option goes FIRST.
        # A select *replaces* the list it is given, so an option left out is
        # deleted and every card sitting in it loses its status (§18). Identify
        # by id where there is one and by name otherwise; never drop an entry.
        options = [{k: v for k, v in (("id", o.get("id")), ("name", o.get("name")),
                                      ("color", o.get("color"))) if v}
                   for o in spec.get("options") or []]
        _request("PATCH", f"/databases/{database_id}", {"properties": {
            prop: {kind: {"options": [{"name": DEFERRED_OPTION,
                                       "color": "purple"}] + options}}}})
        after = names()
        existing = next((n for n in after if is_deferred(n)), "")
        if not existing:
            raise NotionError(
                f"Notion accepted the change but the {prop} column still has no "
                f"{DEFERRED_OPTION} option. Add one by hand in Notion: open the "
                f"{prop} property, then Edit property, then + Add option."
            )
        created = True
        # Nothing may have been lost, but say so if it was rather than finding out
        # later from a card with no status.
        lost = [o["name"] for o in options if o.get("name") and o["name"] not in after]
        if lost:
            raise NotionError(
                f"the {prop} column lost option(s) {', '.join(lost)} while adding "
                f"{DEFERRED_OPTION}. Re-add them in Notion; cards that sat in them "
                f"have no status now."
            )

    current = names()
    position = current.index(existing) + 1 if existing in current else 0
    first = position == 1

    note = ""
    if not first:
        note = (f"“{existing}” is option {position} of {len(current)} in the {prop} "
                f"property, not the first. Notion orders a “{kind}” column by its "
                f"groups and ignores an API request to move one, so drag it to the "
                f"top of {prop} once in Notion and it will stay there.")
    return {"option": existing, "created": created, "first": first,
            "position": position, "options": current, "note": note,
            "property": prop, "type": kind}


def ensure_dependency_option(database_id: str | None = None) -> dict:
    """Give the board somewhere to put somebody else's promises (§23).

    Placed immediately after the parked bucket when there is one, so the two
    columns you do not work through sit together at the left edge and your own
    work starts where it always did. Option order inside the array IS honoured,
    including on a `status` property — measured 2026-08-10, see §22 — but the
    group Notion files a new option under still cannot be changed over the API,
    so this reads the database back and reports the position it actually got
    rather than believing the 200.

    Returns {'option', 'created', 'position', 'after', 'options', 'note',
             'property', 'type'}. `after` is the option this one landed behind,
    which is what tells you whether the board reads the way it should.
    """
    database_id = config.notion_id(database_id) or _database()
    prop, kind, spec = _status_spec(database_id)

    def names() -> list[str]:
        _p, _k, current = _status_spec(database_id)
        return [o.get("name", "") for o in current.get("options") or []]

    existing = next((o.get("name", "") for o in spec.get("options") or []
                     if is_dependency(o.get("name", ""))), "")
    created = False
    if not existing:
        # The whole existing list goes back with it. A select **replaces** the
        # list it is given, so an option left out is deleted and every card
        # sitting in it loses its status (§18). Identify by id where there is one
        # and by name otherwise; never drop an entry for want of a field.
        options = [{k: v for k, v in (("id", o.get("id")), ("name", o.get("name")),
                                      ("color", o.get("color"))) if v}
                   for o in spec.get("options") or []]
        # After Someday if it exists, otherwise first. Both are buckets you do
        # not read through, and splitting them puts one on either side of your
        # own work.
        parked = next((i for i, o in enumerate(options)
                       if is_deferred(o.get("name", ""))), -1)
        at = parked + 1
        wanted = options[:at] + [{"name": DEPENDENCY_OPTION, "color": "brown"}] \
            + options[at:]
        _request("PATCH", f"/databases/{database_id}", {"properties": {
            prop: {kind: {"options": wanted}}}})
        after_names = names()
        existing = next((n for n in after_names if is_dependency(n)), "")
        if not existing:
            raise NotionError(
                f"Notion accepted the change but the {prop} column still has no "
                f"{DEPENDENCY_OPTION} option. Add one by hand in Notion: open the "
                f"{prop} property, then Edit property, then + Add option."
            )
        created = True
        # Nothing may have been lost, but say so if it was rather than finding out
        # later from a card with no status.
        lost = [o["name"] for o in options
                if o.get("name") and o["name"] not in after_names]
        if lost:
            raise NotionError(
                f"the {prop} column lost option(s) {', '.join(lost)} while adding "
                f"{DEPENDENCY_OPTION}. Re-add them in Notion; cards that sat in "
                f"them have no status now."
            )

    current = names()
    position = current.index(existing) + 1 if existing in current else 0
    behind = current[position - 2] if position > 1 else ""

    note = ""
    if position > 1 and not is_deferred(behind):
        note = (f"“{existing}” is option {position} of {len(current)} in the {prop} "
                f"property, behind “{behind}”. Notion groups a “{kind}” column and "
                f"will not let the API move an option between groups, so drag it "
                f"left in the {prop} property once and it will stay there.")
    return {"option": existing, "created": created, "position": position,
            "after": behind, "options": current, "note": note,
            "property": prop, "type": kind}


def title_property(database_id: str) -> str:
    """Whatever the database calls its title column."""
    return board_profile(database_id)["title"]


def board_profile(database_id: str | None = None) -> dict:
    """Learn how *this* database is shaped before writing a single page to it.

    An adopted database rarely matches the one Ruger would have built. Two
    differences are fatal if assumed away:

      - the title column can be called anything ("Name" is Notion's default), and
      - Status may be Notion's real `status` type rather than the `select` Ruger
        creates. It takes a different payload shape, and its options *cannot be
        created over the API* — so writing "To do" to a column offering
        "Not started" is a 400 on every page.

    So the shape is read once per push and every write is fitted to it.
    """
    database_id = config.notion_id(database_id) or _database()
    props = (_request("GET", f"/databases/{database_id}").get("properties") or {})

    title = TITLE_PROP
    status: tuple[str, str, dict] | None = None
    for name, spec in props.items():
        kind = spec.get("type")
        if kind == "title":
            title = name
        elif kind in ("status", "select"):
            # A column actually called Status wins; otherwise take the first
            # real status-type column, which is what a Notion template gives you.
            if name == STATUS_PROP:
                status = (name, kind, spec)
            elif status is None and kind == "status":
                status = (name, kind, spec)

    options: list[str] = []
    if status:
        options = [o.get("name", "") for o in
                   (status[2].get(status[1]) or {}).get("options") or []]

    return {
        "title": title,
        "status_prop": status[0] if status else "",
        "status_type": status[1] if status else "",
        "status_options": options,
        "properties": sorted(props),
    }


def status_payload(local: str, profile: dict) -> dict | None:
    """Which of the column's existing options means `local`, in its own shape.

    Returns None when nothing matches, and push then simply leaves Status off
    the create: a card that lands in the default column is recoverable, a card
    that 400'd and never arrived is not.
    """
    prop, kind = profile.get("status_prop"), profile.get("status_type")
    if not prop or not kind:
        return None

    options = profile.get("status_options") or []
    wanted = STATUS_TO_NOTION.get(local, "To do")

    pick = next((o for o in options if o == wanted), None)
    if pick is None:
        # Read the column's own vocabulary back through the same aliases pull
        # uses, so "Not started" is recognised as todo without configuration.
        # Archive is excluded: it aliases to `done` on the way in, and without
        # this guard a database offering only Archive would open every finished
        # card straight into it, which is a sweep the human never asked for.
        # Someday is excluded for the same reason and it matters more: it
        # aliases to `todo`, so without this guard a board whose only todo-ish
        # option was Someday would park every new task the moment it arrived —
        # and §22 says nothing Ruger creates is ever put there.
        # Dependency (§23) is excluded on the same grounds and it is not
        # redundant: it also aliases to `todo`, so a board offering it would
        # otherwise file YOUR OWN work as somebody else's. Nothing reaches that
        # column except through `dependency_payload`, which asks first whether
        # the row is theirs.
        pick = next((o for o in options
                     if STATUS_ALIASES.get(o.strip().lower()) == local
                     and not is_archived(o) and not is_deferred(o)
                     and not is_dependency(o)), None)
    if pick is None and not options:
        pick = wanted
    if pick is None:
        return None
    return {prop: {kind: {"name": pick}}}


# --- push --------------------------------------------------------------------


def _database() -> str:
    database_id = config.NOTION_DB
    if not database_id:
        raise NotionError(
            "no Notion database configured. Run `pkm notion setup` or set "
            "PKM_NOTION_DB."
        )
    return database_id


def send_provenance(conn: sqlite3.Connection, ids: set[int] | None = None, *,
                    dry_run: bool = False, limit: int | None = None) -> dict:
    """PATCH `Met on` and `Source` onto pages that already exist (§24).

    The one-off for a board that predates the fields. Not `push(resend=True)`,
    and the difference is the whole point: a resend rewrites every content
    property, so a card whose title you fixed in Notion would revert — the exact
    bug §12 exists to prevent. Only these two columns move, exactly as
    `send_tags` moves only the three tag columns.

    The page BODY is deliberately not touched. Its provenance line is written at
    creation, and appending a second one to 120 pages would leave every card
    carrying two lines that disagree — the properties carry the fact, and a card
    created from here on gets the line as well.
    """
    stats = {"candidates": 0, "sent": 0, "failed": 0, "errors": [], "changed": []}

    rows = [r for r in db.commitments_to_push(conn) if r["external_id"]]
    if ids is not None:
        rows = [r for r in rows if int(r["id"]) in ids]
    if limit:
        rows = rows[:limit]
    stats["candidates"] = len(rows)
    if not rows:
        return stats

    profile = board_profile()
    for row in rows:
        payload = fit(provenance_properties(row), profile)
        if not payload:
            continue
        stats["changed"].append({
            "id": int(row["id"]), "task": row["task"],
            "when": provenance.when(row["captured_at"], row["ended_at"],
                                    row["meeting_date"]),
            "via": source_option(row), "url": row["external_url"],
        })
        if dry_run:
            continue
        try:
            _request("PATCH", f"/pages/{row['external_id']}",
                     {"properties": payload})
            stats["sent"] += 1
        except NotionError as exc:
            # One card Notion will not take must not strand the rest.
            stats["failed"] += 1
            stats["errors"].append(f"{row['task'][:60]}: {exc}")
        time.sleep(GAP)

    return stats


SOURCE_PROP = "Source"


def stale_source_options(database_id: str | None = None) -> dict:
    """Source options that no card is sitting in and no route writes any more.

    For a rename (§24). Changing a label writes a new option and leaves the old
    one behind, so the filter dropdown keeps offering "Capture" long after the
    last card left it — and a stale option in a picker is exactly the kind of
    thing that makes a board untrustworthy.

    **Emptiness is measured, not assumed.** Every page is read and counted first,
    because deleting a select option deletes the status of every card in it (§18),
    and this is the one operation here that cannot be undone by writing again.
    """
    database_id = config.notion_id(database_id) or _database()
    props = (_request("GET", f"/databases/{database_id}").get("properties") or {})
    spec = (props.get(SOURCE_PROP) or {}).get("select") or {}
    options = [o for o in spec.get("options") or []]

    held: dict[str, int] = {}
    for page in all_pages(database_id):
        chosen = (_prop(page, SOURCE_PROP).get("select") or {}).get("name")
        if chosen:
            held[chosen] = held.get(chosen, 0) + 1

    current = set(provenance.VIA.values())
    stale = [o.get("name", "") for o in options
             if o.get("name") not in current and not held.get(o.get("name", ""))]
    return {"options": [o.get("name", "") for o in options], "held": held,
             "stale": stale, "kept": sorted(n for n in held if n not in current)}


def drop_source_options(names: set[str], database_id: str | None = None) -> list[str]:
    """Remove named options from the Source column. Verified empty by the caller.

    Sends the full remaining list, because a select **replaces** what it is given
    (§18) — which is what makes this possible at all and what makes it dangerous:
    every option that must survive has to be in the payload.
    """
    if not names:
        return []
    database_id = config.notion_id(database_id) or _database()
    props = (_request("GET", f"/databases/{database_id}").get("properties") or {})
    spec = (props.get(SOURCE_PROP) or {}).get("select") or {}

    keep = [{k: v for k, v in (("id", o.get("id")), ("name", o.get("name")),
                               ("color", o.get("color"))) if v}
            for o in spec.get("options") or [] if o.get("name") not in names]
    _request("PATCH", f"/databases/{database_id}",
             {"properties": {SOURCE_PROP: {"select": {"options": keep}}}})

    after = {o.get("name") for o in
             (((_request("GET", f"/databases/{database_id}").get("properties") or {})
               .get(SOURCE_PROP) or {}).get("select") or {}).get("options") or []}
    # Judge by what came back, not by the 200 — the same rule the archive and
    # dependency option writers follow.
    return sorted(n for n in names if n not in after)


def files_as_dependency(row: sqlite3.Row | dict) -> bool:
    """Is this row somebody else's open promise, not filed yet? (§23)

    The row-level twin of `db.commitments_to_file_as_dependency`, for the page
    that does not exist yet. The two must agree: a rule that says yes at creation
    and no on the sweep — or the reverse — puts a card in a different column
    depending on which path happened to reach it first.
    """
    row = dict(row)
    return (row.get("direction") == "theirs"
            and row.get("status") == "todo"
            and not row.get("deferred_at")
            and not row.get("archived_at")
            and not row.get("dependency_at"))


def send_tags(conn: sqlite3.Connection, ids: set[int], *,
              dry_run: bool = False) -> int:
    """PATCH just the tag properties onto pages that already exist (§21).

    Not `push(resend=True)`, and the difference matters. A resend rewrites every
    content property, so a card whose title you fixed in Notion would revert —
    the exact bug §12 exists to prevent. Only the three tag columns move here,
    the same way `action == "status"` sends only the column that changed.

    A row that has never been pushed is skipped rather than created: creating it
    is push's job, and it will carry the tags along when it runs.

    Returns how many pages were updated. Missing tag columns are dropped by
    `fit`, so a board that has not been through `pkm notion setup` again gets a
    no-op instead of a 400 on every card.
    """
    if not ids:
        return 0
    rows = [r for r in db.commitments_to_push(conn)
            if int(r["id"]) in ids and r["external_id"]]
    if not rows:
        return 0

    profile = board_profile()
    known = set(profile.get("properties") or ())
    if not any(prop in known for prop in TAG_PROPS.values()):
        # Nothing to write to. Reporting zero is honest; inventing the columns
        # here would be a schema change hidden inside a tagging run.
        return 0

    sent = 0
    for row in rows:
        payload = fit({prop: {"select": ({"name": row[axis]} if row[axis] else None)}
                       for axis, prop in TAG_PROPS.items()}, profile)
        if not payload:
            continue
        if dry_run:
            sent += 1
            continue
        _request("PATCH", f"/pages/{row['external_id']}", {"properties": payload})
        time.sleep(GAP)
        sent += 1
    return sent


def push(conn: sqlite3.Connection, *, dry_run: bool = False,
         limit: int | None = None, only: set[int] | None = None,
         force_status: set[int] | None = None, resend: bool = False) -> dict:
    """Create the pages that are missing. **Existing pages are left alone.**

    §12: Notion owns a card once it exists. Ruger writes everything at creation
    and never overwrites it again, so a title you fixed or a date you moved in
    Notion stays fixed. Before this, push re-sent content on every run and
    silently reverted those edits within five minutes.

    `resend=True` is the deliberate override, for when a re-extraction really
    should overwrite the card. It is not what the timer does.

    Idempotent by construction — the Notion page id is stored on the row, so a
    second push with no new commitments creates nothing.

    `only` narrows it to specific commitment ids. A capture uses that so one
    dictated sentence costs one API call rather than a re-send of the whole
    board: push is O(board) by design, which is fine on a timer and far too slow
    to sit behind a notification.

    `force_status` is the one way Status is ever re-sent, and it must stay narrow.
    Normally Notion owns which column a card sits in (D9) precisely so a routine
    re-push cannot drag a card out of Done. An instruction — "mark the deck one
    done" — is explicit human intent about that column, so those ids get their
    Status written. Nothing else does, ever.
    """
    database_id = _database()
    rows = db.commitments_to_push(conn)
    if only is not None:
        rows = [r for r in rows if int(r["id"]) in only]
    if limit:
        rows = rows[:limit]

    # One read, before any write, so every page is fitted to this database.
    profile = {"title": TITLE_PROP} if dry_run else board_profile(database_id)
    title = profile["title"]

    stats = {"total": len(rows), "created": 0, "updated": 0, "skipped": 0,
             "failed": 0, "filed": 0, "errors": [], "plan": [], "url": ""}

    for row in rows:
        properties = content_properties(row)
        if title != TITLE_PROP:
            properties[title] = properties.pop(TITLE_PROP)
        properties = fit(properties, profile)

        existing = row["external_id"]
        moving = bool(force_status and int(row["id"]) in force_status)

        if not existing:
            action = "create"
        elif resend:
            action = "resend"
        elif moving:
            action = "status"
        else:
            action = "skip"

        stats["plan"].append({
            "id": int(row["id"]), "action": action, "task": row["task"],
            "owner": row["owner"], "status": row["status"],
            "due_date": row["due_date"], "url": row["external_url"],
            # Knowable without reading the database, so a dry run can say where
            # a card is going to land and not only that it is going.
            "dependency": action == "create" and files_as_dependency(row),
        })
        if dry_run:
            key = {"create": "created", "skip": "skipped"}.get(action, "updated")
            stats[key] += 1
            continue

        if action == "skip":
            # The page exists and nobody asked to overwrite it. Notion owns it.
            stats["skipped"] += 1
            continue

        try:
            if existing:
                opening = status_payload(row["status"], profile) if moving else None
                if action == "status":
                    # Only the column moved, so send only the column. Including
                    # content here would revert whatever was edited in Notion,
                    # which is the whole bug §12 exists to fix.
                    payload = dict(opening or {})
                    if not payload:
                        stats["skipped"] += 1
                        continue
                else:
                    payload = dict(properties)
                    payload.update(opening or {})
                _request("PATCH", f"/pages/{existing}", {"properties": payload})
                with db.transaction(conn):
                    db.log_event(conn, "resent" if action == "resend" else "status",
                                 row["task"], commitment_id=int(row["id"]),
                                 # No detail for a resend: the label already says
                                 # it, and repeating it reads as a rendering bug.
                                 detail=(None if action == "resend"
                                         else f"set to {row['status']} in Notion"),
                                 external_url=row["external_url"])
                stats["updated"] += 1
            else:
                # Status is set here and only here. Every later push leaves it
                # alone so a card the human dragged stays where they put it.
                opening = status_payload(row["status"], profile)
                # §23. Somebody else's promise opens in the Dependency column
                # rather than next to your own work. At creation, because a card
                # that has to be moved afterwards has already been in the way
                # once — which is the entire complaint the column answers.
                filed = files_as_dependency(row) and dependency_payload(profile)
                if filed:
                    opening = filed
                if opening:
                    properties.update(opening)
                page = _request("POST", "/pages", {
                    "parent": {"database_id": database_id},
                    "properties": properties,
                    "children": page_body(row),
                })
                with db.transaction(conn):
                    db.mark_pushed(conn, int(row["id"]), page.get("id", ""),
                                   page.get("url"))
                    if filed:
                        db.mark_dependency(conn, int(row["id"]))
                    db.log_event(conn, "created", row["task"],
                                 commitment_id=int(row["id"]),
                                 detail=(f"opened under {dependency_option(profile)}"
                                         f", owed by {row['owner'] or 'someone else'}"
                                         if filed else f"opened as {row['status']}"),
                                 external_url=page.get("url"))
                # Steps added before the page existed have been waiting for a
                # body to be appended to (§13).
                waiting = [s for s in db.subtasks_for(conn, int(row["id"]))
                           if not s["block_id"]]
                if waiting:
                    blocks = append_subtasks(page.get("id", ""),
                                             [s["text"] for s in waiting])
                    with db.transaction(conn):
                        for subtask, block_id in zip(waiting, blocks):
                            db.mark_subtask_block(conn, int(subtask["id"]), block_id)
                stats["created"] += 1
                if filed:
                    stats["filed"] += 1
        except NotionError as exc:
            # One bad row must not abandon the rest of the board.
            stats["failed"] += 1
            stats["errors"].append(f"{row['task'][:60]}: {exc}")
        time.sleep(GAP)

    return stats


# --- the archive (§18) --------------------------------------------------------


def sweep(conn: sqlite3.Connection, *, days: int = ARCHIVE_AFTER_DAYS,
          dry_run: bool = False, limit: int | None = None,
          now: datetime | None = None) -> dict:
    """Move cards that have been Done for more than `days` into Archive.

    This is the second deliberate exception to D9's "Notion owns status", after
    an explicit instruction. It is narrow in the same way: only rows already in
    done, only after a window long enough that nobody is still looking at them,
    only ever *into* the archive, and never out. Dragging one back is a decision
    this respects — `db.clear_archived` restarts its clock so the sweep does not
    quietly undo the drag five minutes later.

    Cheap when there is nothing to do: the candidate query is one indexed read
    and it returns before any HTTP call, so an idle tick costs nothing.
    """
    stats = {"days": days, "cutoff": "", "candidates": 0, "option": "",
             "archived": 0, "failed": 0, "ready": True, "off": False, "note": "",
             "errors": [], "moved": []}
    if days <= 0:
        # The kill switch, for anyone who would rather clear their own Done
        # column. Zero means off rather than "file it the same day": a setting
        # that quiets a feature must never be the setting that fires it hardest.
        stats["off"] = True
        stats["note"] = "archiving is off (PKM_ARCHIVE_AFTER_DAYS=0)"
        return stats

    stats["cutoff"] = cutoff = (
        (now or datetime.now(timezone.utc)) - timedelta(days=days)
    ).isoformat(timespec="seconds")
    rows = db.commitments_to_archive(conn, before=cutoff, limit=limit)
    stats["candidates"] = len(rows)
    if not rows:
        return stats

    profile = board_profile()
    option = archive_option(profile)
    if not option:
        # Refuse rather than improvise. Writing an option that does not exist is
        # a 400 per card, and inventing a different column would be a schema
        # change nobody asked for.
        stats["ready"] = False
        stats["note"] = (
            f"the Status column has no {ARCHIVE_OPTION} option, so there is "
            f"nowhere to file {len(rows)} finished card(s). Run "
            f"`python -m pkm archive --setup`."
        )
        return stats

    stats["option"] = option
    prop, kind = profile["status_prop"], profile["status_type"]

    for row in rows:
        since = (row["done_at"] or "")[:10]
        stats["moved"].append({"id": int(row["id"]), "task": row["task"],
                               "done_at": row["done_at"], "url": row["external_url"]})
        if dry_run:
            continue
        try:
            _request("PATCH", f"/pages/{row['external_id']}",
                     {"properties": {prop: {kind: {"name": option}}}})
            with db.transaction(conn):
                db.mark_archived(conn, int(row["id"]))
                db.log_event(conn, "archived", row["task"],
                             commitment_id=int(row["id"]),
                             detail=f"done since {since}, moved to {option}",
                             external_url=row["external_url"])
            stats["archived"] += 1
        except NotionError as exc:
            # One card Notion will not take must not strand the rest.
            stats["failed"] += 1
            stats["errors"].append(f"{row['task'][:60]}: {exc}")
        time.sleep(GAP)

    return stats


# --- dependencies (§23) -------------------------------------------------------


def file_dependencies(conn: sqlite3.Connection, *, dry_run: bool = False,
                      limit: int | None = None) -> dict:
    """Move somebody else's open promises into the Dependency column.

    Push files a card at creation, so this exists for the ones that were already
    on the board when the column arrived, for a row whose owner you corrected on
    the local board afterwards, and for a create whose Notion call failed.

    The third deliberate exception to D9's "Notion owns status", and narrow in the
    same way the archive sweep is: only rows still `todo`, only rows extraction
    marked as somebody else's, only ever *into* the column, and **never twice**.
    That last one is what keeps the timer from arguing with you — drag a card back
    into Not started because you have taken the job on, and the stamp it already
    carries means nothing will move it again.

    Cheap when there is nothing to do: the candidate query is one read and it
    returns before any HTTP call, so an idle tick costs no API traffic.
    """
    stats = {"candidates": 0, "option": "", "filed": 0, "failed": 0,
             "ready": True, "note": "", "errors": [], "moved": []}

    rows = db.commitments_to_file_as_dependency(conn, limit=limit)
    stats["candidates"] = len(rows)
    if not rows:
        return stats

    profile = board_profile()
    option = dependency_option(profile)
    if not option:
        # Refuse rather than improvise, exactly as the archive sweep does:
        # writing an option that does not exist is a 400 per card, and picking a
        # different column would be a decision nobody asked for.
        stats["ready"] = False
        stats["note"] = (
            f"the Status column has no {DEPENDENCY_OPTION} option, so there is "
            f"nowhere to file {len(rows)} card(s) somebody else owes you. Run "
            f"`python -m pkm depends --setup`."
        )
        return stats

    stats["option"] = option
    payload = dependency_payload(profile) or {}

    for row in rows:
        stats["moved"].append({"id": int(row["id"]), "task": row["task"],
                               "owner": row["owner"], "url": row["external_url"]})
        if dry_run:
            continue
        try:
            _request("PATCH", f"/pages/{row['external_id']}",
                     {"properties": payload})
            with db.transaction(conn):
                db.mark_dependency(conn, int(row["id"]))
                db.log_event(conn, "status", row["task"],
                             commitment_id=int(row["id"]),
                             detail=f"moved to {option}, owed by "
                                    f"{row['owner'] or 'someone else'}",
                             external_url=row["external_url"])
            stats["filed"] += 1
        except NotionError as exc:
            # One card Notion will not take must not strand the rest.
            stats["failed"] += 1
            stats["errors"].append(f"{row['task'][:60]}: {exc}")
        time.sleep(GAP)

    return stats


# --- pull --------------------------------------------------------------------


def all_pages(database_id: str | None = None) -> list[dict]:
    """Every page in the database, following pagination."""
    database_id = config.notion_id(database_id) or _database()
    pages: list[dict] = []
    cursor = None
    while True:
        payload: dict = {"page_size": PAGE_SIZE}
        if cursor:
            payload["start_cursor"] = cursor
        batch = _request("POST", f"/databases/{database_id}/query", payload)
        pages.extend(batch.get("results", []))
        if not batch.get("has_more"):
            return pages
        cursor = batch.get("next_cursor")
        if not cursor:
            return pages
        time.sleep(GAP)


# A pull that finds most of the board missing is far more likely to be a bad
# query — wrong database, revoked access, an empty page of results — than a person
# deleting nearly everything at once. Above this fraction it reports and refuses.
FORGET_LIMIT = 0.5


def pull(conn: sqlite3.Connection, *, dry_run: bool = False,
         prune: bool = False, forget_missing: bool = True) -> dict:
    """Bring Notion's status back, and report what has drifted.

    Notion wins on status, because that is where the human now works. Nothing
    else is read back: content stays owned by the extraction and by edits made
    here, so a stray keystroke in Notion cannot rewrite a verified quote.

    `forget_missing` (§14): a card you deleted in Notion is deleted here too.
    Under D21 Notion owns the card, so removing it there is the clearest possible
    statement of intent — and the old rule of keeping it and warning forever left
    the two boards permanently disagreeing, with a warning on every tick that
    nothing could ever clear. The log keeps the record.
    """
    pages = all_pages()
    local = {int(r["id"]): r for r in db.commitments_to_push(conn)}

    stats = {"pages": len(pages), "changed": 0, "unchanged": 0, "orphaned": 0,
             "archived": 0, "unlinked": 0, "unreadable": 0, "moves": [],
             "orphans": [], "forgotten": 0, "kept": [], "filed": 0, "unfiled": 0,
             "parked": 0, "unparked": 0, "depends": 0}

    seen: set[int] = set()
    for page in pages:
        cid = read_ruger_id(page)
        if cid is None:
            # A page someone added in Notion by hand. Ruger has no row for it
            # and will not invent one: the board is derived from meetings.
            stats["unlinked"] += 1
            continue
        seen.add(cid)

        row = local.get(cid)
        if row is None:
            stats["orphaned"] += 1
            stats["orphans"].append({"id": cid, "page": page.get("id"),
                                     "url": page.get("url")})
            if prune and not dry_run:
                _request("PATCH", f"/pages/{page.get('id')}", {"archived": True})
                stats["archived"] += 1
                time.sleep(GAP)
            continue

        status = read_status(page)
        if status is None:
            stats["unreadable"] += 1
            continue

        if status == row["status"]:
            stats["unchanged"] += 1
        else:
            stats["changed"] += 1
            stats["moves"].append({"id": cid, "task": row["task"],
                                   "from": row["status"], "to": status})
            if not dry_run:
                with db.transaction(conn):
                    # Reopening a card clears its archive stamp here.
                    db.set_status(conn, cid, status)
                    # The log's whole job: what came back, and when.
                    db.log_event(conn, "status", row["task"], commitment_id=cid,
                                 detail=f"{row['status']} → {status} in Notion",
                                 external_url=row["external_url"])

        # Archive membership is tracked by the option's *name*, because it
        # aliases to `done` on the way in and the status alone cannot tell the
        # two apart (§18). Someone who files a card by hand should not have it
        # swept a second time, and someone who drags one back out should get the
        # full window again rather than watching it re-file itself.
        # §22, and the same trick for the same reason: Someday aliases to `todo`
        # on the way in, so only the option's *name* can tell a parked card from
        # an ordinary one. Tracked on every open row rather than only on a change,
        # because dragging between Not started and Someday is not a status change
        # at all as far as `read_status` is concerned — both read `todo`.
        if not dry_run and status != "done":
            parked, was_parked = is_deferred(page), bool(row["deferred_at"])
            if parked and not was_parked:
                with db.transaction(conn):
                    db.set_deferred(conn, cid)
                    db.log_event(conn, "status", row["task"], commitment_id=cid,
                                 detail=f"parked in {DEFERRED_OPTION}",
                                 external_url=row["external_url"])
                stats["parked"] += 1
            elif was_parked and not parked:
                with db.transaction(conn):
                    db.clear_deferred(conn, cid)
                    db.log_event(conn, "status", row["task"], commitment_id=cid,
                                 detail=f"taken out of {DEFERRED_OPTION}",
                                 external_url=row["external_url"])
                stats["unparked"] += 1

            # §23. A card YOU dragged into Dependency — your own task that turned
            # out to be waiting on somebody — gets the same stamp, so the counts
            # agree with the board you are looking at.
            #
            # One direction only, and that is the difference from Someday above.
            # There is no "taken back out" branch, because the stamp does not
            # record where the card sits: it records that it was filed once, and
            # that is what stops `file_dependencies` moving it back on the next
            # tick. So this fires once per card and never again.
            if is_dependency(page) and not row["dependency_at"]:
                with db.transaction(conn):
                    db.mark_dependency(conn, cid)
                    db.log_event(conn, "status", row["task"], commitment_id=cid,
                                 detail=f"filed under {DEPENDENCY_OPTION} in Notion",
                                 external_url=row["external_url"])
                stats["depends"] += 1

        if not dry_run and status == "done":
            filed, was = is_archived(page), bool(row["archived_at"])
            if filed and not was:
                with db.transaction(conn):
                    db.mark_archived(conn, cid)
                stats["filed"] += 1
            elif was and not filed:
                with db.transaction(conn):
                    db.clear_archived(conn, cid)
                stats["unfiled"] += 1

    # A row whose page vanished from the database: you deleted the card.
    missing = [(cid, row) for cid, row in local.items()
               if row["external_id"] and cid not in seen]
    stats["missing"] = [{"id": cid, "task": row["task"]} for cid, row in missing]

    pushed = sum(1 for r in local.values() if r["external_id"])
    # Refuse to act on a result that looks like a broken query rather than a
    # decision: no pages at all, or most of the board gone in one run.
    suspicious = (not pages) or (pushed and len(missing) / pushed > FORGET_LIMIT)

    if missing and forget_missing and not dry_run and not suspicious:
        for cid, row in missing:
            with db.transaction(conn):
                db.delete_commitment(conn, cid)
                db.log_event(conn, "deleted", row["task"], commitment_id=cid,
                             detail="you deleted the card in Notion",
                             external_url=row["external_url"])
            stats["forgotten"] += 1
    elif missing and suspicious:
        # Said out loud rather than swallowed: this is the case where doing
        # nothing is right but silence would look like the feature not working.
        stats["kept"] = [
            f"{len(missing)} page(s) missing out of {pushed} pushed — that looks "
            f"like a query problem, not a decision, so nothing was removed"
        ]

    return stats
