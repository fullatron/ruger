"""Telegram capture: a thought on your phone becomes a task on the board (§20).

You message a bot, and this turns that message into the same thing the menu bar
dialog produces — a note in `~/.pkm/inbox`, extracted by the capture prompt,
deduped, logged, pushed to Notion. It reuses `capture.run` wholesale rather than
growing a second pipeline, which is D2 holding for the fourth time.

## Nothing is hosted, and that is the whole design

Telegram offers two ways to receive messages. `setWebhook` needs a public HTTPS
endpoint, which would mean deploying something, holding the bot token on a
third party's disk, and then still needing a way to reach this laptop's SQLite.
`getUpdates` is a long poll: we call Telegram, it holds the connection open for
`POLL_SECONDS`, and hands back whatever arrived. It is a PULL, so there is no
public surface, no certificate, no bill, and no second copy of the task text.

The cost is that nothing happens while the machine is asleep. Telegram queues
undelivered updates for **24 hours**, so a message sent to a closed laptop is
processed on wake; past 24h it is gone. That is the actual limit, and it is the
one thing hosting would have bought.

## The offset is an acknowledgement, not a bookmark

`getUpdates(offset=N)` means two things at once: send me updates from N, and
**forget everything below N**. Telegram will never hand those back. So the
offset is committed only after the message has been acted on, and it is
committed to SQLite (`connector_state`) rather than to a file beside the code,
because the repo has already moved home directory once.

The consequence to keep in mind when editing `poll_once`: advancing too early
loses a thought silently, and never advancing wedges the loop on one bad
message forever. Both are handled explicitly and neither is the default.

## The allowlist is not optional

A bot token is a bearer credential and the bot is reachable by anyone who
learns its handle. Without `PKM_TELEGRAM_CHAT` set, a stranger's message becomes
a task on your board and, worse, arbitrary text from a stranger reaches the
model. The quote check does not help here: it defends against a lying model, not
a hostile note. So this refuses to run with an empty allowlist rather than
defaulting to open. `--whoami` exists to get you the id without that hole.
"""

from __future__ import annotations

import json
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path

from .. import config, db

API_ROOT = "https://api.telegram.org"

# How long Telegram holds an idle connection open. Long enough that an idle hour
# costs ~120 requests instead of thousands, short enough that a dropped socket
# is noticed and retried within the minute.
POLL_SECONDS = 30

# Read timeout has to outlast the long poll itself or every quiet minute looks
# like a network failure.
SOCKET_MARGIN = 15

# Telegram's own ceiling on a message. Replies are trimmed rather than split:
# a summary line that needs two messages has already failed at being a summary.
MAX_REPLY = 4000

STATE_KEY = "telegram.offset"

# Only `message` is asked for. Edits, reactions, channel posts and callbacks
# would otherwise sit in the queue and be acknowledged unread by the next
# offset, and an edited message arriving as new work would duplicate a task.
ALLOWED_UPDATES = ["message"]

# Backoff when Telegram or the network is unreachable. Never gives up: launchd
# would restart us anyway, and a restart loses the long poll's warm connection
# for no benefit.
RETRY_SECONDS = 5
RETRY_MAX = 120


class TelegramError(Exception):
    pass


def token(value: str | None = None) -> str:
    got = (value or config.TELEGRAM_TOKEN or "").strip()
    if not got:
        raise TelegramError(
            "no bot token. Message @BotFather, then put the token in .env as "
            "PKM_TELEGRAM_TOKEN=…")
    return got


def api(method: str, payload: dict | None = None, *,
        bot_token: str | None = None, timeout: float | None = None) -> dict:
    """One Bot API call. Returns the `result` field, raises on anything else.

    Telegram reports failure in the BODY with HTTP 200 as often as not, so the
    status code is not the thing to judge by — `ok` is.
    """
    url = f"{API_ROOT}/bot{token(bot_token)}/{method}"
    body = json.dumps(payload or {}).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"})

    try:
        with urllib.request.urlopen(request, timeout=timeout or 30) as response:
            parsed = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            parsed = json.loads(exc.read().decode("utf-8"))
        except Exception:
            raise TelegramError(f"{method}: HTTP {exc.code}") from exc
        raise TelegramError(_explain(method, parsed)) from exc

    if not parsed.get("ok"):
        raise TelegramError(_explain(method, parsed))
    return parsed.get("result")


def _explain(method: str, parsed: dict) -> str:
    """Telegram's error, plus what to do about it when we know.

    The token and the webhook conflict are the two that arrive looking like
    something else entirely, so they are spelled out rather than passed through.
    """
    code = parsed.get("error_code")
    detail = str(parsed.get("description") or "no description")
    if code == 401:
        return ("Telegram rejected the bot token. Check PKM_TELEGRAM_TOKEN, and "
                "note that /revoke in @BotFather invalidates the old one.")
    if code == 409:
        return ("another process is already polling this bot, or a webhook is "
                "set. Only one reader at a time: stop the other `pkm telegram`, "
                "or clear the webhook with the deleteWebhook method.")
    return f"{method}: {detail} ({code})"


def get_updates(offset: int | None = None, *, timeout: int | None = None,
                bot_token: str | None = None) -> list[dict]:
    wait = POLL_SECONDS if timeout is None else max(0, int(timeout))
    payload: dict = {"timeout": wait, "allowed_updates": ALLOWED_UPDATES}
    if offset is not None:
        payload["offset"] = int(offset)
    return list(api("getUpdates", payload, bot_token=bot_token,
                    timeout=wait + SOCKET_MARGIN) or [])


def send(chat_id: int, text: str, *, bot_token: str | None = None) -> None:
    """Answer in the chat. Plain text on purpose.

    No `parse_mode`: a task line can carry underscores, asterisks and brackets,
    and Markdown mode answers a stray one with HTTP 400 — so formatting the
    reply would mean losing exactly the replies that quote real task text.
    """
    api("sendMessage", {"chat_id": int(chat_id),
                        "text": (text or "").strip()[:MAX_REPLY] or "…",
                        "disable_web_page_preview": True},
        bot_token=bot_token)


# --- reading a message ------------------------------------------------------


def chat_of(update: dict) -> int | None:
    chat = ((update or {}).get("message") or {}).get("chat") or {}
    try:
        return int(chat.get("id"))
    except (TypeError, ValueError):
        return None


def text_of(update: dict) -> str:
    """The words to capture, or "" when this update carries none.

    A caption counts: a photo of a whiteboard with "chase the pricing sheet"
    under it is a capture. The photo itself is not downloaded — Ruger stores no
    media, for the same reason it records no audio (D12).
    """
    message = (update or {}).get("message") or {}
    return str(message.get("text") or message.get("caption") or "").strip()


def who(update: dict) -> str:
    """A readable label for the sender, for logs and `--whoami`. Never the id alone."""
    sender = ((update or {}).get("message") or {}).get("from") or {}
    name = " ".join(str(sender.get(k) or "") for k in ("first_name", "last_name")).strip()
    handle = str(sender.get("username") or "").strip()
    if name and handle:
        return f"{name} (@{handle})"
    return name or (f"@{handle}" if handle else "unknown")


def allowed(chat_id: int | None, chats: set[int] | None = None) -> bool:
    permitted = config.TELEGRAM_CHATS if chats is None else chats
    return chat_id is not None and chat_id in permitted


# --- acting on one message --------------------------------------------------


def handle(update: dict, *, conn: sqlite3.Connection, push: bool = True,
           capture_fn=None, send_fn=None, chats: set[int] | None = None,
           bot_token: str | None = None) -> dict:
    """Turn one update into tasks and answer in the chat.

    Returns what happened, including `ack`: whether this update may be
    acknowledged to Telegram. False means the message has NOT been dealt with
    and must be offered again, which is the difference between a retry and a
    lost thought.
    """
    from .. import capture

    chat_id = chat_of(update)
    reply = send_fn or (lambda cid, text: send(cid, text, bot_token=bot_token))

    if not allowed(chat_id, chats):
        # Deliberately silent. Answering tells someone who guessed the bot's
        # handle that it is live and attended, and there is nothing they could
        # usefully be told. Acknowledged so one stranger cannot wedge the loop.
        return {"ack": True, "acted": False, "chat_id": chat_id,
                "reason": f"ignored a message from chat {chat_id} (not in PKM_TELEGRAM_CHAT)"}

    text = text_of(update)
    if not text:
        reply(chat_id, "That had no text in it. Ruger captures words, not media.")
        return {"ack": True, "acted": False, "chat_id": chat_id,
                "reason": "no text in the message"}

    try:
        # §24. `via` is the one thing this transport knows that `capture.run`
        # cannot work out for itself: the menu bar and the phone share every
        # other line of that path, so without it a card cannot say which.
        result = (capture_fn or capture.run)(text, conn=conn, push=push,
                                             via="telegram")
    except capture.CaptureError as exc:
        # Deterministic and about the message itself — too long, or empty after
        # stripping. Retrying cannot change the answer, so acknowledge it and
        # say why rather than offering it forever.
        reply(chat_id, str(exc))
        return {"ack": True, "acted": False, "chat_id": chat_id,
                "reason": f"refused: {exc}"}

    # Everything past here means `capture.run` returned. Note that it writes the
    # note to the inbox BEFORE it calls the model, so even a result carrying an
    # error has the thought safely on disk and the next `pkm sync` retries it.
    # That is what makes acknowledging a failed extraction safe.
    #
    # It is reported as `deferred` rather than counted as captured, because the
    # two are not the same thing and a log that says "1 captured" after a
    # provider outage is a log that lies about where your task is.
    deferred = bool(result.get("error"))
    line = capture.summarise(result)
    try:
        reply(chat_id, line)
    except TelegramError as exc:
        # The tasks exist. Losing the receipt is not worth replaying the message
        # and creating them a second time.
        return {"ack": True, "acted": not deferred, "deferred": deferred,
                "chat_id": chat_id, "result": result,
                "reason": f"captured, but the reply failed: {exc}"}

    return {"ack": True, "acted": not deferred, "deferred": deferred,
            "chat_id": chat_id, "result": result, "reason": line}


# --- the loop ---------------------------------------------------------------


def poll_once(conn: sqlite3.Connection, *, push: bool = True,
              timeout: int | None = None, capture_fn=None, send_fn=None,
              updates_fn=None, chats: set[int] | None = None,
              bot_token: str | None = None, report=None) -> dict:
    """One getUpdates cycle. Each message is acknowledged as it is finished.

    The offset is stored per message rather than once per batch: a batch is
    however much piled up while the laptop slept, and a crash halfway through
    one must not re-run the half that already made tasks.
    """
    say = report or (lambda text: None)
    offset = stored_offset(conn)
    fetch = updates_fn or (lambda off: get_updates(off, timeout=timeout,
                                                   bot_token=bot_token))

    updates = fetch(offset)
    stats = {"received": len(updates), "captured": 0, "ignored": 0,
             "deferred": 0, "held": 0}

    for update in updates:
        try:
            update_id = int(update.get("update_id"))
        except (TypeError, ValueError, AttributeError):
            continue

        try:
            outcome = handle(update, conn=conn, push=push, capture_fn=capture_fn,
                             send_fn=send_fn, chats=chats, bot_token=bot_token)
        except Exception as exc:  # noqa: BLE001 — see below
            # Anything unforeseen: a locked database, a provider client blowing
            # up in a new way. NOT acknowledged, and the batch stops here so the
            # order of the remaining messages is preserved. The cost of being
            # wrong is one duplicate task; the cost of the other choice is a
            # thought that is gone.
            stats["held"] += 1
            say(f"  held update {update_id}: {exc}")
            break

        if outcome.get("deferred"):
            stats["deferred"] += 1
        elif outcome["acted"]:
            stats["captured"] += 1
        else:
            stats["ignored"] += 1
        say(f"  {outcome['reason']}")

        if outcome["ack"]:
            with db.transaction(conn):
                db.set_state(conn, STATE_KEY, str(update_id + 1))

    return stats


def stored_offset(conn: sqlite3.Connection) -> int | None:
    raw = db.get_state(conn, STATE_KEY)
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def run(conn: sqlite3.Connection, *, push: bool = True, once: bool = False,
        timeout: int | None = None, report=None, sleep=time.sleep, **kwargs) -> dict:
    """Poll until interrupted. This is what the launchd agent runs.

    A network failure backs off and retries rather than exiting: launchd would
    restart us, but a restart throws away the warm connection and re-reads the
    whole config for a blip that fixes itself.
    """
    say = report or (lambda text: None)
    if not (kwargs.get("chats") if kwargs.get("chats") is not None
            else config.TELEGRAM_CHATS):
        raise TelegramError(
            "PKM_TELEGRAM_CHAT is empty, so nobody is allowed to write to your "
            "board. Run `pkm telegram --whoami`, message the bot, and put the "
            "chat id it prints into .env. This refuses to accept everyone.")

    totals = {"received": 0, "captured": 0, "ignored": 0, "deferred": 0,
              "held": 0, "cycles": 0}
    wait = RETRY_SECONDS

    while True:
        try:
            stats = poll_once(conn, push=push, timeout=timeout, report=report, **kwargs)
            wait = RETRY_SECONDS
        except TelegramError as exc:
            say(f"! {exc}")
            if once:
                raise
            sleep(wait)
            wait = min(RETRY_MAX, wait * 2)
            continue
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # Offline, asleep, or Telegram is having a moment. Nothing has been
            # acknowledged, so nothing is lost by waiting.
            say(f"! unreachable: {exc}")
            if once:
                raise TelegramError(f"could not reach Telegram: {exc}") from exc
            sleep(wait)
            wait = min(RETRY_MAX, wait * 2)
            continue

        totals["cycles"] += 1
        for key in ("received", "captured", "ignored", "deferred", "held"):
            totals[key] += stats[key]
        if once:
            return totals


def whoami(*, timeout: int = 10, bot_token: str | None = None,
           updates_fn=None, me_fn=None) -> dict:
    """Report the bot and whoever has messaged it, and acknowledge NOTHING.

    Pairing step. Because it never advances the offset, a message you send to
    find your chat id is still waiting to be captured once you have allowlisted
    yourself — so the first thing you type is not wasted.
    """
    me = (me_fn or (lambda: api("getMe", bot_token=bot_token, timeout=timeout)))() or {}
    fetch = updates_fn or (lambda: get_updates(None, timeout=timeout,
                                               bot_token=bot_token))
    seen: dict[int, dict] = {}
    for update in fetch():
        chat_id = chat_of(update)
        if chat_id is None:
            continue
        entry = seen.setdefault(chat_id, {"chat_id": chat_id, "who": who(update),
                                          "messages": 0, "sample": ""})
        entry["messages"] += 1
        entry["sample"] = entry["sample"] or text_of(update)[:60]
    return {"bot": str(me.get("username") or me.get("first_name") or "?"),
            "chats": sorted(seen.values(), key=lambda c: c["chat_id"])}
