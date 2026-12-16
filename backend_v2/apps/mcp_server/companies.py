"""Company of an MCP tool call on the shared portal host (PORTAL_SHARED_HOST).

The single place that turns the optional `company` argument (subdomain or id) into a
tenant. A company is available when the user is active, has an active membership,
the tenant is active and has mcp_enabled. Unknown, foreign, inactive and MCP-disabled
companies give one and the same error, so a caller cannot tell them apart.

The chosen tenant is only a scope: every tool still re-checks the user, the membership,
the role and the module in the database (apps/mcp_server/auth.py require_*).
"""

from __future__ import annotations

from apps.mcp_server.tenant_context import McpTenant

_ECHO_MAX_CHARS = 64


def _is_blank(company) -> bool:
    return company is None or (isinstance(company, str) and not company.strip())


def available_companies(user_id: int) -> list[McpTenant]:
    """MCP-enabled active tenants where the active user has an active membership, by name."""
    from apps.accounts.models import User
    from apps.tenants.shared_host import member_tenants

    user = User.objects.filter(id=user_id, is_active=True).first()
    if user is None:
        return []
    rows = member_tenants(user=user).filter(mcp_enabled=True).values("id", "subdomain", "name")
    return [McpTenant(**row) for row in rows]


def company_matches(tenant: McpTenant, company) -> bool:
    """True if `company` (subdomain, case-insensitive, or numeric id) names `tenant`."""
    if isinstance(company, bool) or _is_blank(company):
        return False
    if isinstance(company, int):
        return company == tenant.id
    value = str(company).strip().lower()
    if value == tenant.subdomain.lower():
        return True
    return value.isdigit() and int(value) == tenant.id


def _names(companies: list[McpTenant]) -> str:
    return ", ".join(c.subdomain for c in companies)


def resolve_call_company(user_id: int, company) -> McpTenant:
    """Tenant for one tool call on the shared host; PermissionError if not available.

    No `company`: the only available company, else an error listing the choices.
    """
    companies = available_companies(user_id)
    if _is_blank(company):
        if len(companies) == 1:
            return companies[0]
        if not companies:
            raise PermissionError("No company with MCP access is available for this user")
        raise PermissionError(f"company is required: one of {_names(companies)}")
    # A subdomain wins over an id: a digit-only subdomain must not resolve to another company's id.
    if isinstance(company, str):
        value = company.strip().lower()
        for tenant in companies:
            if value == tenant.subdomain.lower():
                return tenant
    for tenant in companies:
        if company_matches(tenant, company):
            return tenant
    shown = str(company).strip()[:_ECHO_MAX_CHARS]
    raise PermissionError(f'Company "{shown}" is not available. Available: {_names(companies) or "none"}')


def _roles_by_tenant(user_id: int, tenant_ids: list[int]) -> dict[int, list[str]]:
    """Sorted roles of the user per tenant, in one query."""
    from apps.tenants.models import TenantUserRole

    roles: dict[int, list[str]] = {tenant_id: [] for tenant_id in tenant_ids}
    rows = TenantUserRole.objects.filter(user_id=user_id, tenant_id__in=tenant_ids).values_list("tenant_id", "role")
    for tenant_id, role in rows:
        roles[tenant_id].append(role)
    return {tenant_id: sorted(values) for tenant_id, values in roles.items()}


def list_companies_for_caller() -> list[dict]:
    """Companies of the token's user: all available on the shared host, the host company otherwise."""
    from apps.mcp_server.auth import _decode_token, _get_token, require_member
    from apps.mcp_server.tenant_context import current_tenant, is_shared_host_mode

    if is_shared_host_mode():
        user_id = _decode_token(_get_token())
        companies = available_companies(user_id)
    else:
        user, _ = require_member(current_tenant().id)
        user_id = user.id
        companies = [current_tenant()]
    roles = _roles_by_tenant(user_id, [c.id for c in companies])
    return [
        {"id": c.id, "subdomain": c.subdomain, "name": c.name, "roles": roles[c.id]}
        for c in companies
    ]
