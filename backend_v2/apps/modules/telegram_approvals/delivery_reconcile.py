"""
Reconcile job of the TelegramDelivery journal (cron ``reconcile_telegram_deliveries``).

Rows in ``queued`` (gateway answered 202) or ``failed_temporary`` whose ``next_check_at`` has come
are repeated with the same idempotency key and the stored payload; the bot token is read again
from the tenant. tg-gateway answers a known key with the result of its outbox row, so a repeat
never sends a second message:

- 200 with message_id: the TelegramMessage is persisted like ``deliver`` does, the row's binder
  links it (``binder(link_object, telegram_message)``), the row becomes ``delivered``;
- 202: checked again in 5 minutes;
- 502 failed_permanent: the row becomes ``failed_permanent`` (``ambiguous:`` when the message may
  have reached the chat); only an admin re-sends it;
- gateway unreachable / unknown: backoff from 5 minutes doubling up to 1 hour;
- an exception (e.g. the binder fails): checked again in 5 minutes, after ``MAX_ERROR_ATTEMPTS``
  attempts the row becomes ``failed_permanent`` with an ``ambiguous:`` error.

Each row is claimed under ``select_for_update(skip_locked=True)`` in a short transaction (its
``next_check_at`` moves 2 minutes ahead), HTTP and the binder run outside any transaction.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import timedelta

from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.module_loading import import_string

from apps.modules.telegram_approvals.models import TelegramDelivery, validate_delivery_binder
from apps.modules.telegram_approvals.services import (
    OUTCOME_FAILED_PERMANENT,
    OUTCOME_QUEUED,
    OUTCOME_SENT,
    OUTCOME_SKIPPED,
    SENT_WITHOUT_MESSAGE_ID_ERROR,
    TelegramDispatcher,
    post_messaging_gateway_result,
)

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 200
DEFAULT_MAX_SECONDS = 120
CLAIM_DELAY = timedelta(minutes=2)
QUEUED_RECHECK_DELAY = timedelta(minutes=5)
ERROR_RECHECK_DELAY = timedelta(minutes=5)
BACKOFF_BASE = timedelta(minutes=5)
BACKOFF_MAX = timedelta(hours=1)
AMBIGUOUS_PREFIX = "ambiguous:"
# The message was sent, but persisting or binding it kept failing.
BINDER_ERROR_PREFIX = f"{AMBIGUOUS_PREFIX} binder:"
# A row whose processing keeps raising (a broken binder) stops after this many attempts.
MAX_ERROR_ATTEMPTS = 12

_RECONCILED_STATUSES = (TelegramDelivery.STATUS_QUEUED, TelegramDelivery.STATUS_FAILED_TEMPORARY)


@dataclass
class ReconcileStats:
    checked: int = 0
    delivered: int = 0
    queued: int = 0
    failed_permanent: int = 0
    errors: int = 0
    seconds: float = 0.0

    def summary(self) -> str:
        return (
            f"reconcile_deliveries checked={self.checked} delivered={self.delivered} queued={self.queued} "
            f"failed_permanent={self.failed_permanent} errors={self.errors} seconds={self.seconds:.2f}"
        )


def backoff_delay(attempts: int) -> timedelta:
    """Pause after a temporary failure: 5 minutes after the first attempt, doubled per attempt, at most 1 hour."""
    delay = BACKOFF_BASE * (2 ** max(int(attempts) - 1, 0))
    return min(delay, BACKOFF_MAX)


def _claim_next(*, exclude_ids: set[int]) -> TelegramDelivery | None:
    now = timezone.now()
    with transaction.atomic():
        row = (
            TelegramDelivery.objects.select_for_update(skip_locked=True, of=("self",))
            .select_related("tenant")
            .filter(status__in=_RECONCILED_STATUSES, next_check_at__lte=now)
            .exclude(pk__in=exclude_ids)
            .order_by("next_check_at", "pk")
            .first()
        )
        if row is None:
            return None
        TelegramDelivery.objects.filter(pk=row.pk).update(next_check_at=now + CLAIM_DELAY, updated_at=now)
    return row


def _update(row: TelegramDelivery, **fields) -> None:
    fields.setdefault("updated_at", timezone.now())
    TelegramDelivery.objects.filter(pk=row.pk).update(attempts=F("attempts") + 1, **fields)


def _run_binder(row: TelegramDelivery, message) -> None:
    if not row.binder:
        return
    validate_delivery_binder(row.binder)
    link = row.link
    if link is None:
        raise LookupError(f"TelegramDelivery {row.pk}: link object of the binder is missing")
    import_string(row.binder)(link, message)


def _permanent_error(error: str) -> str:
    error = error or ""
    if "ambiguous" in error.lower() and not error.startswith(AMBIGUOUS_PREFIX):
        return f"{AMBIGUOUS_PREFIX} {error}"
    return error


def _record_row_error(row: TelegramDelivery, exc: BaseException) -> None:
    """Count the failed attempt; after MAX_ERROR_ATTEMPTS the row is given up (failed_permanent).

    The error usually comes after the gateway answered 200 (persisting or binding the card), so
    the message may be in the chat: the row is marked ambiguous for an admin's ``--retry-failed``.
    """
    if row.attempts + 1 >= MAX_ERROR_ATTEMPTS:
        last_error = f"{BINDER_ERROR_PREFIX} {type(exc).__name__}"
        _update(row, status=TelegramDelivery.STATUS_FAILED_PERMANENT, last_error=last_error, next_check_at=None)
        logger.error(
            "reconcile_deliveries: row given up after %s attempts key=%s error=%s",
            row.attempts + 1,
            row.idempotency_key,
            last_error,
        )
        return
    _update(row, next_check_at=timezone.now() + ERROR_RECHECK_DELAY)


def reconcile_row(row: TelegramDelivery) -> str:
    """Repeat one claimed row and apply the outcome; returns the outcome. May raise (binder)."""
    dispatcher = TelegramDispatcher(row.tenant)
    stored = dict(row.payload or {})
    payload = {k: v for k, v in stored.items() if k != "idempotency_key"}
    payload["bot_token"] = dispatcher.bot_token
    result = post_messaging_gateway_result(tenant=row.tenant, payload=payload, idempotency_key=row.idempotency_key)
    now = timezone.now()

    if result.outcome == OUTCOME_SKIPPED:
        logger.warning("reconcile_deliveries: gateway URL is not configured key=%s", row.idempotency_key)
        return result.outcome
    if result.outcome == OUTCOME_SENT and result.message_id is not None:
        message = dispatcher.persist_sent_message(
            key=row.idempotency_key,
            result=result,
            recipient_id=row.recipient_id,
            external_user_id=row.external_user_id,
            text=str(stored.get("text") or ""),
            buttons=stored.get("buttons") or [],
            sent_payload=stored,
            link=None if row.binder else row.link,
        )
        _run_binder(row, message)
        _update(
            row,
            status=TelegramDelivery.STATUS_DELIVERED,
            telegram_message=message,
            payload={},
            error_code=None,
            last_error="",
            next_check_at=None,
        )
        return result.outcome
    if result.outcome == OUTCOME_SENT:
        _update(row, last_error=SENT_WITHOUT_MESSAGE_ID_ERROR, next_check_at=now + QUEUED_RECHECK_DELAY)
        return OUTCOME_QUEUED
    if result.outcome == OUTCOME_QUEUED:
        _update(row, status=TelegramDelivery.STATUS_QUEUED, next_check_at=now + QUEUED_RECHECK_DELAY)
        return result.outcome
    if result.outcome == OUTCOME_FAILED_PERMANENT:
        last_error = _permanent_error(result.error)
        _update(
            row,
            status=TelegramDelivery.STATUS_FAILED_PERMANENT,
            error_code=result.error_code,
            last_error=last_error,
            next_check_at=None,
        )
        logger.warning(
            "reconcile_deliveries: permanent failure key=%s error_code=%s error=%s",
            row.idempotency_key,
            result.error_code,
            last_error,
        )
        return result.outcome
    _update(
        row,
        status=TelegramDelivery.STATUS_FAILED_TEMPORARY,
        last_error=result.error,
        next_check_at=now + backoff_delay(row.attempts),
    )
    return result.outcome


def reconcile_deliveries(*, limit: int = DEFAULT_LIMIT, max_seconds: float = DEFAULT_MAX_SECONDS) -> ReconcileStats:
    """Process due journal rows, oldest ``next_check_at`` first, within ``limit`` rows and ``max_seconds``."""
    started = time.monotonic()
    stats = ReconcileStats()
    seen: set[int] = set()
    while stats.checked < limit and time.monotonic() - started < max_seconds:
        row = _claim_next(exclude_ids=seen)
        if row is None:
            break
        seen.add(row.pk)
        stats.checked += 1
        try:
            outcome = reconcile_row(row)
        except Exception as exc:
            stats.errors += 1
            logger.exception("reconcile_deliveries: row failed key=%s", row.idempotency_key)
            _record_row_error(row, exc)
            continue
        if outcome == OUTCOME_SENT:
            stats.delivered += 1
        elif outcome == OUTCOME_QUEUED:
            stats.queued += 1
        elif outcome == OUTCOME_FAILED_PERMANENT:
            stats.failed_permanent += 1
        elif outcome != OUTCOME_SKIPPED:
            stats.errors += 1
    stats.seconds = time.monotonic() - started
    return stats
