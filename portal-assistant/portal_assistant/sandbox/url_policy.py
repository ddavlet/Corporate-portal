"""Which web addresses open without a button of the owner.

An address can carry data out, so the model does not choose it freely: known are only addresses the owner
wrote himself, results of the search, links of the pages already opened and what he allowed with a button.
They are compared as a whole, with their parameters. The loader has its own rules about closed networks,
see fetch/guard.py.
"""
from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable
from urllib.parse import quote, urlsplit

from ..storage.db import Database

URL_CHARS = 2000

# Where an address is known from.
OWNER, SEARCH, PAGE, BUTTON = "owner", "search", "page", "button"

# Official sites of Uzbekistan: the central bank, the laws and the taxes. Only short addresses without
# parameters: a long one could carry data there as well.
TRUSTED_HOSTS = frozenset({"cbu.uz", "lex.uz", "soliq.uz"})
TRUSTED_PATH_CHARS = 40

_PORTS = {"http": 80, "https": 443}
_PORTAL_DOMAIN = "kolberg.uz"
_SAFE = "/%:@!$&'()*+,;=~-._?"
_HOST_RE = re.compile(r"[a-z0-9_-]+(\.[a-z0-9_-]+)*")
_ESCAPE_RE = re.compile(r"%[0-9a-fA-F]{2}")

_IN_TEXT_RE = re.compile(
    r"https?://[^\s<>\"«»]+"
    # Without a scheme: a site, but not the end of an e-mail address.
    r"|(?<![\w@./-])(?:[\w-]+\.)+[^\W\d_]{2,}(?::\d+)?(?:[/?#][^\s<>\"«»]*)?",
    re.IGNORECASE,
)
_AFTER_ADDRESS = ".,;:!?…'*`"


class UrlRefused(Exception):
    """The address is never opened; the text is for the model."""


def normalize(url: str) -> str:
    """One form for the comparison, the card and the loader."""
    if len(url) > URL_CHARS:
        raise UrlRefused(f"The address is longer than {URL_CHARS} characters.")
    if any(char <= " " or char in "\\\x7f" for char in url):
        raise UrlRefused("There are spaces, control characters or backslashes in the address.")
    try:
        parts = urlsplit(url)
        port = parts.port
        host = _ascii_host(parts.hostname or "")
    except ValueError:
        raise UrlRefused("This is not an address of a page: a full one is needed, with https://.") from None
    if parts.scheme not in _PORTS:
        raise UrlRefused("Only http and https are possible.")
    if "@" in parts.netloc:
        raise UrlRefused("A login in the address is not possible.")
    if port not in (None, *_PORTS.values()):
        raise UrlRefused("Only the ports 80 and 443 are possible.")
    if host == _PORTAL_DOMAIN or host.endswith(f".{_PORTAL_DOMAIN}"):
        raise UrlRefused("The portal is not opened as a page: use its tools.")
    name = f"[{host}]" if ":" in host else host
    place = name if port in (None, _PORTS[parts.scheme]) else f"{name}:{port}"
    address = f"{parts.scheme}://{place}{_quoted(parts.path or '/')}"
    if parts.query:
        address += "?" + _quoted(parts.query)
    if len(address) > URL_CHARS:
        raise UrlRefused(f"The address is longer than {URL_CHARS} characters.")
    return address


def _quoted(text: str) -> str:
    return _ESCAPE_RE.sub(lambda match: match[0].upper(), quote(text, safe=_SAFE))


def _ascii_host(host: str) -> str:
    """Raises ValueError, UnicodeError is one too."""
    if ":" in host:
        if "%" in host:
            raise ValueError(host)
        return str(ipaddress.IPv6Address(host))
    name = host.encode("idna").decode("ascii").lower().removesuffix(".")
    if not _HOST_RE.fullmatch(name):
        raise ValueError(host)
    last = name.rpartition(".")[2]
    if last.isdigit() or last.startswith("0x"):
        return str(ipaddress.IPv4Address(name))
    return name


def addresses_in(text: str) -> list[str]:
    """Addresses the owner wrote. One without a scheme means both of them."""
    found: list[str] = []
    for match in _IN_TEXT_RE.finditer(text):
        address = match[0].rstrip(_AFTER_ADDRESS)
        while address.endswith(")") and address.count(")") > address.count("("):
            address = address[:-1].rstrip(_AFTER_ADDRESS)
        has_scheme = address.lower().startswith(("http://", "https://"))
        found += [address] if has_scheme else [f"https://{address}", f"http://{address}"]
    return found


class UrlPolicy:
    def __init__(self, db: Database) -> None:
        self._db = db

    def remember(self, urls: Iterable[str], source: str) -> None:
        """`urls` in any form; what is never opened is left out."""
        for url in urls:
            try:
                address = normalize(url)
            except UrlRefused:
                continue
            self._db.execute(
                "INSERT OR IGNORE INTO seen_urls (url, source, created_at) VALUES (?, ?, ?)",
                (address, source, self._db.now_iso()),
            )

    def is_known(self, address: str) -> bool:
        """`address` in its normal form."""
        if self._db.one("SELECT 1 FROM seen_urls WHERE url = ?", (address,)) is not None:
            return True
        parts = urlsplit(address)
        return (
            parts.scheme == "https"
            and parts.netloc.removeprefix("www.") in TRUSTED_HOSTS
            and not parts.query
            and len(parts.path) <= TRUSTED_PATH_CHARS
        )
