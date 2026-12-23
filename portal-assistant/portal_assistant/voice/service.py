"""Voice messages: recognition, the button "correct" and the clean-up at the provider.

A voice message takes its place in the queue at once: the message, its job and its turn are written
together, and the turn waits until the job is over. The recording is held in memory only. The outcome,
the text on the screen and the id of the provider's copy are one transaction, so an attempt a restart
has interrupted is simply made again.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any

from ..actions.catalog import title_of
from ..actions.service import Actions
from ..agent.queue import TurnQueue
from ..config import ELEVENLABS_KEY
from ..log_redaction import strip_secrets
from ..memory.service import Memory
from ..storage.db import Database, from_iso, to_iso
from ..storage.stemming import stem_text
from ..telegram.api import FileTooLarge, TelegramApi, TelegramError
from ..telegram.outbox import Outbox
from ..telegram.render import COPY_LIMIT, Button, Outgoing, note, render_transcript, text_length
from .elevenlabs import ElevenLabs, SpeechError, Transcript

logger = logging.getLogger(__name__)

CALLBACK = "voice"
VOICE = "voice"
PROVIDER = "elevenlabs"

# The Bot API gives no larger files.
MAX_BYTES = 20 * 1024 * 1024
MAX_SECONDS = 600
# One attempt with its download: the queue waits for it.
ATTEMPT_SECONDS = 240
RETRY_SECONDS = 3
_MAX_RETRY_SECONDS = 30
# A recording that brings the service down must not do it forever.
MAX_STARTS = 5
CORRECTION_PERIOD = timedelta(minutes=30)
_CLEANUP_SECONDS = (60, 300, 900, 3600)

_LISTENING = "🎙 Распознаю…"
_STOPPED = "🎙 Распознавание остановлено."
_SILENCE = "🎙 Не услышал речи."
_STILL_WAITING = "Жду исправленный текст или новое голосовое ещё 30 минут."
_TOO_LARGE = "Запись больше 20 МБ, такие файлы Telegram ботам не отдаёт. Разбейте её на части."
_TOO_LONG = "Голосовое длиннее 10 минут. Разбейте его на части покороче."
_OFF = f"Голосовые сообщения не подключены: на сервере не задана переменная {ELEVENLABS_KEY}. Напишите вопрос текстом."
_FAILURES = {
    "key": f"сервис распознавания не принял ключ. Проверьте {ELEVENLABS_KEY} на сервере.",
    "limit": "исчерпан лимит сервиса распознавания. Проверьте остаток и лимит ключа в ElevenLabs.",
    "rejected": "сервис распознавания не принял запись.",
    "file": "Telegram не отдал запись.",
    "temporary": "сервис не ответил.",
}
_PRESSED = {"done": "оно уже выполнено", "executing": "оно уже выполняется", "unknown": "оно отправлено, итог неизвестен"}
_OLD_BUTTON = "Кнопка устарела"


@dataclass(frozen=True)
class _Failure:
    reason: str
    is_temporary: bool = False
    retry_after: int | None = None


class _Stopped(Exception):
    """The owner has stopped the turn of the recording."""


class Cleanup:
    """Transcripts to delete at the provider: repeated until it confirms, also after a restart."""

    def __init__(self, db: Database, client: ElevenLabs | None) -> None:
        self._db = db
        self._client = client
        self._wake = asyncio.Event()

    def add(self, external_id: str) -> None:
        """Call in the transaction that saves the transcript."""
        self._db.execute(
            "INSERT OR IGNORE INTO provider_cleanup (provider, external_id, created_at) VALUES (?, ?, ?)",
            (PROVIDER, external_id, self._db.now_iso()),
        )
        self._wake.set()

    async def run(self) -> None:
        while True:
            self._wake.clear()
            delay = await self.clean()
            try:
                await asyncio.wait_for(self._wake.wait(), delay)
            except TimeoutError:
                pass

    async def clean(self) -> float | None:
        """One pass over what is due. Returns seconds until the next attempt, None if nothing waits."""
        if self._client is None:
            return None
        for row in self._db.all(
            "SELECT * FROM provider_cleanup WHERE provider = ? AND state = 'pending' "
            "AND (next_attempt_at IS NULL OR next_attempt_at <= ?) ORDER BY id",
            (PROVIDER, self._db.now_iso()),
        ):
            try:
                await self._client.delete(row["external_id"])
            except SpeechError as error:
                seconds = _CLEANUP_SECONDS[min(row["attempts"], len(_CLEANUP_SECONDS) - 1)]
                logger.warning("transcript %s is not deleted, retry in %ss: %s", row["id"], seconds, error)
                self._db.execute(
                    "UPDATE provider_cleanup SET attempts = attempts + 1, next_attempt_at = ? WHERE id = ?",
                    (to_iso(self._db.now() + timedelta(seconds=seconds)), row["id"]),
                )
            else:
                self._db.execute(
                    "UPDATE provider_cleanup SET state = 'done', attempts = attempts + 1, finished_at = ? WHERE id = ?",
                    (self._db.now_iso(), row["id"]),
                )
        waiting = self._db.one(
            "SELECT count(*) AS n, MIN(next_attempt_at) AS next FROM provider_cleanup WHERE provider = ? AND state = 'pending'",
            (PROVIDER,),
        )
        if waiting is None or not waiting["n"]:
            return None
        if waiting["next"] is None:
            # Added during the pass.
            return 0.0
        return max((from_iso(waiting["next"]) - self._db.now()).total_seconds(), 0.0)


class Voice:
    def __init__(
        self,
        db: Database,
        api: TelegramApi,
        client: ElevenLabs | None,
        *,
        queue: TurnQueue,
        outbox: Outbox,
        actions: Actions,
        memory: Memory,
        cleanup: Cleanup,
        keyterms: Callable[[], Sequence[str]] = tuple,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self._db = db
        self._api = api
        self._client = client
        self._queue = queue
        self._outbox = outbox
        self._actions = actions
        self._memory = memory
        self._cleanup = cleanup
        self._keyterms = keyterms
        self._sleep = sleep
        self._wake = asyncio.Event()
        # The step of the current job that may be cut short, with its job.
        self._step: tuple[sqlite3.Row, asyncio.Future[Any]] | None = None
        queue.on_stop = self._cut_short

    # -- Called by the dispatcher inside its transaction --

    def refusal(self, voice: dict[str, Any]) -> str | None:
        """Why the message is not taken, before anything is downloaded."""
        if self._client is None:
            return _OFF
        if int(voice.get("duration") or 0) > MAX_SECONDS:
            return _TOO_LONG
        return _TOO_LARGE if int(voice.get("file_size") or 0) > MAX_BYTES else None

    def add(self, message_id: int, turn_id: int, *, edit_key: str | None = None) -> None:
        """A job for a saved message and its turn. `edit_key`: the message on the screen to go on in."""
        self._db.execute(
            "INSERT INTO voice_jobs (message_id, turn_id, message_key, created_at) VALUES (?, ?, ?, ?)",
            (message_id, turn_id, edit_key, self._db.now_iso()),
        )
        # If it is unknown whether this one arrived, the text comes as a new message.
        self._show(message_id, [note(_LISTENING)], resend_ambiguous=False)
        self._wake.set()

    def press(self, update_id: int, argument: str) -> tuple[str, list[Callable[[], None]]]:
        """`argument`: "<verb>:<message>". Returns the hint for the owner and what follows the commit."""
        verb, _, number = argument.partition(":")
        # SQLite has no larger numbers.
        message = self._message(int(number)) if number.isdecimal() and len(number) < 19 else None
        if message is None:
            return _OLD_BUTTON, []
        if verb == "retry":
            return self._retry(update_id, message), []
        if verb == "fix":
            return self._fix(update_id, message), [self._queue.apply_stop]
        if verb == "keep":
            return self._keep(update_id, message), []
        return _OLD_BUTTON, []

    def _retry(self, update_id: int, message: sqlite3.Row) -> str:
        if self._client is None:
            return "Голосовые не подключены"
        job = self._job(message["id"])
        taken = self._db.execute(
            "UPDATE voice_jobs SET state = 'retried' WHERE message_id = ? AND state = 'failed'", (message["id"],)
        )
        if taken.rowcount != 1:
            return _OLD_BUTTON
        # Meanwhile another message may have become the correction, or the transcription was left as it is.
        correction = self._correction(message["replaces_id"])
        is_correction = correction is not None and self._take(correction) is not None
        copy_id, turn_id = self._ask_again(update_id, message, message["replaces_id"] if is_correction else None)
        self.add(copy_id, turn_id, edit_key=job["message_key"])
        return "Распознаю ещё раз"

    def _ask_again(self, update_id: int, message: sqlite3.Row, replaces_id: int | None) -> tuple[int, int]:
        """The same message at the end of the queue: a turn belongs to one message, so it is a new row."""
        copy_id = self._db.insert(
            "INSERT INTO messages (direction, kind, topic_id, update_id, tg_message_id, text, text_stem, quote, "
            "is_forwarded, file_id, replaces_id, created_at) VALUES ('in', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                message["kind"],
                message["topic_id"],
                update_id,
                message["tg_message_id"],
                message["text"],
                message["text_stem"],
                message["quote"],
                message["is_forwarded"],
                message["file_id"],
                replaces_id,
                self._db.now_iso(),
            ),
        )
        return copy_id, self._queue.add(copy_id, message["topic_id"])

    # -- Correction --

    def _fix(self, update_id: int, message: sqlite3.Row) -> str:
        """The transcription is wrong: stop what it has started and wait for the right text."""
        job, waiting = self._job(message["id"]), self._correction(message["id"])
        if waiting is not None:
            is_open = waiting["state"] == "waiting" and waiting["expires_at"] > self._db.now_iso()
            return "Жду исправленный текст" if is_open else _OLD_BUTTON
        if job is None or job["state"] != "done":
            return _OLD_BUTTON
        now = self._db.now()
        is_stopped = self._queue.request_stop(job["turn_id"])
        closed, pressed = self._actions.withdraw(job["turn_id"])
        # Only one text is awaited in a topic; "leave as is" of the others still works.
        self._db.execute(
            "UPDATE voice_corrections SET expires_at = ? WHERE state = 'waiting' AND topic_id IS ? AND expires_at > ?",
            (to_iso(now), message["topic_id"], to_iso(now)),
        )
        prompt_key = f"update:{update_id}"
        self._db.execute(
            "INSERT INTO voice_corrections (message_id, topic_id, is_stopped, prompt_key, expires_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (message["id"], message["topic_id"], int(is_stopped), prompt_key, to_iso(now + CORRECTION_PERIOD), to_iso(now)),
        )
        self._db.execute("UPDATE messages SET is_replaced = 1 WHERE id = ?", (message["id"],))
        self._offer_choice(message)
        lines = ["Пришлите исправленный текст или новое голосовое. Жду 30 минут."]
        if closed:
            lines.append("Неподтверждённые карточки по этому сообщению закрыл.")
        lines += [
            f"Действие «{title_of(action['tool'])}» ({action['company']}) исправление не отменит: {_PRESSED[action['state']]}."
            for action in pressed
        ]
        # Telegram takes either buttons or a forced reply, so the buttons stay under the transcription.
        prompt = replace(note("\n".join(lines)), ask="Исправленный текст")
        self._outbox.put(prompt_key, prompt, topic_id=message["topic_id"])
        return "Жду исправленный текст"

    def _keep(self, update_id: int, message: sqlite3.Row) -> str:
        closed = self._db.execute(
            "UPDATE voice_corrections SET state = 'kept', finished_at = ? WHERE message_id = ? AND state = 'waiting'",
            (self._db.now_iso(), message["id"]),
        )
        if closed.rowcount != 1:
            return _OLD_BUTTON
        self._change_buttons(message, [])
        correction, job = self._correction(message["id"]), self._job(message["id"])
        turn = self._db.one("SELECT state FROM turns WHERE id = ?", (job["turn_id"],))
        # The answer may have come at the very moment of the press.
        if correction["is_stopped"] and turn["state"] != "done":
            # The new row takes the place of this one, which stays out of the history.
            copy_id, _ = self._ask_again(update_id, message, message["replaces_id"])
            self._memory.move_words(message["id"], copy_id)
            return "Отвечаю на исходный текст"
        self._db.execute("UPDATE messages SET is_replaced = 0 WHERE id = ?", (message["id"],))
        return "Оставил как есть"

    def take_correction(self, topic_id: int | None, reply_to: int | None) -> sqlite3.Row | None:
        """The message the next one corrects, if the owner was asked for it here or answers the request."""
        correction = self._db.one(
            "SELECT c.* FROM voice_corrections c LEFT JOIN outbox o ON o.dedupe_key = c.prompt_key "
            "WHERE c.state = 'waiting' AND c.expires_at > ? AND (c.topic_id IS ? OR o.tg_message_id = ?) "
            "ORDER BY COALESCE(o.tg_message_id = ?, 0) DESC, c.id DESC LIMIT 1",
            (self._db.now_iso(), topic_id, reply_to, reply_to),
        )
        return None if correction is None else self._take(correction)

    def _take(self, correction: sqlite3.Row) -> sqlite3.Row | None:
        """The waiting is over: the correction has come. Returns the corrected message; None: nothing waited."""
        taken = self._db.execute(
            "UPDATE voice_corrections SET state = 'corrected', finished_at = ? WHERE id = ? AND state = 'waiting'",
            (self._db.now_iso(), correction["id"]),
        )
        if taken.rowcount != 1:
            return None
        message = self._message(correction["message_id"])
        assert message is not None
        self._change_buttons(message, [])
        return message

    def _wait_again(self, job: sqlite3.Row) -> bool:
        """Nothing came of a spoken correction: the choice is back. True: the next text is the correction."""
        failed = self._message(job["message_id"])
        correction = self._correction(failed["replaces_id"])
        if correction is None or correction["state"] != "corrected":
            return False
        now = self._db.now()
        # The owner may have begun to correct another message of the topic: its text must not be taken for this one.
        is_free = (
            self._db.one(
                "SELECT 1 FROM voice_corrections WHERE state = 'waiting' AND topic_id IS ? AND expires_at > ?",
                (correction["topic_id"], to_iso(now)),
            )
            is None
        )
        self._db.execute(
            "UPDATE voice_corrections SET state = 'waiting', finished_at = NULL, expires_at = ? WHERE id = ?",
            (to_iso(now + CORRECTION_PERIOD if is_free else now), correction["id"]),
        )
        self._offer_choice(self._message(correction["message_id"]))
        return is_free

    def _offer_choice(self, message: sqlite3.Row) -> None:
        buttons = [[Button("Оставить как есть", data=f"{CALLBACK}:keep:{message['id']}")]]
        if 0 < text_length(message["text"]) <= COPY_LIMIT:
            buttons.insert(0, [Button("Скопировать текст", copy=message["text"])])
        self._change_buttons(message, buttons)

    # -- Recognition --

    async def run(self) -> None:
        while True:
            self._wake.clear()
            if not await self.run_next():
                await self._wake.wait()

    async def run_next(self) -> bool:
        """One attempt at the oldest job: only one recording is in memory. False: nothing waits."""
        job = self._db.one(
            "SELECT j.*, m.file_id FROM voice_jobs j JOIN messages m ON m.id = j.message_id "
            "WHERE j.state = 'queued' ORDER BY j.id LIMIT 1"
        )
        if job is None:
            return False
        if not self._is_wanted(job):
            self._cancel(job)
            return True
        if job["starts"] >= MAX_STARTS:
            self._fail(job, "temporary")
            return True
        self._db.execute("UPDATE voice_jobs SET starts = starts + 1 WHERE id = ?", (job["id"],))
        try:
            outcome = await self._attempt(job)
            if isinstance(outcome, Transcript):
                self._save(job, outcome)
            elif not self._is_wanted(job):
                self._cancel(job)
            elif outcome.is_temporary and not job["failures"]:
                self._db.execute("UPDATE voice_jobs SET failures = failures + 1 WHERE id = ?", (job["id"],))
                await self._until_stop(job, self._sleep(min(outcome.retry_after or RETRY_SECONDS, _MAX_RETRY_SECONDS)))
            else:
                self._fail(job, outcome.reason)
        except _Stopped:
            self._cancel(job)
        return True

    async def _until_stop(self, job: sqlite3.Row, step: Awaitable[Any]) -> Any:
        """The result of the step; _Stopped as soon as the owner stops the turn."""
        task = asyncio.ensure_future(step)
        self._step = job, task
        try:
            result = await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if (current and current.cancelling()) or self._is_wanted(job):
                # The time is out or the service is stopping.
                raise
            raise _Stopped from None
        finally:
            self._step = None
        if not self._is_wanted(job):
            raise _Stopped
        return result

    def _cut_short(self) -> None:
        """Some turn was stopped: the next recording must not wait for one nobody needs."""
        if self._step is not None and not self._is_wanted(self._step[0]):
            self._step[1].cancel()

    async def _attempt(self, job: sqlite3.Row) -> Transcript | _Failure:
        if self._client is None:
            # The key was removed while the message waited.
            return _Failure("off")
        try:
            async with asyncio.timeout(ATTEMPT_SECONDS):
                audio = await self._until_stop(job, self._api.download(job["file_id"], MAX_BYTES))
                # Not cut short: without the answer the copy of the provider could not be deleted.
                return await self._client.transcribe(audio, self._keyterms())
        except _Stopped:
            raise
        except FileTooLarge:
            return _Failure("large")
        except TelegramError as error:
            logger.warning("the recording is not downloaded: %s", error)
            is_temporary = error.outcome != "permanent"
            return _Failure("temporary" if is_temporary else "file", is_temporary, error.retry_after)
        except SpeechError as error:
            logger.warning("speech is not recognized: %s", error)
            return _Failure(error.kind, error.kind == "temporary", error.retry_after)
        except TimeoutError:
            logger.warning("speech is not recognized in %ss", ATTEMPT_SECONDS)
            return _Failure("temporary", True)
        except Exception:
            logger.exception("recognition failed")
            return _Failure("rejected")

    def _save(self, job: sqlite3.Row, transcript: Transcript) -> None:
        text = strip_secrets(transcript.text).strip()
        with self._db.transaction():
            if transcript.external_id:
                self._cleanup.add(transcript.external_id)
            if not self._is_wanted(job):
                self._cancel(job)
            elif not text:
                self._fail(job, "silence")
            else:
                self._db.execute(
                    "UPDATE messages SET text = ?, text_stem = ? WHERE id = ?", (text, stem_text(text), job["message_id"])
                )
                self._close(job, "done", language=transcript.language)
                button = Button("Исправить", data=f"{CALLBACK}:fix:{job['message_id']}")
                self._show(job["message_id"], render_transcript(text, [[button]]))
        self._queue.wake()

    def _fail(self, job: sqlite3.Row, reason: str) -> None:
        """The turn is over, the next ones go on."""
        buttons = [[Button("Попробовать ещё раз", data=f"{CALLBACK}:retry:{job['message_id']}")]]
        if reason == "silence":
            text, buttons = _SILENCE, []
        elif reason == "large":
            text, buttons = f"🎙 {_TOO_LARGE}", []
        elif reason == "off":
            text = f"🎙 {_OFF}"
        else:
            text = f"🎙 Не удалось распознать: {_FAILURES[reason]}"
        with self._db.transaction():
            self._close(job, "failed", reason=reason)
            self._queue.drop(job["turn_id"])
            self._show_unheard(job, text, buttons)
        self._queue.wake()

    def _cancel(self, job: sqlite3.Row) -> None:
        with self._db.transaction():
            self._close(job, "cancelled")
            self._show_unheard(job, _STOPPED)
        self._queue.wake()

    def _show_unheard(self, job: sqlite3.Row, text: str, buttons: Sequence[Sequence[Button]] = ()) -> None:
        if self._wait_again(job):
            text = f"{text}\n{_STILL_WAITING}"
        self._show(job["message_id"], [note(text, buttons)])

    def _is_wanted(self, job: sqlite3.Row) -> bool:
        """The owner has not stopped the turn while it waited."""
        turn = self._db.one("SELECT state, stop_requested FROM turns WHERE id = ?", (job["turn_id"],))
        return turn is not None and turn["state"] == "queued" and not turn["stop_requested"]

    def _close(self, job: sqlite3.Row, state: str, *, reason: str | None = None, language: str | None = None) -> None:
        self._db.execute(
            "UPDATE voice_jobs SET state = ?, reason = ?, language = ?, finished_at = ? WHERE id = ?",
            (state, reason, language, self._db.now_iso(), job["id"]),
        )

    # -- The message on the screen --

    def _show(self, message_id: int, messages: Sequence[Outgoing], *, resend_ambiguous: bool = True) -> None:
        """The first one replaces what is shown, the rest are new; the last one is edited next time."""
        job = self._job(message_id)
        topic = self._message(message_id)["topic_id"]
        key, version = job["message_key"], job["version"]
        for number, message in enumerate(messages):
            version += 1
            edit_key, key = (key if number == 0 else None), f"voice:{message_id}:{version}"
            self._outbox.put(key, message, topic_id=topic, edit_key=edit_key, resend_ambiguous=resend_ambiguous)
        self._db.execute(
            "UPDATE voice_jobs SET version = ?, message_key = ? WHERE message_id = ?", (version, key, message_id)
        )

    def _change_buttons(self, message: sqlite3.Row, buttons: list[list[Button]]) -> None:
        self._show(message["id"], render_transcript(message["text"], buttons)[-1:])

    # -- Rows --

    def _message(self, message_id: int) -> sqlite3.Row | None:
        return self._db.one("SELECT * FROM messages WHERE id = ? AND kind = ?", (message_id, VOICE))

    def _job(self, message_id: int) -> sqlite3.Row | None:
        return self._db.one("SELECT * FROM voice_jobs WHERE message_id = ?", (message_id,))

    def _correction(self, message_id: int | None) -> sqlite3.Row | None:
        return self._db.one("SELECT * FROM voice_corrections WHERE message_id = ?", (message_id,))
