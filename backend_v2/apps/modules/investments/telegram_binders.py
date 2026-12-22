"""
Binders of delivered approval cards of payouts and project investments (``TelegramDelivery.binder``).

Same contract as ``telegram_approvals.binders``: ``binder(approval, telegram_message) -> str``
(``bound`` / ``stale`` / ``already``), idempotent, called right after a send answered 200 and from
the reconcile job. Locks: the parent record first, then the approval, the order of the decision
path. HTTP (buttons of a stale card, next step) runs only after commit; the final confirmation of
the payout / investment is written together with the last notification step.
"""

from __future__ import annotations

import logging
from functools import partial

from django.db import transaction
from django.utils import timezone

from apps.modules.investments.approval_card_flow import (
    FLOWS_BY_MODEL,
    INVEST_RETURN_FLOW,
    PROJECT_INVESTMENT_FLOW,
    CardFlow,
)
from apps.modules.requests.integration_settings import get_requests_messaging_gateway_settings
from apps.modules.telegram_approvals.binders import (
    BIND_ALREADY,
    BIND_BOUND,
    BIND_STALE,
    _same_chat_message,
    store_pressed_message,
)
from apps.modules.telegram_approvals.models import TelegramDelivery, TelegramMessage, TelegramMessageHistory
from apps.modules.telegram_approvals.services import TelegramDispatcher

logger = logging.getLogger(__name__)

# resend_new is written on the old card about the new one, callback changes nothing.
_ACTIONS_THAT_SET_BUTTONS = (
    TelegramMessageHistory.ACTION_SEND,
    TelegramMessageHistory.ACTION_EDIT,
    TelegramMessageHistory.ACTION_DEACTIVATE,
    TelegramMessageHistory.ACTION_RESEND_OLD,
)


def _lock_parent_and_approval(flow: CardFlow, approval):
    parent = flow.parent_model.objects.select_for_update(of=("self",)).get(pk=flow.parent_id(approval))
    return parent, flow.model.objects.select_for_update(of=("self",)).get(pk=approval.pk)


def _is_stale(flow: CardFlow, *, parent, approval) -> bool:
    """The approval is decided or the payout / investment is rejected."""
    if approval.decision != flow.model.DECISION_PENDING:
        return True
    return flow.approvals_of(parent.pk).filter(decision=flow.model.DECISION_REJECTED).exists()


def _route_after_ack(model: type, parent_pk: int) -> None:
    flow = FLOWS_BY_MODEL[model]
    parent = flow.parent_model.objects.filter(pk=parent_pk).first()
    if parent is not None:
        flow.route(**{flow.parent_attr: parent})


def _confirm_finished_chain(flow: CardFlow, parent) -> None:
    """Confirm the payout / investment when no approval is left to decide (the caller ruled out a rejection).

    Runs in the transaction of the ack: when a confirmation signal fails (cash revenue, schedule),
    the step stays PENDING without a card and the delivery is repeated instead of the record being
    left unconfirmed with nobody to finish it.
    """
    if parent.confirmed or flow.approvals_of(parent.pk).filter(decision=flow.model.DECISION_PENDING).exists():
        return
    parent.confirmed = True
    parent.save(update_fields=["confirmed"])


def _ack_notification_and_route(flow: CardFlow, *, parent, approval) -> None:
    """A delivered notification card approves its step; the last card of the step moves the chain on."""
    if approval.step_type != flow.notification_step_type:
        return
    flow.model.objects.filter(pk=approval.pk, decision=flow.model.DECISION_PENDING).update(
        decision=flow.model.DECISION_APPROVED,
        decided_at=timezone.now(),
    )
    step_is_open = (
        flow.approvals_of(parent.pk).filter(step=approval.step, decision=flow.model.DECISION_PENDING).exists()
    )
    if not step_is_open:
        _confirm_finished_chain(flow, parent)
        transaction.on_commit(partial(_route_after_ack, flow.model, parent.pk), robust=True)


def _deactivate_stale_card(model: type, approval_pk: int, message_pk: int) -> None:
    """Drop the buttons of a card that came too late. Errors are logged, never raised."""
    try:
        flow = FLOWS_BY_MODEL[model]
        approval = (
            model.objects.select_related(flow.parent_attr, f"{flow.parent_attr}__tenant", "approver_user")
            .filter(pk=approval_pk)
            .first()
        )
        message = TelegramMessage.objects.filter(pk=message_pk).first()
        if approval is None or message is None:
            return
        if approval.telegram_message_id != message.pk and _same_chat_message(approval.telegram_message_id, message):
            # The live card of the approval is this very chat message: its buttons stay.
            return
        parent = getattr(approval, flow.parent_attr)
        text, _buttons = flow.render(parent=parent, approval=approval)
        TelegramDispatcher(parent.tenant).deactivate(
            message,
            action=get_requests_messaging_gateway_settings(tenant=parent.tenant).edit_action,
            text=text,
            recipient_id=message.recipient_id,
            approval_id=approval.pk,
            request_id=parent.pk,
        )
    except Exception:
        logger.exception(
            "stale invest approval card: deactivation failed approval_id=%s telegram_message_id=%s",
            approval_pk,
            message_pk,
        )


def _mark_stale(flow: CardFlow, *, approval, telegram_message: TelegramMessage) -> str:
    logger.info(
        "stale invest approval card kind=%s approval_id=%s message_id=%s",
        flow.kind,
        approval.pk,
        telegram_message.message_id,
    )
    transaction.on_commit(
        partial(_deactivate_stale_card, flow.model, approval.pk, telegram_message.pk), robust=True
    )
    return BIND_STALE


def bind_card(flow: CardFlow, approval, telegram_message: TelegramMessage) -> str:
    """Link a delivered card to its approval; a notification step is approved and routed on."""
    with transaction.atomic():
        parent, locked = _lock_parent_and_approval(flow, approval)
        stale = _is_stale(flow, parent=parent, approval=locked)
        if _same_chat_message(locked.telegram_message_id, telegram_message):
            result = BIND_ALREADY
        elif locked.telegram_message_id is not None or stale:
            return _mark_stale(flow, approval=locked, telegram_message=telegram_message)
        else:
            locked.telegram_message = telegram_message
            locked.save(update_fields=["telegram_message"])
            result = BIND_BOUND
        if not stale:
            _ack_notification_and_route(flow, parent=parent, approval=locked)
        return result


def used_resend_attempts(message: TelegramMessage | None) -> int:
    """Resends made before this card plus the keyed attempts on it, delivered or not.

    History rows without an idempotency_key are resends of the old in-place path: the delivered
    ones are already in ``resend_count``, the refused ones never used up an attempt.
    """
    if message is None:
        return 0
    keyed = TelegramMessageHistory.objects.filter(
        telegram_message=message,
        action=TelegramMessageHistory.ACTION_RESEND_NEW,
        request_payload__has_key="idempotency_key",
    ).count()
    return message.resend_count + keyed


def _buttons_dropped(message: TelegramMessage) -> bool:
    """The last successful send or edit of this chat message left it without buttons."""
    last = (
        TelegramMessageHistory.objects.filter(
            telegram_message=message,
            message_id=message.message_id,
            success=True,
            action__in=_ACTIONS_THAT_SET_BUTTONS,
        )
        .order_by("-created_at", "-id")
        .first()
    )
    return last is not None and not last.buttons


def bind_resend(flow: CardFlow, approval, telegram_message: TelegramMessage) -> str:
    """Move the approval to the card of a manual resend; the resend counters move with it.

    Every attempt made on the previous card is carried over, so an attempt still queued in the
    gateway keeps counting toward the limit after another one is bound. The previous card loses its
    buttons if it still has them (two queued resends arrived one after the other).
    """
    with transaction.atomic():
        parent, locked = _lock_parent_and_approval(flow, approval)
        if _same_chat_message(locked.telegram_message_id, telegram_message):
            return BIND_ALREADY
        if _is_stale(flow, parent=parent, approval=locked):
            return _mark_stale(flow, approval=locked, telegram_message=telegram_message)
        previous = locked.telegram_message
        TelegramMessage.objects.filter(pk=telegram_message.pk).update(
            resend_count=used_resend_attempts(previous),
            last_resend_at=timezone.now(),
        )
        locked.telegram_message = telegram_message
        locked.save(update_fields=["telegram_message"])
        if previous is not None and not _buttons_dropped(previous):
            transaction.on_commit(
                partial(_deactivate_stale_card, flow.model, locked.pk, previous.pk), robust=True
            )
        return BIND_BOUND


def adopt_pressed_resend(flow: CardFlow, approval, *, recipient_id: str | None, message_id: int) -> bool:
    """Bind the card of a queued resend by its button press, before the reconcile job knows its message_id.

    The caller has already checked the chat, the user and that the approver is active. The gateway
    gave no message_id for the queued card, so the press is trusted when a resend of this approval
    to this chat is still open in the journal and the message is newer than the bound card.
    """
    with transaction.atomic():
        parent, locked = _lock_parent_and_approval(flow, approval)
        current = locked.telegram_message
        if current is None or message_id <= current.message_id or _is_stale(flow, parent=parent, approval=locked):
            return False
        delivery = (
            TelegramDelivery.objects.select_related("tenant")
            .filter(
                tenant_id=parent.tenant_id,
                binder=flow.resend_binder,
                link_object_id=str(locked.pk),
                recipient_id=str(recipient_id or ""),
                status__in=(TelegramDelivery.STATUS_QUEUED, TelegramDelivery.STATUS_FAILED_TEMPORARY),
            )
            .order_by("pk")
            .first()
        )
        if delivery is None:
            return False
        logger.info(
            "invest approval card bound by its button press kind=%s approval_id=%s message_id=%s",
            flow.kind,
            locked.pk,
            message_id,
        )
        return bind_resend(flow, locked, store_pressed_message(delivery, message_id=message_id)) != BIND_STALE


def bind_invest_return_card(approval, telegram_message: TelegramMessage) -> str:
    return bind_card(INVEST_RETURN_FLOW, approval, telegram_message)


def bind_invest_return_resend(approval, telegram_message: TelegramMessage) -> str:
    return bind_resend(INVEST_RETURN_FLOW, approval, telegram_message)


def bind_project_investment_card(approval, telegram_message: TelegramMessage) -> str:
    return bind_card(PROJECT_INVESTMENT_FLOW, approval, telegram_message)


def bind_project_investment_resend(approval, telegram_message: TelegramMessage) -> str:
    return bind_resend(PROJECT_INVESTMENT_FLOW, approval, telegram_message)
