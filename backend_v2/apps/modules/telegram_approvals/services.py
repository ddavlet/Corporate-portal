from __future__ import annotations
import logging
import time
from dataclasses import dataclass
from datetime import timedelta
from html import escape

import requests
from django.contrib.contenttypes.models import ContentType
from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from urllib3.exceptions import NewConnectionError

from apps.modules.requests.integration_settings import get_requests_messaging_gateway_settings
from apps.modules.requests.models import Approval, Request
from apps.modules.requests.payment_step_guards import payment_step_suppression_reason
from apps.modules.telegram_approvals.delivery_keys import (
    REQ_APPROVAL_KIND,
    approval_card_key,
    approval_resend_key,
    key_base,
    make_delivery_key,
    new_event_nonce,
)
from apps.modules.telegram_approvals.models import (
    TelegramChatRegistry,
    TelegramDelivery,
    TelegramEvent,
    TelegramMessage,
    TelegramMessageHistory,
    validate_delivery_binder,
)
from apps.modules.telegram_approvals.formatter import (
    build_approval_message,
    build_request_draft_public_url,
    build_auto_request_template_public_url,
    _format_billing_month,
    _format_amount_for_telegram,
    _format_contract_block,
    _display_user_name,
    _buttons,
    _telegram_card_should_be_readonly,
)

logger = logging.getLogger(__name__)


class TelegramDispatchMissingMessageId(ValidationError):
    pass


def normalize_gateway_buttons(buttons: list | None) -> list[list[dict]]:
    """
    Normalize module-specific button payloads to gateway format.
    Supported button actions:
    - {"value": "..."} for callback actions
    - {"callback_data": "..."} (legacy alias) -> converted to value
    - {"url": "..."} for webapp links
    """
    if not buttons:
        return []
    normalized_rows: list[list[dict]] = []
    for row in buttons:
        if not isinstance(row, list):
            continue
        normalized_row: list[dict] = []
        for button in row:
            if not isinstance(button, dict):
                continue
            label = str(button.get("label") or "").strip()
            if not label:
                continue
            if button.get("url"):
                normalized_row.append({"label": label, "url": str(button.get("url"))})
                continue
            action_value = button.get("value")
            if action_value in (None, ""):
                action_value = button.get("callback_data")
            if action_value in (None, ""):
                continue
            normalized_row.append({"label": label, "value": str(action_value)})
        if normalized_row:
            normalized_rows.append(normalized_row)
    return normalized_rows


def build_gateway_payload(
    *,
    action: str,
    tenant_id: int | str | None,
    recipient_id: int | str | None,
    bot_token: str,
    message_text: str,
    approval_id: int | str | None = None,
    request_id: int | str | None = None,
    message_id: int | None = None,
    buttons: list | None = None,
    reply_to_message_id: int | None = None,
) -> dict:
    payload: dict = {
        "action": action,
        "text": message_text,
        "recipient_id": str(recipient_id) if recipient_id is not None else "",
        "bot_token": bot_token,
        "tenant_id": str(tenant_id) if tenant_id is not None else "",
        "buttons": normalize_gateway_buttons(buttons),
    }
    if approval_id is not None:
        payload["approval_id"] = str(approval_id)
    if request_id is not None:
        payload["request_id"] = request_id
    if message_id is not None:
        payload["message_id"] = message_id
    if reply_to_message_id is not None:
        payload["reply_to_message_id"] = reply_to_message_id
    return payload


def ensure_callback_identity(
    *,
    callback_message_id: int | None,
    stored_message_id: int | None,
    callback_recipient_id: str | None,
    stored_recipient_id: str | None,
    callback_external_user_id: int | None,
    stored_external_user_id: int | None,
    message_id_error: str = "Callback message_id does not match stored message_id.",
    recipient_error: str = "Recipient is not allowed for this approval.",
    user_error: str = "User is not allowed for this approval.",
) -> None:
    """
    Shared callback identity guard for approval-like entities.
    Validates optional message/chat/user bindings when they are configured.
    """
    if (
        callback_message_id is not None
        and stored_message_id is not None
        and stored_message_id != callback_message_id
    ):
        raise ValidationError({"message_id": message_id_error})
    if (
        stored_recipient_id is not None
        and str(stored_recipient_id).strip() != (str(callback_recipient_id or "").strip())
    ):
        raise ValidationError({"recipient_id": recipient_error})
    if (
        stored_external_user_id is not None
        and callback_external_user_id is not None
        and int(stored_external_user_id) != int(callback_external_user_id)
    ):
        raise ValidationError({"user_id": user_error})


def get_tenant_bot_token(tenant) -> str:
    """Telegram bot token lives only on `Tenant` (encrypted field)."""
    if tenant is None:
        return ""
    try:
        token = (tenant.get_telegram_bot_token() or "").strip()
    except Exception:
        logger.exception("Failed to read Telegram bot token for tenant=%s", getattr(tenant, "pk", None))
        token = ""
    return token


def _resolve_gateway_url_for_tenant(tenant) -> str:
    if tenant is not None:
        try:
            url = (get_requests_messaging_gateway_settings(tenant=tenant).dispatch_url or "").strip()
            if url:
                return url
        except Exception:
            logger.exception(
                "Failed to resolve gateway URL for tenant=%s", getattr(tenant, "pk", None)
            )
    return (getattr(settings, "MESSAGING_GATEWAY_SEND_URL", "") or "").strip()


def dispatch_draft_request_notification(
    *, request_obj: Request, chat_id: int | None, template_id: int | None = None
) -> bool:
    """
    Outbound n8n/Telegram: action from settings (default send_draft_notification), no Approval row.
    The binder records a Notification linked to the sent TelegramMessage for debugging. Returns
    True when the message was accepted (sent, or the gateway will deliver it later).
    """
    if chat_id is None:
        logger.info("draft notification skipped: no chat_id for request_id=%s", request_obj.pk)
        return False
    settings_obj = get_requests_messaging_gateway_settings(tenant=request_obj.tenant)
    action = (settings_obj.draft_notification_action or "").strip() or "send"
    draft_url = build_request_draft_public_url(request_obj=request_obj)
    template_url = build_auto_request_template_public_url(request_obj=request_obj, template_id=template_id)
    title = escape(str(request_obj.title or ""))
    billing_month = escape(_format_billing_month(request_obj))
    url_part = ""
    if draft_url:
        url_part = f'\n<a href="{escape(draft_url)}">{escape(draft_url)}</a>'
    template_part = ""
    if template_url:
        template_part = f'\n\nШаблон автозаявки:\n<a href="{escape(template_url)}">{escape(template_url)}</a>'
    vendor_name = (request_obj.vendor_ref.name if request_obj.vendor_ref_id and request_obj.vendor_ref else request_obj.vendor) or "-"
    requester_name = _display_user_name(request_obj.requester if request_obj.requester_id else None)
    amount_text = _format_amount_for_telegram(request_obj.amount)
    currency_text = str(request_obj.currency or "-")
    payment_type_text = str(request_obj.payment_type or "-")
    payment_purpose_text = str(request_obj.payment_purpose or "-")
    description_text = str(request_obj.description or "-")
    urgency_text = str(request_obj.urgency or "-")
    contract_block = _format_contract_block(request_obj)
    message_text = (
        f"<b>📝 Черновик заявки № {request_obj.pk}</b>\n"
        f"{title}\n\n"
        f"<b>💰 Финансы</b>\n"
        f"• Поставщик: {escape(str(vendor_name))}\n"
        f"• Сумма: {escape(amount_text)} {escape(currency_text)}\n"
        f"• Тип оплаты: {escape(payment_type_text)}"
        f"{contract_block}\n\n"
        f"<b>📌 Назначение</b>\n"
        f"• Назначение платежа: {escape(payment_purpose_text)}\n"
        f"• Описание: {escape(description_text)}\n"
        f"• Месяц биллинга: {billing_month}\n\n"
        f"<b>⏱ Статус</b>\n"
        f"• Срочность: {escape(urgency_text)}\n"
        f"• Заявитель: {escape(requester_name)}\n\n"
        f"Укажите сумму и отправьте заявку на согласование кнопкой в этом сообщении.{url_part}{template_part}"
    )
    from apps.modules.telegram_approvals.binders import bind_draft_notification

    outcome = TelegramDispatcher(request_obj.tenant).deliver(
        action=action,
        recipient_id=chat_id,
        text=message_text,
        idempotency_key=make_delivery_key(request_obj.tenant_id, DRAFT_KIND, request_obj.pk, new_event_nonce()),
        kind=DRAFT_KIND,
        buttons=[],
        link=request_obj,
        binder=DRAFT_BINDER,
        request_id=request_obj.pk,
    )
    if outcome.delivered:
        bind_draft_notification(request_obj, outcome.telegram_message)
    return outcome.accepted


def _parse_bridge_response(resp: requests.Response) -> dict | None:
    if not resp.content:
        return {}
    data = resp.json()
    # Some n8n flows return a one-item list with telegram response object.
    if isinstance(data, list):
        if not data:
            return {}
        first = data[0]
        return first if isinstance(first, dict) else {}
    return data if isinstance(data, dict) else {}


def post_messaging_gateway(*, tenant, payload: dict) -> dict | None:
    """POST a platform-neutral payload to the messaging gateway using tenant context."""
    url = _resolve_gateway_url_for_tenant(tenant)
    if not url:
        logger.warning("Messaging gateway: no URL configured for tenant=%s", getattr(tenant, "pk", None))
        return None
    try:
        resp = requests.post(url, json=payload, headers={"Content-Type": "application/json"}, timeout=10)
        if resp.status_code >= 400:
            logger.warning(
                "Gateway returned HTTP %s for action=%s approval_id=%s",
                resp.status_code,
                payload.get("action"),
                payload.get("approval_id"),
            )
            return None
        return _parse_bridge_response(resp)
    except Exception:
        logger.exception(
            "Failed to call messaging gateway action=%s approval_id=%s",
            payload.get("action"),
            payload.get("approval_id"),
        )
        return None


def _post_to_gateway(*, request_obj: Request, payload: dict) -> dict | None:
    """POST a platform-neutral payload to the messaging gateway. Failures are logged only."""
    return post_messaging_gateway(tenant=getattr(request_obj, "tenant", None), payload=payload)


def extract_message_id(response_data: dict | None) -> int | None:
    """Extract Telegram message_id from a gateway response dict (handles nested result.message_id)."""
    if not isinstance(response_data, dict):
        return None
    raw = response_data.get("message_id")
    if raw in (None, ""):
        result = response_data.get("result")
        if isinstance(result, dict):
            raw = result.get("message_id")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


OUTCOME_SENT = "sent"
OUTCOME_QUEUED = "queued"
OUTCOME_FAILED_PERMANENT = "failed_permanent"
OUTCOME_FAILED_TEMPORARY = "failed_temporary"
OUTCOME_UNKNOWN = "unknown"
OUTCOME_SKIPPED = "skipped"

GATEWAY_LEGACY_TIMEOUT_SECONDS = 10
GATEWAY_RETRY_PAUSE_SECONDS = 0.5
_GATEWAY_ERROR_MAX_CHARS = 500


@dataclass(frozen=True)
class GatewayResult:
    """Classified answer of tg-gateway. ``error`` never contains the bot token."""

    outcome: str
    data: dict | None = None
    message_id: int | None = None
    status_code: int | None = None
    error_code: int | None = None
    error: str = ""


def _scrub_secret(text: str, secret: str) -> str:
    text = str(text or "")
    if secret:
        text = text.replace(secret, "***")
    return text[:_GATEWAY_ERROR_MAX_CHARS]


def _connection_never_established(exc: BaseException) -> bool:
    """True only when the request surely did not reach the gateway (safe to repeat).

    ConnectTimeout, or a ConnectionError caused by NewConnectionError / refused connection.
    "Connection aborted" (RemoteDisconnected, ProtocolError) is not: the request may have arrived.
    """
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return True
    if not isinstance(exc, requests.exceptions.ConnectionError):
        return False
    seen: set[int] = set()
    stack: list = [exc]
    while stack:
        item = stack.pop()
        if not isinstance(item, BaseException) or id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, (NewConnectionError, ConnectionRefusedError)):
            return True
        stack.extend(arg for arg in item.args if isinstance(arg, BaseException))
        stack.extend((getattr(item, "reason", None), item.__cause__, item.__context__))
    return False


def _safe_gateway_data(resp: requests.Response) -> dict | None:
    try:
        return _parse_bridge_response(resp)
    except Exception:
        return None


def _is_outbox_unavailable(resp: requests.Response) -> bool:
    if resp.status_code != 503:
        return False
    data = _safe_gateway_data(resp)
    return isinstance(data, dict) and data.get("status") == "outbox_unavailable"


def _classify_gateway_response(
    resp: requests.Response, *, payload: dict, idempotency_key: str | None, bot_token: str
) -> GatewayResult:
    status_code = resp.status_code
    data = _safe_gateway_data(resp)
    detail = ""
    if isinstance(data, dict):
        detail = str(data.get("detail") or "")
    if not detail and status_code >= 400:
        detail = resp.text or ""
    error = _scrub_secret(detail, bot_token)
    if 200 <= status_code < 300:
        if status_code == 202:
            return GatewayResult(outcome=OUTCOME_QUEUED, data=data, status_code=status_code)
        return GatewayResult(
            outcome=OUTCOME_SENT, data=data, message_id=extract_message_id(data), status_code=status_code
        )
    if status_code == 409:
        logger.error(
            "Messaging gateway: idempotency_key conflict key=%s action=%s",
            idempotency_key,
            payload.get("action"),
        )
        return GatewayResult(outcome=OUTCOME_FAILED_PERMANENT, data=data, status_code=status_code, error=error)
    if status_code == 502 and isinstance(data, dict) and data.get("status") == OUTCOME_FAILED_PERMANENT:
        error_code = data.get("error_code")
        try:
            error_code = int(error_code) if error_code is not None else None
        except (TypeError, ValueError):
            error_code = None
        return GatewayResult(
            outcome=OUTCOME_FAILED_PERMANENT, data=data, status_code=status_code, error_code=error_code, error=error
        )
    if status_code >= 500:
        return GatewayResult(outcome=OUTCOME_FAILED_TEMPORARY, data=data, status_code=status_code, error=error)
    if status_code >= 400:
        return GatewayResult(outcome=OUTCOME_FAILED_PERMANENT, data=data, status_code=status_code, error=error)
    return GatewayResult(outcome=OUTCOME_UNKNOWN, data=data, status_code=status_code, error=error)


def post_messaging_gateway_result(*, tenant, payload: dict, idempotency_key: str | None = None) -> GatewayResult:
    """POST to tg-gateway and classify the answer; never raises.

    With a key: the key goes into the payload, the
    timeout is (MESSAGING_GATEWAY_CONNECT_TIMEOUT_SECONDS, MESSAGING_GATEWAY_TIMEOUT_SECONDS) and
    the request is repeated once with the same key, only when it surely did not reach the gateway
    (connect failure) or the gateway answered 503 outbox_unavailable (Telegram not called).
    Without a key: timeout 10 s, no repeat. A keyed call may block for up to read timeout plus
    one connect timeout and pause: do not call it inside transaction.atomic() or an HTTP request.
    """
    url = _resolve_gateway_url_for_tenant(tenant)
    if not url:
        logger.warning("Messaging gateway: no URL configured for tenant=%s", getattr(tenant, "pk", None))
        return GatewayResult(outcome=OUTCOME_SKIPPED, error="Messaging gateway URL is not configured.")
    bot_token = str(payload.get("bot_token") or "")
    body = {k: v for k, v in payload.items() if k != "idempotency_key"}
    keyed = bool(idempotency_key)
    if keyed:
        body["idempotency_key"] = idempotency_key
        timeout = (
            float(getattr(settings, "MESSAGING_GATEWAY_CONNECT_TIMEOUT_SECONDS", 3)),
            float(getattr(settings, "MESSAGING_GATEWAY_TIMEOUT_SECONDS", 12)),
        )
        max_attempts = 2
    else:
        timeout = GATEWAY_LEGACY_TIMEOUT_SECONDS
        max_attempts = 1
    log_key = idempotency_key if keyed else None
    for attempt in range(1, max_attempts + 1):
        try:
            resp = requests.post(url, json=body, headers={"Content-Type": "application/json"}, timeout=timeout)
        except requests.exceptions.RequestException as exc:
            error = _scrub_secret(f"{type(exc).__name__}: {exc}", bot_token)
            if _connection_never_established(exc):
                if attempt < max_attempts:
                    logger.warning(
                        "Messaging gateway: connect failed, repeating with the same key action=%s key=%s",
                        payload.get("action"),
                        log_key,
                    )
                    time.sleep(GATEWAY_RETRY_PAUSE_SECONDS)
                    continue
                logger.warning(
                    "Messaging gateway: connect failed action=%s key=%s error=%s",
                    payload.get("action"),
                    log_key,
                    error,
                )
                return GatewayResult(outcome=OUTCOME_FAILED_TEMPORARY, error=error)
            logger.warning(
                "Messaging gateway: no answer after sending, outcome unknown action=%s key=%s error=%s",
                payload.get("action"),
                log_key,
                error,
            )
            return GatewayResult(outcome=OUTCOME_UNKNOWN, error=error)
        except Exception as exc:
            error = _scrub_secret(f"{type(exc).__name__}: {exc}", bot_token)
            logger.error(
                "Messaging gateway: unexpected error action=%s key=%s error=%s",
                payload.get("action"),
                log_key,
                error,
            )
            return GatewayResult(outcome=OUTCOME_UNKNOWN, error=error)
        if keyed and attempt < max_attempts and _is_outbox_unavailable(resp):
            logger.warning(
                "Messaging gateway: outbox unavailable, repeating with the same key action=%s key=%s",
                payload.get("action"),
                log_key,
            )
            time.sleep(GATEWAY_RETRY_PAUSE_SECONDS)
            continue
        result = _classify_gateway_response(resp, payload=payload, idempotency_key=log_key, bot_token=bot_token)
        if result.outcome not in (OUTCOME_SENT, OUTCOME_QUEUED):
            logger.warning(
                "Messaging gateway: HTTP %s outcome=%s action=%s key=%s error=%s",
                result.status_code,
                result.outcome,
                payload.get("action"),
                log_key,
                result.error,
            )
        return result
    return GatewayResult(outcome=OUTCOME_FAILED_TEMPORARY, error="Messaging gateway: attempts exhausted.")


# Note on a module's record that stays PENDING until the reconcile job gets the message_id.
DELIVERY_QUEUED_NOTE = "В очереди Telegram-шлюза"

_OUTCOMES_REPEATED_BY_RECONCILE = frozenset({OUTCOME_QUEUED, OUTCOME_FAILED_TEMPORARY, OUTCOME_UNKNOWN})


@dataclass(frozen=True)
class DeliveryOutcome:
    """Result of ``deliver``. Modules decide by the properties, not by ``outcome``.

    - ``delivered``: sent and persisted, the binder can link ``telegram_message`` right now;
    - ``pending``: accepted, the message_id is not known yet: the reconcile job repeats the SAME key
      and runs the binder;
    - ``accepted`` (delivered or pending): the message must not be sent again with a new key,
      that would be a duplicate;
    - not accepted (failed_permanent, skipped): the module does what it always did on a refusal.

    ``sent_unbound`` is the one pending outcome nobody will finish: the gateway answered "sent"
    without message_id and the journal has no row of the key, so the message_id never comes and
    no binder runs. The message is in the chat; it is never sent again:

    - records with a status (cash desk, card top-up, card auto-requests, investor report) become
      SENT without a TelegramMessage; a note becomes ``sent`` without a Notification;
    - approval cards, cash-withdrawal cards, drafts, tasks: no link, a log line only (a repeated
      dispatch uses the same key, the gateway does not send it twice);
    - Kapitalbank, payout reminders: accepted, the dedup row stays;
    - assistant: an answer part counts as sent (no chain node); MCP answers "queued, do not retry";
      a confirmation is closed, because its buttons cannot work without the message_id.
    """

    outcome: str
    telegram_message: TelegramMessage | None
    result: GatewayResult
    # The journal has an open row of the key: the reconcile job will finish this delivery.
    journaled: bool = False

    @property
    def delivered(self) -> bool:
        return self.outcome == OUTCOME_SENT and self.telegram_message is not None

    @property
    def pending(self) -> bool:
        return self.outcome in _OUTCOMES_REPEATED_BY_RECONCILE or (
            self.outcome == OUTCOME_SENT and self.telegram_message is None
        )

    @property
    def accepted(self) -> bool:
        return self.delivered or self.pending

    @property
    def sent_unbound(self) -> bool:
        return self.outcome == OUTCOME_SENT and self.telegram_message is None and not self.journaled


_DELIVERY_STATUS_BY_OUTCOME = {
    OUTCOME_QUEUED: TelegramDelivery.STATUS_QUEUED,
    OUTCOME_FAILED_TEMPORARY: TelegramDelivery.STATUS_FAILED_TEMPORARY,
    OUTCOME_UNKNOWN: TelegramDelivery.STATUS_FAILED_TEMPORARY,
    OUTCOME_FAILED_PERMANENT: TelegramDelivery.STATUS_FAILED_PERMANENT,
}
# A row in these statuses is never moved back by a later repeat of its key.
_DELIVERY_FINAL_STATUSES = (TelegramDelivery.STATUS_DELIVERED, TelegramDelivery.STATUS_RESOLVED)
# Rows in these statuses are repeated by the reconcile job.
_DELIVERY_WAITING_STATUSES = (TelegramDelivery.STATUS_QUEUED, TelegramDelivery.STATUS_FAILED_TEMPORARY)
DELIVERY_RECHECK_DELAY = timedelta(minutes=5)
SENT_WITHOUT_MESSAGE_ID_ERROR = "Gateway answered sent without message_id."


class TelegramDispatcher:
    """
    Single outbound hub for tg-gateway.

    Owns gateway mechanics (payload build + POST + message_id parsing) and persistence of
    the sent message as a ``TelegramMessage`` row. Callers supply content (text, buttons,
    recipient) and an optional ``link`` — a domain object with a OneToOne ``telegram_message``
    (e.g. ``Approval`` / ``Task``) — which gets wired to the created record. ``TelegramMessage``
    stays a passive model; all logic lives here (CLAUDE.md: models are not business logic).
    """

    def __init__(self, tenant):
        self.tenant = tenant
        self.bot_token = get_tenant_bot_token(tenant)

    def _post(self, payload: dict) -> dict | None:
        return post_messaging_gateway(tenant=self.tenant, payload=payload)

    @staticmethod
    def _redact(payload: dict | None) -> dict | None:
        """Return a copy of the gateway payload with bot_token replaced by '***'."""
        if payload is None:
            return None
        return {k: ("***" if k == "bot_token" else v) for k, v in payload.items()}

    def _record(
        self,
        *,
        message: TelegramMessage,
        action: str,
        message_id: int | None,
        text: str = "",
        buttons: list | None = None,
        request_payload: dict | None = None,
        response_payload: dict | None = None,
        success: bool = True,
        error_message: str = "",
        actor_user=None,
        actor_external_user_id: int | None = None,
    ) -> None:
        """Write one history row. Swallows all errors so recording never breaks dispatch."""
        try:
            TelegramMessageHistory.objects.create(
                telegram_message=message,
                action=action,
                message_id=message_id,
                recipient_id=message.recipient_id,
                external_user_id=message.external_user_id,
                text=text,
                buttons=buttons,
                request_payload=self._redact(request_payload),
                response_payload=response_payload,
                success=success,
                error_message=error_message,
                actor_user=actor_user,
                actor_external_user_id=actor_external_user_id,
            )
        except Exception:
            logger.exception(
                "TelegramDispatcher._record: failed to write history action=%s telegram_message_id=%s",
                action, message.pk,
            )

    @staticmethod
    def _link(link, message: TelegramMessage) -> None:
        if link is None:
            return
        link.telegram_message = message
        link.save(update_fields=["telegram_message"])

    def send(
        self,
        *,
        action: str,
        recipient_id,
        text: str,
        buttons: list | None = None,
        link=None,
        external_user_id: int | None = None,
        approval_id: int | str | None = None,
        request_id: int | str | None = None,
        require_message_id: bool = False,
        reply_to_message_id: int | None = None,
    ) -> TelegramMessage | None:
        """Send a new message. Returns the persisted TelegramMessage, or None when the
        gateway is unreachable. With ``require_message_id`` a reachable gateway that returns
        no message_id raises ``TelegramDispatchMissingMessageId`` (hard error for dispatch)."""
        payload = build_gateway_payload(
            action=action,
            tenant_id=getattr(self.tenant, "id", None),
            recipient_id=recipient_id,
            bot_token=self.bot_token,
            message_text=text,
            approval_id=approval_id,
            request_id=request_id,
            buttons=buttons or [],
            reply_to_message_id=reply_to_message_id,
        )
        response_data = self._post(payload)
        if response_data is None:
            return None
        message_id = extract_message_id(response_data)
        if message_id is None:
            if require_message_id:
                response_type = type(response_data).__name__
                response_keys = list(response_data.keys()) if isinstance(response_data, dict) else []
                logger.error(
                    "Telegram bridge response missing message_id approval_id=%s request_id=%s action=%s response_type=%s response_keys=%s",
                    approval_id,
                    request_id,
                    action,
                    response_type,
                    response_keys,
                )
                raise TelegramDispatchMissingMessageId(
                    {
                        "telegram": (
                            "Bridge dispatch must return message_id for action. "
                            f"approval_id={approval_id} request_id={request_id} action={action} "
                            f"(response_type={response_type}, response_keys={response_keys})"
                        )
                    }
                )
            return None
        message = TelegramMessage.objects.create(
            tenant=self.tenant,
            recipient_id=str(recipient_id or ""),
            external_user_id=external_user_id,
            message_id=message_id,
            sent_at=timezone.now(),
        )
        self._link(link, message)
        self._record(
            message=message,
            action=TelegramMessageHistory.ACTION_SEND,
            message_id=message_id,
            text=text,
            buttons=normalize_gateway_buttons(buttons or []),
            request_payload=payload,
            response_payload=response_data,
            success=True,
        )
        return message

    def edit(
        self,
        message: TelegramMessage,
        *,
        action: str,
        text: str,
        buttons: list | None = None,
        recipient_id=None,
        approval_id: int | str | None = None,
        request_id: int | str | None = None,
        _history_action: str = TelegramMessageHistory.ACTION_EDIT,
    ) -> TelegramMessage | None:
        """Edit an existing message in place. Returns the message, or None on gateway failure."""
        payload = build_gateway_payload(
            action=action,
            tenant_id=getattr(self.tenant, "id", None),
            recipient_id=recipient_id if recipient_id is not None else message.recipient_id,
            bot_token=self.bot_token,
            message_text=text,
            approval_id=approval_id,
            request_id=request_id,
            message_id=message.message_id,
            buttons=buttons or [],
        )
        response_data = self._post(payload)
        success = response_data is not None
        self._record(
            message=message,
            action=_history_action,
            message_id=message.message_id,
            text=text,
            buttons=normalize_gateway_buttons(buttons or []),
            request_payload=payload,
            response_payload=response_data,
            success=success,
            error_message="" if success else "Gateway unreachable or returned error.",
        )
        if not success:
            return None
        return message

    def deactivate(
        self,
        message: TelegramMessage,
        *,
        action: str,
        text: str,
        recipient_id=None,
        approval_id: int | str | None = None,
        request_id: int | str | None = None,
    ) -> TelegramMessage | None:
        """Re-render the message without buttons (drops the inline keyboard)."""
        return self.edit(
            message,
            action=action,
            text=text,
            buttons=[],
            recipient_id=recipient_id,
            approval_id=approval_id,
            request_id=request_id,
            _history_action=TelegramMessageHistory.ACTION_DEACTIVATE,
        )

    def delete(self, message: TelegramMessage, *, action: str = "delete", recipient_id=None) -> None:
        payload = build_gateway_payload(
            action=action,
            tenant_id=getattr(self.tenant, "id", None),
            recipient_id=recipient_id if recipient_id is not None else message.recipient_id,
            bot_token=self.bot_token,
            message_text="",
            message_id=message.message_id,
        )
        response_data = self._post(payload)
        self._record(
            message=message,
            action=TelegramMessageHistory.ACTION_DELETE,
            message_id=message.message_id,
            request_payload=payload,
            response_payload=response_data,
            success=response_data is not None,
        )

    def resend(
        self,
        message: TelegramMessage,
        *,
        action_deactivate: str,
        action_send: str,
        text: str,
        buttons: list | None = None,
        approval_id: int | str | None = None,
        request_id: int | str | None = None,
        actor_user=None,
    ) -> TelegramMessage | None:
        """
        Deactivate the current card and send a new one. Mutates ``message.message_id``
        to the new Telegram message id, increments ``resend_count``, sets ``last_resend_at``.
        Returns the updated ``message`` on success, or ``None`` if the new send fails
        (in which case the deactivation of the old card is still best-effort).
        """
        # Step 1: deactivate old card (best-effort; even if this fails we proceed).
        self._deactivate_for_resend(
            message,
            action=action_deactivate,
            text=text,
            approval_id=approval_id,
            request_id=request_id,
            actor_user=actor_user,
        )

        # Step 2: send new card. build_gateway_payload normalizes buttons internally.
        send_payload = build_gateway_payload(
            action=action_send,
            tenant_id=getattr(self.tenant, "id", None),
            recipient_id=message.recipient_id,
            bot_token=self.bot_token,
            message_text=text,
            approval_id=approval_id,
            request_id=request_id,
            buttons=buttons or [],
        )
        send_response = self._post(send_payload)
        new_message_id = extract_message_id(send_response) if send_response is not None else None
        send_ok = new_message_id is not None
        self._record(
            message=message,
            action=TelegramMessageHistory.ACTION_RESEND_NEW,
            message_id=new_message_id,
            text=text,
            buttons=normalize_gateway_buttons(buttons or []),
            request_payload=send_payload,
            response_payload=send_response,
            success=send_ok,
            error_message="" if send_ok else "Gateway did not return a new message_id.",
            actor_user=actor_user,
        )

        if not send_ok:
            return None

        # Step 3: atomically mutate the TelegramMessage row.
        now = timezone.now()
        TelegramMessage.objects.filter(pk=message.pk).update(
            message_id=new_message_id,
            resend_count=message.resend_count + 1,
            last_resend_at=now,
        )
        message.message_id = new_message_id
        message.resend_count += 1
        message.last_resend_at = now
        return message

    def _deactivate_for_resend(
        self,
        message: TelegramMessage,
        *,
        action: str,
        text: str,
        approval_id: int | str | None,
        request_id: int | str | None,
        actor_user,
    ) -> None:
        """Drop the buttons of the card being re-sent and write its resend_old history row."""
        deact_payload = build_gateway_payload(
            action=action,
            tenant_id=getattr(self.tenant, "id", None),
            recipient_id=message.recipient_id,
            bot_token=self.bot_token,
            message_text=text,
            approval_id=approval_id,
            request_id=request_id,
            message_id=message.message_id,
            buttons=[],
        )
        deact_response = self._post(deact_payload)
        self._record(
            message=message,
            action=TelegramMessageHistory.ACTION_RESEND_OLD,
            message_id=message.message_id,
            text=text,
            buttons=[],
            request_payload=deact_payload,
            response_payload=deact_response,
            success=deact_response is not None,
            error_message="" if deact_response is not None else "Deactivation request failed (best-effort).",
            actor_user=actor_user,
        )

    def deliver_resend(
        self,
        message: TelegramMessage,
        *,
        action_deactivate: str,
        action_send: str,
        text: str,
        idempotency_key: str,
        kind: str,
        binder: str,
        link=None,
        buttons: list | None = None,
        approval_id: int | str | None = None,
        request_id: int | str | None = None,
        actor_user=None,
    ) -> DeliveryOutcome:
        """Keyed variant of ``resend``: deactivate the card, ``deliver`` a new one with
        ``idempotency_key`` and write the resend_new history row on ``message`` for every attempt.

        ``message`` itself is not changed: the ``binder`` moves the domain object to the new
        TelegramMessage. Blocks on the gateway: do not call it inside transaction.atomic().
        """
        self._deactivate_for_resend(
            message,
            action=action_deactivate,
            text=text,
            approval_id=approval_id,
            request_id=request_id,
            actor_user=actor_user,
        )
        outcome = self.deliver(
            action=action_send,
            recipient_id=message.recipient_id,
            text=text,
            idempotency_key=idempotency_key,
            kind=kind,
            buttons=buttons,
            link=link,
            binder=binder,
            external_user_id=message.external_user_id,
            approval_id=approval_id,
            request_id=request_id,
        )
        new_message = outcome.telegram_message
        send_ok = outcome.outcome == OUTCOME_SENT and new_message is not None
        if send_ok:
            error_message = ""
        elif outcome.outcome == OUTCOME_QUEUED:
            error_message = "Queued in the messaging gateway, the card is delivered later."
        else:
            error_message = outcome.result.error or "Gateway did not return a new message_id."
        self._record(
            message=message,
            action=TelegramMessageHistory.ACTION_RESEND_NEW,
            message_id=new_message.message_id if send_ok else None,
            text=text,
            buttons=normalize_gateway_buttons(buttons or []),
            request_payload=build_gateway_payload(
                action=action_send,
                tenant_id=getattr(self.tenant, "id", None),
                recipient_id=message.recipient_id,
                bot_token=self.bot_token,
                message_text=text,
                approval_id=approval_id,
                request_id=request_id,
                buttons=buttons or [],
            )
            | {"idempotency_key": idempotency_key},
            response_payload=outcome.result.data,
            success=send_ok,
            error_message=error_message,
            actor_user=actor_user,
        )
        return outcome

    def deliver(
        self,
        *,
        action: str,
        recipient_id,
        text: str,
        idempotency_key: str | None = None,
        kind: str = "",
        buttons: list | None = None,
        link=None,
        binder: str = "",
        external_user_id: int | None = None,
        approval_id: int | str | None = None,
        request_id: int | str | None = None,
        reply_to_message_id: int | None = None,
    ) -> DeliveryOutcome:
        """Send a new message with a classified outcome; never raises on gateway failures.

        ``sent`` with message_id persists a TelegramMessage (history + ``link``) like ``send``; a
        repeat of a key whose message is already persisted returns that message and creates
        nothing. Any other outcome creates no TelegramMessage. The request always carries
        ``idempotency_key`` (an ad-hoc nonce key when none is given) and outcomes other than
        sent/skipped are written to the TelegramDelivery journal. An explicit key must start with ``t{tenant.id}:``.
        With a ``binder`` the message is NOT wired to ``link`` here: the caller runs the binder on
        ``sent`` (and the reconcile job runs it for a journal row), so its checks (stale card) apply.
        Blocks on the gateway: do not call it inside transaction.atomic() or an HTTP request.
        """
        validate_delivery_binder(binder)
        tenant_id = getattr(self.tenant, "id", None)
        if idempotency_key and not idempotency_key.startswith(f"t{tenant_id}:"):
            raise ValueError(f"idempotency_key does not belong to tenant {tenant_id}: {idempotency_key!r}")
        key = idempotency_key or make_delivery_key(tenant_id, "adhoc", kind or action, new_event_nonce())
        payload = build_gateway_payload(
            action=action,
            tenant_id=getattr(self.tenant, "id", None),
            recipient_id=recipient_id,
            bot_token=self.bot_token,
            message_text=text,
            approval_id=approval_id,
            request_id=request_id,
            buttons=buttons or [],
            reply_to_message_id=reply_to_message_id,
        )
        result = post_messaging_gateway_result(tenant=self.tenant, payload=payload, idempotency_key=key)
        sent_payload = dict(payload, idempotency_key=key)
        message = None
        if result.outcome == OUTCOME_SENT and result.message_id is not None:
            message = self.persist_sent_message(
                key=key,
                result=result,
                recipient_id=recipient_id,
                external_user_id=external_user_id,
                text=text,
                buttons=buttons,
                sent_payload=sent_payload,
                link=None if binder else link,
            )
        journaled = False
        if result.outcome != OUTCOME_SKIPPED:
            journaled = self._journal_delivery(
                key=key,
                result=result,
                message=message,
                kind=kind,
                action=action,
                recipient_id=recipient_id,
                external_user_id=external_user_id,
                payload=sent_payload,
                link=link,
                binder=binder,
            )
        outcome = DeliveryOutcome(
            outcome=result.outcome, telegram_message=message, result=result, journaled=journaled
        )
        if outcome.sent_unbound:
            logger.warning("TelegramDispatcher.deliver: sent without message_id, nothing to link key=%s", key)
        return outcome

    def persist_sent_message(
        self,
        *,
        key: str,
        result: GatewayResult,
        recipient_id,
        external_user_id: int | None,
        text: str,
        buttons: list | None,
        sent_payload: dict,
        link=None,
    ) -> TelegramMessage:
        """The TelegramMessage of a keyed send that returned message_id: the one already saved for
        the key, or a new row with its send history (wired to ``link`` when given)."""
        message = self._persisted_message(key=key, result=result, recipient_id=recipient_id)
        if message is not None:
            return message
        message = TelegramMessage.objects.create(
            tenant=self.tenant,
            recipient_id=str(recipient_id or ""),
            external_user_id=external_user_id,
            message_id=result.message_id,
            sent_at=timezone.now(),
        )
        self._link(link, message)
        self._record(
            message=message,
            action=TelegramMessageHistory.ACTION_SEND,
            message_id=result.message_id,
            text=text,
            buttons=normalize_gateway_buttons(buttons or []),
            request_payload=sent_payload,
            response_payload=result.data,
            success=True,
        )
        return message

    def _persisted_message(self, *, key: str, result: GatewayResult, recipient_id) -> TelegramMessage | None:
        """The TelegramMessage already saved for ``key`` (a repeat answered 200 duplicate), or None."""
        delivery = (
            TelegramDelivery.objects.filter(tenant=self.tenant, idempotency_key=key, telegram_message__isnull=False)
            .select_related("telegram_message")
            .first()
        )
        if delivery is not None:
            return delivery.telegram_message
        if not (isinstance(result.data, dict) and result.data.get("duplicate")):
            return None
        # The first send of the key was sent at once, so the journal has no row: find it by chat.
        return (
            TelegramMessage.objects.filter(
                tenant=self.tenant, recipient_id=str(recipient_id or ""), message_id=result.message_id
            )
            .order_by("-pk")
            .first()
        )

    def _journal_delivery(
        self,
        *,
        key: str,
        result: GatewayResult,
        message: TelegramMessage | None,
        kind: str,
        action: str,
        recipient_id,
        external_user_id: int | None,
        payload: dict,
        link,
        binder: str,
    ) -> bool:
        """Write the TelegramDelivery row for ``key``; True when an open row is left for the reconcile job.

        Swallows errors so the journal never breaks dispatch.
        """
        try:
            with transaction.atomic():
                now = timezone.now()
                rows = TelegramDelivery.objects.filter(tenant=self.tenant, idempotency_key=key)
                if result.outcome == OUTCOME_SENT:
                    open_rows = rows.exclude(status__in=_DELIVERY_FINAL_STATUSES)
                    if message is None:
                        # Nothing to bind: keep the row open for the reconcile job.
                        return bool(open_rows.update(last_error=SENT_WITHOUT_MESSAGE_ID_ERROR, updated_at=now))
                    # A repeat of a queued/failed key that got through: close its row. The text is
                    # kept in TelegramMessageHistory, the journal does not need it any more.
                    open_rows.update(
                        status=TelegramDelivery.STATUS_DELIVERED,
                        telegram_message=message,
                        payload={},
                        error_code=None,
                        last_error="",
                        next_check_at=None,
                        updated_at=now,
                    )
                    return False
                existing = rows.select_for_update().first()
                if existing is not None and existing.status in _DELIVERY_FINAL_STATUSES:
                    # Already delivered/resolved: a failed repeat must not reopen it.
                    rows.filter(pk=existing.pk).update(
                        attempts=F("attempts") + 1, last_error=result.error, updated_at=now
                    )
                    return False
                status = _DELIVERY_STATUS_BY_OUTCOME.get(result.outcome, TelegramDelivery.STATUS_FAILED_TEMPORARY)
                link_content_type = None
                link_object_id = ""
                if link is not None and getattr(link, "pk", None) is not None:
                    link_content_type = ContentType.objects.get_for_model(link)
                    link_object_id = str(link.pk)
                row, _ = TelegramDelivery.objects.update_or_create(
                    tenant=self.tenant,
                    idempotency_key=key,
                    defaults={
                        "key_base": key_base(key),
                        "kind": kind or "",
                        "status": status,
                        "action": action,
                        "recipient_id": str(recipient_id or ""),
                        "external_user_id": external_user_id,
                        "payload": self._redact_for_journal(payload),
                        "link_content_type": link_content_type,
                        "link_object_id": link_object_id,
                        "binder": binder or "",
                        "error_code": result.error_code,
                        "last_error": result.error,
                        "next_check_at": (
                            None if status == TelegramDelivery.STATUS_FAILED_PERMANENT else now + DELIVERY_RECHECK_DELAY
                        ),
                    },
                )
                TelegramDelivery.objects.filter(pk=row.pk).update(attempts=F("attempts") + 1)
                return status in _DELIVERY_WAITING_STATUSES
        except Exception:
            logger.exception(
                "TelegramDispatcher.deliver: failed to write TelegramDelivery key=%s outcome=%s",
                key,
                result.outcome,
            )
            return False

    @staticmethod
    def _redact_for_journal(payload: dict) -> dict:
        return {k: v for k, v in payload.items() if k != "bot_token"}


def _current_pending_step(request_obj: Request) -> int | None:
    if request_obj.status in {Request.STATUS_REJECTED, Request.STATUS_PAYED}:
        return None
    if request_obj.status == Request.STATUS_APPROVED:
        pending_payment_steps = (
            Approval.objects.filter(
                request=request_obj,
                step_type=Approval.STEP_TYPE_PAYMENT,
                decision=Approval.DECISION_PENDING,
            )
            .order_by("step")
            .values_list("step", flat=True)
        )
        return next(iter(pending_payment_steps), None)
    status_to_step = {
        Request.STATUS_PROGRESS_1: 1,
        Request.STATUS_PROGRESS_2: 2,
        Request.STATUS_PROGRESS_3: 3,
        Request.STATUS_PROGRESS_4: 4,
        Request.STATUS_PROGRESS_5: 5,
    }
    return status_to_step.get(request_obj.status)


def current_pending_step_approvals_count(*, request_obj: Request) -> int:
    current_step = _current_pending_step(request_obj)
    if current_step is None:
        return 0
    return Approval.objects.filter(
        request=request_obj,
        step=current_step,
        decision=Approval.DECISION_PENDING,
        approver_recipient_id__isnull=False,
    ).count()


APPROVAL_CARD_BINDER = "apps.modules.telegram_approvals.binders.bind_approval_card"
RESEND_CARD_BINDER = "apps.modules.telegram_approvals.binders.bind_resend_card"
DRAFT_KIND = "draft"
DRAFT_BINDER = "apps.modules.telegram_approvals.binders.bind_draft_notification"


def approval_card_delivery_key(approval, *, tenant_id: int, kind: str = REQ_APPROVAL_KIND) -> str:
    """Current idempotency key of the approval card (generation = resolved rows of its key base).

    ``kind`` other than the default is an investment approval (``INVEST_RETURN_APPROVAL_KIND`` …).
    """
    base = key_base(approval_card_key(tenant_id, approval.pk, approval.approver_recipient_id, 0, kind=kind))
    generation = TelegramDelivery.objects.filter(
        key_base=base, status=TelegramDelivery.STATUS_RESOLVED
    ).count()
    return approval_card_key(tenant_id, approval.pk, approval.approver_recipient_id, generation, kind=kind)


def blocking_delivery(*, key: str, now=None) -> TelegramDelivery | None:
    """The journal row that forbids a new send of ``key`` right now, or None.

    failed_permanent waits for an admin (``--retry-failed``) or a new recipient; queued and
    failed_temporary wait for their ``next_check_at`` (the reconcile job repeats them).
    """
    row = TelegramDelivery.objects.filter(idempotency_key=key).first()
    if row is None:
        return None
    if row.status == TelegramDelivery.STATUS_FAILED_PERMANENT:
        return row
    now = now or timezone.now()
    if row.status in _DELIVERY_WAITING_STATUSES and row.next_check_at is not None and row.next_check_at > now:
        return row
    return None


def approval_card_dispatch_blocked(approval, *, tenant_id: int, kind: str = REQ_APPROVAL_KIND, now=None) -> bool:
    key = approval_card_delivery_key(approval, tenant_id=tenant_id, kind=kind)
    return blocking_delivery(key=key, now=now) is not None


def unsent_card_approvals(*, request_obj: Request, step: int, step_type: str | None = None):
    """Pending approvals of ``step`` that should get a card and have none yet (queryset).

    The one selection for the dispatch (phase A) and the re-send jobs: a payment step that
    another module took out of the flow (payroll portal payout) never gets a card.
    """
    approvals_qs = Approval.objects.filter(
        request_id=request_obj.pk,
        step=step,
        decision=Approval.DECISION_PENDING,
        telegram_message__isnull=True,
        approver_recipient_id__isnull=False,
    )
    if step_type is not None:
        approvals_qs = approvals_qs.filter(step_type=step_type)
    if payment_step_suppression_reason(request_obj=request_obj):
        approvals_qs = approvals_qs.exclude(step_type=Approval.STEP_TYPE_PAYMENT)
    return approvals_qs


@dataclass(frozen=True)
class _ApprovalCardJob:
    approval: Approval
    key: str
    text: str
    buttons: list


def _collect_approval_card_jobs(
    *, request_obj: Request, step: int | None, step_type: str | None
) -> tuple[Request | None, list[_ApprovalCardJob]]:
    """Phase A: pick the unsent cards of the step under a short row lock and render them."""
    with transaction.atomic():
        locked = (
            Request.objects.select_for_update(of=("self",))
            .select_related("tenant", "contract_ref", "vendor_ref")
            .get(pk=request_obj.pk)
        )
        if locked.status in {Request.STATUS_REJECTED, Request.STATUS_PAYED}:
            return locked, []
        current_step = step or _current_pending_step(locked)
        if current_step is None:
            return locked, []
        approvals_qs = unsent_card_approvals(
            request_obj=locked, step=current_step, step_type=step_type
        ).select_for_update(of=("self",))
        now = timezone.now()
        jobs: list[_ApprovalCardJob] = []
        for approval in approvals_qs.select_related("approver_user").order_by("id"):
            key = approval_card_delivery_key(approval, tenant_id=locked.tenant_id)
            blocker = blocking_delivery(key=key, now=now)
            if blocker is not None:
                logger.info(
                    "dispatch_pending_approvals: card waits in the delivery journal approval_id=%s key=%s status=%s",
                    approval.pk,
                    key,
                    blocker.status,
                )
                continue
            include_buttons = approval.step_type != Approval.STEP_TYPE_NOTIFICATION
            jobs.append(
                _ApprovalCardJob(
                    approval=approval,
                    key=key,
                    text=build_approval_message(request_obj=locked, approval=approval),
                    buttons=_buttons(approval=approval) if include_buttons else [],
                )
            )
        return locked, jobs


def dispatch_pending_approvals(*, request_obj: Request, step: int | None = None, step_type: str | None = None) -> int:
    """Send the unsent cards of the current (or given) step; returns how many went out at once.

    A: short transaction with row locks picks the cards (no HTTP); B: ``deliver`` with the card key
    outside any transaction; C: ``bind_approval_card`` links each card that came back with a
    message_id. Queued and failed cards are left to the journal (reconcile job, auto-redispatch).
    Called after commit (``schedule_pending_approvals_dispatch``): never inside transaction.atomic().
    """
    from apps.modules.telegram_approvals.binders import bind_approval_card

    locked, jobs = _collect_approval_card_jobs(request_obj=request_obj, step=step, step_type=step_type)
    if not jobs:
        return 0
    dispatcher = TelegramDispatcher(locked.tenant)
    send_action = get_requests_messaging_gateway_settings(tenant=locked.tenant).send_action
    sent_count = 0
    for job in jobs:
        approval = job.approval
        outcome = dispatcher.deliver(
            action=send_action,
            recipient_id=approval.approver_recipient_id,
            text=job.text,
            idempotency_key=job.key,
            kind=REQ_APPROVAL_KIND,
            buttons=job.buttons,
            link=approval,
            binder=APPROVAL_CARD_BINDER,
            external_user_id=approval.approver_external_user_id,
            approval_id=approval.id,
            request_id=approval.request_id,
        )
        if outcome.outcome != OUTCOME_SENT:
            # Queued / failed: deliver() wrote the journal row, reconcile and auto-redispatch finish it.
            continue
        if outcome.telegram_message is None:
            logger.error(
                "dispatch_pending_approvals: gateway responded without message_id approval_id=%s request_id=%s",
                approval.id,
                approval.request_id,
            )
            continue
        sent_count += 1
        try:
            bind_approval_card(approval, outcome.telegram_message)
        except Exception:
            logger.exception(
                "dispatch_pending_approvals: binding the card failed approval_id=%s key=%s", approval.id, job.key
            )
    return sent_count


def schedule_pending_approvals_dispatch(
    *, request_obj: Request, step: int | None = None, step_type: str | None = None
) -> None:
    """Run ``dispatch_pending_approvals`` after the current transaction commits (dropped on rollback)."""
    request_pk = request_obj.pk

    def _dispatch_after_commit() -> None:
        current = Request.objects.filter(pk=request_pk).first()
        if current is None:
            return
        dispatch_pending_approvals(request_obj=current, step=step, step_type=step_type)

    transaction.on_commit(_dispatch_after_commit, robust=True)


def edit_approval_message(*, approval: Approval, request_context: Request | None = None) -> bool:
    if approval.telegram_message_id is None or approval.approver_recipient_id is None:
        return False
    req = request_context or approval.request
    dispatcher = TelegramDispatcher(req.tenant)
    message = dispatcher.edit(
        approval.telegram_message,
        action=get_requests_messaging_gateway_settings(tenant=req.tenant).edit_action,
        text=build_approval_message(request_obj=req, approval=approval),
        buttons=_buttons(approval=approval),
        recipient_id=approval.approver_recipient_id,
        approval_id=approval.id,
        request_id=approval.request_id,
    )
    return message is not None


def deactivate_approval_message_buttons(*, approval: Approval, request_context: Request | None = None) -> bool:
    if approval.telegram_message_id is None or approval.approver_recipient_id is None:
        return False
    req = request_context or approval.request
    dispatcher = TelegramDispatcher(req.tenant)
    message = dispatcher.deactivate(
        approval.telegram_message,
        action=get_requests_messaging_gateway_settings(tenant=req.tenant).edit_action,
        text=build_approval_message(request_obj=req, approval=approval),
        recipient_id=approval.approver_recipient_id,
        approval_id=approval.id,
        request_id=approval.request_id,
    )
    return message is not None


def refresh_request_messages(*, request_obj: Request) -> int:
    """
    Notify everyone who was sent a Telegram card (message_sent) and can be edited (message_id + chat).
    Call after status/decision changes so headers match APPROVED / REJECTED / PAYED and buttons drop
    where the step is no longer actionable.
    """
    request_obj.refresh_from_db()
    # Warm FK caches after refresh so the approval-card loop doesn't hit DB per card.
    _ = request_obj.contract_ref
    _ = request_obj.vendor_ref
    approvals = list(
        Approval.objects.filter(
            request=request_obj,
            telegram_message__isnull=False,
            approver_recipient_id__isnull=False,
        )
        .select_related("request", "request__tenant", "approver_user", "telegram_message")
        .order_by("id")
    )
    updated = 0
    for approval in approvals:
        readonly = _telegram_card_should_be_readonly(request_obj=request_obj, approval=approval)
        if readonly:
            changed = deactivate_approval_message_buttons(approval=approval, request_context=request_obj)
            if changed:
                updated += 1
        else:
            changed = edit_approval_message(approval=approval, request_context=request_obj)
            if changed:
                updated += 1
    return updated


RESEND_MAX = 3
RESEND_COOLDOWN_SECONDS = 10


def resend_history_count(message: TelegramMessage) -> int:
    """All resend attempts written on this card, delivered or not; the next attempt number is this plus one."""
    return TelegramMessageHistory.objects.filter(
        telegram_message=message, action=TelegramMessageHistory.ACTION_RESEND_NEW
    ).count()


def resend_approval_card(*, approval_pk: int, actor_user) -> TelegramMessage | None:
    """
    Re-send one approval card:
    1. Under a short lock of the approval: guards (PENDING, has a card, resend_count plus the
       attempts already made on this card < 3, cooldown >= 10s), the attempt number and the
       cooldown is reserved on the card.
    2. Outside the transaction: the old card is deactivated and the new one is delivered with
       the key ``req-approval:{approval}:tm:{tm_pk}:resend:{n}`` (history on the old card).
    3. ``bind_resend_card`` moves the approval to the new TelegramMessage (resend_count + 1).

    Returns the approval's new TelegramMessage on success, the current one when the gateway
    queued the card (it is bound by the reconcile job later), or None on gateway failure.
    History rows of a failed attempt stay; the caller turns None into an HTTP error.
    """
    from rest_framework.exceptions import Throttled

    from apps.modules.telegram_approvals.binders import BIND_STALE, bind_resend_card

    with transaction.atomic():
        # Lock only the approval row (of=("self",)) to serialize concurrent resends on the
        # same card without FOR-UPDATE-locking the joined request/vendor/contract/tenant/user rows.
        approval = (
            Approval.objects
            .select_for_update(of=("self",))
            .select_related(
                "telegram_message",
                "request", "request__tenant",
                "request__vendor_ref", "request__contract_ref",
                "approver_user",
            )
            .get(pk=approval_pk)
        )

        if approval.decision != Approval.DECISION_PENDING:
            raise ValidationError({"detail": "Согласование уже завершено."})

        tm = approval.telegram_message
        if tm is None:
            raise ValidationError({"detail": "Telegram-сообщение ещё не было отправлено для этого согласования."})

        # Every attempt on this card counts, not only the ones that moved the approval to a new card:
        # a queued (202) or failed attempt is repeated by the reconcile job and may still arrive.
        previous_attempts = TelegramMessageHistory.objects.filter(
            telegram_message=tm, action=TelegramMessageHistory.ACTION_RESEND_NEW
        ).count()
        if tm.resend_count + previous_attempts >= RESEND_MAX:
            raise ValidationError({"detail": f"Достигнут лимит переотправок ({RESEND_MAX})."})

        now = timezone.now()
        if tm.last_resend_at is not None:
            elapsed = (now - tm.last_resend_at).total_seconds()
            if elapsed < RESEND_COOLDOWN_SECONDS:
                wait = int(RESEND_COOLDOWN_SECONDS - elapsed) + 1
                raise Throttled(wait=wait)

        attempt = previous_attempts + 1
        # The cooldown starts with the attempt: HTTP runs after this lock is released.
        TelegramMessage.objects.filter(pk=tm.pk).update(last_resend_at=now)
        req = approval.request
        settings_obj = get_requests_messaging_gateway_settings(tenant=req.tenant)
        text = build_approval_message(request_obj=req, approval=approval)
        buttons = _buttons(approval=approval)
        key = approval_resend_key(req.tenant_id, approval.pk, tm.pk, attempt)

    outcome = TelegramDispatcher(req.tenant).deliver_resend(
        tm,
        action_deactivate=settings_obj.edit_action,
        action_send=settings_obj.send_action,
        text=text,
        idempotency_key=key,
        kind=REQ_APPROVAL_KIND,
        binder=RESEND_CARD_BINDER,
        link=approval,
        buttons=buttons,
        approval_id=approval.id,
        request_id=approval.request_id,
        actor_user=actor_user,
    )
    if outcome.outcome == OUTCOME_QUEUED:
        logger.info("resend_approval_card: card queued in the gateway approval_id=%s key=%s", approval.pk, key)
        tm.refresh_from_db()
        return tm
    if outcome.outcome != OUTCOME_SENT or outcome.telegram_message is None:
        return None
    if bind_resend_card(approval, outcome.telegram_message) == BIND_STALE:
        return None
    new_message = outcome.telegram_message
    new_message.refresh_from_db()
    return new_message


# ── Event log helpers ─────────────────────────────────────────────────────────

def _as_dict(value) -> dict:
    """Return value if it is a dict, otherwise an empty dict (defensive against malformed payloads)."""
    return value if isinstance(value, dict) else {}


def _extract_chat_and_sender(event_type: str, payload: dict) -> dict:
    """Pull indexed fields out of a Telegram update payload.

    Generic by design: every chat-scoped update nests a ``chat`` object and a sender
    (``from`` for most types, ``user`` for reactions / poll answers). ``callback_query``
    is the one exception — its chat lives inside the attached ``message`` — so it is
    handled first. Unknown or future update types degrade gracefully: nothing is
    extracted but the raw payload is still stored by the caller.
    """
    result: dict = {
        "chat_id": "",
        "sender_id": None,
        "message_id_tg": None,
        "message_text": "",
        "chat_info": None,  # dict for upsert_chat_registry or None
    }

    if event_type == "callback_query":
        cb = _as_dict(payload.get("callback_query"))
        node = _as_dict(cb.get("message"))
        sender = _as_dict(cb.get("from"))
    else:
        node = _as_dict(payload.get(event_type))
        sender = _as_dict(node.get("from")) or _as_dict(node.get("user"))

    chat = _as_dict(node.get("chat"))
    chat_id = chat.get("id")
    if chat_id is not None:
        result["chat_id"] = str(chat_id)
        name = (
            chat.get("title")
            or " ".join(filter(None, [chat.get("first_name"), chat.get("last_name")]))
        )
        result["chat_info"] = {
            "chat_id":   str(chat_id),
            "chat_type": chat.get("type", ""),
            "name":      name,
            "username":  chat.get("username") or "",
        }
    if sender.get("id"):
        result["sender_id"] = sender["id"]
    result["message_id_tg"] = node.get("message_id")
    result["message_text"] = node.get("text") or node.get("caption") or ""
    return result


def upsert_chat_registry(chat_data: dict) -> TelegramChatRegistry:
    """Create or update a TelegramChatRegistry row. chat_data must have chat_id."""
    chat_id = str(chat_data.get("chat_id", "")).strip()
    if not chat_id:
        raise ValueError("chat_id is required for chat registry upsert")

    registry, _ = TelegramChatRegistry.objects.update_or_create(
        chat_id=chat_id,
        defaults={
            "chat_type": chat_data.get("chat_type") or "",
            "name":      (chat_data.get("name") or "").strip(),
            "username":  (chat_data.get("username") or "").strip(),
        },
    )
    return registry


def save_telegram_event(data: dict) -> TelegramEvent:
    """
    Persist a Telegram event forwarded by the gateway.

    Expected data shape:
      incoming: {direction, event_type, update_id, payload}
      outgoing: {direction, event_type, recipient_id, tenant_id, payload, tg_response}
    """
    direction = data.get("direction", "")
    event_type = data.get("event_type", "unknown")
    raw_payload = data.get("payload") or {}

    chat_obj: TelegramChatRegistry | None = None
    chat_id = ""
    sender_id = None
    message_id_tg = None
    message_text = ""
    update_id = data.get("update_id")

    if direction == TelegramEvent.DIRECTION_INCOMING:
        extracted = _extract_chat_and_sender(event_type, raw_payload)
        chat_id     = extracted["chat_id"]
        sender_id   = extracted["sender_id"]
        message_id_tg = extracted["message_id_tg"]
        message_text  = extracted["message_text"]
        if update_id is None:
            update_id = raw_payload.get("update_id")
        if extracted["chat_info"]:
            try:
                chat_obj = upsert_chat_registry(extracted["chat_info"])
            except Exception:
                logger.exception("save_telegram_event: failed to upsert chat registry chat_id=%s", chat_id)

    elif direction == TelegramEvent.DIRECTION_OUTGOING:
        recipient_id = data.get("recipient_id") or raw_payload.get("recipient_id") or ""
        chat_id = str(recipient_id).strip()
        tg_resp = data.get("tg_response") or {}
        result = tg_resp.get("result") or {}
        if isinstance(result, dict):
            message_id_tg = result.get("message_id")

    event = TelegramEvent.objects.create(
        chat_registry=chat_obj,
        chat_id=chat_id,
        event_type=event_type,
        direction=direction,
        timestamp=timezone.now(),
        payload=raw_payload,
        update_id=update_id,
        sender_id=sender_id,
        message_id_tg=message_id_tg,
        message_text=message_text,
    )
    return event
