"""Who may decide an investment approval through the portal API.

The Telegram webhook proves the presser by the IDs stored on the card. A portal call has only the
signed-in user: it must be the assigned approver or an admin of the company. The approval rows have
no "decided by" column, so an admin's decision for somebody else is marked in the comment and logged
(the comment is free text of the approver otherwise; the log is what tells them apart).
"""

from __future__ import annotations

import logging

from django.db import transaction
from rest_framework.exceptions import PermissionDenied

from apps.tenants.actor_access import ensure_active_tenant_actor
from apps.tenants.models import TenantUserRole

logger = logging.getLogger(__name__)

NOT_ASSIGNED_APPROVER_DETAIL = "Решение может принять только назначенный согласующий или администратор компании."


def ensure_portal_decision_actor(*, approval, user, tenant) -> None:
    """Raise 403 unless the user is the assigned approver or an active admin of the tenant."""
    ensure_active_tenant_actor(user=user, tenant=tenant)
    if approval.approver_user_id == user.pk:
        return
    if not TenantUserRole.objects.filter(tenant=tenant, user=user, role=TenantUserRole.ROLE_ADMIN).exists():
        raise PermissionDenied(NOT_ASSIGNED_APPROVER_DETAIL)


def portal_decision_comment(*, approval, user, comment: str) -> str:
    """The comment to store: an admin's decision for another approver names the admin."""
    clean = (comment or "").strip()
    if approval.approver_user_id == user.pk:
        return clean
    name = (getattr(user, "full_name", "") or "").strip() or user.username
    mark = f"Решение принял администратор {name} (ID {user.pk})."
    return f"{mark} {clean}" if clean else mark


def log_admin_decision(*, approval, user) -> None:
    """Log a stored decision an admin made for another approver (written once the transaction commits)."""
    if user is None or approval.approver_user_id == user.pk:
        return
    values = (type(approval).__name__, approval.pk, approval.decision, approval.approver_user_id, user.pk)
    transaction.on_commit(
        lambda: logger.info(
            "investment approval decided by an admin model=%s approval_id=%s decision=%s "
            "approver_user_id=%s admin_user_id=%s",
            *values,
        )
    )
