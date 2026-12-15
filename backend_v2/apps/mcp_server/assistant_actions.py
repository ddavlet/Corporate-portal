"""
Shared plumbing for the assistant write tools (apps/mcp_server/tools/assistant.py).

- resolve_caller / ensure_admin_or_director: token + membership first, then the role
  check inside action_log, so a role denial is journaled as an error.
- action_log: writes exactly one AssistantActionLog row per writing tool call.
- reserve_delivery: under a transaction-scoped advisory lock, checks a limit and writes
  that row (delivery_attempted=True) BEFORE the side effect, so concurrent calls see it
  and nothing is sent when the row cannot be written; action_log then finishes the row.
- check_*_limit(s): daily (Asia/Tashkent) limits over every reserved attempt
  (delivery_attempted=True), whatever its result.
- service_error_text: flattens DRF errors of the resend services into one line.
- message_prefix / COMMENT_PREFIX: the fixed assistant marks shown to people.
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


class AssistantLimitExceeded(ValueError):
    """A daily limit or cooldown blocks the action; journaled as result=limited."""


def resolve_caller(tenant_id: int):
    """Token, active user, tenant mcp_enabled and membership. Returns (user, tenant)."""
    return auth.require_member(tenant_id)


def ensure_admin_or_director(user, tenant, module_key: str | None) -> None:
    """Module (when given) must be enabled and allowed, and the user must be admin or director."""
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
        role__in=[TenantUserRole.ROLE_ADMIN, TenantUserRole.ROLE_DIRECTOR],
    ).exists():
        raise PermissionError("Admin or Director role required for this operation")


def caller_context(user) -> tuple[str, str]:
    """(channel, credential_name) of the current token: service key name or a human user."""
    from apps.mcp_server.models import McpServiceCredential

    try:
        token = auth._get_token()
    except PermissionError:
        token = ""
    if token and auth._is_service_claim(token):
        name = (
            McpServiceCredential.objects.filter(service_user_id=getattr(user, "pk", None))
            .values_list("name", flat=True)
            .first()
        )
        return AssistantActionLog.CHANNEL_SERVICE_KEY, name or ""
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
    """Raise AssistantLimitExceeded when a send_message would break a limit or the cooldown."""
    messages = AssistantActionLog.objects.filter(
        tenant=tenant,
        action=AssistantActionLog.ACTION_SEND_MESSAGE,
        delivery_attempted=True,
    )
    today = messages.filter(created_at__gte=_day_start())
    to_recipient = today.filter(recipient_user_id=recipient_user_id)

    per_request = to_recipient.filter(
        target_type=AssistantActionLog.TARGET_REQUEST, target_id=request_id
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
