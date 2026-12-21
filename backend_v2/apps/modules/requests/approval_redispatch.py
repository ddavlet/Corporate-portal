"""Re-send approval cards that were never delivered to Telegram.

`dispatch_pending_approvals` silently skips an approver when the gateway/Telegram
refuses the message (e.g. the approver never pressed /start in the bot) and leaves
the approval pending *without* a `telegram_message`. Nothing retries it afterwards
unless another approver on the request makes a decision, so the request can sit
forever waiting for a person who was never notified.

This module finds such requests and re-runs the regular routing for them. It reuses
`route_request_approvals` (the same entry point a decision goes through), so the
"active step" rules stay in one place and this code never re-implements them.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Iterable, Iterator

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from apps.modules.requests.approval_workflow import route_request_approvals
from apps.modules.requests.models import Approval, Request, RequestComment
from apps.modules.telegram_approvals.models import TelegramDelivery
from apps.modules.telegram_approvals.services import (
    _current_pending_step,
    approval_card_delivery_key,
    unsent_card_approvals,
)

logger = logging.getLogger(__name__)

User = get_user_model()

# Progress statuses in step order (status N waits on step N), as `_current_pending_step` maps them.
_PROGRESS_STATUSES = (
    Request.STATUS_PROGRESS_1,
    Request.STATUS_PROGRESS_2,
    Request.STATUS_PROGRESS_3,
    Request.STATUS_PROGRESS_4,
    Request.STATUS_PROGRESS_5,
)


@dataclass
class RedispatchOutcome:
    request_id: int
    tenant_id: int
    payment_type: str
    status: str
    # Approvals that had no card before the run / that got one during it.
    unsent_before: list[Approval] = field(default_factory=list)
    sent_approval_ids: list[int] = field(default_factory=list)
    error: str = ""

    @property
    def still_unsent(self) -> list[Approval]:
        sent = set(self.sent_approval_ids)
        return [a for a in self.unsent_before if a.pk not in sent]


def unsent_active_approvals(request_obj: Request) -> list[Approval]:
    """Approvals `dispatch_pending_approvals` would try to send right now for this request.

    Uses the same selection (`unsent_card_approvals`): current step only, pending, no card yet,
    has a recipient, a suppressed payment step excluded; for an APPROVED request only the payment
    step is dispatched.
    """
    step = _current_pending_step(request_obj)
    if step is None:
        return []
    step_type = Approval.STEP_TYPE_PAYMENT if request_obj.status == Request.STATUS_APPROVED else None
    qs = unsent_card_approvals(request_obj=request_obj, step=step, step_type=step_type)
    return list(qs.select_related("approver_user").order_by("id"))


def _waits_on_unsent_card() -> Q:
    """SQL pre-filter: the request has an unsent pending card on the step its status points to.

    For APPROVED any pending payment step matches; the exact per-request check
    (`unsent_active_approvals`) still decides.
    """
    unsent = Approval.objects.filter(
        request_id=OuterRef("pk"),
        decision=Approval.DECISION_PENDING,
        telegram_message__isnull=True,
        approver_recipient_id__isnull=False,
    )
    condition = Q(status=Request.STATUS_APPROVED) & Exists(unsent.filter(step_type=Approval.STEP_TYPE_PAYMENT))
    for step, status in enumerate(_PROGRESS_STATUSES, start=1):
        condition |= Q(status=status) & Exists(unsent.filter(step=step))
    return condition


def iter_requests_with_unsent_approvals(
    *,
    tenant_ids: Iterable[int] | None = None,
    payment_types: Iterable[str] | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    request_ids: Iterable[int] | None = None,
    submitted_after: datetime | None = None,
    quiet_since: datetime | None = None,
) -> Iterator[tuple[Request, list[Approval]]]:
    """Requests that are waiting on a card which was never sent, oldest first, checked lazily.

    `date_from` / `date_to` are inclusive and apply to the request's `submitted_at` date.
    `submitted_after` keeps requests submitted at or after this moment; `quiet_since` keeps
    requests with no submission and no decision after this moment. The exact check of each
    request runs only when the caller asks for the next one, so a caller with a limit stops early.
    """
    candidates = Request.objects.filter(_waits_on_unsent_card())
    if tenant_ids:
        candidates = candidates.filter(tenant_id__in=list(tenant_ids))
    if payment_types:
        candidates = candidates.filter(payment_type__in=list(payment_types))
    if date_from is not None:
        candidates = candidates.filter(submitted_at__date__gte=date_from)
    if date_to is not None:
        candidates = candidates.filter(submitted_at__date__lte=date_to)
    if request_ids:
        candidates = candidates.filter(pk__in=list(request_ids))
    if submitted_after is not None:
        candidates = candidates.filter(submitted_at__gte=submitted_after)
    if quiet_since is not None:
        recent_decision = Approval.objects.filter(request_id=OuterRef("pk"), decided_at__gt=quiet_since)
        candidates = candidates.filter(submitted_at__lte=quiet_since).exclude(Exists(recent_decision))

    for request_obj in list(candidates.order_by("submitted_at", "id")):
        unsent = unsent_active_approvals(request_obj)
        if unsent:
            yield request_obj, unsent


def find_requests_with_unsent_approvals(
    *,
    tenant_ids: Iterable[int] | None = None,
    payment_types: Iterable[str] | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    request_ids: Iterable[int] | None = None,
) -> list[tuple[Request, list[Approval]]]:
    """All requests that are waiting on a card which was never sent, oldest first."""
    return list(
        iter_requests_with_unsent_approvals(
            tenant_ids=tenant_ids,
            payment_types=payment_types,
            date_from=date_from,
            date_to=date_to,
            request_ids=request_ids,
        )
    )


def _approver_label(approval: Approval) -> str:
    user = approval.approver_user
    return (getattr(user, "full_name", "") or user.username).strip()


def _leave_system_comment(*, request_obj: Request, sent: list[Approval]) -> None:
    system_user = User.objects.filter(pk=1).first()
    if system_user is None:
        return
    names = ", ".join(_approver_label(a) for a in sent)
    RequestComment.objects.create(
        request_id=request_obj.pk,
        created_by=system_user,
        body=(
            "Карточка согласования отправлена повторно автоматически: первая отправка не дошла "
            f"до согласующего ({names})."
        ),
    )


def redispatch_request(request_obj: Request, unsent: list[Approval]) -> RedispatchOutcome:
    """Run the regular routing for one request and report which cards actually went out.

    Must run outside transaction.atomic(): routing sends the cards after its own transaction
    commits, so inside an outer transaction nothing has gone out yet when the result is counted.
    """
    if transaction.get_connection().in_atomic_block:
        raise RuntimeError("redispatch_request must run outside transaction.atomic(): cards go out after commit")
    outcome = RedispatchOutcome(
        request_id=request_obj.pk,
        tenant_id=request_obj.tenant_id,
        payment_type=request_obj.payment_type,
        status=request_obj.status,
        unsent_before=unsent,
    )
    try:
        route_request_approvals(request_obj=request_obj)
    except Exception as exc:
        logger.exception("redispatch_request: routing failed request_id=%s", request_obj.pk)
        outcome.error = f"{type(exc).__name__}: {exc}"
        return outcome

    delivered = set(
        Approval.objects.filter(pk__in=[a.pk for a in unsent], telegram_message__isnull=False).values_list(
            "pk", flat=True
        )
    )
    outcome.sent_approval_ids = sorted(delivered)
    sent = [a for a in unsent if a.pk in delivered]
    if sent:
        _leave_system_comment(request_obj=request_obj, sent=sent)
    return outcome


def resolve_failed_card_deliveries(request_obj: Request, approvals: list[Approval]) -> list[TelegramDelivery]:
    """Admin decision (--retry-failed): close the failed_permanent journal rows of these cards.

    A resolved row opens the next key generation, so the next dispatch really sends the card.
    Returns the closed rows (their last_error tells whether the message may have arrived).
    """
    resolved: list[TelegramDelivery] = []
    for approval in approvals:
        key = approval_card_delivery_key(approval, tenant_id=request_obj.tenant_id)
        row = TelegramDelivery.objects.filter(
            idempotency_key=key, status=TelegramDelivery.STATUS_FAILED_PERMANENT
        ).first()
        if row is None:
            continue
        TelegramDelivery.objects.filter(pk=row.pk, status=TelegramDelivery.STATUS_FAILED_PERMANENT).update(
            status=TelegramDelivery.STATUS_RESOLVED, updated_at=timezone.now()
        )
        resolved.append(row)
    return resolved
