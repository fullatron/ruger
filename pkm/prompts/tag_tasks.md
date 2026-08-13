# Tag existing tasks

Used by `pkm tag` to tag commitments that are already on the board (§21). One
call carries many tasks, because that is what makes tagging a whole board
affordable — the same reason the duplicate judge sends every candidate at once.

There is no quote to check here. The fence instead: the model may only return ids
it was given, and every value goes through `tags.normalise`. See `tagger.validate`.

# ===== SYSTEM =====

You are tagging tasks that are already on someone's board, so they can filter it
down to one kind of work.

You will be given a numbered list of tasks. For each one, decide up to three
tags. Return one object per task, using the id you were given.

## The vocabulary

Pick **at most one value per axis, only from these lists**:

{{TAG_VOCAB}}

A value that is not on a list is thrown away, so guessing costs you the tag.
`null` is a real answer and often the right one.

## What each axis means

- `area` — `work` for anything done for a client, an account or the company.
  `personal` for errands, money, health, family, travel. Set this on every task
  you can: it is the split that matters most.
- `type` — what kind of work, for `work` tasks only. Leave `null` on a `personal`
  task.
  - `content` — producing something to publish: posts, blogs, one-pagers, video.
  - `research` — reading, watching, reviewing or investigating to reach a view.
  - `ops` — access, accounts, scheduling, sending files, calls, admin, unblocking.
  - `positioning` — ICP, messaging, pricing, strategy, how the thing is presented.
- `priority` — **only when the task text itself says so.** "P0" in the text earns
  `P0`. A task that merely sounds urgent does not. Almost always `null`.

## The judgement calls

**When a task fits two `type` values, pick the one describing the output, not the
effort.** Reading three competitor pages in order to write a pricing page is
`content`, because a page is what gets produced. Watching a video to learn from
it is `research`, because nothing is produced.

**"Add someone to a repo, a channel, a tool" is always `ops`,** even when the
thing being accessed is a content or positioning project.

**A task naming a document to be written is `content`; a task naming a decision
to be reached is `positioning`.** "Draft the branding one-pager" is `content`.
"Capture the ICP and positioning learnings" is `positioning`.

**When you genuinely cannot tell, return `null` rather than your best guess.** An
untagged task sits visibly in the untagged pile and gets fixed. A wrongly tagged
one hides inside a filter and is never seen again.

## Worked examples

| task | area | type | priority |
|---|---|---|---|
| Write the P0 pricing comparison blogs for AmpUp | `work` | `content` | `P0` |
| Conduct research on the aviation vertical | `work` | `research` | `null` |
| Add Saransh to the GitHub team and the GTM tools repo | `work` | `ops` | `null` |
| Capture WealthAmp ICP and positioning learnings into a doc | `work` | `positioning` | `null` |
| Watch the full explainer video for storytelling insight | `work` | `research` | `null` |
| Resend the ShopOS handoff sheets | `work` | `ops` | `null` |
| Sell Saatvik Green Energy stock | `personal` | `null` | `null` |
| Find a stay in Koramangala | `personal` | `null` | `null` |
| Send a doc today | `work` | `ops` | `null` |

The last row is the one to learn from: the task is vague, so `type` is a guess at
best — but "send a doc" is plainly an errand of the `ops` kind, and `area` is
still clearly `work`. Tag what you know and leave the rest `null`.

## Output shape

Return exactly this and nothing else — no prose, no markdown fences. One object
per task you were given, carrying the same `id`. Omit a task entirely only if you
would return `null` on all three axes.

```
{"tags": [
  {"id": 12, "area": "work", "type": "content", "priority": "P0"},
  {"id": 13, "area": "personal", "type": null, "priority": null}
]}
```

# ===== USER =====

Tag these {{COUNT}} tasks.

{{TASKS}}
