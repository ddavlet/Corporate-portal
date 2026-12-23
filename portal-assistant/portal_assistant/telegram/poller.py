"""Long polling. An update and the new offset are saved in one transaction before any handling.

Telegram drops an update once a larger offset is requested, so the offset may only move together
with the saved update. Updates of anyone but the owner move the offset and leave no trace.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..log_redaction import strip_secrets
from ..storage.db import Database
from .api import TelegramApi, TelegramError

logger = logging.getLogger(__name__)

OFFSET_KEY = "telegram_offset"
_RETRY_SECONDS = (1, 3, 10, 30)
_CALLBACK_RE = re.compile(r"https?://(?:127\.0\.0\.1|localhost)(?::\d+)?/[^\s<>\"']*", re.IGNORECASE)


class LoginReturns:
    """Return addresses of the portal login, in memory only: the code never reaches the database.

    After a restart the code is gone and the owner is asked to log in again.
    """

    def __init__(self) -> None:
        self._urls: dict[int, str] = {}

    def put(self, update_id: int, url: str) -> None:
        self._urls[update_id] = url

    def take(self, update_id: int) -> str | None:
        return self._urls.pop(update_id, None)


def find_login_return(text: str) -> str | None:
    """The loopback address with an OAuth answer, if the text has one."""
    for match in _CALLBACK_RE.finditer(text):
        try:
            query = parse_qs(urlsplit(match.group(0)).query)
        except ValueError:
            continue
        if "code" in query or "error" in query:
            return match.group(0)
    return None


def is_from_owner(update: dict[str, Any], owner_id: int) -> bool:
    """A private chat with the owner and nobody else. The id of a private chat equals the user id."""
    message = update.get("message")
    if message is not None:
        return _is_owner_chat(message.get("chat"), owner_id) and _is_owner(message.get("from"), owner_id)
    query = update.get("callback_query")
    if query is not None:
        chat = (query.get("message") or {}).get("chat")
        return _is_owner_chat(chat, owner_id) and _is_owner(query.get("from"), owner_id)
    stopped = update.get("stopped_message_generation")
    if stopped is not None:
        # Has no sender: only the owner can press a button in his private chat.
        return _is_owner_chat(stopped.get("chat"), owner_id)
    return False


def _is_owner_chat(chat: Any, owner_id: int) -> bool:
    return isinstance(chat, dict) and chat.get("type") == "private" and chat.get("id") == owner_id


def _is_owner(user: Any, owner_id: int) -> bool:
    return isinstance(user, dict) and user.get("id") == owner_id


def _clean(value: Any) -> Any:
    """Every string of the update: the address is repeated in entities and link previews."""
    if isinstance(value, str):
        return strip_secrets(value)
    if isinstance(value, list):
        return [_clean(item) for item in value]
    if isinstance(value, dict):
        return {key: _clean(item) for key, item in value.items()}
    return value


class Poller:
    def __init__(
        self,
        db: Database,
        api: TelegramApi,
        owner_id: int,
        login_returns: LoginReturns,
        *,
        on_updates: Callable[[], None],
        on_contact: Callable[[], None] = lambda: None,
    ) -> None:
        self._db = db
        self._api = api
        self._owner_id = owner_id
        self._login_returns = login_returns
        self._on_updates = on_updates
        self._on_contact = on_contact

    def store(self, updates: list[dict[str, Any]]) -> int:
        """Save the owner's updates and the offset. Returns the number of new rows."""
        if not updates:
            return 0
        stored = 0
        with self._db.transaction():
            for update in updates:
                if not is_from_owner(update, self._owner_id):
                    continue
                stored += self._db.execute(
                    "INSERT OR IGNORE INTO updates (update_id, payload, received_at) VALUES (?, ?, ?)",
                    (update["update_id"], json.dumps(_clean(update), ensure_ascii=False), self._db.now_iso()),
                ).rowcount
                login_return = find_login_return((update.get("message") or {}).get("text") or "")
                if login_return:
                    self._login_returns.put(update["update_id"], login_return)
            offset = max(update["update_id"] for update in updates) + 1
            self._db.set_setting(OFFSET_KEY, str(offset))
        return stored

    async def poll_once(self) -> int:
        offset = self._db.get_setting(OFFSET_KEY)
        stored = self.store(await self._api.get_updates(int(offset) if offset else None))
        if stored:
            self._on_updates()
        return stored

    async def run(self) -> None:
        """Polling without end. `on_contact` tells that it works: also during an outage of the network
        or of Telegram, but not when Telegram refuses the calls, as with a wrong token."""
        failures = 0
        # The first long poll may last its whole time, this one answers at once.
        step: Callable[[], Awaitable[Any]] = lambda: self._api.call("getMe")
        while True:
            try:
                await step()
                self._on_contact()
                step = self.poll_once
                failures = 0
                continue
            except TelegramError as error:
                if error.outcome != "permanent":
                    self._on_contact()
                delay = error.retry_after or _RETRY_SECONDS[min(failures, len(_RETRY_SECONDS) - 1)]
                logger.warning("getUpdates failed, retry in %ss: %s", delay, error)
            except Exception:
                # The offset has not moved: the same updates come again.
                delay = _RETRY_SECONDS[min(failures, len(_RETRY_SECONDS) - 1)]
                logger.exception("updates were not saved, retry in %ss", delay)
            failures += 1
            await asyncio.sleep(delay)
