"""Memory as tools of the model. They run inside the service at once, without a card and without the portal."""
from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from ..agent.prompts import remembered, remembered_note
from ..config import TIMEZONE
from ..portal.mcp_client import ToolResult, cut
from ..storage.db import from_iso
from ..storage.stemming import excerpt
from .service import DOCUMENT_LIMIT, DOCUMENTS, JOURNAL, NOTE_LIMIT, SEARCH_LIMIT, Memory, MemoryRefused

EXCERPT_CHARS = 500

_NOTHING = "Nothing is found. All words have to be in one text: try fewer or other words, or another period."
_PERIOD = {
    "since": {"type": "string", "description": "First day, YYYY-MM-DD, Asia/Tashkent"},
    "until": {"type": "string", "description": "Last day, YYYY-MM-DD, Asia/Tashkent"},
}
_QUERY = {"type": "string", "description": "Words to look for, in any form; empty with dates: everything of the period"}


def _tool(name: str, description: str, required: list[str], /, **properties: dict[str, Any]) -> dict[str, Any]:
    schema = {"type": "object", "properties": properties, "required": required, "additionalProperties": False}
    return {"name": name, "description": description, "input_schema": schema}


_OFFERS = [
    _tool(
        "read_memory_doc",
        "Read the last version of a document of your memory, exactly as it is stored.",
        ["name"],
        name={"type": "string", "enum": list(DOCUMENTS)},
    ),
    _tool(
        "edit_memory_doc",
        "Change a document of your memory: replace old_text, which must occur in it exactly once, with new_text. An empty "
        f"old_text adds new_text to the end. A document holds up to {DOCUMENT_LIMIT} characters.",
        ["name", "old_text", "new_text"],
        name={"type": "string", "enum": list(JOURNAL)},
        old_text={"type": "string"},
        new_text={"type": "string"},
    ),
    _tool(
        "save_note",
        f"Save a note with today's date, up to {NOTE_LIMIT} characters. It cannot be changed later. To remember what the "
        "owner said, pass his exact words from his own message as owner_quote: that message is then kept in the note as <owner_words>.",
        ["text"],
        text={"type": "string"},
        owner_quote={"type": "string", "description": "Exact words of the owner, copied from his message"},
    ),
    _tool(
        "search_journal",
        f"Search your notes and past digests, the newest first, at most {SEARCH_LIMIT}. Shows excerpts of up to "
        f"{EXCERPT_CHARS} characters: read_note gives the whole text by its id.",
        ["query"],
        query=_QUERY,
        **_PERIOD,
    ),
    _tool(
        "read_note",
        "Read a note or a past digest as a whole. Do it before you compress a note or rely on one that is cut off.",
        ["id"],
        id={"type": "integer", "description": "The attribute id of the note"},
    ),
    _tool(
        "search_history",
        f"Search the conversation with the owner in all topics, the newest first, at most {SEARCH_LIMIT} messages.",
        ["query"],
        query=_QUERY,
        **_PERIOD,
    ),
]


class MemoryTools:
    offers = _OFFERS

    def __init__(self, memory: Memory) -> None:
        self._memory = memory
        self._zone = ZoneInfo(TIMEZONE)

    def call(self, name: str, arguments: dict[str, Any], *, key: str, turn_id: int) -> ToolResult:
        """`key` is the id of the call: the same call again writes nothing new."""
        try:
            return ToolResult(cut(self._call(name, _checked(name, arguments), key, turn_id)))
        except MemoryRefused as error:
            return ToolResult(str(error), True)

    def _call(self, name: str, values: dict[str, Any], key: str, turn_id: int) -> str:
        match name:
            case "read_memory_doc":
                return self._memory.document(values["name"]) or "The document is empty."
            case "edit_memory_doc":
                row = self._memory.edit_document(values["name"], values["old_text"], values["new_text"], key=key)
                return f"Saved: {row['name']}, version {row['version']}, {len(row['content'])} of {DOCUMENT_LIMIT} characters."
            case "save_note":
                problem = self._memory.save_note(values["text"], values.get("owner_quote", ""), turn_id=turn_id, key=key)
                if problem is None:
                    return "Saved. The message of the owner is kept in the note as <owner_words>, the rest is your own text."
                return f"Saved as your own note (not trusted): {problem}."
            case "read_note":
                return _note(self._memory.note(values["id"]))
            case "search_journal":
                return self._journal(**values)
            case "search_history":
                return self._history(**values)
        raise MemoryRefused("There is no such tool.")

    def _journal(self, query: str, since: str = "", until: str = "") -> str:
        return _listed(
            [
                _note(row, lambda text: excerpt(text, query, EXCERPT_CHARS))
                for row in self._memory.search_notes(query, since, until)
            ]
        )

    def _history(self, query: str, since: str = "", until: str = "") -> str:
        return _listed(
            [
                remembered(
                    excerpt(row["text"], query, EXCERPT_CHARS),
                    author="owner" if row["direction"] == "in" else "assistant",
                    sent_at=self._local(row["created_at"]),
                    topic=row["title"],
                    is_forwarded=bool(row["is_forwarded"]),
                    is_voice=row["kind"] == "voice",
                )
                for row in self._memory.search_messages(query, since, until)
            ]
        )

    def _local(self, moment: str) -> datetime:
        return from_iso(moment).astimezone(self._zone)


def _note(row: sqlite3.Row, shorten: Callable[[str], str] = lambda text: text) -> str:
    words = row["owner_words"]
    return remembered_note(
        shorten(row["text"]),
        note_id=row["id"],
        day=row["note_date"],
        source=row["source"],
        trusted=bool(row["trusted"]),
        owner_words=None if words is None else shorten(words),
    )


def _listed(found: list[str]) -> str:
    if not found:
        return _NOTHING
    lines = found[:SEARCH_LIMIT]
    if len(found) > SEARCH_LIMIT:
        lines.append(f"There is more: only the newest {SEARCH_LIMIT} are shown, narrow the words or the period.")
    return "\n".join(lines)


_TYPES = {"string": str, "integer": int}


def _checked(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    schema = next((offer["input_schema"] for offer in _OFFERS if offer["name"] == tool), None)
    if schema is None:
        raise MemoryRefused("There is no such tool.")
    values = {name: value for name, value in arguments.items() if value is not None}
    types = {name: item["type"] for name, item in schema["properties"].items()}
    # Not isinstance(): True is an int as well.
    wrong = [name for name, value in values.items() if name not in types or type(value) is not _TYPES[types[name]]]
    missing = [name for name in schema["required"] if name not in values]
    if wrong or missing:
        raise MemoryRefused(
            f"The call was not executed: check {', '.join(wrong + missing)}. "
            f"Parameters: {', '.join(f'{name} ({kind})' for name, kind in types.items())}; "
            f"required: {', '.join(schema['required'])}."
        )
    return values
