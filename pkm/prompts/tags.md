# Tags

The closed vocabulary a task may be tagged with (§21). **Edit this file to change
it** — nothing in the code carries a copy, and the values below are rendered into
both extraction prompts at call time.

Three axes, each holding at most one value. A task may carry none: an untagged
task is a correct answer and always better than a wrong tag, because a wrong tag
hides work inside a filter you trust.

The rules that make this list mean something:

- **The model may only pick from here.** Anything else is discarded by
  `tags.normalise`, not written through. That is why the list is closed: a model
  left to invent produces `linkedin`, `LinkedIn` and `linkedin-post` as three
  tags, and filtering on that is a second inbox rather than focus.
- **Adding a value is a one-line edit here.** Removing one leaves existing rows
  carrying it — they are not rewritten, and they will read as untagged to a filter
  built on the new list. Retag them with `pkm tag --only <id>` if it matters.
- **Keep the values short and lowercase.** They become Notion select options and
  chips on a card, where two words wrap and stop scanning cleanly.

## area

Which life the task belongs to. The one axis that should almost always be set.

| value | for |
|---|---|
| `personal` | errands, money, family, health, anything that is not the job |
| `work` | anything done for a client, an account, or the company |

## type

What kind of work it is, within `work`. Leave unset on a `personal` task unless it
genuinely fits — the axis exists to break up the work pile, not to label
everything twice.

| value | for |
|---|---|
| `content` | writing or producing something to publish: posts, blogs, one-pagers, video |
| `research` | reading, watching, reviewing or investigating to reach a view |
| `ops` | access, accounts, scheduling, sending files, admin, anything unblocking |
| `positioning` | ICP, messaging, pricing, strategy, how the thing is presented |

## project

Which **workstream** a task belongs to, so a board grouped by this reads as a
handful of blocks instead of forty rows. This is the axis that answers "these are
all the same piece of work" without merging tasks that are not the same task.

Unlike the three axes around it, **this list is a picture of what you happen to be
doing right now**, and it is meant to be edited. Add a project when one starts;
leave a finished one in place while its tasks are still on the board. The starter
list below was read off the board on 2026-08-12 — change it to match how you
actually think about the work.

Three rules that keep it useful:

- **A project spans meetings.** If a name only ever applies to tasks from one
  note, the note title already told you that and the tag adds nothing.
- **The meeting title is not the answer.** A stand-up called "Creator Content
  Distribution Platform" covers LinkedIn profiles, campaign tooling and a
  conference — measured on the first backfill, nearly every task from that note
  took the note's own name. Read the task.
- **`null` is right more often here than on the other axes.** An errand belongs to
  no project. Do not stretch a name to cover a task that merely touches it.

| value | for |
|---|---|
| `linkedin` | profiles, banners, posts, per-person LinkedIn optimization |
| `creator-platform` | the Creator Content Distribution launch: site, positioning, videos |
| `ampup-insights` | the AmpUp Insights product: details, headlines, stakeholders |
| `content` | blogs, Reddit, YouTube, the content pipeline and its distribution |
| `pricing` | pricing comparison, case studies, competitor positioning |
| `campaigns` | campaign setup, HubSpot tracking, prospecting, A/B rigour |
| `vertical-sites` | WealthAmp, aviation, home services: site copy and messaging |
| `trial-onboarding` | the product's free trial and first-run experience, how-to material |
| `handover` | Deepika's transition, access, KT docs |

## priority

Only when the source actually says so. **Do not infer urgency from tone** — a
task that sounds pressing because someone was animated is not P0, and a board
where everything is P0 has no priorities at all.

| value | for |
|---|---|
| `P0` | said to be P0, critical, or a blocker in the notes |
| `P1` | said to be important, high priority, or next after the P0s |
| `P2` | said to be nice-to-have, later, or backlog |
