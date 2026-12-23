"""Which addresses the page loader may connect to. Standard library only.

A name is resolved once, every address it has is checked, and the connection goes to a checked one: a
later answer of DNS changes nothing. Each redirect passes the same way.
"""
from __future__ import annotations

import ipaddress
import re
import socket
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

URL_CHARS = 2000
PORTS = {"http": 80, "https": 443}

# The portal with everything on its server. The address of the server is asked from DNS: this repository
# is public and does not name it.
PORTAL_DOMAIN = "kolberg.uz"
SERVER_NAME = "app.kolberg.uz"

# Characters of an address that stay as they are.
_SAFE = "/%:@!$&'()*+,;=~-._?"
_HOST_RE = re.compile(r"[a-z0-9_-]+(\.[a-z0-9_-]+)*")
_GLOBAL_V6 = ipaddress.IPv6Network("2000::/3")
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")

Address = ipaddress.IPv4Address | ipaddress.IPv6Address


class Refused(Exception):
    """The page is not loaded; the text goes to the client."""


class Forbidden(Refused):
    """The rules do not let it: this address is not opened at any time."""


@dataclass(frozen=True)
class Target:
    scheme: str
    # As in DNS: lower case, punycode, an IPv6 address without brackets.
    host: str
    port: int
    # With the query.
    path: str

    @property
    def host_header(self) -> str:
        name = f"[{self.host}]" if ":" in self.host else self.host
        return name if self.port == PORTS[self.scheme] else f"{name}:{self.port}"

    @property
    def url(self) -> str:
        return f"{self.scheme}://{self.host_header}{self.path}"


def parse(url: str) -> Target:
    if len(url) > URL_CHARS:
        raise Forbidden(f"The address is longer than {URL_CHARS} characters.")
    # urlsplit() would drop some of them silently.
    if any(char <= " " or char in "\\\x7f" for char in url):
        raise Forbidden("There are spaces, control characters or backslashes in the address.")
    try:
        parts = urlsplit(url)
        port = parts.port
        host = _ascii_host(parts.hostname or "")
    except ValueError:
        raise Forbidden("This is not an address of a page.") from None
    if parts.scheme not in PORTS:
        raise Forbidden("Only http and https are possible.")
    if "@" in parts.netloc:
        raise Forbidden("A login in the address is not possible.")
    if port is None:
        port = PORTS[parts.scheme]
    if port not in PORTS.values():
        raise Forbidden("Only the ports 80 and 443 are possible.")
    path = quote(parts.path or "/", safe=_SAFE)
    if parts.query:
        path += "?" + quote(parts.query, safe=_SAFE)
    target = Target(parts.scheme, host, port, path)
    if len(target.url) > URL_CHARS:
        raise Forbidden(f"The address is longer than {URL_CHARS} characters.")
    return target


def _ascii_host(host: str) -> str:
    if ":" in host:
        # Raises ValueError. A zone would name an interface of the container.
        if "%" in host:
            raise ValueError(host)
        return str(ipaddress.IPv6Address(host))
    # UnicodeError is a ValueError.
    name = host.encode("idna").decode("ascii").lower().removesuffix(".")
    if not _HOST_RE.fullmatch(name):
        raise ValueError(host)
    last = name.rpartition(".")[2]
    if last.isdigit() or last.startswith("0x"):
        # An IPv4 address in its usual form only: 2130706433 and 0177.0.0.1 are read differently here and there.
        return str(ipaddress.IPv4Address(name))
    return name


def is_portal(host: str) -> bool:
    return host == PORTAL_DOMAIN or host.endswith(f".{PORTAL_DOMAIN}")


def _unwrap(address: str) -> Address:
    """The address the packets go to: IPv4 inside a mapped, 6to4 or NAT64 one."""
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv4Address):
        return ip
    if ip in _NAT64:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.ipv4_mapped or ip.sixtofour or ip


def is_public(address: str) -> bool:
    ip = _unwrap(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip not in _GLOBAL_V6:
        return False
    # Multicast of IPv4 counts as global.
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def lookup(host: str) -> list[str]:
    """All addresses of a name; an address is its own."""
    try:
        found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    # A zone (fe80::1%eth0) says nothing about the address.
    return list(dict.fromkeys(str(item[4][0]).partition("%")[0] for item in found))


def resolve(target: Target) -> list[str]:
    """Checked addresses to connect to. One bad address is enough to refuse."""
    if is_portal(target.host):
        raise Forbidden("The portal is not opened as a page: use its tools.")
    server = {_unwrap(address) for address in lookup(SERVER_NAME)}
    if not server:
        raise Refused("The address cannot be checked now: the name of the portal is not resolved.")
    found = lookup(target.host)
    if not found:
        raise Refused(f"There is no site {target.host}.")
    if not all(is_public(address) and _unwrap(address) not in server for address in found):
        raise Forbidden("The address leads into a closed network or to the server of the portal.")
    # The network of the container has no IPv6.
    return sorted(found, key=lambda address: ":" in address)


def connect(address: str, port: int, seconds: float) -> socket.socket:
    """`address` is a checked one, so nothing is resolved here."""
    return socket.create_connection((address, port), seconds)
