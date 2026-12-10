"""Review of an auto-created card request from the Telegram Mini App.

Only the users who got a CardAutoRequestNotification for the request (and tenant admins) may open it.
They can change the payment purpose, add a comment or files, or confirm it as is; the request stays PAYED.
"""

from __future__ import annotations

import logging

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied

from apps.modules.corporate_card.auto_request_config import (
    active_card_payment_purposes,
    user_display_name,
    wallet_label,
)
from apps.modules.requests.card_expense_auto_request_notify import (
    card_expense_for_request,
    refresh_card_auto_request_messages,
)
from apps.modules.requests.card_expense_auto_requests import _purpose_category
from apps.modules.requests.card_expense_auto_review_attachments import attachment_limits, attachments_payload
from apps.modules.requests.models import CardAutoRequestNotification, Request, RequestComment
from apps.tenants.models import TenantMembership, TenantUserRole

logger = logging.getLogger(__name__)

COMMENTS_LIMIT = 200


def is_tenant_admin(*, tenant, user) -> bool:
    return (
        TenantMembership.objects.filter(tenant=tenant, user=user, is_active=True).exists()
        and TenantUserRole.objects.filter(tenant=tenant, user=user, role=TenantUserRole.ROLE_ADMIN).exists()
    )


def get_reviewable_request(*, tenant, user, request_id: int) -> Request:
    """The tenant's auto-created card request that `user` was notified about (admins: any notified request)."""
    request_obj = (
        Request.objects.select_related("tenant", "vendor_ref")
        .filter(pk=request_id, tenant=tenant, card_auto_request_notifications__isnull=False)
        .distinct()
        .first()
    )
    if request_obj is None:
        raise NotFound("Автозаявка не найдена.")
    is_recipient = (
        CardAutoRequestNotification.objects.filter(request=request_obj, recipient=user).exists()
        and TenantMembership.objects.filter(tenant=tenant, user=user, is_active=True).exists()
    )
    if not is_recipient and not is_tenant_admin(tenant=tenant, user=user):
        raise PermissionDenied("Нет доступа к этой автозаявке.")
    return request_obj


def _review_mark(request_obj):
    return (
        CardAutoRequestNotification.objects.select_related("reviewed_by")
        .filter(request=request_obj, reviewed_by__isnull=False)
        .order_by("-reviewed_at", "-id")
        .first()
    )


def _comments(request_obj) -> list[dict]:
    rows = (
        RequestComment.objects.filter(request=request_obj)
        .select_related("created_by")
        .order_by("-created_at", "-id")[:COMMENTS_LIMIT]
    )
    return [
        {
            "id": c.id,
            "body": c.body,
            "created_at": c.created_at,
            "created_by_full_name": user_display_name(c.created_by),
        }
        for c in rows
    ]


def review_payload(request_obj, *, user) -> dict:
    expense = card_expense_for_request(request_obj)
    mark = _review_mark(request_obj)
    tenant = request_obj.tenant
    is_admin = is_tenant_admin(tenant=tenant, user=user)
    return {
        "request": {
            "id": request_obj.pk,
            "amount": request_obj.amount,
            "currency": request_obj.currency,
            "status": request_obj.status,
            "expense_id": request_obj.expense_ref_id,
            "expense_date": timezone.localtime(expense.expense_at).date() if expense is not None else None,
            "card_label": wallet_label(expense.wallet) if expense is not None and expense.wallet_id else "",
            "vendor": request_obj.vendor_ref.name if request_obj.vendor_ref_id else (request_obj.vendor or ""),
            "payment_purpose": request_obj.payment_purpose or "",
            "category": request_obj.category or "",
            "description": request_obj.description or "",
        },
        "options": {
            "payment_purposes": active_card_payment_purposes(tenant),
            "attachment_limits": attachment_limits(),
        },
        "attachments": attachments_payload(request_obj, user=user, is_admin=is_admin),
        "reviewed_by_name": user_display_name(mark.reviewed_by) if mark else "",
        "reviewed_at": mark.reviewed_at if mark else None,
        "comments": _comments(request_obj),
    }


def apply_review(*, request_obj: Request, user, data: dict) -> Request:
    """Apply validated changes (payment_purpose / comment / confirm) and mark the request checked."""
    with transaction.atomic():
        locked = Request.objects.select_for_update(of=("self",)).get(pk=request_obj.pk)
        changes: list[str] = []
        update_fields: list[str] = []

        purpose = data.get("payment_purpose")
        if purpose and purpose != locked.payment_purpose:
            changes.append(f"назначение: {locked.payment_purpose or '—'} → {purpose}")
            locked.payment_purpose = purpose
            locked.category = _purpose_category(tenant=locked.tenant, payment_purpose=purpose)
            update_fields += ["payment_purpose", "category"]

        if update_fields:
            locked.save(update_fields=update_fields)
        if changes:
            RequestComment.objects.create(request=locked, created_by=user, body="Изменено: " + "; ".join(changes))
        comment = (data.get("comment") or "").strip()
        if comment:
            RequestComment.objects.create(request=locked, created_by=user, body=comment)

        CardAutoRequestNotification.objects.filter(request=locked).update(
            reviewed_by=user, reviewed_at=timezone.now(), updated_at=timezone.now()
        )

    try:
        refresh_card_auto_request_messages(locked)
    except Exception:
        logger.exception("card_auto_review: cannot refresh Telegram messages request_id=%s", locked.pk)
    return locked
