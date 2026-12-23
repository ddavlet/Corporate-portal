"""The look of a digest: is the text of the model in the agreed form, and the message made of it."""
from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date

from ..telegram.render import CHUNK_LIMIT, Block, Details, Outgoing, Paragraph, clip, compose, parse_blocks, render_answer, size_of

LIGHTS = "🔴🟡🟢⚪"
MAX_LINES = 25
MAX_ITEMS = 3

_ITEMS_ALLOWED = "🔴🟡"
_LAST_LINE = "копаю дальше"
_BULLET_RE = re.compile(r"^\s*(?:[-–—*•●▪◦‣·]|\d+[.)])\s+")
_MARKUP = " \t*_#`>-–—•●▪◦‣·"

_DETAILS = "Подробнее"
_ASK_FOR_THE_REST = "Здесь не всё, об остальном спросите."
# Less than that is not worth a block of its own.
_MIN_DETAILS = 200

_MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)  # fmt: skip


def day_title(day: date) -> str:
    return f"{day.day} {_MONTHS[day.month - 1]}"


def problems_of(text: str) -> list[str]:
    """What is wrong with a digest, in the words for the model. Bullets, bold and headings are free."""
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return ["the digest is empty"]
    problems = []
    if _light_of(lines[0]):
        problems.append("the first line must be the overall state in one sentence, without a traffic light")
    sections: list[tuple[str, int]] = []
    unmarked = False
    for line in lines[1:] if not _light_of(lines[0]) else lines:
        if line.strip(_MARKUP).casefold().startswith(_LAST_LINE):
            continue
        if light := _light_of(line):
            sections.append((light, 0))
        elif _BULLET_RE.match(line) and sections:
            sections[-1] = (sections[-1][0], sections[-1][1] + 1)
        elif sections and not line[0].isspace():
            unmarked = True
    if not sections:
        problems.append("there are no sections with a traffic light")
    if unmarked:
        problems.append("every section line must begin with a traffic light, and every item with a bullet")
    order = [LIGHTS.index(light) for light, _ in sections]
    if order != sorted(order):
        problems.append("the order of sections must be 🔴, 🟡, 🟢, ⚪")
    if any(count and light not in _ITEMS_ALLOWED for light, count in sections):
        problems.append("sections with 🟢 or ⚪ must have no items")
    if any(count > MAX_ITEMS for _, count in sections):
        problems.append(f"a section must have at most {MAX_ITEMS} items")
    if len(lines) > MAX_LINES:
        problems.append(f"there are {len(lines)} lines, the limit is {MAX_LINES}")
    return problems


def _light_of(line: str) -> str:
    start = line.strip(_MARKUP)[:1]
    return start if start and start in LIGHTS else ""


def render_digest(text: str, notes: Sequence[str]) -> list[Outgoing]:
    """The digest with the notes of its run in an expandable block, as far as they fit into the message."""
    blocks: list[Block] = parse_blocks(text)
    details = "\n\n".join(notes)
    room = CHUNK_LIMIT - size_of([*blocks, Details(_DETAILS, (Paragraph(_ASK_FOR_THE_REST),))]) - 2
    if not details or room < _MIN_DETAILS:
        return render_answer(text)
    shown = clip(details, room)
    parts = [Paragraph(shown)] if shown == details else [Paragraph(shown), Paragraph(_ASK_FOR_THE_REST)]
    return [compose([*blocks, Details(_DETAILS, tuple(parts))])]
