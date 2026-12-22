"""
Sending the approval cards of payouts (InvestReturn) and project investments.

Both kinds go through the same three phases as request cards
(``telegram_approvals.services.dispatch_pending_approvals``): a short transaction with row locks
picks and renders the unsent cards of the current step, ``deliver`` sends them outside any
transaction, a binder (``telegram_binders``) links each card. ``CardFlow`` names what differs.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

from django.db import transaction
from django.utils import timezone

from apps.modules.investments import approval_services as return_services
from apps.modules.investments import project_investment_approval_services as project_services
from apps.modules.investments.models import (
    InvestmentApprovalConfigStep,
    InvestmentProjectApprovalConfigStep,
    InvestmentReturnApproval,
    InvestReturn,
    ProjectInvestment,
    ProjectInvestmentApproval,
)
from apps.modules.requests.integration_settings import get_requests_messaging_gateway_settings
from apps.modules.telegram_approvals.delivery_keys import (
    INVEST_RETURN_APPROVAL_KIND,
    PROJECT_INVESTMENT_APPROVAL_KIND,
)
from apps.modules.telegram_approvals.services import (
    DeliveryOutcome,
    TelegramDispatcher,
    approval_card_delivery_key,
    blocking_delivery,
)
from apps.tenants.actor_access import is_active_tenant_actor

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CardFlow:
    """How one approval kind builds, sends and binds its card, and names its parent record."""

    # First part of the idempotency keys and TelegramDelivery.kind.
    kind: str
    model: type
    parent_model: type
    # FK name on the approval, also the keyword of the functions below.
    parent_attr: str
    notification_step_type: str
    flow_flags: Callable
    is_readonly: Callable
    build_text: Callable
    build_buttons: Callable
    route: Callable
    # Dotted paths stored in TelegramDelivery.binder.
    binder: str
    resend_binder: str

    def parent_id(self, approval) -> int:
        return getattr(approval, f"{self.parent_attr}_id")

    def flags(self, parent) -> tuple[bool, int | None]:
        """(the chain is stopped by a rejection, current pending step)."""
        return self.flow_flags(**{self.parent_attr: parent})

    def approvals_of(self, parent_pk: int):
        return self.model.objects.filter(**{f"{self.parent_attr}_id": parent_pk})

    def render(self, *, parent, approval) -> tuple[str, list]:
        """Text and buttons of the card for the current state of the chain."""
        blocked, current_step = self.flags(parent)
        state = {"approval": approval, "blocked_by_rejection": blocked, "current_pending_step": current_step}
        text = self.build_text(**{self.parent_attr: parent}, **state)
        return text, [] if self.is_readonly(**state) else self.build_buttons(approval=approval)


INVEST_RETURN_FLOW = CardFlow(
    kind=INVEST_RETURN_APPROVAL_KIND,
    model=InvestmentReturnApproval,
    parent_model=InvestReturn,
    parent_attr="invest_return",
    notification_step_type=InvestmentApprovalConfigStep.STEP_TYPE_NOTIFICATION,
    flow_flags=return_services._investment_flow_flags,
    is_readonly=return_services._investment_telegram_card_should_be_readonly,
    build_text=return_services.build_investment_return_approval_telegram_message,
    build_buttons=return_services._build_buttons,
    route=return_services.route_invest_return_approvals,
    binder="apps.modules.investments.telegram_binders.bind_invest_return_card",
    resend_binder="apps.modules.investments.telegram_binders.bind_invest_return_resend",
)

PROJECT_INVESTMENT_FLOW = CardFlow(
    kind=PROJECT_INVESTMENT_APPROVAL_KIND,
    model=ProjectInvestmentApproval,
    parent_model=ProjectInvestment,
    parent_attr="project_investment",
    notification_step_type=InvestmentProjectApprovalConfigStep.STEP_TYPE_NOTIFICATION,
    flow_flags=project_services._project_investment_flow_flags,
    is_readonly=project_services._project_investment_telegram_card_should_be_readonly,
    build_text=project_services.build_project_investment_approval_telegram_message,
    build_buttons=project_services._build_buttons,
    route=project_services.route_project_investment_approvals,
    binder="apps.modules.investments.telegram_binders.bind_project_investment_card",
    resend_binder="apps.modules.investments.telegram_binders.bind_project_investment_resend",
)

FLOWS_BY_MODEL = {flow.model: flow for flow in (INVEST_RETURN_FLOW, PROJECT_INVESTMENT_FLOW)}


def unsent_cards(*, flow: CardFlow, parent):
    """Pending approvals of the current step with a recipient and without a card (queryset)."""
    blocked, current_step = flow.flags(parent)
    if blocked or current_step is None:
        return flow.model.objects.none()
    return flow.approvals_of(parent.pk).filter(
        step=current_step,
        decision=flow.model.DECISION_PENDING,
        # Уже отправленные карточки обновляет refresh_*; повторная отправка = дубль у согласующего.
        telegram_message__isnull=True,
        approver_recipient_id__isnull=False,
    )


def recipient_may_get_card(*, flow: CardFlow, approval) -> bool:
    """False for the private card of an approver who is switched off or removed from the company.

    They could not decide (403) but would see the amounts. Group chats and notification steps
    (``approver_user`` is not the reader there) are not checked.
    """
    if approval.step_type == flow.notification_step_type:
        return True
    if str(approval.approver_recipient_id or "").startswith("-"):
        return True
    return is_active_tenant_actor(user=approval.approver_user, tenant=approval.tenant_id)


@dataclass(frozen=True)
class _CardJob:
    approval: object
    key: str
    text: str
    buttons: list


def _collect_card_jobs(
    *, flow: CardFlow, parent_pk: int, approval_pk: int | None = None, only_unconfirmed: bool = False
):
    """Phase A: (locked parent, cards to send). Cards that wait in the delivery journal are skipped."""
    with transaction.atomic():
        parent = (
            flow.parent_model.objects.select_for_update(of=("self",))
            .select_related("tenant")
            .filter(pk=parent_pk)
            .first()
        )
        if parent is None:
            return None, []
        if only_unconfirmed and parent.confirmed:
            return parent, []
        approvals = unsent_cards(flow=flow, parent=parent)
        if approval_pk is not None:
            approvals = approvals.filter(pk=approval_pk)
        now = timezone.now()
        jobs: list[_CardJob] = []
        rows = approvals.select_for_update(of=("self",)).select_related("approver_user").order_by("id")
        for approval in rows:
            key = approval_card_delivery_key(approval, tenant_id=parent.tenant_id, kind=flow.kind)
            blocker = blocking_delivery(key=key, now=now)
            if blocker is not None:
                logger.info(
                    "invest approval card waits in the delivery journal approval_id=%s key=%s status=%s",
                    approval.pk,
                    key,
                    blocker.status,
                )
                continue
            if not recipient_may_get_card(flow=flow, approval=approval):
                logger.warning(
                    "invest approval card not sent: approver is not active in the company kind=%s approval_id=%s",
                    flow.kind,
                    approval.pk,
                )
                continue
            text, buttons = flow.render(parent=parent, approval=approval)
            jobs.append(_CardJob(approval=approval, key=key, text=text, buttons=buttons))
        return parent, jobs


def _send_card(*, flow: CardFlow, parent, job: _CardJob) -> DeliveryOutcome:
    """Phases B and C: deliver one card and bind it when it came back with a message_id."""
    from apps.modules.investments.telegram_binders import bind_card

    approval = job.approval
    outcome = TelegramDispatcher(parent.tenant).deliver(
        action=get_requests_messaging_gateway_settings(tenant=parent.tenant).send_action,
        recipient_id=approval.approver_recipient_id,
        text=job.text,
        idempotency_key=job.key,
        kind=flow.kind,
        buttons=job.buttons,
        link=approval,
        binder=flow.binder,
        external_user_id=approval.approver_external_user_id,
        approval_id=approval.pk,
        request_id=parent.pk,
    )
    if outcome.delivered:
        try:
            bind_card(flow, approval, outcome.telegram_message)
        except Exception:
            # The card is in the chat; a repeated dispatch gets the same message by the key and binds it.
            logger.exception("invest approval card: binding failed approval_id=%s key=%s", approval.pk, job.key)
    return outcome


def dispatch_pending_cards(*, flow: CardFlow, parent, only_unconfirmed: bool = False) -> int:
    """Send the unsent cards of the current step; returns how many went out at once.

    Queued and failed cards are left to the delivery journal (reconcile job, auto-redispatch).
    ``only_unconfirmed`` (checked under the lock) is for re-sends: a record confirmed by hand must not
    get live buttons, a rejection there would take the confirmation back.
    Blocks on the gateway: never call it inside transaction.atomic().
    """
    locked, jobs = _collect_card_jobs(flow=flow, parent_pk=parent.pk, only_unconfirmed=only_unconfirmed)
    return sum(_send_card(flow=flow, parent=locked, job=job).delivered for job in jobs)


def send_unsent_card(*, flow: CardFlow, approval) -> DeliveryOutcome | None:
    """Send the card of one approval; None when it must not be sent now (bound, decided or waiting)."""
    parent, jobs = _collect_card_jobs(flow=flow, parent_pk=flow.parent_id(approval), approval_pk=approval.pk)
    if not jobs:
        return None
    return _send_card(flow=flow, parent=parent, job=jobs[0])


def schedule_cards_dispatch(*, flow: CardFlow, parent) -> int:
    """Send the unsent cards of the current step after commit (dropped on rollback).

    Returns the number of cards that wait to be sent.
    """
    parent_pk = parent.pk

    def _dispatch_after_commit() -> None:
        current = flow.parent_model.objects.filter(pk=parent_pk).first()
        if current is not None:
            dispatch_pending_cards(flow=flow, parent=current)

    waiting = unsent_cards(flow=flow, parent=parent).count()
    transaction.on_commit(_dispatch_after_commit, robust=True)
    return waiting
