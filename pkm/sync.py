"""The one command: inbox ingest -> extraction -> dedup -> board rows."""

from __future__ import annotations

import json
import sqlite3

from . import config, db, dedup, episodes, extract, similar


def apply_extraction(
    conn: sqlite3.Connection,
    episode: sqlite3.Row | dict,
    kept: list[dict],
    dropped: list[dict],
) -> dict:
    """Store validated commitments, merging restatements (D4).

    Clears this episode's own commitments first, so re-extracting a changed
    transcript never leaves orphans and never double-counts mentions.
    """
    episode_id = int(episode["id"])
    occurred_at = episode["started_at"]
    event_id = episodes.primary_event_id(conn, episode_id)

    result = {"created": 0, "merged": 0, "dropped": len(dropped), "created_ids": []}

    db.clear_commitments_for_episode(conn, episode_id)

    for item in kept:
        candidates = db.open_commitments_for_owner(conn, item["owner_norm"])
        # Lexical first; the judge only sees pairs that are plausible and did not
        # match on wording (§11). It cannot block: on any failure this is the
        # lexical answer.
        match, score, _how = similar.resolve(item, candidates)

        if match is not None:
            # Same owner, near-identical text, still open: this is the same
            # promise made again. Append a mention, do not create a second row.
            db.add_mention(
                conn,
                int(match["id"]),
                episode_id,
                occurred_at,
                item["quote"],
                item["speaker"],
            )
            db.touch_commitment_due(conn, int(match["id"]), item["due_date"])
            result["merged"] += 1
            continue

        result["created_ids"].append(db.insert_commitment(
            conn,
            {
                **item,
                "episode_id": episode_id,
                "event_id": event_id,
                "occurred_at": occurred_at,
            },
        ))
        result["created"] += 1

    for item in dropped:
        db.record_drop(conn, episode_id, item.get("_reason", "unknown"), item)

    return result


def _already_extracted(conn: sqlite3.Connection, episode_id: int) -> bool:
    row = conn.execute(
        "SELECT extracted_at FROM episodes WHERE id = ?", (episode_id,)
    ).fetchone()
    return bool(row and row["extracted_at"])


def extract_episode(conn: sqlite3.Connection, episode, *, extract_fn=None) -> dict:
    """Extract one episode and store the result.

    On failure the episode is deliberately left unextracted — `extracted_at`
    stays NULL — so the next sync retries it. Overloaded endpoints fail often
    enough that losing a meeting to one bad response is not acceptable.
    """
    run = extract_fn or (lambda ep: extract.extract(ep))
    label = episode["title"] or f"episode {episode['id']}"

    try:
        outcome = run(episode)
    except Exception as exc:
        return {"error": f"{label}: {exc}", "created": 0, "merged": 0,
                "dropped": 0, "drops": [], "commitment_ids": []}

    with db.transaction(conn):
        # Re-read `extracted_at` here, inside the write transaction, and not
        # from the row we were handed. That row was read before the model call,
        # which takes a minute or more, and in that minute another process can
        # extract this same episode and push its rows to Notion — a capture and
        # a tick both reaching one note is not exotic, it is what happens when
        # you dictate something while the timer is due.
        #
        # Clearing then would delete rows that already carry a Notion page id,
        # re-insert them with fresh ids, and the next push would create a second
        # card for every one. Measured 2026-08-06 on episode 16: seven cards
        # pushed by the capture, thirteen rows rebuilt by the tick ninety
        # seconds later, six duplicate pages on the board and SQLite reusing the
        # freed rowids so the ids on the orphaned pages pointed at other tasks.
        #
        # So whoever commits second merges instead. `transaction()` is
        # BEGIN IMMEDIATE, which serialises the two writers and is what makes
        # this check meaningful rather than a smaller window on the same race.
        if _already_extracted(conn, int(episode["id"])):
            stats = merge_outcome(conn, episode, outcome)
            stats["raced"] = True
            return stats

        applied = apply_extraction(
            conn, episode, outcome.get("kept", []), outcome.get("dropped", [])
        )
        db.mark_extracted(
            conn,
            int(episode["id"]),
            outcome.get("usage", {}).get("model") or config.MODEL,
        )

    return {
        "raced": False,
        "error": None,
        "created": applied["created"],
        "merged": applied["merged"],
        "dropped": applied["dropped"],
        "drops": [
            {"reason": d.get("_reason", "unknown"),
             "task": d.get("task"), "quote": d.get("quote")}
            for d in outcome.get("dropped", [])
        ],
        # The ids the insert actually returned. This used to diff the set of ids
        # before and after, which silently returned nothing whenever a row had
        # just been cleared from this episode: SQLite reuses the freed rowid, so
        # "after" equalled "before" and a real capture reported zero tasks.
        "commitment_ids": applied["created_ids"],
        "usage": outcome.get("usage"),
    }


# How much two quotes have to overlap to be the same line of the transcript (§25).
#
# **Measured on this board, not guessed.** Equality was the original rule and it
# breaks on the one thing that actually happens: Wispr's refine pass rewrites the
# transcript, so "right, including the positioning document, uh, the headlines"
# becomes "right? Including the positioning document, the headlines" and the
# identity key stops matching — which is how one note extracted twice produced two
# parallel sets of cards.
#
# Across every pair of rows inside one note: the known duplicates scored 0.67,
# 0.73, 0.78, 0.83 and 0.89, and the highest score between two genuinely different
# tasks was 0.31. A threshold of 0.6 sits in the middle of that gap.
QUOTE_MATCH = 0.6


def evidence_score(a: str | None, b: str | None) -> float:
    """How much two quotes look like the same line of the transcript.

    Loosened through the same normaliser the verbatim check uses, so a re-quote
    with different formatting still reads as the same evidence, then compared by
    overlap rather than equality — because a rewritten transcript changes the
    words while still pointing at the same promise.
    """
    if not a or not b:
        return 0.0
    la = extract._loosen(a, markup=True)
    lb = extract._loosen(b, markup=True)
    if not la or not lb:
        return 0.0
    if la == lb:
        return 1.0
    return dedup.jaccard(dedup.normalise_text(la), dedup.normalise_text(lb))


def _same_evidence(a: str | None, b: str | None) -> bool:
    """Do two quotes point at the same line of the transcript?"""
    return evidence_score(a, b) >= QUOTE_MATCH


def reextract_episode(conn: sqlite3.Connection, episode, *, extract_fn=None) -> dict:
    """Run extraction again for one episode and MERGE the result.

    Deliberately not `apply_extraction`, which clears the episode's rows first.
    A refresh has to survive the work already done on the board, so:

      - manual rows are never touched;
      - rows a human edited keep their wording, and only their evidence is
        refreshed;
      - untouched extracted rows are updated in place, keeping status and
        mention history;
      - anything new is added;
      - rows the model no longer returns are kept and reported, never silently
        deleted — a worse second extraction must not lose a real commitment.
    """
    run = extract_fn or (lambda ep: extract.extract(ep))
    episode_id = int(episode["id"])
    label = episode["title"] or f"episode {episode_id}"

    # Asking for a refresh is asking for this note to be read, which un-mutes it
    # (§17). Otherwise "Refresh tasks" on a muted note would appear to do nothing.
    with db.transaction(conn):
        db.set_muted(conn, episode_id, False)

    try:
        outcome = run(episode)
    except Exception as exc:
        return {"error": f"{label}: {exc}"}

    with db.transaction(conn):
        return merge_outcome(conn, episode, outcome)


def merge_outcome(conn: sqlite3.Connection, episode, outcome) -> dict:
    """Merge an already-computed extraction into an episode's existing rows.

    Split out of `reextract_episode` so the same merge can be reached from
    `extract_episode` when it loses a race, which is the one case where an
    extraction that *started* as a first-time extraction must not clear.

    **Assumes a write transaction is already open**, because both callers need
    the check that routed them here and the merge itself to be one atomic step.
    """
    episode_id = int(episode["id"])
    kept = outcome.get("kept", [])
    dropped = outcome.get("dropped", [])
    occurred_at = episode["started_at"]
    event_id = episodes.primary_event_id(conn, episode_id)

    stats = {"error": None, "created": 0, "updated": 0, "merged": 0,
             "protected": 0, "unmatched": 0, "dropped": len(dropped),
             "drops": [{"reason": d.get("_reason", "unknown"), "task": d.get("task"),
                        "quote": d.get("quote")} for d in dropped],
             "commitment_ids": [], "usage": outcome.get("usage")}

    mine = [r for r in db.commitments_for_episode(conn, episode_id)
            if r["origin"] == "extracted"]
    unclaimed = {int(r["id"]): r for r in mine}

    for item in kept:
        # Identity within one meeting is the QUOTE, not the task text. The
        # quote is a verbatim line from the transcript, so it survives any
        # rewording — including a rename by a human, which would otherwise
        # drop below the dedup threshold and produce a duplicate.
        #
        # The BEST-scoring quote wins, not the first one over the line: a
        # rewritten transcript can leave two rows plausibly close to one line, and
        # taking whichever came first out of a dict is a coin flip (§25).
        scored = sorted(
            ((evidence_score(r["quote"], item["quote"]), r) for r in unclaimed.values()),
            key=lambda pair: (pair[0], int(pair[1]["id"])), reverse=True)
        match = scored[0][1] if scored and scored[0][0] >= QUOTE_MATCH else None

        if match is None:
            # The owner filter is deliberately NOT applied here, and that is a
            # change made after measuring (§25). One note's two extraction passes
            # spelled the same person `Raul` and `Rahul Balakavi`, `Himanshu` and
            # `Himanshu Rathod` — so the filter hid a pair scoring 0.70 on task
            # text, well over the threshold. Within ONE note the task text at 0.6
            # is a strong enough signal without it, and a wrong owner is visible
            # on the card, while a duplicate is not.
            match, _ = dedup.find_match(item, list(unclaimed.values()))

        if match is not None:
            row = unclaimed.pop(int(match["id"]))
            if row["edited"]:
                # Keep the human's wording; refresh only the evidence.
                db.update_commitment(conn, int(row["id"]),
                                     {"quote": item["quote"], "speaker": item["speaker"]},
                                     mark_edited=False)
                stats["protected"] += 1
            else:
                db.update_commitment(conn, int(row["id"]), {
                    "task": item["task"], "direction": item["direction"],
                    "owner": item["owner"],
                    "due_date": item["due_date"] or row["due_date"],
                    "quote": item["quote"], "speaker": item["speaker"],
                }, mark_edited=False)
                stats["updated"] += 1
            continue

        # Neither the quote nor the wording matched, which leaves the case both
        # lexical steps are blind to: the same promise said differently. Two kinds
        # of candidate, asked in ONE question (§25):
        #
        #   - rows from THIS note that nothing has claimed. The judge used to be
        #     denied these, so a second extraction pass had no semantic backstop
        #     at all and inserted a parallel card. Measured on episode 40: it
        #     recognised 6 of 8, including a pair the owner filter had hidden.
        #   - open promises from OTHER notes, which is D4's restatement case.
        #
        # One call rather than two, and where the winner came from decides what
        # happens to it: a row from this note is the same card being re-extracted
        # and gets updated, a row from elsewhere gets a mention.
        elsewhere = [r for r in db.open_commitments_for_owner(conn, item["owner_norm"])
                     if int(r["episode_id"]) != episode_id]
        match, _score, _how = similar.resolve(item, list(unclaimed.values()) + elsewhere)
        if match is not None and int(match["id"]) in unclaimed:
            row = unclaimed.pop(int(match["id"]))
            db.update_commitment(conn, int(row["id"]), {
                "quote": item["quote"], "speaker": item["speaker"],
                **({} if row["edited"] else {
                    "task": item["task"], "direction": item["direction"],
                    "owner": item["owner"],
                    "due_date": item["due_date"] or row["due_date"]}),
            }, mark_edited=False)
            stats["protected" if row["edited"] else "updated"] += 1
            continue
        if match is not None:
            db.add_mention(conn, int(match["id"]), episode_id, occurred_at,
                           item["quote"], item["speaker"])
            db.touch_commitment_due(conn, int(match["id"]), item["due_date"])
            stats["merged"] += 1
            continue

        new_id = db.insert_commitment(conn, {
            **item, "episode_id": episode_id, "event_id": event_id,
            "occurred_at": occurred_at,
        })
        stats["created"] += 1
        stats["commitment_ids"].append(new_id)

    stats["unmatched"] = len(unclaimed)

    conn.execute("DELETE FROM extraction_drops WHERE episode_id = ?", (episode_id,))
    for item in dropped:
        db.record_drop(conn, episode_id, item.get("_reason", "unknown"), item)

    db.mark_extracted(conn, episode_id,
                      (outcome.get("usage") or {}).get("model") or config.MODEL)

    return stats


def revalidate_drops(conn: sqlite3.Connection, *, apply: bool = False) -> dict:
    """Re-check stored drops against the current checker. No model calls.

    Every rejected commitment is kept in `extraction_drops` with the model's
    original JSON, so when the verbatim-quote check improves, the ones it used
    to reject wrongly can be recovered from what is already on disk instead of
    paying for the meeting again.
    """
    result = {"checked": 0, "recovered": [], "still_dropped": 0, "created": 0, "merged": 0}

    rows = conn.execute(
        """SELECT d.id, d.payload, d.reason, e.id AS episode_id, e.title, e.started_at,
                  e.transcript, e.kind
             FROM extraction_drops d
             JOIN episodes e ON e.id = d.episode_id
         ORDER BY d.id"""
    ).fetchall()

    for row in rows:
        result["checked"] += 1
        try:
            payload = json.loads(row["payload"])
        except json.JSONDecodeError:
            result["still_dropped"] += 1
            continue

        # `kind` rides along so a capture's drops are re-checked against the
        # thresholds that were applied to them (§10, D14), not a meeting's.
        episode = {"transcript": row["transcript"], "started_at": row["started_at"],
                   "kind": row["kind"]}
        kept, _ = extract.validate({"commitments": [payload]}, episode)
        if not kept:
            result["still_dropped"] += 1
            continue

        item = kept[0]
        result["recovered"].append({
            "task": item["task"],
            "owner": item["owner"],
            "meeting": row["title"],
            "matched": item["quote_match"],
            "was": row["reason"],
        })

        if not apply:
            continue

        with db.transaction(conn):
            candidates = db.open_commitments_for_owner(conn, item["owner_norm"])
            match, _score = dedup.find_match(item, candidates)
            if match is not None:
                db.add_mention(conn, int(match["id"]), int(row["episode_id"]),
                               row["started_at"], item["quote"], item["speaker"])
                db.touch_commitment_due(conn, int(match["id"]), item["due_date"])
                result["merged"] += 1
            else:
                db.insert_commitment(conn, {
                    **item,
                    "episode_id": int(row["episode_id"]),
                    "event_id": episodes.primary_event_id(conn, int(row["episode_id"])),
                    "occurred_at": row["started_at"],
                })
                result["created"] += 1
            conn.execute("DELETE FROM extraction_drops WHERE id = ?", (row["id"],))

    return result


def run_sync(conn: sqlite3.Connection, *, extract_fn=None, inbox_path=None, verbose=False) -> dict:
    """Ingest the inbox, then extract every episode that needs it.

    `extract_fn(episode) -> {"kept": [...], "dropped": [...]}` is injectable so
    the pipeline can be exercised without hitting the API.
    """
    run = extract_fn or (lambda ep: extract.extract(ep))

    stats = {
        "files": 0,
        "events_new": 0,
        "episodes_new": 0,
        "extracted": 0,
        "refreshed": 0,
        "created": 0,
        "updated": 0,
        "merged": 0,
        "protected": 0,
        "unmatched": 0,
        "dropped": 0,
        "errors": [],
        "problems": [],
        "usage": [],
    }

    ingested = episodes.ingest_inbox(conn, inbox_path)
    stats.update(
        files=ingested["files"],
        events_new=ingested["events_new"],
        episodes_new=ingested["episodes_new"],
        problems=ingested["problems"],
    )

    for episode in db.episodes_needing_extraction(conn):
        label = episode["title"] or f"episode {episode['id']}"

        # An episode that has never been extracted gets the clearing path. One
        # whose transcript CHANGED is a refresh, and refresh must not undo work
        # already done on the board: `apply_extraction` would delete this
        # episode's rows and re-insert them with new ids, which drops the Notion
        # page id off every one and makes the next push create duplicates.
        # `reextract_episode` merges in place instead.
        #
        # This matters the moment sync runs unattended, because a transcript
        # legitimately changes after the fact: Wispr's refine pass rewrites it
        # when the summary is generated.
        first_time = episode["extracted_at"] is None
        outcome = (extract_episode if first_time else reextract_episode)(
            conn, episode, extract_fn=run
        )

        if outcome["error"]:
            stats["errors"].append(outcome["error"])
            if verbose:
                print(f"  {outcome['error']}")
            continue

        # `raced` means it began as a first-time extraction and finished as a
        # merge, because another process got there during the model call. Count
        # it as what it did, not as what it set out to do.
        stats["extracted" if first_time and not outcome.get("raced") else "refreshed"] += 1
        for key in ("created", "updated", "merged", "protected", "unmatched", "dropped"):
            stats[key] += outcome.get(key, 0)
        if outcome.get("usage"):
            stats["usage"].append(outcome["usage"])

        if verbose:
            if first_time:
                print(f"  {label}: +{outcome['created']} new, "
                      f"{outcome['merged']} merged, {outcome['dropped']} dropped")
            else:
                print(f"  {label}: refreshed -> +{outcome['created']} new, "
                      f"{outcome.get('updated', 0)} updated in place, "
                      f"{outcome.get('protected', 0)} kept as edited, "
                      f"{outcome.get('unmatched', 0)} no longer returned, "
                      f"{outcome['dropped']} dropped")

    stats["tasks"] = conn.execute("SELECT COUNT(*) AS n FROM commitments").fetchone()["n"]
    return stats
