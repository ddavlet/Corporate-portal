"""The card of a web address the service does not know: the owner allows this one address or refuses.

It is an action without the portal and lives in the same tables: the buttons, a restart and the report to
the model with the next message work as for the others. The press only makes the address known, see
sandbox/url_policy.py; the model then opens it with a new call.
"""
from __future__ import annotations

import json
import sqlite3

from ..portal.mcp_client import ToolResult
from ..sandbox.url_policy import BUTTON, UrlPolicy
from ..storage.db import Database
from .cards import Cards, new_nonce
from .catalog import OPEN_PAGE
from .service import MAX_PENDING, too_many

ALLOWED, REFUSED = "page_allowed", "page_refused"

_WAITS = (
    "Not opened yet: this address is neither in a message the owner typed, nor among the results of the search, nor a link "
    "of an opened page. A card with the full address waits for his button. Tell him so and do not call the tool for it "
    "again until <action_results> says that he allowed it."
)


class PageCards:
    def __init__(self, db: Database, cards: Cards, urls: UrlPolicy) -> None:
        self._db = db
        self._cards = cards
        self._urls = urls

    def ask(self, address: str, *, key: str, turn_id: int) -> ToolResult:
        """`address` in its normal form. The same call after a restart, or the same address, finds its card."""
        arguments = json.dumps({"url": address}, ensure_ascii=False)
        waiting = self._db.one(
            "SELECT 1 FROM actions WHERE idempotency_key = ? OR (tool = ? AND arguments = ? AND state = 'pending')",
            (key, OPEN_PAGE, arguments),
        )
        if waiting is not None:
            return ToolResult(_WAITS)
        turn = self._db.one("SELECT topic_id, stop_requested FROM turns WHERE id = ?", (turn_id,))
        assert turn is not None
        if turn["stop_requested"]:
            return ToolResult("No card was made: the owner has stopped this turn.", True)
        with self._db.transaction():
            pending = self._db.one("SELECT count(DISTINCT variant_group) AS n FROM actions WHERE state = 'pending'")
            if pending and pending["n"] >= MAX_PENDING:
                return ToolResult(too_many(), True)
            action_id = self._db.insert(
                "INSERT INTO actions (turn_id, company, tool, arguments, preview, nonce, variant_group, idempotency_key, "
                "created_at) VALUES (?, '', ?, ?, '{}', ?, ?, ?, ?)",
                (turn_id, OPEN_PAGE, arguments, new_nonce(), key, key, self._db.now_iso()),
            )
            self._cards.open(action_id, turn["topic_id"])
        return ToolResult(_WAITS)

    # -- Buttons: call inside the transaction of the update --

    def allow(self, action: sqlite3.Row) -> bool:
        if not self._close(action, "done", ALLOWED):
            return False
        self._urls.remember([json.loads(action["arguments"])["url"]], BUTTON)
        return True

    def refuse(self, action: sqlite3.Row) -> bool:
        return self._close(action, "cancelled", REFUSED)

    def _close(self, action: sqlite3.Row, state: str, outcome: str) -> bool:
        now = self._db.now_iso()
        closed = self._db.execute(
            "UPDATE actions SET state = ?, outcome = ?, started_at = ?, finished_at = ? "
            "WHERE id = ? AND nonce = ? AND state = 'pending'",
            (state, outcome, now, now, action["id"], action["nonce"]),
        )
        if closed.rowcount != 1:
            return False
        self._cards.show(action["id"])
        return True
