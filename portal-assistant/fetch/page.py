"""Text and links of an HTML page. Standard library only."""
from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import urljoin

import guard

LINKS = 500
# All links together: the answer with them is one JSON frame.
_LINK_CHARS = 400_000
_TITLE_CHARS = 300

_SKIPPED = frozenset({"script", "style", "template", "noscript", "svg"})
_LINES = frozenset(
    {
        "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt", "figcaption", "figure", "footer",
        "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "option", "p", "pre",
        "section", "table", "tr", "ul",
    }
)  # fmt: skip
_CHARSET_RE = re.compile(rb"<meta[^>]{0,200}?charset\s*=\s*[\"']?\s*([A-Za-z0-9_-]{1,40})", re.IGNORECASE)


class _Page(HTMLParser):
    def __init__(self, url: str) -> None:
        super().__init__()
        self.title = ""
        self.links: dict[str, None] = {}
        self._base = url
        # href -> address with the current base: a page may repeat a link thousands of times.
        self._addresses: dict[str, str] = {}
        self._parts: list[str] = []
        self._skipped = 0
        self._in_title = False
        self._link = ""
        self._link_chars = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # A title without its end does not take the page.
        self._in_title = False
        if tag in _SKIPPED:
            self._skipped += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "base":
            self._base = self._address(dict(attrs).get("href")) or self._base
            self._addresses.clear()
        elif tag == "a":
            self._close_link()
            self._open_link(self._address(dict(attrs).get("href")))
        elif tag in ("td", "th"):
            self._parts.append(" | ")
        elif tag in _LINES:
            self._parts.append("\n- " if tag == "li" else "\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # <svg/> opens nothing.
        if tag not in _SKIPPED:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIPPED:
            self._skipped = max(self._skipped - 1, 0)
        elif tag == "title":
            self._in_title = False
        elif tag == "a":
            self._close_link()
        elif tag in _LINES:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skipped:
            return
        text = re.sub(r"\s+", " ", data)
        if self._in_title:
            self.title = (self.title + text)[:_TITLE_CHARS]
        else:
            self._parts.append(text)

    def _address(self, href: str | None) -> str:
        """The address as the loader would open it; empty for what it would not."""
        href = (href or "").strip()
        if href not in self._addresses:
            try:
                self._addresses[href] = guard.parse(urljoin(self._base, href)).url
            except (guard.Refused, ValueError):
                self._addresses[href] = ""
        return self._addresses[href]

    def _open_link(self, url: str) -> None:
        # An address is written once: repeated, it would make the text larger than any limit.
        if not url or self._skipped or url in self.links:
            return
        if len(self.links) >= LINKS or self._link_chars + len(url) > _LINK_CHARS:
            return
        self.links[url] = None
        self._link_chars += len(url)
        self._link = url

    def _close_link(self) -> None:
        if self._link:
            self._parts.append(f" <{self._link}> ")
            self._link = ""

    def text(self) -> str:
        self._close_link()
        lines = (re.sub(r" {2,}", " ", line).strip() for line in "".join(self._parts).split("\n"))
        return "\n".join(line for line in lines if line not in ("", "-", "|"))


def decode(body: bytes, charset: str | None) -> str:
    if charset is None:
        found = _CHARSET_RE.search(body[:4096])
        charset = found[1].decode("ascii") if found else "utf-8"
    try:
        return body.decode(charset, "replace")
    except (LookupError, ValueError):
        return body.decode("utf-8", "replace")


def read(html: str, url: str) -> tuple[str, str, list[str]]:
    """Title, text and links of the page at `url`. A link stands in the text as <address> after its
    words, the first time it is met."""
    page = _Page(url)
    page.feed(html)
    page.close()
    return page.title.strip(), page.text(), list(page.links)
