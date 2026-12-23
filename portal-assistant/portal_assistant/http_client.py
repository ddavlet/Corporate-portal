"""The only way out of the brain: https to a fixed list of hosts, no redirects, no proxies from env.

The check sits in the transport, so it also covers requests made by the anthropic and mcp SDKs
with a client built here, including redirects they follow on their own.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping

import httpx2

DEFAULT_TIMEOUT = httpx2.Timeout(30.0, connect=10.0)


class HostNotAllowed(httpx2.ConnectError):
    """The request was stopped before any connection was made."""


class AllowlistTransport(httpx2.AsyncBaseTransport):
    def __init__(self, hosts: Iterable[str], inner: httpx2.AsyncBaseTransport) -> None:
        self._hosts = frozenset(hosts)
        self._inner = inner

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        url = request.url
        if url.scheme != "https" or url.host not in self._hosts or url.port not in (None, 443):
            # The path may carry a token: name the host only.
            raise HostNotAllowed(f"host is not allowed: {url.scheme}://{url.host}", request=request)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def build_http_client(
    hosts: Iterable[str],
    *,
    headers: Mapping[str, str] | None = None,
    timeout: httpx2.Timeout | None = None,
    auth: httpx2.Auth | None = None,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> httpx2.AsyncClient:
    """`transport` replaces the network in tests; the allowlist applies to it too."""
    return httpx2.AsyncClient(
        transport=AllowlistTransport(hosts, transport or httpx2.AsyncHTTPTransport(trust_env=False)),
        headers=dict(headers) if headers else None,
        timeout=timeout or DEFAULT_TIMEOUT,
        auth=auth,
        follow_redirects=False,
        trust_env=False,
    )
