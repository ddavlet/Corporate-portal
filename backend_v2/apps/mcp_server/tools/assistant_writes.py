"""MCP assistant tools, package 2: find a company user, message a user, reject a request,
link an expense to a request. Live tenant admins only (ensure_live_admin).

Writing tools take dry_run (default True): dry_run=True only describes what would change
and journals a preview row; dry_run=False performs the action. The agent must show the
preview to the owner and run dry_run=False only after the owner's "yes" (server
instructions); this is not enforced technically, the journal is the trail.

Order of every tool: resolve_caller -> action_log -> ensure_live_admin, so each call that
reaches the tenant leaves exactly one AssistantActionLog row. Database effects and their
journal row are committed together (journaled_effect). Russian texts shown to people
live in apps/mcp_server/assistant_actions.py.
"""

from __future__ import annotations

import html
import logging
from datetime import date, datetime
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.mcp_server.assistant_actions import (
    action_log,
    check_link_tenant_limit,
    check_reject_tenant_limit,
    check_under_lock,
    check_user_message_limits,
    display_name,
    ensure_admin,
    ensure_live_admin,
    expense_label_text,
    expense_link_comment_text,
    expense_number_label_text,
    expense_unlink_comment_text,
    is_technical_user,
    journaled_effect,
    message_prefix,
    rejection_comment_text,
    reserve_delivery,
    resolve_caller,
    service_error_text,
    tenant_lock_key,
)
from apps.mcp_server.models import AssistantActionLog
from apps.mcp_server.utils import json_safe

logger = logging.getLogger(__name__)

REQUESTS_MODULE = "requests"
REASON_MAX_CHARS = 1000
FIND_USER_MAX_LIMIT = 50
# expense_type -> module key that must be enabled and allowed (apps/modules/*/registry.py).
EXPENSE_MODULES = {"bank": "bank", "cash": "cash", "card": "corporate_card"}
FLAG_ALLOW_MISMATCH = "allow_mismatch"
FLAG_REPLACE_EXISTING = "replace_existing"
AMOUNT_MISMATCH_WARNING = (
    "Amounts differ: the compliance report matches links by amount, so it will not see this link "
    "and will keep showing the expense as without a request."
)
PORTAL_EDIT_WARNING = (
    "The portal cannot find this expense again from the request (document number, year or amount "
    "differ): the link will be dropped silently if anyone edits and saves the request in the portal."
)


def _phase(dry_run: bool) -> str:
    return AssistantActionLog.PHASE_PREVIEW if dry_run else AssistantActionLog.PHASE_EXECUTE


def _api_error(exc) -> Exception:
    """DRF refusal of the requests module as PermissionError / ValueError for the tool wrappers."""
    from rest_framework.exceptions import NotAuthenticated, PermissionDenied

    text = service_error_text(exc)
    if isinstance(exc, (PermissionDenied, NotAuthenticated)):
        return PermissionError(text)
    return ValueError(text)


def _get_request(tenant, request_id: int):
    from apps.modules.requests.models import Request

    r = Request.objects.filter(id=request_id, tenant=tenant).select_related("vendor_ref", "requester").first()
    if r is None:
        raise ValueError(f"Request {request_id} not found in this tenant")
    return r


def _active_member(tenant, user_id: int):
    from django.contrib.auth import get_user_model

    from apps.tenants.models import TenantMembership

    member = get_user_model().objects.filter(pk=user_id, is_active=True).first()
    if (
        member is None
        or is_technical_user(member)
        or not TenantMembership.objects.filter(user=member, tenant=tenant, is_active=True).exists()
    ):
        raise ValueError(f"User {user_id} is not an active member of this tenant")
    return member


# ---------------------------------------------------------------------------
# find_company_user
# ---------------------------------------------------------------------------

def find_company_user(tenant_id: int, query: str, limit: int = 20) -> list[dict[str, Any]]:
    """Active members of this tenant whose name or username contains `query` (case-insensitive)."""
    user, tenant = resolve_caller(tenant_id)
    with action_log(
        tenant=tenant,
        user=user,
        action=AssistantActionLog.ACTION_FIND_USER,
        target_type=AssistantActionLog.TARGET_USER,
        target_id=None,
    ):
        ensure_live_admin(user, tenant, None)

        from django.contrib.auth import get_user_model

        from apps.mcp_server.assistant_actions import SYSTEM_USER_PK, TECHNICAL_USERNAMES
        from apps.tenants.models import TenantMembership, TenantUserRole

        needle = (query or "").strip()
        if not needle:
            raise ValueError("Query must not be empty")
        limit = int(limit)
        if limit < 1 or limit > FIND_USER_MAX_LIMIT:
            raise ValueError(f"'limit' must be between 1 and {FIND_USER_MAX_LIMIT}")

        member_ids = TenantMembership.objects.filter(tenant=tenant, is_active=True).values("user_id")
        technical = Q(pk=SYSTEM_USER_PK)
        for username in TECHNICAL_USERNAMES:
            technical |= Q(username__iexact=username)
        users = list(
            get_user_model()
            .objects.filter(pk__in=member_ids, is_active=True)
            .exclude(technical)
            .filter(
                Q(full_name__icontains=needle)
                | Q(username__icontains=needle)
                | Q(first_name__icontains=needle)
                | Q(last_name__icontains=needle)
            )
            .order_by("full_name", "username", "id")[:limit]
        )
        roles: dict[int, list[str]] = {}
        for user_id, role in (
            TenantUserRole.objects.filter(tenant=tenant, user_id__in=[u.pk for u in users])
            .order_by("role")
            .values_list("user_id", "role")
        ):
            roles.setdefault(user_id, []).append(role)
        return [
            {
                "user_id": u.pk,
                "name": display_name(u),
                "username": u.username,
                "roles": roles.get(u.pk, []),
                "has_telegram": bool(u.telegram_chat_id),
            }
            for u in users
        ]


# ---------------------------------------------------------------------------
# send_message_to_user
# ---------------------------------------------------------------------------

def _bot_label(tenant) -> str:
    username = (getattr(tenant, "telegram_bot_username", "") or "").strip().lstrip("@")
    return f"@{username}" if username else f"{tenant.name} company bot"


def send_message_to_user(tenant_id: int, user_id: int, text: str, dry_run: bool = True) -> dict[str, Any]:
    """Send a marked message to a member's private Telegram chat through this company's bot."""
    user, tenant = resolve_caller(tenant_id)
    with action_log(
        tenant=tenant,
        user=user,
        action=AssistantActionLog.ACTION_SEND_USER_MESSAGE,
        target_type=AssistantActionLog.TARGET_USER,
        target_id=user_id,
    ) as entry:
        entry.phase = _phase(dry_run)
        ensure_live_admin(user, tenant, None)

        from apps.modules.requests.integration_settings import get_requests_messaging_gateway_settings
        from apps.modules.telegram_approvals.services import TelegramDispatcher

        body = (text or "").strip()
        max_chars = settings.MCP_ASSISTANT_MESSAGE_MAX_CHARS
        if not body:
            raise ValueError("Message text must not be empty")
        if len(body) > max_chars:
            raise ValueError(f"Message text is too long (max {max_chars} characters)")

        recipient = _active_member(tenant, user_id)
        entry.recipient_user = recipient
        if not recipient.telegram_chat_id:
            raise ValueError("Recipient has no Telegram chat linked")

        final_text = message_prefix(user, entry.credential_name) + html.escape(body)
        entry.text = final_text

        if dry_run:
            return {
                "mode": "preview",
                "recipient": {
                    "user_id": recipient.pk,
                    "name": display_name(recipient),
                    "username": recipient.username,
                },
                "bot": _bot_label(tenant),
                "text": final_text,
                "next_step": "Show this to the owner; call again with dry_run=false only after their yes.",
            }

        check_user_message_limits(tenant=tenant, recipient_user_id=recipient.pk)
        reserve_delivery(
            entry,
            lock_key=tenant_lock_key(tenant),
            check=lambda: check_user_message_limits(tenant=tenant, recipient_user_id=recipient.pk),
        )
        log_args = (tenant.id, recipient.pk)
        try:
            sent = TelegramDispatcher(tenant).send(
                action=get_requests_messaging_gateway_settings(tenant=tenant).send_action,
                recipient_id=str(recipient.telegram_chat_id),
                text=final_text,
            )
        except Exception as exc:
            logger.exception(
                "mcp assistant: gateway error send_message_to_user tenant_id=%s recipient_user_id=%s", *log_args
            )
            raise ValueError("Messaging gateway failed") from exc
        if sent is None:
            logger.warning(
                "mcp assistant: gateway failed send_message_to_user tenant_id=%s recipient_user_id=%s", *log_args
            )
            raise ValueError("Messaging gateway failed")

        entry.telegram_message_id = sent.message_id
        return {"ok": True, "mode": "execute", "recipient_user_id": recipient.pk, "message_id": sent.message_id}


# ---------------------------------------------------------------------------
# reject_request
# ---------------------------------------------------------------------------

def reject_request(tenant_id: int, request_id: int, reason: str, dry_run: bool = True) -> dict[str, Any]:
    """Reject a request in work on behalf of the caller (a tenant admin), as in the portal."""
    user, tenant = resolve_caller(tenant_id)
    with action_log(
        tenant=tenant,
        user=user,
        action=AssistantActionLog.ACTION_REJECT_REQUEST,
        target_type=AssistantActionLog.TARGET_REQUEST,
        target_id=request_id,
    ) as entry:
        entry.phase = _phase(dry_run)
        ensure_live_admin(user, tenant, REQUESTS_MODULE)

        from rest_framework.exceptions import APIException

        from apps.modules.requests.admin_rejection import admin_rejection_plan, reject_request_as_admin

        clean = (reason or "").strip()
        if not clean:
            raise ValueError("Reason must not be empty")
        if len(clean) > REASON_MAX_CHARS:
            raise ValueError(f"Reason is too long (max {REASON_MAX_CHARS} characters)")

        r = _get_request(tenant, request_id)
        try:
            plan = admin_rejection_plan(tenant=tenant, request_obj=r, admin_user=user)
        except APIException as exc:
            raise _api_error(exc) from exc
        comment = rejection_comment_text(clean)
        entry.text = comment
        entry.approval_id = plan.own_approval_id

        if dry_run:
            return json_safe({
                "mode": "preview",
                "request": _request_summary(r),
                "step": plan.step,
                "step_type": plan.step_type,
                "will_create_admin_approval": plan.will_create_admin_approval,
                "comment": comment,
                "effect": (
                    "Request becomes REJECTED with your name as the rejecting approver; other pending "
                    "approvals are cancelled, Telegram cards are refreshed and rejection hooks run "
                    "exactly as for a rejection in the portal."
                ),
                "next_step": "Show this to the owner; call again with dry_run=false only after their yes.",
            })

        check_reject_tenant_limit(tenant=tenant)
        with journaled_effect(entry):
            check_under_lock(lock_key=tenant_lock_key(tenant), check=lambda: check_reject_tenant_limit(tenant=tenant))
            try:
                locked, approval_id, _ = reject_request_as_admin(
                    tenant=tenant, request_id=r.id, admin_user=user, comment=comment
                )
            except APIException as exc:
                raise _api_error(exc) from exc
            entry.approval_id = approval_id
        return {
            "ok": True,
            "mode": "execute",
            "request_id": locked.id,
            "status": locked.status,
            "approval_id": approval_id,
        }


def _request_summary(r) -> dict[str, Any]:
    from apps.modules.requests.expense_reconciliation_core import payed_at_to_date

    return {
        "id": r.id,
        "status": r.status,
        "payment_type": r.payment_type,
        "amount": r.amount,
        "currency": r.currency,
        "payed_date": payed_at_to_date(r.payed_at),
        "vendor_id": r.vendor_ref_id,
        "vendor": r.vendor_ref.name if r.vendor_ref_id else r.vendor,
        "payment_purpose": r.payment_purpose,
        "requester": display_name(r.requester) if r.requester_id else "",
        "expense_ref_target": r.expense_ref_target,
        "expense_ref_id": r.expense_ref_id,
        "expense_id": r.expense_id,
    }


# ---------------------------------------------------------------------------
# link_expense_to_request
# ---------------------------------------------------------------------------

def _expense_day(adapter, expense) -> date | None:
    value = getattr(expense, adapter.date_field)
    if isinstance(value, datetime):
        return timezone.localtime(value).date() if timezone.is_aware(value) else value.date()
    return value


def _expense_doc_no(adapter, expense) -> str:
    if adapter.key == "bank":
        return expense.doc_no or ""
    return expense.external_id or ""


def _expense_business_id(adapter, expense) -> str:
    """Value for Request.expense_id, as the portal resolver reads it back (expense_refs.py)."""
    if adapter.key == "card":
        return str(expense.id)
    return _expense_doc_no(adapter, expense) or str(expense.id)


def _expense_summary(adapter, expense) -> dict[str, Any]:
    vendor_id = getattr(expense, adapter.vendor_field) if adapter.vendor_field else None
    vendor = getattr(expense, "vendor", None) if vendor_id else None
    description = expense.payment_purpose if adapter.key == "bank" else (expense.title or expense.note)
    return {
        "type": adapter.key,
        "id": expense.id,
        "amount": getattr(expense, adapter.amount_field),
        "date": _expense_day(adapter, expense),
        "doc_no": _expense_doc_no(adapter, expense),
        "vendor_id": vendor_id,
        "vendor": vendor.name if vendor is not None else "",
        "description": description,
    }


def _expense_label(adapter, expense) -> str:
    return expense_label_text(
        kind=adapter.key,
        expense_id=expense.id,
        doc_no=_expense_doc_no(adapter, expense),
        day=_expense_day(adapter, expense),
        amount=getattr(expense, adapter.amount_field),
    )


def _previous_link_label(r) -> str:
    from apps.modules.requests.expense_reconciliation_adapters import ALL_ADAPTERS

    if r.expense_ref_id is None:
        return expense_number_label_text((r.expense_id or "").strip())
    adapter = next((a for a in ALL_ADAPTERS.values() if a.ref_target == r.expense_ref_target), None)
    if adapter is not None:
        expense = adapter.model.objects.filter(pk=r.expense_ref_id, tenant_id=r.tenant_id).first()
        if expense is not None:
            return _expense_label(adapter, expense)
    return expense_label_text(kind=r.expense_ref_target or "", expense_id=r.expense_ref_id)


def _discrepancies(adapter, r, expense) -> list[dict[str, Any]]:
    from apps.modules.requests.expense_reconciliation_core import EXPENSE_MATCH_WINDOW_DAYS, payed_at_to_date

    found: list[dict[str, Any]] = []
    expense_amount = getattr(expense, adapter.amount_field)
    if expense_amount != r.amount:
        found.append({"kind": "amount", "request": r.amount, "expense": expense_amount})

    payed = payed_at_to_date(r.payed_at)
    day = _expense_day(adapter, expense)
    if payed is None or day is None or abs((payed - day).days) > EXPENSE_MATCH_WINDOW_DAYS:
        found.append({
            "kind": "date_window",
            "request": payed.strftime("%d.%m.%Y") if payed else "",
            "expense": day.strftime("%d.%m.%Y") if day else "",
            "window_days": EXPENSE_MATCH_WINDOW_DAYS,
        })

    if adapter.vendor_field and r.vendor_ref_id:
        expense_vendor_id = getattr(expense, adapter.vendor_field)
        if expense_vendor_id != r.vendor_ref_id:
            expense_vendor = expense.vendor.name if expense_vendor_id else ""
            found.append({"kind": "vendor", "request": r.vendor_ref.name, "expense": expense_vendor})
    return found


def _card_warnings(expense) -> list[str]:
    from apps.modules.kapitalbank.models import BankAccountLink

    if not expense.wallet_id:
        return []
    unbounded = BankAccountLink.objects.filter(
        tenant_id=expense.tenant_id,
        decision=BankAccountLink.LINKED,
        card_account__wallet__id=expense.wallet_id,
        track_from__isnull=True,
    ).exists()
    if not unbounded:
        return []
    return [
        "The card account is linked to Kapitalbank without track_from: statement days before the "
        "link may be counted twice. Check the card balance after linking."
    ]


def _link_state(adapter, r, expense) -> dict[str, Any]:
    """What linking would change; raises ValueError for links that are never allowed."""
    from apps.modules.requests.models import Request

    if r.status != Request.STATUS_PAYED:
        raise ValueError(f"Request {r.id} is not paid (status {r.status}); only paid requests are linked")
    if r.payment_type not in adapter.payment_types:
        raise ValueError(
            f"Request payment type '{r.payment_type}' does not match a {adapter.key} expense"
        )
    if r.expense_ref_target == adapter.ref_target and r.expense_ref_id == expense.id:
        raise ValueError("Request is already linked to this expense")

    claimants = list(
        Request.objects.filter(
            tenant_id=r.tenant_id, expense_ref_target=adapter.ref_target, expense_ref_id=expense.id
        )
        .exclude(pk=r.pk)
        .order_by("id")
        .values("id", "status", "amount")
    )
    # A document number typed by a person (expense_id without a resolved ref) is a link too,
    # unless it is the number this link writes anyway.
    typed_number = (r.expense_id or "").strip()
    existing = (
        {"expense_ref_target": r.expense_ref_target, "expense_ref_id": r.expense_ref_id, "expense_id": r.expense_id}
        if r.expense_ref_id is not None
        or (typed_number and typed_number != _expense_business_id(adapter, expense))
        else None
    )
    discrepancies = _discrepancies(adapter, r, expense)
    required_flags = []
    if discrepancies:
        required_flags.append(FLAG_ALLOW_MISMATCH)
    if claimants or existing:
        required_flags.append(FLAG_REPLACE_EXISTING)
    warnings = _card_warnings(expense) if adapter.key == "card" else []
    if any(d["kind"] == "amount" for d in discrepancies):
        warnings.append(AMOUNT_MISMATCH_WARNING)
    if not _portal_keeps_link(adapter, r, expense):
        warnings.append(PORTAL_EDIT_WARNING)
    return {
        "claimants": claimants,
        "existing": existing,
        "discrepancies": discrepancies,
        "required_flags": required_flags,
        "warnings": warnings,
    }


def _portal_keeps_link(adapter, r, expense) -> bool:
    """Whether the portal resolver finds this expense again when the request is edited.

    The request serializer re-resolves expense_id on every update (expense_refs.py) and
    writes None when nothing matches, so a link it cannot find is dropped silently.
    """
    from apps.modules.requests.expense_refs import resolve_request_expense_ref

    ref, _ = resolve_request_expense_ref(
        tenant=r.tenant,
        payment_type=r.payment_type,
        category=r.category,
        expense_id_raw=_expense_business_id(adapter, expense),
        expense_year=r.expense_year,
        amount=r.amount,
    )
    return ref == expense.id


def _missing_flags(state, *, allow_mismatch: bool, replace_existing: bool) -> str:
    problems = []
    if FLAG_ALLOW_MISMATCH in state["required_flags"] and not allow_mismatch:
        kinds = ", ".join(d["kind"] for d in state["discrepancies"])
        problems.append(f"{FLAG_ALLOW_MISMATCH}=true is required (discrepancies: {kinds})")
    if FLAG_REPLACE_EXISTING in state["required_flags"] and not replace_existing:
        held = []
        if state["existing"]:
            held.append("the request already has a link")
        if state["claimants"]:
            ids = ", ".join(f"#{c['id']}" for c in state["claimants"])
            held.append(f"the expense is linked to request {ids}")
        problems.append(f"{FLAG_REPLACE_EXISTING}=true is required ({'; '.join(held)})")
    return "; ".join(problems)


def link_expense_to_request(
    tenant_id: int,
    request_id: int,
    expense_type: str,
    expense_id: int,
    allow_mismatch: bool = False,
    replace_existing: bool = False,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Link a paid request to a bank, cash or card expense by hand."""
    user, tenant = resolve_caller(tenant_id)
    with action_log(
        tenant=tenant,
        user=user,
        action=AssistantActionLog.ACTION_LINK_EXPENSE,
        target_type=AssistantActionLog.TARGET_REQUEST,
        target_id=request_id,
    ) as entry:
        entry.phase = _phase(dry_run)
        ensure_live_admin(user, tenant, REQUESTS_MODULE)

        from apps.modules.requests.command_options import system_user
        from apps.modules.requests.expense_reconciliation_adapters import ALL_ADAPTERS
        from apps.modules.requests.models import Request, RequestComment

        kind = (expense_type or "").strip().lower()
        adapter = ALL_ADAPTERS.get(kind)
        if adapter is None or kind not in EXPENSE_MODULES:
            raise ValueError(f"Unknown expense_type '{expense_type}'. Allowed: {', '.join(EXPENSE_MODULES)}")
        ensure_admin(user, tenant, EXPENSE_MODULES[kind])

        r = _get_request(tenant, request_id)
        expense = adapter.model.objects.filter(pk=expense_id, tenant=tenant).first()
        if expense is None:
            raise ValueError(f"Expense {kind} {expense_id} not found in this tenant")
        state = _link_state(adapter, r, expense)
        label = _expense_label(adapter, expense)
        entry.text = f"{kind} expense {expense.id}"

        if dry_run:
            return json_safe({
                "mode": "preview",
                "expense": _expense_summary(adapter, expense),
                "request": _request_summary(r),
                **state,
                "flags_given": {FLAG_ALLOW_MISMATCH: bool(allow_mismatch), FLAG_REPLACE_EXISTING: bool(replace_existing)},
                "missing_flags": _missing_flags(
                    state, allow_mismatch=allow_mismatch, replace_existing=replace_existing
                ),
                "next_step": (
                    "Show this to the owner; call again with dry_run=false only after their yes. "
                    "Set allow_mismatch / replace_existing only if the owner explicitly said so."
                ),
            })

        actor_name = display_name(user)
        author = system_user()
        check_link_tenant_limit(tenant=tenant)
        with journaled_effect(entry):
            check_under_lock(lock_key=tenant_lock_key(tenant), check=lambda: check_link_tenant_limit(tenant=tenant))
            locked = (
                Request.objects.select_for_update(of=("self",))
                .select_related("vendor_ref")
                .filter(pk=r.pk, tenant=tenant)
                .first()
            )
            locked_expense = (
                adapter.model.objects.select_for_update(of=("self",)).filter(pk=expense.pk, tenant=tenant).first()
            )
            if locked is None or locked_expense is None:
                raise ValueError("Concurrent update: the request or the expense is gone, run the preview again")
            state = _link_state(adapter, locked, locked_expense)
            missing = _missing_flags(state, allow_mismatch=allow_mismatch, replace_existing=replace_existing)
            if missing:
                raise ValueError(f"Link refused: {missing}")

            previous_label = _previous_link_label(locked) if state["existing"] else ""
            for claimant in Request.objects.select_for_update(of=("self",)).filter(
                pk__in=[c["id"] for c in state["claimants"]], tenant=tenant
            ):
                released = Request.objects.filter(
                    pk=claimant.pk,
                    tenant=tenant,
                    expense_ref_target=adapter.ref_target,
                    expense_ref_id=locked_expense.id,
                ).update(expense_ref_id=None, expense_ref_target=None, expense_id=None)
                if not released:
                    raise ValueError("Concurrent update: the expense link changed, run the preview again")
                if author is not None:
                    RequestComment.objects.create(
                        request_id=claimant.pk,
                        created_by=author,
                        body=expense_unlink_comment_text(
                            actor_name=actor_name, expense_label=label, new_request_id=locked.id
                        ),
                    )

            new_business_id = _expense_business_id(adapter, locked_expense)
            linked = Request.objects.filter(
                pk=locked.pk,
                tenant=tenant,
                expense_ref_target=locked.expense_ref_target,
                expense_ref_id=locked.expense_ref_id,
                expense_id=locked.expense_id,
            ).update(
                expense_ref_id=locked_expense.id,
                expense_ref_target=adapter.ref_target,
                expense_id=new_business_id,
            )
            if not linked:
                raise ValueError("Concurrent update: the request link changed, run the preview again")
            if author is not None:
                RequestComment.objects.create(
                    request_id=locked.pk,
                    created_by=author,
                    body=expense_link_comment_text(
                        actor_name=actor_name,
                        expense_label=label,
                        discrepancies=state["discrepancies"],
                        previous_label=previous_label,
                    ),
                )
            else:
                logger.warning("mcp assistant: system user pk=1 missing, link comment skipped request_id=%s", locked.pk)
        return {
            "ok": True,
            "mode": "execute",
            "request_id": locked.id,
            "expense_ref_target": adapter.ref_target,
            "expense_ref_id": locked_expense.id,
            "expense_id": new_business_id,
            "replaced": {
                "previous": state["existing"],
                "released_requests": [c["id"] for c in state["claimants"]],
            },
        }
