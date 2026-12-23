"""Epochs: stretches of conversation whose beginning never changes.

Thinking blocks are bound to everything before them (prompt, tools, messages), so an epoch keeps
snapshots and only grows. Anything new - fresh tools, another prompt, older messages - needs a
new epoch, and an epoch may only change between turns: a started turn stays in its own.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ..config import TIMEZONE
from ..memory.service import Memory
from ..portal.tool_registry import Snapshot, ToolRegistry
from ..sandbox import web_search
from ..storage.db import Database, from_iso, to_iso
from ..telegram.topics import CASE, Topics
from .prompts import SYSTEM_PROMPT, remembered

IDLE_LIMIT = timedelta(minutes=60)
TOKEN_LIMIT = 120_000
CONTEXT_PERIOD = timedelta(days=3)
CONTEXT_CHARS = 40_000

CACHE_HOUR = {"type": "ephemeral", "ttl": "1h"}
CACHE_5_MINUTES = {"type": "ephemeral"}


def cache_control(kind: str) -> dict[str, str]:
    """The owner answers after minutes, the evening run never pauses that long."""
    return CACHE_5_MINUTES if kind == "digest" else CACHE_HOUR


class Epochs:
    def __init__(self, db: Database, registry: ToolRegistry, topics: Topics, memory: Memory, model: str) -> None:
        self._db = db
        self._registry = registry
        self._topics = topics
        self._memory = memory
        self._model = model
        self._zone = ZoneInfo(TIMEZONE)

    async def for_turn(self, turn: sqlite3.Row) -> sqlite3.Row:
        """The epoch of a started turn, or the current one for a new turn, opened if needed."""
        if turn["epoch_id"] is not None:
            return self.get(turn["epoch_id"])
        kind, topic_id = self._place(turn)
        current = self._db.one(
            "SELECT * FROM epochs WHERE state = 'open' AND kind = ? AND COALESCE(topic_id, 0) = ?", (kind, topic_id or 0)
        )
        reason = self._outdated(current) if current else None
        snapshot: Snapshot | None = None
        if current and reason is None and current["tools_incomplete"]:
            snapshot = await self._registry.snapshot(with_actions=kind != "digest")
            if not snapshot.missing:
                reason = "tools"
        if current and reason is None:
            return current
        snapshot = snapshot or await self._registry.snapshot(with_actions=kind != "digest")
        with self._db.transaction():
            if current:
                self.close(current["id"], reason or "")
            # Later edits of the memory do not change it: the model has seen them as results of its calls.
            context = [self._memory.context(with_digests=kind == "digest"), self._recent_messages(turn)]
            epoch_id = self._open(kind, topic_id, snapshot, "\n".join(part for part in context if part))
        return self.get(epoch_id)

    def get(self, epoch_id: int) -> sqlite3.Row:
        epoch = self._db.one("SELECT * FROM epochs WHERE id = ?", (epoch_id,))
        assert epoch is not None
        return epoch

    def close(self, epoch_id: int, reason: str) -> None:
        self._db.execute(
            "UPDATE epochs SET state = 'closed', closed_at = ?, close_reason = ? WHERE id = ? AND state = 'open'",
            (self._db.now_iso(), reason, epoch_id),
        )

    def messages(self, epoch: sqlite3.Row) -> list[dict[str, Any]]:
        """The whole history as the model saw it, from the stored JSON.

        Only a search that has not run is left out once a message follows it: the API would refuse the request.
        """
        history: list[dict[str, Any]] = []
        if epoch["context"]:
            history.append({"role": "user", "content": [{"type": "text", "text": epoch["context"]}]})
        rows = self._db.all(
            "SELECT kind, content FROM steps WHERE epoch_id = ? AND kind <> 'discarded' ORDER BY id", (epoch["id"],)
        )
        steps = [(row["kind"], json.loads(row["content"])) for row in rows]
        dropped = web_search.open_calls([block for kind, content in steps if kind == "assistant" for block in content])
        last_message = max((number for number, (kind, _) in enumerate(steps) if kind == "user"), default=0)
        for number, (kind, content) in enumerate(steps):
            if kind == "assistant" and number < last_message and web_search.open_calls(content) & dropped:
                content = [block for block in content if block.get("id") not in dropped]
                if all(block["type"] in ("thinking", "redacted_thinking") for block in content):
                    continue
            history.append({"role": "assistant" if kind == "assistant" else "user", "content": content})
        return history

    def _place(self, turn: sqlite3.Row) -> tuple[str, int | None]:
        if turn["kind"] == "digest":
            return "digest", None
        if self._topics.kind_of(turn["topic_id"]) == CASE:
            return "case", turn["topic_id"]
        return "dialog", None

    def _outdated(self, epoch: sqlite3.Row) -> str | None:
        if epoch["kind"] == "digest":
            return "new digest"
        if self._db.now() - from_iso(epoch["last_used_at"]) > IDLE_LIMIT:
            return "idle"
        if epoch["context_tokens"] > TOKEN_LIMIT:
            return "size"
        if epoch["model"] != self._model or epoch["system_prompt"] != SYSTEM_PROMPT:
            return "release"
        if self._has_open_search(epoch):
            return "search"
        digest = self._db.one(
            "SELECT 1 FROM turns WHERE kind = 'digest' AND state = 'done' AND finished_at > ?", (epoch["opened_at"],)
        )
        return "digest" if digest else None

    def _has_open_search(self, epoch: sqlite3.Row) -> bool:
        """A turn was stopped or paused before its search has run. The API would refuse a new message there;
        the turn itself, if it goes on, does so in its own epoch."""
        steps = self._db.all(
            "SELECT content FROM steps WHERE epoch_id = ? AND kind = 'assistant' AND content LIKE '%web_search%'",
            (epoch["id"],),
        )
        return bool(web_search.open_calls([block for step in steps for block in json.loads(step["content"])]))

    def _open(self, kind: str, topic_id: int | None, snapshot: Snapshot, context: str) -> int:
        now = self._db.now_iso()
        return self._db.insert(
            "INSERT INTO epochs (kind, topic_id, model, system_prompt, tools, tools_incomplete, context, opened_at, "
            "last_used_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                kind,
                topic_id,
                self._model,
                SYSTEM_PROMPT,
                json.dumps(snapshot.tools, ensure_ascii=False),
                int(bool(snapshot.missing)),
                context,
                now,
                now,
            ),
        )

    def _recent_messages(self, turn: sqlite3.Row) -> str:
        """The conversation of the last days before this turn, in all topics: the memory is shared.

        A question the model refused is left out, otherwise the new epoch would be refused as well.
        So is one that still waits for its own turn: a digest may be ahead of it.
        """
        rows = self._db.all(
            "SELECT m.direction, m.kind, m.text, m.is_forwarded, m.created_at, t.title FROM messages m LEFT JOIN topics t ON t.id = m.topic_id "
            "WHERE m.created_at >= ? AND m.text <> '' AND m.is_replaced = 0 "
            "AND ((m.direction = 'in' AND EXISTS (SELECT 1 FROM turns q WHERE q.message_id = m.id AND q.id < ?)) "
            "OR (m.direction = 'out' AND m.turn_id < ?)) "
            "AND NOT EXISTS (SELECT 1 FROM turns r JOIN steps s ON s.turn_id = r.id "
            "WHERE r.message_id = m.id AND s.stop_reason = 'refusal') "
            "ORDER BY m.created_at DESC, m.id DESC",
            (to_iso(self._db.now() - CONTEXT_PERIOD), turn["id"], turn["id"]),
        )
        lines: list[str] = []
        size = 0
        for row in rows:
            line = remembered(
                row["text"],
                author="owner" if row["direction"] == "in" else "assistant",
                sent_at=from_iso(row["created_at"]).astimezone(self._zone),
                topic=row["title"],
                is_forwarded=bool(row["is_forwarded"]),
                is_voice=row["kind"] == "voice",
            )
            size += len(line)
            if size > CONTEXT_CHARS:
                break
            lines.append(line)
        if not lines:
            return ""
        return "<recent_conversation>\n" + "\n".join(reversed(lines)) + "\n</recent_conversation>"
