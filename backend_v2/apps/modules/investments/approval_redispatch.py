"""Re-send of payout and project investment approval cards that were never delivered to Telegram.

The investment part of ``auto_redispatch_approval_cards`` (see requests/approval_redispatch.py):
finds records whose current step has a pending approval without a card and runs the regular
dispatch for them. The key of a card is deterministic, so a repeat never sends a second message.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Iterable, Iterator

from django.db.models import Exists, OuterRef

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
from apps.modules.telegram_approvals.services import approval_card_dispatch_blocked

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
        flow.parent_model.objects.filter(Exists(unsent))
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
    """The approval is decided or its payout / investment is rejected: the card is not needed."""
    return _is_stale(flow, parent=getattr(approval, flow.parent_attr), approval=approval)


def redispatch_record(*, flow: CardFlow, parent) -> int:
    """Send the unsent cards of the current step; returns how many went out. Not inside a transaction."""
    sent = dispatch_pending_cards(flow=flow, parent=parent)
    if sent:
        logger.info("auto_redispatch: invest cards sent kind=%s record_id=%s sent=%s", flow.kind, parent.pk, sent)
    return sent
