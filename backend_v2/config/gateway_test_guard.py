"""Blocks HTTP calls to the real tg-gateway while tests run.

Post-deploy tests and `make test` run inside the production `backend_v2` container, whose env
points MESSAGING_GATEWAY_* at the live gateway. settings.py clears those URLs under tests and
calls install(), so any request that still reaches a gateway host fails like an unreachable
gateway instead of producing real Telegram traffic. Not a test module: the name deliberately
does not match Django's `test*.py` discovery pattern.
"""

from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter

DEFAULT_GATEWAY_HOSTS = frozenset({"tg_gateway", "tg-gateway"})

_blocked_hosts: set[str] = set(DEFAULT_GATEWAY_HOSTS)
_original_send = None


class RealGatewayCallInTests(requests.exceptions.ConnectionError):
    """A test tried to reach the real tg-gateway; mock post_messaging_gateway or requests.post."""


def host_of(url: str) -> str:
    return (urlsplit(url or "").hostname or "").lower()


def blocked_hosts() -> frozenset[str]:
    return frozenset(_blocked_hosts)


def _guarded_send(self, request, *args, **kwargs):
    host = host_of(request.url)
    if host in _blocked_hosts:
        raise RealGatewayCallInTests(f"Real tg-gateway call blocked in tests: host={host}", request=request)
    return _original_send(self, request, *args, **kwargs)


_guarded_send._gateway_test_guard = True


def install(extra_hosts=()) -> None:
    """Wrap HTTPAdapter.send once; repeated calls only extend the blocked host list."""
    global _original_send
    _blocked_hosts.update(h.lower() for h in extra_hosts if h)
    if getattr(HTTPAdapter.send, "_gateway_test_guard", False):
        return
    _original_send = HTTPAdapter.send
    HTTPAdapter.send = _guarded_send
