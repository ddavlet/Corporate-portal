"""Actions in the portal: the model prepares them, the owner starts them with a button.

  pending -> executing -> done | failed | unknown,  pending -> cancelled

The press moves an action to `executing` in the transaction of its update; the request goes out after
the commit, with the arguments from the database, and at most once: if its answer is lost, the
outcome is looked up in the journal of the portal (reconcile.py) and nothing is sent again.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
from collections.abc import Coroutine, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ..config import TIMEZONE
from ..log_redaction import strip_secrets
from ..portal.mcp_client import ToolResult, cut
from ..portal.tool_registry import ToolRegistry
from ..storage.db import Database, from_iso, to_iso
from .cards import NOT_CHOSEN, Cards, can_undo, new_nonce
from .catalog import CATALOG, COMPANY, OPEN_PAGE, request_id_of
from .previews import PAYMENT_WITHOUT_EXPENSE, Body, Preview, PreviewError, Previews, blocked_reason
from .reconcile import Finding, PortalUnreadable, Reconciler
from .texts import refusal

logger = logging.getLogger(__name__)

MAX_PENDING = 10
RECHECK_SECONDS = 60
_REPORT_PERIOD = timedelta(hours=24)
# The token must live until the portal reads it.
_TOKEN_MARGIN = timedelta(seconds=10)

_COMPANY_RE = re.compile(r"(?=.*[a-z])[a-z0-9-]+")
# Nothing was changed: the token does not fit any more, a fresh preview tells whether the change does.
_STALE_TOKEN = ("confirm_token_expired", "confirm_token_stale", "confirm_token_invalid", "confirm_token_missing")
# The portal may have done something before it failed.
_UNCLEAR = ("Unexpected error", "confirm_token_used")
# The portal refuses the consequences of this status, not the status itself.
_ONLY_QUIET = "status_inconsistent_with_approvals"

WAITS = "Prepared, not executed: the card waits for the owner's button."
_BLOCKED_NOTES = {
    PAYMENT_WITHOUT_EXPENSE: "The card has no execute button: this approves a payment, but the request has no expense "
    "number. The owner has to add it or to decide in the portal.",
}
_BLOCKED_NOTE = (
    "The card has no execute button: the portal did not tell whether this step is a payment. The owner has to decide "
    "in the portal."
)


@dataclass(frozen=True)
class Report:
    """What the model is told about an action with the next message of the owner."""

    action_id: int
    company: str
    tool: str
    subject: str
    result: str
    text: str


class Actions:
    def __init__(self, db: Database, registry: ToolRegistry, cards: Cards) -> None:
        self._db = db
        self._registry = registry
        self._cards = cards
        self._previews = Previews(registry)
        self._reconciler = Reconciler(registry, db)
        # Actions a task of this process works on.
        self._busy: set[int] = set()

    # -- Preparing: calls of the model --

    async def prepare(self, *, turn_id: int, key: str, tool: str, arguments: Body) -> ToolResult:
        """Make a card for a call of a writing tool. A repeated call with the same key finds its card."""
        existing = self._db.one("SELECT id FROM actions WHERE idempotency_key = ?", (key,))
        if existing is not None:
            return self._prepared(existing["id"])
        turn = self._db.one("SELECT kind, topic_id FROM turns WHERE id = ?", (turn_id,))
        assert turn is not None
        problem = self._problem(turn["kind"], tool, arguments)
        if problem:
            return ToolResult(problem, True)
        try:
            variants = await self._variants(tool, arguments)
        except PreviewError as error:
            return ToolResult(f"No card was made, nothing was executed. {error.text}", True)
        with self._db.transaction():
            if self._is_stopped(turn_id):
                return ToolResult("No card was made: the owner has stopped this turn.", True)
            if self._pending_count() >= MAX_PENDING:
                return ToolResult(too_many(), True)
            undo_of = self._undone_action(arguments) if tool == "undo_assistant_action" else None
            action_id = self._insert(turn_id, key, tool, variants, undo_of=undo_of)
            self._cards.open(action_id, turn["topic_id"])
        return self._prepared(action_id)

    def _problem(self, turn_kind: str, tool: str, arguments: Body) -> str | None:
        if turn_kind == "digest":
            return "Actions are not available in a digest. Nothing was executed."
        known = {*CATALOG[tool].params, COMPANY}
        extra = sorted(name for name in arguments if name not in known)
        if extra:
            return (
                f"The call was not executed: {', '.join(extra)} cannot be passed here. The confirmation belongs to the "
                f"owner. Allowed: {', '.join(sorted(known))}."
            )
        if not _COMPANY_RE.fullmatch(str(arguments.get(COMPANY) or "")):
            return "The call was not executed: pass company as its subdomain, see list_my_companies."
        missing = [name for name in self._registry.required(tool) if name in known and name not in arguments]
        if missing:
            return f"The call was not executed: {', '.join(missing)} is required."
        return too_many() if self._pending_count() >= MAX_PENDING else None

    def _is_stopped(self, turn_id: int) -> bool:
        return self._db.one("SELECT 1 FROM turns WHERE id = ? AND stop_requested = 1", (turn_id,)) is not None

    def _pending_count(self) -> int:
        row = self._db.one("SELECT count(DISTINCT variant_group) AS n FROM actions WHERE state = 'pending'")
        return row["n"] if row else 0

    def _undone_action(self, arguments: Body) -> int | None:
        row = self._db.one(
            "SELECT id FROM actions WHERE portal_action_id = ? AND company = ? ORDER BY id DESC LIMIT 1",
            (str(arguments.get("action_id")), arguments[COMPANY]),
        )
        return row["id"] if row else None

    async def _variants(self, tool: str, arguments: Body) -> list[tuple[Body, Preview]]:
        """Arguments as they will be sent, with their previews. A status change with consequences has two."""
        if tool == "set_approval_decision":
            # Without notify the decision is only a row in the database: nobody gets a card of the next step.
            arguments = {**arguments, "notify": True}
        if tool != "set_request_status":
            return [(arguments, await self._previews.make(tool, arguments))]
        full, quiet = {**arguments, "notify": True}, {**arguments, "notify": False}
        try:
            preview = await self._previews.make(tool, full)
        except PreviewError as error:
            if error.temporary or not error.text.startswith(_ONLY_QUIET):
                raise
            return [(quiet, await self._previews.make(tool, quiet))]
        if not preview.body.get("notify_effects"):
            return [(full, preview)]
        return [(full, preview), (quiet, await self._previews.make(tool, quiet))]

    def _insert(
        self, turn_id: int | None, key: str, tool: str, variants: Sequence[tuple[Body, Preview]], *, undo_of: int | None
    ) -> int:
        """Rows of one card. Returns the first one, its number is the number of the card."""
        ids = [
            self._db.insert(
                "INSERT INTO actions (turn_id, company, tool, arguments, preview, preview_hash, confirm_token, expires_at, "
                "nonce, variant_group, idempotency_key, undo_of, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    turn_id,
                    arguments[COMPANY],
                    tool,
                    json.dumps(arguments, ensure_ascii=False),
                    _dump(preview.body),
                    preview.hash,
                    preview.token,
                    preview.expires_at,
                    new_nonce(),
                    key,
                    key if index == 0 else f"{key}#{index + 1}",
                    undo_of,
                    self._db.now_iso(),
                ),
            )
            for index, (arguments, preview) in enumerate(variants)
        ]
        return ids[0]

    def _prepared(self, action_id: int) -> ToolResult:
        """What the model sees of a card: never the token."""
        group = self._cards.group_of(action_id)
        first = group[0]
        answer: Body = {"status": WAITS, "action": first["id"], "preview": json.loads(first["preview"])}
        if first["state"] != "pending":
            answer["status"] = "The card for this call has already been closed."
        blocked = blocked_reason(first["tool"], json.loads(first["arguments"]), answer["preview"])
        if blocked:
            answer["warning"] = _BLOCKED_NOTES.get(blocked, _BLOCKED_NOTE)
        if len(group) > 1:
            quiet = json.loads(group[1]["preview"])
            answer["choice"] = "The owner chooses on the card: with the consequences (notify_effects) or only the status."
            answer["only_status"] = {key: quiet[key] for key in ("side_effects", "warnings") if key in quiet}
        elif json.loads(first["arguments"]).get("notify") is False:
            answer["note"] = (
                "The portal refuses this status with its consequences because the approvals lead to another status. "
                "The card changes only the status: no cards or notifications are sent."
            )
        return ToolResult(cut(strip_secrets(json.dumps(answer, ensure_ascii=False, default=str))))

    # -- Buttons: call inside the transaction of the update --

    def find(self, action_id: int, nonce: str) -> sqlite3.Row | None:
        """The action of a button of the current version of its card."""
        return self._db.one("SELECT * FROM actions WHERE id = ? AND nonce = ?", (action_id, nonce))

    def press(self, action: sqlite3.Row) -> bool:
        """The owner's consent. execute() has to follow the commit."""
        if blocked_reason(action["tool"], json.loads(action["arguments"]), json.loads(action["preview"])):
            return False
        now = self._db.now_iso()
        pressed = self._db.execute(
            "UPDATE actions SET state = 'executing', started_at = ?, sent_at = NULL, outcome = NULL "
            "WHERE id = ? AND nonce = ? AND state = 'pending'",
            (now, action["id"], action["nonce"]),
        )
        if pressed.rowcount != 1:
            return False
        self._db.execute(
            "UPDATE actions SET state = 'cancelled', outcome = 'other_variant', confirm_token = NULL, finished_at = ? "
            "WHERE variant_group = ? AND id <> ? AND state = 'pending'",
            (now, action["variant_group"], action["id"]),
        )
        self._cards.show(action["id"])
        return True

    def cancel(self, action: sqlite3.Row, *, to_change: bool = False) -> bool:
        return self._close_card(action, "change" if to_change else None)

    def withdraw(self, turn_id: int) -> tuple[int, list[sqlite3.Row]]:
        """The owner corrects the message of the turn: close its cards that wait. Returns their number and
        the actions that were pressed already: those stay. A card that undoes an action is the owner's own
        wish and stays too."""
        actions = self._db.all(
            "SELECT * FROM actions WHERE turn_id = ? AND idempotency_key NOT LIKE 'undo:%' ORDER BY id", (turn_id,)
        )
        # The first variant closes the whole card.
        closed = sum(self._close_card(action, "corrected") for action in actions if action["state"] == "pending")
        # An allowed web address has changed nothing.
        return closed, [
            action for action in actions if action["state"] in ("executing", "done", "unknown") and action["tool"] != OPEN_PAGE
        ]

    def _close_card(self, action: sqlite3.Row, outcome: str | None) -> bool:
        closed = self._db.execute(
            "UPDATE actions SET state = 'cancelled', outcome = ?, confirm_token = NULL, finished_at = ? "
            "WHERE variant_group = ? AND state = 'pending'",
            (outcome, self._db.now_iso(), action["variant_group"]),
        )
        if not closed.rowcount:
            return False
        self._cards.show(action["id"])
        return True

    def _is_corrected(self, action: sqlite3.Row) -> bool:
        """The owner has rejected the message of the card while the action was pressed, see withdraw()."""
        rejected = self._db.one(
            "SELECT 1 FROM turns t JOIN messages m ON m.id = t.message_id WHERE t.id = ? AND m.is_replaced = 1",
            (action["turn_id"],),
        )
        return rejected is not None and not action["idempotency_key"].startswith("undo:")

    def _show_reopened(self, action: sqlite3.Row, notice: str, *, can_refresh: bool = False) -> None:
        """The card waits again, unless it must not wait any more."""
        if self._is_corrected(action):
            self._close_card(action, "corrected")
        else:
            self._cards.show(action["id"], notice=notice, can_refresh=can_refresh)

    # -- Execution --

    def execute(self, action_id: int) -> Coroutine[Any, Any, None]:
        """Call right after the commit of press(): from this moment settle() leaves the action alone."""
        self._busy.add(action_id)
        return self._execute(action_id)

    async def _execute(self, action_id: int) -> None:
        try:
            if await self._refresh_consent(action_id) and await self._send(action_id):
                await self._look_up(action_id)
        except Exception:
            # settle() asks the journal, or gives the card back if nothing was sent.
            logger.exception("action %s failed", action_id)
        finally:
            self._busy.discard(action_id)

    async def _refresh_consent(self, action_id: int) -> bool:
        """Is what the owner saw still true? A token that lives proves it, otherwise the preview is made again."""
        action = self._action(action_id)
        tool = CATALOG[action["tool"]]
        if tool.preview == "service" and not tool.is_rechecked:
            return True
        if tool.preview == "token" and self._has_token(action):
            return True
        return await self._renew(action)

    def _has_token(self, action: sqlite3.Row) -> bool:
        if not action["confirm_token"]:
            return False
        try:
            return from_iso(action["expires_at"] or "") > self._db.now() + _TOKEN_MARGIN
        except (TypeError, ValueError):
            # An unknown form of the time: the portal checks the token itself.
            return True

    async def _renew(self, action: sqlite3.Row) -> bool:
        """The same preview: go on with its token. Another one: the owner has to see it."""
        try:
            preview = await self._previews.make(action["tool"], json.loads(action["arguments"]))
        except PreviewError as error:
            if error.temporary:
                self._give_back(action, "⚠️ Портал не ответил, ничего не изменилось. Нажмите ещё раз или обновите.")
            else:
                self._finish(action, Finding("failed", text=error.text))
            return False
        if preview.hash == action["preview_hash"]:
            self._db.execute(
                "UPDATE actions SET confirm_token = ?, expires_at = ? WHERE id = ?",
                (preview.token, preview.expires_at, action["id"]),
            )
            return True
        # The other variant shows the same data: without a fresh preview it must not come back.
        others = await self._fresh_others(action)
        with self._db.transaction():
            if not self._reopen(action["id"]):
                return False
            self._save_preview(action["id"], preview)
            self._db.execute(
                "UPDATE actions SET outcome = 'stale_variant' WHERE variant_group = ? AND outcome = 'other_variant'",
                (action["variant_group"],),
            )
            for other_id, other in others:
                self._save_preview(other_id, other)
                self._reopen(other_id)
            self._show_reopened(action, "⚠️ Данные изменились, ничего не выполнено. Проверьте карточку ещё раз.")
        return False

    async def _fresh_others(self, action: sqlite3.Row) -> list[tuple[int, Preview]]:
        fresh = []
        for other in self._cards.group_of(action["id"]):
            if other["outcome"] not in NOT_CHOSEN:
                continue
            try:
                fresh.append((other["id"], await self._previews.make(other["tool"], json.loads(other["arguments"]))))
            except PreviewError as error:
                logger.warning("no preview of the other variant of action %s: %s", action["id"], error.text)
        return fresh

    def _save_preview(self, action_id: int, preview: Preview) -> None:
        self._db.execute(
            "UPDATE actions SET preview = ?, preview_hash = ?, confirm_token = ?, expires_at = ? WHERE id = ?",
            (_dump(preview.body), preview.hash, preview.token, preview.expires_at, action_id),
        )

    def _reopen(self, action_id: int) -> bool:
        """Back to waiting: a pressed action that was not sent, or a variant the owner did not choose."""
        reopened = self._db.execute(
            "UPDATE actions SET state = 'pending', outcome = NULL, started_at = NULL, sent_at = NULL, finished_at = NULL "
            "WHERE id = ? AND ((state = 'executing' AND sent_at IS NULL) "
            "OR (state = 'cancelled' AND outcome IN ('other_variant', 'stale_variant')))",
            (action_id,),
        )
        return reopened.rowcount == 1

    def _give_back(self, action: sqlite3.Row, notice: str) -> None:
        with self._db.transaction():
            if not self._reopen(action["id"]):
                return
            for row in self._cards.group_of(action["id"]):
                if row["outcome"] == "other_variant":
                    self._reopen(row["id"])
            self._show_reopened(action, notice, can_refresh=True)

    async def _send(self, action_id: int, *, is_repeated: bool = False) -> bool:
        """The only place that changes the portal. True: the answer is lost, look the outcome up."""
        action = self._action(action_id)
        tool = CATALOG[action["tool"]]
        arguments = json.loads(action["arguments"])
        if tool.preview != "service":
            # The default of the portal is a preview.
            arguments["dry_run"] = False
        if tool.preview == "token":
            arguments["confirm_token"] = action["confirm_token"]
        # From here on the action may have happened, whatever becomes of this process.
        self._db.execute("UPDATE actions SET sent_at = ? WHERE id = ?", (self._db.now_iso(), action_id))
        result = await self._registry.call(tool.name, arguments)
        if result.is_unknown:
            return True
        error = result.error
        if error is None:
            return await self._save_answer(action, result)
        if tool.preview == "token" and error.startswith(_STALE_TOKEN) and not is_repeated:
            # The portal refused before any change.
            self._db.execute("UPDATE actions SET sent_at = NULL WHERE id = ?", (action_id,))
            return await self._renew(action) and await self._send(action_id, is_repeated=True)
        if error.startswith(_UNCLEAR):
            return True
        self._finish(action, Finding("failed", text=error))
        return False

    async def _save_answer(self, action: sqlite3.Row, result: ToolResult) -> bool:
        values = result.values
        answer = values[0] if len(values) == 1 and isinstance(values[0], dict) else None
        if answer is None or answer.get("mode") == "preview" or answer.get("ok") is False:
            # Not the form of a success: the journal decides.
            return True
        if answer.get("error"):
            self._finish(action, Finding("failed", text=str(answer["error"])))
            return False
        number = answer.get("action_id")
        effects = answer.get("effects_state")
        if effects == "failed":
            text = ""
            if isinstance(number, int):
                text = await self._reconciler.error_of(self._action(action["id"]), number, self._db.now())
            self._finish(action, Finding("failed", "effects_failed", text or "последствия завершились ошибкой", number))
            return False
        outcome = "effects_pending" if effects == "pending" else "queued" if answer.get("status") == "queued" else None
        self._finish(action, Finding("done", outcome, portal_action_id=number))
        return False

    def _finish(self, action: sqlite3.Row, finding: Finding, *, finished_at: str | None = None) -> None:
        """The outcome; the token is of no use any more."""
        with self._db.transaction():
            self._db.execute(
                "UPDATE actions SET state = ?, outcome = ?, result = ?, portal_action_id = ?, confirm_token = NULL, "
                "finished_at = ? WHERE id = ? AND state IN ('executing', 'unknown')",
                (
                    finding.state,
                    finding.outcome,
                    strip_secrets(finding.text),
                    str(finding.portal_action_id) if finding.portal_action_id is not None else None,
                    finished_at or self._db.now_iso(),
                    action["id"],
                ),
            )
            self._cards.show(action["id"])
            if action["undo_of"] is not None:
                # Its button "undo" depends on this action.
                self._cards.show(action["undo_of"])
        logger.info("action %s: %s %s", action["id"], finding.state, finding.outcome or "")

    # -- Lost answers --

    async def _look_up(self, action_id: int) -> None:
        action = self._action(action_id)
        try:
            finding = await self._reconciler.find(action, self._db.now())
        except PortalUnreadable as error:
            logger.warning("the outcome of action %s is not known yet: %s", action_id, error)
            if action["outcome"] != "checking":
                with self._db.transaction():
                    checking = self._db.execute(
                        "UPDATE actions SET outcome = 'checking' WHERE id = ? AND state = 'executing'", (action_id,)
                    )
                    if checking.rowcount:
                        self._cards.show(action_id)
            return
        self._finish(action, finding, finished_at=action["sent_at"] if finding.state == "done" else None)

    async def settle(self) -> None:
        """Actions left in `executing` by a restart or by an outage of the portal."""
        for row in self._db.all("SELECT id FROM actions WHERE state = 'executing' ORDER BY id"):
            if row["id"] in self._busy:
                continue
            # The list is old by now: the action may have finished while the previous one was looked up.
            action = self._action(row["id"])
            if action["state"] != "executing":
                continue
            self._busy.add(action["id"])
            try:
                if action["sent_at"] is None:
                    self._give_back(action, "⚠️ До портала запрос не дошёл, ничего не изменилось. Нажмите ещё раз.")
                else:
                    await self._look_up(action["id"])
            finally:
                self._busy.discard(action["id"])

    async def run(self) -> None:
        while True:
            await self.settle()
            await asyncio.sleep(RECHECK_SECONDS)

    async def check_again(self, action_id: int) -> None:
        """The button of an unknown outcome. Only reads."""
        action = self._action(action_id)
        if action["state"] != "unknown" or action_id in self._busy:
            return
        self._busy.add(action_id)
        try:
            finding = await self._reconciler.find(action, self._db.now())
            notice = "подтверждения по-прежнему нет."
        except PortalUnreadable:
            finding, notice = Finding("unknown"), "портал сейчас не отвечает."
        finally:
            self._busy.discard(action_id)
        if finding.state != "unknown":
            self._finish(action, finding, finished_at=action["sent_at"] if finding.state == "done" else None)
            return
        with self._db.transaction():
            now = self._db.now().astimezone(ZoneInfo(TIMEZONE))
            self._cards.show(action_id, notice=f"Проверил в {now:%H:%M}: {notice}")

    # -- Refresh and undo --

    async def refresh(self, action_id: int) -> None:
        """A new preview for a waiting card. A variant the portal refuses leaves it, if the other one stays."""
        group = [row for row in self._cards.group_of(action_id) if row["state"] == "pending"]
        fresh: list[tuple[int, Preview]] = []
        refused: list[int] = []
        failure: PreviewError | None = None
        for row in group:
            try:
                fresh.append((row["id"], await self._previews.make(row["tool"], json.loads(row["arguments"]))))
            except PreviewError as error:
                failure = error
                if error.temporary:
                    # Both variants are on one card: old data must not mix with fresh ones.
                    fresh = []
                    break
                refused.append(row["id"])
        can_refresh = failure is not None and not fresh
        notice = ""
        if failure is not None:
            problem = "Обновить не получилось" if can_refresh else "Один из вариантов больше недоступен"
            notice = f"⚠️ {problem}: {refusal(failure.text)}"
        with self._db.transaction():
            # Another button may have been pressed meanwhile: its version of the card stays.
            if not group or any(self.find(row["id"], row["nonce"]) is None for row in group):
                return
            for row_id, preview in fresh:
                self._save_preview(row_id, preview)
            for row_id in refused if fresh else []:
                self._db.execute(
                    "UPDATE actions SET state = 'cancelled', outcome = 'stale_variant', confirm_token = NULL, "
                    "finished_at = ? WHERE id = ? AND state = 'pending'",
                    (self._db.now_iso(), row_id),
                )
            self._cards.show(group[0]["id"], notice=notice, can_refresh=can_refresh)

    def undo_exists(self, action_id: int) -> bool:
        """An undo that waits, runs, is done or has no answer: a second one is not made."""
        row = self._db.one(
            "SELECT 1 FROM actions WHERE undo_of = ? AND state IN ('pending', 'executing', 'done', 'unknown')", (action_id,)
        )
        return row is not None

    async def prepare_undo(self, action_id: int) -> None:
        """A new card that takes the action back: it needs its own press."""
        action = self._action(action_id)
        tool = CATALOG[action["tool"]].undo
        if tool is None or not can_undo(action):
            return
        arguments: Body = {COMPANY: action["company"], "reason": "Владелец отменяет действие помощника"}
        if tool == "unlink_expense":
            arguments["request_id"] = json.loads(action["arguments"])["request_id"]
        else:
            arguments["action_id"] = int(action["portal_action_id"])
        try:
            preview = await self._previews.make(tool, arguments)
        except PreviewError as error:
            with self._db.transaction():
                self._cards.show(action_id, notice=f"⚠️ Отменить не получилось: {refusal(error.text)}")
            return
        with self._db.transaction():
            if self.undo_exists(action_id):
                return
            made = self._db.one("SELECT count(*) AS n FROM actions WHERE undo_of = ?", (action_id,))
            key = f"undo:{action_id}:{made['n'] + 1 if made else 1}"
            undo_id = self._insert(action["turn_id"], key, tool, [(arguments, preview)], undo_of=action_id)
            self._cards.open(undo_id, self._cards.topic_of(action_id))

    # -- Reports for the model --

    def take_reports(self, epoch_id: int) -> list[Report]:
        """What changed since the last message of the epoch; call in the transaction that saves the message.

        The first message of an epoch also gets the cards that still wait: their calls are in the history
        of another epoch.
        """
        is_first = self._db.one("SELECT 1 FROM steps WHERE epoch_id = ?", (epoch_id,)) is None
        states = "'done', 'failed', 'unknown', 'cancelled'" + (", 'pending', 'executing'" if is_first else "")
        rows = self._db.all(
            f"SELECT a.* FROM actions a JOIN epochs e ON e.id = ? "
            f"LEFT JOIN action_reports r ON r.epoch_id = e.id AND r.action_id = a.id "
            f"WHERE a.state IN ({states}) AND COALESCE(a.outcome, '') NOT IN ('other_variant', 'stale_variant') "
            "AND (r.state IS NULL OR r.state <> a.state) "
            # An open action is told whatever its age; a closed one if it is fresh or closed during the epoch.
            "AND (a.finished_at IS NULL OR a.finished_at >= MIN(?, e.opened_at) OR r.state IS NOT NULL) ORDER BY a.id",
            (epoch_id, to_iso(self._db.now() - _REPORT_PERIOD)),
        )
        told: set[str] = set()
        reports = []
        for row in rows:
            self._db.execute(
                "INSERT INTO action_reports (epoch_id, action_id, state, created_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (epoch_id, action_id) DO UPDATE SET state = excluded.state, created_at = excluded.created_at",
                (epoch_id, row["id"], row["state"], self._db.now_iso()),
            )
            # Two variants that wait or were cancelled together are one card.
            if row["variant_group"] in told:
                continue
            told.add(row["variant_group"])
            reports.append(_report(row, self._cards.group_of(row["id"])[0]["id"]))
        return reports

    def _action(self, action_id: int) -> sqlite3.Row:
        row = self._db.one("SELECT * FROM actions WHERE id = ?", (action_id,))
        assert row is not None
        return row


_RESULTS = {
    "pending": "still waits for the owner's button",
    "executing": "is being executed, the result is not known yet",
    "done": "executed",
    "failed": "not executed",
    "unknown": "the outcome is unknown, it is not repeated",
    "cancelled": "cancelled by the owner, nothing was changed",
}
_OUTCOMES = {
    "change": "the owner closed the card because he wants to change it; nothing was changed",
    "corrected": "closed because the owner corrected the voice message it came from; nothing was changed",
    "effects_pending": "executed, its consequences are still running",
    "effects_unknown": "executed, but it is unknown whether its consequences have finished",
    "effects_failed": "the consequences failed: check the state of the request before you say anything",
    "queued": "accepted, the message will be delivered later",
    "page_allowed": "the owner allowed this address, the page is not opened yet: call open_page with exactly this address",
    "page_refused": "the owner refused to open this address: do not ask for it again unless he wants it",
}


def _report(row: sqlite3.Row, number: int) -> Report:
    arguments = json.loads(row["arguments"])
    result = _OUTCOMES.get(row["outcome"] or "", _RESULTS[row["state"]])
    text = arguments["url"] if row["tool"] == OPEN_PAGE else row["result"] or ""
    return Report(number, row["company"], row["tool"], str(request_id_of(arguments) or ""), result, text)


def too_many() -> str:
    return (
        f"No card was made: {MAX_PENDING} cards already wait for the owner. Ask him to press or to cancel the old ones "
        "(/decisions shows them)."
    )


def _dump(body: Body) -> str:
    return json.dumps(body, ensure_ascii=False, default=str)
