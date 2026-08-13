"""One command.

    python -m pkm                 sync the inbox, then serve the board
    python -m pkm sync            ingest + extract only
    python -m pkm sync --table    ... and print the table (§7 eyeball check, no UI)
    python -m pkm table           print the board as a table
    python -m pkm serve           serve without syncing
    python -m pkm drops           what the verbatim-quote check threw away
    python -m pkm doctor          check inbox, db, credentials
    python -m pkm status          board counts + whether the timer is alive
    python -m pkm capture "..."   one dictated line -> tasks -> Notion
    python -m pkm telegram        capture from your phone (long poll, nothing hosted)
    python -m pkm telegram --whoami   which chat ids may write to the board

    python -m pkm notion          who the token is, and what it can see
    python -m pkm notion setup    create (or adopt) the Notion database
    python -m pkm push --dry-run  what would go to Notion
    python -m pkm push            send it
    python -m pkm pull            bring status changes back
"""

from __future__ import annotations

import argparse
import sys
from contextlib import closing
from pathlib import Path

from . import config, db, episodes, server, sync


def _w(text: str, width: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= width else text[: width - 1] + "…"


def print_table(conn, where: dict | None = None, open_only: bool = False) -> None:
    from . import tags as tags_mod

    tasks = db.all_tasks(conn)
    total = len(tasks)
    if not tasks:
        print("no commitments yet — an empty board is correct output, not a failure.")
        return

    # §21: filtering here is exact-match on a normalised value, so `--area WORK`
    # works and `--area wrk` matches nothing rather than everything. An axis
    # asked for with a value outside the vocabulary is reported by the caller.
    for axis, wanted in (where or {}).items():
        tasks = [t for t in tasks if (t[axis] or "") == wanted]
    if open_only:
        tasks = [t for t in tasks if t["status"] != "done"]

    if not tasks:
        asked = ", ".join(f"{a}={v}" for a, v in (where or {}).items())
        print(f"nothing on the board matches {asked or 'that'} "
              f"({total} commitments in total).")
        return

    header = (f"{'DIR':<6} {'OWNER':<12} {'DUE':<10} {'×':>3}  {'STATUS':<6} "
              f"{'TASK':<44} {'TAGS':<28} MEETING")
    print(header)
    print("-" * len(header))
    for t in tasks:
        print(
            f"{t['direction']:<6} {_w(t['owner'], 12):<12} "
            f"{(t['due_date'] or '—'):<10} {t['mention_count']:>3}  "
            f"{t['status']:<6} {_w(t['task'], 44):<44} "
            f"{_w(tags_mod.summarise(t) or '—', 28):<28} {_w(t['meeting'], 24)}"
        )
    shown = f"{len(tasks)} of {total}" if len(tasks) != total else str(total)
    print(f"\n{shown} commitments "
          f"({sum(1 for t in tasks if t['direction'] == 'mine')} mine, "
          f"{sum(1 for t in tasks if t['direction'] == 'theirs')} theirs, "
          f"{sum(1 for t in tasks if t['mention_count'] > 1)} repeated)")


def print_drops(conn) -> None:
    rows = conn.execute(
        """SELECT d.reason, d.payload, e.title
             FROM extraction_drops d JOIN episodes e ON e.id = d.episode_id
         ORDER BY d.id DESC LIMIT 40"""
    ).fetchall()
    if not rows:
        print("nothing dropped.")
        return
    import json as _json
    for r in rows:
        payload = _json.loads(r["payload"])
        print(f"[{r['reason']}] {r['title']}")
        print(f"    task:  {payload.get('task', '(none)')}")
        if payload.get("quote"):
            print(f"    quote: {payload['quote'][:150]!r}")
        print()
    print(f"{len(rows)} most recent drops. These never reached the board.")


def report(stats: dict) -> None:
    print(
        f"\n{stats['files']} files &rarr; {stats['events_new']} new events, "
        f"{stats['episodes_new']} new episodes".replace("&rarr;", "->")
    )
    print(
        f"{stats['extracted']} episodes extracted -> "
        f"{stats['created']} new commitments, {stats['merged']} merged into existing, "
        f"{stats['dropped']} dropped by the quote check"
    )
    if stats.get("refreshed"):
        # A changed transcript is merged, not rebuilt, so say what survived.
        print(
            f"{stats['refreshed']} episode(s) refreshed -> "
            f"{stats.get('updated', 0)} updated in place, "
            f"{stats.get('protected', 0)} kept as you edited them, "
            f"{stats.get('unmatched', 0)} kept though no longer returned"
        )
    if stats["usage"]:
        tin = sum(u["input_tokens"] for u in stats["usage"])
        tout = sum(u["output_tokens"] for u in stats["usage"])
        print(f"tokens: {tin:,} in / {tout:,} out  (model: {stats['usage'][0]['model']})")
    for problem in stats["problems"]:
        print(f"  ! inbox: {problem}")
    for err in stats["errors"]:
        print(f"  ! extraction: {err}")
    print(f"board now holds {stats['tasks']} commitments.")


def list_models(pattern: str = "") -> int:
    """Ask an OpenAI-compatible endpoint what it serves. Handy for checking a
    model id before wiring it in — some catalogues have tens of thousands."""
    if config.PROVIDER != "openai":
        print(f"`models` only applies to the openai provider (currently: {config.PROVIDER})")
        return 1
    try:
        from openai import OpenAI

        client = OpenAI(api_key=config.API_KEY, base_url=config.BASE_URL, timeout=60.0)
        ids = sorted(m.id for m in client.models.list().data)
    except Exception as exc:
        print(f"could not list models from {config.BASE_URL}: {exc}")
        return 1

    matches = [i for i in ids if pattern.lower() in i.lower()] if pattern else ids
    print(f"{len(ids):,} models at {config.BASE_URL}"
          + (f"; {len(matches):,} matching {pattern!r}" if pattern else ""))
    for i in matches[:60]:
        print(f"  {'*' if i == config.MODEL else ' '} {i}")
    if len(matches) > 60:
        print(f"  … and {len(matches) - 60:,} more — narrow the search")
    if config.MODEL and config.MODEL not in ids:
        print(f"\n  ! PKM_MODEL={config.MODEL!r} is NOT in this catalogue")
    return 0


def notion_status() -> int:
    """Who the token belongs to and what it can reach. No writes."""
    from .connectors import notion

    print(f"token      {config.redact(config.NOTION_TOKEN)}")
    print(f"database   {config.NOTION_DB or '(not set — run `pkm notion setup`)'}")
    if config.NOTION_PARENT:
        print(f"parent     {config.NOTION_PARENT}")

    try:
        who = notion.whoami()
    except notion.NotionError as exc:
        print(f"\n  ! {exc}")
        return 1
    print(f"\nconnected as {who['name']}"
          + (f" in {who['workspace']}" if who["workspace"] else ""))

    if config.NOTION_DB:
        try:
            title = notion.title_property(config.NOTION_DB)
            pages = notion.all_pages()
            print(f"database reachable, {len(pages)} page(s), title column {title!r}")
        except notion.NotionError as exc:
            print(f"  ! database: {exc}")
            return 1
        return 0

    try:
        pages = notion.shared_pages()
    except notion.NotionError as exc:
        print(f"  ! {exc}")
        return 1
    if not pages:
        print("\nnothing is shared with this integration yet. Open the Notion page")
        print("you want the board created under, then use its ••• menu ->")
        print("Connections -> and pick this integration.")
        return 1
    print("\npages it can see (use one as the parent):")
    for p in pages:
        print(f"  {p['id']}  {_w(p['title'], 50)}")
    return 0


def notion_setup(parent: str = "", database: str = "", title: str = "") -> int:
    """Create the board, or adopt one that already exists. Writes .env."""
    from . import settings
    from .connectors import notion

    if database:
        target = config.notion_id(database)
        if not target:
            print(f"could not find a Notion id in {database!r}")
            return 1
        try:
            added = notion.ensure_schema(target)
        except notion.NotionError as exc:
            print(f"! {exc}")
            return 1
        print(f"adopted database {target}")
        print("added properties: " + (", ".join(added) if added else "none, it already fits"))
        # An adopted board rarely has anywhere to file finished work (§18), and
        # the sweep refuses to run until it does. Better here than at 3am.
        try:
            got = notion.ensure_archive_option(target)
            print(f"archive column: “{got['option']}”"
                  + (" (added)" if got["created"] else ""))
            if got["note"]:
                print(f"  ! {got['note']}")
        except notion.NotionError as exc:
            print(f"  ! no archive column: {exc}")
        # §22. The parked bucket, and it wants to be the first column — which the
        # API may or may not be allowed to do, so this reports the position it
        # actually got rather than assuming the request was honoured.
        try:
            got = notion.ensure_deferred_option(target)
            print(f"parked column: “{got['option']}”"
                  + (" (added)" if got["created"] else "")
                  + (", first" if got["first"]
                     else f", position {got['position']} of {len(got['options'])}"))
            if got["note"]:
                print(f"  ! {got['note']}")
        except notion.NotionError as exc:
            print(f"  ! no parked column: {exc}")
        # §23. Somebody else's promises need a column of their own before push
        # can open them anywhere but next to your work.
        try:
            got = notion.ensure_dependency_option(target)
            print(f"dependency column: “{got['option']}”"
                  + (" (added)" if got["created"] else "")
                  + f", position {got['position']} of {len(got['options'])}")
            if got["note"]:
                print(f"  ! {got['note']}")
        except notion.NotionError as exc:
            print(f"  ! no dependency column: {exc}")
    else:
        parent_id = config.notion_id(parent) or config.NOTION_PARENT
        if not parent_id:
            print("need a parent page: `pkm notion setup --parent <page url or id>`")
            print("Run `pkm notion` to list pages the integration can see.")
            return 1
        try:
            created = notion.create_database(
                parent_id, title or "Ruger — commitments")
        except notion.NotionError as exc:
            print(f"! {exc}")
            return 1
        target = config.notion_id(created["id"])
        print(f"created database {target}")
        if created.get("url"):
            print(f"           {created['url']}")

    settings.write_env_file({"PKM_NOTION_DB": target})
    print(f"saved PKM_NOTION_DB to {config.ENV_FILE}")
    print("\nNext: `pkm push --dry-run`, then `pkm push`.")
    return 0


def report_push(stats: dict, dry_run: bool) -> None:
    from .connectors import notion

    if not stats["total"]:
        print("no commitments to push yet.")
        return
    skipped = stats.get("skipped", 0)
    if dry_run:
        planned = [i for i in stats["plan"] if i["action"] != "skip"]
        if not planned:
            print(f"nothing to send. {skipped} page(s) already exist, and Notion "
                  f"owns them.")
            return
        print(f"{len(planned)} commitment(s) would go to Notion:\n")
        for item in planned:
            verb = {"create": "CREATE", "resend": "RESEND"}.get(item["action"], "status")
            print(f"  {verb:<6} {_w(item['task'], 56):<56} "
                  f"{_w(item['owner'], 12):<12} {item['due_date'] or '—'}"
                  + ("  → dependency" if item.get("dependency") else ""))
        going = sum(1 for i in planned if i.get("dependency"))
        print(f"\n{stats['created']} new page(s), {stats['updated']} existing "
              f"page(s) touched, {skipped} left alone. Nothing was sent.")
        if going:
            print(f"{going} of them would open under "
                  f"“{notion.DEPENDENCY_OPTION}” — somebody else's promise (§23).")
        return

    print(f"{stats['created']} page(s) created, {stats['updated']} updated, "
          f"{skipped} left alone (Notion owns them)"
          + (f", {stats['failed']} failed" if stats["failed"] else ""))
    if stats.get("filed"):
        print(f"  {stats['filed']} opened under “{notion.DEPENDENCY_OPTION}” "
              f"rather than next to your own work (§23)")
    for err in stats["errors"]:
        print(f"  ! {err}")


def report_pull(stats: dict, dry_run: bool) -> None:
    print(f"read {stats['pages']} page(s) from Notion")
    for move in stats["moves"]:
        print(f"  {move['from']:>5} -> {move['to']:<6} {_w(move['task'], 60)}")
    verb = "would change" if dry_run else "changed"
    print(f"\n{stats['changed']} {verb}, {stats['unchanged']} already in step")
    if stats["unreadable"]:
        print(f"  {stats['unreadable']} page(s) had a Status value Ruger does not "
              f"recognise, left alone")
    if stats["unlinked"]:
        print(f"  {stats['unlinked']} page(s) added in Notion by hand, ignored")
    if stats["orphaned"]:
        print(f"  {stats['orphaned']} page(s) whose commitment no longer exists here"
              + (f" — {stats['archived']} archived" if stats["archived"]
                 else " (pass --prune to archive them)"))
    if stats.get("forgotten"):
        print(f"  {stats['forgotten']} card(s) you deleted in Notion were removed "
              f"here too")
        for gone in stats["missing"]:
            print(f"    − {_w(gone['task'], 60)}")
    else:
        for gone in stats["missing"]:
            print(f"  ! page deleted in Notion, kept here: {_w(gone['task'], 60)}")
    if stats.get("filed"):
        print(f"  {stats['filed']} card(s) you filed in Notion by hand, noted here")
    if stats.get("unfiled"):
        print(f"  {stats['unfiled']} card(s) came back out of the archive")
    for note in stats.get("kept") or []:
        print(f"  ! {note}")


def report_archive(stats: dict, dry_run: bool) -> None:
    if stats.get("off"):
        print(stats["note"])
        return
    if not stats["candidates"]:
        print(f"nothing has been done for more than {stats['days']} day(s). "
              f"Nothing to file.")
        return
    if not stats["ready"]:
        print(f"! {stats['note']}")
        return

    for item in stats["moved"]:
        print(f"  → {stats['option'] or 'Archive':<8} {_w(item['task'], 56):<56} "
              f"done {(item['done_at'] or '')[:10]}")
    if dry_run:
        print(f"\n{stats['candidates']} card(s) would move to "
              f"“{stats['option']}”. Nothing was sent.")
        return
    print(f"\n{stats['archived']} card(s) filed under “{stats['option']}”"
          + (f", {stats['failed']} failed" if stats["failed"] else ""))
    for err in stats["errors"]:
        print(f"  ! {err}")


def report_depends(stats: dict, dry_run: bool) -> None:
    if not stats["candidates"]:
        print("nothing of somebody else's is sitting in your column. Nothing to file.")
        return
    if not stats["ready"]:
        print(f"! {stats['note']}")
        return

    for item in stats["moved"]:
        print(f"  → {stats['option'] or 'Dependency':<11} {_w(item['task'], 52):<52} "
              f"{_w(item['owner'] or 'someone else', 14)}")
    if dry_run:
        print(f"\n{stats['candidates']} card(s) would move to "
              f"“{stats['option']}”. Nothing was sent.")
        return
    print(f"\n{stats['filed']} card(s) filed under “{stats['option']}”"
          + (f", {stats['failed']} failed" if stats["failed"] else ""))
    for err in stats["errors"]:
        print(f"  ! {err}")


def provenance_backfill(dry_run: bool, limit: int | None = None,
                        local_only: bool = False, tidy: bool = False) -> int:
    """§24, in three steps: fill the notes, ingest them, then tell Notion.

    Wispr's own notes get their timestamps written back into the inbox file, an
    ordinary ingest carries every note's provenance into `episodes`, and only then
    is anything sent — so the local board is right even if Notion is down.
    """
    from .connectors import notion, wispr

    print("1. Wispr notes in the inbox get their real clock times:")
    try:
        got = wispr.backfill_notes(dry_run=dry_run)
        verb = "would gain" if dry_run else "gained"
        print(f"   {got['notes']} Wispr note(s): {len(got['files'])} {verb} a "
              f"timestamp, {got['already']} already had one")
        for item in got["files"][:6]:
            print(f"     {item['captured_at']}  {item['file'][:52]}")
        if len(got["files"]) > 6:
            print(f"     … and {len(got['files']) - 6} more")
        for name in got["unknown"]:
            print(f"   ! Wispr no longer has {name}, so it keeps its date only")
    except wispr.WisprError as exc:
        # Not fatal: captures carry their own time in the id, so the rest of the
        # backfill is still worth running.
        print(f"   ! {exc}")

    print("\n2. ingest, so the notes reach the episodes:")
    with closing(db.connect()) as conn:
        stats = episodes.ingest_inbox(conn)
        print(f"   {stats['files']} file(s) read, {stats['episodes_new']} new "
              f"episode(s), {stats['episodes_changed']} changed")
        for problem in stats["problems"][:5]:
            print(f"   ! {problem}")

        counted = conn.execute(
            """SELECT SUM(captured_at IS NOT NULL) AS timed,
                      SUM(via IS NOT NULL) AS routed, COUNT(*) AS n FROM episodes"""
        ).fetchone()
        print(f"   {counted['timed'] or 0} of {counted['n']} note(s) now carry a "
              f"clock time, {counted['routed'] or 0} carry a route")

        if local_only:
            print("\nlocal only, so nothing was sent to Notion.")
            return 0

        print("\n3. Notion, with a PATCH of only these two fields:")
        try:
            sent = notion.send_provenance(conn, dry_run=dry_run, limit=limit)
        except notion.NotionError as exc:
            print(f"   ! {exc}")
            return 1

    for item in sent["changed"][:12]:
        print(f"   {_w(item['when'], 30):<30} {_w(item['via'], 22):<22} "
              f"{_w(item['task'], 34)}")
    if len(sent["changed"]) > 12:
        print(f"   … and {len(sent['changed']) - 12} more")
    if dry_run:
        print(f"\n{len(sent['changed'])} card(s) would be updated. Nothing was sent.")
    else:
        print(f"\n{sent['sent']} card(s) updated"
              + (f", {sent['failed']} failed" if sent["failed"] else ""))
        for err in sent["errors"]:
            print(f"  ! {err}")

    # A rename leaves the old option behind, still offered by every filter
    # dropdown with nothing in it. Reported always, removed only when asked.
    try:
        found = notion.stale_source_options()
    except notion.NotionError as exc:
        print(f"  ! could not check the Source options: {exc}")
        return 1 if sent["failed"] else 0

    if found["stale"]:
        print(f"\n{len(found['stale'])} empty Source option(s) left over: "
              f"{', '.join(found['stale'])}")
        if tidy and not dry_run:
            gone = notion.drop_source_options(set(found["stale"]))
            print(f"   removed {', '.join(gone) or 'nothing'}")
        else:
            print("   nothing is in them. Re-run with --tidy to remove them.")
    for name in found["kept"]:
        print(f"  ! “{name}” is not a route Ruger writes, and "
              f"{found['held'][name]} card(s) still sit in it — left alone")
    return 1 if sent["failed"] else 0


def doctor() -> None:
    import os

    print(f"inbox      {config.INBOX}")
    if config.INBOX.exists():
        files = [p for p in config.INBOX.rglob("*")
                 if p.is_file() and p.suffix.lower() in {".md", ".markdown", ".txt"}
                 and not p.name.startswith(".")]
        print(f"           {len(files)} markdown file(s)")
        for p in files[:10]:
            print(f"             {p.name}")
    else:
        print("           MISSING — create it and drop Granola exports in")

    print(f"database   {config.DB_PATH}"
          f"{'' if config.DB_PATH.exists() else '  (will be created)'}")
    if config.DB_PATH.exists():
        with closing(db.connect()) as conn:
            for table in ("events", "episodes", "commitments"):
                n = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
                print(f"           {table}: {n}")

    print(f"env file   {config.ENV_FILE}"
          f"{'' if config.ENV_FILE.exists() else '  (absent — using process env only)'}")
    print()
    print(f"provider   {config.PROVIDER}")
    print(f"base url   {config.BASE_URL or '(provider default)'}")
    print(f"model      {config.MODEL or '(NOT SET — required for the openai provider)'}")
    print(f"api key    {config.redact(config.API_KEY)}")
    if config.CONTEXT_LENGTH:
        print(f"context    {config.CONTEXT_LENGTH:,} tokens (over-long transcripts refused up front)")

    if config.PROVIDER == "openai":
        print("           note: schema enforcement is NOT available on this path —")
        print("           the verbatim-quote check is what protects the board.")
        if not config.API_KEY:
            print("           ! set PKM_API_KEY")
        if not config.MODEL:
            print("           ! set PKM_MODEL (try: python -m pkm models <substring>)")
    else:
        has_key = bool(
            config.API_KEY
            or os.environ.get("ANTHROPIC_API_KEY")
            or os.environ.get("ANTHROPIC_AUTH_TOKEN")
        )
        if not has_key:
            print("           ! extraction needs one of:")
            print("               export ANTHROPIC_API_KEY=sk-ant-...")
            print("               ant auth login        (a profile the SDK reads)")

    print()
    print(f"me         {', '.join(config.ME_ALIASES)}   (set PKM_ME to your name)")
    print(f"dedup      jaccard >= {config.DEDUP_THRESHOLD}")

    print()
    print(f"notion     {config.redact(config.NOTION_TOKEN)}")
    print(f"board      {config.NOTION_DB or '(not set — run `pkm notion setup`)'}")
    if config.DB_PATH.exists():
        with closing(db.connect()) as conn:
            total = conn.execute("SELECT COUNT(*) AS n FROM commitments").fetchone()["n"]
            sent = conn.execute(
                "SELECT COUNT(*) AS n FROM commitments WHERE external_id IS NOT NULL"
            ).fetchone()["n"]
        print(f"           {sent} of {total} commitment(s) pushed")
    if config.NOTION_TOKEN and not config.NOTION_DB:
        print("           ! no database yet: `pkm notion setup --parent <page url>`")

    print()
    print(f"telegram   {config.redact(config.TELEGRAM_TOKEN)}")
    print(f"           allowed chats: "
          f"{', '.join(str(c) for c in sorted(config.TELEGRAM_CHATS)) or '(none)'}")
    if config.TELEGRAM_TOKEN and not config.TELEGRAM_CHATS:
        print("           ! nobody may write to the board yet, so polling refuses "
              "to start.")
        print("             run: python -m pkm telegram --whoami")

    # Prove the provider actually constructs, without spending a call.
    try:
        from .providers import get_provider

        print(f"resolved   {get_provider().describe()}")
    except Exception as exc:
        print(f"resolved   FAILED: {exc}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pkm", description="Ruger — meetings to a commitment board")
    sub = parser.add_subparsers(dest="cmd")

    p_sync = sub.add_parser("sync", help="ingest the inbox and extract commitments")
    p_sync.add_argument("--table", action="store_true", help="print the board as a table after")
    p_sync.add_argument("--inbox", help="override the inbox path")
    p_sync.add_argument("--push", action="store_true",
                        help="send the result to Notion when it is done")

    p_notion = sub.add_parser("notion", help="check the Notion connection")
    notion_sub = p_notion.add_subparsers(dest="notion_cmd")
    p_nsetup = notion_sub.add_parser("setup", help="create or adopt the database")
    p_nsetup.add_argument("--parent", default="",
                          help="page to create the database under (url or id)")
    p_nsetup.add_argument("--database", default="",
                          help="adopt an existing database instead (url or id)")
    p_nsetup.add_argument("--title", default="", help="database title")

    p_push = sub.add_parser("push", help="create the Notion pages that are missing")
    p_push.add_argument("--dry-run", action="store_true", help="print, send nothing")
    p_push.add_argument("--limit", type=int, help="only the first N (a trial run)")
    p_push.add_argument("--resend", action="store_true",
                        help="also overwrite content on pages that already exist "
                             "(normally Notion owns them)")

    p_pull = sub.add_parser("pull", help="bring status changes back from Notion")
    p_pull.add_argument("--dry-run", action="store_true", help="print, change nothing")
    p_pull.add_argument("--prune", action="store_true",
                        help="archive Notion pages whose commitment is gone here")
    p_pull.add_argument("--keep-missing", action="store_true",
                        help="keep rows whose Notion card you deleted "
                             "(normally they go too)")

    p_archive = sub.add_parser(
        "archive", help="file cards that have been Done for a few days")
    p_archive.add_argument("--days", type=int, default=None,
                           help=f"how long Done is long enough "
                                f"(default {config.ARCHIVE_AFTER_DAYS})")
    p_archive.add_argument("--dry-run", action="store_true",
                           help="print, move nothing")
    p_archive.add_argument("--setup", action="store_true",
                           help="add the Archive option to the Notion Status column")

    p_prov = sub.add_parser(
        "provenance",
        help="backfill when each note was captured and where it came from (§24)")
    p_prov.add_argument("--dry-run", action="store_true",
                        help="print, write and send nothing")
    p_prov.add_argument("--local-only", action="store_true",
                        help="fill the notes and the database, leave Notion alone")
    p_prov.add_argument("--limit", type=int, help="only the first N cards")
    p_prov.add_argument("--tidy", action="store_true",
                        help="also delete Source options left empty by a rename")

    p_depends = sub.add_parser(
        "depends", help="file somebody else's promises under Dependency")
    p_depends.add_argument("--dry-run", action="store_true",
                           help="print, move nothing")
    p_depends.add_argument("--setup", action="store_true",
                           help="add the Dependency option to the Notion Status column")
    p_depends.add_argument("--limit", type=int, help="only the first N")

    sub.add_parser("unlink", help="forget every Notion page id (next push recreates)")

    p_serve = sub.add_parser("serve", help="serve the board")
    p_serve.add_argument("--port", type=int)
    p_serve.add_argument("--host")

    p_table = sub.add_parser("table", help="print the board as a table")
    p_table.add_argument("--area", help="only this area (personal | work)")
    p_table.add_argument("--type", help="only this type of work")
    p_table.add_argument("--priority", help="only this priority")
    p_table.add_argument("--project", help="only this project (§26)")
    p_table.add_argument("--open", action="store_true", dest="open_only",
                         help="hide finished work")
    sub.add_parser("drops", help="show what the quote check rejected")
    sub.add_parser("doctor", help="check configuration")

    p_capture = sub.add_parser(
        "capture", help="turn a dictated or typed line into tasks, and push them")
    p_capture.add_argument("text", nargs="*", help="the note; reads stdin if absent")
    p_capture.add_argument("--no-push", action="store_true",
                           help="extract only, leave it for the next push")
    p_capture.add_argument("--notify", action="store_true",
                           help="report through a macOS notification (for the menu bar)")
    p_capture.add_argument("--json", action="store_true", help="machine-readable")
    # §24. Which box this came from. The menu bar and the SwiftBar plugin pass
    # `menubar`; Telegram passes its own; a terminal default of `cli` is honest
    # rather than flattering, because a card claiming "Menu bar" for something
    # typed here would be a fact nobody established.
    p_capture.add_argument("--via", default="cli",
                           help="where it was captured (menubar | board | cli)")
    p_capture.add_argument("--create", dest="mode", action="store_const", const="create",
                           help="skip the router: treat it as new work")
    p_capture.add_argument("--command", dest="mode", action="store_const", const="command",
                           help="skip the router: treat it as an instruction")

    p_dedupe = sub.add_parser(
        "dedupe", help="find open commitments that are the same job worded differently")
    p_dedupe.add_argument("--apply", action="store_true",
                          help="merge them (default is to print and change nothing)")
    p_dedupe.add_argument("--archive", action="store_true",
                          help="also archive the duplicate's Notion page")
    p_dedupe.add_argument("--only", default="",
                          help="merge just these pairs, as keep:drop,keep:drop")
    p_dedupe.add_argument("--notes", action="store_true",
                          help="only pairs inside ONE note, finished ones included "
                               "— the §25 repair for a note extracted twice")

    p_status = sub.add_parser("status", help="board counts and whether the timer is alive")
    p_status.add_argument("--json", action="store_true", help="machine-readable")
    p_status.add_argument("--swiftbar", action="store_true",
                          help="SwiftBar menu format (see scripts/ruger.5m.sh)")

    p_reval = sub.add_parser(
        "revalidate",
        help="re-check stored drops against the current quote check (no model calls)")
    p_reval.add_argument("--apply", action="store_true",
                         help="actually put the recovered commitments on the board")

    p_wispr = sub.add_parser("wispr", help="import Wispr Flow meetings into the inbox")
    p_wispr.add_argument("--dry-run", action="store_true", help="print, write nothing")
    p_wispr.add_argument("--limit", type=int, help="only the most recent N")
    p_wispr.add_argument("--home", help="override the Wispr Flow data directory")
    p_wispr.add_argument("--inbox", help="override the inbox path")

    p_tag = sub.add_parser(
        "tag", help="tag existing tasks by area, type and priority (§21)")
    p_tag.add_argument("--dry-run", action="store_true",
                       help="print what it would tag, write nothing")
    p_tag.add_argument("--limit", type=int, help="only the first N untagged")
    p_tag.add_argument("--only", help="re-tag these ids even if already decided (comma separated)")
    p_tag.add_argument("--axis", action="append", dest="axes", default=None,
                       help="write only this axis, leaving the others alone "
                            "(repeatable; use with --retag to fill in a new one)")
    p_tag.add_argument("--retag", action="store_true",
                       help="re-decide every task, for when an axis or the "
                            "vocabulary changed (§26)")
    p_tag.add_argument("--include-done", action="store_true",
                       help="also tag finished tasks (default is open work only)")
    p_tag.add_argument("--no-push", action="store_true",
                       help="do not send the tags to Notion")
    p_tag.add_argument("--setup", action="store_true",
                       help="add the tag columns to Notion first "
                            "(Area, Type, Priority, Project)")
    p_tag.add_argument("--counts", action="store_true",
                       help="just show how the open board breaks down")

    p_tg = sub.add_parser(
        "telegram", help="capture tasks from a Telegram bot (long-poll, nothing hosted)")
    p_tg.add_argument("--once", action="store_true",
                      help="one getUpdates cycle, then exit")
    p_tg.add_argument("--whoami", action="store_true",
                      help="print the bot and the chat ids that have messaged it")
    p_tg.add_argument("--no-push", action="store_true",
                      help="extract only, leave it for the next push")
    p_tg.add_argument("--timeout", type=int,
                      help="long-poll seconds (default 30)")

    p_models = sub.add_parser("models", help="list models your endpoint serves")
    p_models.add_argument("pattern", nargs="?", default="", help="filter substring")

    args = parser.parse_args(argv)
    cmd = args.cmd or "run"

    if cmd == "doctor":
        doctor()
        return 0

    if cmd == "models":
        return list_models(args.pattern)

    if cmd == "revalidate":
        with closing(db.connect()) as conn:
            r = sync.revalidate_drops(conn, apply=args.apply)
        if not r["checked"]:
            print("nothing was ever dropped, so there is nothing to re-check.")
            return 0
        print(f"re-checked {r['checked']} dropped commitment(s) against the "
              f"current quote check.\n")
        for item in r["recovered"]:
            print(f"  RECOVER  {item['task']}")
            print(f"           {item['owner']} · {item['meeting']}")
            print(f"           was {item['was']}, now matches after {item['matched']} "
                  f"normalising")
        if r["still_dropped"]:
            print(f"\n  {r['still_dropped']} still rejected (see `pkm drops`)")
        if args.apply:
            print(f"\napplied: {r['created']} added, {r['merged']} merged into existing.")
        elif r["recovered"]:
            print(f"\n{len(r['recovered'])} recoverable. Re-run with --apply to put "
                  f"them on the board.")
        return 0

    if cmd == "notion":
        if getattr(args, "notion_cmd", None) == "setup":
            return notion_setup(args.parent, args.database, args.title)
        return notion_status()

    if cmd == "push":
        from .connectors import notion

        with closing(db.connect()) as conn:
            try:
                stats = notion.push(conn, dry_run=args.dry_run, limit=args.limit,
                                    resend=args.resend)
            except notion.NotionError as exc:
                print(f"! {exc}")
                return 1
            report_push(stats, args.dry_run)
        return 1 if stats["failed"] else 0

    if cmd == "pull":
        from .connectors import notion

        with closing(db.connect()) as conn:
            try:
                stats = notion.pull(conn, dry_run=args.dry_run, prune=args.prune,
                                    forget_missing=not args.keep_missing)
            except notion.NotionError as exc:
                print(f"! {exc}")
                return 1
            report_pull(stats, args.dry_run)
        return 0

    if cmd == "archive":
        from .connectors import notion

        days = config.ARCHIVE_AFTER_DAYS if args.days is None else args.days
        try:
            if args.setup:
                got = notion.ensure_archive_option()
                print(f"{'added' if got['created'] else 'already there'}: "
                      f"“{got['option']}” on the {got['property']} column")
                if got["note"]:
                    print(f"  ! {got['note']}")
        except notion.NotionError as exc:
            print(f"! {exc}")
            return 1

        with closing(db.connect()) as conn:
            try:
                stats = notion.sweep(conn, days=days, dry_run=args.dry_run)
            except notion.NotionError as exc:
                print(f"! {exc}")
                return 1
            report_archive(stats, args.dry_run)
        return 1 if stats["failed"] or not stats["ready"] else 0

    if cmd == "provenance":
        return provenance_backfill(args.dry_run, limit=args.limit,
                                   local_only=args.local_only, tidy=args.tidy)

    if cmd == "depends":
        from .connectors import notion

        try:
            if args.setup:
                got = notion.ensure_dependency_option()
                print(f"{'added' if got['created'] else 'already there'}: "
                      f"“{got['option']}” on the {got['property']} column, "
                      f"position {got['position']} of {len(got['options'])}")
                if got["note"]:
                    print(f"  ! {got['note']}")
        except notion.NotionError as exc:
            print(f"! {exc}")
            return 1

        with closing(db.connect()) as conn:
            try:
                stats = notion.file_dependencies(conn, dry_run=args.dry_run,
                                                 limit=args.limit)
            except notion.NotionError as exc:
                print(f"! {exc}")
                return 1
            report_depends(stats, args.dry_run)
        return 1 if stats["failed"] or not stats["ready"] else 0

    if cmd == "unlink":
        with closing(db.connect()) as conn:
            with db.transaction(conn):
                n = db.clear_push_state(conn)
        print(f"forgot {n} Notion page link(s). The next push recreates them.")
        return 0

    if cmd == "wispr":
        from .connectors import wispr

        try:
            with closing(db.connect()) as conn:
                ignore = db.ignored_notes(conn)
            stats = wispr.export(wispr_home=args.home, inbox=Path(args.inbox)
                                 if args.inbox else None,
                                 limit=args.limit, dry_run=args.dry_run,
                                 ignore=ignore)
        except wispr.WisprError as exc:
            print(f"! {exc}")
            return 1

        verb = "would write" if args.dry_run else "wrote"
        print(f"{stats['meetings']} finished meeting(s) in Wispr Flow")
        print(f"  {verb} {stats['written']}, {stats['unchanged']} already current")
        for name in stats["files"]:
            print(f"    {name}")
        for name in stats["removed"]:
            print(f"  removed stale {name} (same meeting, retitled)")
        for problem in stats["skipped"]:
            print(f"  skipped {problem}")
        # §27. Said out loud on every run: a recording Wispr still holds and Ruger
        # deliberately will not import is exactly the state that looks like a bug
        # in a month. `pkm notes --restore <id>` is the way back.
        for name in stats.get("ignored") or []:
            print(f"  left out, deleted from the board earlier: {name}")
        if stats["written"] and not args.dry_run:
            print("\nnow run: .venv/bin/python -m pkm sync --push")
        return 0

    if cmd == "tag":
        from . import tagger, tags

        if args.counts:
            with closing(db.connect()) as conn:
                for axis in tags.AXES:
                    print(axis)
                    for value, n in db.tag_counts(conn, axis):
                        print(f"  {value or '(untagged)':14} {n}")
                    print()
            return 0

        if args.setup:
            from .connectors import notion

            try:
                added = notion.ensure_schema(config.NOTION_DB)
            except notion.NotionError as exc:
                print(f"! {exc}")
                return 1
            print("Notion columns added: "
                  + (", ".join(added) if added else "none, the board already fits"))

        only = None
        if args.only:
            try:
                only = {int(p) for p in args.only.replace(" ", "").split(",") if p}
            except ValueError:
                print(f"! --only takes commitment ids, got {args.only!r}")
                return 1

        with closing(db.connect()) as conn:
            stats = tagger.run(conn, dry_run=args.dry_run, limit=args.limit,
                               only=only, include_done=args.include_done,
                               push=not args.no_push,
                               retag=getattr(args, "retag", False),
                               axes=set(args.axes) if getattr(args, "axes", None)
                               else None)

        if not stats["considered"]:
            print("every open task already has tags decided. "
                  "`--only <ids>` re-decides specific ones, `--retag` all of them.")
            return 0

        verb = "would tag" if args.dry_run else "tagged"
        for change in stats["changes"]:
            line = tags.summarise(change) or "(no tag fits)"
            print(f"  {change['id']:>4}  {_w(change['task'], 52):54} {line}")
        print()
        print(f"{verb}: {tagger.summarise(stats)}")
        for note in stats["refused"][:10]:
            print(f"  refused {note}")
        if stats["pushed"]:
            print(f"  {stats['pushed']} Notion card(s) updated with tags only")
        if stats["push_error"]:
            print(f"  ! Notion: {stats['push_error']}")
            print("    the tags are on the local board; run `pkm tag --only …` again later")
        if stats["error"]:
            print(f"  ! {stats['error']}")
            return 1
        return 0

    if cmd == "telegram":
        from .connectors import telegram

        if args.whoami:
            try:
                found = telegram.whoami()
            except telegram.TelegramError as exc:
                print(f"! {exc}")
                return 1
            print(f"bot        @{found['bot']}")
            allowed = config.TELEGRAM_CHATS
            print(f"allowed    {', '.join(str(c) for c in sorted(allowed)) or '(nobody yet)'}")
            if not found["chats"]:
                print("\nnobody has messaged the bot yet. Send it anything from your "
                      "phone, then run this again.")
                return 0
            print("\nwaiting to be read:")
            for chat in found["chats"]:
                mark = "allowed" if chat["chat_id"] in allowed else "NOT allowed"
                print(f"  {chat['chat_id']}  {chat['who']}  "
                      f"{chat['messages']} message(s)  [{mark}]")
                if chat["sample"]:
                    print(f"    “{chat['sample']}”")
            print("\nNothing was acknowledged, so those messages are still queued. "
                  "Put your id in .env as PKM_TELEGRAM_CHAT=… and they will be "
                  "captured on the next run.")
            return 0

        with closing(db.connect()) as conn:
            try:
                totals = telegram.run(conn, push=not args.no_push, once=args.once,
                                      timeout=args.timeout,
                                      report=lambda line: print(line, flush=True))
            except telegram.TelegramError as exc:
                print(f"! {exc}")
                return 1
            except KeyboardInterrupt:
                print("\nstopped.")
                return 0
        if totals:
            print(f"{totals['received']} update(s): {totals['captured']} captured, "
                  f"{totals['ignored']} ignored, {totals['deferred']} left for the "
                  f"next sync, {totals['held']} held for retry")
        return 0

    if cmd == "capture":
        from . import capture as capture_mod

        text = " ".join(args.text).strip() if args.text else sys.stdin.read()
        try:
            result = capture_mod.run(text, push=not args.no_push,
                                     mode=getattr(args, "mode", None) or "auto",
                                     via=getattr(args, "via", None))
        except capture_mod.CaptureError as exc:
            result = {"error": str(exc), "tasks": [], "merged": 0, "dropped": 0,
                      "pushed": 0}

        line = capture_mod.summarise(result)
        if args.json:
            import json as _json

            payload = {k: v for k, v in result.items() if k != "tasks"}
            payload["tasks"] = [t["task"] for t in result.get("tasks") or []]
            payload["summary"] = line
            print(_json.dumps(payload, indent=2, default=str))
        elif result.get("kind") == "command":
            print(line)
            for change in result["changes"]:
                print(f"  · {change['line']}")
            for item in result.get("subtasks") or []:
                for step in item["added"]:
                    print(f"      ☐ {step}")
            for note in result["unclear"]:
                print(f"  ? {note}")
            for note in result["refused"]:
                print(f"  ! {note}")
            if result.get("push_error"):
                print(f"  ! Notion: {result['push_error']}")
        else:
            print(line)
            for task in result["tasks"]:
                due = f"  (due {task['due_date']})" if task["due_date"] else ""
                print(f"  · {task['task']}{due}")
            for drop in result.get("drops") or []:
                print(f"  ! dropped [{drop['reason']}] {drop.get('task') or ''}")
            if result.get("push_error"):
                print(f"  ! Notion: {result['push_error']}")

        if args.notify:
            capture_mod.notify("Ruger", line)
        return 1 if result.get("error") else 0

    if cmd == "dedupe":
        from . import similar

        with closing(db.connect()) as conn:
            found = similar.review(conn, include_done=args.notes,
                                   same_note_only=args.notes)
            if not found:
                print("no duplicate commitments found"
                      + (" inside a single note." if args.notes else " among the open ones."))
                return 0

            # §25. `--only 91:105,90:103` narrows a sweep to the pairs a person
            # actually approved. A duplicate is cheap to see and expensive to
            # merge wrongly, so the whole sweep is never the default action.
            wanted = set()
            for chunk in (getattr(args, "only", "") or "").replace(" ", "").split(","):
                if not chunk:
                    continue
                try:
                    a, b = (int(x) for x in chunk.split(":", 1))
                except ValueError:
                    print(f"! could not read {chunk!r} — use keep:drop, e.g. 91:105")
                    return 1
                wanted.add((a, b))
            if wanted:
                found = [p for p in found
                         if (int(p["keep"]["id"]), int(p["drop"]["id"])) in wanted
                         or (int(p["drop"]["id"]), int(p["keep"]["id"])) in wanted]
                if not found:
                    print("none of those pairs is in the sweep. Run without --only "
                          "to see what it found.")
                    return 1

            print(f"{len(found)} pair(s) look like the same job:\n")
            for pair in found:
                keep, drop = pair["keep"], pair["drop"]
                print(f"  keep  #{keep['id']:<4} {_w(keep['task'], 60)}")
                print(f"  merge #{drop['id']:<4} {_w(drop['task'], 60)}")
                print(f"        {pair['how']} · overlap {pair['score']:.2f} · {pair['why']}")
                if pair.get("same_note"):
                    print(f"        both from note {pair['keep']['episode_id']}, "
                          f"extracted twice")
                if pair.get("owner_differs"):
                    # Never silent: folding somebody else's promise into yours
                    # would hide a dependency (§23) inside your own work.
                    print(f"        ! different owners: “{pair['keep']['owner']}” "
                          f"keeps it, “{pair['drop']['owner']}” is merged away")
                print()

            if not args.apply:
                print("nothing changed. Re-run with --apply to merge them, or "
                      "--apply --only keep:drop for the ones you agree with.")
                return 0

            merged, archived = 0, 0
            for pair in found:
                # Re-read: an earlier merge in this run may have removed a row that
                # a later pair also names.
                if db.get_commitment(conn, int(pair["keep"]["id"])) is None:
                    continue
                if db.get_commitment(conn, int(pair["drop"]["id"])) is None:
                    continue
                with db.transaction(conn):
                    outcome = db.merge_commitments(conn, int(pair["keep"]["id"]),
                                                  int(pair["drop"]["id"]))
                merged += 1
                if args.archive and outcome["external_id"]:
                    from .connectors import notion

                    try:
                        notion._request("PATCH", f"/pages/{outcome['external_id']}",
                                        {"archived": True})
                        archived += 1
                    except notion.NotionError as exc:
                        print(f"  ! could not archive {outcome['task'][:40]}: {exc}")

            print(f"merged {merged} pair(s); every mention was kept, so the "
                  f"survivor's count now covers both.")
            if args.archive:
                print(f"archived {archived} duplicate Notion page(s).")
            else:
                leftover = [p for p in found if p["drop"]["external_id"]]
                if leftover:
                    print(f"{len(leftover)} duplicate(s) still have a Notion page. "
                          f"Re-run with --archive, or `pkm pull --prune`.")
        return 0

    if cmd == "status":
        from . import status as status_mod

        mode = "json" if args.json else "swiftbar" if args.swiftbar else "human"
        with closing(db.connect()) as conn:
            print(status_mod.render(conn, mode))
        return 0

    if cmd == "table":
        from . import tags as tags_mod

        where = {}
        for axis in tags_mod.AXES:
            asked = getattr(args, axis, None)
            if not asked:
                continue
            value = tags_mod.normalise(axis, asked)
            if value is None:
                print(f"! {asked!r} is not a valid {axis}. Try: "
                      + ", ".join(tags_mod.values(axis)))
                return 1
            where[axis] = value

        with closing(db.connect()) as conn:
            print_table(conn, where, open_only=args.open_only)
        return 0

    if cmd == "drops":
        with closing(db.connect()) as conn:
            print_drops(conn)
        return 0

    if cmd == "serve":
        server.serve(getattr(args, "host", None), getattr(args, "port", None))
        return 0

    if cmd == "sync":
        with closing(db.connect()) as conn:
            print(f"syncing {config.INBOX} ...")
            stats = sync.run_sync(conn, inbox_path=args.inbox, verbose=True)
            report(stats)
            if args.table:
                print()
                print_table(conn)
            if args.push:
                # A Notion outage must not turn a successful extraction into a
                # failed sync, so this reports and moves on.
                from .connectors import notion

                print()
                try:
                    report_push(notion.push(conn), False)
                except notion.NotionError as exc:
                    print(f"! push skipped: {exc}")
        return 1 if stats["errors"] else 0

    # bare `python -m pkm`: sync, then serve.
    with closing(db.connect()) as conn:
        print(f"syncing {config.INBOX} ...")
        stats = sync.run_sync(conn, verbose=True)
        report(stats)
    print()
    server.serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
