"""MCP tools for tenant configuration: module flags, user roles, memberships."""

from __future__ import annotations

from typing import Any

from apps.mcp_server.auth import (
    require_admin_access,
    require_admin_or_director,
    _get_token,
    _decode_token,
    _get_user_and_tenant,
)
from apps.mcp_server.utils import json_safe


def get_my_role(tenant_id: int) -> dict[str, Any]:
    """Return the current user's roles in a tenant.

    Call this first to understand what actions are available.
    Any active tenant member can call this.
    """
    token = _get_token()
    user_id = _decode_token(token)
    user, tenant = _get_user_and_tenant(user_id, tenant_id)

    from apps.tenants.models import TenantUserRole

    roles = list(
        TenantUserRole.objects.filter(tenant=tenant, user_id=user_id)
        .values_list("role", flat=True)
        .order_by("role")
    )

    return {
        "tenant_id": tenant.id,
        "tenant_name": tenant.name,
        "roles": roles,
    }


def list_my_modules(tenant_id: int) -> list[dict[str, Any]]:
    """Return modules that are enabled AND accessible to the current user in a tenant.

    Use this before calling finance/directory tools to know what's available.
    Any active tenant member can call this.
    """
    token = _get_token()
    user_id = _decode_token(token)
    user, tenant = _get_user_and_tenant(user_id, tenant_id)

    from apps.tenants.models import TenantModuleConfig
    from apps.tenants.permissions import has_effective_module_access

    enabled_modules = (
        TenantModuleConfig.objects.filter(tenant=tenant, is_enabled=True)
        .values_list("module_key", flat=True)
    )

    return [
        {"module_key": key}
        for key in sorted(enabled_modules)
        if has_effective_module_access(user=user, tenant=tenant, module_key=key)
    ]


_REQUISITES_FIELDS = (
    "full_name",
    "short_name",
    "legal_form",
    "inn",
    "region",
    "district",
    "address",
    "phone",
    "ifut_code",
    "okonx_code",
    "ktut_code",
    "registration_date",
    "registration_number",
    "registration_authority",
    "bank_name",
    "bank_mfo",
    "bank_account",
    "director_name",
    "director_position",
)


def _tenant_requisites(tenant) -> dict[str, Any] | None:
    from apps.tenants.models import TenantRequisites

    row = TenantRequisites.objects.filter(tenant=tenant).values(*_REQUISITES_FIELDS).first()
    return json_safe(row) if row and any(row.values()) else None


def get_tenant_info(tenant_id: int) -> dict[str, Any]:
    """Return tenant metadata and legal/bank requisites (admin or director only)."""
    _, tenant = require_admin_or_director(tenant_id)

    return {
        "id": tenant.id,
        "name": tenant.name,
        "subdomain": tenant.subdomain,
        "is_active": tenant.is_active,
        "mcp_enabled": tenant.mcp_enabled,
        "telegram_otp_enabled": tenant.telegram_otp_enabled,
        "telegram_bot_username": tenant.telegram_bot_username,
        "requisites": _tenant_requisites(tenant),
    }


def list_module_configs(tenant_id: int) -> list[dict[str, Any]]:
    """Return all module enable/disable flags for a tenant (admin or director only)."""
    _, tenant = require_admin_or_director(tenant_id)

    from apps.tenants.models import TenantModuleConfig

    return json_safe(list(
        TenantModuleConfig.objects.filter(tenant=tenant)
        .order_by("module_key")
        .values("id", "module_key", "is_enabled")
    ))


def list_user_roles(tenant_id: int) -> list[dict[str, Any]]:
    """Return all user-role assignments for a tenant (admin only)."""
    _, tenant = require_admin_access(tenant_id)

    from apps.tenants.models import TenantUserRole

    return json_safe(list(
        TenantUserRole.objects.filter(tenant=tenant)
        .order_by("user_id", "role")
        .values("id", "user_id", "role")
    ))


def list_memberships(tenant_id: int) -> list[dict[str, Any]]:
    """Return all tenant memberships (admin only)."""
    _, tenant = require_admin_access(tenant_id)

    from apps.tenants.models import TenantMembership

    return json_safe(list(
        TenantMembership.objects.filter(tenant=tenant)
        .order_by("user_id")
        .values("id", "user_id", "is_active")
    ))
