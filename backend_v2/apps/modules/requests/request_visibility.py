"""Which requests of a tenant a user may see. Shared by the requests API and the file endpoints."""

from __future__ import annotations

from django.db.models import Q

from apps.modules.requests.models import Request
from apps.modules.requests.payment_type_families import cash_like_payment_types
from apps.tenants.models import TenantUserRole


def filter_requests_visible_to_user(qs, *, tenant, user, action: str | None = None):
    """
    Narrow `qs` (already limited to `tenant`) by the user's roles.

    `action` is the viewset action: a few approval actions widen or narrow the scope. Without it the
    result is what the user can open as a request card (`retrieve`). A user without any request role is
    not narrowed here: callers must check `HasEffectiveModuleAccess` for `requests` first.
    """
    roles = set(TenantUserRole.objects.filter(tenant=tenant, user=user).values_list("role", flat=True))
    is_admin = TenantUserRole.ROLE_ADMIN in roles
    is_director = TenantUserRole.ROLE_DIRECTOR in roles
    is_approver = TenantUserRole.ROLE_APPROVER in roles
    is_requester = TenantUserRole.ROLE_REQUESTER in roles
    is_accountant = TenantUserRole.ROLE_ACCOUNTANT in roles
    is_cashier = TenantUserRole.ROLE_CASHIER in roles

    # Finance role visibility rules:
    # - accountant: transfer/topup/corporate-card requests
    # - cashier: cash requests
    # Admin keeps full visibility.
    if not (is_admin or is_director or is_requester or is_approver) and (is_accountant or is_cashier):
        allowed_payment_types: set[str] = set()
        if is_accountant:
            allowed_payment_types.update(
                {
                    Request.PAYMENT_TYPE_TRANSFER,
                    Request.PAYMENT_TYPE_TOPUP,
                    Request.PAYMENT_TYPE_CARD,
                    Request.PAYMENT_TYPE_PAYROLL,
                    Request.PAYMENT_TYPE_INVEST_TRANSFER,
                }
            )
        if is_cashier:
            allowed_payment_types.update(cash_like_payment_types())
        qs = qs.filter(payment_type__in=allowed_payment_types)

    if is_approver and not (is_admin or is_director):
        # Keep approver list scoped, but allow detail permission checks to return 403
        # for non-assigned users instead of queryset-level 404.
        if action not in {"approvals_confirm", "update", "partial_update"}:
            qs = qs.filter(Q(approvals__approver_user=user) | Q(requester=user)).distinct()

    # Requesters can only see items they created.
    if is_requester and not (is_admin or is_director or is_approver):
        if action in {"approvals_decision", "approvals_confirm"}:
            qs = qs.filter(approvals__approver_user=user).distinct()
        else:
            qs = qs.filter(requester=user)

    return qs
