"""MCP tools for the AI assistant: who holds a request, card resends, messages to
approvers, notes to the caller (notify_me), request comments and the journal of these actions.

Writing tools follow one order: resolve_caller -> action_log -> ensure_admin_or_director,
so every call that reaches the tenant leaves exactly one AssistantActionLog row.
Shared plumbing (journal, limits, marks) lives in apps/mcp_server/assistant_actions.py.
"""

from __future__ import annotations

import datetime
import html
import logging
from typing import Any

from django.conf import settings
from django.utils import timezone

from apps.mcp_server.assistant_actions import (
    COMMENT_MAX_CHARS,
    COMMENT_PREFIX,
    action_log,
    check_comment_tenant_limit,
    check_message_limits,
    check_notify_me_limit,
    check_resend_tenant_limit,
    display_name,
    ensure_admin_or_director,
    message_prefix,
    reserve_delivery,
    resolve_caller,
    service_error_text,
    tenant_lock_key,
    user_lock_key,
)
from apps.mcp_server.auth import require_admin_or_director, require_module_access
from apps.mcp_server.models import AssistantActionLog
from apps.mcp_server.utils import json_safe

logger = logging.getLogger(__name__)

REQUESTS_MODULE = "requests"
INVESTMENTS_MODULE = "investments"
_MAX_LIMIT = 200


def _get_request(tenant, request_id: int):
    from apps.modules.requests.models import Request

    r = Request.objects.filter(id=request_id, tenant=tenant).first()
    if r is None:
        raise ValueError(f"Request {request_id} not found in this tenant")
    return r


def _card_in_private_chat(tm, user) -> bool:
    if tm is None or not getattr(user, "telegram_chat_id", None):
        return False
    return str(tm.recipient_id) == str(user.telegram_chat_id)


# ---------------------------------------------------------------------------
# Read tools
# ---------------------------------------------------------------------------

def get_request_holders(tenant_id: int, request_id: int) -> dict[str, Any]:
    """Pending approvers of the current step of a request, with their card state."""
    user, tenant = require_module_access(tenant_id, REQUESTS_MODULE)
    ensure_admin_or_director(user, tenant, None)

    from apps.modules.requests.models import Approval
    from apps.modules.telegram_approvals.services import (
        RESEND_COOLDOWN_SECONDS,
        RESEND_MAX,
        _current_pending_step,
    )

    r = _get_request(tenant, request_id)
    current_step = _current_pending_step(r)
    holders: list[dict[str, Any]] = []
    if current_step is not None:
        approvals = (
            Approval.objects.filter(request=r, step=current_step, decision=Approval.DECISION_PENDING)
            .select_related("approver_user", "telegram_message")
            .order_by("id")
        )
        now = timezone.now()
        for a in approvals:
            approver = a.approver_user
            tm = a.telegram_message if a.telegram_message_id else None
            has_telegram = bool(approver.telegram_chat_id)
            has_card = tm is not None
            in_private = _card_in_private_chat(tm, approver)
            available_at = None
            if tm is not None and tm.last_resend_at is not None:
                candidate = tm.last_resend_at + datetime.timedelta(seconds=RESEND_COOLDOWN_SECONDS)
                if candidate > now:
                    available_at = candidate
            resend_count = tm.resend_count if tm is not None else 0
            holders.append({
                "approval_id": a.id,
                "user_id": approver.id,
                "name": display_name(approver),
                "step": a.step,
                "step_type": a.step_type,
                "has_telegram": has_telegram,
                "has_card": has_card,
                "card_in_private_chat": in_private,
                "card_sent_at": tm.sent_at if tm is not None else None,
                "resend_count": resend_count,
                "resend_available_at": available_at,
                "can_resend": has_card and resend_count < RESEND_MAX and available_at is None,
                "can_message": in_private and has_telegram,
            })

    return json_safe({
        "request_id": r.id,
        "status": r.status,
        "current_step": current_step,
        "holders": holders,
    })


def list_assistant_actions(
    tenant_id: int,
    request_id: int = 0,
    days: int = 7,
    action: str = "",
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Journal of assistant write actions in this tenant, newest first."""
    _, tenant = require_admin_or_director(tenant_id)

    max_days = settings.MCP_ASSISTANT_ACTIONS_MAX_DAYS
    days = int(days)
    if days < 1 or days > max_days:
        raise ValueError(f"'days' must be between 1 and {max_days}")
    limit = int(limit)
    if limit < 1 or limit > _MAX_LIMIT:
        raise ValueError(f"'limit' must be between 1 and {_MAX_LIMIT}")
    valid_actions = [value for value, _ in AssistantActionLog.ACTION_CHOICES]
    if action and action not in valid_actions:
        raise ValueError(f"Unknown action '{action}'. Allowed: {', '.join(valid_actions)}")

    qs = AssistantActionLog.objects.filter(
        tenant=tenant,
        created_at__gte=timezone.now() - datetime.timedelta(days=days),
    ).select_related("actor_user")
    if request_id:
        qs = qs.filter(target_type=AssistantActionLog.TARGET_REQUEST, target_id=int(request_id))
    if action:
        qs = qs.filter(action=action)

    return json_safe([
        {
            "id": row.id,
            "created_at": row.created_at,
            "action": row.action,
            "result": row.result,
            "actor_user_id": row.actor_user_id,
            "actor_name": display_name(row.actor_user),
            "channel": row.channel,
            "credential_name": row.credential_name,
            "target_type": row.target_type,
            "target_id": row.target_id,
            "approval_id": row.approval_id,
            "recipient_user_id": row.recipient_user_id,
            "telegram_message_id": row.telegram_message_id,
            "delivery_attempted": row.delivery_attempted,
            "text": row.text,
            "error": row.error,
        }
        for row in qs.order_by("-created_at", "-id")[:limit]
    ])


# ---------------------------------------------------------------------------
# Card resends
# ---------------------------------------------------------------------------

def _run_resend(call, *, tenant, approval_id: int):
    """Call a resend service and turn its refusals and gateway failure into ValueError."""
    from rest_framework.exceptions import Throttled, ValidationError

    try:
        tm = call()
    except Throttled as exc:
        raise ValueError("Resend cooldown: " + service_error_text(exc)) from exc
    except ValidationError as exc:
        raise ValueError("Resend refused: " + service_error_text(exc)) from exc
    if tm is None:
        logger.warning(
            "mcp assistant: gateway failed resend tenant_id=%s approval_id=%s", tenant.id, approval_id
        )
        raise ValueError("Messaging gateway failed")
    return tm


def resend_request_approval_card(tenant_id: int, request_id: int, approval_id: int) -> dict[str, Any]:
    """Re-send the Telegram card of one pending approval of a request."""
    user, tenant = resolve_caller(tenant_id)
    with action_log(
        tenant=tenant,
        user=user,
        action=AssistantActionLog.ACTION_RESEND_REQUEST_CARD,
        target_type=AssistantActionLog.TARGET_REQUEST,
        target_id=request_id,
        approval_id=approval_id,
    ) as entry:
        ensure_admin_or_director(user, tenant, REQUESTS_MODULE)
        check_resend_tenant_limit(tenant=tenant)

        from apps.modules.requests.models import Approval
        from apps.modules.telegram_approvals.services import resend_approval_card

        r = _get_request(tenant, request_id)
        approval = (
            Approval.objects.filter(pk=approval_id, request_id=r.id, request__tenant=tenant)
            .select_related("approver_user")
            .first()
        )
        if approval is None:
            raise ValueError("Approval not found in this request")
        entry.recipient_user = approval.approver_user

        reserve_delivery(
            entry, lock_key=tenant_lock_key(tenant), check=lambda: check_resend_tenant_limit(tenant=tenant)
        )
        tm = _run_resend(
            lambda: resend_approval_card(approval_pk=approval.pk, actor_user=user),
            tenant=tenant,
            approval_id=approval.pk,
        )
        entry.telegram_message_id = tm.message_id
        return {
            "ok": True,
            "approval_id": approval.pk,
            "request_id": r.id,
            "resend_count": tm.resend_count,
        }


def _resend_invest_card(*, tenant_id: int, approval_id: int, action: str, target_type: str, model, parent_attr: str, service):
    user, tenant = resolve_caller(tenant_id)
    with action_log(
        tenant=tenant,
        user=user,
        action=action,
        target_type=target_type,
        target_id=None,
        approval_id=approval_id,
    ) as entry:
        ensure_admin_or_director(user, tenant, INVESTMENTS_MODULE)
        check_resend_tenant_limit(tenant=tenant)

        approval = model.objects.filter(pk=approval_id, tenant=tenant).select_related("approver_user").first()
        if approval is None:
            raise ValueError("Approval not found in this tenant")
        entry.target_id = getattr(approval, f"{parent_attr}_id")
        entry.recipient_user = approval.approver_user
        had_card = approval.telegram_message_id is not None

        reserve_delivery(
            entry, lock_key=tenant_lock_key(tenant), check=lambda: check_resend_tenant_limit(tenant=tenant)
        )
        tm = _run_resend(
            lambda: service(tenant=tenant, approval_pk=approval.pk, actor_user=user),
            tenant=tenant,
            approval_id=approval.pk,
        )
        entry.telegram_message_id = tm.message_id
        return {
            "ok": True,
            "approval_id": approval.pk,
            "resend_count": tm.resend_count,
            "first_send": not had_card,
        }


def resend_invest_return_approval_card(tenant_id: int, approval_id: int) -> dict[str, Any]:
    """Re-send (or send for the first time) the card of a pending payout approval."""
    from apps.modules.investments.approval_resend_services import resend_invest_return_approval_card as service
    from apps.modules.investments.models import InvestmentReturnApproval

    return _resend_invest_card(
        tenant_id=tenant_id,
        approval_id=approval_id,
        action=AssistantActionLog.ACTION_RESEND_INVEST_RETURN_CARD,
        target_type=AssistantActionLog.TARGET_INVEST_RETURN,
        model=InvestmentReturnApproval,
        parent_attr="invest_return",
        service=service,
    )


def resend_project_investment_approval_card(tenant_id: int, approval_id: int) -> dict[str, Any]:
    """Re-send (or send for the first time) the card of a pending project investment approval."""
    from apps.modules.investments.approval_resend_services import (
        resend_project_investment_approval_card as service,
    )
    from apps.modules.investments.models import ProjectInvestmentApproval

    return _resend_invest_card(
        tenant_id=tenant_id,
        approval_id=approval_id,
        action=AssistantActionLog.ACTION_RESEND_PROJECT_INVESTMENT_CARD,
        target_type=AssistantActionLog.TARGET_PROJECT_INVESTMENT,
        model=ProjectInvestmentApproval,
        parent_attr="project_investment",
        service=service,
    )


# ---------------------------------------------------------------------------
# Message to an approver
# ---------------------------------------------------------------------------

def _pending_card_approval(r, recipient):
    """Pending approval of `recipient` on this request with a card: current step first, else the latest step."""
    from apps.modules.requests.models import Approval
    from apps.modules.telegram_approvals.services import _current_pending_step

    qs = Approval.objects.filter(
        request=r,
        approver_user=recipient,
        decision=Approval.DECISION_PENDING,
        telegram_message__isnull=False,
    ).select_related("telegram_message")
    current_step = _current_pending_step(r)
    approval = None
    if current_step is not None:
        approval = qs.filter(step=current_step).order_by("id").first()
    return approval or qs.order_by("-step", "-id").first()


def send_message_to_approver(tenant_id: int, request_id: int, user_id: int, text: str) -> dict[str, Any]:
    """Send a marked message to an approver as a reply to their approval card."""
    user, tenant = resolve_caller(tenant_id)
    with action_log(
        tenant=tenant,
        user=user,
        action=AssistantActionLog.ACTION_SEND_MESSAGE,
        target_type=AssistantActionLog.TARGET_REQUEST,
        target_id=request_id,
    ) as entry:
        ensure_admin_or_director(user, tenant, REQUESTS_MODULE)

        from django.contrib.auth import get_user_model

        from apps.modules.requests.integration_settings import get_requests_messaging_gateway_settings
        from apps.modules.requests.models import Approval
        from apps.modules.telegram_approvals.services import TelegramDispatcher
        from apps.tenants.models import TenantMembership

        body = (text or "").strip()
        max_chars = settings.MCP_ASSISTANT_MESSAGE_MAX_CHARS
        if not body:
            raise ValueError("Message text must not be empty")
        if len(body) > max_chars:
            raise ValueError(f"Message text is too long (max {max_chars} characters)")

        r = _get_request(tenant, request_id)

        recipient = get_user_model().objects.filter(pk=user_id, is_active=True).first()
        if recipient is None or not TenantMembership.objects.filter(
            user=recipient, tenant=tenant, is_active=True
        ).exists():
            raise ValueError(f"User {user_id} is not an active member of this tenant")
        entry.recipient_user = recipient

        if not recipient.telegram_chat_id:
            raise ValueError("Recipient has no Telegram chat linked")

        approval = _pending_card_approval(r, recipient)
        if approval is None:
            raise ValueError("Recipient has no pending approval card for this request")
        entry.approval_id = approval.id
        if not _card_in_private_chat(approval.telegram_message, recipient):
            raise ValueError("Approver card was not sent to the approver private chat")

        check_message_limits(tenant=tenant, request_id=r.id, recipient_user_id=recipient.id)

        final_text = message_prefix(user, entry.credential_name) + html.escape(body)
        entry.text = final_text

        # The card may have been re-sent meanwhile: reply to its current message_id.
        approval = (
            Approval.objects.filter(pk=approval.pk, decision=Approval.DECISION_PENDING)
            .select_related("telegram_message")
            .first()
        )
        tm = approval.telegram_message if approval is not None and approval.telegram_message_id else None
        if tm is None:
            raise ValueError("Recipient has no pending approval card for this request")
        if not _card_in_private_chat(tm, recipient):
            raise ValueError("Approver card was not sent to the approver private chat")

        reserve_delivery(
            entry,
            lock_key=tenant_lock_key(tenant),
            check=lambda: check_message_limits(tenant=tenant, request_id=r.id, recipient_user_id=recipient.id),
        )
        log_args = (tenant.id, r.id, recipient.id)
        try:
            sent = TelegramDispatcher(tenant).send(
                action=get_requests_messaging_gateway_settings(tenant=tenant).send_action,
                recipient_id=tm.recipient_id,
                text=final_text,
                reply_to_message_id=tm.message_id,
                request_id=r.id,
                approval_id=approval.id,
            )
        except Exception as exc:
            logger.exception(
                "mcp assistant: gateway error send_message tenant_id=%s request_id=%s recipient_user_id=%s",
                *log_args,
            )
            raise ValueError("Messaging gateway failed") from exc
        if sent is None:
            logger.warning(
                "mcp assistant: gateway failed send_message tenant_id=%s request_id=%s recipient_user_id=%s",
                *log_args,
            )
            raise ValueError("Messaging gateway failed")

        entry.telegram_message_id = sent.message_id
        return {
            "ok": True,
            "request_id": r.id,
            "recipient_user_id": recipient.id,
            "approval_id": approval.id,
            "reply_to_message_id": tm.message_id,
            "message_id": sent.message_id,
        }


# ---------------------------------------------------------------------------
# Note to the caller
# ---------------------------------------------------------------------------

def notify_me(tenant_id: int, text: str) -> dict[str, Any]:
    """Send a text to the caller's own private Telegram chat through this company's bot."""
    user, tenant = resolve_caller(tenant_id)
    with action_log(
        tenant=tenant,
        user=user,
        action=AssistantActionLog.ACTION_NOTIFY_ME,
        target_type=AssistantActionLog.TARGET_USER,
        target_id=user.pk,
    ) as entry:
        ensure_admin_or_director(user, tenant, None)

        from apps.modules.requests.integration_settings import get_requests_messaging_gateway_settings
        from apps.modules.telegram_approvals.services import TelegramDispatcher

        body = (text or "").strip()
        max_chars = settings.MCP_ASSISTANT_NOTIFY_ME_MAX_CHARS
        if not body:
            raise ValueError("Message text must not be empty")
        if len(body) > max_chars:
            raise ValueError(f"Message text is too long (max {max_chars} characters)")

        entry.recipient_user = user
        if not user.telegram_chat_id:
            raise ValueError("Your user has no Telegram chat linked")
        entry.text = body

        check_notify_me_limit(user=user)
        reserve_delivery(entry, lock_key=user_lock_key(user), check=lambda: check_notify_me_limit(user=user))
        log_args = (tenant.id, user.id)
        try:
            sent = TelegramDispatcher(tenant).send(
                action=get_requests_messaging_gateway_settings(tenant=tenant).send_action,
                recipient_id=str(user.telegram_chat_id),
                text=body,
            )
        except Exception as exc:
            logger.exception("mcp assistant: gateway error notify_me tenant_id=%s user_id=%s", *log_args)
            raise ValueError("Messaging gateway failed") from exc
        if sent is None:
            logger.warning("mcp assistant: gateway failed notify_me tenant_id=%s user_id=%s", *log_args)
            raise ValueError("Messaging gateway failed")

        entry.telegram_message_id = sent.message_id
        return {"ok": True, "message_id": sent.message_id}


# ---------------------------------------------------------------------------
# Request comment
# ---------------------------------------------------------------------------

def add_request_comment(tenant_id: int, request_id: int, body: str) -> dict[str, Any]:
    """Add a marked comment to a request on behalf of the token user."""
    user, tenant = resolve_caller(tenant_id)
    with action_log(
        tenant=tenant,
        user=user,
        action=AssistantActionLog.ACTION_ADD_COMMENT,
        target_type=AssistantActionLog.TARGET_REQUEST,
        target_id=request_id,
    ) as entry:
        ensure_admin_or_director(user, tenant, REQUESTS_MODULE)

        from apps.modules.requests.models import RequestComment
        from apps.modules.telegram_approvals.services import refresh_request_messages

        r = _get_request(tenant, request_id)
        clean = (body or "").strip()
        if not clean:
            raise ValueError("Comment body must not be empty")
        full_body = COMMENT_PREFIX + clean
        if len(full_body) > COMMENT_MAX_CHARS:
            raise ValueError(
                f"Comment is too long (max {COMMENT_MAX_CHARS - len(COMMENT_PREFIX)} characters)"
            )

        check_comment_tenant_limit(tenant=tenant)
        entry.text = full_body
        reserve_delivery(
            entry, lock_key=tenant_lock_key(tenant), check=lambda: check_comment_tenant_limit(tenant=tenant)
        )
        comment = RequestComment.objects.create(request=r, created_by=user, body=full_body)
        try:
            refresh_request_messages(request_obj=r)
        except Exception:
            logger.exception(
                "mcp assistant: failed to refresh messages after comment request_id=%s", r.pk
            )
        return json_safe({
            "id": comment.id,
            "request_id": r.id,
            "author_id": user.id,
            "body": comment.body,
            "created_at": comment.created_at,
        })
