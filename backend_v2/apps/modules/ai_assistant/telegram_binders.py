"""Binder of a delivered confirmation message (``TelegramDelivery.binder``), see telegram_approvals.binders."""

from __future__ import annotations

import logging
from functools import partial

from django.db import transaction
from django.utils import timezone

from apps.modules.requests.integration_settings import get_requests_messaging_gateway_settings
from apps.modules.telegram_approvals.binders import (
    BIND_ALREADY,
    BIND_BOUND,
    BIND_STALE,
    _same_chat_message,
    store_pressed_message,
)
from apps.modules.telegram_approvals.delivery_keys import make_delivery_key
from apps.modules.telegram_approvals.models import TelegramDelivery, TelegramMessage, TelegramMessageHistory
from apps.modules.telegram_approvals.services import TelegramDispatcher

from .chain import add_node
from .models import ChainNode, PendingConfirmation
from .telegram_out import CONFIRMATION_KIND

logger = logging.getLogger(__name__)


def _sent_content(message: TelegramMessage) -> tuple[str, int | None]:
    """(text, reply_to_message_id) of the message as it was sent."""
    row = (
        TelegramMessageHistory.objects.filter(
            telegram_message=message, action=TelegramMessageHistory.ACTION_SEND, success=True
        )
        .order_by("pk")
        .first()
    )
    if row is None:
        return "", None
    return row.text, (row.request_payload or {}).get("reply_to_message_id")


def _drop_buttons(tenant_pk: int, message_pk: int) -> None:
    """Late confirmation: nothing to confirm any more. Errors are logged, never raised."""
    from .callbacks import EXPIRED_TEXT

    try:
        message = TelegramMessage.objects.select_related("tenant").filter(pk=message_pk, tenant_id=tenant_pk).first()
        if message is None:
            return
        TelegramDispatcher(message.tenant).deactivate(
            message,
            action=get_requests_messaging_gateway_settings(tenant=message.tenant).edit_action,
            text=EXPIRED_TEXT,
        )
    except Exception:
        logger.exception("ai_assistant: late confirmation was not deactivated telegram_message_id=%s", message_pk)


def bind_confirmation(pending: PendingConfirmation, telegram_message: TelegramMessage) -> str:
    """Link the message with the buttons and add its chain node; a late one loses its buttons."""
    now = timezone.now()
    with transaction.atomic():
        locked = (
            PendingConfirmation.objects.select_for_update(of=("self",)).select_related("tenant").get(pk=pending.pk)
        )
        if _same_chat_message(locked.confirmation_message_id, telegram_message):
            return BIND_ALREADY
        if locked.status == PendingConfirmation.STATUS_PENDING and now > locked.expires_at:
            locked.status = PendingConfirmation.STATUS_EXPIRED
            locked.resolved_at = now
            locked.save(update_fields=["status", "resolved_at"])
        if locked.status != PendingConfirmation.STATUS_PENDING or locked.confirmation_message_id is not None:
            transaction.on_commit(partial(_drop_buttons, locked.tenant_id, telegram_message.pk), robust=True)
            return BIND_STALE
        locked.confirmation_message = telegram_message
        locked.save(update_fields=["confirmation_message"])
        text, reply_to = _sent_content(telegram_message)
        add_node(
            tenant=locked.tenant,
            chat_id=locked.chat_id,
            message_id=telegram_message.message_id,
            parent_message_id=reply_to or locked.origin_message_id,
            kind=ChainNode.KIND_BOT_AGENT,
            text=text,
            agent_messages=None,
        )
        return BIND_BOUND


def adopt_pressed_confirmation(
    *, pending_id: int, chat_id: str, presser: int, message_id: int
) -> PendingConfirmation | None:
    """Bind a queued confirmation by the requester's button press, before the reconcile job does.

    None when there is nothing to adopt: closed, already bound, another chat or presser, or no
    journal row with the text (the send is still in progress).
    """
    with transaction.atomic():
        pending = (
            PendingConfirmation.objects.select_for_update(of=("self",))
            .filter(
                pk=pending_id,
                chat_id=chat_id,
                requester_tg_id=presser,
                status=PendingConfirmation.STATUS_PENDING,
                confirmation_message__isnull=True,
            )
            .first()
        )
        if pending is None:
            return None
        delivery = (
            TelegramDelivery.objects.select_related("tenant")
            .filter(
                tenant_id=pending.tenant_id,
                idempotency_key=make_delivery_key(pending.tenant_id, CONFIRMATION_KIND, pending.pk),
            )
            .first()
        )
        if delivery is None or not (delivery.payload or {}).get("text"):
            return None
        message = store_pressed_message(delivery, message_id=message_id)
        if bind_confirmation(pending, message) == BIND_STALE:
            return None
    logger.info("ai_assistant: confirmation %s bound by its button press", pending_id)
    return PendingConfirmation.objects.select_related("tenant", "confirmation_message").get(pk=pending_id)
