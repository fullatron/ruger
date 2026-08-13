"""The tag vocabulary, and the only place a tag value is judged valid (§21).

Three axes — `area`, `type`, `priority` — each holding at most one value, read
from `pkm/prompts/tags.md` so the vocabulary is editable without touching code.
The same file is rendered into both extraction prompts, which means the list the
model is shown and the list the validator accepts cannot drift apart.

`normalise` is the whole contract: a value in the vocabulary comes back
canonical, and **anything else comes back None**. It never renames, never
guesses at a near-miss and never invents. That is deliberate and it is the same
rule `parse_json_object` follows for packaging: a wrong answer has to stay wrong
so it can be rejected, because a tag quietly corrected to the nearest option is
a task filed under a heading nobody chose.

Precision beats recall here even harder than it does for extraction. A missing
tag is visible — the task sits in the untagged pile and you see it. A wrong tag
hides the task inside a filter you trust, which is worse than no tags at all.
"""

from __future__ import annotations

import re
from pathlib import Path

VOCAB_PATH = Path(__file__).resolve().parent / "prompts" / "tags.md"

# The axes, in the order they read on a card. Adding one means a column in
# `db._ADDED_COLUMNS`, a heading in tags.md and a Notion property — the list here
# is not the only place, and pretending otherwise would break a live board.
#
# `project` is the fourth, added for §26. It is the odd one out in a way worth
# knowing: `area`, `type` and `priority` are vocabularies about the *kind* of work
# and change almost never, while a project list is a picture of what you happen to
# be doing and will be edited as often as the work turns over. Same machinery,
# different lifetime.
AXES = ("area", "type", "priority", "project")

# Only used when the vocabulary file is missing or unreadable. Not a copy of the
# file to fall back on cheerfully: it keeps `pkm sync` working rather than
# failing every extraction, and `problems()` reports the situation.
_FALLBACK = {
    "area": ("personal", "work"),
    "type": ("content", "research", "ops", "positioning"),
    "priority": ("P0", "P1", "P2"),
    # Empty on purpose: there is no sensible built-in list of somebody's projects,
    # and inventing one would put a wrong grouping on every card if the file went
    # missing. An empty vocabulary means `normalise` refuses everything, so the
    # axis reads as untagged rather than as wrong.
    "project": (),
}

# `## area` opens a section; the values are the first cell of each table row.
_HEADING = re.compile(r"^##\s+([a-z_]+)\s*$")
_ROW = re.compile(r"^\|\s*`([^`]+)`\s*\|")

_cache: dict | None = None


def load(path: Path | None = None) -> dict[str, tuple[str, ...]]:
    """Read the vocabulary. Cached, because it is read once per model call.

    Parsed out of the markdown rather than kept in a second machine-readable
    file: two files would need to agree, and the one a human edits is the one
    that would win in practice and lose in code.
    """
    global _cache
    if path is None and _cache is not None:
        return _cache

    target = path or VOCAB_PATH
    found: dict[str, list[str]] = {}
    try:
        section = ""
        for raw in target.read_text(encoding="utf-8").splitlines():
            heading = _HEADING.match(raw.strip())
            if heading:
                section = heading.group(1)
                if section in AXES:
                    found.setdefault(section, [])
                continue
            if section not in AXES:
                continue
            row = _ROW.match(raw.strip())
            if row:
                value = row.group(1).strip()
                if value and value not in found[section]:
                    found[section].append(value)
    except OSError:
        found = {}

    vocab = {axis: tuple(found.get(axis) or _FALLBACK[axis]) for axis in AXES}
    if path is None:
        _cache = vocab
    return vocab


def reload() -> dict[str, tuple[str, ...]]:
    """Drop the cache. For tests, and for anything that edits tags.md at runtime."""
    global _cache
    _cache = None
    return load()


def problems(path: Path | None = None) -> list[str]:
    """What is wrong with the vocabulary file, for `pkm doctor`.

    An axis silently falling back to the built-in list is the failure worth
    naming: extraction keeps working, so nothing else would ever tell you the
    file you are editing is not being read.
    """
    target = path or VOCAB_PATH
    if not target.exists():
        return [f"{target.name} is missing, so the built-in vocabulary is in use"]

    out = []
    vocab = load(path=target)
    for axis in AXES:
        if axis in _raw_sections(target) or vocab[axis] != _FALLBACK[axis]:
            continue
        if not _FALLBACK[axis]:
            # No built-in list to fall back ON, so the axis is simply off. Said
            # plainly, because a silently disabled axis reads as a broken model.
            out.append(f"no `## {axis}` section in {target.name}, so nothing is "
                       f"tagged with a {axis}")
        else:
            out.append(f"no `## {axis}` section in {target.name}, using the built-in list")
    return out


def _raw_sections(path: Path) -> set[str]:
    try:
        return {m.group(1) for m in
                (_HEADING.match(line.strip()) for line in
                 path.read_text(encoding="utf-8").splitlines()) if m}
    except OSError:
        return set()


def values(axis: str) -> tuple[str, ...]:
    return load().get(axis, ())


def normalise(axis: str, value, vocab: dict | None = None) -> str | None:
    """The canonical value, or None. Never a guess.

    Case and surrounding punctuation are packaging, so they are repaired: a model
    answering "Work" or "p0" meant the option. Anything that is not one of the
    options after that is dropped — `positioning-strategy` is not `positioning`,
    because deciding it was would be inventing the answer.
    """
    if value is None:
        return None
    text = str(value).strip().strip("`\"'").strip()
    if not text or text.lower() in ("none", "null", "n/a", "-", "unknown", "unset"):
        return None

    options = (vocab or load()).get(axis) or ()
    folded = text.casefold()
    for option in options:
        if folded == option.casefold():
            return option
    return None


def read(record, vocab: dict | None = None) -> dict[str, str | None]:
    """Pull all three axes off a model response or a row. Missing reads as None."""
    vocab = vocab or load()
    get = record.get if hasattr(record, "get") else (lambda k, d=None: _row(record, k, d))
    return {axis: normalise(axis, get(axis, None), vocab) for axis in AXES}


def _row(record, key, default=None):
    try:
        return record[key] if key in record.keys() else default
    except (TypeError, AttributeError, KeyError, IndexError):
        return default


def summarise(record) -> str:
    """`work · ops · P0` for a terminal line. Empty string when untagged."""
    got = read(record)
    return " · ".join(got[axis] for axis in AXES if got[axis])


def for_prompt(vocab: dict | None = None) -> str:
    """The vocabulary as the prompts show it, so both read one source.

    Rendered rather than duplicated into the prompt files: a list pasted into two
    prompts is a list that disagrees with itself by the second edit.
    """
    vocab = vocab or load()
    lines = []
    for axis in AXES:
        options = vocab.get(axis) or ()
        # An axis with no values is left out of the prompt entirely. Offering
        # "`project`:  | `null`" invites the model to fill the gap with something
        # of its own, which is the sprawl the closed list exists to prevent (§26).
        if not options:
            continue
        lines.append(f"- `{axis}`: " + " | ".join(f"`{o}`" for o in options)
                     + " | `null`")
    return "\n".join(lines)
