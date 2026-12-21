"""Re-send of payout and project investment approval cards that were never delivered to Telegram.

The investment part of ``auto_redispatch_approval_cards`` (see requests/approval_redispatch.py):
finds records whose current step has a pending approval without a card and runs the regular
dispatch for them. The key of a card is deterministic, so a repeat never sends a second message.
Records already confirmed (by hand in the API or the admin) are left out.

``retry_failed_cards`` is the admin's retry after a permanent failure (command
``retry_failed_invest_cards``): neither the automatic re-send nor the resend button of a
notification step gets past a failed_permanent row.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Iterator

from django.db.models import Exists, OuterRef
from django.utils import timezone

from apps.modules.investments.approval_card_flow import (
    FLOWS_BY_MODEL,
    INVEST_RETURN_FLOW,
    PROJECT_INVESTMENT_FLOW,
    CardFlow,
    dispatch_pending_cards,
    recipient_may_get_card,
    unsent_cards,
)
from apps.modules.investments.telegram_binders import _is_stale
from apps.modules.telegram_approvals.delivery_reconcile import BINDER_ERROR_PREFIX
from apps.modules.telegram_approvals.models import TelegramDelivery
from apps.modules.telegram_approvals.services import approval_card_delivery_key, approval_card_dispatch_blocked

logger = logging.getLogger(__name__)

# Names of the groups in ``auto_redispatch_approval_cards --kinds``.
FLOW_BY_GROUP = {
    "invest_returns": INVEST_RETURN_FLOW,
    "project_investments": PROJECT_INVESTMENT_FLOW,
}


def iter_records_with_unsent_cards(
    *,
    flow: CardFlow,
    quiet_since: datetime,
    created_after: datetime | None = None,
    tenant_ids: Iterable[int] | None = None,
) -> Iterator[tuple[object, list]]:
    """(record, unsent approvals of its current step), oldest first, checked lazily.

    ``created_after`` cuts off old approvals, ``tenant_ids`` other companies; a record with an
    approval created or decided after ``quiet_since`` is left out: its cards are being sent right now
    by the regular path.
    """
    approvals = flow.model.objects.filter(**{f"{flow.parent_attr}_id": OuterRef("pk")})
    unsent = approvals.filter(
        decision=flow.model.DECISION_PENDING,
        telegram_message__isnull=True,
        approver_recipient_id__isnull=False,
    )
    if created_after is not None:
        unsent = unsent.filter(created_at__gte=created_after)
    candidates = (
        flow.parent_model.objects.filter(Exists(unsent), confirmed=False)
        .exclude(Exists(approvals.filter(decision=flow.model.DECISION_REJECTED)))
        .exclude(Exists(approvals.filter(created_at__gt=quiet_since)))
        .exclude(Exists(approvals.filter(decided_at__gt=quiet_since)))
        .select_related("tenant")
        .order_by("created_at", "id")
    )
    if tenant_ids is not None:
        candidates = candidates.filter(tenant_id__in=list(tenant_ids))
    for parent in list(candidates):
        # The exact rule of the dispatch: only the current step.
        rows = list(unsent_cards(flow=flow, parent=parent).order_by("id"))
        if rows:
            yield parent, rows


def is_blocked(*, flow: CardFlow, parent, approval, now: datetime) -> bool:
    """The card failed permanently, waits for the reconcile job or its approver left the company."""
    if not recipient_may_get_card(flow=flow, approval=approval):
        return True
    return approval_card_dispatch_blocked(approval, tenant_id=parent.tenant_id, kind=flow.kind, now=now)


def flow_of(approval) -> CardFlow:
    return FLOWS_BY_MODEL[type(approval)]


def card_is_stale(*, flow: CardFlow, approval) -> bool:
    """The approval is decided, its payout / investment is rejected or confirmed by hand: the card is not needed."""
    parent = getattr(approval, flow.parent_attr)
    return parent.confirmed or _is_stale(flow, parent=parent, approval=approval)


def redispatch_record(*, flow: CardFlow, parent) -> int:
    """Send the unsent cards of the current step; returns how many went out. Not inside a transaction."""
    sent = dispatch_pending_cards(flow=flow, parent=parent, only_unconfirmed=True)
    if sent:
        logger.info("auto_redispatch: invest cards sent kind=%s record_id=%s sent=%s", flow.kind, parent.pk, sent)
    return sent


@dataclass(frozen=True)
class FailedCard:
    """A card of the current step whose delivery failed permanently."""

    flow: CardFlow
    parent: object
    approval: object
    delivery: TelegramDelivery

    @property
    def only_binding_failed(self) -> bool:
        """The gateway has sent the card, the portal could not link it."""
        return self.delivery.last_error.startswith(BINDER_ERROR_PREFIX)

    @property
    def may_be_delivered(self) -> bool:
        return "ambiguous" in self.delivery.last_error.lower()


def find_failed_cards(*, flow: CardFlow, tenant_ids: list[int], record_ids: list[int]) -> list[FailedCard]:
    """Failed cards of unconfirmed records, oldest first; empty filters mean no restriction."""
    parents = flow.parent_model.objects.filter(
        confirmed=False,
        pk__in=flow.model.objects.filter(
            decision=flow.model.DECISION_PENDING, telegram_message__isnull=True
        ).values(f"{flow.parent_attr}_id"),
    )
    if tenant_ids:
        parents = parents.filter(tenant_id__in=tenant_ids)
    if record_ids:
        parents = parents.filter(pk__in=record_ids)
    found = []
    for parent in parents.select_related("tenant").order_by("created_at", "id"):
        for approval in unsent_cards(flow=flow, parent=parent).select_related("approver_user").order_by("id"):
            key = approval_card_delivery_key(approval, tenant_id=parent.tenant_id, kind=flow.kind)
            delivery = TelegramDelivery.objects.filter(
                idempotency_key=key, status=TelegramDelivery.STATUS_FAILED_PERMANENT
            ).first()
            if delivery is not None and recipient_may_get_card(flow=flow, approval=approval):
                found.append(FailedCard(flow=flow, parent=parent, approval=approval, delivery=delivery))
    return found


def retry_failed_card(card: FailedCard) -> bool:
    """Send a failed card again; True when it is linked now. Not inside a transaction.

    A card that only failed to bind keeps its key: the row is reopened and the reconcile job gets
    the same message from the gateway and binds it, so nothing is sent twice. Any other row is
    resolved, which opens the next key generation, and the card is really sent again.
    """
    failed = TelegramDelivery.objects.filter(
        pk=card.delivery.pk, status=TelegramDelivery.STATUS_FAILED_PERMANENT
    )
    now = timezone.now()
    if card.only_binding_failed:
        failed.update(
            status=TelegramDelivery.STATUS_FAILED_TEMPORARY,
            attempts=0,
            next_check_at=now,
            # A second failure is news for the owners again (alert_undelivered_telegram).
            alerted_at=None,
            updated_at=now,
        )
        return False
    failed.update(status=TelegramDelivery.STATUS_RESOLVED, updated_at=now)
    dispatch_pending_cards(flow=card.flow, parent=card.parent, only_unconfirmed=True)
    return card.flow.model.objects.filter(pk=card.approval.pk, telegram_message__isnull=False).exists()
