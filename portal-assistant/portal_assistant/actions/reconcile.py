"""Did an action happen when its answer was lost? The portal is only read here.

The journal of the portal has a row for every call except those of tasks, which are looked at
themselves. Anything short of one finished row that only this action can have left is no answer: the
action stays unknown.
"""
from __future__ import annotations

import html
import json
import logging
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from ..log_redaction import strip_secrets
from ..portal.mcp_client import CALL_SECONDS, ToolResult
from ..portal.tool_registry import ToolRegistry
from ..storage.db import Database, from_iso, to_iso
from .catalog import CATALOG, COMPANY

logger = logging.getLogger(__name__)

# The portal reserves the row before sending a message and writes this until the end of the call.
UNFINISHED = "Delivery not finished"
_JOURNAL_ROWS = 200
_JOURNAL_DAYS = 90
_TASK_ROWS = 200
# A call lives no longer than this, the rest is for the portal to write the row.
_WINDOW = timedelta(seconds=CALL_SECONDS + 60)
# The argument the portal writes into the journal, after a mark of its own.
_TEXT_ARGUMENTS = {"send_message_to_approver": "text", "send_message_to_user": "text", "add_request_comment": "body"}

Row = dict[str, Any]
# (tool, arguments, row): may the row be a trace of such a call?
Match = Callable[[str, dict[str, Any], Row], bool]

Outcome = Literal["effects_pending", "effects_failed", "effects_unknown"]


class PortalUnreadable(Exception):
    """The journal cannot be read now, the question stays open."""


@dataclass(frozen=True)
class Finding:
    state: Literal["done", "failed", "unknown"]
    outcome: Outcome | None = None
    text: str = ""
    portal_action_id: int | None = None


NOTHING = Finding("unknown")


class Reconciler:
    def __init__(self, registry: ToolRegistry, db: Database) -> None:
        self._registry = registry
        self._db = db

    async def find(self, action: sqlite3.Row, now: datetime) -> Finding:
        """The outcome of an action that was sent. Raises PortalUnreadable."""
        arguments = json.loads(action["arguments"])
        since = from_iso(action["sent_at"])
        if CATALOG[action["tool"]].journal is None:
            return await self._find_task(action, arguments)
        rows = await self._journal(action["tool"], arguments, since, now)
        row = self._own_row(action, rows, _is_same_target)
        return await self._read_row(action["tool"], arguments, row) if row is not None else NOTHING

    async def error_of(self, action: sqlite3.Row, portal_action_id: int, now: datetime) -> str:
        """Why the consequences of an executed action failed; empty if the journal does not tell."""
        try:
            rows = await self._journal(action["tool"], json.loads(action["arguments"]), from_iso(action["sent_at"]), now)
        except PortalUnreadable:
            return ""
        return next((str(row.get("error") or "") for row in rows if row.get("id") == portal_action_id), "")

    # -- Whose row it is --

    def _own_row(self, action: sqlite3.Row, rows: list[Row], is_match: Match) -> Row | None:
        """The only row this action can have left, unless another action can have left it as well.

        Call after the rows are read: an action sent meanwhile counts too.
        """
        # A row can only come from a call sent at most one window earlier.
        sent_at = from_iso(action["sent_at"])
        others = self._db.all(
            "SELECT * FROM actions WHERE company = ? AND tool = ? AND id <> ? AND sent_at BETWEEN ? AND ?",
            (action["company"], action["tool"], action["id"], to_iso(sent_at - _WINDOW), to_iso(sent_at + _WINDOW)),
        )
        claimed = {str(other["portal_action_id"]) for other in others if other["portal_action_id"] is not None}
        arguments = json.loads(action["arguments"])
        left = [
            row
            for row in rows
            if str(row.get("id")) not in claimed and _is_during(row, action) and is_match(action["tool"], arguments, row)
        ]
        if len(left) != 1:
            return None
        is_shared = any(
            other["portal_action_id"] is None
            and _is_during(left[0], other)
            and is_match(other["tool"], json.loads(other["arguments"]), left[0])
            for other in others
        )
        return None if is_shared else left[0]

    # -- Journal --

    async def _journal(self, name: str, arguments: dict[str, Any], since: datetime, now: datetime) -> list[dict[str, Any]]:
        tool = CATALOG[name]
        days = min((now - since).days + 2, _JOURNAL_DAYS)
        rows = await self._read(
            "list_assistant_actions", arguments, action=tool.journal, days=days, limit=_JOURNAL_ROWS
        )
        # Tools without a preview have no phase in the journal.
        phase = "" if tool.preview == "service" else "execute"
        return [
            row
            for row in rows
            if row.get("phase", "") == phase and _is_since(row, since) and _is_same_target(name, arguments, row)
        ]

    async def _read_row(self, name: str, arguments: dict[str, Any], row: dict[str, Any]) -> Finding:
        error, row_id = strip_secrets(str(row.get("error") or "")), row.get("id")
        if row.get("result") != "ok":
            if error == UNFINISHED or row.get("result") not in ("error", "limited"):
                return NOTHING
            return Finding("failed", text=error, portal_action_id=row_id)
        if error:
            return Finding("failed", "effects_failed", error, row_id)
        if name == "set_approval_decision":
            # The row is written before the decision goes through: look at the decision itself.
            return Finding("done", portal_action_id=row_id) if await self._is_decided(arguments, row) else NOTHING
        # The journal does not tell whether the consequences have finished.
        return Finding("done", "effects_unknown" if arguments.get("notify") else None, portal_action_id=row_id)

    async def _is_decided(self, arguments: dict[str, Any], row: dict[str, Any]) -> bool:
        requests = await self._read("get_request", arguments, request_id=arguments["request_id"])
        approvals = requests[0].get("approvals") if requests else None
        decision = str(arguments.get("decision")).strip().lower()
        return any(
            item.get("id") == row.get("approval_id") and item.get("decision") == decision for item in approvals or []
        )

    # -- Tasks --

    async def _find_task(self, action: sqlite3.Row, arguments: dict[str, Any]) -> Finding:
        name = action["tool"]
        if name == "create_task":
            tasks = await self._read("list_my_tasks", arguments, limit=_TASK_ROWS)
            return Finding("done") if self._own_row(action, tasks, _is_created_task) is not None else NOTHING
        result = await self._call("get_task", arguments, task_id=arguments["task_id"])
        if result.error is not None:
            is_gone = "not found" in result.error and name == "delete_task"
            return Finding("done") if is_gone else NOTHING
        task = result.values[0] if result.values and isinstance(result.values[0], dict) else {}
        if name == "add_task_comment":
            comments = [{**item, "task_id": arguments["task_id"]} for item in task.get("comments") or []]
            return Finding("done") if self._own_row(action, comments, _is_task_comment) is not None else NOTHING
        if name == "update_task_status":
            return Finding("done") if task.get("status") == arguments.get("new_status") else NOTHING
        if name == "edit_task":
            wanted = {key: str(arguments[key]).strip() for key in ("title", "description", "assignee_id") if arguments.get(key)}
            is_same = all(str(task.get(key)).strip() == value for key, value in wanted.items())
            return Finding("done") if is_same else NOTHING
        return NOTHING

    # -- Reading --

    async def _call(self, tool: str, arguments: dict[str, Any], **own: Any) -> ToolResult:
        result = await self._registry.call(tool, {COMPANY: arguments[COMPANY], **own})
        if result.is_outage:
            raise PortalUnreadable(strip_secrets(result.text))
        return result

    async def _read(self, tool: str, arguments: dict[str, Any], **own: Any) -> list[dict[str, Any]]:
        """Rows of the answer; none if the portal refuses to show them."""
        result = await self._call(tool, arguments, **own)
        if result.error is not None:
            logger.warning("%s is refused: %s", tool, strip_secrets(result.error))
            return []
        return [item for item in result.values if isinstance(item, dict)]


def _is_since(row: dict[str, Any], since: datetime) -> bool:
    try:
        moment = from_iso(str(row.get("created_at")))
    except ValueError:
        return False
    return moment.tzinfo is not None and moment >= since


def _is_during(row: Row, action: sqlite3.Row) -> bool:
    """Was the row written while the call of the action could run?"""
    sent_at, finished_at = action["sent_at"], action["finished_at"]
    end = from_iso(sent_at) + _WINDOW
    # An answer has ended the call. An outcome found later has the time of sending here.
    if action["state"] in ("done", "failed") and finished_at and finished_at > sent_at:
        end = min(end, from_iso(finished_at))
    return _is_since(row, from_iso(sent_at)) and from_iso(str(row["created_at"])) <= end


def _is_created_task(tool: str, arguments: dict[str, Any], row: Row) -> bool:
    is_title = row.get("title") == str(arguments.get("title")).strip()
    return is_title and str(row.get("assignee_id")) == str(arguments.get("assignee_id"))


def _is_task_comment(tool: str, arguments: dict[str, Any], row: Row) -> bool:
    is_task = str(row.get("task_id")) == str(arguments.get("task_id"))
    return is_task and row.get("body") == str(arguments.get("body")).strip()


def _is_same_target(tool: str, arguments: dict[str, Any], row: dict[str, Any]) -> bool:
    if tool == "undo_assistant_action":
        # The target is the request of the undone action, its number is in the text.
        match = re.match(r"undo_of=(\d+)(?:;|$)", str(row.get("text") or ""))
        return match is not None and match[1] == str(arguments.get("action_id"))
    text = str(row.get("text") or "")
    if text and tool in _TEXT_ARGUMENTS:
        # Messages are written there escaped, comments as they are. A call refused early has no text.
        own = str(arguments.get(_TEXT_ARGUMENTS[tool])).strip()
        if not text.endswith((own, html.escape(own))):
            return False
    return all(str(row.get(column)) == str(arguments.get(name)) for name, column in CATALOG[tool].target.items())
