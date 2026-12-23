"""Look of the bot, set by the service itself, and the pinned counter of decisions."""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import timedelta

from ..storage.db import Database, from_iso, to_iso
from .api import TelegramApi, TelegramError
from .commands import MENU
from .outbox import Outbox
from .render import note
from .topics import DECISIONS, Topics

logger = logging.getLogger(__name__)

NAME = "Помощник по порталу"
SHORT_DESCRIPTION = "Личный помощник по финансам компаний"
DESCRIPTION = "Отвечает по данным портала, готовит действия и присылает вечернюю сводку. Работает только с владельцем"

_PROFILE_KEY = "profile"
_COUNTER_KEY = "counter_row"
_COUNTER_VALUE = "counter_value"
_PINNED_KEY = "counter_pinned"


async def apply_profile(db: Database, api: TelegramApi, owner_id: int) -> None:
    """Name, texts, topics and the command menu. Telegram limits these calls, so each one is made only
    after a change of its parameters, and a failed one not before its delay is over."""
    calls = [
        # Long polling does not work while a webhook is set.
        ("deleteWebhook", {}),
        ("setMySettings", {"has_topics_enabled": True, "allows_users_to_create_topics": True, "can_join_groups": False}),
        ("setMyName", {"name": NAME}),
        ("setMyShortDescription", {"short_description": SHORT_DESCRIPTION}),
        ("setMyDescription", {"description": DESCRIPTION}),
        (
            "setMyCommands",
            {
                "commands": [{"command": name, "description": text} for name, text in MENU.items()],
                "scope": {"type": "chat", "chat_id": owner_id},
            },
        ),
    ]
    # Method -> digest of its parameters and the bot, and the time of the next attempt, null after a success.
    saved = json.loads(db.get_setting(_PROFILE_KEY) or "{}")
    for method, params in calls:
        digest = hashlib.sha256(json.dumps([api.bot_id, params], ensure_ascii=False).encode()).hexdigest()
        previous = saved.get(method)
        if previous and previous["digest"] == digest:
            if previous["retry_at"] is None or db.now() < from_iso(previous["retry_at"]):
                continue
        retry_at = None
        try:
            await api.call(method, **params)
        except TelegramError as error:
            logger.warning("%s failed: %s", method, error)
            retry_at = to_iso(db.now() + timedelta(seconds=error.upkeep_delay))
        saved[method] = {"digest": digest, "retry_at": retry_at}
        db.set_setting(_PROFILE_KEY, json.dumps(saved))


def pending_decisions(db: Database) -> int:
    row = db.one(
        "SELECT (SELECT count(*) FROM decision_items WHERE closed_at IS NULL) "
        "+ (SELECT count(*) FROM cards WHERE closed_at IS NULL AND action_id IS NOT NULL) AS n"
    )
    return row["n"] if row else 0


class DecisionCounter:
    """One pinned message with the number of open decisions."""

    def __init__(self, db: Database, api: TelegramApi, outbox: Outbox, topics: Topics, chat_id: int) -> None:
        self._db = db
        self._api = api
        self._outbox = outbox
        self._topics = topics
        self._chat_id = chat_id

    async def refresh(self) -> None:
        count = str(pending_decisions(self._db))
        previous = self._db.get_setting(_COUNTER_KEY)
        if self._db.get_setting(_COUNTER_VALUE) != count:
            key = f"counter:{self._db.now_iso()}"
            with self._db.transaction():
                self._outbox.put(
                    key, note(f"На решение: {count}"), topic_id=self._topics.id_of(DECISIONS), edit_key=previous
                )
                self._db.set_setting(_COUNTER_KEY, key)
                self._db.set_setting(_COUNTER_VALUE, count)
            return
        # The row is sent by now, or the next call will find it sent.
        message_id = self._outbox.message_id(previous) if previous else None
        if message_id is None or self._db.get_setting(_PINNED_KEY) == str(message_id):
            return
        try:
            await self._api.call(
                "pinChatMessage", chat_id=self._chat_id, message_id=message_id, disable_notification=True
            )
        except TelegramError as error:
            logger.warning("the counter is not pinned: %s", error)
            if error.outcome == "temporary":
                return
        self._db.set_setting(_PINNED_KEY, str(message_id))
