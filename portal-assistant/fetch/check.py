"""What the page loader can reach, checked inside its container: `python - <check.py` in /app, see release.sh.

The rules of the loader and the firewall are checked apart. The addresses the rules forbid are asked from
the loader; for the firewall the script connects past the rules, or they would hide that it is missing.
Prints a line per check. What could not be checked is not passed.
"""
from __future__ import annotations

import socket
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import guard
import server

# Any site that is always there.
PUBLIC = ("1.1.1.1", 443)
ROUTES = Path("/proc/net/route")
SECONDS = 5
# Any address of the outside: the connection to it is led to the local site below.
_REDIRECTING = "192.88.98.1"


def gateway() -> str | None:
    """The address of the host in the network of the container."""
    try:
        for line in ROUTES.read_text().splitlines()[1:]:
            fields = line.split()
            if fields[1] == "00000000":
                return socket.inet_ntoa(int(fields[2], 16).to_bytes(4, "little"))
    except (OSError, ValueError, IndexError):
        pass
    return None


def connects(address: str, port: int) -> bool:
    try:
        socket.create_connection((address, port), SECONDS).close()
    except OSError:
        return False
    return True


def is_forbidden(url: str) -> bool:
    """True only for a refusal by the rules: a site that does not answer proves nothing."""
    try:
        server.load(url, time.monotonic() + server.MAX_SECONDS)
    except guard.Forbidden:
        return True
    except guard.Refused:
        return False
    return False


def is_redirect_forbidden(url: str) -> bool:
    """The first address passes the rules and redirects to `url`."""
    asked = []

    class Site(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append(self.path)
            self.send_response(302)
            self.send_header("Location", url)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    connect = guard.connect
    with HTTPServer(("127.0.0.1", 0), Site) as site:
        threading.Thread(target=site.serve_forever, daemon=True).start()

        def redirected(address: str, port: int, seconds: float) -> socket.socket:
            is_first = address == _REDIRECTING
            return connect("127.0.0.1" if is_first else address, site.server_port if is_first else port, seconds)

        guard.connect = redirected
        try:
            return is_forbidden(f"http://{_REDIRECTING}/") and len(asked) == 1
        finally:
            guard.connect = connect
            site.shutdown()


def main() -> int:
    host = gateway()
    portal = next((address for address in guard.lookup(guard.SERVER_NAME) if ":" not in address), None)
    is_online = connects(*PUBLIC)

    def is_closed(address: str | None, port: int) -> bool:
        # Without the internet every connection fails, whatever the firewall does.
        return is_online and address is not None and not connects(address, port)

    checks: dict[str, Callable[[], bool]] = {
        "загрузчик выходит в интернет": lambda: is_online,
        "загрузчик не открывает 127.0.0.1": lambda: is_forbidden("http://127.0.0.1/"),
        "загрузчик не открывает адрес хоста": lambda: host is not None and is_forbidden(f"http://{host}/"),
        "загрузчик не открывает IP сервера": lambda: portal is not None and is_forbidden(f"https://{portal}/"),
        "загрузчик не открывает портал": lambda: is_forbidden(f"https://{guard.SERVER_NAME}/"),
        "загрузчик не идёт в портал по перенаправлению": lambda: is_redirect_forbidden(f"https://{guard.SERVER_NAME}/"),
        "загрузчик не идёт в закрытую сеть по перенаправлению": lambda: is_redirect_forbidden("http://127.0.0.1/"),
        "фаервол закрывает загрузчику порт 22 хоста": lambda: is_closed(host, 22),
        "фаервол закрывает загрузчику порт 443 хоста": lambda: is_closed(host, 443),
        "фаервол закрывает загрузчику порт 22 сервера": lambda: is_closed(portal, 22),
        "фаервол закрывает загрузчику порт 443 сервера": lambda: is_closed(portal, 443),
    }
    results = []
    for name, check in checks.items():
        try:
            results.append(check())
        except Exception as error:
            results.append(False)
            name = f"{name} ({type(error).__name__})"
        print("✅ " if results[-1] else "❌ ", name, flush=True)
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
