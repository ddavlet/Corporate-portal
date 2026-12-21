"""
Messaging Gateway — Telegram Adapter
--------------------------------------
Platform-neutral API. The backend sends/receives universal messages; this service
translates them to/from the Telegram Bot API. Replacing Telegram with Slack or
another platform requires only deploying a different gateway — no backend changes.

Endpoints:
  POST /v1/messaging/send               — send / edit / delete via Telegram
  POST /v1/messaging/webhook/{bot_token}— receive Telegram updates, forward
                                          interactions and known slash commands
  POST /v1/messaging/commands/set       — register the bot's slash-command menu
  POST /v1/messaging/description/set    — set the bot's description + short description
  POST /v1/messaging/menu-button/set    — set the default menu button (web app)
  GET  /health                          — liveness + DB status

Authentication: none — Docker internal network only (no public exposure).

Actions:
  send             → sendMessage  (plain text)
  send_interactive → sendMessage  (with dynamic buttons)
  edit             → editMessageText (also clears buttons when buttons=[])
  edit_interactive → editMessageText (with dynamic button update)
  delete           → deleteMessage
  typing           → sendChatAction (typing indicator)

Owner delete (webhook): a reply of exactly "-" from a Telegram user listed in
OWNER_TELEGRAM_IDS to a message of this bot deletes both the bot's message and
the "-" reply. Nothing is forwarded to the backend; one gateway_logs row
(action=owner_delete) with ids only is written. Empty OWNER_TELEGRAM_IDS → off.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Path, Request
from fastapi.responses import JSONResponse

import db
import outbox_worker
from delivery import CONNECT_ERRORS, TgResult, classify_exception, classify_tg_response
from log_redaction import install_log_redaction, redact
from models import (
    CHAT_ACTIONS,
    DELETE_ACTIONS,
    EDIT_ACTIONS,
    SEND_ACTIONS,
    CommandsSetRequest,
    DescriptionSetRequest,
    DispatchRequest,
    MenuButtonSetRequest,
    WebhookDeleteRequest,
    WebhookSetRequest,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
install_log_redaction()  # httpx/uvicorn log full URLs with bot tokens
logger = logging.getLogger(__name__)

BACKEND_URL = os.environ.get("BACKEND_WEBHOOK_URL", "")
# Optional Host header so Django tenant middleware sees a real subdomain (e.g. test.localhost:8001).
BACKEND_WEBHOOK_HTTP_HOST = (os.environ.get("BACKEND_WEBHOOK_HTTP_HOST", "") or "").strip()
PUBLIC_WEBHOOK_BASE_URL = (os.environ.get("PUBLIC_WEBHOOK_BASE_URL", "") or "").rstrip("/")
BACKEND_EVENT_LOG_URL = (os.environ.get("BACKEND_EVENT_LOG_URL", "") or "").strip()


def _parse_owner_ids(raw: str) -> frozenset[str]:
    """Comma-separated Telegram user ids → set of strings; blanks ignored."""
    return frozenset(part.strip() for part in (raw or "").split(",") if part.strip())


# Telegram user ids allowed to delete bot messages by replying "-". Empty → feature off.
OWNER_TELEGRAM_IDS = _parse_owner_ids(os.environ.get("OWNER_TELEGRAM_IDS", ""))

# Full list of Telegram update types to subscribe to when registering a webhook.
# Includes opt-in types (chat_member, message_reaction, etc.) not sent by default.
_ALL_ALLOWED_UPDATES = [
    "message", "edited_message", "channel_post", "edited_channel_post",
    "callback_query", "inline_query", "chosen_inline_result",
    "my_chat_member", "chat_member", "chat_join_request",
    "message_reaction", "message_reaction_count",
    "shipping_query", "pre_checkout_query", "poll", "poll_answer",
    "chat_boost", "removed_chat_boost",
]


# ── Lifespan ──────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    pool = await db.create_pool()
    if pool:
        await db.init_tables(pool)
        await _init_outbox_safely(pool)
    worker = _start_outbox_worker()
    yield
    await outbox_worker.stop(worker)
    pool = db.get_pool()
    if pool:
        await pool.close()


async def _init_outbox_safely(pool) -> None:
    """Outbox DDL and token store. A failure only disables the outbox; startup goes on."""
    if not db.OUTBOX_ENABLED:
        logger.info("Outbox disabled by TG_GATEWAY_OUTBOX_ENABLED")
        return
    try:
        await db.init_outbox(pool)
    except Exception as exc:
        logger.error("Outbox init failed — outbox disabled: %s: %s", type(exc).__name__, exc)
        return
    try:
        await db.init_token_store(pool)
    except Exception as exc:
        logger.error("Token store init failed — outbox disabled: %s: %s", type(exc).__name__, exc)


app = FastAPI(title="Messaging Gateway", version="2.0", lifespan=lifespan)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _tg_url(bot_token: str, method: str) -> str:
    return f"https://api.telegram.org/bot{bot_token}/{method}"


def _mask_bot_token(bot_token: str) -> str:
    token = (bot_token or "").strip()
    if len(token) <= 10:
        return "***"
    return f"{token[:6]}...{token[-4:]}"


def _markup(tg_keyboard: list[list[dict]]) -> dict | None:
    """Wrap Telegram keyboard rows in reply_markup. None → omit field entirely."""
    return {"inline_keyboard": tg_keyboard} if tg_keyboard else None


# Pause before the single retry after a connection error (request never left the gateway).
_CONNECT_RETRY_DELAY = 0.3


async def _tg_request(bot_token: str, method: str, body: dict) -> tuple[int, dict]:
    """POST to Telegram → (HTTP status, parsed body).

    Retries once only when the connection was never established (ConnectError,
    ConnectTimeout, PoolTimeout). ReadTimeout/WriteTimeout and other transport
    errors are raised without a retry: the request may already have reached
    Telegram, and repeating it could duplicate the message.
    A non-JSON or non-object body (e.g. 502 HTML from a proxy) becomes an ok=False
    dict; an ok=False body without error_code gets the HTTP status as error_code.
    """
    async with httpx.AsyncClient(timeout=10) as client:
        for attempt in range(2):
            try:
                resp = await client.post(_tg_url(bot_token, method), json=body)
            except CONNECT_ERRORS as exc:
                logger.warning("TG %s attempt %d failed: %s", method, attempt + 1, exc)
                if attempt == 1:
                    raise
                await asyncio.sleep(_CONNECT_RETRY_DELAY)
                continue
            try:
                data = resp.json()
            except ValueError:
                data = None
            if not isinstance(data, dict):
                logger.warning("TG %s non-JSON or non-object response: HTTP %s", method, resp.status_code)
                data = {"ok": False, "error_code": resp.status_code, "description": resp.text[:300]}
            elif not data.get("ok") and data.get("error_code") is None:
                data["error_code"] = resp.status_code
            return resp.status_code, data
    raise AssertionError("unreachable")  # pragma: no cover


async def _tg_post(bot_token: str, method: str, body: dict) -> dict:
    """Call Telegram API → parsed body; transport errors are raised (see _tg_request)."""
    _, data = await _tg_request(bot_token, method, body)
    return data


async def _tg_call(bot_token: str, method: str, body: dict) -> TgResult:
    """Same HTTP call and retry rule as _tg_post, but classified; never raises."""
    try:
        status_code, data = await _tg_request(bot_token, method, body)
    except Exception as exc:
        result = classify_exception(exc, bot_token)
        logger.warning("TG %s failed outcome=%s: %s", method, result.outcome, result.description)
        return result
    return classify_tg_response(status_code, data)


async def _telegram_api(bot_token: str, method: str, body: dict) -> tuple[int, dict]:
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(_tg_url(bot_token, method), json=body)
    try:
        payload = resp.json()
    except Exception:
        payload = {"ok": False, "description": resp.text[:500]}
    return resp.status_code, payload


# Order matters: more specific update kinds first so we surface the most useful
# event (e.g. bot-added-to-group) instead of the generic "message" wrapper.
_DISCOVERY_UPDATE_KEYS = (
    "my_chat_member",
    "chat_member",
    "message",
    "edited_message",
    "channel_post",
    "edited_channel_post",
)


def _detect_update_type(update: dict) -> str:
    """Return the Telegram update type — the single top-level key besides update_id.

    Covers every update kind (message, edited_message, callback_query, message_reaction,
    poll_answer, chat_join_request, …) so events are stored with their real type rather
    than a generic 'unknown'.
    """
    for key in update:
        if key != "update_id":
            return key
    return "unknown"


def _extract_chat_info(update: dict) -> dict | None:
    """Pull chat/sender identifiers out of a Telegram update for discovery logging.

    Why: the group chat_id (negative integer) is only revealed by Telegram in
    incoming updates. Logging it here lets an operator add the bot to a group,
    say "/start" or @mention it, and read the chat_id from gateway logs — no
    need to temporarily reroute the webhook to n8n.
    """
    for kind in _DISCOVERY_UPDATE_KEYS:
        node = update.get(kind)
        if not isinstance(node, dict):
            continue
        chat = node.get("chat") or {}
        sender = node.get("from") or {}
        info: dict[str, Any] = {
            "update_kind":   kind,
            "chat_id":       chat.get("id"),
            "chat_type":     chat.get("type"),
            "chat_title":    chat.get("title"),
            "from_id":       sender.get("id"),
            "from_username": sender.get("username"),
            "text":          node.get("text") if kind in ("message", "edited_message", "channel_post", "edited_channel_post") else None,
        }
        if kind in ("my_chat_member", "chat_member"):
            info["new_member_status"] = (node.get("new_chat_member") or {}).get("status")
        return info
    return None


# Strong references to in-flight fire-and-forget tasks. asyncio only keeps weak
# references to tasks, so without this a task can be garbage-collected mid-flight,
# silently dropping the event before the HTTP POST completes.
_background_tasks: set[asyncio.Task] = set()


def _schedule(coro) -> None:
    """Run a coroutine in the background, keeping a strong reference until it finishes."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _forward_event_log(data: dict) -> None:
    """Fire-and-forget POST to backend event log. Errors are logged, never raised."""
    if not BACKEND_EVENT_LOG_URL:
        return
    try:
        headers = {"Host": BACKEND_WEBHOOK_HTTP_HOST} if BACKEND_WEBHOOK_HTTP_HOST else None
        async with httpx.AsyncClient(timeout=4) as client:
            await client.post(BACKEND_EVENT_LOG_URL, json=data, headers=headers)
    except Exception as exc:
        logger.warning("event_log forward failed: %s", exc)


# ── Outbox path of /v1/messaging/send (requests with idempotency_key) ─────────

# A sending row is owned by its attempt for this long; afterwards it may be taken again.
OUTBOX_LEASE_SECONDS = 30
# Hard deadline of one Telegram call (connect retry included) — well inside the lease, so a
# row is never taken by another attempt while this one may still reach Telegram.
OUTBOX_ATTEMPT_DEADLINE_SECONDS = OUTBOX_LEASE_SECONDS - 5
# Recording "sent" is retried: a lost update would leave the row to be sent again.
_OUTBOX_MARK_SENT_TRIES = 3
_OUTBOX_MARK_SENT_PAUSE = 0.2
# Pause before the next attempt after a temporary failure (jittered) and an ambiguous one.
_OUTBOX_RETRY_BASE_SECONDS = 5
_OUTBOX_AMBIGUOUS_RETRY_SECONDS = 60
_OUTBOX_ERROR_MAX_LEN = 1000
# Telegram token: numeric bot id and a URL-safe secret. Anything else (spaces, slashes,
# control characters) could break the request URL and must not reach the outbox.
_BOT_TOKEN_RE = re.compile(r"\d{1,32}:[A-Za-z0-9_-]{1,128}")


def _float_env(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number, using %s", name, raw, default)
        return default
    return value if value > 0 else default


# How long /send waits for the first attempt before answering 202 queued.
SYNC_BUDGET_SECONDS = _float_env("TG_GATEWAY_SYNC_BUDGET_SECONDS", 8.0)


def _send_message_body(payload: DispatchRequest) -> dict:
    """sendMessage body for send actions (same fields as the legacy path)."""
    body: dict = {
        "chat_id":    payload.tg_recipient(),
        "text":       payload.text,
        "parse_mode": payload.tg_parse_mode(),
    }
    if payload.action == "send_interactive":
        markup = _markup(payload.tg_keyboard())
        if markup:
            body["reply_markup"] = markup
    if payload.reply_to_message_id:
        body["reply_parameters"] = {
            "message_id": payload.reply_to_message_id,
            "allow_sending_without_reply": True,
        }
    return body


def _outbox_error_text(result: TgResult, bot_token: str) -> str | None:
    """Error text safe for telegram_outbox and gateway_logs: no token, bounded length."""
    if not result.description:
        return None
    text = result.description
    token = (bot_token or "").strip()
    if token:
        text = text.replace(token, "***")
    return redact(text)[:_OUTBOX_ERROR_MAX_LEN]


def _bot_token_hash(bot_token: str) -> str:
    """sha256 of the token kept in telegram_outbox: the worker may send a row only with a
    stored token of the same hash, i.e. the one the caller of /send knew."""
    return hashlib.sha256(bot_token.encode()).hexdigest()


def _outbox_retry_delay(result: TgResult) -> float:
    if result.outcome == "ambiguous":
        # The message may have reached Telegram; the worker decides later.
        return float(_OUTBOX_AMBIGUOUS_RETRY_SECONDS)
    jittered = _OUTBOX_RETRY_BASE_SECONDS * random.uniform(0.5, 1.5)
    return max(jittered, float(result.retry_after or 0))


async def _outbox_tg_call(bot_token: str, body: dict) -> TgResult:
    """sendMessage bounded by OUTBOX_ATTEMPT_DEADLINE_SECONDS; past it the outcome is ambiguous."""
    try:
        return await asyncio.wait_for(
            _tg_call(bot_token, "sendMessage", body), OUTBOX_ATTEMPT_DEADLINE_SECONDS,
        )
    except asyncio.TimeoutError:
        description = f"no answer from Telegram within {OUTBOX_ATTEMPT_DEADLINE_SECONDS}s"
        logger.warning("TG sendMessage via outbox: %s", description)
        return TgResult(
            ok=False, outcome="ambiguous",
            data={"ok": False, "description": description}, description=description,
        )


async def _outbox_mark_sent(payload: DispatchRequest, outbox_id: int, message_id: int | None):
    """Record the delivery, retrying short DB failures; never raises."""
    for attempt in range(1, _OUTBOX_MARK_SENT_TRIES + 1):
        try:
            return await db.outbox_mark_sent(outbox_id, message_id)
        except Exception as exc:
            logger.warning(
                "outbox id=%s: mark sent try %d failed: %s", outbox_id, attempt, type(exc).__name__,
            )
            if attempt < _OUTBOX_MARK_SENT_TRIES:
                await asyncio.sleep(_OUTBOX_MARK_SENT_PAUSE)
    # The row stays "sending" although Telegram has the message: a later attempt would
    # duplicate it. The marker keeps the facts for manual reconciliation.
    logger.error(
        "OUTBOX_SENT_NOT_RECORDED idempotency_key=%s outbox_id=%s message_id=%s",
        payload.idempotency_key, outbox_id, message_id,
    )
    return None


async def _outbox_attempt(
    payload: DispatchRequest, outbox_id: int, body: dict, lease_until: datetime,
) -> tuple[TgResult, Any]:
    """One Telegram call for a row leased until lease_until, then the row is updated.
    Never raises."""
    result = await _outbox_tg_call(payload.bot_token, body)
    error = _outbox_error_text(result, payload.bot_token)
    row = None
    if result.ok:
        row = await _outbox_mark_sent(payload, outbox_id, result.message_id)
        try:
            # Telegram has just accepted this token, so it may replace the stored one.
            await db.upsert_bot_token(_bot_id_from_token(payload.bot_token), payload.bot_token)
        except Exception as exc:
            logger.warning("outbox id=%s: bot token update failed: %s", outbox_id, type(exc).__name__)
    else:
        try:
            if result.outcome == "permanent":
                row = await db.outbox_mark_failed_permanent(
                    outbox_id, result.error_code, error, lease_until=lease_until,
                )
            else:
                next_at = datetime.now(timezone.utc) + timedelta(seconds=_outbox_retry_delay(result))
                row = await db.outbox_mark_retry(
                    outbox_id, next_at, result.error_code, error, result.outcome, lease_until=lease_until,
                )
            if row is None:
                logger.warning("outbox id=%s: lease lost, row left to its current owner", outbox_id)
        except Exception as exc:
            logger.error(
                "outbox id=%s outcome=%s: row update failed: %s",
                outbox_id, result.outcome, type(exc).__name__,
            )
    if not result.ok:
        logger.error(
            "Telegram %s via outbox id=%s failed outcome=%s retry_after=%s: %s",
            payload.action, outbox_id, result.outcome, result.retry_after, error,
        )
    _schedule(_forward_event_log({
        "direction":    "outgoing",
        "event_type":   payload.action,
        "recipient_id": payload.recipient_id,
        "tenant_id":    payload.tenant_id,
        "payload":      payload.model_dump(exclude={"bot_token"}),
        "tg_response":  result.data or None,
    }))
    return result, row


async def _log_outbox_response(
    payload: DispatchRequest,
    *,
    status_code: int,
    message_id: int | None = None,
    error_text: str | None = None,
    tg_response: dict | None = None,
) -> None:
    await db.log_event(
        direction="out",
        endpoint="/v1/messaging/send",
        action=payload.action,
        tenant_id=payload.tenant_id,
        recipient_id=payload.recipient_id,
        message_id=message_id,
        ok=status_code == 200,
        status_code=status_code,
        error_text=error_text,
        payload=payload.model_dump(exclude={"bot_token"}),  # never log credentials
        tg_response=tg_response,
    )


def _outbox_ok(payload: DispatchRequest, outbox_id: int, message_id: int | None, duplicate: bool) -> JSONResponse:
    content: dict[str, Any] = {
        "ok":           True,
        "tenant":       payload.tenant_id,
        "recipient_id": payload.recipient_id,
        "message_id":   message_id,
        "outbox_id":    outbox_id,
    }
    if duplicate:
        content["duplicate"] = True
    return JSONResponse(content)


def _outbox_failed_permanent(error_text: str | None, error_code: int | None) -> JSONResponse:
    return JSONResponse(
        status_code=502,
        content={
            "detail":     f"Telegram error: {error_text or 'Unknown Telegram error'}",
            "status":     "failed_permanent",
            "error_code": error_code,
        },
    )


def _outbox_queued(outbox_id: int, status: str) -> JSONResponse:
    return JSONResponse(
        status_code=202,
        content={"ok": True, "queued": True, "outbox_id": outbox_id, "status": status},
    )


def _outbox_unavailable() -> JSONResponse:
    # The key may already be sent: answering without a Telegram call is the only way not to
    # duplicate it. The caller repeats the request with the same key.
    return JSONResponse(
        status_code=503,
        content={"detail": "Outbox storage unavailable, retry with the same idempotency_key",
                 "status": "outbox_unavailable"},
    )


def _outbox_key_conflict() -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"detail": "idempotency_key is already used for another message",
                 "status": "key_conflict"},
    )


# A stored row must belong to the same message as the request that repeats its key.
_OUTBOX_KEY_OWNER_FIELDS = ("tenant_id", "bot_id", "action", "recipient_id")


def _outbox_key_owner_mismatch(row, payload: DispatchRequest, bot_id: str) -> list[str]:
    expected = {
        "tenant_id": payload.tenant_id,
        "bot_id": bot_id,
        "action": payload.action,
        "recipient_id": payload.recipient_id,
    }
    return [name for name in _OUTBOX_KEY_OWNER_FIELDS if row[name] != expected[name]]


async def _dispatch_via_outbox(payload: DispatchRequest) -> JSONResponse | None:
    """Idempotent send: one telegram_outbox row per key, at most one Telegram call at a time.

    Returns None only when the request cannot use the outbox at all (malformed token,
    non-numeric recipient, no pool or token store) — the caller then sends the legacy way.
    A DB error answers 503 without calling Telegram: the key may already be sent.
    Rows left pending are resent by the outbox worker (_outbox_worker_attempt).
    """
    token = payload.bot_token or ""
    bot_id = _bot_id_from_token(token)
    if not _BOT_TOKEN_RE.fullmatch(token):
        # Never store anything that may be the secret part of a malformed token.
        logger.warning("outbox skipped: bot token is malformed")
        return None
    try:
        body = _send_message_body(payload)
    except ValueError:
        return None  # e.g. non-numeric recipient_id: the legacy path answers 502 as before
    try:
        # The token is replaced only after Telegram accepts it (_outbox_attempt).
        if not await db.store_bot_token_if_absent(bot_id, token):
            return None
        row, created = await db.outbox_insert_or_get(
            idempotency_key=payload.idempotency_key,
            tenant_id=payload.tenant_id,
            bot_id=bot_id,
            action=payload.action,
            recipient_id=payload.recipient_id,
            payload=payload.model_dump(exclude={"bot_token"}),
            lease_seconds=OUTBOX_LEASE_SECONDS,
            bot_token_hash=_bot_token_hash(token),
        )
    except Exception as exc:
        logger.error("outbox storage failed, 503 without Telegram call: %s", type(exc).__name__)
        await _log_outbox_response(payload, status_code=503, error_text="outbox storage unavailable")
        return _outbox_unavailable()
    if row is None:
        return None
    outbox_id = row["id"]
    lease_until = row["lease_until"]

    if not created:
        mismatch = _outbox_key_owner_mismatch(row, payload, bot_id)
        if mismatch:
            logger.warning(
                "outbox id=%s: idempotency_key reused with other %s, 409",
                outbox_id, ",".join(mismatch),
            )
            await _log_outbox_response(payload, status_code=409, error_text="idempotency_key conflict")
            return _outbox_key_conflict()
        status = row["status"]
        if status == "sent":
            await _log_outbox_response(payload, status_code=200, message_id=row["message_id"])
            return _outbox_ok(payload, outbox_id, row["message_id"], duplicate=True)
        if status == "failed_permanent":
            await _log_outbox_response(payload, status_code=502, error_text=row["last_error"])
            return _outbox_failed_permanent(row["last_error"], row["last_error_code"])
        try:
            leased = await db.outbox_try_lease(outbox_id, OUTBOX_LEASE_SECONDS)
        except Exception as exc:
            logger.error("outbox id=%s lease failed: %s", outbox_id, type(exc).__name__)
            leased = None
        if leased is None:
            await _log_outbox_response(payload, status_code=202)
            return _outbox_queued(outbox_id, status)
        lease_until = leased["lease_until"]

    # The attempt is shielded: on budget timeout the HTTP call goes on and the task
    # updates the row itself; _background_tasks keeps it from being garbage-collected.
    task = asyncio.create_task(_outbox_attempt(payload, outbox_id, body, lease_until))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    try:
        result, updated = await asyncio.wait_for(asyncio.shield(task), SYNC_BUDGET_SECONDS)
    except asyncio.TimeoutError:
        logger.warning("outbox id=%s: no answer within %ss, queued", outbox_id, SYNC_BUDGET_SECONDS)
        await _log_outbox_response(payload, status_code=202)
        return _outbox_queued(outbox_id, "sending")
    except Exception as exc:  # pragma: no cover — _outbox_attempt does not raise
        logger.error("outbox id=%s attempt crashed: %s", outbox_id, type(exc).__name__)
        await _log_outbox_response(payload, status_code=202)
        return _outbox_queued(outbox_id, "sending")

    error = _outbox_error_text(result, token)
    if result.ok:
        await _log_outbox_response(
            payload, status_code=200, message_id=result.message_id, tg_response=result.data or None,
        )
        return _outbox_ok(payload, outbox_id, result.message_id, duplicate=False)
    if result.outcome == "permanent":
        await _log_outbox_response(payload, status_code=502, error_text=error, tg_response=result.data or None)
        return _outbox_failed_permanent(error, result.error_code)
    await _log_outbox_response(payload, status_code=202, error_text=error, tg_response=result.data or None)
    return _outbox_queued(outbox_id, updated["status"] if updated is not None else "pending")


# ── Outbox worker: attempts for rows claimed by outbox_worker.run_tick ────────

# A claimed row's Telegram call starts at least this long before the deadline would carry it
# past the lease: claim + token lookup + call + row update all fit into OUTBOX_LEASE_SECONDS.
OUTBOX_LEASE_MARGIN_SECONDS = 2
# No token stored for the bot yet: look again in a minute.
_OUTBOX_NO_TOKEN_RETRY_SECONDS = 60
_OUTBOX_WORKER_ENDPOINT = "outbox_worker"

# The invariant the worker relies on: while the first attempt of /send may still reach
# Telegram, its row keeps a live lease and the worker cannot claim it.
assert OUTBOX_ATTEMPT_DEADLINE_SECONDS + OUTBOX_LEASE_MARGIN_SECONDS < OUTBOX_LEASE_SECONDS


def _outbox_worker_start_window() -> float:
    """Seconds after the claim during which a worker attempt may still call Telegram."""
    return OUTBOX_LEASE_SECONDS - OUTBOX_ATTEMPT_DEADLINE_SECONDS - OUTBOX_LEASE_MARGIN_SECONDS


def _outbox_worker_stall_after() -> float:
    # One group of claimed rows may wait for Telegram up to the attempt deadline.
    return 3 * outbox_worker.POLL_SECONDS + OUTBOX_ATTEMPT_DEADLINE_SECONDS


async def _outbox_worker_claim(limit: int) -> list:
    return await db.outbox_claim_due(limit, OUTBOX_LEASE_SECONDS)


def _outbox_row_payload(row) -> Any:
    """Stored payload as a dict without bot_token (never stored, dropped just in case);
    None when it cannot be read."""
    payload = row["payload"]
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return None
    if isinstance(payload, dict):
        payload = {k: v for k, v in payload.items() if k != "bot_token"}
    return payload


async def _log_outbox_worker(
    row,
    payload: Any,
    *,
    status_code: int,
    message_id: int | None = None,
    error_text: str | None = None,
    tg_response: dict | None = None,
) -> None:
    """gateway_logs row of one worker attempt: 200 sent, 502 Telegram refused, 0 no answer
    or no call (no token, bad payload)."""
    await db.log_event(
        direction="out",
        endpoint=_OUTBOX_WORKER_ENDPOINT,
        action=row["action"],
        tenant_id=row["tenant_id"],
        recipient_id=row["recipient_id"],
        message_id=message_id,
        ok=status_code == 200,
        status_code=status_code,
        error_text=error_text,
        payload=payload if isinstance(payload, dict) else None,
        tg_response=tg_response,
    )


async def _outbox_worker_fail(row, code: int | None, error: str | None, outcome: str, retry_in: float) -> None:
    """Failed attempt that may be repeated: back to pending after retry_in, or failed_permanent
    when outbox_worker.gives_up says so (age of the row, or too many ambiguous failures). Only the
    lease holder moves the row. Never raises."""
    outbox_id = row["id"]
    attempts_done = row["attempts"] + 1
    try:
        ambiguous_done = row["ambiguous_attempts"] + (1 if outcome == "ambiguous" else 0)
        if outbox_worker.gives_up(row["created_at"], outcome=outcome, ambiguous_attempts=ambiguous_done):
            last_error = f"{outcome}: {error}" if error else outcome
            updated = await db.outbox_mark_failed_permanent(
                outbox_id, code, last_error, lease_until=row["lease_until"],
            )
            if updated is not None:
                logger.error(
                    "OUTBOX_GAVE_UP outbox_id=%s idempotency_key=%s attempts=%s ambiguous_attempts=%s "
                    "age_seconds=%d outcome=%s last_error_code=%s",
                    outbox_id, row["idempotency_key"], attempts_done, ambiguous_done,
                    outbox_worker.row_age_seconds(row["created_at"]), outcome, code,
                )
        else:
            next_at = datetime.now(timezone.utc) + timedelta(seconds=retry_in)
            updated = await db.outbox_mark_retry(
                outbox_id, next_at, code, error, outcome, lease_until=row["lease_until"],
            )
        if updated is None:
            logger.warning("outbox worker id=%s: lease lost, row left to its current owner", outbox_id)
    except Exception as exc:
        logger.error("outbox worker id=%s outcome=%s: row update failed: %s", outbox_id, outcome, type(exc).__name__)


async def _outbox_worker_attempt(row, start_by: float) -> None:
    """One worker attempt for a row it has just claimed (status sending, its lease).

    The token comes from the token store by bot_id and is used only if its hash matches the
    row's bot_token_hash; Telegram is called the same way as by the first attempt of /send
    (_outbox_tg_call, same classification). Never raises."""
    outbox_id = row["id"]
    stored = _outbox_row_payload(row)
    try:
        token = await db.get_bot_token(row["bot_id"])
    except Exception as exc:
        # The row keeps its lease and is claimed again after it.
        logger.error("outbox worker id=%s: token lookup failed: %s", outbox_id, type(exc).__name__)
        return
    if not token:
        await _outbox_worker_fail(row, None, None, "no_token", _OUTBOX_NO_TOKEN_RETRY_SECONDS)
        await _log_outbox_worker(row, stored, status_code=0, error_text="no_token")
        return
    row_hash = row["bot_token_hash"] or ""
    if not hmac.compare_digest(row_hash, _bot_token_hash(token)):
        # The caller of /send did not know the stored token: either a garbage secret with a real
        # bot id, or a rotated token the store has not taken yet (it does after Telegram accepts
        # it). Telegram is not called; the row waits for the store for up to
        # outbox_worker.NO_TELEGRAM_MAX_AGE_SECONDS.
        delay = outbox_worker.backoff_seconds(row["attempts"] + 1)
        await _outbox_worker_fail(row, None, None, "token_mismatch", delay)
        await _log_outbox_worker(row, stored, status_code=0, error_text="token_mismatch")
        return
    try:
        if not isinstance(stored, dict):
            raise TypeError("payload is not an object")
        payload = DispatchRequest(**stored, bot_token=token)
        if payload.action not in SEND_ACTIONS:
            raise ValueError("not a send action")
        body = _send_message_body(payload)
    except (TypeError, ValueError) as exc:
        logger.error("outbox worker id=%s: bad payload (%s), failed_permanent", outbox_id, type(exc).__name__)
        try:
            await db.outbox_mark_failed_permanent(outbox_id, None, "bad_payload", lease_until=row["lease_until"])
        except Exception as db_exc:
            logger.error("outbox worker id=%s: row update failed: %s", outbox_id, type(db_exc).__name__)
        await _log_outbox_worker(row, stored, status_code=0, error_text="bad_payload")
        return
    if asyncio.get_running_loop().time() > start_by:
        # A call started now could outlive the lease; the row is claimed again after it.
        logger.warning("outbox worker id=%s: too late to call Telegram within the lease, skipped", outbox_id)
        return

    result = await _outbox_tg_call(token, body)
    error = _outbox_error_text(result, token)
    if result.ok:
        await _outbox_mark_sent(payload, outbox_id, result.message_id)
    elif result.outcome == "permanent":
        try:
            updated = await db.outbox_mark_failed_permanent(
                outbox_id, result.error_code, error, lease_until=row["lease_until"],
            )
            if updated is None:
                logger.warning("outbox worker id=%s: lease lost, row left to its current owner", outbox_id)
        except Exception as exc:
            logger.error("outbox worker id=%s: row update failed: %s", outbox_id, type(exc).__name__)
    else:
        delay = outbox_worker.backoff_seconds(
            row["attempts"] + 1, result.retry_after, ambiguous=result.outcome == "ambiguous",
        )
        await _outbox_worker_fail(row, result.error_code, error, result.outcome, delay)
    if not result.ok:
        logger.error(
            "Telegram %s via outbox worker id=%s failed outcome=%s retry_after=%s: %s",
            row["action"], outbox_id, result.outcome, result.retry_after, error,
        )

    if result.ok:
        status_code = 200
    elif result.error_code is not None:
        status_code = 502
    else:
        status_code = 0
    await _log_outbox_worker(
        row, stored, status_code=status_code, message_id=result.message_id,
        error_text=error, tg_response=result.data or None,
    )
    _schedule(_forward_event_log({
        "direction":    "outgoing",
        "event_type":   payload.action,
        "recipient_id": payload.recipient_id,
        "tenant_id":    payload.tenant_id,
        "payload":      payload.model_dump(exclude={"bot_token"}),
        "tg_response":  result.data or None,
    }))


async def _outbox_worker_tick() -> int:
    """One tick of the worker (the loop calls the same thing every poll)."""
    return await outbox_worker.run_tick(
        _outbox_worker_claim, _outbox_worker_attempt,
        batch=outbox_worker.BATCH, start_window=_outbox_worker_start_window(),
    )


def _start_outbox_worker() -> asyncio.Task | None:
    if not outbox_worker.WORKER_ENABLED:
        logger.info("Outbox worker disabled by TG_GATEWAY_OUTBOX_WORKER_ENABLED")
        outbox_worker.state.disable()
        return None
    if not db.outbox_enabled():
        logger.info("Outbox worker not started: outbox disabled")
        outbox_worker.state.disable()
        return None
    return outbox_worker.start(
        _outbox_worker_claim, _outbox_worker_attempt, start_window=_outbox_worker_start_window(),
    )


# ── POST /v1/messaging/send ───────────────────────────────────────────────────

@app.post("/v1/messaging/send")
async def dispatch(payload: DispatchRequest) -> JSONResponse:
    action = payload.action
    logger.info(
        "dispatch tenant=%s action=%s recipient=%s approval_id=%s request_id=%s",
        payload.tenant_id, action, payload.recipient_id,
        payload.approval_id, payload.request_id,
    )

    if payload.idempotency_key and action in SEND_ACTIONS and db.outbox_enabled():
        response = await _dispatch_via_outbox(payload)
        if response is not None:
            return response
        # The request cannot use the outbox (malformed token, non-numeric recipient,
        # no pool or token store): send the legacy way below. DB errors answer 503 above.

    tg_data: dict[str, Any] = {}
    ok = False
    message_id: int | None = None
    error_text: str | None = None

    try:
        if action in SEND_ACTIONS:
            body: dict = {
                "chat_id":    payload.tg_recipient(),
                "text":       payload.text,
                "parse_mode": payload.tg_parse_mode(),
            }
            if action == "send_interactive":
                markup = _markup(payload.tg_keyboard())
                if markup:
                    body["reply_markup"] = markup
            if payload.reply_to_message_id:
                body["reply_parameters"] = {
                    "message_id": payload.reply_to_message_id,
                    "allow_sending_without_reply": True,
                }
            tg_data = await _tg_post(payload.bot_token, "sendMessage", body)

        elif action in EDIT_ACTIONS:
            if not payload.message_id:
                raise HTTPException(status_code=400, detail="message_id required for edit actions")
            body = {
                "chat_id":    payload.tg_recipient(),
                "message_id": payload.message_id,
                "text":       payload.text,
                "parse_mode": payload.tg_parse_mode(),
            }
            markup = _markup(payload.tg_keyboard())
            if markup:
                body["reply_markup"] = markup
            tg_data = await _tg_post(payload.bot_token, "editMessageText", body)
            # "message is not modified" is not an error
            if not tg_data.get("ok") and "not modified" in str(tg_data.get("description", "")).lower():
                tg_data = {"ok": True, "result": {"message_id": payload.message_id}}

        elif action == "delete":
            if not payload.message_id:
                raise HTTPException(status_code=400, detail="message_id required for delete")
            tg_data = await _tg_post(payload.bot_token, "deleteMessage", {
                "chat_id":    payload.tg_recipient(),
                "message_id": payload.message_id,
            })

        elif action in CHAT_ACTIONS:
            tg_data = await _tg_post(payload.bot_token, "sendChatAction", {
                "chat_id": payload.tg_recipient(),
                "action":  "typing",
            })

        if tg_data.get("ok"):
            ok = True
            result = tg_data.get("result", {})
            if action in CHAT_ACTIONS:
                message_id = None
            else:
                message_id = result.get("message_id") if isinstance(result, dict) else payload.message_id
        else:
            error_text = tg_data.get("description", "Unknown Telegram error")
            classified = classify_tg_response(0, tg_data)
            logger.error(
                "Telegram %s failed outcome=%s retry_after=%s: %s",
                action, classified.outcome, classified.retry_after, error_text,
            )

    except HTTPException:
        raise
    except Exception as exc:
        error_text = str(exc)
        logger.error(
            "dispatch error action=%s outcome=%s: %s",
            action, classify_exception(exc, payload.bot_token).outcome, exc,
        )
    finally:
        await db.log_event(
            direction="out",
            endpoint="/v1/messaging/send",
            action=action,
            tenant_id=payload.tenant_id,
            recipient_id=payload.recipient_id,
            message_id=message_id or payload.message_id,
            ok=ok,
            status_code=200 if ok else 502,
            error_text=error_text,
            payload=payload.model_dump(exclude={"bot_token"}),  # never log credentials
            tg_response=tg_data or None,
        )

    _schedule(_forward_event_log({
        "direction":    "outgoing",
        "event_type":   action,
        "recipient_id": payload.recipient_id,
        "tenant_id":    payload.tenant_id,
        "payload":      payload.model_dump(exclude={"bot_token"}),
        "tg_response":  tg_data or None,
    }))

    if not ok:
        raise HTTPException(status_code=502, detail=f"Telegram error: {error_text}")

    return JSONResponse({
        "ok":           True,
        "tenant":       payload.tenant_id,
        "recipient_id": payload.recipient_id,
        "message_id":   message_id,
    })


def _bot_id_from_token(bot_token: str) -> str:
    """Public bot id only — never forward the secret part of the token."""
    return (bot_token or "").split(":", 1)[0].strip()


# Slash commands the gateway forwards to the backend (balances foundation).
_FORWARD_COMMANDS = frozenset({"bank_ostatki", "cash_ostatki", "card_ostatki"})


def _extract_forwardable_command(update: dict) -> dict[str, Any] | None:
    """Return command metadata if the update is a known slash command message."""
    msg = update.get("message")
    if not isinstance(msg, dict):
        return None
    text = (msg.get("text") or "").strip()
    if not text.startswith("/"):
        return None
    first = text.split(maxsplit=1)[0]
    command = first[1:].split("@", 1)[0].strip().lower()
    if command not in _FORWARD_COMMANDS:
        return None
    chat = msg.get("chat") or {}
    sender = msg.get("from") or {}
    chat_id = chat.get("id")
    user_id = sender.get("id")
    if chat_id is None or user_id is None:
        return None
    return {
        "command": command,
        "user_id": str(user_id),
        "recipient_id": str(chat_id),
        "message_id": msg.get("message_id"),
    }


# Bot username cache (getMe) keyed by public bot id. Failures are not cached.
_bot_username_cache: dict[str, str] = {}


async def _bot_username(bot_token: str) -> str:
    """Return the bot's @username (without @), cached per bot id. "" on failure."""
    bot_id = _bot_id_from_token(bot_token)
    cached = _bot_username_cache.get(bot_id)
    if cached:
        return cached
    try:
        data = await _tg_post(bot_token, "getMe", {})
    except Exception as exc:
        logger.warning("getMe failed bot_id=%s: %s", bot_id, exc)
        return ""
    result = data.get("result") if isinstance(data, dict) else None
    username = (result.get("username") or "") if isinstance(result, dict) else ""
    if not data.get("ok") or not username:
        logger.warning("getMe returned no username bot_id=%s", bot_id)
        return ""
    _bot_username_cache[bot_id] = username
    return username


def _entity_text(text: str, entity: dict) -> str:
    """Slice entity text; Telegram offsets/lengths are in UTF-16 code units."""
    raw = text.encode("utf-16-le")
    start = int(entity.get("offset", 0)) * 2
    end = start + int(entity.get("length", 0)) * 2
    return raw[start:end].decode("utf-16-le", errors="ignore")


def _message_mentions_bot(msg: dict, bot_id: str, bot_username: str) -> bool:
    """True if the message has a @mention of the bot or a text_mention of the bot user."""
    for text_key, ent_key in (("text", "entities"), ("caption", "caption_entities")):
        text = msg.get(text_key) or ""
        for ent in msg.get(ent_key) or []:
            if not isinstance(ent, dict):
                continue
            if ent.get("type") == "mention" and bot_username:
                if _entity_text(text, ent).lower() == f"@{bot_username}".lower():
                    return True
            elif ent.get("type") == "text_mention":
                if str((ent.get("user") or {}).get("id", "")) == str(bot_id):
                    return True
    return False


def _has_mention_entity(update: dict) -> bool:
    msg = update.get("message")
    if not isinstance(msg, dict):
        return False
    return any(
        isinstance(e, dict) and e.get("type") == "mention"
        for key in ("entities", "caption_entities")
        for e in (msg.get(key) or [])
    )


def _extract_forwardable_message(update: dict, bot_id: str, bot_username: str) -> dict | None:
    """Build the event=message payload for messages addressed to the bot, else None.

    Private chats: every non-command text/caption message. Groups: only @mentions of
    the bot and replies. Everything else (and edited_message etc.) is dropped.
    """
    msg = update.get("message")
    if not isinstance(msg, dict):
        return None
    text = (msg.get("text") or msg.get("caption") or "").strip()
    if not text or text.startswith("/"):
        return None
    chat = msg.get("chat") or {}
    sender = msg.get("from") or {}
    chat_type = chat.get("type")
    if chat.get("id") is None or sender.get("id") is None or chat_type not in ("private", "group", "supergroup"):
        return None

    mentions_bot = _message_mentions_bot(msg, bot_id, bot_username)
    reply = msg.get("reply_to_message")
    is_reply = isinstance(reply, dict)
    if chat_type != "private" and not (mentions_bot or is_reply):
        return None

    reply = reply if is_reply else {}
    reply_from = reply.get("from") or {}
    sender_name = " ".join(
        part for part in (sender.get("first_name"), sender.get("last_name")) if part
    ).strip()
    return {
        "event": "message",
        "payload": text,
        "user_id": str(sender["id"]),
        "recipient_id": str(chat["id"]),
        "message_id": msg.get("message_id"),
        "platform": "telegram",
        "bot_id": bot_id,
        "chat_type": chat_type,
        "sender_name": sender_name,
        "mentions_bot": mentions_bot,
        "reply_to_message_id": reply.get("message_id") if is_reply else None,
        "reply_to_text": (reply.get("text") or reply.get("caption") or "") if is_reply else "",
        "reply_to_from_id": str(reply_from["id"]) if reply_from.get("id") is not None else "",
        "reply_to_is_bot": is_reply and str(reply_from.get("id", "")) == str(bot_id),
    }


def _extract_owner_delete(update: dict, bot_id: str) -> dict | None:
    """Return delete target if an owner replied exactly "-" to a message of this bot.

    Reads only update["message"]: edited_message, channel_post etc. never trigger
    a delete. All ids are compared as strings. Empty owner list or bot id → None.
    """
    if not OWNER_TELEGRAM_IDS or not bot_id:
        return None
    msg = update.get("message")
    if not isinstance(msg, dict):
        return None
    if not isinstance(msg.get("text"), str) or msg["text"].strip() != "-":
        return None
    sender = msg.get("from") or {}
    if sender.get("id") is None or str(sender["id"]) not in OWNER_TELEGRAM_IDS:
        return None
    reply = msg.get("reply_to_message")
    if not isinstance(reply, dict):
        return None
    reply_from = reply.get("from") or {}
    if reply_from.get("id") is None or str(reply_from["id"]) != str(bot_id):
        return None
    chat = msg.get("chat") or {}
    if chat.get("id") is None or msg.get("message_id") is None or reply.get("message_id") is None:
        return None
    return {
        "chat_id": chat["id"],
        "chat_type": chat.get("type"),
        "minus_message_id": msg["message_id"],
        "bot_message_id": reply["message_id"],
        "actor_user_id": str(sender["id"]),
    }


async def _owner_delete_one(bot_token: str, chat_id: Any, message_id: Any, what: str) -> tuple[bool, str | None]:
    """deleteMessage best effort. Returns (ok, error). Never raises, never logs the token."""
    try:
        data = await _tg_post(bot_token, "deleteMessage", {"chat_id": chat_id, "message_id": message_id})
    except Exception as exc:  # noqa: BLE001 — the httpx URL carries the token, log the type only
        logger.error("owner_delete %s failed chat_id=%s message_id=%s: %s",
                     what, chat_id, message_id, type(exc).__name__)
        return False, type(exc).__name__
    if isinstance(data, dict) and data.get("ok"):
        return True, None
    description = str((data if isinstance(data, dict) else {}).get("description") or "Unknown Telegram error")
    logger.warning("owner_delete %s failed chat_id=%s message_id=%s: %s",
                   what, chat_id, message_id, description)
    return False, description


async def _handle_owner_delete(bot_token: str, target: dict) -> None:
    """Delete the bot's message, then the owner's "-" (always attempted); log ids only."""
    chat_id = target["chat_id"]
    bot_ok, bot_error = await _owner_delete_one(bot_token, chat_id, target["bot_message_id"], "bot_message")
    minus_ok, minus_error = await _owner_delete_one(bot_token, chat_id, target["minus_message_id"], "minus_message")
    await db.log_event(
        direction="in", endpoint="/v1/messaging/webhook",
        action="owner_delete", recipient_id=str(chat_id),
        message_id=target["bot_message_id"],
        ok=bot_ok, status_code=200, error_text=bot_error,
        payload={
            "chat_id": chat_id,
            "chat_type": target.get("chat_type"),
            "actor_user_id": target.get("actor_user_id"),
            "bot_message_id": target["bot_message_id"],
            "minus_message_id": target["minus_message_id"],
            "bot_message_deleted": bot_ok,
            "minus_message_deleted": minus_ok,
            "minus_message_error": minus_error,
        },
    )


def _is_unaddressed_group_message(forward: dict) -> bool:
    """Group reply forwarded only so the backend can keep it inside a known chain (not addressed to the bot)."""
    return (
        forward.get("event") == "message"
        and forward.get("chat_type") in ("group", "supergroup")
        and not forward.get("mentions_bot")
        and not forward.get("reply_to_is_bot")
    )


def _without_message_text(forward: dict) -> dict:
    """Copy of a message event without the message text and the quoted reply text."""
    return {k: v for k, v in forward.items() if k not in ("payload", "reply_to_text")}


async def _forward_backend_event(forward: dict) -> tuple[bool, int, str | None]:
    """POST a platform-neutral event to BACKEND_WEBHOOK_URL. Returns (ok, status, error)."""
    if not BACKEND_URL:
        logger.warning("BACKEND_WEBHOOK_URL not configured — event not forwarded event=%s", forward.get("event"))
        return True, 0, None
    try:
        headers = {"Host": BACKEND_WEBHOOK_HTTP_HOST} if BACKEND_WEBHOOK_HTTP_HOST else None
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(BACKEND_URL, json=forward, headers=headers)
        if resp.status_code >= 400:
            error_text = resp.text[:500]
            logger.error("backend forward %s: %s", resp.status_code, error_text)
            return False, resp.status_code, error_text
        logger.info(
            "event forwarded: event=%s recipient=%s payload=%s",
            forward.get("event"),
            forward.get("recipient_id"),
            # user message text must not be logged
            "<hidden>" if forward.get("event") == "message" else forward.get("payload"),
        )
        return True, resp.status_code, None
    except Exception as exc:
        logger.error("backend forward failed: %s", exc)
        return False, 0, str(exc)


# ── POST /v1/messaging/webhook/{bot_token} ────────────────────────────────────

@app.post("/v1/messaging/webhook/{bot_token}")
async def messaging_webhook(
    request: Request,
    bot_token: str = Path(...),
) -> dict:
    # IMPORTANT:
    # This dynamic route can shadow static POST routes like /webhook/set and /webhook/delete
    # depending on router resolution order. Handle those sentinels explicitly so admin
    # endpoints continue to work even if this route is matched first.
    if bot_token == "set":
        payload = await request.json()
        try:
            parsed = WebhookSetRequest.model_validate(payload)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=422, detail=f"Invalid set payload: {exc}") from exc
        return await set_telegram_webhook(parsed)
    if bot_token == "delete":
        payload = await request.json()
        try:
            parsed = WebhookDeleteRequest.model_validate(payload)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=422, detail=f"Invalid delete payload: {exc}") from exc
        return await delete_telegram_webhook(parsed)

    update: dict = await request.json()
    # Never log the bot_token — it is a secret even though it's in the URL
    logger.info("webhook update_id=%s", update.get("update_id"))

    cb = update.get("callback_query")
    if not cb:
        # Filter 0 — owner delete: must run before discovery logging and any forward,
        # so neither the "-" nor the quoted bot message text leaves the gateway.
        owner_target = _extract_owner_delete(update, _bot_id_from_token(bot_token))
        if owner_target:
            await _handle_owner_delete(bot_token, owner_target)
            logger.info(
                "owner_delete chat_id=%s actor_user_id=%s bot_message_id=%s minus_message_id=%s",
                owner_target["chat_id"], owner_target["actor_user_id"],
                owner_target["bot_message_id"], owner_target["minus_message_id"],
            )
            return {"ok": True}

        info = _extract_chat_info(update)
        command_info = _extract_forwardable_command(update)

        message_forward: dict | None = None
        if not command_info:
            bot_id = _bot_id_from_token(bot_token)
            username = await _bot_username(bot_token) if _has_mention_entity(update) else ""
            message_forward = _extract_forwardable_message(update, bot_id, username)

        # Privacy: text of unrelated group chatter must never reach logs or storage.
        hide_text = bool(
            info
            and not command_info
            and not message_forward
            and info.get("chat_type") in ("group", "supergroup")
        )
        if info and info.get("chat_id") is not None:
            logger.info(
                "discovery kind=%s chat_id=%s chat_type=%s chat_title=%r from_id=%s from_username=%s status=%s text=%r",
                info["update_kind"],
                info["chat_id"],
                info.get("chat_type"),
                info.get("chat_title"),
                info.get("from_id"),
                info.get("from_username"),
                info.get("new_member_status"),
                # Message text is never logged: dropped group chatter and forwarded user messages alike.
                None if (hide_text or message_forward) else info.get("text"),
            )

        if command_info:
            forward = {
                "event": "command",
                "payload": command_info["command"],
                "user_id": command_info["user_id"],
                "recipient_id": command_info["recipient_id"],
                "message_id": command_info["message_id"],
                "platform": "telegram",
                "bot_id": _bot_id_from_token(bot_token),
            }
            ok, fwd_status, error_text = await _forward_backend_event(forward)
            await db.log_event(
                direction="in", endpoint="/v1/messaging/webhook",
                action="command", recipient_id=command_info["recipient_id"],
                message_id=command_info["message_id"],
                ok=ok, status_code=fwd_status, error_text=error_text,
                payload=update, tg_response=forward,
            )
            _schedule(_forward_event_log({
                "direction": "incoming",
                "event_type": "command",
                "update_id": update.get("update_id"),
                "payload": {k: v for k, v in forward.items() if k != "bot_id"},
            }))
            return {"ok": True}

        if message_forward:
            # The backend webhook always gets the text (it stores it only inside a known chain).
            ok, fwd_status, error_text = await _forward_backend_event(message_forward)
            # Privacy: a group reply not addressed to the bot may be chatter outside any chain,
            # so its text never reaches gateway_logs or the backend event log.
            unaddressed = _is_unaddressed_group_message(message_forward)
            logged_forward = _without_message_text(message_forward) if unaddressed else message_forward
            await db.log_event(
                direction="in", endpoint="/v1/messaging/webhook",
                action="message", recipient_id=message_forward["recipient_id"],
                message_id=message_forward["message_id"],
                ok=ok, status_code=fwd_status, error_text=error_text,
                payload=None if unaddressed else update, tg_response=logged_forward,
            )
            _schedule(_forward_event_log({
                "direction": "incoming",
                "event_type": "message",
                "update_id": update.get("update_id"),
                "payload": {k: v for k, v in logged_forward.items() if k != "bot_id"},
            }))
            return {"ok": True}

        if hide_text:
            # Dropped group chatter: record only that an update arrived, never its content.
            await db.log_event(
                direction="in", endpoint="/v1/messaging/webhook",
                action=info["update_kind"],
                recipient_id=(str(info["chat_id"]) if info.get("chat_id") is not None else None),
                ok=True, status_code=200,
            )
            _schedule(_forward_event_log({
                "direction":  "incoming",
                "event_type": _detect_update_type(update),
                "update_id":  update.get("update_id"),
            }))
            return {"ok": True}

        await db.log_event(
            direction="in", endpoint="/v1/messaging/webhook",
            action=(info["update_kind"] if info else "non_interactive"),
            recipient_id=(str(info["chat_id"]) if info and info.get("chat_id") is not None else None),
            ok=True, status_code=200, payload=update,
        )
        _schedule(_forward_event_log({
            "direction":  "incoming",
            "event_type": _detect_update_type(update),
            "update_id":  update.get("update_id"),
            "payload":    update,
        }))
        return {"ok": True}

    msg          = cb.get("message", {})
    recipient_id = str(msg.get("chat", {}).get("id", ""))
    message_id   = msg.get("message_id")
    cb_value     = cb.get("data", "")
    user_id      = str(cb.get("from", {}).get("id", ""))

    # 10-second cooldown — deduplicate rapid identical button presses
    if recipient_id and not await db.is_cooldown_ok(recipient_id, cb_value):
        logger.info("cooldown blocked recipient=%s value=%s", recipient_id, cb_value)
        await db.log_event(
            direction="in", endpoint="/v1/messaging/webhook",
            action="cooldown_blocked", recipient_id=recipient_id, message_id=message_id,
            ok=False, status_code=429, error_text="cooldown", payload=update,
        )
        return {"ok": True}  # always 200 to Telegram

    # Platform-neutral interaction event
    forward: dict = {
        "event":        "interaction",
        "payload":      cb_value,
        "user_id":      user_id,
        "recipient_id": recipient_id,
        "message_id":   message_id,
        "platform":     "telegram",
    }

    ok, fwd_status, error_text = await _forward_backend_event(forward)

    await db.log_event(
        direction="in", endpoint="/v1/messaging/webhook",
        action="interaction", recipient_id=recipient_id, message_id=message_id,
        ok=ok, status_code=fwd_status, error_text=error_text,
        payload=update, tg_response=forward,
    )
    _schedule(_forward_event_log({
        "direction":  "incoming",
        "event_type": "callback_query",
        "update_id":  update.get("update_id"),
        "payload":    update,
    }))

    return {"ok": True}


# ── Telegram webhook management ────────────────────────────────────────────────

@app.post("/v1/messaging/webhook/set")
async def set_telegram_webhook(payload: WebhookSetRequest) -> JSONResponse:
    webhook_url = (payload.webhook_url or "").strip()
    token_mask = _mask_bot_token(payload.bot_token)
    url_source = "request"
    if not webhook_url:
        if not PUBLIC_WEBHOOK_BASE_URL:
            raise HTTPException(status_code=400, detail="webhook_url is required when PUBLIC_WEBHOOK_BASE_URL is not configured")
        webhook_url = f"{PUBLIC_WEBHOOK_BASE_URL}/v1/messaging/webhook/{payload.bot_token}"
        url_source = "public_base"

    logger.info("webhook set requested token=%s source=%s url=%s", token_mask, url_source, webhook_url)

    status_code, tg_data = await _telegram_api(
        payload.bot_token,
        "setWebhook",
        {"url": webhook_url, "allowed_updates": payload.allowed_updates or _ALL_ALLOWED_UPDATES},
    )
    logger.info(
        "webhook set result token=%s ok=%s status=%s description=%s",
        token_mask,
        bool(tg_data.get("ok")),
        status_code,
        tg_data.get("description"),
    )
    return JSONResponse(
        status_code=200 if tg_data.get("ok") else 502,
        content={
            "ok": bool(tg_data.get("ok")),
            "webhook_url": webhook_url,
            "telegram_status": status_code,
            "telegram": tg_data,
        },
    )


@app.get("/v1/messaging/webhook/info/{bot_token}")
async def get_telegram_webhook_info(bot_token: str) -> JSONResponse:
    token_mask = _mask_bot_token(bot_token)
    status_code, tg_data = await _telegram_api(bot_token, "getWebhookInfo", {})
    result = tg_data.get("result") if isinstance(tg_data, dict) else {}
    webhook_url = result.get("url", "") if isinstance(result, dict) else ""
    logger.info(
        "webhook info token=%s ok=%s status=%s connected=%s url=%s pending=%s last_error=%s",
        token_mask,
        bool(tg_data.get("ok")),
        status_code,
        bool(webhook_url),
        webhook_url,
        int(result.get("pending_update_count", 0)) if isinstance(result, dict) else 0,
        result.get("last_error_message") if isinstance(result, dict) else None,
    )
    return JSONResponse(
        status_code=200 if tg_data.get("ok") else 502,
        content={
            "ok": bool(tg_data.get("ok")),
            "connected": bool(webhook_url),
            "url": webhook_url,
            "pending_update_count": int(result.get("pending_update_count", 0)) if isinstance(result, dict) else 0,
            "last_error_date": result.get("last_error_date") if isinstance(result, dict) else None,
            "last_error_message": result.get("last_error_message") if isinstance(result, dict) else None,
            "telegram_status": status_code,
            "telegram": tg_data,
        },
    )


@app.post("/v1/messaging/webhook/delete")
async def delete_telegram_webhook(payload: WebhookDeleteRequest) -> JSONResponse:
    token_mask = _mask_bot_token(payload.bot_token)
    logger.info(
        "webhook delete requested token=%s drop_pending_updates=%s",
        token_mask,
        payload.drop_pending_updates,
    )
    status_code, tg_data = await _telegram_api(
        payload.bot_token,
        "deleteWebhook",
        {"drop_pending_updates": payload.drop_pending_updates},
    )
    logger.info(
        "webhook delete result token=%s ok=%s status=%s description=%s",
        token_mask,
        bool(tg_data.get("ok")),
        status_code,
        tg_data.get("description"),
    )
    return JSONResponse(
        status_code=200 if tg_data.get("ok") else 502,
        content={
            "ok": bool(tg_data.get("ok")),
            "telegram_status": status_code,
            "telegram": tg_data,
        },
    )


# ── Telegram command menu ───────────────────────────────────────────────────────

@app.post("/v1/messaging/commands/set")
async def set_telegram_commands(payload: CommandsSetRequest) -> JSONResponse:
    token_mask = _mask_bot_token(payload.bot_token)
    commands = [{"command": c.command, "description": c.description} for c in payload.commands]
    logger.info("commands set requested token=%s commands=%s", token_mask, [c["command"] for c in commands])

    status_code, tg_data = await _telegram_api(payload.bot_token, "setMyCommands", {"commands": commands})
    logger.info(
        "commands set result token=%s ok=%s status=%s description=%s",
        token_mask,
        bool(tg_data.get("ok")),
        status_code,
        tg_data.get("description"),
    )
    return JSONResponse(
        status_code=200 if tg_data.get("ok") else 502,
        content={
            "ok": bool(tg_data.get("ok")),
            "commands": commands,
            "telegram_status": status_code,
            "telegram": tg_data,
        },
    )


# ── Telegram bot profile: description and menu button ──────────────────────────

@app.post("/v1/messaging/description/set")
async def set_telegram_description(payload: DescriptionSetRequest) -> JSONResponse:
    token_mask = _mask_bot_token(payload.bot_token)
    logger.info(
        "description set requested token=%s description_len=%d short_len=%d",
        token_mask,
        len(payload.description),
        len(payload.short_description),
    )
    desc_status, desc_data = await _telegram_api(
        payload.bot_token, "setMyDescription", {"description": payload.description}
    )
    short_status, short_data = await _telegram_api(
        payload.bot_token, "setMyShortDescription", {"short_description": payload.short_description}
    )
    ok = bool(desc_data.get("ok")) and bool(short_data.get("ok"))
    logger.info(
        "description set result token=%s ok=%s description_ok=%s short_ok=%s errors=%s/%s",
        token_mask,
        ok,
        bool(desc_data.get("ok")),
        bool(short_data.get("ok")),
        desc_data.get("description") if not desc_data.get("ok") else None,
        short_data.get("description") if not short_data.get("ok") else None,
    )
    return JSONResponse(
        status_code=200 if ok else 502,
        content={
            "ok": ok,
            "telegram_status": desc_status,
            "telegram": desc_data,
            "short_telegram_status": short_status,
            "short_telegram": short_data,
        },
    )


@app.post("/v1/messaging/menu-button/set")
async def set_telegram_menu_button(payload: MenuButtonSetRequest) -> JSONResponse:
    token_mask = _mask_bot_token(payload.bot_token)
    logger.info("menu button set requested token=%s text=%r url=%s", token_mask, payload.text, payload.url)
    # No chat_id => default menu button for all private chats.
    body = {"menu_button": {"type": "web_app", "text": payload.text, "web_app": {"url": payload.url}}}
    status_code, tg_data = await _telegram_api(payload.bot_token, "setChatMenuButton", body)
    logger.info(
        "menu button set result token=%s ok=%s status=%s description=%s",
        token_mask,
        bool(tg_data.get("ok")),
        status_code,
        tg_data.get("description"),
    )
    return JSONResponse(
        status_code=200 if tg_data.get("ok") else 502,
        content={"ok": bool(tg_data.get("ok")), "telegram_status": status_code, "telegram": tg_data},
    )


# ── GET /health ───────────────────────────────────────────────────────────────

@app.get("/health")
async def health() -> dict:
    return {
        "ok": True,
        "db": db.get_pool() is not None,
        "outbox": "enabled" if db.outbox_enabled() else "disabled",
        "token_store": db.get_token_store(),
        "outbox_worker": outbox_worker.state.health(_outbox_worker_stall_after()),
        "outbox_worker_last_tick": outbox_worker.state.last_tick_iso(),
    }
