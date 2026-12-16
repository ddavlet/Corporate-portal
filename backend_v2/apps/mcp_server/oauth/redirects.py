"""redirect_uri allowlist for OAuth on the shared portal host (PORTAL_SHARED_HOST).

A token from the shared host works in every MCP company of the user, so a code may only be
sent to a known MCP client: https on a host of MCP_SHARED_REDIRECT_HOSTS (exact match) or a
loopback address (desktop clients, RFC 8252). Tenant hosts are not affected.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from django.conf import settings

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_allowed_shared_redirect_uri(uri) -> bool:
    try:
        parts = urlsplit(str(uri))
        host = (parts.hostname or "").lower()
        _ = parts.port  # raises ValueError on a malformed port
    except ValueError:
        return False
    if not host or parts.username is not None or parts.password is not None:
        return False
    if host in _LOOPBACK_HOSTS:
        return parts.scheme in {"http", "https"}
    allowed = {h.strip().lower() for h in settings.MCP_SHARED_REDIRECT_HOSTS if h.strip()}
    return parts.scheme == "https" and host in allowed


def redirect_host(uri) -> str:
    """Host of a redirect_uri for showing to the user ("" if it has none)."""
    try:
        return (urlsplit(str(uri)).hostname or "").lower()
    except ValueError:
        return ""
