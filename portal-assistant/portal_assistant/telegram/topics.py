"""Topics of the private chat. The database row is the topic, the Telegram thread behind it may change."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from ..storage.db import Database
from .api import TelegramApi, TelegramError

logger = logging.getLogger(__name__)

ASSISTANT, DECISIONS, DIGESTS, CASE = "assistant", "decisions", "digests", "case"
MAIN_TOPICS = {ASSISTANT: "Помощник", DECISIONS: "На решение", DIGESTS: "Сводки"}
DEFAULT_CASE_TITLE = "Новое дело"
_TITLE_LIMIT = 128


class Topics:
    def __init__(self, db: Database, api: TelegramApi, chat_id: int) -> None:
        self._db = db
        self._api = api
        self._chat_id = chat_id
        # After a refusal or flood control ensure_main() waits.
        self._create_after: datetime | None = None

    async def ensure_main(self) -> None:
        """Create the missing main topics. Until then their messages go to the general chat with a label."""
        for kind, title in MAIN_TOPICS.items():
            row = self._db.one("SELECT id, state FROM topics WHERE kind = ?", (kind,))
            if row and row["state"] == "active":
                continue
            thread_id = None
            if self._create_after is None or self._db.now() >= self._create_after:
                try:
                    thread_id = await self._create_thread(title)
                except TelegramError as error:
                    logger.warning("topic %s is not created: %s", kind, error)
                    self._create_after = self._db.now() + timedelta(seconds=error.upkeep_delay)
            if row is None:
                self._insert(kind, title, thread_id)
            elif thread_id is not None:
                self._attach(row["id"], thread_id)

    def id_of(self, kind: str) -> int | None:
        """Topic of a main section; None, the general chat, before the first ensure_main()."""
        row = self._db.one("SELECT id FROM topics WHERE kind = ?", (kind,))
        return row["id"] if row else None

    def kind_of(self, topic_id: int | None) -> str | None:
        row = self._row(topic_id)
        return row["kind"] if row else None

    def title_of(self, topic_id: int | None) -> str | None:
        row = self._row(topic_id)
        return row["title"] if row else None

    def thread_of(self, topic_id: int | None) -> int | None:
        return self.address(topic_id)[1]

    def address(self, topic_id: int | None) -> tuple[str | None, int | None]:
        """(label, message_thread_id): one of them is set for a topic, none for the general chat."""
        row = self._row(topic_id)
        if row is None:
            return None, None
        if row["state"] == "unavailable" or row["thread_id"] is None:
            return row["title"], None
        return None, row["thread_id"]

    def resolve_incoming(self, message: dict[str, Any]) -> int | None:
        """Topic of an incoming message; a topic the owner created becomes a separate case."""
        if not message.get("is_topic_message"):
            return None
        thread_id = message.get("message_thread_id")
        if thread_id is None:
            return None
        created = message.get("forum_topic_created") or (message.get("reply_to_message") or {}).get("forum_topic_created")
        renamed = message.get("forum_topic_edited")
        title = str((renamed or created or {}).get("name") or "")[:_TITLE_LIMIT]
        row = self._db.one("SELECT id, kind, title FROM topics WHERE thread_id = ?", (thread_id,))
        if row is None:
            return self._insert(CASE, title or DEFAULT_CASE_TITLE, thread_id)
        if row["kind"] == CASE and title and title != row["title"] and (renamed or row["title"] == DEFAULT_CASE_TITLE):
            self._db.execute("UPDATE topics SET title = ? WHERE id = ?", (title, row["id"]))
        return row["id"]

    async def recreate(self, topic_id: int | None) -> None:
        """The thread was deleted: open a new one for the same topic.

        Raises TelegramError when Telegram is unreachable, so the caller repeats later. A refusal
        moves the topic to the general chat.
        """
        row = self._row(topic_id)
        if row is None:
            return
        try:
            thread_id = await self._create_thread(row["title"])
        except TelegramError as error:
            if error.outcome == "temporary":
                raise
            logger.warning("topic %s is not created again: %s", topic_id, error)
            self.use_general_chat(topic_id)
        else:
            self._attach(row["id"], thread_id)

    def use_general_chat(self, topic_id: int | None) -> None:
        self._db.execute("UPDATE topics SET state = 'unavailable', thread_id = NULL WHERE id = ?", (topic_id,))

    async def _create_thread(self, title: str) -> int:
        topic = await self._api.call("createForumTopic", chat_id=self._chat_id, name=title)
        return int(topic["message_thread_id"])

    def _attach(self, topic_id: int, thread_id: int) -> None:
        self._db.execute("UPDATE topics SET thread_id = ?, state = 'active' WHERE id = ?", (thread_id, topic_id))

    def _insert(self, kind: str, title: str, thread_id: int | None) -> int:
        return self._db.insert(
            "INSERT INTO topics (kind, title, thread_id, state, created_at) VALUES (?, ?, ?, ?, ?)",
            (kind, title, thread_id, "active" if thread_id else "unavailable", self._db.now_iso()),
        )

    def _row(self, topic_id: int | None):
        if topic_id is None:
            return None
        return self._db.one("SELECT * FROM topics WHERE id = ?", (topic_id,))
