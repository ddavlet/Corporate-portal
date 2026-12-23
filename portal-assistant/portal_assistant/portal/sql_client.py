"""Read-only SQL: the three postgres-mcp servers (SSE, Basic Auth on Traefik)."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx2
from mcp import Client
from mcp.client.sse import sse_client

from ..http_client import build_http_client
from .mcp_client import RemoteTools

_CONNECT_SECONDS = 20.0
_READ_SECONDS = 180.0


def sql_tools(name: str, url: str, user: str, password: str, hosts: frozenset[str]) -> RemoteTools:
    def http_factory(
        headers: dict[str, str] | None = None, timeout: httpx2.Timeout | None = None, auth: httpx2.Auth | None = None
    ) -> httpx2.AsyncClient:
        return build_http_client(hosts, headers=headers, timeout=timeout, auth=auth)

    @asynccontextmanager
    async def connect() -> AsyncIterator[Client]:
        transport = sse_client(
            url,
            timeout=_CONNECT_SECONDS,
            sse_read_timeout=_READ_SECONDS,
            httpx_client_factory=http_factory,
            auth=httpx2.BasicAuth(user, password),
        )
        # postgres-mcp 0.3.0 knows only the initialize handshake.
        async with Client(transport, mode="legacy", validate_tool_results=False) as client:
            yield client

    return RemoteTools(name, connect)
