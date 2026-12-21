"""All tg-gateway I/O for cash-withdrawal receipts. Failures are logged, never raised."""

from __future__ import annotations

import logging

from django.contrib.auth import get_user_model

from apps.modules.cash_withdrawals import formatter
from apps.modules.cash_withdrawals.models import CashWithdrawalMessage
from apps.modules.requests.integration_settings import get_requests_messaging_gateway_settings
from apps.modules.telegram_approvals.delivery_keys import make_delivery_key, new_event_nonce
from apps.modules.telegram_approvals.services import DeliveryOutcome, TelegramDispatcher
from apps.tenants.models import TenantMembership

logger = logging.getLogger(__name__)
User = get_user_model()

CARD_KIND = "cash-wd-card"
ALERT_KIND = "cash-wd-alert"
REPLY_KIND = "cash-wd-reply"
CARD_BINDER = "apps.modules.cash_withdrawals.telegram_binders.bind_receipt_card"
ALERT_BINDER = "apps.modules.cash_withdrawals.telegram_binders.bind_receipt_alert"
ROUND_INITIAL = "initial"


def _active_member_ids(tenant_id: int) -> set[int]:
    return set(
        TenantMembership.objects.filter(tenant_id=tenant_id, is_active=True).values_list("user_id", flat=True)
    )


def confirmer_users(config) -> list:
    member_ids = _active_member_ids(config.tenant_id)
    users = User.objects.filter(cash_withdrawal_confirmer_rows__config=config, is_active=True).order_by("id")
    return [u for u in users if u.id in member_ids]


def alert_users(config) -> list:
    member_ids = _active_member_ids(config.tenant_id)
    users = User.objects.filter(cash_withdrawal_alert_rows__config=config, is_active=True).order_by("id")
    return [u for u in users if u.id in member_ids]


def _targets(*, chat, users) -> list[tuple[str, int | None]]:
    """Group chat when configured and active, otherwise each user's personal chat."""
    if chat is not None and chat.is_active:
        return [(str(chat.chat_id), None)]
    return [(str(u.telegram_chat_id), u.telegram_from_id) for u in users if u.telegram_chat_id]


def _send(
    *,
    tenant,
    recipient_id: str,
    external_user_id,
    text: str,
    buttons,
    request_id,
    kind: str,
    key_parts: tuple,
    link=None,
    binder: str = "",
) -> DeliveryOutcome | None:
    """Outcome of one keyed send; None when it failed before reaching the gateway (logged)."""
    settings_obj = get_requests_messaging_gateway_settings(tenant=tenant)
    try:
        return TelegramDispatcher(tenant).deliver(
            action=settings_obj.send_action,
            recipient_id=recipient_id,
            text=text,
            idempotency_key=make_delivery_key(tenant.pk, kind, *key_parts),
            kind=kind,
            buttons=buttons,
            link=link,
            binder=binder,
            external_user_id=external_user_id,
            request_id=request_id,
        )
    except Exception:
        logger.exception(
            "cash_withdrawals: send failed tenant_id=%s recipient=%s request_id=%s",
            getattr(tenant, "pk", None), recipient_id, request_id,
        )
        return None


def _bind(binder, *, receipt, telegram_message) -> None:
    try:
        binder(receipt, telegram_message)
    except Exception:
        # The message is in the chat: it still counts as accepted.
        logger.exception("cash_withdrawals: binding failed receipt_id=%s", receipt.pk)


def send_receipt_cards(receipt, *, round_key: str = ROUND_INITIAL) -> int:
    """Send the card to every recipient; returns how many the gateway accepted (sent or queued).

    ``round_key`` is a part of the idempotency key: the first cards go once per receipt, every
    admin re-send passes its own round.
    """
    from apps.modules.cash_withdrawals.telegram_binders import bind_receipt_card

    config = receipt.tenant.cash_withdrawal_config
    confirmers = confirmer_users(config)
    text = formatter.build_card_text(receipt=receipt, confirmers=confirmers)
    buttons = formatter.card_buttons(receipt)
    accepted = 0
    targets = _targets(chat=config.card_telegram_chat, users=confirmers)
    if not targets:
        logger.error("cash_withdrawals: no card recipients receipt_id=%s tenant_id=%s", receipt.pk, receipt.tenant_id)
    for recipient_id, external_user_id in targets:
        outcome = _send(
            tenant=receipt.tenant,
            recipient_id=recipient_id,
            external_user_id=external_user_id,
            text=text,
            buttons=buttons,
            request_id=receipt.request_id,
            kind=CARD_KIND,
            key_parts=(receipt.pk, "to", recipient_id, round_key),
            link=receipt,
            binder=CARD_BINDER,
        )
        if outcome is None or not outcome.accepted:
            logger.error("cash_withdrawals: card not delivered receipt_id=%s recipient=%s", receipt.pk, recipient_id)
            continue
        accepted += 1
        if outcome.delivered:
            _bind(bind_receipt_card, receipt=receipt, telegram_message=outcome.telegram_message)
    return accepted


def refresh_receipt_cards(receipt) -> int:
    """Re-render every card of the receipt; non-pending cards lose the button."""
    from apps.modules.cash_withdrawals.models import CashWithdrawalReceipt

    config = receipt.tenant.cash_withdrawal_config
    text = formatter.build_card_text(receipt=receipt, confirmers=confirmer_users(config))
    edit_action = get_requests_messaging_gateway_settings(tenant=receipt.tenant).edit_action
    dispatcher = TelegramDispatcher(receipt.tenant)
    updated = 0
    rows = receipt.messages.filter(kind=CashWithdrawalMessage.Kind.CARD).select_related("telegram_message")
    for row in rows:
        try:
            if receipt.status == CashWithdrawalReceipt.Status.PENDING:
                result = dispatcher.edit(
                    row.telegram_message, action=edit_action, text=text, buttons=formatter.card_buttons(receipt)
                )
            else:
                result = dispatcher.deactivate(row.telegram_message, action=edit_action, text=text)
        except Exception:
            logger.exception("cash_withdrawals: card refresh failed receipt_id=%s message_row=%s", receipt.pk, row.pk)
            continue
        if result is None:
            logger.error("cash_withdrawals: card refresh not delivered receipt_id=%s message_row=%s", receipt.pk, row.pk)
            continue
        updated += 1
    return updated


def send_to_alert_recipients(*, config, text: str, request_id=None) -> int:
    """Returns how many recipients the gateway accepted the message for."""
    accepted = 0
    nonce = new_event_nonce()
    for recipient_id, external_user_id in _targets(chat=config.alert_telegram_chat, users=alert_users(config)):
        outcome = _send(
            tenant=config.tenant,
            recipient_id=recipient_id,
            external_user_id=external_user_id,
            text=text,
            buttons=[],
            request_id=request_id,
            kind=ALERT_KIND,
            key_parts=("to", recipient_id, nonce),
        )
        if outcome is not None and outcome.accepted:
            accepted += 1
    return accepted


def send_alert(*, receipt, config, days: int) -> int:
    """Returns how many recipients the gateway accepted the alert for (a queued one will arrive too)."""
    from apps.modules.cash_withdrawals.telegram_binders import bind_receipt_alert

    text = formatter.build_alert_text(receipt=receipt, days=days, responsible=confirmer_users(config))
    accepted = 0
    nonce = new_event_nonce()
    for recipient_id, external_user_id in _targets(chat=config.alert_telegram_chat, users=alert_users(config)):
        outcome = _send(
            tenant=receipt.tenant,
            recipient_id=recipient_id,
            external_user_id=external_user_id,
            text=text,
            buttons=[],
            request_id=receipt.request_id,
            kind=ALERT_KIND,
            key_parts=(receipt.pk, "to", recipient_id, nonce),
            link=receipt,
            binder=ALERT_BINDER,
        )
        if outcome is None or not outcome.accepted:
            continue
        accepted += 1
        if outcome.delivered:
            _bind(bind_receipt_alert, receipt=receipt, telegram_message=outcome.telegram_message)
    return accepted


def _reply(*, tenant, recipient_id, text: str) -> None:
    if not recipient_id:
        return
    _send(
        tenant=tenant,
        recipient_id=str(recipient_id),
        external_user_id=None,
        text=text,
        buttons=[],
        request_id=None,
        kind=REPLY_KIND,
        key_parts=(new_event_nonce(),),
    )


def reply_denied(*, tenant, recipient_id) -> None:
    _reply(tenant=tenant, recipient_id=recipient_id, text=formatter.DENIED_TEXT)


def reply_failed(*, tenant, recipient_id) -> None:
    _reply(tenant=tenant, recipient_id=recipient_id, text=formatter.FAILED_TEXT)
