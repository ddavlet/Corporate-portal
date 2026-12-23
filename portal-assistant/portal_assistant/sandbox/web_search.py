"""Web search: a tool Anthropic runs. The service offers it, keeps a journal of the queries and remembers
the addresses that were found.

The blocks of a search are a part of the answer of the model and go back to it unchanged, see agent/loop.py.
A query is known only after it was sent: the journal shows whether data of the portal got into one.
"""
from __future__ import annotations

import json
from collections.abc import Collection, Iterable, Mapping
from typing import Any

from ..storage.db import Database
from .url_policy import SEARCH, UrlPolicy

NAME = "web_search"
MAX_USES = 5
OFFER: dict[str, Any] = {
    "type": "web_search_20260318",
    "name": NAME,
    # Per turn. The API counts through all requests that bring it only results, see SearchJournal.limit().
    "max_uses": MAX_USES,
    # Without it the search runs from a code execution container.
    "allowed_callers": ["direct"],
}

_SOURCES = 5

Block = Mapping[str, Any]


def _asked(blocks: Iterable[Block]) -> list[Block]:
    return [block for block in blocks if block["type"] == "server_tool_use" and block["name"] == NAME]


def _results(blocks: Iterable[Block]) -> list[Block]:
    return [block for block in blocks if block["type"] == "web_search_tool_result"]


def count(blocks: Iterable[Block]) -> int:
    """Searches that were begun."""
    return len(_asked(blocks))


def is_used(blocks: Collection[Block]) -> bool:
    return bool(_asked(blocks) or _results(blocks))


def open_calls(blocks: Collection[Block]) -> set[str]:
    """Searches without a result: the API runs them in the next request and accepts nothing else before."""
    return {block["id"] for block in _asked(blocks)} - {block["tool_use_id"] for block in _results(blocks)}


def sources_of(blocks: Iterable[Block]) -> list[str]:
    """Addresses the text refers to."""
    cited = [
        citation["url"]
        for block in blocks
        if block["type"] == "text"
        for citation in block.get("citations") or []
        if citation["type"] == "web_search_result_location"
    ]
    return list(dict.fromkeys(cited))[:_SOURCES]


class SearchJournal:
    def __init__(self, db: Database, urls: UrlPolicy) -> None:
        self._db = db
        self._urls = urls

    def limit(self, tools: list[dict[str, Any]], turn_id: int) -> list[dict[str, Any]]:
        """The offered tools with what is left of MAX_USES for this turn.

        The API counts the earlier searches of a turn itself, but begins anew after a text of ours, and does
        not know about an answer that broke off. Only those are taken off here. Otherwise the offer stays as
        it is: with another one the API would write the whole conversation into the cache again.
        """
        row = self._db.one("SELECT count(*) AS n FROM web_searches WHERE turn_id = ?", (turn_id,))
        made = row["n"] if row else 0
        if not made:
            return tools
        steps = self._db.all(
            "SELECT content FROM steps WHERE turn_id = ? AND kind = 'assistant' "
            "AND seq > (SELECT MAX(seq) FROM steps WHERE turn_id = ? AND kind = 'user')",
            (turn_id, turn_id),
        )
        counted = sum(count(json.loads(step["content"])) for step in steps)
        if made <= counted:
            return tools
        left = MAX_USES - (made - counted)
        if left <= 0 and not counted:
            return [tool for tool in tools if tool["name"] != NAME]
        # The tool stays while the API may have a search to finish.
        return [{**tool, "max_uses": max(left, 1)} if tool["name"] == NAME else tool for tool in tools]

    def record(self, turn_id: int, blocks: Collection[Block]) -> None:
        """Call in the transaction that saves the answer. A result may come in a later answer than its query."""
        for block in _asked(blocks):
            self._db.execute(
                "INSERT OR IGNORE INTO web_searches (turn_id, call_id, query, created_at) VALUES (?, ?, ?, ?)",
                (turn_id, block["id"], str(block["input"].get("query") or ""), self._db.now_iso()),
            )
        for block in _results(blocks):
            found = block["content"]
            is_error = not isinstance(found, list)
            self._db.execute(
                "UPDATE web_searches SET found = ?, error = ? WHERE call_id = ?",
                (None if is_error else len(found), found["error_code"] if is_error else None, block["tool_use_id"]),
            )
            if not is_error:
                self._urls.remember((item["url"] for item in found), SEARCH)
