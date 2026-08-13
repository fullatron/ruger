# Ruger v0 — Granola meetings → commitments → Notion

**Scope:** meetings only. One source, one processing layer, two outputs.
Email and Slack come later and must not require a rewrite.

Supersedes the full PRD for now. That document stays valid as the destination;
this one is the first leg.

> **Status: v0 is built and running.** Updated 2026-08-04 to describe what the
> code actually does. Sections 1–8 keep their original numbering because
> `CLAUDE.md` cites them. Where the original intent and the built thing differ,
> the difference is called out rather than quietly overwritten — the record of
> what changed is the useful part.
>
> Two things this document originally referenced never existed: a "main PRD"
> holding the schema, and a `board.html` that "already has the layout, palette,
> type and interactions". Both were designed from the constraints fixed here.

---

## 1. What it does

Reads Granola meeting transcripts, extracts the commitments made out loud —
mine and other people's — verifies each one against the transcript, and puts
them somewhere I will actually look.

**Two outputs, one processing layer:**

- a local board on `127.0.0.1:8765` for reviewing and correcting what was
  extracted, which is where you catch a bad card;
- a **Notion database** for living with the list day to day, because Notion
  already has views, filters, mobile, reminders and sharing, and none of that
  should be rebuilt here.

The centre of gravity moved during the build. v0 began as "a local commitment
board" and ended as **an ingestion and processing layer that feeds a board you
already use**. The local board did not go away — correcting extractions needs
the evidence next to the task, which a generic task tool cannot show — but it is
no longer where the work happens. See D9 and §9.

## 2. Why this slice first

Meetings are where commitments actually get spoken. Email and Slack mostly
*reference* decisions made in a call. Extraction quality is also highest here:
a transcript has clear speakers and clear promises, so if the extraction prompt
can't work on meetings it won't work anywhere.

Held up. The one surprise was the opposite of expected: Granola's *exported*
notes are already summarised, so they read as tidy bullet lists rather than
turn-by-turn dialogue. That broke an assumption in §5 about speaker labelling —
noted there.

## 3. Decisions

**D1 — Storage stays the full schema.** `events` → `episodes` → `commitments`,
even though only `source='meeting'` is populated. This is the whole reason
adding Slack later is a connector and not a migration. Do not build a simpler
meetings-only table, and do not drop `episode_events` because it is 1:1 today.

*Held.* `episode_events` is many-to-many as specced.

**D2 — Ingest via `~/.pkm/inbox/`.** Markdown files with frontmatter. Manual
copy-paste out of Granola for v0; automate the local-token pull once the
extraction is proven. Never make the undocumented API a dependency of the build.

*Held, and extended.* Pasting a note into the UI **writes a file to the inbox
first**, then ingests it through the ordinary connector. So there is still
exactly one ingest path and the database stays a derived thing you can delete
and rebuild. Nothing inserts straight into `events`.

**D3 — Both directions.** `direction='mine'` when I made the promise,
`'theirs'` when someone made it to me. Distinct colours on the board, because
these are two different kinds of anxiety and merging them makes the board
useless.

*Held; colours changed.* Indigo/teal became Notion's own purple `#9a6dd7` for
mine and green `#4dab9a` for theirs when the UI was rebuilt to Notion's design
language (D10). The distinction is the point, not the specific hues. It survives
the trip to Notion as select-option colours on a `Direction` property.

**D4 — One task, with a mention count.** When a new meeting produces a
commitment that matches an existing open one (same owner, similar text), do
**not** create a second row. Append to `commitments.mentions` and bump the
count. A task promised three weeks running is the most interesting thing on the
board and the card shows it.

Matching: same `owner`, plus normalised-text similarity above a threshold, among
open rows only. Token-overlap Jaccard over lowercased, stopworded tokens, ≥0.6.

*Held.* The LLM tie-break was never needed. `owner` is matched on a normalised
form that folds `PKM_ME` aliases and first person to `me`.

One refinement the build forced: **within a single meeting, a commitment's
identity is its QUOTE, not its task text.** Re-extraction that matched on task
text created a duplicate whenever a human had renamed a card, because the rename
dropped it below 0.6. The quote is a verbatim transcript line, so it survives
rewording. Cross-meeting merging still keys on task text — see §8 for the known
gap that leaves.

**D5 — Every task keeps its evidence.** The verbatim line that produced it, the
speaker, the meeting, the date. On the card face, not hidden in a detail view.
It's what makes a wrong extraction obvious in half a second instead of quietly
rotting on the board.

*Held, and carried into Notion.* Each pushed page gets the quote as an
`Evidence` property **and** as a quote block in the page body, so the evidence
does not stay behind when the task leaves.

**D6 — Board state lives in SQLite, not the browser.** Checking a box PATCHes
the server. No localStorage.

*Held.*

**D7 — Columns are status; grouping adds swimlanes.** To do / Doing / Done
across the top, optional rows by meeting or by person. Same renderer for all
three views.

*Held until §12, then removed.* The columns were a second task tracker that
disagreed with Notion, so the board became a log instead. Status is Notion's.

**D8 — One place knows which model answers.** `pkm/providers/` is the only code
aware of the provider. Everything downstream treats a response as untrusted
either way.

- `anthropic` (default) — native structured outputs, so the JSON shape is
  enforced server-side.
- `gemini` — Gemini's OpenAI-compatible endpoint; honours `json_schema`.
- `openai` — any other `/v1/chat/completions` endpoint. Selected automatically
  when a base URL is set.

**Never assume a requested schema was applied.** Featherless serving
`google/gemma-4-31B-it` (measured 2026-08-04) returns HTTP 200 for a
`json_schema` request and silently ignores it, inventing its own key names.
Accepted-but-unenforced is worse than unsupported, because it looks like it
worked. So the OpenAI-compatible provider judges a response by **the shape that
came back, not the status code**, and walks down
`json_schema → json_object → plain prompting`, remembering what worked.

*Added during the build.* Not in the original document, which assumed one model.

**D9 — The board you live in is not the board Ruger draws.** Ruger's job ends at
a commitment that survived the quote check. Where you *work* the list is a
separate question, answered by pushing to Notion.

Each direction owns different fields:

| | `push` | `pull` |
|---|---|---|
| task, owner, direction, due, evidence, meeting | **writes** | ignores |
| status | writes **once**, at page creation | **reads back** |

**Push must never re-send status.** It is set when the page is created and never
again, so a card you dragged to Done stays there. The deliberate cost: once
pushed, ticking something off on the *local* board no longer reaches Notion.
Notion owns which column a card sits in.

*Extended twice.* §11 added one narrow exception, `force_status`, for a card an
instruction explicitly moved. §12 went further: Notion owns a card's **content**
too, so push creates and never overwrites. The local board stopped tracking
status at all, which is what made this decision stop being confusing.

*Added during the build.* Detail in §9.

**D10 — The UI is Notion's dark design language, specifically.** Everything is
driven by custom properties: one spacing scale, one radius scale, and elevation
built from a **lighter edge** plus a shadow that varies with height.

The mistake worth remembering: Notion's own card shadow is
`rgba(15,15,15,.1) 0 0 0 1px`, which is dark-on-white and correct in *their*
light mode. Copied into a `#191919` dark theme it is invisible, so every card
rendered as a flat rectangle and the whole UI read as unfinished placeholder
boxes. **On a dark ground, depth comes from a lighter edge, not a darker
shadow.**

*Added during the build.* Full token tables in `CLAUDE.md`.

## 4. Data

The full `events` → `episodes` → `commitments` schema, plus on `commitments`:

```sql
mention_count  INTEGER NOT NULL DEFAULT 1
mentions       TEXT     -- JSON array of ISO dates, oldest first

-- where the row came from, and whether a human has touched its content
origin         TEXT    NOT NULL DEFAULT 'extracted'  -- 'extracted' | 'manual'
edited         INTEGER NOT NULL DEFAULT 0

-- where it lives in the board the human actually works in
external_id    TEXT     -- Notion page id, NULL = never pushed
external_url   TEXT
pushed_at      TEXT
```

Plus `commitment_mentions` (the history behind `mention_count`: what was said,
when, by whom) and `extraction_drops` (every rejected commitment, with the
model's original JSON).

`status` is `'todo' | 'doing' | 'done'` on the board. The main PRD's
`'open'|'done'|'dropped'` collapses to this: `todo` and `doing` are both open.
Store the board value; derive the other when email/Slack arrive.

`origin` and `edited` exist so **refresh cannot undo human work** — see §8.
`external_id` is what makes push idempotent: without a stored page id, every
push would create a duplicate page for every row.

**Any column added after the first release needs an explicit `ALTER`.**
`CREATE TABLE IF NOT EXISTS` does nothing to a table that already exists, so
without one a database with real data in it breaks on the next query.

Keeping `extraction_drops` paid for itself. When the quote check improved, three
wrongly-dropped commitments were recovered from stored payloads with **no model
call** — `pkm revalidate` re-runs the current checker over what is already on
disk.

## 5. Extraction

One model call per meeting episode. Return JSON only:

```json
{ "commitments": [ {
    "task": "imperative phrasing, one line, no hedging",
    "direction": "mine" | "theirs",
    "owner": "name as spoken, or 'me'",
    "due_date": "YYYY-MM-DD or null",
    "quote": "verbatim from the transcript",
    "speaker": "who said it"
} ] }
```

Rules for the prompt:
- Only things someone committed to **doing**. Not topics discussed, not
  decisions made, not ideas raised. If nothing was promised, return `[]` — an
  empty board is correct output, not a failure.
- `quote` must appear verbatim in the transcript. Verify this in code and drop
  any commitment that fails, rather than trusting the model. This one check
  catches most hallucinated tasks; it is the highest-value code in the repo.
- Resolve relative dates ("by Friday", "next week") against the meeting date,
  which is passed in.

Model: `claude-haiku-4-5` on the Anthropic path. Cost is a couple of cents per
meeting. Overridable per D8.

**The quote check is tiered, and source-agnostic.** A match is recorded as
`exact`, `whitespace`, or `markup`; anything else is dropped as `not_found` or
`too_short`. The `markup` tier strips markdown, Slack and HTML formatting —
emphasis delimiters, links, bullets, blockquote and heading markers — before
comparing.

That tier was added after a real failure. Granola renders its "Next Steps"
section in bold, so a line stored as `- **Raise 50% of outstanding invoice**`
did not match the model's clean quote, and **every commitment in that block was
silently rejected.** The fix is deliberately not Granola-specific: any source
that decorates its text would have caused the same thing.

**Correction to the original §5.** It specified: *"Speaker attribution comes
from Granola's mic-vs-system labelling — microphone is me."* This is not
available. Granola's exported notes are summaries and carry no per-turn mic
labels. Attribution instead comes from **`PKM_ME`** — a comma-separated list of
your own names and aliases, folded to `me` during normalisation. Set it
correctly or every promise you made is filed as one made to you.

## 6. Board

Single localhost page, Python stdlib `http.server`. No Node, no React, no
bundler, no build step. `pkm/board.html` is the whole UI.

The original three endpoints grew into the set below, because controlling the
output turned out to matter more than viewing it.

| | |
|---|---|
| `GET /api/tasks` | all commitments with meeting + evidence joined |
| `PATCH /api/tasks/{id}` | status (drag or checkbox) **and** content edits |
| `POST /api/tasks` | add a task by hand, attached to a meeting |
| `DELETE /api/tasks/{id}` | |
| `POST /api/sync` | inbox ingest → extraction → return count |
| `GET /api/notes` · `GET /api/notes/{id}` | sources, and one source with its exact stored transcript, its tasks and its drops |
| `POST /api/notes` · `POST /api/uploads` | paste or upload a note (writes to the inbox first, per D2) |
| `DELETE /api/notes/{id}` | removes rows; moves the file to `~/.pkm/trash` |
| `POST /api/notes/{id}/reextract` | re-run extraction for one meeting and **merge** |
| `GET`/`PUT /api/config` · `POST /api/config/test` · `POST /api/config/reveal` · `GET /api/config/models` | credentials, visible and editable |
| `GET /api/version` | so a stale server process announces itself |

Card face shows: task text, the verbatim quote with speaker, source meeting, due
date (red when overdue), and mention pips. Clicking opens a panel with the full
history of when it was raised, and every field editable.

**Writes require an `X-Ruger: 1` header.** The process holds API keys and any
page in the browser can reach localhost; a custom header forces a CORS preflight
this server never approves. There is an Origin check too, and no permissive
CORS. `PKM_DB` and `PKM_INBOX` are deliberately **not** writable over HTTP — a
browser must not be able to repoint the database.

**`GET /api/version`** exists because of a real hour lost: `board.html` is read
from disk per request, so an old running server happily serves the *new* page
while routing on *old* code. Every new endpoint 404s and the page spins forever.
The page now checks the version and shows a red banner telling you to restart.

## 7. Done when

All met.

- [x] Drop real Granola exports into `~/.pkm/inbox`, run one command, open
      localhost to a board where **most tasks are ones I recognise as real.**
- [x] Checking a box survives a refresh.
- [x] Re-running the sync on the same files produces zero duplicate cards.
- [x] A commitment repeated across two meetings shows as one card reading `2×`.

Plus, added later:

- [x] Refreshing a meeting's extraction never undoes human work.
- [x] `pkm push` twice in a row creates nothing the second time.
- [x] A card dragged to Done in Notion stays in Done across later pushes.

Precision beats recall. Ten right tasks is a tool I open daily; thirty tasks
where twelve are noise is a tab I close. When tuning the prompt, prefer dropping
a borderline task over surfacing it.

**Tests:** no framework — scripts that print PASS/FAIL and exit non-zero.
**364 assertions** across seven suites. Everything except `test_live.py` feeds
canned model output through the real validator, dedup and store path, so it
costs nothing and needs no key. All use temp dirs and in-memory or temp SQLite;
none touch `~/.pkm`.

## 8. Not in v0

Auto-closing loops (detecting that a later meeting resolved a task), email,
Slack, embeddings, entity resolution beyond speaker names, the MCP server,
notifications, a morning digest.

The MCP server is a Phase 2 wrapper over the same tables. Don't scaffold it now.

**Two items were built anyway, on explicit instruction:** due-date editing and
adding a task by hand. Everything else on the list still stands.

Adding those forced a rule that is easy to break by accident. **Refresh must
never undo human work.** `sync.reextract_episode` MERGES; it does not clear the
episode first. Manual rows (`origin='manual'`) are untouched, rows a human
edited (`edited=1`) keep their wording and only get fresh evidence, and rows the
model stops returning are kept and reported rather than deleted — a worse second
extraction must not lose a real commitment.

### Known gaps

- **Cross-meeting dedup still keys on task text.** Two cards on the live board
  came from near-identical quotes but wordings sharing almost no tokens, so
  Jaccard scored them below 0.6 and both survived. Within a meeting this is
  already fixed by matching on quote (D4); across meetings it is not.
- **Granola's local API is still not automated** — step 4 below.
- **The Notion token has no Settings-page field.** It lives in `.env`, which is
  where `pkm notion setup` writes the database id too.

## 9. The Notion layer

`pkm/connectors/notion.py`. The local SQLite database stays the source of truth
for content; the Notion database is derived from it and rebuildable.

```bash
pkm notion                      # who the token is, and what it can see
pkm notion setup --parent URL   # create the database
pkm notion setup --database URL # or adopt one you already have
pkm push --dry-run              # what would go out
pkm push                        # send it
pkm pull                        # bring status changes back
pkm unlink                      # forget page ids; next push rebuilds
pkm sync --push                 # the whole chain
```

Two setup steps happen on Notion's side and no API call can do them for you:
create an internal integration for the token, then share the target page or
database with that integration. Skip the second and every call returns 404.

**Never assume the target database has Ruger's shape.** `board_profile` reads it
once before any write and fits every page to what came back. The live database
this was first pointed at — a stock Notion "Tasks" template — differed in both
ways that matter:

- its title column is called **`Name`**, not `Task`. A hardcoded title key
  creates a set of untitled cards.
- its Status is Notion's real **`status`** type offering *Not started / In
  progress / Done*. That needs `{"status": …}`, not `{"select": …}`, **and its
  options cannot be created over the API** — so writing Ruger's own `"To do"` is
  a 400 on every single page.

So local status is mapped onto an option that already exists, reading the
column's own vocabulary back through the same aliases `pull` uses. If nothing
matches, status is omitted rather than forced: a card in the default column is
recoverable, a card that 400'd and never arrived is not.

Reading status back is deliberately generous — renaming a Notion column is a
normal thing to do, so "Not started", "WIP" and "Completed" are all understood.
Anything unrecognised is left alone and counted, never guessed at.

**Nothing deletes across the boundary by default.** A Notion page whose
commitment is gone here is reported as orphaned and only archived with
`--prune`. A row whose page vanished from Notion is reported and kept. Same rule
as refresh.

The API version is pinned. Later Notion versions split a database into "data
sources" and change the shape of a page's `parent`, so the version is part of
the contract this connector implements, not an incidental header.

---

## 10. Capture — a task the moment you think of it

The meeting path is retrospective: something was said, and Ruger finds it later.
The gap it leaves is the thought you have walking away from the call. Capture
closes it: one keystroke, say what needs doing, and it is in Notion before you
have finished putting the laptop down.

**D11 — a capture is just another note in the inbox.** The dictated text is
written to `~/.pkm/inbox` and then read back through the ordinary connector, so
ingest → extract → dedup → push is one path with one more producer on the front
of it. No direct-to-Notion route, no second extractor, and the local board stays
the place a bad reading gets fixed (D5). This is D2 holding for a third time,
after the paste box and the Wispr importer.

**D12 — the microphone is Wispr Flow's, not Ruger's.** The menu item opens a
focused native dialog; you type into it, or hit your dictation shortcut and speak
into it. Ruger records no audio, ships no audio anywhere, and needs no
transcription model.

That is not a workaround, it is the better design. The extraction model on this
machine is `google/gemma-4-31B-it`, which is text-only, so audio would mean
switching providers or carrying a local Whisper — a second model, a second
failure mode, and a slower round trip, to reproduce a capability already running
on the machine. Recording behind a flag stays available if a hands-free version
is ever wanted; it is deliberately not built.

*SwiftBar cannot host a text field or a live mic — its plugins are text output
plus click actions. A dialog is the only seamless option available, which is why
this is a dialog.*

**D13 — straight through to Notion, then a notification.** Extract and push
without asking, then say what happened: "2 tasks added". A confirmation step
would add a click to the one flow whose entire value is that it is instant, and
the correction surface already exists in two places. The accepted cost: a
misheard word reaches Notion and is fixed there or on the board.

**D14 — captures own their prompt, and their quote thresholds.**
`prompts/extract_capture.md` is a separate file, because the meeting prompt is
tuned to be ruthless about chatter — *not ideas raised, not things someone
"should" do, drop anything with no named owner* — and a capture is the exact
opposite: deliberate, terse, and usually unaddressed. Run through the meeting
rules, "book the trade show banner" is an idea with no owner and gets dropped.

Owner defaults to **me** unless a name is spoken: "send Maya the deck" is mine,
"Maya is sending me the deck" is Maya's. §5's mine/theirs split stays meaningful
without making you narrate pronouns.

The quote minimums also have to move. §5 requires four words and fifteen
characters, which is right for a transcript and wrong for a note that is one
sentence long: "book the banner" is three words and would be dropped as
`too_short`. For `kind='capture'` the floor is two words and six characters.
**The contiguous-span requirement does not move** — that is the part that catches
invention, and it is the reason this is a threshold change rather than an
exemption.

**D15 — `kind='capture'`, not a new `source`.** `events.source` is constrained to
`meeting | email | slack`, and widening a SQLite `CHECK` means rebuilding the
table under a live database. `episodes.kind` carries no constraint, so a capture
is `source='meeting'`, `kind='capture'` at zero migration cost. D1's schema is
untouched.

**D16 — the menu bar item is a native app, because the box has to be there
already.** SwiftBar was the first version and it could not get there: its plugins
are text output plus click actions with no input widget, so capture was a second
click into a separate window. `menubar/RugerBar.swift` is an `NSStatusItem` whose
click opens a popover with the box focused and the counts underneath.

It owns no logic. Counts come from `pkm status --json`, a capture goes to
`pkm capture --notify`, and the test suite asserts the JSON keys the Swift reads —
rename one and the app would quietly render zeros. That is what keeps a compiled
component from becoming a second source of truth about the board.

*This is the repo's only build step, and it stays optional: `pkm status` and
`pkm capture` work without it. No app bundle, because a plain executable with an
`.accessory` policy is already a menu bar app.*

Also worth recording, because it looked like a limit and was not: AppleScript's
`display dialog` gives a **one-line** field that scrolls sideways. Dictating a
paragraph into it feels like hitting a character cap. The capture cap is 20,000
characters — around 3,000 words — and exists only to keep a transcript-sized paste
out of a single prompt.

---

## 11. The same job twice, and moving cards by saying so

Two problems that arrive together once capture makes it cheap to add work: the
same errand entering twice under different words, and having no way to close
something without opening a browser.

**D17 — D4's LLM tie-break, finally.** D4 said *"escalate to an LLM tie-break only
for candidate pairs if this misclassifies. Not yet — this is deliberately the dumb
version."* It has misclassified: Jaccard over stopworded tokens cannot see that
"Send Nila the KT doc" and "Share the handover sheet with Nila" are one delivery,
because after stopwording they share almost nothing.

`pkm/similar.py` asks a model, and three properties are non-negotiable:

- **It never blocks ingest.** A failing judge falls back to the lexical answer.
  Losing a meeting because a tie-break timed out would be far worse than the
  duplicate it was preventing.
- **One question, not one per pair.** Every candidate goes into a single call, so
  the cost is one call rather than N — which is what makes it affordable at all.
- **It merges only on a confident, unambiguous, offered id.** A wrong merge hides a
  real commitment inside another card; a wrong split leaves two cards you can see.
  An id that was not in the list it was shown is a hallucination and is refused.

*Calibration, measured rather than guessed.* The first floor was 0.2 overlap and
it was wrong: on the live board the paraphrase pairs worth asking about scored
**0.08 and 0.09**, so nothing ever reached the judge and `pkm dedupe` reported "no
duplicates" without having asked anything. The floor is 0.05, and the sweep asks
one question per row with no floor at all.

**D18 — the board is swept, not just the new arrivals.** Better matching from here
on does nothing about what is already there, so `pkm dedupe` reviews open rows and
prints its case before touching anything. `--apply` merges, keeping **every
mention**: the survivor's count then covers both askers and the detail panel still
shows who said what, because a merge must not erase the evidence that two people
wanted this (D5). The survivor is the row already in Notion, so the card someone
may have opened is the one that stays.

**D19 — an instruction may move a card, and Status finally goes out.** "mark the
deck one done", "push the invoice to friday", "that one is actually Maya's".
D9 says push never re-sends Status so a routine re-push cannot drag a card out of
Done — and it says the override "wants to be an explicit `push --force-status`".
This is it: `notion.push(force_status={ids})`, given only the ids an instruction
moved. Every other push is untouched.

**This is the only path where a model changes records that already exist**, so it
cannot lean on the verbatim-quote check — an instruction quotes nothing. The safety
is structural instead: only ids that were offered and are still open, only four
fields (status, due date, owner, rename), every value validated here rather than
trusted, no delete at all, and each change reported field by field so a wrong move
is visible immediately. **Ambiguity is refused, not guessed**: two candidate
matches means no change and a note saying why.

**D20 — one box, so it needs a router.** Run "mark the deck one done" through the
capture prompt and you get a new task called that, which is worse than doing
nothing. A small router call classifies create-vs-command first, and **every one of
its failure modes resolves to `create`**: a spurious task is visible and deletable,
while treating new work as a command would silently drop it.

*A bug worth recording, because it broke both features at once and did it
quietly.* The OpenAI-compatible provider judged every response by
`parsed["commitments"]` — one prompt's key, hardcoded into the shape check that
exists precisely because a schema might be ignored. So the judge and the router
were both read as wrong-shaped, walked the whole fallback ladder, and raised. The
judge reported itself "unavailable" and the router failed safe to `create`, which
is exactly why nobody would have noticed. The check now derives its required keys
from the schema it was handed.

---

## 12. One tracker, and a log of what it did

The local board and Notion were both task trackers, and they disagreed. Ticking
a box locally never reached Notion — D9 made status one-directional on purpose —
so the board showed a column the card was not in. Two trackers, one of them
wrong.

**D21 — Notion owns a card once it exists.** Ruger's job is extraction: find the
commitment, prove it with a quote, put it where you work. After that, it stops.

*The bug that settled it.* Push re-sent **content** to every existing page on
every run — title, owner, due date, evidence. Status was protected by D9; nothing
else was. So a card renamed in Notion was silently reverted by the next tick,
within five minutes, with no record. The board was not merely a second tracker;
it was quietly overwriting the first. `push` now creates the pages that are
missing and touches nothing else. `push --resend` is the deliberate override.

The accepted cost, stated plainly: a re-extraction that improves a task, or a
mention count that goes from 1 to 2, no longer updates a card that already
exists. Improving the record after the fact is worth less than never overwriting
your own edits.

**D22 — the board becomes the log.** Not a smaller tracker: a different thing.
It answers "what did Ruger send, when, and what came back", and it keeps the
evidence attached — the one thing Notion cannot show you, and the reason a local
surface exists at all (D5).

- No status, no drag, no checkboxes, no editing. `PATCH /api/tasks/{id}` is gone,
  answering **405 with an explanation** rather than 404, because a stale page
  still holds the old handlers and "not found" reads as a routing bug.
- Delete stays. A bad extraction still needs removing, and the log records that
  too — "sent, then removed" is exactly the history worth keeping.
- Status is still stored, as **last known from Notion**. `pull` refreshes it, the
  menu bar counts it, and dedup needs it to know which rows are still open.

*`sync_events` is deliberately not a foreign key.* A log has to outlive the thing
it logs, and a cascade would erase the delete you most want to see. The task text
is snapshotted for the same reason.

**D23 — pull runs on every tick, push does not.** They used to share a gate, so
an idle tick skipped both — meaning the local view went stale exactly when you
were working in Notion and not recording meetings. Push stays gated because it is
the expensive one; pull is a single read-only query.

*One migration.* Commitments pushed before the log existed have a `pushed_at` and
no event, so the log would open empty on a board with a dozen cards already in
Notion — reading as "nothing has been sent" when everything had. `db._backfill_log`
gives them a past, once.

---

## 13. Subtasks

Reported as "add a subtask of taking credentials for the P0 list created a new
task instead". It did, and nothing was broken: the router saw a sentence that adds
work, and there was no subtask concept to route it to. §10 designed this and
deferred it, and hitting it in real use is what un-deferred it.

**D24 — steps live in the Notion page body, as to-do blocks.** Not sub-item
relations: those must be enabled on the target database and the API cannot enable
them, which is the same class of assumption that put seven untitled cards on the
first live board. Not extra rows either — that multiplies cards on both boards and
needs a parent column. A checklist works on any database including a stock
template, and it sits directly under the evidence quote where it reads as part of
the record.

They are stored locally too, so the log can show them and a page can be rebuilt.
`subtasks` CASCADEs from its commitment, unlike `sync_events`: a step is content,
not history.

**D25 — "subtask" is a command word.** The router's default is `create`, and that
default is right for almost everything — but "add a subtask", "break it down",
"under the X task add…" all *sound* like adding work while actually attaching to
something that exists. Getting it wrong files the whole sentence as a task called
"Add a subtask of…", which is precisely what happened. The router prompt now names
those words explicitly.

**The same fencing as every other instruction.** Steps may only attach to a task
that was offered and is still open; a step that merely restates its parent is
refused; blanks are dropped; and no more than twelve go on one task, because a
task broken into more pieces than that is not a task any more and a runaway model
would otherwise write a hundred blocks into a page.

**Appending, never rewriting.** A step you tick or add in Notion by hand is never
disturbed — consistent with D21. Steps added before a page exists wait, and go out
with the body when it is created.

*Still not built: automatic breakdown.* Ruger will not invent steps for a task
nobody asked it to break down. That was the other half of the original request and
it stays deferred, because a task list that grows on its own is the opposite of
"precision beats recall".

---

## 14. Deleting means deleting

`pull` used to report a card you had deleted in Notion and keep the row anyway,
under D9's rule that an automated sync must never lose a real commitment. §12
inverted the premise: Notion owns the card, so deleting it there is the clearest
statement of intent available.

The old rule left the two boards permanently disagreeing — 16 here, 14 there —
and printed a warning on every tick that nothing could ever clear. A warning that
cannot be acted on is one you stop reading.

**D26 — a card deleted in Notion is deleted here, and the log keeps the record.**
`--keep-missing` opts out. This is not Ruger deleting anything; it is Ruger
noticing that you did.

**Guarded, because the failure mode is catastrophic and quiet.** A pull returning
no pages, or finding more than half the pushed board missing, is a broken query —
wrong database id, revoked access — not a person deleting forty cards at once. In
that shape it removes nothing and says why. Without the guard, one bad credential
would silently erase the board.

*The reverse direction is unchanged.* A Notion page whose commitment is gone here
is still only reported, and archived only with `--prune`.

---

## 16. Languages that are not English

An hour of looking found three bugs, each of which lost data silently, and none
of which any English test could ever have caught.

**D27 — a quote is measured in the units its script uses.** `verify_quote`
counted `quote.split()`, so a Chinese, Japanese or Thai sentence counted as ONE
word and **every commitment from such a meeting was dropped as `too_short`**. The
character floor was English-density too: "내일 자료를 보내겠습니다" is a complete Korean
commitment in 13 characters and "我明天发资料" a complete Chinese one in 6.

Two floors now. Spaced scripts need words *and* characters (3 / 12); dense
scripts need characters alone (5). And "dense" is decided by the **characters**,
not by the absence of spaces — the obvious version called every single English
word a dense script and let "audit" and "YouTube" through as if they were
sentences. Korean is spaced and is deliberately not on the dense list.

**D28 — normalisation must not throw away the vowels.** `[^\w\s]` reads as
script-agnostic and is not: `\w` does not match combining marks, so every
Devanagari vowel sign was treated as punctuation. "मैं डेक भेजूंगा" became "म ड क भ ज ग"
— the consonant skeleton — and two unrelated Hindi tasks scored **0.86**, over
the merge threshold. Unicode category `M*` is kept now, and NFC replaces NFKD so
letters are not split from their marks in the first place. The cost, accepted:
"café" and "cafe" no longer fold together.

**D29 — a filename keeps its own script.** Slugs were ASCII-only, so every
Devanagari, Han or Arabic title collapsed to the same fallback. Two meetings on
one day produced **one filename**, and the second overwrote the first. A whole
meeting disappeared.

**Tasks are written in the language of the note.** A Hindi meeting produces Hindi
tasks. Left undefined, the same model wrote English tasks for a Hindi meeting and
Chinese tasks for a Chinese one; the task now reads in the words the person used
and matches the evidence beside it. One line in the prompt if you ever want
English instead.

*Two bugs that were not about language at all, found by the same tests.* Capture
filenames were stamped to the second, so two captures inside one second wrote to
one file under one id and the second silently replaced the first. And
`extract_episode` inferred which rows were new by diffing id sets before and
after — which returns nothing whenever the episode's rows were just cleared,
because SQLite reuses a freed rowid. It reports the ids the insert returned now.

---

## 17. Notes that were never your work

Reported from a real recording: feedback dictated about somebody else's product,
which Wispr summarised into next steps, which Ruger read as seven commitments and
filed as **mine**. Nothing in the pipeline was wrong — the speaker really did say
"fix the pointer cursor" — but none of it was the speaker's job.

**D30 — clear a note's tasks in one action, and do all three parts of it.** A
bulk delete that only deletes rows solves nothing:

- the rows go, and the log records each one with the note it came from;
- **their Notion pages are archived**, because seven cards left behind is exactly
  the hand-deleting the button exists to avoid;
- the note is **muted**. Wispr rewrites a transcript every time you press
  summarise, and a changed transcript re-extracts — which would hand back all
  seven. Muting is the only part that makes the deletion stick.

The note itself is kept. The recording is still worth having, and removing it
would take the transcript and the evidence with it. "Refresh tasks" un-mutes,
because asking for a note to be read is asking for it to be read.

*The deeper cause is a prompt question, not a code one.* A meeting where someone
lists improvements to a product is indistinguishable, sentence by sentence, from
a meeting where someone takes them on. The signal is whose product it is and
whether anyone accepted the work — the same shape as the Slack problem in §15,
and worth solving once for both.

---

## 18. The archive

Done is not the end of a card's life, it is just the end of its usefulness. A
Done column that only grows is a Done column nobody scrolls, and after a few
weeks the board reads as busier than the work actually is.

**D31 — a card that has been Done for a set window moves to Archive.** The
shipped default is three days: rather than one because Done is also how you tell
a colleague something landed, and rather than a week because by then nobody is
looking. `PKM_ARCHIVE_AFTER_DAYS` moves it; **0 means off**, not "file it the
same day" — a setting that quiets a feature must never be the setting that fires
it hardest.

*This board runs `PKM_ARCHIVE_AFTER_DAYS=1`* (set 2026-08-06), knowingly taking
the side D31 argues against: a card finished on Tuesday is filed by Wednesday, so
Done stops being a place a colleague can go and see that something landed. That
is the trade, and it is reversible by one line in `.env`. What makes it safe to
take is that the window is **real elapsed time, not calendar days** — `done_at` is
a full UTC timestamp and the cutoff is `now - timedelta(days=…)`, so a card
finished at 23:00 is filed at 23:00 the next day, not an hour later at midnight.
`test_notion.py` pins that boundary at 23h and 25h; keep it if the clock is ever
refactored, because rounding to dates is the obvious "simplification" and it
would make a one-day window fire almost immediately for anything finished in the
evening.

**D32 — Archive is a Status option, not a fourth local status.** `commitments.status`
carries a `CHECK IN ('todo','doing','done')` and widening a SQLite CHECK means
rebuilding the table under a live database. It is not worth it, and it would be
wrong anyway: an archived commitment *is* done. So locally this is two
timestamps — `done_at`, which starts the clock, and `archived_at`, which records
that the card was filed — and `STATUS_ALIASES` folds Archive back to `done` on
the way in. Without that last part every card this feature moved would read back
as a Status Ruger does not recognise, and the feature would report itself broken.

**D33 — the sweep only ever files, never unfiles, and never argues.** It is the
second deliberate exception to D9's "Notion owns status", after an explicit
instruction (D19), and it is narrow in the same way: only rows already in done,
only ones old enough, only ever *into* the archive. Dragging a card back out is a
decision, so `pull` notices and restarts its three days. Without that the sweep
would re-file the card on the next tick and the drag would silently undo itself —
the board fighting the person using it, which is the failure mode
`sync.reextract_episode` and D21 both exist to prevent.

**D34 — read the database back; a 200 is not evidence.** Measured against a real
workspace on 2026-08-06: Notion's own documentation says a `status` property
cannot be edited over the API, and that is half right. **Adding an option is
accepted and applied. Moving it between groups is accepted and silently
ignored** — the same accepted-but-unenforced shape as a `json_schema` a
Featherless endpoint agrees to and disregards. So `ensure_archive_option` adds
the option, reads the database back to see what actually happened, and reports
the group it could not set rather than pretending it did. The group is cosmetic;
claiming success would not be.

*Not in scope:* deleting archived cards, an archive on the local board, or an
"unarchive" command. Notion owns the card (D21), and it already has a way to drag
one back.

---

## 19. Trying other models

`google/gemma-4-31B-it` is what runs today, and it earned that by being the only
one of three that gave the same answer twice. It is not a considered choice
between providers — it is the first thing measured that worked. Worth revisiting,
without urgency: nothing is broken.

The bar is not a benchmark score. Run `scratch/tune_prompt.py --episode 15`
several times on one candidate and read the output. Three questions, in order:

1. **Does it answer at all, every time?** Nemotron came back empty on one run in
   four. An extractor that sometimes returns nothing is a board that sometimes
   loses a meeting, and the tick will not tell you.
2. **Is the quote per task distinct and specific?** This is the one that is easy
   to miss, because nothing downstream catches it. Nemotron wrote the best task
   lines of the three and put the *same* quote under both tasks in every run that
   answered — twice a generic summary line that evidenced neither. The quote check
   still passes, because the line really was said. D5 is what fails: a quote
   shared between two tasks cannot make either one obviously right or obviously
   wrong at a glance. **Judge a candidate on the quote it picks, not only on the
   sentence it writes.**
3. **Is the owner a name, and the same name each run?** MiniMax answered
   `owner: "you"` every time. A pronoun is not an owner, it poisons dedup, and
   `extract.NOT_A_NAME` catching it is a backstop, not a pass.

Then the practical floor: **under about 60s per note**, because the timer ticks
every 300s and a slow model turns a quiet import into an overlapping one. Gemma
is ~12s; both rejected models ran 32–159s.

Two failures found this way were mechanical rather than about reasoning, and both
fixes are already in and help any candidate: `max_tokens` is per-model and is
read back off the error (`_token_cap`), and an answer wrapped in a one-element
array is unwrapped. Expect the next provider to break something in that class
rather than to reason badly. `PKM_BASE_URL` plus `PKM_MODEL` is the whole switch;
`pkm models` lists what an OpenAI-compatible endpoint actually serves.

*Not in scope:* running two models and comparing, a scoring harness, or per-note
model selection. The comparison worth having is a human reading four runs of one
real note.

---

## 20. Capture from the phone

The capture box (§10) only exists where the laptop is. A task you think of on
the train is a task you have to remember until you get home, which is the exact
problem Ruger was built to stop. So: message a Telegram bot, and it lands on the
board like anything else.

This is a transport, not a feature. `pkm/connectors/telegram.py` hands the text
to `capture.run` and answers with `capture.summarise`, so the capture prompt, the
2-word quote floor, dedup, the log, the Notion push and the §11 router are all
the same code. "Mark the deck one done" typed from a phone edits the card it
names, because the router already handles that.

### Nothing is hosted, and that is a decision

Telegram offers `setWebhook`, which needs a public HTTPS endpoint, and
`getUpdates`, which is a long poll. Ruger uses the poll. The webhook version
would mean deploying a function, holding the bot token on a third party's disk,
and *still* needing a queue between that function and this laptop's SQLite —
which is polling with extra steps, an extra secret and a second copy of every
task. The poll needs no public surface, no certificate and no account.

The price is that nothing happens while the machine is asleep. Telegram queues
undelivered updates for **24 hours**, so a message sent to a closed laptop is
captured on wake and only lost past that. Buying more than that would mean a
hosted piece writing to Notion directly, which would bypass extraction, dedup and
the log — and under D2 a page created in Notion by hand is never adopted back, so
it would not exist locally at all. The 24 hours is the better trade.

### The offset is an acknowledgement

`getUpdates(offset=N)` means *send me updates from N* and *forget everything
below N*, in one call. Telegram will not offer those again. So the offset is
committed to `connector_state` only after a message has been dealt with, and per
message rather than per batch — a batch is however much piled up while the laptop
slept, and a crash halfway through one must not replay the half that already made
tasks.

Three outcomes, and they are deliberately not the same:

- **captured** — tasks are on the board. Acknowledged.
- **deferred** — `capture.run` returned an error, almost always the provider.
  Acknowledged anyway, because the note is already in the inbox and the next
  `pkm sync` retries it. Replaying the message would extract the same note twice.
- **held** — something unforeseen. *Not* acknowledged, and the batch stops so the
  remaining messages keep their order. Worst case is one duplicate task; the
  other choice loses a thought.

### The allowlist fails closed

A bot token is a bearer credential and anyone who finds the bot's handle can
message it. Without `PKM_TELEGRAM_CHAT`, a stranger's text becomes a task and,
worse, reaches the model. §5 does not help here — the quote check defends against
a lying model, not a hostile note, and a stranger's sentence quoted verbatim
passes it.

So an empty allowlist **refuses to poll at all** rather than accepting everyone,
and a message from an unlisted chat gets no reply: answering would confirm to
whoever guessed the handle that the bot is live and attended. `pkm telegram
--whoami` is the pairing step, and it acknowledges nothing — so the message you
send to find your own chat id is still queued and gets captured once you are
allowlisted.

### Setup

1. Message [@BotFather](https://t.me/botfather), `/newbot`, take the token.
2. `PKM_TELEGRAM_TOKEN=…` in `.env`. It is a third secret, in `SECRET_KEYS`,
   and there is no settings UI for it on purpose.
3. `pkm telegram --whoami`, message the bot, run it again, put the id in
   `PKM_TELEGRAM_CHAT=…`.
4. `sh scripts/install-agents.sh` — `ai.ruger.telegram` installs only once both
   are set, because a KeepAlive agent with no bot is a log full of one line.

*Not in scope:* voice notes (D12 — Ruger stores no media and the model is
text-only), inline buttons for marking things done (Notion owns status, D9), and
group chats, which work but were not the point.

---

## 21. Tags, so the board can be one thing at a time

Twenty-seven open tasks is a list you stop reading. Three axes, each holding at
most one value, so it can be filtered down to one kind of work:

| axis | values | for |
|---|---|---|
| `area` | `personal`, `work` | the split that matters most |
| `type` | `content`, `research`, `ops`, `positioning` | breaking up the work pile |
| `priority` | `P0`, `P1`, `P2` | only when the notes actually say so |

Measured on the first real board: 23 work, 4 personal; ops 8, content 5,
positioning 5, research 5; two P0s, both lifted out of task text that already
said P0.

**Account was considered and deliberately left out.** It is the strongest signal
in the data — WealthAmp alone had 8 open tasks — but a fourth axis is a fourth
column to maintain, and the meeting name already carries it on the card.

### The vocabulary is closed, and that is the decision

`pkm/prompts/tags.md` holds the list, and the model may only pick from it.
Anything else `tags.normalise` returns as None.

The alternative was free-form tags, and it fails in a specific way rather than
vaguely: run a model over 27 tasks and you get `linkedin`, `LinkedIn` and
`linkedin-post`, `research` and `market-research`, sixteen tags for twenty-seven
tasks and most used once. Filtering on that is a second inbox.

So the file is rendered into all three prompts at call time rather than pasted
into them. The list the model is shown and the list the validator accepts are one
list by construction, and adding a value is a one-line edit.

- **A bad tag costs the tag, never the commitment.** An unknown value is dropped
  to None and the task still lands. Losing real work to gain a label would be
  the wrong trade in both directions.
- **A near miss is not repaired.** `positioning-strategy` is not `positioning`.
  Deciding it was would be inventing the answer, and it is the same rule
  `parse_json_object` follows: a wrong answer stays wrong so it can be rejected.
- **Precision beats recall, harder than it does for extraction.** A missing tag
  is visible — the task sits in the untagged pile and gets fixed. A wrong tag
  hides the task inside a filter you trust and is never seen again. So the
  prompts say to return `null` rather than a best guess, and `null` is a
  legitimate answer on every axis.
- **`priority` comes from the text, never from tone.** A task that sounds urgent
  because someone was animated is not P0, and a board where everything is P0 has
  no priorities at all.

### Backfilling, and why it does not use push

`pkm tag`. One model call carries up to 25 tasks, because tagging a board one row
at a time is a command nobody runs — the same reasoning as the duplicate judge
sending every candidate at once. There is no quote to check, so it is fenced the
way `instruct.py` is: only ids that were offered, only the three axes, every value
through the vocabulary.

`tagged_at` records that *something looked*, which is what makes the command free
to re-run: a task the model deliberately left untagged is not re-asked, so a
second run costs nothing rather than spending calls to produce the same nothing.
`--only <ids>` is the escape hatch when the vocabulary changes underneath
existing rows.

The tags do **not** reach Notion through push. Push creates and does not
overwrite (§12, D21) and these cards already existed, so `notion.send_tags`
PATCHes just the three columns. A `push --resend` would rewrite every content
property and revert anything renamed in Notion — far too high a price for a tag,
and the same reason the status path sends only the column that moved.

### Two traps met while building it

- **An index over an added column cannot live in `schema.sql`.** That file is
  executed before `db._ADDED_COLUMNS` runs its ALTERs, so on a database that
  predates the column the `CREATE INDEX` raises "no such column" and takes every
  later query with it. `db._ADDED_INDEXES` runs after.
- **A new Notion property is a 400 on every card, not on one.** Push is
  O(board), so pointing it at a database that has not been through
  `pkm notion setup` again would fail the whole run. `notion.fit` drops any
  property the profile does not have, so an un-upgraded board gets cards without
  tags — the same trade `status_payload` makes: landing incomplete is
  recoverable, never arriving is not.

*Not in scope:* an account axis, more than one value per axis, tag-based views in
the local board (it is a log, §12 — Notion is where the list is worked), and
inferring priority from anything other than the words in the note.

---

## 22. Someday — work that is real but not now

A third thing a task can be, besides waiting and being done: **parked**. Real
work, no urgency, do it when the opportunity turns up. Selling a stock is the
example that prompted it — it needs to stay on your mind without sitting in a
to-do list you read every morning.

The column is called **Someday**. GTD's term for exactly this bucket, one word so
it fits a column header, and unambiguous about what it means. Not "Backlog":
`STATUS_ALIASES` already folds that to todo, so the two would be
indistinguishable on the way back in.

- **Nothing Ruger creates is ever put there.** It is a bucket the human fills by
  hand. That is a guarantee, not a convention: `status_payload` excludes it from
  the alias fallback, and when it is the *only* to-do-ish option on a board the
  function returns None and push omits Status entirely. A card in the default
  column is recoverable; a card auto-parked on arrival is work that quietly
  disappeared.
- **Locally it is `todo` plus a `deferred_at` stamp**, not a fourth status. Same
  reason as Archive: `commitments.status` has a CHECK and widening one means
  rebuilding the table under a live database.
- **It aliases to `todo` on the way in**, because parked work is still open work.
  Without that, `pull` would count every parked card as `unreadable` forever —
  the feature reporting itself as broken.
- **So only the option's NAME can identify it**, and the membership check runs on
  every open row rather than only when the status changes. Dragging a card from
  "Not started" to "Someday" is not a status change at all as far as
  `read_status` can see: both read `todo`.
- **It is excluded from the to-do count, the overdue count and the board's
  pending count.** This is the feature, not a detail. Counting parked work in the
  number you check to decide what to do next would undo the bucket while
  appearing to support it. And a date on something you explicitly decided to do
  "whenever" is not a deadline — turning it red every morning is how a bucket
  gets ignored.
- **Dragging it back out restores it**, clearing the stamp, exactly as leaving
  Archive restarts the done clock.

### It really is the first column, and that is a new measurement

§18 recorded that Notion accepts an options PATCH on a `status` property and
silently ignores a `groups` PATCH, and concluded a new option lands wherever
Notion decides. Measured 2026-08-10 against the same workspace, that is
incomplete: **option order inside the options array IS honoured, including on a
`status` property.** Sending the full list with Someday first put it first in the
options array *and* first within the To-do group, which is what a board view
columns by:

```
Someday │ Not started │ Archive │ In progress │ Done
```

What still cannot be done over the API is moving an option between *groups* —
which is why Archive is stranded in To-do and has to be dragged into Complete by
hand, once. So `ensure_deferred_option` reads the database back and reports the
position it actually got, and says what to drag if it did not land first.

*Not in scope:* parking from the local board (Notion owns status, D9), a
per-task "review on" date, and any automatic promotion out of Someday — the
whole point is that nothing moves it but you.

---

## 23. Dependency — the tasks that are not yours

One stand-up produces ten commitments and two of them are yours. The other eight
are real, worth keeping, and useless in the column you read every morning: they
arrive in **Not started** next to your own work, and a list you have to filter in
your head is a list you stop reading. This is the noise, measured on the live
board on 2026-08-12: **42 open tasks that were the owner's, 15 that were somebody
else's**, in one column.

The column is called **Dependency**, and it sits between Someday and your own
work. It is the same mechanism as §18 and §22 — a Status option in Notion, two
timestamps locally — and it differs from both in one important way: **Ruger fills
this one.**

- **`direction = 'theirs'` is the whole signal, and no model decides it again.**
  Extraction already resolved who owes the task and stored it, so filing costs no
  call, cannot drift between runs, and cannot disagree with the owner chip on the
  card. A `dependency` tag in the §21 vocabulary was the alternative and it is
  strictly worse: the axes hold one value each, so it would have to evict `ops`
  or `content` from a card to say something the row already knew.
- **A card is filed at creation, not moved afterwards.** A card that has to be
  moved has already been in the way once, which is the entire complaint.
  `file_dependencies` exists for the cards that were on the board before the
  column was, for a row whose owner you corrected here afterwards, and for a
  create that failed. It is stage 5 of the tick.
- **Nothing of yours is ever put there.** Dependency aliases to `todo` on the way
  in — parked-but-open, exactly as Someday is — so without a guard
  `status_payload` would file your own work as somebody else's on any board where
  that option happened to be the first todo-ish one. Excluded from the alias
  fallback, the same way Archive and Someday are, and the four hostile shapes are
  pinned in `test_notion.py`.
- **"Blocked" is deliberately not a synonym.** Your own task can be blocked — on
  a decision, on a build, on nothing in particular. Reading that column as "not
  mine" would file your work away, and quietly.
- **Locally it is a `dependency_at` stamp on a row that stays `todo`.** Third time
  for the same reason: `commitments.status` has a CHECK and widening one means
  rebuilding the table under a live database.
- **The stamp records that the card WAS filed, not that it still sits there.** This
  is the difference from `deferred_at` and it is load-bearing. This sweep runs on
  a five-minute tick, so a stamp cleared when you drag a card back into Not
  started would have the next tick file it again — the drag would undo itself,
  which is the bug `db.clear_archived` exists to prevent for the archive. So
  nothing clears it, and dragging a card out is final: you have taken the job on.
  `pkm unlink` is the one exception, because there the card the stamp is about
  has been forgotten.
- **A filed dependency is out of the to-do count**, which is the feature and not a
  detail, for §22's reason: counting somebody else's promise in the number you
  read to decide what to do next would leave the noise in the number while
  appearing to remove it from the board.
- **It stays in the overdue count, and that is not an inconsistency.** Someday is
  excluded from overdue because a date on "whenever" is not a deadline. A
  dependency carries a date somebody actually gave you, and an overdue one is the
  most actionable line on the board: it is what you chase at the stand-up.

*Not in scope:* chasing anyone (no reminders, no digests — §8 still stands), a
per-owner view, and moving a card out of Dependency from here. Notion owns status
(D9), so taking a dependency on is a drag, and it sticks.

---

## 24. When it was captured, and where it came from

A card said *Met on 11 Aug* and *Extracted*, and neither was enough to reconstruct
what the conversation was. The call actually ran **00:19 to 00:27** — a late-night
one, which is a fact about how much weight to give it — and it arrived from Wispr
Flow rather than from the phone or the board. Both were known at write time and
both were thrown away:

- `wispr.meeting_date()` read `createdAt` and `endedAt` — a UTC string and epoch
  milliseconds — and truncated them to a calendar date.
- `capture.write_note` knew the local time to the microsecond and kept it only
  inside the filename.
- Nothing recorded the route at all, because the menu bar dialog and Telegram
  share `capture.run` and neither said which one it was.

So an episode carries three things now: `captured_at` (when it happened),
`ended_at` (when it stopped, which was already a column and NULL on every row),
and `via` (the route in).

- **`started_at` stays a calendar date.** Relative due dates resolve against it —
  "by Friday" is read from that column — so the clock time rides alongside rather
  than widening it.
- **A bare date is never promoted to a time.** A note with no `captured_at` shows
  its date and nothing more. Rendering 00:00 would be stating something nobody
  established, which is the same rule as refusing to guess a tag.
- **`via` is a closed vocabulary** in `pkm/provenance.py`. A near miss returns
  None, exactly as `tags.normalise` does.
- **A label has to name the thing you would go and open.** The first cut used the
  internal words — *Capture*, *Extracted*, *Board* — and the owner's verdict was
  that they were untraceable: reading one on a card did not say where to look. So
  every capture route now says *capture* and says which box — **Menu bar capture,
  Telegram capture, Terminal capture** — the two that are not captures say what
  they are (**Wispr Flow call**, **Pasted in the board**), and the rest name the
  place to look (**Dropped into the inbox**, **Added by hand**).
- **A label change is a migration.** The label is the value stored in Notion, so
  renaming one means re-patching every card and deleting the option left behind
  empty. The reverse lookup is derived from the labels rather than typed out, so a
  card written under an old name still parses.
- **The honest value is `Capture (route unknown)`,** named for what it cannot tell
  you. 34 captures were on the board before routes were recorded, and Telegram had
  already run, so it is knowable that those were dictated or typed and **not**
  knowable on which device. Labelling them "Menu bar capture" would put a fact on
  a card that nobody established. What *is* exact for them is the time: it comes
  out of the filename stamp.
- **Deleting a stale option is guarded by a count of the pages in it.** Removing a
  select option removes the value from every card inside it (§18), so emptiness is
  measured, never assumed. The one page a human made in Notion by hand still holds
  the old *Extracted* value, and it is reported and left alone.
- **Wispr's backfill edits the inbox FILE, not the episode row.** The note stays
  the artifact the database is derived from (D2), and because the content hash is
  computed over the body, adding frontmatter re-extracts nothing and rebuilds no
  card.
- **Provenance is written on every ingest, not only when the transcript changed.**
  `upsert_episode` rewrites on a changed hash, so a note whose body is identical
  but which has *gained* a `captured_at` would otherwise keep nothing — which is
  how the data went missing in the first place.
- **The backfill sends two properties and no more.** 120 cards existed before
  these fields did, and filling them in with `push --resend` would rewrite every
  content property and revert anything renamed in Notion (§12). Same shape as
  `send_tags`.
- **The page body's provenance line is written at creation only.** Appending a
  second one to 120 existing pages would leave every card carrying two lines that
  disagree, so the properties carry the fact for those and new cards get the line.

*Not in scope:* a duration property (the span is in the line, and a "17 minute
call" column is not something to filter on), per-speaker timing inside a
transcript, and any attempt to distinguish the older captures. That last one is
unknowable and inventing it would be worse than the gap.

---

## 25. One note, extracted twice

Reported as "a bunch of content cards are duplicates". §11's dedup was working as
designed and the duplicates had almost nothing to do with paraphrase: **episode 40
held 29 cards where about 15 belonged.** Wispr rewrote that transcript when the
summary was generated, the note re-extracted — which is correct — and the merge
could not recognise its own rows. Three separate reasons, each measured:

- **Identity was the quote, compared for equality.** The refine pass turned
  *"right, including the positioning document, uh, the headlines"* into *"right?
  Including the positioning document, the headlines"*, so the key stopped matching.
  Those score **0.83** on overlap; another pair scored **0.89**.
- **The task-text fallback was filtered by exact owner match.** One note's two
  passes spelled the same person `Raul` and `Rahul Balakavi`, `Himanshu` and
  `Himanshu Rathod`, `Akash` and `Aakash Kumar`. A pair scoring **0.70** on task
  text — over the threshold — was never compared.
- **The judge was explicitly denied the same note's rows.** `elsewhere` filtered
  the episode out, so after both lexical steps missed there was no semantic
  backstop at all. Given those rows it recognised **6 of 8**.

The fixes, in the order they run: quote **similarity** at 0.6 rather than
equality, the best-scoring quote rather than the first over the line, no owner
filter within one note, and one judge call over this note's unclaimed rows *plus*
open promises from elsewhere — where the winner came from decides whether the row
is updated or gains a mention. On episode 40: 4 of 15 caught lexically where 0
were before, and the judge is now asked about the rest.

**The threshold is measured, not chosen.** Across every pair of rows inside one
note, the known duplicates scored 0.67, 0.73, 0.78, 0.83 and 0.89, and the highest
score between two genuinely different tasks was 0.31.

### Ranking candidates by age was hiding the real case

The complaint's own example — a card made weeks ago, mentioned again in a stand-up
— could not be caught for a different reason: `MAX_CANDIDATES` is 12 and the
shortlist was sorted by id, so with 25 open tasks **the 13 oldest were never shown
to the judge.** The oldest task is exactly the one you restate later. Ranked by
overlap instead, with recency as the tie-break.

### What is NOT a duplicate

Three of the cards named in the report were *"Audit all team profiles, align
messaging, chase team members"*, *"Update LinkedIn profiles for Amit, Rahul B, and
Steven"* and *"Complete the positioning document and stakeholder headlines"*. The
judge calls them different and it is right: three scopes, three sets of people,
three deliverables. Merging them would bury the one naming Amit, Rahul B and
Steven inside a vague one — `precision beats recall` cutting the other way. That
is a **workstream**, and the answer to it is §26, not a lower threshold.

---

## 26. Projects — one workstream, several tasks

A fourth tag axis, so a board grouped by it reads as a handful of blocks instead
of forty rows. It exists because the previous section's last paragraph has to go
somewhere: tasks that are genuinely different but belong to one piece of work.

- **A closed list in `pkm/prompts/tags.md`, like the other three axes** (§21), and
  for the same measured reason: free-form produced `linkedin`, `LinkedIn` and
  `linkedin-post` over 27 tasks.
- **Unlike the other three, this list is meant to be edited.** `area`, `type` and
  `priority` describe the kind of work and never change; a project list is a
  picture of what you are doing this month. The starter list was read off the real
  board.
- **The fallback vocabulary is empty on purpose.** There is no sensible built-in
  list of somebody's projects, so if the file goes missing the axis switches off
  rather than tagging every card wrongly — and `for_prompt` leaves an axis with no
  values out of the prompt entirely, so the model is never invited to fill the gap
  with something of its own.
- **`null` is right more often here than on any other axis.** An errand belongs to
  no project, and "add someone to a repo" has no project even when the repo does.
  Stretching a name to cover a task that merely touches the work is how a grouping
  stops being worth trusting.
- **A project spans meetings.** A name that only ever applies to one note's tasks
  says nothing the note title did not.
- **The Notion property is declared with no options.** A `select` creates a missing
  option on first write, so a project added to the file needs no code change and no
  schema migration — the opposite trade from `area`/`type`/`priority`, whose
  colours are pinned because their values never move.
- **The chip stays muted.** Four coloured chips per row is §21's paint chart, and
  the thing you scan for stops standing out.
- **`pkm tag --retag` exists because of this.** Every row already carried a
  `tagged_at`, so an ordinary backfill would report "every task already has tags
  decided" and leave the new axis empty on the whole board.

*Not in scope:* a project's own page or rollup in Notion, dates or owners on a
project, and any automatic creation of new project values. A name appears when a
human writes it in the file.

### The meeting title is not the project

Measured on the first real backfill and corrected in the prompt: **nearly every
task from one stand-up took that stand-up's own name.** A note called "Creator
Content Distribution Platform" held LinkedIn profile updates, HubSpot campaign
tracking and a conference follow-up, and the model filed all of them under
`creator-platform` — including the exact card the duplicate report had been about.

The title is on the line for `area` (§21: "Send a doc today" is unreadable alone
and obviously work under a client meeting), and for `project` it is a trap. Both
prompts now say so, with two worked rows that carry a meeting title and take a
project from somewhere else.

`onboarding` was also removed as a value: it collected "share the Slack link with 5
content ideas" and "submit LinkedIn posts to Deepika" from a note titled *GTM
Onboarding and Content Strategy*, because a person's own onboarding and a
product's trial onboarding are not the same thing. It is `trial-onboarding` now.

### One missing string cost a whole backfill

`project` was added to the column list, the vocabulary, the prompt, the extraction
schema and the Notion database — and not to `db.EDITABLE_FIELDS`. So
`update_commitment` dropped every value on the floor **while still writing
`tagged_at`**: the run reported "35 tagged", pushed 35 empty selects to Notion, and
marked every row as decided so it would never be asked again. Three layers of
silence over one omission.

`EDITABLE_FIELDS` now spreads `tags.AXES` rather than listing the axes, and a test
asserts every axis is writable. This is the same shape as the `_ADDED_COLUMNS`
lesson: a new column has several homes, and the ones that fail quietly are the
expensive ones.

---

## 27. A deleted note stays deleted

A Wispr recording of **music** — 61 seconds of song lyrics picked up by the mic,
finalised like any call, titled off its first words. It produced no commitments,
which is the extraction prompt working, but it still sat on the board as a source.

Deleting it is `notes.delete_note`, which already existed: rows go, the file moves
to `~/.pkm/trash` rather than being unlinked, because a bad paste should be
recoverable. What did not exist is the part that makes it stick.

- **A delete has to survive the tick.** Wispr still holds the recording and
  `flow.sqlite` is opened **read-only** by design, so nothing here can mark it
  deleted upstream. Without an ignore list the next export rewrites the file and
  the next ingest recreates the episode — the delete undoing itself within five
  minutes, exactly like a sweep re-filing a card you dragged out.
- **The list lives in `connector_state`, keyed by the note's id.** Not a column:
  the episode row it refers to is gone, so this is a fact about a note that no
  longer exists here.
- **Checked in two places, on purpose.** Ingest refuses to make an episode, and the
  Wispr export refuses to write the file at all — otherwise a note nobody wants
  would sit in the inbox being rewritten every five minutes.
- **Every run says so.** A file deliberately absent from the board is exactly the
  state that looks like a bug in a month, so both the export and the ingest report
  what they left out rather than staying quiet.
- **`db.unignore_note` is the way back**, because a delete you regret is a normal
  thing and the file is still in the trash.

*Not in scope:* deleting the recording inside Wispr Flow (that database is read-only
here, and reaching into another app's store is not this program's business), and any
attempt to detect music automatically. The prompt already refuses to invent tasks
from it, which is the outcome that matters.

---

## Build order

| | | |
|---|---|---|
| **Step 1** | Ingest — `schema.sql`, `db.py`, inbox connector, `episodes.py` | **done** |
| **Step 2** | Extraction — prompt + verbatim-quote validation + dedup | **done** |
| **Step 3** | Server + board | **done** |
| **Step 4** | Automate the Granola pull | superseded by the Wispr importer |
| **Step 5** | Notion push/pull | **done** |
| **Step 6** | The timer, `pkm status`, the menu bar app | **done** |
| **Step 7** | Capture (§10) — dialog → inbox → extract → Notion | **done** |
| **Step 8** | Fuzzy dedup + instructions (§11) | **done** |
| **Step 9** | The board becomes a log; Notion owns the cards (§12) | **done** |
| **Step 10** | Subtasks as checklist blocks (§13) | **done** |
| **Step 11** | Deleting means deleting (§14) | **done** |
| **Step 12** | Breaking a task into steps automatically (§13) | not started |
| **Step 13** | Languages that are not English (§16) | **done** |
| **Step 14** | Clearing a note's tasks in one action (§17) | **done** |
| **Step 15** | The archive (§18) | **done** |
| **Step 16** | Slack — under discussion | not started |
| **Step 17** | Try other providers and models against note #15 (§19) | not started |
| **Step 18** | Capture from the phone over Telegram (§20) | **done** |
| **Step 19** | Tags: area, type, priority (§21) | **done** |
| **Step 20** | Someday: a parked bucket you fill by hand (§22) | **done** |
| **Step 21** | Dependency: the tasks that are not yours (§23) | **done** |
| **Step 22** | Provenance: when a note was captured, and where from (§24) | **done** |
| **Step 23** | One note extracted twice stops duplicating it (§25) | **done** |
| **Step 24** | Projects: grouping a workstream without merging tasks (§26) | **done** |
| **Step 25** | A deleted note stays deleted, tick and all (§27) | **done** |

Step 4 was always conditional on step 2 proving worth it. It has, so this is the
next real piece of work — though `sync --push` plus paste-into-the-UI has made
manual ingest cheap enough that it is no longer urgent.

**Where the product is won or lost:** `pkm/prompts/extract_commitments.md`.
Iterate there, run `pkm sync --table`, eyeball the output against the
transcripts, repeat. Code changes are rarely the answer to a bad board.
