"""
Idempotency keys for outbound Telegram deliveries (tg-gateway ``idempotency_key``).

RULE: a key is unique FOREVER. tg-gateway stores every key it has seen and answers a repeated
key with the result of the first message: it never sends the second one. So a key must be built
from the source of uniqueness of the event it delivers:

- the pk of the record that carries the event (``cashdesk-msg:{pk}``, ``kb-alert:{SyncEvent.pk}``);
- a counter taken from history (``...:resend:{n}``, generation ``...:g{gen}``);
- or a nonce from ``new_event_nonce()`` when the event has no carrier record.

A new sender whose key has no source of uniqueness will be SILENTLY SUPPRESSED after its first
message. See the "Keys" table of docs/superpowers/plans/2026-12-18-tg-delivery-outbox.md.
"""

from __future__ import annotations

import hashlib
import re
import secrets

MAX_KEY_LENGTH = 200

_DISALLOWED_CHARS = re.compile(r"[^A-Za-z0-9:._-]")
_GENERATION_SUFFIX = re.compile(r":g\d+$")
_DIGEST_LENGTH = 16


def _normalize_part(part) -> str:
    return _DISALLOWED_CHARS.sub("_", str(part))


def make_delivery_key(tenant_id, *parts) -> str:
    """Build ``t{tenant}:part1:part2...`` limited to ``[A-Za-z0-9:._-]`` and 200 characters.

    A longer key keeps its generation suffix ``:g{n}`` and gets the rest of its tail replaced by
    a sha256 prefix of the full head, so the result is deterministic and ``key_base`` still works.
    """
    key = ":".join([f"t{_normalize_part(tenant_id)}", *(_normalize_part(part) for part in parts)])
    if len(key) <= MAX_KEY_LENGTH:
        return key
    match = _GENERATION_SUFFIX.search(key)
    suffix = match.group(0) if match else ""
    head = key[: len(key) - len(suffix)]
    digest = hashlib.sha256(head.encode("utf-8")).hexdigest()[:_DIGEST_LENGTH]
    keep = MAX_KEY_LENGTH - len(suffix) - len(digest) - 1
    return f"{head[:keep]}.{digest}{suffix}"


def new_event_nonce() -> str:
    """Source of uniqueness for an event without a carrier record."""
    return secrets.token_hex(8)


def key_base(key: str) -> str:
    """The key without its generation suffix ``:g{n}``."""
    return _GENERATION_SUFFIX.sub("", key or "")


REQ_APPROVAL_KIND = "req-approval"
INVEST_RETURN_APPROVAL_KIND = "invret-approval"
PROJECT_INVESTMENT_APPROVAL_KIND = "projinv-approval"


def approval_card_key(
    tenant_id, approval_id, recipient_id, generation: int, *, kind: str = REQ_APPROVAL_KIND
) -> str:
    """Card of an approval: ``{kind}:{approval}:to:{recipient}:g{gen}`` (``kind``: a request by default).

    A new recipient gives a new key; ``generation`` is the number of resolved journal rows of the
    key base (an admin ``--retry-failed`` resolves the failed row and so opens the next generation).
    """
    return make_delivery_key(tenant_id, kind, approval_id, "to", recipient_id, f"g{generation}")


def approval_resend_key(
    tenant_id, approval_id, message_pk, attempt: int, *, kind: str = REQ_APPROVAL_KIND
) -> str:
    """Manual resend of a card: ``{kind}:{approval}:tm:{tm_pk}:resend:{n}`` (``kind``: a request by default).

    ``attempt`` is the number of resend_new history rows of that TelegramMessage plus one.
    """
    return make_delivery_key(tenant_id, kind, approval_id, "tm", message_pk, "resend", attempt)
