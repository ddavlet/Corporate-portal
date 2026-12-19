"""
Classification of Telegram Bot API outcomes (pure functions, no I/O).

Outcomes:
  ok         — Telegram accepted the call.
  permanent  — Telegram refused it; repeating the same call will not help
               (chat not found, bot blocked, bad request, invalid token).
  temporary  — the call did not take effect and may be repeated later
               (429 with retry_after, 5xx, connection never established).
  ambiguous  — the request may have reached Telegram (read/write timeout,
               broken response); repeating it may duplicate the message.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

import httpx

from log_redaction import redact

Outcome = Literal["ok", "permanent", "temporary", "ambiguous"]

# The connection was never established, so the request did not leave the gateway.
CONNECT_ERRORS: tuple[type[httpx.TransportError], ...] = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
)

_PERMANENT_CODES = frozenset({400, 401, 403, 404})


@dataclass(frozen=True)
class TgResult:
    ok: bool
    outcome: Outcome
    data: dict = field(default_factory=dict)
    error_code: int | None = None
    description: str | None = None
    retry_after: int | None = None
    message_id: int | None = None


def _retry_after(data: dict) -> int | None:
    params = data.get("parameters")
    if not isinstance(params, dict):
        return None
    value = params.get("retry_after")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def classify_tg_response(status_code: int, data: dict) -> TgResult:
    """Classify an HTTP response from Telegram (body already parsed into a dict)."""
    if data.get("ok"):
        result = data.get("result")
        message_id = result.get("message_id") if isinstance(result, dict) else None
        return TgResult(ok=True, outcome="ok", data=data, message_id=message_id)

    code = data.get("error_code") or status_code
    description = data.get("description")
    description = str(description) if description is not None else None

    retry_after: int | None = None
    if code == 429:
        outcome: Outcome = "temporary"
        retry_after = _retry_after(data)
    elif code in _PERMANENT_CODES:
        outcome = "permanent"
    elif isinstance(code, int) and code >= 500:
        outcome = "temporary"
    elif isinstance(code, int) and code < 400:
        # ok=False with a non-error HTTP status (e.g. 200 HTML from a proxy):
        # the request may have reached Telegram.
        outcome = "ambiguous"
    else:
        outcome = "permanent"

    return TgResult(
        ok=False,
        outcome=outcome,
        data=data,
        error_code=code if isinstance(code, int) else None,
        description=description,
        retry_after=retry_after,
    )


def _safe_exc_text(exc: BaseException, bot_token: str | None) -> str:
    text = f"{type(exc).__name__}: {exc}"
    token = (bot_token or "").strip()
    if token:
        text = text.replace(token, "***")
    return redact(text)


def classify_exception(exc: BaseException, bot_token: str | None = None) -> TgResult:
    """Classify an exception raised while calling Telegram.

    The description never contains the bot token: it is replaced literally (when
    known) and by the generic token pattern from log_redaction.
    """
    outcome: Outcome = "temporary" if isinstance(exc, CONNECT_ERRORS) else "ambiguous"
    description = _safe_exc_text(exc, bot_token)
    return TgResult(
        ok=False,
        outcome=outcome,
        data={"ok": False, "description": description},
        description=description,
    )
