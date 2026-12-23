"""Message look. Every element has a rich form and an HTML form for clients or calls that refuse it.

  Table    - rich table        / lines "name: value"
  Details  - expandable block  / <blockquote expandable>
  Button   - colour, disabled  / an icon in the text, the disabled button is left out
"""
from __future__ import annotations

import html
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field, replace
from itertools import pairwise
from typing import Any

# Telegram counts UTF-16 units after parsing of entities; the rest is left for a topic label.
MESSAGE_LIMIT = 4096
CHUNK_LIMIT = 3900

# Limits of the button that copies a text and of the hint in the input field.
COPY_LIMIT = 256
_PLACEHOLDER_LIMIT = 64
# Telegram takes 1024 units under a document; the rest is left for a topic label.
CAPTION_LIMIT = 800

FORM_RICH, FORM_HTML, FORM_PLAIN = 0, 1, 2

_STYLE_ICONS = {"success": "✅ ", "danger": "✖️ "}
_INLINE_RE = re.compile(r"\*\*(?P<bold>[^\n]+?)\*\*|`(?P<code>[^`\n]+)`")
# What Telegram may turn into a link by itself: an address with a scheme, a domain, an IP address.
_ADDRESS_RE = re.compile(
    r"(?:https?|ftp|tg|ton|tonsite)://[^\s<>]*"
    r"|(?<![\w-])(?:(?:[\w-]+\.)+(?:xn--[a-z0-9-]+|[^\W\d_]{2,})|\d{1,3}(?:\.\d{1,3}){3})(?::\d+)?(?:[/?#][^\s<>]*)?",
    re.IGNORECASE,
)
# Telegram does not continue an address over it.
_BREAK = "\u200b"
_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*#*$")
_BULLET_RE = re.compile(r"^(\s*)[-*]\s+")
_TABLE_RULE_RE = re.compile(r"^\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?$")


@dataclass(frozen=True)
class Button:
    text: str
    data: str | None = None
    url: str | None = None
    style: str | None = None
    disabled: bool = False
    # Text the button copies.
    copy: str | None = None


@dataclass(frozen=True)
class Paragraph:
    """Text with **bold** and `code`; everything else is literal."""

    text: str


@dataclass(frozen=True)
class Table:
    header: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class Details:
    summary: str
    blocks: tuple[Paragraph | Table, ...]


Block = Paragraph | Table | Details


@dataclass(frozen=True)
class Outgoing:
    """One Telegram message in all its forms, ready to be stored in the outbox."""

    html: str
    plain: str
    rich: list[dict[str, Any]] | None = None
    buttons: list[list[Button]] = field(default_factory=list)
    # Hint of the input field: the client opens a reply to this message. Telegram takes it instead of buttons.
    ask: str | None = None
    # A file under the text: its name on the disk and the name for the owner, see sandbox/files.py.
    document: dict[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Outgoing:
        buttons = [[Button(**button) for button in row] for row in data["buttons"]]
        return cls(
            html=data["html"],
            plain=data["plain"],
            rich=data["rich"],
            buttons=buttons,
            ask=data.get("ask"),
            document=data.get("document"),
        )


def text_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


# -- Inline text --


def _inline(text: str, plain: Callable[[str], Any], bold: Callable[[str], Any], code: Callable[[str], Any]) -> list[Any]:
    parts, position = [], 0
    for match in _INLINE_RE.finditer(text):
        if match.start() > position:
            parts.append(plain(text[position : match.start()]))
        parts.append(bold(match["bold"]) if match["bold"] else code(match["code"]))
        position = match.end()
    if position < len(text):
        parts.append(plain(text[position:]))
    return parts


def _escape(text: str) -> str:
    return html.escape(text, quote=False)


def _html_inline(text: str) -> str:
    """Addresses become code, otherwise Telegram makes links of them, and the text may come from data.

    They are looked for without the markup: bold in the middle of an address does not hide it.
    """
    pieces = _inline(text, lambda t: (t, ""), lambda t: (t, "b"), lambda t: (t, "code"))
    addresses = [match.span() for match in _ADDRESS_RE.finditer("".join(piece for piece, _ in pieces))]
    parts, start = [], 0
    for piece, style in pieces:
        end = start + len(piece)
        cuts = sorted({start, end, *(edge for span in addresses for edge in span if start < edge < end)})
        for left, right in pairwise(cuts):
            tag = "code" if any(first <= left < last for first, last in addresses) else style
            escaped = _escape(piece[left - start : right - start])
            parts.append(f"<{tag}>{escaped}</{tag}>" if tag else escaped)
        start = end
    return "".join(parts)


def _rich_inline(text: str) -> Any:
    parts = _inline(text, str, lambda t: {"type": "bold", "text": t}, lambda t: {"type": "code", "text": t})
    return parts[0] if len(parts) == 1 else parts or ""


def _plain_inline(text: str) -> str:
    """Text without markup; addresses are broken by an invisible character and stay plain text."""
    return _ADDRESS_RE.sub(_broken, "".join(_inline(text, str, str, str)))


def _broken(match: re.Match[str]) -> str:
    return match[0].replace("://", f":{_BREAK}//").replace(".", f".{_BREAK}")


# -- Blocks --


def _table_lines(table: Table) -> list[str]:
    """Row as "first cell: name value, name value"."""
    lines = []
    for row in table.rows:
        cells = [
            f"{name}: {value}" if name else value for name, value in zip(table.header[1:], row[1:], strict=False) if value
        ]
        name = row[0].replace("**", "")
        lines.append(f"**{name}**: " + "; ".join(cells) if name and cells else name or "; ".join(cells))
    return lines or ["; ".join(table.header)]


def _flat(block: Block) -> str:
    """Block as marked text without rich elements."""
    if isinstance(block, Paragraph):
        return block.text
    if isinstance(block, Table):
        return "\n".join(_table_lines(block))
    return "\n".join([f"**{block.summary}**", *(_flat(inner) for inner in block.blocks)])


def _html_block(block: Block) -> str:
    if isinstance(block, Details):
        body = "\n".join(_html_inline(_flat(inner)) for inner in block.blocks)
        return f"{_html_inline(block.summary)}\n<blockquote expandable>{body}</blockquote>"
    return _html_inline(_flat(block))


def _rich_block(block: Block) -> dict[str, Any]:
    if isinstance(block, Paragraph):
        return {"type": "paragraph", "text": _rich_inline(block.text)}
    if isinstance(block, Details):
        return {
            "type": "details",
            "summary": _rich_inline(block.summary),
            "blocks": [_rich_block(inner) for inner in block.blocks],
        }

    def cell(text: str, header: bool = False) -> dict[str, Any]:
        data = {"text": _rich_inline(text), "align": "left", "valign": "middle"}
        return {**data, "is_header": True} if header else data

    return {
        "type": "table",
        "is_bordered": True,
        "is_compact": True,
        "cells": [[cell(text, True) for text in block.header], *([cell(text) for text in row] for row in block.rows)],
    }


def compose(blocks: Sequence[Block], buttons: Iterable[Iterable[Button]] = ()) -> Outgoing:
    needs_rich = any(not isinstance(block, Paragraph) for block in blocks)
    return Outgoing(
        html="\n\n".join(_html_block(block) for block in blocks),
        plain="\n\n".join(_plain_inline(_flat(block)) for block in blocks),
        rich=[_rich_block(block) for block in blocks] if needs_rich else None,
        buttons=[list(row) for row in buttons],
    )


def note(text: str, buttons: Iterable[Iterable[Button]] = ()) -> Outgoing:
    """A short message of the service itself."""
    return compose([Paragraph(text)], buttons)


def document(stored_as: str, name: str, caption: str) -> Outgoing:
    """A file with a short text under it."""
    message = compose([Paragraph(clip(caption, CAPTION_LIMIT))])
    return replace(message, document={"stored_as": stored_as, "name": name})


# -- Answers of the model --


def _cells(line: str) -> tuple[str, ...]:
    return tuple(cell.strip() for cell in line.strip().strip("|").split("|"))


def parse_blocks(text: str) -> list[Block]:
    """Paragraphs, bullets, headings and pipe tables; unknown markup stays as text."""
    blocks: list[Block] = []
    paragraph: list[str] = []

    def flush() -> None:
        if paragraph:
            blocks.append(Paragraph("\n".join(paragraph)))
            paragraph.clear()

    lines = text.strip().splitlines()
    index = 0
    while index < len(lines):
        line = lines[index].rstrip()
        is_table = "|" in line and index + 1 < len(lines) and _TABLE_RULE_RE.match(lines[index + 1].strip())
        if is_table and "|" in lines[index + 1]:
            flush()
            header = _cells(line)
            rows = []
            index += 2
            while index < len(lines) and "|" in lines[index]:
                row = _cells(lines[index])
                rows.append((row + ("",) * len(header))[: len(header)])
                index += 1
            blocks.append(Table(header, tuple(rows)))
            continue
        if not line.strip():
            flush()
        elif heading := _HEADING_RE.match(line):
            flush()
            paragraph.append(f"**{heading[1].replace('**', '')}**")
        else:
            paragraph.append(_BULLET_RE.sub(r"\1• ", line))
        index += 1
    flush()
    return blocks


def _cut(text: str, limit: int) -> list[str]:
    """Pieces of at most `limit` units, cut at a line end or a space where possible."""
    pieces = []
    while text_length(text) > limit:
        # At most `limit` units, and never half of a surrogate pair.
        head = text.encode("utf-16-le")[: limit * 2].decode("utf-16-le", errors="ignore")
        for separator in ("\n", " "):
            position = head.rfind(separator)
            if position > len(head) // 2:
                head = head[:position]
                break
        pieces.append(head)
        text = text[len(head) :].lstrip("\n ")
    return [*pieces, text] if text else pieces


def _size(text: str) -> int:
    """Length of marked text in the longest form: the plain one is longer by the breaks in addresses."""
    return max(text_length(text), text_length(_plain_inline(text)))


def size_of(blocks: Iterable[Block]) -> int:
    """Length of the blocks in one message, in the longest form."""
    return sum(_size(_flat(block)) + 2 for block in blocks)


def clip(text: str, limit: int) -> str:
    """The beginning of a marked text that fits into `limit` in every form."""
    if _size(text) <= limit:
        return text
    head = _cut(text, max(limit - 1, 1))[0]
    return f"{head if _size(head) < limit else _cut(head, max(limit // 2, 1))[0]}…"


def _pieces(block: Block, limit: int) -> list[Block]:
    if _size(_flat(block)) <= limit:
        return [block]
    if isinstance(block, Table) and len(block.rows) > 1:
        middle = len(block.rows) // 2
        return [
            piece
            for rows in (block.rows[:middle], block.rows[middle:])
            for piece in _pieces(Table(block.header, rows), limit)
        ]
    # The breaks make a text less than twice as long, so halves always fit.
    pieces = _cut(_flat(block), limit)
    return [Paragraph(part) for piece in pieces for part in (_cut(piece, limit // 2) if _size(piece) > limit else [piece])]


def render_answer(text: str, buttons: Iterable[Iterable[Button]] = ()) -> list[Outgoing]:
    """An answer as one or more messages; the buttons go under the last one."""
    chunks: list[list[Block]] = [[]]
    size = 0
    for block in parse_blocks(text):
        for piece in _pieces(block, CHUNK_LIMIT):
            length = _size(_flat(piece)) + 2
            if chunks[-1] and size + length > CHUNK_LIMIT:
                chunks.append([])
                size = 0
            chunks[-1].append(piece)
            size += length
    last = len(chunks) - 1
    return [compose(chunk, buttons if index == last else ()) for index, chunk in enumerate(chunks)]


def render_transcript(text: str, buttons: Iterable[Iterable[Button]] = ()) -> list[Outgoing]:
    """What was recognized, whole and without markup, in as many messages as it takes. The cut does not
    depend on the buttons, so the last message can be edited alone."""
    literal = text.replace("**", "").replace("`", "'")
    pieces = _pieces(Paragraph(f"🎙 Понял так: «{literal}»"), CHUNK_LIMIT)
    last = len(pieces) - 1
    return [compose([piece], buttons if index == last else ()) for index, piece in enumerate(pieces)]


def draft_text(text: str) -> str:
    """The tail of an unfinished answer without markup."""
    return _cut(_plain_inline(text), MESSAGE_LIMIT)[-1] if text.strip() else ""


# -- Bot API parameters --


def _keyboard(buttons: list[list[Button]], *, simple: bool) -> dict[str, Any] | None:
    rows = []
    for row in buttons:
        items = []
        for button in row:
            if button.disabled:
                if not simple:
                    items.append({"text": button.text, "disabled": {}})
                continue
            item: dict[str, Any] = {"text": button.text}
            if button.url:
                item["url"] = button.url
            elif button.copy:
                item["copy_text"] = {"text": button.copy}
            else:
                item["callback_data"] = button.data
            if button.style:
                if simple:
                    item["text"] = _STYLE_ICONS.get(button.style, "") + button.text
                else:
                    item["style"] = button.style
            items.append(item)
        if items:
            rows.append(items)
    return {"inline_keyboard": rows} if rows else None


def request_params(
    message: Outgoing, form: int, *, label: str | None = None, edit: bool = False
) -> tuple[str, dict[str, Any]]:
    """Method and parameters without the address. `label` names the topic a message could not get into.
    The content of a document is not among them."""
    keyboard = _keyboard(message.buttons, simple=form == FORM_PLAIN)
    if message.ask and not edit:
        keyboard = {"force_reply": True, "input_field_placeholder": message.ask[:_PLACEHOLDER_LIMIT]}
    if form == FORM_RICH and message.rich:
        blocks = [{"type": "paragraph", "text": {"type": "bold", "text": label}}] if label else []
        # No entity detection: addresses in data must not turn into links.
        rich = {"blocks": [*blocks, *message.rich], "skip_entity_detection": True}
        return "editMessageText" if edit else "sendRichMessage", {"rich_message": rich, "reply_markup": keyboard}
    params: dict[str, Any] = {"link_preview_options": {"is_disabled": True}, "reply_markup": keyboard}
    if form == FORM_PLAIN:
        params["text"] = f"{label}\n{message.plain}" if label else message.plain
    else:
        params["text"] = f"<b>{_escape(label)}</b>\n{message.html}" if label else message.html
        params["parse_mode"] = "HTML"
    if message.document:
        return "sendDocument", {"caption": params["text"], "parse_mode": params.get("parse_mode")}
    return "editMessageText" if edit else "sendMessage", params
