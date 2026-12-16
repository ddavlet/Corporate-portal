"""Tenant of the current MCP request, resolved from the Host subdomain.

config/asgi.py binds it for every /mcp and /.well-known/oauth-* request on a
tenant host; tools, the OAuth provider and the service-key middleware read it.

On the shared portal host (PORTAL_SHARED_HOST, e.g. app.kolberg.uz) no tenant is
bound per request: config/asgi.py switches on the shared-host mode instead, and
TenantScopedMCPServer.call_tool binds the company chosen for one tool call
(bind_call_tenant), so current_tenant() and require_* work on that company.
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from django.conf import settings


@dataclass(frozen=True)
class McpTenant:
    id: int
    subdomain: str
    name: str

    @property
    def origin(self) -> str:
        return tenant_origin(self.subdomain)

    @property
    def base_url(self) -> str:
        return f"{self.origin}/mcp"


_current: contextvars.ContextVar[McpTenant | None] = contextvars.ContextVar("mcp_tenant", default=None)
_shared_host: contextvars.ContextVar[bool] = contextvars.ContextVar("mcp_shared_host", default=False)


def tenant_origin(subdomain: str) -> str:
    base = (getattr(settings, "BASE_DOMAIN", "") or "localhost").strip(".").lower()
    scheme = "http" if base in ("localhost", "127.0.0.1") else "https"
    return f"{scheme}://{subdomain}.{base}"


def set_current_tenant(tenant: McpTenant | None) -> contextvars.Token:
    return _current.set(tenant)


def reset_current_tenant(token: contextvars.Token) -> None:
    _current.reset(token)


def current_tenant() -> McpTenant:
    tenant = _current.get()
    if tenant is None:
        raise PermissionError("MCP tenant is not resolved for this request")
    return tenant


def resolve_mcp_tenant(host: str) -> McpTenant | None:
    """Active, MCP-enabled tenant for a host like 'lemonfit.kolberg.uz', else None."""
    from apps.tenants.middleware import _get_subdomain
    from apps.tenants.models import Tenant

    sub = _get_subdomain((host or "").lower(), getattr(settings, "BASE_DOMAIN", "") or "")
    if not sub:
        return None
    row = (
        Tenant.objects.filter(subdomain=sub, is_active=True, mcp_enabled=True)
        .values("id", "subdomain", "name")
        .first()
    )
    return McpTenant(**row) if row else None


def origin_allowed(origin: str | None, tenant: McpTenant) -> bool:
    """No Origin (server-to-server) is allowed; a browser Origin must be listed."""
    if not origin:
        return True
    allowed = {o.rstrip("/") for o in settings.MCP_ALLOWED_ORIGINS} | {tenant.origin}
    return origin.rstrip("/") in allowed


# ---------------------------------------------------------------------------
# Shared portal host (PORTAL_SHARED_HOST): one connector for all of the user's companies
# ---------------------------------------------------------------------------


def set_shared_host() -> contextvars.Token:
    return _shared_host.set(True)


def reset_shared_host(token: contextvars.Token) -> None:
    _shared_host.reset(token)


def is_shared_host_mode() -> bool:
    """True while serving /mcp or /.well-known/oauth-* on the shared portal host."""
    return _shared_host.get()


def shared_host_origin() -> str:
    from apps.tenants.shared_host import shared_host

    host = shared_host()
    if not host:
        raise PermissionError("Shared portal host is not configured")
    scheme = "http" if host in ("localhost", "127.0.0.1") else "https"
    return f"{scheme}://{host}"


def is_shared_mcp_host(host: str | None) -> bool:
    """Exact match of a Host header (port ignored, case-insensitive) with PORTAL_SHARED_HOST."""
    from apps.tenants.shared_host import shared_host

    configured = shared_host()
    if not configured:
        return False
    return (host or "").split(":")[0].lower().rstrip(".") == configured


def request_origin() -> str:
    """Origin of the current MCP request: the shared host or the bound tenant host."""
    if is_shared_host_mode():
        return shared_host_origin()
    return current_tenant().origin


def request_base_url() -> str:
    """MCP server URL (RFC 8707 resource) of the current request."""
    return f"{request_origin()}/mcp"


def shared_origin_allowed(origin: str | None) -> bool:
    """origin_allowed for the shared host: listed origins plus the shared host itself."""
    if not origin:
        return True
    allowed = {o.rstrip("/") for o in settings.MCP_ALLOWED_ORIGINS} | {shared_host_origin()}
    return origin.rstrip("/") in allowed


@contextmanager
def bind_call_tenant(tenant: McpTenant) -> Iterator[McpTenant]:
    """Bind the company chosen for one tool call on the shared host; restored on exit."""
    token = _current.set(tenant)
    try:
        yield tenant
    finally:
        _current.reset(token)
