"""
Binders of delivered request approval cards (``TelegramDelivery.binder``).

A binder links a TelegramMessage that came back from tg-gateway to its approval. It runs right
after a send answered 200 (``dispatch_pending_approvals``, ``resend_approval_card``) and from the
reconcile job for a card the gateway queued (202) and delivered later, so it must be idempotent.
Signature: ``binder(link_object, telegram_message) -> str`` (``bound`` / ``stale`` / ``already``).

A card that arrives after its approval was decided, after the approval got another card, or after
the request was rejected or paid is stale: it is not linked and its buttons are dropped.
HTTP (deactivation, next step) runs only after commit, never under the row locks.
"""

from __future__ import annotations

import logging
from functools import partial

from django.db import transaction
from django.utils import timezone

from apps.modules.requests.integration_settings import get_requests_messaging_gateway_settings
from apps.modules.requests.models import Approval, Request
from apps.modules.telegram_approvals.formatter import build_approval_message
from apps.modules.telegram_approvals.models import TelegramMessage
from apps.modules.telegram_approvals.services import TelegramDispatcher

logger = logging.getLogger(__name__)

BIND_BOUND = "bound"
BIND_STALE = "stale"
BIND_ALREADY = "already"

_CLOSED_STATUSES = (Request.STATUS_REJECTED, Request.STATUS_PAYED)


def _lock_request_and_approval(approval: Approval) -> tuple[Request, Approval]:
    """Request first, then approval: the order every decision path takes."""
    request_obj = Request.all_objects.select_for_update(of=("self",)).get(pk=approval.request_id)
    locked = Approval.objects.select_for_update(of=("self",)).get(pk=approval.pk)
    return request_obj, locked


def _is_stale(*, request_obj: Request, approval: Approval) -> bool:
    return (
        approval.decision != Approval.DECISION_PENDING
        or request_obj.status in _CLOSED_STATUSES
        or request_obj.status == Request.STATUS_DELETED
    )


def _auto_ack_notification_approval(approval: Approval) -> bool:
    """A notification step is approved as soon as its card is delivered."""
    return bool(
        Approval.objects.filter(pk=approval.pk, decision=Approval.DECISION_PENDING).update(
            decision=Approval.DECISION_APPROVED,
            decided_at=timezone.now(),
        )
    )


def _route_after_ack(request_pk: int) -> None:
    from apps.modules.requests.approval_workflow import route_request_approvals

    request_obj = Request.objects.filter(pk=request_pk).first()
    if request_obj is not None:
        route_request_approvals(request_obj=request_obj)


def _ack_notification_and_route(*, request_obj: Request, approval: Approval) -> None:
    """Approve a delivered notification card and send the next step after commit."""
    from apps.modules.requests.approval_workflow import _recalculate_request_status

    if approval.step_type != Approval.STEP_TYPE_NOTIFICATION or approval.decision != Approval.DECISION_PENDING:
        return
    if not _auto_ack_notification_approval(approval):
        return
    _recalculate_request_status(request_obj)
    transaction.on_commit(partial(_route_after_ack, request_obj.pk), robust=True)


def _same_chat_message(bound_pk: int | None, telegram_message: TelegramMessage) -> bool:
    """True when the bound card is the same Telegram message stored twice (a race of two senders
    of one key both persisting the 200 answer): same chat and message_id, another row."""
    if bound_pk is None:
        return False
    if bound_pk == telegram_message.pk:
        return True
    return TelegramMessage.objects.filter(
        pk=bound_pk,
        recipient_id=telegram_message.recipient_id,
        message_id=telegram_message.message_id,
    ).exists()


def _deactivate_stale_card(approval_pk: int, message_pk: int) -> None:
    """Drop the buttons of a card that came too late. Errors are logged, never raised."""
    try:
        approval = (
            Approval.objects.select_related("request", "request__tenant", "approver_user")
            .filter(pk=approval_pk)
            .first()
        )
        message = TelegramMessage.objects.filter(pk=message_pk).first()
        if approval is None or message is None:
            return
        if approval.telegram_message_id != message.pk and _same_chat_message(approval.telegram_message_id, message):
            # The live card of the approval is this very chat message: its buttons stay.
            return
        request_obj = approval.request
        TelegramDispatcher(request_obj.tenant).deactivate(
            message,
            action=get_requests_messaging_gateway_settings(tenant=request_obj.tenant).edit_action,
            text=build_approval_message(request_obj=request_obj, approval=approval),
            recipient_id=message.recipient_id,
            approval_id=approval.pk,
            request_id=request_obj.pk,
        )
    except Exception:
        logger.exception(
            "stale approval card: deactivation failed approval_id=%s telegram_message_id=%s",
            approval_pk,
            message_pk,
        )


def _mark_stale(*, approval: Approval, telegram_message: TelegramMessage) -> str:
    logger.info(
        "stale approval card approval_id=%s message_id=%s telegram_message_id=%s",
        approval.pk,
        telegram_message.message_id,
        telegram_message.pk,
    )
    transaction.on_commit(partial(_deactivate_stale_card, approval.pk, telegram_message.pk), robust=True)
    return BIND_STALE


def bind_approval_card(approval: Approval, telegram_message: TelegramMessage) -> str:
    """Link a delivered card to its approval; a notification step is approved and routed on."""
    with transaction.atomic():
        request_obj, locked = _lock_request_and_approval(approval)
        if _same_chat_message(locked.telegram_message_id, telegram_message):
            result = BIND_ALREADY
        elif locked.telegram_message_id is not None or _is_stale(request_obj=request_obj, approval=locked):
            return _mark_stale(approval=locked, telegram_message=telegram_message)
        else:
            locked.telegram_message = telegram_message
            locked.save(update_fields=["telegram_message"])
            result = BIND_BOUND
        if not _is_stale(request_obj=request_obj, approval=locked):
            _ack_notification_and_route(request_obj=request_obj, approval=locked)
        return result


def bind_resend_card(approval: Approval, telegram_message: TelegramMessage) -> str:
    """Move the approval to the card of a manual resend; the resend counters move with it."""
    with transaction.atomic():
        request_obj, locked = _lock_request_and_approval(approval)
        if _same_chat_message(locked.telegram_message_id, telegram_message):
            return BIND_ALREADY
        if _is_stale(request_obj=request_obj, approval=locked):
            return _mark_stale(approval=locked, telegram_message=telegram_message)
        previous = TelegramMessage.objects.filter(pk=locked.telegram_message_id).first()
        TelegramMessage.objects.filter(pk=telegram_message.pk).update(
            resend_count=(previous.resend_count if previous is not None else 0) + 1,
            last_resend_at=timezone.now(),
        )
        locked.telegram_message = telegram_message
        locked.save(update_fields=["telegram_message"])
        return BIND_BOUND
