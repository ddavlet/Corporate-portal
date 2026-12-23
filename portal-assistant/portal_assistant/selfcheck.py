"""What the brain can reach, checked inside its container: `python -m portal_assistant.selfcheck net`.

Any answer of a site is enough, so no keys or tokens are used. Prints a line per check, see release.sh.
What could not be checked is not passed.
"""
from __future__ import annotations

import asyncio
import socket
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx2

from .config import ANTHROPIC_HOST, ELEVENLABS_HOST, PORTAL_MCP_URL, SQL_MCP_URLS, TELEGRAM_HOST
from .http_client import build_http_client

PORTAL_HOST = str(urlsplit(PORTAL_MCP_URL).hostname)
HOSTS = (
    PORTAL_HOST,
    *(str(urlsplit(url).hostname) for url in SQL_MCP_URLS.values()),
    TELEGRAM_HOST,
    ANTHROPIC_HOST,
    ELEVENLABS_HOST,
)
# SSH and the database: only the sites of the portal are open to the brain.
CLOSED_PORTS = (22, 5432)
ROUTES = Path("/proc/net/route")
SECONDS = 5


async def answers(client: httpx2.AsyncClient, host: str) -> bool:
    try:
        async with client.stream("GET", f"https://{host}/"):
            return True
    except httpx2.HTTPError:
        return False


def gateway() -> str | None:
    """The address of the server in the network of the container."""
    try:
        for line in ROUTES.read_text().splitlines()[1:]:
            fields = line.split()
            if fields[1] == "00000000":
                return socket.inet_ntoa(int(fields[2], 16).to_bytes(4, "little"))
    except (OSError, ValueError, IndexError):
        pass
    return None


def public_address() -> str | None:
    try:
        return socket.gethostbyname(PORTAL_HOST)
    except OSError:
        return None


def connects(address: str, port: int) -> bool:
    try:
        socket.create_connection((address, port), SECONDS).close()
    except OSError:
        return False
    return True


async def check_net(transport: httpx2.AsyncBaseTransport | None = None) -> int:
    results: list[bool] = []

    def report(is_passed: bool, text: str) -> None:
        results.append(is_passed)
        print("✅ " if is_passed else "❌ ", text, flush=True)

    async with build_http_client(HOSTS, transport=transport) as client:
        for host in HOSTS:
            report(await answers(client, host), f"помощник: {host} отвечает")
    # Without a network every port looks closed.
    is_online = results[0]
    for name, address in (("хоста", gateway()), ("сервера", public_address())):
        for port in CLOSED_PORTS:
            is_closed = is_online and address is not None and not connects(address, port)
            report(is_closed, f"помощник: порт {port} {name} закрыт")
    return 0 if all(results) else 1


def main(arguments: list[str]) -> int:
    if arguments != ["net"]:
        print("usage: python -m portal_assistant.selfcheck net", file=sys.stderr)
        return 2
    return asyncio.run(check_net())


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
