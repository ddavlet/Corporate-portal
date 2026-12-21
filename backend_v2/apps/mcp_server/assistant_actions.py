"""
Shared plumbing for the assistant write tools (apps/mcp_server/tools/assistant.py).

- resolve_caller / ensure_admin: token + membership first, then the role
  check inside action_log, so a role denial is journaled as an error.
- action_log: writes exactly one AssistantActionLog row per writing tool call.
- reserve_delivery: under a transaction-scoped advisory lock, checks a limit and writes
  that row (delivery_attempted=True) BEFORE the side effect, so concurrent calls see it
  and nothing is sent when the row cannot be written; action_log then finishes the row.
- check_*_limit(s): daily (Asia/Tashkent) limits over every reserved attempt
  (delivery_attempted=True), whatever its result.
- service_error_text: flattens DRF errors of the resend services into one line.
- message_prefix / COMMENT_PREFIX: the fixed assistant marks shown to people.

Package 2 (apps/mcp_server/tools/assistant_writes.py):
- ensure_live_admin: ensure_admin plus a live person (not "Система" pk=1, not "app")
  with an active membership and a linked Telegram chat.
- journaled_effect: a database side effect and the journal row of its call in one
  transaction; if the effect rolls back, action_log writes an error row instead.
- check_user_message_limits: send_message_to_user limits, executed sends only; shared with
  send_message_to_approver (MESSAGE_ACTIONS).
- check_reject_tenant_limit / check_link_tenant_limit + check_under_lock: daily ceilings of
  executed rejects and links, checked under the tenant lock inside journaled_effect.
- *_comment_text: Russian texts of the request comments and approval decisions.
"""

from __future__ import annotations

import datetime
import html
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from apps.mcp_server import auth
from apps.mcp_server.models import AssistantActionLog

logger = logging.getLogger(__name__)

COMMENT_PREFIX = "Ассистент: "
COMMENT_MAX_CHARS = 4000
_TEXT_MAX_CHARS = 4000
_ERROR_MAX_CHARS = 500
_SERVICE_ERROR_MAX_CHARS = 450
_UNFINISHED_ERROR = "Delivery not finished"

# Namespaces of pg_advisory_xact_lock(int4, int4) keys.
_LOCK_NAMESPACE_TENANT = 730101
_LOCK_NAMESPACE_USER = 730102

RESEND_ACTIONS = (
    AssistantActionLog.ACTION_RESEND_REQUEST_CARD,
    AssistantActionLog.ACTION_RESEND_INVEST_RETURN_CARD,
    AssistantActionLog.ACTION_RESEND_PROJECT_INVESTMENT_CARD,
)
# Messages to a person through either tool share the per-person, per-tenant and cooldown limits.
MESSAGE_ACTIONS = (
    AssistantActionLog.ACTION_SEND_MESSAGE,
    AssistantActionLog.ACTION_SEND_USER_MESSAGE,
)


class AssistantLimitExceeded(ValueError):
    """A daily limit or cooldown blocks the action; journaled as result=limited."""


def resolve_caller(tenant_id: int):
    """Token, active user, tenant mcp_enabled and membership. Returns (user, tenant)."""
    return auth.require_member(tenant_id)


def ensure_admin(user, tenant, module_key: str | None) -> None:
    """Module (when given) must be enabled and allowed, and the user must be a tenant admin."""
    from apps.tenants.models import TenantUserRole
    from apps.tenants.permissions import has_effective_module_access

    if module_key and not has_effective_module_access(user=user, tenant=tenant, module_key=module_key):
        raise PermissionError(
            f"Access denied: your role does not allow access to module '{module_key}', "
            "or the module is disabled for this tenant"
        )
    if not TenantUserRole.objects.filter(
        tenant=tenant,
        user=user,
        role=TenantUserRole.ROLE_ADMIN,
    ).exists():
        raise PermissionError("Admin role required for this operation")


def caller_context(user) -> tuple[str, str]:
    """(channel, credential_name) of the caller: every MCP token belongs to a human user.

    CHANNEL_SERVICE_KEY stays in AssistantActionLog only for rows written before service keys
    were removed.
    """
    return AssistantActionLog.CHANNEL_USER, ""


def display_name(user) -> str:
    if user is None:
        return ""
    full = (getattr(user, "full_name", "") or "").strip()
    if full:
        return full
    get_full_name = getattr(user, "get_full_name", None)
    full = (get_full_name() if callable(get_full_name) else "").strip()
    return full or (getattr(user, "username", "") or "")


def message_prefix(user, credential_name: str) -> str:
    """Fixed mark at the start of every assistant message to a person (HTML-escaped)."""
    name = (credential_name or "").strip() or display_name(user)
    return f"Ассистент Kolberg по поручению {html.escape(name)}:\n\n"


@dataclass
class ActionEntry:
    """Mutable bits of the journal row that the tool fills in as it learns them."""

    channel: str
    credential_name: str
    target_id: int | None = None
    approval_id: int | None = None
    recipient_user: Any = None
    telegram_message_id: int | None = None
    text: str = ""
    delivery_attempted: bool = False
    tenant: Any = None
    user: Any = None
    action: str = ""
    target_type: str = ""
    row_id: int | None = None
    phase: str = ""


@contextmanager
def action_log(*, tenant, user, action: str, target_type: str, target_id, approval_id=None):
    """Journal one writing tool call: ok, error (any exception) or limited. Re-raises."""
    channel, credential_name = caller_context(user)
    entry = ActionEntry(
        channel=channel,
        credential_name=credential_name,
        target_id=_int_or_none(target_id),
        approval_id=_int_or_none(approval_id),
        tenant=tenant,
        user=user,
        action=action,
        target_type=target_type,
    )
    result = AssistantActionLog.RESULT_OK
    error = ""
    try:
        yield entry
    except AssistantLimitExceeded as exc:
        result = AssistantActionLog.RESULT_LIMITED
        error = str(exc)
        raise
    except Exception as exc:
        result = AssistantActionLog.RESULT_ERROR
        error = str(exc) or type(exc).__name__
        raise
    finally:
        try:
            fields = _row_fields(entry, result=result, error=error)
            if entry.row_id is not None:
                AssistantActionLog.objects.filter(pk=entry.row_id).update(**fields)
            else:
                AssistantActionLog.objects.create(**fields)
        except Exception:
            logger.exception(
                "mcp assistant: failed to write action log tenant_id=%s action=%s target_id=%s",
                getattr(tenant, "pk", None),
                action,
                entry.target_id,
            )


def _row_fields(entry: ActionEntry, *, result: str, error: str) -> dict[str, Any]:
    return {
        "tenant": entry.tenant,
        "action": entry.action,
        "phase": entry.phase,
        "result": result,
        "actor_user": entry.user,
        "channel": entry.channel,
        "credential_name": entry.credential_name[:255],
        "target_type": entry.target_type,
        "target_id": entry.target_id,
        "approval_id": entry.approval_id,
        "recipient_user": entry.recipient_user,
        "telegram_message_id": entry.telegram_message_id,
        "delivery_attempted": entry.delivery_attempted,
        "text": (entry.text or "")[:_TEXT_MAX_CHARS],
        "error": error[:_ERROR_MAX_CHARS],
    }


def tenant_lock_key(tenant) -> tuple[int, int]:
    return _LOCK_NAMESPACE_TENANT, int(tenant.pk)


def user_lock_key(user) -> tuple[int, int]:
    return _LOCK_NAMESPACE_USER, int(user.pk)


def reserve_delivery(entry: ActionEntry, *, lock_key: tuple[int, int], check: Callable[[], None]) -> None:
    """Check a limit and reserve the journal row of this call before its side effect.

    Runs `check` and writes the row (delivery_attempted=True, result=error until action_log
    finishes it) in one transaction under pg_advisory_xact_lock(lock_key), so a concurrent
    call waits and then counts this attempt. If the row cannot be written, the exception
    propagates and the side effect is not performed (fail-closed).
    """
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s::int4, %s::int4)", list(lock_key))
        check()
        entry.delivery_attempted = True
        try:
            row = AssistantActionLog.objects.create(
                **_row_fields(entry, result=AssistantActionLog.RESULT_ERROR, error=_UNFINISHED_ERROR)
            )
        except Exception:
            entry.delivery_attempted = False
            raise
    entry.row_id = row.pk


DELIVERY_KIND = "mcp-action"
ACTION_LOG_BINDER = "apps.mcp_server.assistant_actions.bind_action_log"
QUEUED_NOTE = "Accepted by the Telegram gateway, it will be delivered later. Do not retry."


def bind_action_log(row: AssistantActionLog, telegram_message) -> str:
    """Write the message_id of a message delivered later into its journal row (``TelegramDelivery.binder``)."""
    from apps.modules.telegram_approvals.binders import BIND_ALREADY, BIND_BOUND

    bound = AssistantActionLog.objects.filter(pk=row.pk, telegram_message_id__isnull=True).update(
        telegram_message_id=telegram_message.message_id
    )
    return BIND_BOUND if bound else BIND_ALREADY


def deliver_reserved(
    entry: ActionEntry, *, recipient_id: str, text: str, log: logging.Logger, **send_kwargs
) -> dict[str, Any]:
    """Send the message of a call after ``reserve_delivery``; the key is its journal row.

    Returns the delivery part of the tool answer: ``message_id``, and for a message the gateway
    delivers later also ``status="queued"`` with a note not to retry (it counts toward the limits).
    A refusal raises ValueError, as every failure of a tool does.
    """
    from apps.modules.requests.integration_settings import get_requests_messaging_gateway_settings
    from apps.modules.telegram_approvals.delivery_keys import make_delivery_key
    from apps.modules.telegram_approvals.services import TelegramDispatcher

    tenant = entry.tenant
    log_args = (
        entry.action, tenant.pk, send_kwargs.get("request_id"), getattr(entry.recipient_user, "pk", None)
    )
    try:
        outcome = TelegramDispatcher(tenant).deliver(
            action=get_requests_messaging_gateway_settings(tenant=tenant).send_action,
            recipient_id=recipient_id,
            text=text,
            idempotency_key=make_delivery_key(tenant.pk, DELIVERY_KIND, entry.row_id),
            kind=DELIVERY_KIND,
            link=AssistantActionLog.objects.get(pk=entry.row_id),
            binder=ACTION_LOG_BINDER,
            **send_kwargs,
        )
    except Exception as exc:
        log.exception(
            "mcp assistant: gateway error action=%s tenant_id=%s request_id=%s recipient_user_id=%s", *log_args
        )
        raise ValueError("Messaging gateway failed") from exc
    if not outcome.accepted:
        log.warning(
            "mcp assistant: gateway failed action=%s tenant_id=%s request_id=%s recipient_user_id=%s", *log_args
        )
        raise ValueError("Messaging gateway failed")
    if not outcome.delivered:
        return {"status": "queued", "message_id": None, "note": QUEUED_NOTE}
    # action_log writes it into the journal row when the call ends.
    entry.telegram_message_id = outcome.telegram_message.message_id
    return {"message_id": entry.telegram_message_id}


def _int_or_none(value) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _day_start() -> datetime.datetime:
    return timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)


def _attempts_today(tenant):
    return AssistantActionLog.objects.filter(
        tenant=tenant,
        delivery_attempted=True,
        created_at__gte=_day_start(),
    )


def check_message_limits(*, tenant, request_id: int, recipient_user_id: int) -> None:
    """Raise AssistantLimitExceeded when a send_message would break a limit or the cooldown.

    per_request_recipient counts send_message_to_approver only; per_recipient, per_tenant and
    the cooldown count messages of send_message_to_approver and send_message_to_user together.
    """
    messages = AssistantActionLog.objects.filter(
        tenant=tenant,
        action__in=MESSAGE_ACTIONS,
        delivery_attempted=True,
    )
    today = messages.filter(created_at__gte=_day_start())
    to_recipient = today.filter(recipient_user_id=recipient_user_id)

    per_request = to_recipient.filter(
        action=AssistantActionLog.ACTION_SEND_MESSAGE,
        target_type=AssistantActionLog.TARGET_REQUEST,
        target_id=request_id,
    ).count()
    if per_request >= settings.MCP_ASSISTANT_MSG_PER_REQUEST_RECIPIENT_DAY:
        raise AssistantLimitExceeded("Message limit reached: per_request_recipient")
    if to_recipient.count() >= settings.MCP_ASSISTANT_MSG_PER_RECIPIENT_DAY:
        raise AssistantLimitExceeded("Message limit reached: per_recipient")
    if today.count() >= settings.MCP_ASSISTANT_MSG_PER_TENANT_DAY:
        raise AssistantLimitExceeded("Message limit reached: per_tenant")

    cooldown = settings.MCP_ASSISTANT_MSG_RECIPIENT_COOLDOWN_SECONDS
    if cooldown > 0:
        now = timezone.now()
        last = (
            messages.filter(
                recipient_user_id=recipient_user_id,
                created_at__gte=now - datetime.timedelta(seconds=cooldown),
            )
            .order_by("-created_at")
            .values_list("created_at", flat=True)
            .first()
        )
        if last is not None:
            wait = int(cooldown - (now - last).total_seconds()) + 1
            raise AssistantLimitExceeded(f"Message limit reached: cooldown, retry in {wait} s")


def check_resend_tenant_limit(*, tenant) -> None:
    """Daily ceiling on assistant card resends per tenant (all three card kinds together)."""
    used = _attempts_today(tenant).filter(action__in=RESEND_ACTIONS).count()
    if used >= settings.MCP_ASSISTANT_RESEND_PER_TENANT_DAY:
        raise AssistantLimitExceeded("Resend limit reached for tenant")


def check_comment_tenant_limit(*, tenant) -> None:
    """Daily ceiling on assistant request comments per tenant."""
    used = _attempts_today(tenant).filter(action=AssistantActionLog.ACTION_ADD_COMMENT).count()
    if used >= settings.MCP_ASSISTANT_COMMENT_PER_TENANT_DAY:
        raise AssistantLimitExceeded("Comment limit reached for tenant")


def check_notify_me_limit(*, user) -> None:
    """Daily ceiling on notify_me messages per user, across all tenants."""
    used = AssistantActionLog.objects.filter(
        action=AssistantActionLog.ACTION_NOTIFY_ME,
        recipient_user=user,
        delivery_attempted=True,
        created_at__gte=_day_start(),
    ).count()
    if used >= settings.MCP_ASSISTANT_NOTIFY_ME_PER_USER_DAY:
        raise AssistantLimitExceeded("Notify limit reached: per_user")


def service_error_text(exc) -> str:
    """One-line text of a DRF error raised by a resend service (service wording kept as is)."""
    from rest_framework.exceptions import Throttled

    if isinstance(exc, Throttled):
        return f"retry in {exc.wait} s"
    detail = getattr(exc, "detail", None)
    parts = list(_flatten(detail)) if detail is not None else []
    text = "; ".join(parts) or str(exc)
    return text[:_SERVICE_ERROR_MAX_CHARS]


def _flatten(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _flatten(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _flatten(item)
    else:
        text = str(value).strip()
        if text:
            yield text


# ---------------------------------------------------------------------------
# Package 2: live admins, journaled effects, user messages, comment texts
# ---------------------------------------------------------------------------

SYSTEM_USER_PK = 1  # displayed as "Система" (apps.modules.requests.command_options.system_user)
TECHNICAL_USERNAMES = frozenset({"app"})


def is_technical_user(user) -> bool:
    """The system account (pk=1) and the technical "app" user act for no person."""
    if user is None:
        return True
    username = (getattr(user, "username", "") or "").strip().lower()
    return user.pk == SYSTEM_USER_PK or username in TECHNICAL_USERNAMES


def ensure_live_admin(user, tenant, module_key: str | None) -> None:
    """ensure_admin plus: a live person with an active membership and a linked Telegram chat."""
    from apps.tenants.models import TenantMembership

    ensure_admin(user, tenant, module_key)
    if is_technical_user(user):
        raise PermissionError("Technical accounts may not use this tool")
    if not user.is_active or not TenantMembership.objects.filter(
        user=user, tenant=tenant, is_active=True
    ).exists():
        raise PermissionError("Active membership in this company is required")
    if not user.telegram_chat_id:
        raise PermissionError("Your user has no Telegram chat linked")


@contextmanager
def journaled_effect(entry: ActionEntry):
    """Run a database side effect and write the journal row of this call in one transaction.

    The row (result=ok, delivery_attempted=True) is committed together with the effect;
    action_log then finishes it. If the effect or the row fails, both roll back and
    action_log writes a separate error row, so an effect never stays without a trace.
    """
    try:
        with transaction.atomic():
            yield
            entry.delivery_attempted = True
            row = AssistantActionLog.objects.create(
                **_row_fields(entry, result=AssistantActionLog.RESULT_OK, error="")
            )
    except Exception:
        entry.delivery_attempted = False
        raise
    entry.row_id = row.pk


def check_user_message_limits(*, tenant, recipient_user_id: int) -> None:
    """Limits of send_message_to_user (same settings as send_message_to_approver).

    Only executed sends count (delivery_attempted=True); dry_run previews never do. Messages of
    send_message_to_approver count too, so switching tools does not bypass a limit.
    """
    messages = AssistantActionLog.objects.filter(
        tenant=tenant,
        action__in=MESSAGE_ACTIONS,
        delivery_attempted=True,
    )
    today = messages.filter(created_at__gte=_day_start())
    if today.filter(recipient_user_id=recipient_user_id).count() >= settings.MCP_ASSISTANT_MSG_PER_RECIPIENT_DAY:
        raise AssistantLimitExceeded("Message limit reached: per_recipient")
    if today.count() >= settings.MCP_ASSISTANT_MSG_PER_TENANT_DAY:
        raise AssistantLimitExceeded("Message limit reached: per_tenant")

    cooldown = settings.MCP_ASSISTANT_MSG_RECIPIENT_COOLDOWN_SECONDS
    if cooldown > 0:
        now = timezone.now()
        last = (
            messages.filter(
                recipient_user_id=recipient_user_id,
                created_at__gte=now - datetime.timedelta(seconds=cooldown),
            )
            .order_by("-created_at")
            .values_list("created_at", flat=True)
            .first()
        )
        if last is not None:
            wait = int(cooldown - (now - last).total_seconds()) + 1
            raise AssistantLimitExceeded(f"Message limit reached: cooldown, retry in {wait} s")


def _executed_today(tenant, action: str):
    return _attempts_today(tenant).filter(action=action, phase=AssistantActionLog.PHASE_EXECUTE)


def check_reject_tenant_limit(*, tenant) -> None:
    """Daily ceiling on executed reject_request calls per tenant (0 = tool switched off)."""
    if _executed_today(tenant, AssistantActionLog.ACTION_REJECT_REQUEST).count() >= (
        settings.MCP_ASSISTANT_REJECT_PER_TENANT_DAY
    ):
        raise AssistantLimitExceeded("Reject limit reached for tenant")


def check_link_tenant_limit(*, tenant) -> None:
    """Daily ceiling on executed link_expense_to_request calls per tenant (0 = tool switched off)."""
    if _executed_today(tenant, AssistantActionLog.ACTION_LINK_EXPENSE).count() >= (
        settings.MCP_ASSISTANT_LINK_PER_TENANT_DAY
    ):
        raise AssistantLimitExceeded("Link limit reached for tenant")


def check_under_lock(*, lock_key: tuple[int, int], check: Callable[[], None]) -> None:
    """Run `check` under pg_advisory_xact_lock(lock_key) in the caller's open transaction.

    Called first inside journaled_effect: the lock is held until the effect and its journal
    row commit, so a concurrent call waits and then counts this one.
    """
    if not connection.in_atomic_block:
        raise RuntimeError("check_under_lock must run inside a transaction")
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s::int4, %s::int4)", list(lock_key))
    check()


def rejection_comment_text(reason: str) -> str:
    """Comment of the admin's rejecting approval row (the reason the owner gave)."""
    return COMMENT_PREFIX + reason


_DISCREPANCY_RU = {
    "amount": "сумма расхода {expense} ≠ сумма заявки {request}",
    "date_window": "дата расхода {expense} далеко от даты оплаты заявки {request}",
    "vendor": "контрагент расхода «{expense}» ≠ контрагент заявки «{request}»",
}


def _discrepancies_ru(discrepancies) -> str:
    parts = [
        _DISCREPANCY_RU[d["kind"]].format(expense=d.get("expense") or "—", request=d.get("request") or "—")
        for d in discrepancies
        if d.get("kind") in _DISCREPANCY_RU
    ]
    return "; ".join(parts)


def expense_link_comment_text(*, actor_name: str, expense_label: str, discrepancies, previous_label: str = "") -> str:
    """Comment from "Система" on a request linked to an expense by the assistant."""
    text = f"Заявка привязана к расходу {expense_label} вручную по поручению {actor_name} (ассистент)."
    if previous_label:
        text += f" Прежняя привязка: {previous_label}."
    details = _discrepancies_ru(discrepancies)
    if details:
        text += f" Расхождения: {details}."
    return text


def expense_unlink_comment_text(*, actor_name: str, expense_label: str, new_request_id: int) -> str:
    """Comment from "Система" on a request whose expense was moved to another request."""
    return (
        f"Привязка к расходу {expense_label} снята: расход привязан к заявке #{new_request_id} "
        f"вручную по поручению {actor_name} (ассистент)."
    )


_EXPENSE_KIND_RU = {"bank": "банка", "cash": "кассы", "card": "карты"}


def expense_number_label_text(doc_no: str) -> str:
    """Label of a document number typed into a request but never resolved to an expense."""
    return f"№{doc_no} (номер документа без найденного расхода)"


def expense_label_text(*, kind: str, expense_id, doc_no: str = "", day=None, amount=None) -> str:
    """Human label of an expense in comments, e.g. "расход банка #12 (№34 от 01.02.2026, 100.00)"."""
    label = f"расход {_EXPENSE_KIND_RU.get(kind, kind)} #{expense_id}"
    details = []
    if doc_no:
        details.append(f"№{doc_no}")
    if day is not None:
        details.append(f"от {day:%d.%m.%Y}")
    if amount is not None:
        details.append(str(amount))
    if details:
        label += " (" + ", ".join(details) + ")"
    return label
