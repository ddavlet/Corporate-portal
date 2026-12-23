"""Outgoing messages. A message is a database row first, so a restart or a network failure loses nothing.

Rows of one topic go out in order. What happens after a failure:
  temporary  - repeated without limit (429 pauses the whole queue for retry_after);
  ambiguous  - an edit is repeated, it is idempotent; a new message is repeated a few times if
               a duplicate is better than a loss (resend_ambiguous), otherwise it stays ambiguous;
  permanent  - a refused form is replaced with a simpler one, a deleted topic is created again,
               an edit of a missing message becomes a new message; the rest is failed.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from ..sandbox.files import Files
from ..storage.db import Database, from_iso, to_iso
from .api import TelegramApi, TelegramError
from .render import FORM_HTML, FORM_PLAIN, FORM_RICH, Outgoing, note, request_params
from .topics import Topics

logger = logging.getLogger(__name__)

_BACKOFF_SECONDS = (1, 2, 5, 15, 30, 60)
MAX_AMBIGUOUS = 3
MAX_THREAD_ATTEMPTS = 3


class Outbox:
    def __init__(self, db: Database, api: TelegramApi, chat_id: int, topics: Topics, files: Files) -> None:
        self._db = db
        self._api = api
        self._chat_id = chat_id
        self._topics = topics
        self._files = files
        self._wake = asyncio.Event()
        self._paused_until: datetime | None = None

    # -- Writing: call inside the transaction of the event that causes the message --

    def put(
        self,
        key: str,
        message: Outgoing,
        *,
        topic_id: int | None = None,
        edit_key: str | None = None,
        resend_ambiguous: bool = True,
    ) -> None:
        """Queue a message once per `key`. `edit_key`: replace the message sent under that key."""
        self._db.execute(
            "INSERT OR IGNORE INTO outbox (dedupe_key, edit_key, topic_id, payload, form, resend_ambiguous, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                key,
                edit_key,
                topic_id,
                json.dumps(message.to_dict(), ensure_ascii=False),
                FORM_RICH if message.rich else FORM_HTML,
                int(resend_ambiguous),
                self._db.now_iso(),
            ),
        )
        self._wake.set()

    def message_id(self, key: str) -> int | None:
        row = self._db.one("SELECT tg_message_id FROM outbox WHERE dedupe_key = ?", (key,))
        return row["tg_message_id"] if row else None

    # -- Sending --

    def recover(self) -> None:
        """After a restart: rows caught in the middle of a request have an unknown outcome."""
        for row in self._db.all("SELECT * FROM outbox WHERE state = 'sending' ORDER BY id"):
            self._handle_ambiguous(row, "restart during the request")

    async def run(self) -> None:
        self.recover()
        while True:
            self._wake.clear()
            try:
                delay = await self.flush()
            except Exception:
                logger.exception("outbox pass failed")
                delay = 5.0
            try:
                await asyncio.wait_for(self._wake.wait(), delay)
            except TimeoutError:
                pass

    async def flush(self) -> float | None:
        """One pass over the queue. Returns seconds until the next attempt, None if nothing waits."""
        if self._paused_until is not None:
            left = (self._paused_until - self._db.now()).total_seconds()
            if left > 0:
                return left
            self._paused_until = None
        blocked: set[int | None] = set()
        next_delay: float | None = None
        while True:
            row = self._next_row(blocked)
            if row is None:
                return next_delay
            due_in = self._due_in(row)
            if due_in <= 0:
                pause = await self._deliver(row)
                if pause is not None:
                    # Flood control covers the whole bot: do not touch the other topics either.
                    self._paused_until = self._db.now() + timedelta(seconds=pause)
                    return float(pause)
                row = self._db.one("SELECT * FROM outbox WHERE id = ?", (row["id"],)) or row
                if row["state"] != "queued":
                    continue
                due_in = self._due_in(row)
                if due_in <= 0:
                    continue
            blocked.add(row["topic_id"])
            next_delay = due_in if next_delay is None else min(next_delay, due_in)

    def _next_row(self, blocked: set[int | None]) -> sqlite3.Row | None:
        for row in self._db.all("SELECT * FROM outbox WHERE state = 'queued' ORDER BY id"):
            if row["topic_id"] not in blocked:
                return row
        return None

    def _due_in(self, row: sqlite3.Row) -> float:
        if row["next_attempt_at"] is None:
            return 0.0
        return (from_iso(row["next_attempt_at"]) - self._db.now()).total_seconds()

    async def _deliver(self, row: sqlite3.Row) -> int | None:
        """One attempt. Returns a pause in seconds when Telegram asked to slow down."""
        message = Outgoing.from_dict(json.loads(row["payload"]))
        target = self.message_id(row["edit_key"]) if row["edit_key"] else None
        self._db.execute("UPDATE outbox SET state = 'sending', attempts = attempts + 1 WHERE id = ?", (row["id"],))
        try:
            if target is not None:
                method, params = request_params(message, row["form"], edit=True)
                await self._api.call(method, chat_id=self._chat_id, message_id=target, **params)
                self._finish(row, "sent", tg_message_id=target)
            else:
                label, thread_id = self._topics.address(row["topic_id"])
                method, params = request_params(message, row["form"], label=label)
                address = {"chat_id": self._chat_id, "message_thread_id": thread_id}
                if message.document:
                    content = self._files.read(message.document["stored_as"])
                    result = await self._api.send_document(message.document["name"], content, **address, **params)
                else:
                    result = await self._api.call(method, **address, **params)
                self._finish(row, "sent", tg_message_id=(result or {}).get("message_id"))
        except TelegramError as error:
            return await self._handle_error(row, error, editing=target is not None)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # A bug in one message must not stop the queue.
            logger.exception("outbox row %s cannot be sent", row["id"])
            self._finish(row, "failed", error=type(error).__name__)
        return None

    async def _handle_error(self, row: sqlite3.Row, error: TelegramError, *, editing: bool) -> int | None:
        if error.outcome == "temporary":
            self._retry(row, error, delay=error.retry_after)
            return error.retry_after
        if error.outcome == "ambiguous":
            if editing:
                self._retry(row, error)
            else:
                self._handle_ambiguous(row, error.description)
            return None
        if error.not_modified:
            # The previous attempt did reach Telegram.
            self._finish(row, "sent", tg_message_id=self.message_id(row["edit_key"]))
        elif editing and error.message_not_found:
            self._requeue(row, "edit_key = NULL")
        elif error.thread_not_found and row["attempts"] >= MAX_THREAD_ATTEMPTS:
            self._topics.use_general_chat(row["topic_id"])
            self._requeue(row)
        elif error.thread_not_found:
            try:
                await self._topics.recreate(row["topic_id"])
            except TelegramError as failure:
                self._retry(row, failure, delay=failure.retry_after)
            else:
                self._requeue(row)
        elif error.code == 400 and row["form"] < FORM_PLAIN:
            logger.warning("outbox row %s: form %s refused: %s", row["id"], row["form"], error.description)
            self._requeue(row, "form = form + 1")
        elif error.code in (401, 404):
            # The token is wrong or revoked: keep the text until the owner fixes it.
            logger.error("Telegram does not accept the bot token: %s", error.description)
            self._retry(row, error, delay=_BACKOFF_SECONDS[-1])
        else:
            logger.error("outbox row %s failed: %s", row["id"], error.description)
            self._finish(row, "failed", error=error.description)
        return None

    def _handle_ambiguous(self, row: sqlite3.Row, reason: str) -> None:
        count = row["ambiguous_count"] + 1
        self._db.execute("UPDATE outbox SET ambiguous_count = ? WHERE id = ?", (count, row["id"]))
        editing = bool(row["edit_key"]) and self.message_id(row["edit_key"]) is not None
        if editing or (row["resend_ambiguous"] and count < MAX_AMBIGUOUS):
            self._retry(row, reason)
        else:
            logger.warning("outbox row %s: outcome unknown: %s", row["id"], reason)
            self._finish(row, "ambiguous", error=reason)

    def _requeue(self, row: sqlite3.Row, change: str = "form = form") -> None:
        self._db.execute(f"UPDATE outbox SET state = 'queued', next_attempt_at = NULL, {change} WHERE id = ?", (row["id"],))

    def _retry(self, row: sqlite3.Row, error: Any, *, delay: int | None = None) -> None:
        seconds = delay or _BACKOFF_SECONDS[min(row["attempts"], len(_BACKOFF_SECONDS) - 1)]
        self._db.execute(
            "UPDATE outbox SET state = 'queued', next_attempt_at = ?, error = ? WHERE id = ?",
            (to_iso(self._db.now() + timedelta(seconds=seconds)), str(error), row["id"]),
        )

    def _finish(
        self, row: sqlite3.Row, state: str, *, tg_message_id: int | None = None, error: str | None = None
    ) -> None:
        self._db.execute(
            "UPDATE outbox SET state = ?, tg_message_id = ?, error = ?, finished_at = ? WHERE id = ?",
            (state, tg_message_id, error, self._db.now_iso(), row["id"]),
        )
        file = json.loads(row["payload"]).get("document")
        if file and state == "failed":
            # The model has already said that the file is on its way.
            text = f"Файл «{file['name']}» не отправился. Попросите прислать его ещё раз."
            self.put(f"{row['dedupe_key']}:failed", note(text), topic_id=row["topic_id"])
