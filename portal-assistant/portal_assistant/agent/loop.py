"""The model loop of one turn. Every step is in the database before the next one starts.

The loop has no state of its own: what to do next follows from the last saved step, so a restart
continues from there. History only grows and is always closed: each tool_use gets its tool_result,
also after a stop, a refusal of the call or a cut-off answer.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

import anthropic
import httpx2

from ..actions.service import Actions
from ..config import TIMEZONE
from ..digest.format import problems_of
from ..digest.runner import MAX_CALLS as MAX_DIGEST_STEPS
from ..digest.runner import Digests
from ..log_redaction import redact
from ..portal.tool_registry import REFUSED, ToolRegistry
from ..sandbox import web_search
from ..sandbox.tools import SandboxTools
from ..sandbox.url_policy import OWNER, UrlPolicy, addresses_in
from ..storage.db import Database
from ..telegram.topics import Topics
from .budget import Budget
from .epochs import Epochs, cache_control
from .pricing import Tokens, last_pass_of, tokens_of
from .prompts import WRAP_UP, action_results, digest_task, format_request, forwarded, service_note, user_content

logger = logging.getLogger(__name__)

MAX_TOKENS = 32_000
MAX_STEPS = 40
PARALLEL_CALLS = 5
# The model does not answer: repeat for 10 minutes, then ask the owner.
RETRY_PERIOD = timedelta(minutes=10)
_RETRY_SECONDS = (2, 5, 10, 20, 40, 60)
# One call including its thinking; keep-alive events of the stream hold the connection.
_CALL_SECONDS = 900
_MAX_BROKEN_ANSWERS = 2
# An interrupted answer has no final count of output: faster than the model writes.
_OUTPUT_TOKENS_PER_SECOND = 100
_CHARS_PER_TOKEN = 2
_REMINDER_CHARS = 2000

# Answers that must not be sent back to the model.
_DISCARDED = ("refusal", "schema_enforcement_failed")

STOPPED = "Stopped by the owner before a result was received."
CUT_OFF = "The answer was cut off by the output limit, the call was not executed. Repeat it with shorter arguments."
UNKNOWN = "The service restarted during this call. It is unknown whether it was executed; it was not repeated."
INTERRUPTED = "The service restarted during this command. It was not repeated: run it again if you still need it."

OnText = Callable[[str], None]


@dataclass(frozen=True)
class Outcome:
    """How a turn ended. `reason` explains a pause or a failure: budget, api, steps, rejected, key, ...
    A digest pauses only for `api`."""

    kind: Literal["answer", "refused", "paused", "failed"]
    text: str = ""
    reason: str = ""


class _Paused(Exception):
    """No answer for now, the turn waits for the owner: api or budget."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _ModelRejected(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class AgentLoop:
    def __init__(
        self,
        db: Database,
        client: anthropic.AsyncAnthropic,
        registry: ToolRegistry,
        epochs: Epochs,
        budget: Budget,
        topics: Topics,
        actions: Actions,
        digests: Digests,
        sandbox: SandboxTools,
        urls: UrlPolicy,
        *,
        effort: str,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self._db = db
        self._client = client
        self._registry = registry
        self._epochs = epochs
        self._budget = budget
        self._topics = topics
        self._actions = actions
        self._digests = digests
        self._sandbox = sandbox
        self._urls = urls
        self._searches = web_search.SearchJournal(db, urls)
        self._effort = effort
        self._sleep = sleep
        self._zone = ZoneInfo(TIMEZONE)

    async def run(self, turn_id: int, on_text: OnText = lambda text: None) -> Outcome:
        """Carry the turn to an answer, a pause or a failure. Safe to call again after a restart."""
        outcome = await self._carry(turn_id, on_text)
        if outcome.kind != "answer":
            # The correction of a digest did not work out: what was written before it is better than nothing.
            text = self._text_before_correction(turn_id)
            if text:
                return Outcome("answer", text)
        return outcome

    async def _carry(self, turn_id: int, on_text: OnText) -> Outcome:
        self._leave_refused_epoch(turn_id)
        turn = self._turn(turn_id)
        epoch = await self._epochs.for_turn(turn)
        self._begin(turn, epoch)
        turn = self._turn(turn_id)
        while True:
            last = self._last_step(turn_id)
            if last["kind"] in ("assistant", "discarded"):
                outcome = await self._after_answer(turn, epoch, last)
                if outcome is not None and not self._ask_correction(turn, epoch, outcome):
                    return outcome
            stop = self._limit_digest(turn, epoch) if turn["kind"] == "digest" else self._limit_dialog(turn)
            if stop is not None:
                return stop
            self._return_to_message(turn, epoch)
            try:
                response = await self._ask(turn, epoch, on_text)
            except _Paused as pause:
                if turn["kind"] == "digest" and pause.reason == "budget":
                    # Broken answers have used up the limit: back to the check above.
                    continue
                return Outcome("paused", reason=pause.reason)
            except _ModelRejected as error:
                # The next turn starts with a clean history instead of repeating the same refusal.
                self._epochs.close(epoch["id"], error.reason)
                return Outcome("failed", reason=error.reason)
            self._save_answer(turn, epoch, response)

    def close_open_calls(self, turn_id: int) -> None:
        """Before a turn ends early: give a result to every call that has none."""
        last = self._db.one("SELECT * FROM steps WHERE turn_id = ? ORDER BY seq DESC LIMIT 1", (turn_id,))
        if last is None or last["kind"] != "assistant" or not self._calls_of(last["id"]):
            return
        with self._db.transaction():
            for call in self._calls_of(last["id"]):
                if call["state"] in ("pending", "running"):
                    self._finish_call(call["id"], "cancelled", STOPPED)
            self._save_results(last)

    # -- Limits --

    def _limit_dialog(self, turn: sqlite3.Row) -> Outcome | None:
        if self._calls_made(turn["id"]) >= MAX_STEPS * turn["attempt"]:
            return Outcome("paused", reason="steps")
        if not self._budget.allows("dialog"):
            return Outcome("paused", reason="budget")
        return None

    def _limit_digest(self, turn: sqlite3.Row, epoch: sqlite3.Row) -> Outcome | None:
        """A digest does not wait for the owner: near a limit the model is told once to finish."""
        if self._digests.is_wrapping_up(turn["id"]):
            return None if self._digests.may_call(turn["id"]) else Outcome("failed", reason="unfinished")
        made = self._calls_made(turn["id"])
        is_short = self._digests.is_short(turn["id"])
        if not made:
            return Outcome("failed", reason="budget") if is_short else None
        if is_short or made >= MAX_DIGEST_STEPS:
            with self._db.transaction():
                self._add_step(turn["id"], epoch["id"], "user", [{"type": "text", "text": service_note(WRAP_UP)}])
                self._digests.wrap_up(turn["id"])
        return None

    def _ask_correction(self, turn: sqlite3.Row, epoch: sqlite3.Row, outcome: Outcome) -> bool:
        """A digest in a wrong form goes back to the model, once. True: the model has to be asked again."""
        if turn["kind"] != "digest" or outcome.kind != "answer":
            return False
        if self._digests.run_of(turn["id"])["format_seq"] is not None:
            return False
        if self._digests.is_wrapping_up(turn["id"]) and not self._digests.may_call(turn["id"]):
            return False
        problems = problems_of(outcome.text)
        if not problems:
            return False
        logger.info("turn %s: the digest is corrected: %s", turn["id"], "; ".join(problems))
        with self._db.transaction():
            self._add_step(turn["id"], epoch["id"], "user", [{"type": "text", "text": format_request(problems)}])
            self._digests.ask_format(turn["id"], self._last_step(turn["id"])["seq"])
        return True

    def _text_before_correction(self, turn_id: int) -> str:
        step = self._db.one(
            "SELECT s.content FROM digest_runs r JOIN steps s ON s.turn_id = r.turn_id AND s.seq < r.format_seq "
            "WHERE r.turn_id = ? AND s.kind = 'assistant' ORDER BY s.seq DESC LIMIT 1",
            (turn_id,),
        )
        return _text_of(json.loads(step["content"])) if step else ""

    # -- Steps --

    def _turn(self, turn_id: int) -> sqlite3.Row:
        turn = self._db.one("SELECT * FROM turns WHERE id = ?", (turn_id,))
        assert turn is not None
        return turn

    def _last_step(self, turn_id: int) -> sqlite3.Row:
        step = self._db.one("SELECT * FROM steps WHERE turn_id = ? ORDER BY seq DESC LIMIT 1", (turn_id,))
        assert step is not None
        return step

    def _calls_made(self, turn_id: int) -> int:
        row = self._db.one(
            "SELECT count(*) AS n FROM steps WHERE turn_id = ? AND kind IN ('assistant', 'discarded')", (turn_id,)
        )
        return row["n"] if row else 0

    def _calls_of(self, step_id: int) -> list[sqlite3.Row]:
        return self._db.all("SELECT * FROM tool_calls WHERE step_id = ? ORDER BY id", (step_id,))

    def _add_step(self, turn_id: int, epoch_id: int, kind: str, content: Any, stop_reason: str | None = None) -> int:
        return self._db.insert(
            "INSERT INTO steps (turn_id, epoch_id, seq, kind, content, stop_reason, created_at) "
            "VALUES (?, ?, (SELECT COALESCE(MAX(seq) + 1, 0) FROM steps WHERE turn_id = ?), ?, ?, ?, ?)",
            (
                turn_id,
                epoch_id,
                turn_id,
                kind,
                json.dumps(content, ensure_ascii=False),
                stop_reason,
                self._db.now_iso(),
            ),
        )

    def _leave_refused_epoch(self, turn_id: int) -> None:
        """The epoch was closed by a refusal of another turn while this one was paused: its history would
        be refused again. A turn without answers of its own starts in a new epoch."""
        self._db.execute(
            "UPDATE turns SET epoch_id = NULL WHERE id = ? "
            "AND epoch_id IN (SELECT id FROM epochs WHERE state = 'closed' AND close_reason IN ('refusal', 'rejected')) "
            "AND NOT EXISTS (SELECT 1 FROM steps WHERE turn_id = turns.id AND kind IN ('assistant', 'discarded'))",
            (turn_id,),
        )

    def _begin(self, turn: sqlite3.Row, epoch: sqlite3.Row) -> None:
        if turn["epoch_id"] is not None:
            return
        if turn["kind"] == "digest":
            now = self._db.now().astimezone(self._zone)
            text = digest_task(self._digests.day_of(turn["id"]), now)
            with self._db.transaction():
                self._db.execute("UPDATE turns SET epoch_id = ? WHERE id = ?", (epoch["id"], turn["id"]))
                self._add_step(turn["id"], epoch["id"], "user", [{"type": "text", "text": text}])
                self._touch(epoch["id"])
            return
        message = self._db.one("SELECT * FROM messages WHERE id = ?", (turn["message_id"],))
        assert message is not None
        content = user_content(
            message["text"],
            now=self._db.now().astimezone(self._zone),
            topic=self._topics.title_of(turn["topic_id"]),
            quote=message["quote"],
            is_forwarded=bool(message["is_forwarded"]),
            is_voice=message["kind"] == "voice",
            replaces=self._replaced_text(message["replaces_id"]),
        )
        with self._db.transaction():
            self._db.execute("UPDATE turns SET epoch_id = ? WHERE id = ?", (epoch["id"], turn["id"]))
            reports = self._actions.take_reports(epoch["id"])
            if reports:
                content.insert(0, {"type": "text", "text": action_results(reports)})
            self._add_step(turn["id"], epoch["id"], "user", content)
            if message["kind"] == "text" and not message["is_forwarded"]:
                # Only what he typed: a quotation, a forwarded text and recognized speech are not his words.
                self._urls.remember(addresses_in(message["text"]), OWNER)
            self._touch(epoch["id"])

    def _replaced_text(self, message_id: int | None) -> str:
        """The wrong transcription the message corrects, if there is one."""
        row = self._db.one("SELECT text FROM messages WHERE id = ?", (message_id,))
        return row["text"] if row else ""

    def _return_to_message(self, turn: sqlite3.Row, epoch: sqlite3.Row) -> None:
        """Other turns wrote to the history while this one was paused: it ends with an answer or a
        question of another turn, and the model has to answer this one."""
        last = self._db.one(
            "SELECT turn_id FROM steps WHERE epoch_id = ? AND kind <> 'discarded' ORDER BY id DESC LIMIT 1", (epoch["id"],)
        )
        if last is None or last["turn_id"] == turn["id"]:
            return
        message = self._db.one("SELECT text, is_forwarded FROM messages WHERE id = ?", (turn["message_id"],))
        reminder = message["text"][:_REMINDER_CHARS] if message else ""
        if message and message["is_forwarded"]:
            reminder = forwarded(reminder)
        text = f"<service_note>Return to this earlier message, its answer was interrupted.</service_note>\n{reminder}"
        self._add_step(turn["id"], epoch["id"], "user", [{"type": "text", "text": text}])

    def _touch(self, epoch_id: int) -> None:
        self._db.execute("UPDATE epochs SET last_used_at = ? WHERE id = ?", (self._db.now_iso(), epoch_id))

    def _save_answer(self, turn: sqlite3.Row, epoch: sqlite3.Row, response: Any) -> None:
        # Blocks go back to the model exactly as they came, empty thinking blocks included.
        content = [block.to_dict(mode="json") for block in response.content]
        kept = bool(content) and response.stop_reason not in _DISCARDED
        tokens = tokens_of(response.usage)
        context = self._context_after(epoch, response.usage, tokens, content)
        offered = {tool["name"] for tool in json.loads(epoch["tools"])}
        with self._db.transaction():
            step_id = self._add_step(
                turn["id"], epoch["id"], "assistant" if kept else "discarded", content, response.stop_reason
            )
            for block in content if kept else []:
                if block["type"] == "tool_use":
                    self._db.execute(
                        "INSERT INTO tool_calls (turn_id, step_id, tool_use_id, name, arguments, read_only, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            turn["id"],
                            step_id,
                            block["id"],
                            block["name"],
                            json.dumps(block["input"], ensure_ascii=False),
                            int(self._registry.is_allowed(block["name"], offered)),
                            self._db.now_iso(),
                        ),
                    )
            self._searches.record(turn["id"], content)
            self._budget.record(
                kind=turn["kind"], model=response.model, tokens=tokens, turn_id=turn["id"], epoch_id=epoch["id"]
            )
            self._db.execute("UPDATE epochs SET context_tokens = ? WHERE id = ?", (context, epoch["id"]))
            self._touch(epoch["id"])
        logger.info("turn %s: stop_reason=%s context=%s", turn["id"], response.stop_reason, context)

    def _context_after(self, epoch: sqlite3.Row, usage: Any, tokens: Tokens, content: list[dict[str, Any]]) -> int:
        """Size of the conversation with a new answer that is not saved yet."""
        if not web_search.is_used(content):
            return tokens.context
        last_pass = last_pass_of(usage)
        if last_pass is not None:
            return last_pass.context
        # Estimated from above: the size before and what has come since then.
        known = self._epochs.get(epoch["id"])["context_tokens"]
        row = self._db.one(
            "SELECT COALESCE(SUM(LENGTH(content)), 0) AS n FROM steps WHERE epoch_id = ? AND kind <> 'discarded' "
            "AND id > (SELECT COALESCE(MAX(id), 0) FROM steps WHERE epoch_id = ? AND kind = 'assistant')",
            (epoch["id"], epoch["id"]),
        )
        chars = (row["n"] if row else 0) + len(json.dumps(content, ensure_ascii=False))
        if not known:
            chars += len(epoch["system_prompt"]) + len(epoch["tools"]) + len(epoch["context"] or "")
        return min(tokens.context, known + chars // _CHARS_PER_TOKEN)

    async def _after_answer(self, turn: sqlite3.Row, epoch: sqlite3.Row, step: sqlite3.Row) -> Outcome | None:
        """What follows a saved answer. None: the model has to be asked again."""
        stop_reason = step["stop_reason"]
        if step["kind"] == "discarded":
            if stop_reason != "refusal":
                return Outcome("failed", reason="empty")
            # What was refused would be refused again: the next turn starts without it.
            self._epochs.close(epoch["id"], "refusal")
            return Outcome("refused")
        calls = self._calls_of(step["id"])
        if calls:
            if stop_reason == "tool_use":
                await self._run_calls(epoch, calls)
            else:
                for call in calls:
                    self._finish_call(call["id"], "rejected", CUT_OFF)
            self._save_results(step)
            if stop_reason in ("tool_use", "max_tokens"):
                return None
        if stop_reason == "pause_turn":
            return None
        if stop_reason == "model_context_window_exceeded":
            self._epochs.close(epoch["id"], "overflow")
        blocks = self._answer_of(step)
        text = _text_of(blocks)
        if not text:
            logger.warning("turn %s: no text, stop_reason=%s", turn["id"], stop_reason)
            return Outcome("failed", reason="empty")
        if stop_reason not in ("end_turn", "stop_sequence"):
            logger.warning("turn %s: the answer is incomplete, stop_reason=%s", turn["id"], stop_reason)
            text += "\n\nОтвет обрезан: он не поместился целиком."
        sources = web_search.sources_of(blocks)
        if sources:
            text += "\n\nИсточники:\n" + "\n".join(f"- {url}" for url in sources)
        return Outcome("answer", text)

    def _answer_of(self, step: sqlite3.Row) -> list[dict[str, Any]]:
        """Blocks of the answer. What follows a `pause_turn` is only the continuation of the paused part."""
        blocks = json.loads(step["content"])
        for earlier in self._db.all(
            "SELECT * FROM steps WHERE turn_id = ? AND seq < ? ORDER BY seq DESC", (step["turn_id"], step["seq"])
        ):
            if earlier["kind"] != "assistant" or earlier["stop_reason"] != "pause_turn":
                break
            blocks = json.loads(earlier["content"]) + blocks
        return blocks

    # -- Tools --

    async def _run_calls(self, epoch: sqlite3.Row, calls: list[sqlite3.Row]) -> None:
        offered = {tool["name"] for tool in json.loads(epoch["tools"])}
        slots = asyncio.Semaphore(PARALLEL_CALLS)

        async def run(call: sqlite3.Row) -> None:
            async with slots:
                await self._run_call(call, offered)

        await asyncio.gather(*(run(call) for call in calls if call["state"] in ("pending", "running")))

    async def _run_call(self, call: sqlite3.Row, offered: set[str]) -> None:
        is_action = self._registry.is_action(call["name"], offered)
        is_local = self._registry.is_local(call["name"], offered)
        # An action is safe to repeat: the call only makes a card, and the card is found by the call's id.
        # So is the memory: what a call has written is found the same way. A command of the shell is not.
        is_repeatable = call["read_only"] or is_action or (is_local and self._registry.is_repeatable(call["name"]))
        if call["state"] == "running" and not is_repeatable:
            self._finish_call(call["id"], "unknown", INTERRUPTED if is_local else UNKNOWN)
            return
        if not is_local and self._digests.is_wrapping_up(call["turn_id"]):
            self._finish_call(call["id"], "rejected", WRAP_UP)
            return
        arguments = json.loads(call["arguments"])
        if not (is_action or is_local or self._registry.is_allowed(call["name"], offered)) or not isinstance(arguments, dict):
            logger.warning("tool call refused: %s", call["name"])
            self._finish_call(call["id"], "rejected", REFUSED)
            return
        self._db.execute("UPDATE tool_calls SET state = 'running' WHERE id = ?", (call["id"],))
        try:
            if is_local:
                result = await self._registry.call_local(
                    call["name"], arguments, key=call["tool_use_id"], turn_id=call["turn_id"]
                )
            elif is_action:
                result = await self._actions.prepare(
                    turn_id=call["turn_id"], key=call["tool_use_id"], tool=call["name"], arguments=arguments
                )
            else:
                result = await self._registry.call(call["name"], arguments)
                result = await self._sandbox.keep_whole(result, call["id"])
        except Exception as error:
            logger.exception("tool call raised: %s", call["name"])
            self._finish_call(call["id"], "failed", f"The call failed: {type(error).__name__}")
            return
        self._finish_call(call["id"], "failed" if result.is_error else "done", result.text)

    def _finish_call(self, call_id: int, state: str, result: str) -> None:
        self._db.execute(
            "UPDATE tool_calls SET state = ?, result = ?, finished_at = ? WHERE id = ?",
            (state, result, self._db.now_iso(), call_id),
        )

    def _save_results(self, step: sqlite3.Row) -> None:
        """All results of one answer in one user message, nothing else in it."""
        content = [
            {
                "type": "tool_result",
                "tool_use_id": call["tool_use_id"],
                "content": call["result"],
                "is_error": call["state"] != "done",
            }
            for call in self._calls_of(step["id"])
        ]
        self._add_step(step["turn_id"], step["epoch_id"], "tool_results", content)

    # -- Model --

    def _request(self, turn: sqlite3.Row, epoch: sqlite3.Row) -> dict[str, Any]:
        cache = cache_control(epoch["kind"])
        request: dict[str, Any] = {
            "model": epoch["model"],
            "max_tokens": MAX_TOKENS,
            "system": [{"type": "text", "text": epoch["system_prompt"], "cache_control": cache}],
            "messages": self._epochs.messages(epoch),
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": self._effort},
            # The breakpoint moves with the end of the conversation.
            "cache_control": cache,
        }
        tools = self._searches.limit(json.loads(epoch["tools"]), turn["id"])
        if tools:
            request["tools"] = tools
            if self._digests.is_wrapping_up(turn["id"]) and self._digests.final_calls_left(turn["id"]) == 1:
                # Nothing would read the results any more: this answer has to be the digest. The change of
                # tool_choice makes the API write the history into the cache again: the price of that guarantee.
                request["tool_choice"] = {"type": "none"}
        return request

    async def _ask(self, turn: sqlite3.Row, epoch: sqlite3.Row, on_text: OnText) -> Any:
        give_up_at = self._db.now() + RETRY_PERIOD
        attempt = broken = 0
        while True:
            retry_after: float | None = None
            request = self._request(turn, epoch)
            try:
                async with asyncio.timeout(_CALL_SECONDS):
                    return await self._stream(turn, epoch, request, on_text)
            except anthropic.APIStatusError as error:
                # 200 is an error event inside a started stream.
                if error.status_code not in (200, 408, 409, 429) and error.status_code < 500:
                    logger.error("the model rejected the request: %s %s", error.status_code, redact(str(error)))
                    raise _ModelRejected("key" if error.status_code in (401, 403) else "rejected") from None
                retry_after = _retry_after(error)
                problem = f"HTTP {error.status_code} {error.type or ''}"
            except (anthropic.APIConnectionError, httpx2.TransportError, TimeoutError) as error:
                problem = type(error).__name__
            except ValueError:
                # Tool arguments the SDK could not parse: ask again, but not for ten minutes.
                broken += 1
                if broken >= _MAX_BROKEN_ANSWERS:
                    raise _ModelRejected("rejected") from None
                problem = "unreadable tool arguments"
            delay = retry_after or _RETRY_SECONDS[min(attempt, len(_RETRY_SECONDS) - 1)]
            attempt += 1
            if self._db.now() + timedelta(seconds=delay) > give_up_at:
                logger.error("the model does not answer: %s", problem)
                raise _Paused("api")
            logger.warning("turn %s: %s, retry in %ss", turn["id"], problem, delay)
            await self._sleep(delay)
            if not (self._digests.may_call(turn["id"]) if turn["kind"] == "digest" else self._budget.allows("dialog")):
                # Broken streams cost money too.
                raise _Paused("budget")

    async def _stream(self, turn: sqlite3.Row, epoch: sqlite3.Row, request: dict[str, Any], on_text: OnText) -> Any:
        async with self._client.messages.stream(**request) as stream:
            started_at = self._db.now()
            try:
                text = ""
                passes = None
                async for event in stream:
                    if event.type == "text":
                        text += event.text
                        on_text(text)
                    elif event.type == "message_delta":
                        passes = getattr(event.usage, "iterations", None)
                message = await stream.get_final_message()
                # The SDK does not carry them over to the message.
                message.usage.iterations = passes
                return message
            except BaseException:
                self._record_unfinished(turn, epoch, stream, started_at)
                raise

    def _record_unfinished(self, turn: sqlite3.Row, epoch: sqlite3.Row, stream: Any, started_at: datetime) -> None:
        """An interrupted answer is billed. The output is reported only at the end of the stream, so
        until then it is estimated from above: by the text and, as thinking may be hidden, by time."""
        try:
            message = stream.current_message_snapshot
        except AssertionError:
            return
        tokens = tokens_of(message.usage)
        blocks = [block.to_dict(mode="json") for block in message.content]
        if message.stop_reason is None:
            written = json.dumps(blocks, ensure_ascii=False)
            seconds = (self._db.now() - started_at).total_seconds()
            estimate = max(len(written) // _CHARS_PER_TOKEN, int(seconds * _OUTPUT_TOKENS_PER_SECOND))
            tokens = replace(
                tokens,
                output=max(tokens.output, min(estimate, MAX_TOKENS)),
                web_searches=max(tokens.web_searches, web_search.count(blocks)),
            )
        with self._db.transaction():
            # The queries have left already, whatever becomes of the answer.
            self._searches.record(turn["id"], blocks)
            self._budget.record(
                kind=turn["kind"], model=message.model, tokens=tokens, turn_id=turn["id"], epoch_id=epoch["id"]
            )


def _text_of(blocks: list[dict[str, Any]]) -> str:
    """The text of an answer. One with sources comes in pieces, cut in the middle of a sentence: neighbours
    are joined as they are, and only something else between them, such as a search, starts a new paragraph."""
    parts = [""]
    for block in blocks:
        if block["type"] == "text":
            parts[-1] += block["text"]
        elif parts[-1]:
            parts.append("")
    return "\n\n".join(part.strip() for part in parts if part.strip())


def _retry_after(error: anthropic.APIStatusError) -> float | None:
    try:
        seconds = float(error.response.headers.get("retry-after") or 0)
    except ValueError:
        return None
    return seconds if seconds > 0 else None
