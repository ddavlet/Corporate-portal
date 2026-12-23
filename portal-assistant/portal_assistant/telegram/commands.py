"""Dispatcher of saved updates: commands and buttons are handled here without the model, the rest is a turn.

An update is handled in one transaction together with everything it causes in the database.
Network calls come after the commit.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Callable, Coroutine
from typing import Any
from zoneinfo import ZoneInfo

from ..actions.callbacks import CardButtons
from ..actions.cards import CALLBACK
from ..actions.catalog import title_of
from ..agent.budget import Budget, dollars
from ..agent.queue import DIGEST_NOW, TurnQueue
from ..config import TIMEZONE
from ..digest.scheduler import HOURS, DigestSettings
from ..portal.oauth import LoginError, PortalAuth
from ..storage.db import Database
from ..storage.stemming import stem_text
from ..voice.service import CALLBACK as VOICE_CALLBACK
from ..voice.service import VOICE, Voice
from .api import TelegramApi, TelegramError
from .outbox import Outbox
from .poller import LoginReturns, find_login_return
from .render import Button, Outgoing, note
from .topics import DIGESTS, Topics

logger = logging.getLogger(__name__)

MENU = {
    "news": "Что нового",
    "decisions": "На решение",
    "digest": "Сводка сейчас",
    "settings": "Настройки",
    "stop": "Стоп",
    "login": "Войти в портал",
}

LOGIN_BUTTON = Button("Войти заново", data="login")
_QUOTE_CHARS = 1000
_LIST_LIMIT = 10
# Messages Telegram creates itself: nothing to answer.
_SERVICE_FIELDS = (
    "forum_topic_created",
    "forum_topic_edited",
    "forum_topic_closed",
    "forum_topic_reopened",
    "pinned_message",
    "message_auto_delete_timer_changed",
)

After = Callable[[], None]


def _days(count: int) -> str:
    if count % 10 == 1 and count % 100 != 11:
        return f"{count} день"
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return f"{count} дня"
    return f"{count} дней"


def _action_title(company: str, tool: str) -> str:
    """A web page belongs to no company."""
    return f"{company}: {title_of(tool)}" if company else title_of(tool)


def _replied_id(message: dict[str, Any]) -> int | None:
    return (message.get("reply_to_message") or {}).get("message_id")


class Dispatcher:
    def __init__(
        self,
        db: Database,
        api: TelegramApi,
        chat_id: int,
        *,
        outbox: Outbox,
        topics: Topics,
        queue: TurnQueue,
        budget: Budget,
        auth: PortalAuth,
        login_returns: LoginReturns,
        cards: CardButtons,
        digest_settings: DigestSettings,
        voice: Voice,
    ) -> None:
        self._db = db
        self._api = api
        self._chat_id = chat_id
        self._outbox = outbox
        self._topics = topics
        self._queue = queue
        self._budget = budget
        self._auth = auth
        self._login_returns = login_returns
        self._cards = cards
        self._digest_settings = digest_settings
        self._voice = voice
        self._zone = ZoneInfo(TIMEZONE)
        self._wake = asyncio.Event()
        self._tasks: set[asyncio.Task[None]] = set()
        self._commands: dict[str, Callable[[int, int | None], list[After]]] = {
            "start": self._on_start,
            "news": self._on_news,
            "decisions": self._on_decisions,
            "digest": self._on_digest,
            "settings": self._on_settings,
            "stop": self._on_stop,
            "login": self._on_login,
        }

    def wake(self) -> None:
        self._wake.set()

    async def run(self) -> None:
        while True:
            self._wake.clear()
            self.process_new()
            await self._wake.wait()

    def process_new(self) -> None:
        """Handle saved updates in order. After a restart it picks up what was saved but not handled."""
        for row in self._db.all("SELECT update_id, payload FROM updates WHERE state = 'new' ORDER BY update_id"):
            update_id = row["update_id"]
            try:
                with self._db.transaction():
                    after = self._handle(update_id, json.loads(row["payload"]))
                    self._mark(update_id, "done")
            except Exception as error:
                logger.exception("update %s failed", update_id)
                with self._db.transaction():
                    self._mark(update_id, "failed", type(error).__name__)
                    self._outbox.put(
                        f"update-failed:{update_id}", note("Не смог обработать последнее сообщение. Отправьте его ещё раз.")
                    )
                continue
            for action in after:
                action()

    async def wait_background(self) -> None:
        """Finish the network calls started so far."""
        while self._tasks:
            await asyncio.gather(*self._tasks)

    def _mark(self, update_id: int, state: str, error: str | None = None) -> None:
        self._db.execute(
            "UPDATE updates SET state = ?, error = ?, processed_at = ? WHERE update_id = ?",
            (state, error, self._db.now_iso(), update_id),
        )

    def _spawn(self, coroutine: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # -- Routing --

    def _handle(self, update_id: int, update: dict[str, Any]) -> list[After]:
        if "message" in update:
            return self._on_message(update_id, update["message"])
        if "callback_query" in update:
            return self._on_button(update_id, update["callback_query"])
        if "stopped_message_generation" in update:
            # The draft has the id of its turn.
            self._queue.request_stop(int(update["stopped_message_generation"]["draft_id"]))
            return [self._queue.apply_stop]
        return []

    def _on_message(self, update_id: int, message: dict[str, Any]) -> list[After]:
        topic_id = self._topics.resolve_incoming(message)
        if any(field in message for field in _SERVICE_FIELDS):
            return []
        text = str(message.get("text") or "").strip()
        if find_login_return(text):
            returned_url = self._login_returns.take(update_id)
            return [lambda: self._spawn(self._complete_login(update_id, message["message_id"], topic_id, returned_url))]
        if text.startswith("/"):
            command = text[1:].split(maxsplit=1)[0].split("@")[0].lower() if len(text) > 1 else ""
            handler = self._commands.get(command)
            if handler:
                return handler(update_id, topic_id)
            self._reply(update_id, topic_id, note("Такой команды нет. Список команд — в меню слева от поля ввода."))
            return []
        voice = message.get("voice")
        if not text and not voice:
            self._reply(update_id, topic_id, note("Я понимаю текст и голосовые сообщения."))
            return []
        refusal = self._voice.refusal(voice) if voice else None
        if refusal:
            self._reply(update_id, topic_id, note(refusal))
            return []
        # Somebody else's words do not correct the owner's.
        corrected = None if "forward_origin" in message else self._voice.take_correction(topic_id, _replied_id(message))
        if corrected is not None:
            topic_id = corrected["topic_id"]
        message_id = self._save_message(update_id, message, topic_id, text, corrected)
        turn_id = self._queue.add(message_id, topic_id)
        if voice:
            self._voice.add(message_id, turn_id)
        return []

    def _save_message(
        self, update_id: int, message: dict[str, Any], topic_id: int | None, text: str, corrected: sqlite3.Row | None
    ) -> int:
        """`corrected`: the voice message whose transcription this one replaces."""
        quote = (message.get("quote") or {}).get("text") or (message.get("reply_to_message") or {}).get("text") or ""
        is_forwarded = "forward_origin" in message
        if corrected is not None:
            # A reply to the request of the service quotes nothing; and the words stay whose they were.
            quote, is_forwarded = corrected["quote"], corrected["is_forwarded"]
        voice = message.get("voice")
        return self._db.insert(
            "INSERT INTO messages (direction, kind, file_id, replaces_id, topic_id, update_id, tg_message_id, text, "
            "text_stem, quote, is_forwarded, created_at) VALUES ('in', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                VOICE if voice else "text",
                voice["file_id"] if voice else None,
                corrected["id"] if corrected is not None else None,
                topic_id,
                update_id,
                message["message_id"],
                text,
                stem_text(text),
                str(quote)[:_QUOTE_CHARS],
                int(is_forwarded),
                self._db.now_iso(),
            ),
        )

    def _reply(self, update_id: int, topic_id: int | None, message: Outgoing) -> None:
        self._outbox.put(f"update:{update_id}", message, topic_id=topic_id)

    # -- Buttons --

    def _on_button(self, update_id: int, query: dict[str, Any]) -> list[After]:
        topic_id = self._topics.resolve_incoming(query.get("message") or {})
        action, _, argument = str(query.get("data") or "").partition(":")
        after: list[After] = []
        answer = ""
        if action == "stop" and argument.isdigit():
            answer = "Останавливаю" if self._queue.request_stop(int(argument)) else "Уже закончено"
            after.append(self._queue.apply_stop)
        elif action == "go" and argument.isdigit():
            answer = "Продолжаю" if self._queue.resume(int(argument)) else "Уже продолжено или закончено"
        elif action == "raise":
            answer = self._raise_budget(argument)
        elif action == "login":
            after.extend(self._on_login(update_id, topic_id))
        elif action == "digest":
            answer = self._on_digest_button(update_id, query, topic_id, argument)
        elif action == VOICE_CALLBACK:
            answer, following = self._voice.press(update_id, argument)
            after.extend(following)
        elif action == CALLBACK:
            answer, job = self._cards.handle(query, argument)
            if job is not None:
                after.append(lambda: self._spawn(job()))
        else:
            answer = "Кнопка устарела"
        after.append(lambda: self._spawn(self._answer_button(str(query["id"]), answer)))
        return after

    def _raise_budget(self, argument: str) -> str:
        day, _, number = argument.partition(":")
        raised = number.isdigit() and self._budget.raise_once(day, int(number))
        if self._budget.allows("dialog"):
            # Also after midnight: the new day has its own limit and nothing has to be added.
            self._queue.resume_after_budget()
        return "Добавлено 3 $ на сегодня" if raised else "Лимит уже обновлён"

    async def _answer_button(self, query_id: str, text: str) -> None:
        try:
            await self._api.call("answerCallbackQuery", callback_query_id=query_id, text=text or None)
        except TelegramError as error:
            # Only the hint at the top of the screen is lost.
            logger.info("button is not answered: %s", error)

    # -- Commands --

    def _on_start(self, update_id: int, topic_id: int | None) -> list[After]:
        text = "Я отвечаю на вопросы по данным портала. Просто напишите вопрос."
        if not self._auth.is_logged_in:
            text += " Сначала нужно войти в портал: /login."
        self._reply(update_id, topic_id, note(text))
        return []

    def _on_news(self, update_id: int, topic_id: int | None) -> list[After]:
        actions = self._db.all(
            "SELECT company, tool, state FROM actions WHERE id IN (SELECT MAX(id) FROM actions "
            "WHERE COALESCE(outcome, '') NOT IN ('other_variant', 'stale_variant') GROUP BY variant_group) "
            "ORDER BY id DESC LIMIT 5"
        )
        states = {
            "executing": "выполняется",
            "done": "выполнено",
            "failed": "не выполнено",
            "cancelled": "отменено",
            "unknown": "итог неизвестен",
        }
        lines = [f"**Что нового**\nПунктов на решение: {len(self._open_decisions())}."]
        waiting = self._db.one(
            "SELECT count(*) AS n FROM turns WHERE kind = 'dialog' AND state IN ('queued', 'running', 'paused')"
        )
        if waiting and waiting["n"]:
            lines.append(f"Вопросов без ответа: {waiting['n']}.")
        if actions:
            lines.append("Последние действия:")
            lines += [f"• {_action_title(row['company'], row['tool'])}, {states.get(row['state'], 'ждёт решения')}" for row in actions]
        else:
            lines.append("Действий в портале ещё не было.")
        self._reply(update_id, topic_id, note("\n".join(lines)))
        return []

    def _on_decisions(self, update_id: int, topic_id: int | None) -> list[After]:
        titles = self._open_decisions()
        if titles:
            shown = [f"• {title}" for title in titles[:_LIST_LIMIT]]
            hidden = len(titles) - len(shown)
            text = "\n".join([f"**На решение: {len(titles)}**", *shown, *([f"и ещё {hidden}"] if hidden else [])])
        else:
            text = "Сейчас ничего не ждёт вашего решения."
        self._reply(update_id, topic_id, note(text))
        return []

    def _open_decisions(self) -> list[str]:
        rows = self._db.all(
            "SELECT company, title, NULL AS tool FROM decision_items WHERE closed_at IS NULL "
            "UNION ALL SELECT a.company, NULL, a.tool FROM cards c JOIN actions a ON a.id = c.action_id "
            "WHERE c.closed_at IS NULL"
        )
        return [
            f"{row['company']}: {row['title']}" if row["title"] else _action_title(row["company"], row["tool"]) for row in rows
        ]

    def _on_settings(self, update_id: int, topic_id: int | None) -> list[After]:
        self._reply(update_id, topic_id, self._settings_view())
        return []

    def _settings_view(self) -> Outgoing:
        spending = self._budget.spending()
        text = (
            f"**Настройки**\nСводка: {self._digest_settings.describe()}\nРасход сегодня: {dollars(spending.total)} из {dollars(spending.limit + spending.extra)} $ "
            f"({dollars(spending.reserve)} — резерв на сводку)\nВход в портал: {self._login_state()}"
        )
        # The value to set and the revision of the settings: a button of an old message does nothing.
        revision = self._digest_settings.revision
        mode = (
            Button("Включить с завтра", data=f"digest:on:{revision}")
            if self._digest_settings.auto_from is None
            else Button("Приостановить", data=f"digest:off:{revision}")
        )
        return note(text, [[DIGEST_NOW, mode], [Button("Время сводки", data="digest:times"), LOGIN_BUTTON]])

    def _login_state(self) -> str:
        expires_at = self._auth.expires_at
        if expires_at is None or not self._auth.is_logged_in:
            return "нужен вход"
        days = (expires_at - self._db.now()).days
        state = f"действует ещё {_days(days)}" if days else "действует меньше дня"
        return state if self._auth.is_saved else f"{state}, но не сохранён на диск"

    # -- Digest --

    def _on_digest(self, update_id: int, topic_id: int | None) -> list[After]:
        is_started = self._start_digest()
        digests = self._topics.id_of(DIGESTS)
        if not is_started:
            self._reply(update_id, topic_id, note("Уже готовлю."))
        elif topic_id != digests:
            self._reply(update_id, topic_id, note("Готовлю сводку, она придёт в тему «Сводки»."))
        return []

    def _start_digest(self) -> bool:
        return self._queue.add_digest(self._db.now().astimezone(self._zone).date())

    def _on_digest_button(self, update_id: int, query: dict[str, Any], topic_id: int | None, argument: str) -> str:
        """`now`, `settings`, `times`, `on:<revision>`, `off:<revision>`, `time:<hour>:<revision>`."""
        action, *values = argument.split(":")
        numbers = [int(value) for value in values if value.isdigit()]
        if action == "now":
            return "Готовлю сводку" if self._start_digest() else "Уже готовлю"
        if action == "times":
            self._show(update_id, query, topic_id, self._hours_view())
            return ""
        if action == "settings":
            is_changed = None
        elif action in ("on", "off") and len(numbers) == 1:
            is_changed = self._digest_settings.set_auto(action == "on", numbers[0])
        elif action == "time" and len(numbers) == 2:
            is_changed = self._digest_settings.set_hour(*numbers)
        else:
            return "Кнопка устарела"
        self._show(update_id, query, topic_id, self._settings_view())
        if is_changed is None:
            return ""
        return "Сохранено" if is_changed else "Кнопка устарела, настройки не изменились"

    def _hours_view(self) -> Outgoing:
        revision, current = self._digest_settings.revision, self._digest_settings.hour
        buttons = [
            Button(f"{hour}:00", data=f"digest:time:{hour}:{revision}", style="primary" if hour == current else None)
            for hour in HOURS
        ]
        rows = [buttons[start : start + 3] for start in range(0, len(buttons), 3)]
        text = f"Во сколько присылать автоматическую сводку? Сейчас {current}:00 по Ташкенту."
        return note(text, [*rows, [Button("Назад", data="digest:settings")]])

    def _show(self, update_id: int, query: dict[str, Any], topic_id: int | None, message: Outgoing) -> None:
        """Change the message with the pressed button; a new one if it is not known any more."""
        row = self._db.one(
            "SELECT dedupe_key, topic_id FROM outbox WHERE tg_message_id = ? ORDER BY id LIMIT 1",
            ((query.get("message") or {}).get("message_id"),),
        )
        self._outbox.put(
            f"update:{update_id}",
            message,
            topic_id=row["topic_id"] if row else topic_id,
            edit_key=row["dedupe_key"] if row else None,
        )

    def _on_stop(self, update_id: int, topic_id: int | None) -> list[After]:
        if not self._queue.request_stop():
            self._reply(update_id, topic_id, note("Сейчас ничего не выполняется."))
        return [self._queue.apply_stop]

    # -- Login --

    def _on_login(self, update_id: int, topic_id: int | None) -> list[After]:
        return [lambda: self._spawn(self._begin_login(update_id, topic_id))]

    async def _begin_login(self, update_id: int, topic_id: int | None) -> None:
        try:
            url = await self._auth.begin()
        except LoginError as error:
            self._reply(update_id, topic_id, note(str(error)))
            return
        except Exception:
            logger.exception("login is not started")
            self._reply(update_id, topic_id, note("Не получилось начать вход. Попробуйте /login ещё раз."))
            return
        text = (
            "**Вход в портал**\n"
            "1. Откройте страницу кнопкой ниже, введите логин и код из бота портала.\n"
            "2. В конце браузер покажет, что страница недоступна. Так и должно быть.\n"
            "3. Скопируйте адрес этой страницы целиком и отправьте его сюда. Ссылка действует 10 минут."
        )
        self._reply(update_id, topic_id, note(text, [[Button("Открыть вход", url=url, style="primary")]]))

    async def _complete_login(self, update_id: int, message_id: int, topic_id: int | None, url: str | None) -> None:
        if url is None:
            text = "Я перезапустился и потерял код входа. Нажмите /login ещё раз."
        else:
            try:
                await self._auth.complete(url)
                text = "Вход выполнен."
                if not self._auth.is_saved:
                    text += " Но записать его на диск не удалось: после перезапуска понадобится войти снова."
            except LoginError as error:
                text = str(error)
            except Exception:
                logger.exception("login is not completed")
                text = "Не получилось войти. Нажмите /login ещё раз."
        if not await self._delete_message(message_id):
            text += " Удалите сообщение с адресом сами: в нём был код входа."
        self._reply(update_id, topic_id, note(text))

    async def _delete_message(self, message_id: int) -> bool:
        for attempt in range(3):
            try:
                await self._api.call("deleteMessage", chat_id=self._chat_id, message_id=message_id)
                return True
            except TelegramError as error:
                logger.warning("the message with the login code is not deleted: %s", error)
                if error.outcome == "permanent":
                    return error.says("message to delete not found")
                await asyncio.sleep(attempt + 1)
        return False
