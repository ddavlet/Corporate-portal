"""
Confirmation tokens of the confirmed request edits (preview -> execute).

A preview issues `confirm_token`; the execution must pass it back. The token is stateless:

    base64url({"exp": <unix ts>, "nonce": ...}) . <identity MAC> . <state MAC> . <diff MAC>

All MACs are salted_hmac(sha256, SECRET_KEY):
- identity MAC over the payload, tenant, actor, tool and the canonical call parameters:
  another admin, company, tool or other changes -> invalid;
- state MAC over the identity MAC and the state hash (request_snapshots.state_hash; for
  several requests the combined hash): the request changed since the preview -> stale;
- diff MAC over the identity MAC and sha256 of the preview diff: the plan computed under the
  lock differs from what the owner saw -> stale.

verify_confirm_token checks in this order: identity MAC (invalid), expiry (expired), already
used (used; a used token is an AssistantConfirmToken row written by journaled_edit), state MAC
(stale); verify_confirm_diff then checks the diff of the plan made under the lock. Both run
inside journaled_edit after the tenant lock and select_for_update, so the state they compare
is the one the edit changes. Only sha256(token) is ever stored.
"""

from __future__ import annotations

import base64
import binascii
import datetime
import hashlib
import hmac
import json
import secrets
from typing import Any

from django.conf import settings
from django.utils import timezone
from django.utils.crypto import salted_hmac

from apps.mcp_server.models import AssistantConfirmToken

_SALT_IDENTITY = "apps.mcp_server.edit_tokens.identity"
_SALT_STATE = "apps.mcp_server.edit_tokens.state"
_SALT_DIFF = "apps.mcp_server.edit_tokens.diff"


class ConfirmTokenError(ValueError):
    """A refused confirmation token; the message starts with its stable code."""

    MISSING = "confirm_token_missing"
    INVALID = "confirm_token_invalid"
    EXPIRED = "confirm_token_expired"
    STALE = "confirm_token_stale"
    USED = "confirm_token_used"

    _HINTS = {
        MISSING: "run the preview (dry_run=true) and pass its confirm_token",
        INVALID: "the token does not belong to this call; run the preview again",
        EXPIRED: "the preview is too old; run the preview again",
        STALE: "the request changed since the preview; run the preview again and show it to the owner",
        USED: "this preview was already executed",
    }

    def __init__(self, code: str):
        self.code = code
        super().__init__(f"{code}: {self._HINTS.get(code, '')}".rstrip(": "))


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _identity_mac(*, payload: str, tenant_id: int, actor_id: int, tool: str, params: dict) -> str:
    message = "|".join([payload, str(int(tenant_id)), str(int(actor_id)), tool, _canonical(params)])
    return salted_hmac(_SALT_IDENTITY, message, secret=settings.SECRET_KEY, algorithm="sha256").hexdigest()


def _state_mac(*, identity: str, state_hash: str) -> str:
    message = "|".join([identity, state_hash])
    return salted_hmac(_SALT_STATE, message, secret=settings.SECRET_KEY, algorithm="sha256").hexdigest()


def _diff_mac(*, identity: str, diff: Any) -> str:
    diff_hash = hashlib.sha256(_canonical(diff).encode("utf-8")).hexdigest()
    message = "|".join([identity, diff_hash])
    return salted_hmac(_SALT_DIFF, message, secret=settings.SECRET_KEY, algorithm="sha256").hexdigest()


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_confirm_token(
    *, tenant_id: int, actor_id: int, tool: str, params: dict, diff: Any, state_hash: str
) -> tuple[str, datetime.datetime]:
    """A token for exactly this caller, company, tool, parameters, diff and state."""
    expires_at = timezone.now() + datetime.timedelta(seconds=settings.MCP_ASSISTANT_CONFIRM_TOKEN_TTL_SECONDS)
    payload = _b64encode(
        _canonical({"exp": int(expires_at.timestamp()), "nonce": secrets.token_urlsafe(12)}).encode("utf-8")
    )
    identity = _identity_mac(payload=payload, tenant_id=tenant_id, actor_id=actor_id, tool=tool, params=params)
    state = _state_mac(identity=identity, state_hash=state_hash)
    diff_mac = _diff_mac(identity=identity, diff=diff)
    return f"{payload}.{identity}.{state}.{diff_mac}", expires_at


def _split(token: str) -> list[str]:
    token = (token or "").strip()
    if not token:
        raise ConfirmTokenError(ConfirmTokenError.MISSING)
    parts = token.split(".")
    if len(parts) != 4:
        raise ConfirmTokenError(ConfirmTokenError.INVALID)
    return parts


def verify_confirm_token(
    token: str, *, tenant_id: int, actor_id: int, tool: str, params: dict, state_hash: str
) -> str:
    """Raise ConfirmTokenError with its code, or return sha256(token) for journaled_edit to store."""
    payload, identity, state, _ = _split(token)

    expected_identity = _identity_mac(payload=payload, tenant_id=tenant_id, actor_id=actor_id, tool=tool, params=params)
    if not hmac.compare_digest(identity, expected_identity):
        raise ConfirmTokenError(ConfirmTokenError.INVALID)
    try:
        exp = int(json.loads(_b64decode(payload))["exp"])
    except (binascii.Error, ValueError, KeyError, TypeError):
        raise ConfirmTokenError(ConfirmTokenError.INVALID) from None
    if timezone.now().timestamp() > exp:
        raise ConfirmTokenError(ConfirmTokenError.EXPIRED)

    digest = token_hash(token.strip())
    if AssistantConfirmToken.objects.filter(token_hash=digest).exists():
        raise ConfirmTokenError(ConfirmTokenError.USED)
    expected_state = _state_mac(identity=expected_identity, state_hash=state_hash)
    if not hmac.compare_digest(state, expected_state):
        raise ConfirmTokenError(ConfirmTokenError.STALE)
    return digest


def verify_confirm_diff(token: str, *, diff: Any) -> None:
    """After verify_confirm_token: the plan made under the lock must equal the previewed one."""
    _, identity, _, diff_mac = _split(token)
    if not hmac.compare_digest(diff_mac, _diff_mac(identity=identity, diff=diff)):
        raise ConfirmTokenError(ConfirmTokenError.STALE)
