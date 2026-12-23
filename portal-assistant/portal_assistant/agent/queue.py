"""Turns: one at a time, in the order the messages came, whatever topic they are from.

A turn, its answer and the Telegram message with it are written in one transaction, so after a
restart the owner gets every answer exactly once.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3

from ..storage.db import Database
from ..storage.stemming import stem_text
from ..telegram.api import TelegramApi, TelegramError
from ..telegram.outbox import Outbox
from ..telegram.render import Button, Outgoing, draft_text, note, render_answer
from ..telegram.topics import ASSISTANT, Topics
from .budget import DIALOG_WARNING, Budget, dollars
from .loop import AgentLoop, Outcome

logger = logging.getLogger(__name__)

# An interrupted turn first: its last answer may still wait for tool results, and nothing may come between.
_NEXT_TURN = "WHERE state IN ('running', 'queued') ORDER BY state = 'running' DESC, id LIMIT 1"

_FAILURES = {
    "key": "Модель не приняла ключ доступа. Проверьте PORTAL_ASSISTANT_ANTHROPIC_API_KEY на сервере и отправьте вопрос ещё раз.",
    "rejected": "Модель отклонила запрос. Отправьте вопрос ещё раз, я начну разговор заново.",
    "empty": "Модель не дала ответа. Спросите ещё раз, лучше другими словами.",
    "internal": "Внутренняя ошибка, ответа не будет. Отправьте вопрос ещё раз.",
}


def stop_button(turn_id: int) -> Button:
    return Button("Стоп", data=f"stop:{turn_id}")


class Draft:
    """The answer while it is being written: a Telegram draft, a preview that keeps nothing.

    The answer itself always arrives through the outbox. Any failure here only hides the preview.
    """

    _SECONDS = 1.0

    def __init__(self, api: TelegramApi, chat_id: int, thread_id: int | None, draft_id: int) -> None:
        self._api = api
        self._address = {"chat_id": chat_id, "message_thread_id": thread_id, "draft_id": draft_id}
        self._text = self._shown = ""
        self._task: asyncio.Task[None] | None = None
        self._refused = False

    def update(self, text: str) -> None:
        self._text = text
        if not self._refused and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._show())

    async def _show(self) -> None:
        while self._text != self._shown:
            text = self._text
            try:
                await self._api.call("sendMessageDraft", **self._address, text=draft_text(text), can_stop=True)
            except TelegramError as error:
                logger.info("draft is not shown: %s", error)
                self._refused = True
                return
            self._shown = text
            await asyncio.sleep(self._SECONDS)

    async def close(self) -> None:
        """The answer replaces the placeholder above, so the draft shrinks to a line until it expires."""
        if self._task is None:
            return
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        if self._shown and not self._refused:
            try:
                await self._api.call("sendMessageDraft", **self._address, text="Ответ выше")
            except TelegramError as error:
                logger.info("draft is not closed: %s", error)


class TurnQueue:
    def __init__(
        self, db: Database, loop: AgentLoop, outbox: Outbox, topics: Topics, budget: Budget, api: TelegramApi, chat_id: int
    ) -> None:
        self._db = db
        self._loop = loop
        self._outbox = outbox
        self._topics = topics
        self._budget = budget
        self._api = api
        self._chat_id = chat_id
        self._wake = asyncio.Event()
        self._task: asyncio.Task[Outcome] | None = None
        self._running_id: int | None = None

    # -- Called by the dispatcher inside its transaction --

    def add(self, message_id: int, topic_id: int | None) -> int:
        turn_id = self._db.insert(
            "INSERT INTO turns (message_id, topic_id, created_at) VALUES (?, ?, ?)", (message_id, topic_id, self._db.now_iso())
        )
        self._wake.set()
        return turn_id

    def request_stop(self, turn_id: int | None = None) -> bool:
        """Stop the given turn or the current one. Call apply_stop() after the commit."""
        if turn_id is None:
            row = self._db.one(f"SELECT id FROM turns {_NEXT_TURN}")
            turn_id = row["id"] if row else None
        changed = self._db.execute(
            "UPDATE turns SET stop_requested = 1, state = CASE state WHEN 'paused' THEN 'queued' ELSE state END "
            "WHERE id = ? AND state IN ('queued', 'running', 'paused')",
            (turn_id,),
        ).rowcount
        self._wake.set()
        return changed == 1

    def apply_stop(self) -> None:
        if self._task and self._running_id is not None and self._stop_requested(self._running_id):
            self._task.cancel()

    def resume(self, turn_id: int) -> bool:
        return self._resume("id = ?", (turn_id,)) == 1

    def resume_after_budget(self) -> int:
        return self._resume("pause_reason = 'budget'", ())

    def _resume(self, condition: str, params: tuple[int, ...]) -> int:
        changed = self._db.execute(
            "UPDATE turns SET state = 'queued', pause_reason = NULL, attempt = attempt + 1 "
            f"WHERE state = 'paused' AND {condition}",
            params,
        ).rowcount
        self._wake.set()
        return changed

    # -- Worker --

    async def run(self) -> None:
        while True:
            self._wake.clear()
            if not await self.run_next():
                await self._wake.wait()

    async def run_next(self) -> bool:
        """Process one turn: the one interrupted by a restart, otherwise the oldest waiting."""
        turn = self._db.one(f"SELECT * FROM turns {_NEXT_TURN}")
        if turn is None:
            return False
        if turn["stop_requested"]:
            self._finish_stopped(turn)
            return True
        self._start(turn)
        draft = Draft(self._api, self._chat_id, self._topics.thread_of(turn["topic_id"]), turn["id"])
        self._running_id = turn["id"]
        self._task = asyncio.create_task(self._loop.run(turn["id"], draft.update))
        try:
            outcome = await self._task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if (current and current.cancelling()) or not self._stop_requested(turn["id"]):
                # The service is stopping: the turn stays running and continues after the restart.
                raise
            self._finish_stopped(turn)
        except Exception:
            logger.exception("turn %s failed", turn["id"])
            self._loop.close_open_calls(turn["id"])
            self._finish(turn, Outcome("failed", reason="internal"))
        else:
            self._finish(turn, outcome)
        finally:
            self._task = None
            self._running_id = None
        await draft.close()
        return True

    def _stop_requested(self, turn_id: int) -> bool:
        row = self._db.one("SELECT stop_requested FROM turns WHERE id = ?", (turn_id,))
        return bool(row and row["stop_requested"])

    # -- Messages of a turn: a placeholder, then its edits --

    @staticmethod
    def _key(turn: sqlite3.Row, attempt: int | None = None) -> str:
        return f"turn:{turn['id']}:{attempt or turn['attempt']}"

    def _start(self, turn: sqlite3.Row) -> None:
        with self._db.transaction():
            self._db.execute(
                "UPDATE turns SET state = 'running', started_at = COALESCE(started_at, ?) WHERE id = ?",
                (self._db.now_iso(), turn["id"]),
            )
            self._outbox.put(
                self._key(turn),
                note("Смотрю…", [[stop_button(turn["id"])]]),
                topic_id=turn["topic_id"],
                # A resumed turn goes on in the message that announced the pause.
                edit_key=self._key(turn, turn["attempt"] - 1) if turn["attempt"] > 1 else None,
                # If it is unknown whether the placeholder arrived, the answer comes as a new message.
                resend_ambiguous=False,
            )

    def _finish(self, turn: sqlite3.Row, outcome: Outcome) -> None:
        with self._db.transaction():
            if outcome.kind == "paused":
                self._db.execute(
                    "UPDATE turns SET state = 'paused', pause_reason = ? WHERE id = ?", (outcome.reason, turn["id"])
                )
                self._reply(turn, [self._pause_message(turn, outcome.reason)])
                return
            if outcome.kind == "answer":
                self._save_message(turn, outcome.text)
                self._close(turn, "done")
                self._reply(turn, render_answer(outcome.text))
            elif outcome.kind == "refused":
                self._close(turn, "done")
                self._reply(turn, [note("Модель отказалась отвечать на этот вопрос. Попробуйте спросить иначе.")])
            else:
                self._close(turn, "failed")
                self._reply(turn, [note(_FAILURES.get(outcome.reason, _FAILURES["internal"]))])
            self._warn_about_spending()

    def _finish_stopped(self, turn: sqlite3.Row) -> None:
        key = self._key(turn)
        if turn["attempt"] > 1 and self._db.one("SELECT 1 FROM outbox WHERE dedupe_key = ?", (key,)) is None:
            # Resumed but not started yet: the message on the screen is that of the pause.
            key = self._key(turn, turn["attempt"] - 1)
        with self._db.transaction():
            self._loop.close_open_calls(turn["id"])
            self._close(turn, "stopped")
            # Its own key: a paused turn has already used the key of the reply.
            self._outbox.put(
                f"{self._key(turn)}:stopped", note("Остановлено."), topic_id=turn["topic_id"], edit_key=key
            )

    def _close(self, turn: sqlite3.Row, state: str) -> None:
        self._db.execute(
            "UPDATE turns SET state = ?, finished_at = ? WHERE id = ?", (state, self._db.now_iso(), turn["id"])
        )

    def _reply(self, turn: sqlite3.Row, messages: list[Outgoing]) -> None:
        for number, message in enumerate(messages):
            self._outbox.put(
                f"{self._key(turn)}:reply:{number}",
                message,
                topic_id=turn["topic_id"],
                edit_key=self._key(turn) if number == 0 else None,
            )

    def _save_message(self, turn: sqlite3.Row, text: str) -> None:
        self._db.execute(
            "INSERT OR IGNORE INTO messages (direction, topic_id, turn_id, text, text_stem, created_at) "
            "VALUES ('out', ?, ?, ?, ?, ?)",
            (turn["topic_id"], turn["id"], text, stem_text(text), self._db.now_iso()),
        )

    def _pause_message(self, turn: sqlite3.Row, reason: str) -> Outgoing:
        if reason == "budget":
            spending = self._budget.spending()
            return note(
                f"Дневной лимит на разговор исчерпан: потрачено {dollars(spending.total)} из "
                f"{dollars(spending.limit + spending.extra)} $, остаток отложен на сводку. Вопрос сохранён.",
                [[Button("Добавить 3 $ на сегодня", data=f"raise:{spending.day}:{spending.raises}", style="primary")]],
            )
        text = (
            "Проверка получилась длинной, и я остановился на середине. Продолжить?"
            if reason == "steps"
            else "Модель не отвечает уже 10 минут. Вопрос сохранён, продолжу с того же места."
        )
        return note(text, [[Button("Продолжить", data=f"go:{turn['id']}", style="primary"), stop_button(turn["id"])]])

    def _warn_about_spending(self) -> None:
        spending = self._budget.spending()
        if spending.dialog >= DIALOG_WARNING:
            self._outbox.put(
                f"budget-warning:{spending.day}",
                note(
                    f"Разговор сегодня стоил {dollars(spending.dialog)} $. "
                    f"До остановки осталось {dollars(max(spending.dialog_left, 0))} $."
                ),
                topic_id=self._topics.id_of(ASSISTANT),
            )
