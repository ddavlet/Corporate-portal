"""Telegram messages about auto-created «Платежная карта» requests (see card_expense_auto_requests).

Each user chosen in the card's CardExpenseAutoRequestConfig.notify_users gets a personal message with
a Mini App button to check the request (fix payment purpose, comment, confirm). Only the
import hook notifies; the backfill command does not.

Never raises into the import: DB work in its own savepoint, delivery after commit, every failure is
logged and recorded on the CardAutoRequestNotification row.
"""

from __future__ import annotations

import logging
from functools import partial
from html import escape

from django.db import transaction
from django.utils import timezone

from apps.modules.corporate_card.auto_request_config import user_display_name, wallet_label
from apps.modules.corporate_card.models import CardExpense, CardExpenseAutoRequestConfig
from apps.modules.requests.integration_settings import get_requests_messaging_gateway_settings
from apps.modules.requests.models import CardAutoRequestNotification, Request, RequestAttachment
from apps.modules.telegram_approvals.binders import BIND_BOUND, bind_status_record, settle_status_record
from apps.modules.telegram_approvals.delivery_keys import make_delivery_key
from apps.modules.telegram_approvals.miniapp_links import PORTAL_APP_SHORT_NAME, direct_link
from apps.modules.telegram_approvals.services import TelegramDispatcher
from apps.tenants.models import TenantMembership

logger = logging.getLogger(__name__)

START_PARAM_PREFIX = "autoreq_"
DESCRIPTION_MAX_LENGTH = 300
NO_TELEGRAM_ERROR = "У пользователя не привязан Telegram"
NO_MESSAGE_ID_ERROR = "Шлюз не вернул message_id"
DELIVERY_KIND = "card-auto-req"
BINDER = "apps.modules.requests.card_expense_auto_request_notify.bind_card_auto_request_notification"


def card_expense_for_request(request_obj) -> CardExpense | None:
    if request_obj.expense_ref_target != Request.EXPENSE_REF_TARGET_CARD or not request_obj.expense_ref_id:
        return None
    return (
        CardExpense.objects.select_related("wallet__corporate_card_account")
        .filter(pk=request_obj.expense_ref_id, tenant_id=request_obj.tenant_id)
        .first()
    )


def active_notify_users(config: CardExpenseAutoRequestConfig) -> list:
    """Configured users who are still active and active members of the tenant."""
    member_ids = TenantMembership.objects.filter(tenant_id=config.tenant_id, is_active=True).values_list(
        "user_id", flat=True
    )
    return list(config.notify_users.filter(is_active=True, id__in=member_ids).order_by("id"))


def _format_amount(value) -> str:
    if value is None:
        return "—"
    text = f"{value:,.2f}".replace(",", " ")
    return text[:-3] if text.endswith(".00") else text


def _local_date(value) -> str:
    if not value:
        return "—"
    return f"{timezone.localtime(value):%d.%m.%Y}"


def _vendor_name(request_obj) -> str:
    if request_obj.vendor_ref_id and request_obj.vendor_ref:
        return request_obj.vendor_ref.name
    return (request_obj.vendor or "").strip() or "не указан"


def _truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def review_line(*, reviewed_by=None, reviewed_at=None) -> str:
    if reviewed_by is None:
        return "Проверьте назначение платежа."
    when = f"{timezone.localtime(reviewed_at):%d.%m.%Y %H:%M}" if reviewed_at else ""
    return f"✅ Проверено: {escape(user_display_name(reviewed_by))}{', ' + when if when else ''}"


def build_card_auto_request_text(request_obj, *, reviewed_by=None, reviewed_at=None) -> str:
    expense = card_expense_for_request(request_obj)
    card = wallet_label(expense.wallet) if expense is not None and expense.wallet_id else "—"
    expense_date = _local_date(expense.expense_at) if expense is not None else "—"
    expense_ref = f"#{request_obj.expense_ref_id}" if request_obj.expense_ref_id else ""
    description = _truncate(request_obj.description or "", DESCRIPTION_MAX_LENGTH) or "—"
    return (
        f"<b>🤖 Автозаявка № {request_obj.pk}</b>\n"
        f"по расходу корпоративной карты {escape(expense_ref)}\n\n"
        f"<b>💰 Финансы</b>\n"
        f"• Сумма: {escape(_format_amount(request_obj.amount))} {escape(request_obj.currency or '')}\n"
        f"• Карта: {escape(card)}\n"
        f"• Дата расхода: {expense_date}\n"
        f"• Поставщик: {escape(_vendor_name(request_obj))}\n\n"
        f"<b>📌 Назначение</b>\n"
        f"• Назначение платежа: {escape(request_obj.payment_purpose or '—')}\n"
        f"• Описание: {escape(description)}\n"
        f"• Вложения: {RequestAttachment.objects.filter(request=request_obj).count()}\n\n"
        f"<b>⏱ Статус</b>\n"
        f"• Оплачено, создано автоматически\n\n"
        f"{review_line(reviewed_by=reviewed_by, reviewed_at=reviewed_at)}"
    )


def card_auto_request_buttons(request_obj) -> list:
    """URL button into the Mini App (Direct Link «portal»); none when the tenant bot has no username."""
    base = direct_link(request_obj.tenant, PORTAL_APP_SHORT_NAME)
    if not base:
        return []
    return [[{"label": "Проверить заявку", "url": f"{base}?startapp={START_PARAM_PREFIX}{request_obj.pk}"}]]


def _refresh_after_bind(request_pk: int) -> None:
    request_obj = Request.objects.select_related("tenant").filter(pk=request_pk).first()
    if request_obj is not None:
        refresh_card_auto_request_messages(request_obj)


def bind_card_auto_request_notification(notification, telegram_message) -> str:
    """Link a delivered message; re-render it when the request was checked while it was on its way."""
    with transaction.atomic():
        result = bind_status_record(notification, telegram_message)
        reviewed = CardAutoRequestNotification.objects.filter(
            request_id=notification.request_id, reviewed_by__isnull=False
        ).exists()
        if result == BIND_BOUND and reviewed:
            transaction.on_commit(partial(_refresh_after_bind, notification.request_id), robust=True)
    return result


def _mark(notification, *, status: str, error: str = "") -> None:
    notification.status = status
    notification.error = error
    notification.save(update_fields=["status", "error", "updated_at"])


def _deliver(notification, *, text: str, buttons: list) -> None:
    request_obj = notification.request
    tenant = request_obj.tenant
    recipient = notification.recipient
    if not recipient.telegram_chat_id:
        _mark(notification, status=CardAutoRequestNotification.Status.SKIPPED, error=NO_TELEGRAM_ERROR)
        return
    outcome = TelegramDispatcher(tenant).deliver(
        action=get_requests_messaging_gateway_settings(tenant=tenant).send_action,
        recipient_id=str(recipient.telegram_chat_id),
        text=text,
        idempotency_key=make_delivery_key(tenant.pk, DELIVERY_KIND, notification.pk),
        kind=DELIVERY_KIND,
        buttons=buttons,
        link=notification,
        binder=BINDER,
        external_user_id=recipient.telegram_from_id,
        request_id=request_obj.pk,
    )
    if not settle_status_record(notification, outcome, binder=bind_card_auto_request_notification):
        _mark(notification, status=CardAutoRequestNotification.Status.FAILED, error=NO_MESSAGE_ID_ERROR)
        logger.error(
            "card_auto_request_notify: message not delivered notification_id=%s request_id=%s",
            notification.pk,
            request_obj.pk,
        )


def send_card_auto_request_notifications(notification_ids: list[int]) -> None:
    """After-commit delivery. Each recipient is isolated: one failure does not stop the others."""
    try:
        notifications = list(
            CardAutoRequestNotification.objects.select_related("request__tenant", "request__vendor_ref", "recipient")
            .filter(pk__in=notification_ids, status=CardAutoRequestNotification.Status.PENDING)
            .order_by("request_id", "id")
        )
    except Exception:
        logger.exception("card_auto_request_notify: cannot load notifications ids=%s", notification_ids)
        return
    rendered: dict[int, tuple[str, list]] = {}
    for notification in notifications:
        try:
            if notification.request_id not in rendered:
                request_obj = notification.request
                rendered[notification.request_id] = (
                    build_card_auto_request_text(request_obj),
                    card_auto_request_buttons(request_obj),
                )
            text, buttons = rendered[notification.request_id]
            _deliver(notification, text=text, buttons=buttons)
        except Exception as exc:
            logger.exception(
                "card_auto_request_notify: send failed notification_id=%s request_id=%s",
                notification.pk,
                notification.request_id,
            )
            try:
                _mark(
                    notification,
                    status=CardAutoRequestNotification.Status.FAILED,
                    error=str(exc) or exc.__class__.__name__,
                )
            except Exception:
                logger.exception("card_auto_request_notify: cannot mark failed notification_id=%s", notification.pk)


def _create_rows(request_obj) -> list[int]:
    expense = card_expense_for_request(request_obj)
    if expense is None:
        return []
    config = CardExpenseAutoRequestConfig.objects.filter(
        wallet_id=expense.wallet_id, tenant_id=request_obj.tenant_id
    ).first()
    if config is None:
        return []
    pending_ids: list[int] = []
    for user in active_notify_users(config):
        notification, created = CardAutoRequestNotification.objects.get_or_create(
            request=request_obj,
            recipient=user,
            defaults={"status": CardAutoRequestNotification.Status.PENDING},
        )
        if not created:
            continue
        if not user.telegram_chat_id:
            _mark(notification, status=CardAutoRequestNotification.Status.SKIPPED, error=NO_TELEGRAM_ERROR)
            logger.warning(
                "card_auto_request_notify: recipient without Telegram skipped request_id=%s user_id=%s",
                request_obj.pk,
                user.pk,
            )
            continue
        pending_ids.append(notification.pk)
    return pending_ids


def notify_card_auto_requests(request_ids) -> None:
    """Create one notification per (request, configured recipient) and send them after commit. Never raises."""
    pending_ids: list[int] = []
    for request_id in sorted({int(x) for x in request_ids if x is not None}):
        try:
            with transaction.atomic():
                request_obj = Request.objects.select_related("tenant").filter(pk=request_id).first()
                if request_obj is None:
                    continue
                pending_ids.extend(_create_rows(request_obj))
        except Exception:
            logger.exception("card_auto_request_notify: cannot create notifications request_id=%s", request_id)
    if pending_ids:
        transaction.on_commit(lambda: send_card_auto_request_notifications(pending_ids), robust=True)


def refresh_card_auto_request_messages(request_obj) -> int:
    """Re-render every sent message of the request (new values + review mark). Returns how many were edited."""
    notifications = list(
        CardAutoRequestNotification.objects.select_related("telegram_message", "reviewed_by")
        .filter(request=request_obj, telegram_message__isnull=False)
        .order_by("id")
    )
    if not notifications:
        return 0
    reviewed = next((n for n in notifications if n.reviewed_by_id), None)
    text = build_card_auto_request_text(
        request_obj,
        reviewed_by=reviewed.reviewed_by if reviewed else None,
        reviewed_at=reviewed.reviewed_at if reviewed else None,
    )
    buttons = card_auto_request_buttons(request_obj)
    dispatcher = TelegramDispatcher(request_obj.tenant)
    action = get_requests_messaging_gateway_settings(tenant=request_obj.tenant).edit_action
    edited = 0
    for notification in notifications:
        try:
            if dispatcher.edit(
                notification.telegram_message,
                action=action,
                text=text,
                buttons=buttons,
                request_id=request_obj.pk,
            ):
                edited += 1
        except Exception:
            logger.exception(
                "card_auto_request_notify: edit failed notification_id=%s request_id=%s",
                notification.pk,
                request_obj.pk,
            )
    return edited
