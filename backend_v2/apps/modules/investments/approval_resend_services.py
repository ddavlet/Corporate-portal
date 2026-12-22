"""Переотправка Telegram-карточек согласования вложений и выплат.

Повторяет `telegram_approvals.services.resend_approval_card` для заявок на расходы: проверки и
счётчик попыток — под короткой блокировкой, затем вне транзакции старая карточка деактивируется
и отправляется новая со своим ключом; binder переводит согласование на новую запись TelegramMessage.
"""
from __future__ import annotations

import datetime
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import Throttled, ValidationError

from apps.modules.investments.approval_card_flow import (
    FLOWS_BY_MODEL,
    INVEST_RETURN_FLOW,
    PROJECT_INVESTMENT_FLOW,
    CardFlow,
    recipient_may_get_card,
    send_unsent_card,
    unsent_cards,
)
from apps.modules.investments.models import (
    InvestmentApprovalConfigStep,
    InvestmentProjectApprovalConfigStep,
)
from apps.modules.investments.telegram_binders import bind_resend, used_resend_attempts
from apps.modules.requests.integration_settings import get_requests_messaging_gateway_settings
from apps.modules.telegram_approvals.binders import BIND_STALE
from apps.modules.telegram_approvals.delivery_keys import approval_resend_key, key_base
from apps.modules.telegram_approvals.models import TelegramDelivery, TelegramMessage
from apps.modules.telegram_approvals.services import (
    RESEND_COOLDOWN_SECONDS,
    RESEND_MAX,
    TelegramDispatcher,
    approval_card_delivery_key,
    blocking_delivery,
    resend_history_count,
)
from apps.tenants.actor_access import INACTIVE_TENANT_ACTOR_DETAIL

_NOTIFICATION_STEP_TYPES = {
    InvestmentApprovalConfigStep.STEP_TYPE_NOTIFICATION,
    InvestmentProjectApprovalConfigStep.STEP_TYPE_NOTIFICATION,
}

DECIDED_ERROR = "Согласование уже завершено."
LIMIT_ERROR = f"Достигнут лимит переотправок ({RESEND_MAX})."
STEP_NOT_CURRENT_ERROR = "Шаг этого согласования ещё не наступил — карточка отправится сама."


@dataclass(frozen=True)
class CardResendResult:
    """Accepted resend. ``pending``: the gateway took the card, its message_id comes later (do not
    repeat); ``telegram_message`` is then the previous card, or None for a first send."""

    telegram_message: TelegramMessage | None
    pending: bool = False


def _unsent_card_is_due(*, flow: CardFlow, approval) -> bool:
    """The first send failed (e.g. Telegram "chat not found") and this approval's step is now current."""
    return unsent_cards(flow=flow, parent=getattr(approval, flow.parent_attr)).filter(pk=approval.pk).exists()


def _manual_retries(key: str):
    """Permanently failed first sends of the card that were closed to send it again (queryset)."""
    return TelegramDelivery.objects.filter(key_base=key_base(key), status=TelegramDelivery.STATUS_RESOLVED)


def _unsent_card_refusal(*, flow: CardFlow, approval) -> str | None:
    """Why the first card of the approval cannot be sent by the button, or None when it can."""
    if not _unsent_card_is_due(flow=flow, approval=approval):
        return STEP_NOT_CURRENT_ERROR
    if not recipient_may_get_card(flow=flow, approval=approval):
        return INACTIVE_TENANT_ACTOR_DETAIL
    key = approval_card_delivery_key(approval, tenant_id=approval.tenant_id, kind=flow.kind)
    blocker = blocking_delivery(key=key)
    if (
        blocker is not None
        and blocker.status == TelegramDelivery.STATUS_FAILED_PERMANENT
        and _manual_retries(key).count() >= RESEND_MAX
    ):
        return LIMIT_ERROR
    return None


def approval_can_resend(approval) -> bool:
    """Pending, resend limit not reached: the same count the resend itself checks.

    A card whose first send failed can be sent from the same button once its step is current.
    """
    if approval.decision != approval.DECISION_PENDING:
        return False
    if approval.step_type in _NOTIFICATION_STEP_TYPES:
        return False
    tm = approval.telegram_message if approval.telegram_message_id else None
    if tm is None:
        flow = FLOWS_BY_MODEL.get(type(approval))
        return flow is not None and _unsent_card_refusal(flow=flow, approval=approval) is None
    return used_resend_attempts(tm) < RESEND_MAX


def _ensure_cooldown_is_over(last_attempt_at, *, now) -> None:
    if last_attempt_at is None:
        return
    elapsed = (now - last_attempt_at).total_seconds()
    if elapsed < RESEND_COOLDOWN_SECONDS:
        raise Throttled(wait=int(RESEND_COOLDOWN_SECONDS - elapsed) + 1)


def approval_resend_available_at(approval):
    tm = approval.telegram_message if approval.telegram_message_id else None
    if tm is None or tm.last_resend_at is None:
        return None
    available = tm.last_resend_at + datetime.timedelta(seconds=RESEND_COOLDOWN_SECONDS)
    if available <= timezone.now():
        return None
    return available


def _resend(*, flow: CardFlow, tenant, approval_pk: int, actor_user) -> CardResendResult | None:
    """None on a refusal of the gateway; the resend_old / resend_new history rows stay committed."""
    with transaction.atomic():
        approval = (
            flow.model.objects.select_for_update(of=("self",))
            .select_related("telegram_message", "tenant", flow.parent_attr, "approver_user")
            .filter(pk=approval_pk, tenant=tenant)
            .first()
        )
        if approval is None:
            raise ValidationError({"approval_id": "Согласование не найдено."})

        if approval.decision != approval.DECISION_PENDING:
            raise ValidationError({"detail": DECIDED_ERROR})
        if approval.step_type in _NOTIFICATION_STEP_TYPES:
            raise ValidationError({"detail": "Уведомления не переотправляются."})

        tm = approval.telegram_message
        if tm is not None:
            # Every attempt on this card counts: a queued one is repeated by the reconcile job and may arrive.
            if used_resend_attempts(tm) >= RESEND_MAX:
                raise ValidationError({"detail": LIMIT_ERROR})

            now = timezone.now()
            _ensure_cooldown_is_over(tm.last_resend_at, now=now)

            # The cooldown starts with the attempt: HTTP runs after this lock is released.
            TelegramMessage.objects.filter(pk=tm.pk).update(last_resend_at=now)
            text, buttons = flow.render(parent=getattr(approval, flow.parent_attr), approval=approval)
            key = approval_resend_key(
                approval.tenant_id, approval.pk, tm.pk, resend_history_count(tm) + 1, kind=flow.kind
            )

    if tm is None:
        return _send_unsent(flow=flow, approval=approval)

    settings_obj = get_requests_messaging_gateway_settings(tenant=approval.tenant)
    outcome = TelegramDispatcher(approval.tenant).deliver_resend(
        tm,
        action_deactivate=settings_obj.edit_action,
        action_send=settings_obj.send_action,
        text=text,
        idempotency_key=key,
        kind=flow.kind,
        binder=flow.resend_binder,
        link=approval,
        buttons=buttons,
        approval_id=approval.pk,
        request_id=flow.parent_id(approval),
        actor_user=actor_user,
    )
    if not outcome.accepted:
        return None
    if not outcome.delivered:
        tm.refresh_from_db()
        return CardResendResult(telegram_message=tm, pending=True)
    if bind_resend(flow, approval, outcome.telegram_message) == BIND_STALE:
        raise ValidationError({"detail": DECIDED_ERROR})
    outcome.telegram_message.refresh_from_db()
    return CardResendResult(telegram_message=outcome.telegram_message)


def _send_unsent(*, flow: CardFlow, approval) -> CardResendResult | None:
    with transaction.atomic():
        # Serializes concurrent presses: each of them counts the retries of the others.
        flow.model.objects.select_for_update(of=("self",)).get(pk=approval.pk)
        refusal = _unsent_card_refusal(flow=flow, approval=approval)
        if refusal is not None:
            raise ValidationError({"detail": refusal})
        key = approval_card_delivery_key(approval, tenant_id=approval.tenant_id, kind=flow.kind)
        blocker = blocking_delivery(key=key)
        if blocker is not None and blocker.status != TelegramDelivery.STATUS_FAILED_PERMANENT:
            # The first card is still on its way: a second one would be a duplicate.
            return CardResendResult(telegram_message=None, pending=True)
        if blocker is not None:
            # The gateway never repeats a failed key. The person asked to send again, so the failed row
            # is closed and the card goes out with the next key generation. The failure may be
            # ambiguous (the card is in the chat), hence the same limit and pause as for resends.
            now = timezone.now()
            last_retry_at = _manual_retries(key).order_by("-updated_at").values_list("updated_at", flat=True).first()
            _ensure_cooldown_is_over(last_retry_at, now=now)
            TelegramDelivery.objects.filter(pk=blocker.pk, status=TelegramDelivery.STATUS_FAILED_PERMANENT).update(
                status=TelegramDelivery.STATUS_RESOLVED, updated_at=now
            )
    outcome = send_unsent_card(flow=flow, approval=approval)
    if outcome is not None and not outcome.accepted:
        return None
    approval.refresh_from_db(fields=["telegram_message", "decision"])
    message = approval.telegram_message
    if message is None and approval.decision != approval.DECISION_PENDING:
        raise ValidationError({"detail": DECIDED_ERROR})
    return CardResendResult(telegram_message=message, pending=message is None)


def resend_project_investment_approval_card(*, tenant, approval_pk: int, actor_user) -> CardResendResult | None:
    return _resend(flow=PROJECT_INVESTMENT_FLOW, tenant=tenant, approval_pk=approval_pk, actor_user=actor_user)


def resend_invest_return_approval_card(*, tenant, approval_pk: int, actor_user) -> CardResendResult | None:
    return _resend(flow=INVEST_RETURN_FLOW, tenant=tenant, approval_pk=approval_pk, actor_user=actor_user)
