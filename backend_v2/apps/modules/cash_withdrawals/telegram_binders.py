"""Binders of delivered cash-withdrawal messages (``TelegramDelivery.binder``), see telegram_approvals.binders."""

from __future__ import annotations

from functools import partial

from django.db import transaction

from apps.modules.cash_withdrawals.models import CashWithdrawalMessage, CashWithdrawalReceipt
from apps.modules.telegram_approvals.binders import BIND_ALREADY, BIND_BOUND


def _bind(receipt, telegram_message, *, kind: str) -> tuple[CashWithdrawalReceipt, str]:
    """Create the CashWithdrawalMessage once per chat message, under the lock of the receipt."""
    locked = CashWithdrawalReceipt.objects.select_for_update(of=("self",)).get(pk=receipt.pk)
    exists = locked.messages.filter(
        kind=kind,
        telegram_message__recipient_id=telegram_message.recipient_id,
        telegram_message__message_id=telegram_message.message_id,
    ).exists()
    if exists:
        return locked, BIND_ALREADY
    CashWithdrawalMessage.objects.create(receipt=locked, telegram_message=telegram_message, kind=kind)
    return locked, BIND_BOUND


def bind_receipt_card(receipt, telegram_message) -> str:
    """Record the card; when the receipt was closed meanwhile, its button is dropped after commit."""
    from apps.modules.cash_withdrawals.services import _refresh_cards_safely

    with transaction.atomic():
        locked, result = _bind(receipt, telegram_message, kind=CashWithdrawalMessage.Kind.CARD)
        if result == BIND_BOUND and locked.status != CashWithdrawalReceipt.Status.PENDING:
            transaction.on_commit(partial(_refresh_cards_safely, locked.pk), robust=True)
    return result


def bind_receipt_alert(receipt, telegram_message) -> str:
    with transaction.atomic():
        return _bind(receipt, telegram_message, kind=CashWithdrawalMessage.Kind.ALERT)[1]
