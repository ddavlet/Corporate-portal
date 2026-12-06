"""Can a user still act on behalf of a tenant?

Telegram cards stay in chats after a user is switched off (`is_active=False`) or removed from
a company (membership deactivated), and approval rows keep the Telegram IDs they were sent to.
Callbacks therefore must check the user behind the row, not only the IDs stored on it.
"""

from __future__ import annotations

from rest_framework.exceptions import PermissionDenied

from apps.tenants.models import TenantMembership

INACTIVE_TENANT_ACTOR_DETAIL = (
    "Пользователь отключён или исключён из компании: действие по этой карточке недоступно."
)


def is_active_tenant_actor(*, user, tenant) -> bool:
    """True when the user account is active and has an active membership in the tenant."""
    if user is None or tenant is None or not getattr(user, "is_active", False):
        return False
    tenant_id = getattr(tenant, "pk", tenant)
    return TenantMembership.objects.filter(user_id=user.pk, tenant_id=tenant_id, is_active=True).exists()


def ensure_active_tenant_actor(*, user, tenant) -> None:
    """Raise 403 when the user may no longer act for the tenant."""
    if not is_active_tenant_actor(user=user, tenant=tenant):
        raise PermissionDenied(INACTIVE_TENANT_ACTOR_DETAIL)
