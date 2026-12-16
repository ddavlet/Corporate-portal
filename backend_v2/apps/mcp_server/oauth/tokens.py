"""JWT pairs for MCP OAuth — longer lifetime than portal defaults.

- mcp_jwt_pair_for_user: bound to one tenant (claim mcp_tenant_id), tenant hosts;
- mcp_user_jwt_pair_for_user: bound to the user (claim mcp_user_scope), shared portal host.
"""

from __future__ import annotations

import os
from datetime import timedelta

from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts.authentication import MCP_TENANT_CLAIM, MCP_USER_CLAIM


def _mcp_lifetimes() -> tuple[timedelta, timedelta]:
    """(access, refresh) lifetimes of MCP tokens (env-tunable)."""
    access_minutes = int(os.getenv("MCP_ACCESS_TOKEN_MINUTES", "60") or "60")
    refresh_days = int(os.getenv("MCP_REFRESH_TOKEN_DAYS", "7") or "7")
    return timedelta(minutes=access_minutes), timedelta(days=refresh_days)


def mcp_jwt_pair_for_user(user, tenant_id: int):
    """Return (refresh, access) carrying mcp_tenant_id, with MCP lifetimes (env-tunable)."""
    access_lifetime, refresh_lifetime = _mcp_lifetimes()

    refresh = RefreshToken.for_user(user)
    refresh.set_exp(lifetime=refresh_lifetime)
    refresh[MCP_TENANT_CLAIM] = int(tenant_id)
    access = refresh.access_token
    access[MCP_TENANT_CLAIM] = int(tenant_id)
    access.set_exp(lifetime=access_lifetime)
    return refresh, access


def mcp_user_jwt_pair_for_user(user):
    """Return (refresh, access) carrying mcp_user_scope and no mcp_tenant_id, with MCP lifetimes."""
    access_lifetime, refresh_lifetime = _mcp_lifetimes()

    refresh = RefreshToken.for_user(user)
    refresh.set_exp(lifetime=refresh_lifetime)
    refresh[MCP_USER_CLAIM] = True
    access = refresh.access_token
    access[MCP_USER_CLAIM] = True
    access.set_exp(lifetime=access_lifetime)
    return refresh, access
