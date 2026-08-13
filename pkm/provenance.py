"""Where a note came from, and when it was captured (§24).

Two questions a card could not answer: **when was this said** and **where did it
come in from**. Both facts existed and were being thrown away — Wispr's database
holds `createdAt` and `endedAt` to the millisecond and `meeting_date` truncated
them to a calendar date, and `capture.write_note` knew the exact local time and
kept it only in the filename.

So an episode now carries `captured_at` (when the thing happened), `ended_at`
(when it stopped, for anything with a span) and `via` (the route it arrived by).

`via` is a **closed vocabulary**, the same rule as `tags.py`: a value in the list
comes back canonical and anything else comes back None. It is small enough to
live in code rather than a markdown file, because unlike the tag list it is not
something to sit and tune — a value here means a new writer somewhere in the
codebase, so the edit is never only to this list.

The historical value is `capture`, and it is honest rather than tidy: 34 captures
were on the board before any of this was recorded, and Telegram had already run,
so it is knowable that they were dictated or typed and **not** knowable on which
device. Guessing "Menu bar capture" for them would put a fact on a card that
nobody established, so the label says the route is unknown instead.

**A label names the thing you would go and open.** The first version of this list
used the internal words — "Capture", "Extracted", "Board" — and they failed the
only test that matters: reading one on a card did not tell you where to look.
Every capture route now says *capture* and says which box.
"""

from __future__ import annotations

import re
from datetime import datetime

# Route -> how it reads on a card.
#
# **A label names the thing you would go and open.** The first cut used the
# internal words — "Capture", "Extracted", "Board" — and they failed the only test
# that matters: reading one on a card did not tell you where to look. So every
# capture route says *capture* and says which box, and the two that are not
# captures say what they are instead.
#
# Changing a label rewrites what is stored in Notion's Source column, so a change
# here is a migration: re-run `pkm provenance` to move every card onto the new
# name, and the old option is left empty for `--tidy` to remove.
VIA = {
    # Not a capture: a recorded call, and the place to trace it back to is the
    # Wispr Flow app, where the transcript and the audio still are.
    "wispr": "Wispr Flow call",
    "telegram": "Telegram capture",
    "menubar": "Menu bar capture",
    "cli": "Terminal capture",
    # The paste and upload boxes in the local board, findable under Sources.
    "board": "Pasted in the board",
    # A capture from before the route was recorded. Named for what it cannot tell
    # you rather than left looking like a route of its own: the menu bar and
    # Telegram share `capture.run`, so which box it was is genuinely unknowable.
    # See the module docstring.
    "capture": "Capture (route unknown)",
    # A markdown file dropped into ~/.pkm/inbox by hand, which is D2's original
    # and still-supported path in.
    "inbox": "Dropped into the inbox",
    # No note at all: a task typed straight into the board (`origin='manual'`).
    # There is nothing to trace back to, and the label says so.
    "hand": "Added by hand",
}

# Written by `capture.write_note` and parsed back out for anything that predates
# `captured_at`: local time, to the microsecond, and the only record of when a
# capture happened on the old notes.
_CAPTURE_STAMP = re.compile(r"^capture-(\d{8})-(\d{6})")


def _key(value: str) -> str:
    return "".join(str(value).split()).casefold()


# Every label reads back to its own code, derived rather than typed out: a label
# is the value stored in Notion, so a card written before a rename has to keep
# parsing. Building this by hand is how a rename would strand one.
_LABELS = {_key(label): code for code, label in VIA.items()}

# Words people (and older versions of this code) use for the same routes. The
# short ones matter most: "Capture" was the label until the names were reworked.
_ALIASES = {
    "wisprflow": "wispr", "wispr": "wispr",
    "menu": "menubar", "menubar": "menubar", "menubarapp": "menubar",
    "menuwidget": "menubar", "widget": "menubar", "swiftbar": "menubar",
    "phone": "telegram", "telegram": "telegram",
    "ui": "board", "web": "board", "board": "board", "paste": "board",
    "terminal": "cli", "cli": "cli",
    "capture": "capture",
    "file": "inbox", "inbox": "inbox", "inboxfile": "inbox",
    "manual": "hand", "byhand": "hand", "hand": "hand",
}

# "Extracted" is deliberately NOT an alias. It was the old Source value for
# everything a model read — a Wispr call and a phone capture alike — so reading it
# as any one route would be inventing the answer. Seen in frontmatter it returns
# None and `infer` decides from the note's id instead.


def normalise(value) -> str | None:
    """The canonical route, or None. Repairs packaging only, never meaning.

    Reads three things back: a code, a current label, and a word we have used for
    that route before — including the labels this vocabulary used to carry, so a
    card written under the old names is still understood after the rename.
    """
    if value is None:
        return None
    text = str(value).strip().strip("`\"'").strip()
    if not text or text.casefold() in ("none", "null", "unknown", "-"):
        return None
    key = _key(text)
    for code in (key, _LABELS.get(key), _ALIASES.get(key)):
        if code in VIA:
            return code
    return None


def label(code) -> str:
    """How a route reads on a card. Empty string when we do not know."""
    return VIA.get(normalise(code) or "", "")


def infer(external_id: str | None = None, kind: str | None = None,
          origin: str | None = None) -> str | None:
    """The route for a note that never recorded one.

    Only what the id actually proves. A `wispr-` prefix is written by exactly one
    writer, so it is certain; a `capture-` prefix proves a capture and nothing
    more, because the menu bar and Telegram share `capture.run`. Everything else
    reaching the inbox as a file is a file somebody put there.
    """
    if origin == "manual":
        return "hand"
    ident = str(external_id or "")
    if ident.startswith("wispr-"):
        return "wispr"
    if ident.startswith("capture-"):
        return "capture"
    if kind == "capture":
        return "capture"
    return "inbox" if ident else None


def stamp_from_id(external_id: str | None) -> str | None:
    """The local timestamp buried in a capture id, as an ISO string.

    `capture-20260812-002502-609731` is 00:25:02 local on 12 August. It is the
    only record of when the older captures happened, which is what makes the
    backfill exact for them rather than a guess at the tick that ingested them.
    """
    match = _CAPTURE_STAMP.match(str(external_id or ""))
    if not match:
        return None
    try:
        naive = datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S")
    except ValueError:
        return None
    return naive.astimezone().isoformat(timespec="seconds")


def parse(value) -> datetime | None:
    """An ISO timestamp from frontmatter or the database, or None.

    Tolerant on purpose: a date with no time is not a capture time, so it is
    refused rather than promoted to midnight — a card reading "00:00" would be
    stating something nobody knows.
    """
    text = str(value or "").strip().strip("\"'")
    if not text or len(text) <= 10:
        return None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.astimezone()


def when(captured_at=None, ended_at=None, fallback: str | None = None) -> str:
    """"11 Aug 2026, 00:19–00:27 IST", or the plain date when there is no time.

    Rendered in the reader's own zone with a zone name, because "00:19" with no
    zone on a board you read on a laptop that travels is a number you cannot act
    on. A span collapses to one time when it is under a minute long.
    """
    start = parse(captured_at)
    if not start:
        return str(fallback or "")
    start = start.astimezone()
    end = parse(ended_at)
    out = start.strftime("%-d %b %Y, %H:%M")
    if end:
        end = end.astimezone()
        if end > start and (end - start).total_seconds() >= 60:
            out += end.strftime("–%H:%M")
    zone = start.strftime("%Z")
    return f"{out} {zone}".strip()


def describe(row) -> str:
    """The provenance line: when, by what route, from which note, with whom.

    One line, and every part optional, because this has to read sensibly for a
    task typed by hand as well as for a recorded call.
    """
    get = row.get if hasattr(row, "get") else (lambda k, d=None: _field(row, k, d))
    stamp = when(get("captured_at"), get("ended_at"), get("meeting_date"))
    route = label(get("via")) or label(
        infer(get("episode_external_id"), get("kind"), get("origin")))

    parts = []
    if stamp:
        parts.append(f"Captured {stamp}")
    if route:
        parts.append(f"via {route}" if stamp else route)
    if get("meeting"):
        parts.append(str(get("meeting")))
    people = get("participants")
    if isinstance(people, str):
        try:
            import json
            people = json.loads(people or "[]")
        except ValueError:
            people = []
    if people:
        parts.append("with " + ", ".join(str(p) for p in people))
    return " · ".join(parts)


def _field(row, key, default=None):
    try:
        return row[key] if key in row.keys() else default
    except (TypeError, AttributeError, KeyError, IndexError):
        return default
