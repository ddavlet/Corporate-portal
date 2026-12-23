"""Runs of the digest: rows of `digest_runs` and the limits of a run.

A run is a turn of kind `digest`. The loop asks here how far it may go, the queue closes the run in the
transaction that ends the turn. A run never waits for the owner: short of money or steps it finishes.
"""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta

from ..agent.budget import Budget
from ..agent.pricing import MICROS
from ..memory.service import DIGEST, Memory
from ..storage.db import Database, from_iso, to_iso

AUTO, MANUAL = "auto", "manual"

MAX_CALLS = 60
# With less than this the checks end and the digest is written.
WRAP_UP_LEFT = MICROS // 2
FINAL_CALLS = 3
RETRY_PERIOD = timedelta(minutes=10)
GIVE_UP_AFTER = timedelta(hours=3)


class Digests:
    def __init__(self, db: Database, budget: Budget, memory: Memory) -> None:
        self._db = db
        self._budget = budget
        self._memory = memory

    # -- Runs --

    def is_busy(self) -> bool:
        """A digest waits, is being made or is paused."""
        turn = self._db.one("SELECT 1 FROM turns WHERE kind = 'digest' AND state IN ('queued', 'running', 'paused')")
        return turn is not None

    def has_auto(self, day: date) -> bool:
        run = self._db.one("SELECT 1 FROM digest_runs WHERE trigger = 'auto' AND day = ?", (day.isoformat(),))
        return run is not None

    def add(self, day: date, trigger: str, topic_id: int | None) -> int:
        """The turn and its run; call inside a transaction."""
        now = self._db.now_iso()
        turn_id = self._db.insert(
            "INSERT INTO turns (kind, topic_id, created_at) VALUES ('digest', ?, ?)", (topic_id, now)
        )
        self._db.execute(
            "INSERT INTO digest_runs (day, trigger, turn_id, state, created_at) VALUES (?, ?, ?, 'active', ?)",
            (day.isoformat(), trigger, turn_id, now),
        )
        return turn_id

    def skip(self, day: date) -> None:
        now = self._db.now_iso()
        self._db.execute(
            "INSERT INTO digest_runs (day, trigger, state, created_at, finished_at) VALUES (?, 'auto', 'skipped', ?, ?)",
            (day.isoformat(), now, now),
        )

    def run_of(self, turn_id: int) -> sqlite3.Row:
        run = self._db.one("SELECT * FROM digest_runs WHERE turn_id = ?", (turn_id,))
        assert run is not None
        return run

    def day_of(self, turn_id: int) -> date:
        return date.fromisoformat(self.run_of(turn_id)["day"])

    def close(self, turn_id: int, state: str) -> None:
        self._db.execute(
            "UPDATE digest_runs SET state = ?, retry_at = NULL, finished_at = ? WHERE turn_id = ?",
            (state, self._db.now_iso(), turn_id),
        )

    def save(self, turn_id: int, text: str) -> None:
        """A ready digest: it goes to the memory together with the end of the run."""
        self._memory.add_note(text, day=self.run_of(turn_id)["day"], source=DIGEST)
        self.close(turn_id, "done")

    def details(self, turn_id: int) -> list[str]:
        return self._memory.notes_of_turn(turn_id)

    # -- Pauses: only when the model does not answer --

    def retry_later(self, turn_id: int) -> None:
        self._db.execute(
            "UPDATE digest_runs SET retry_at = ? WHERE turn_id = ?", (to_iso(self._db.now() + RETRY_PERIOD), turn_id)
        )

    def paused(self) -> list[tuple[int, bool, bool]]:
        """Paused digests: turn, whether it is time to go on, whether it is time to give up."""
        rows = self._db.all(
            "SELECT t.id, t.started_at, r.retry_at FROM turns t JOIN digest_runs r ON r.turn_id = t.id "
            "WHERE t.state = 'paused' ORDER BY t.id"
        )
        now = self._db.now()
        return [
            (
                row["id"],
                row["retry_at"] is None or now >= from_iso(row["retry_at"]),
                now - from_iso(row["started_at"]) >= GIVE_UP_AFTER,
            )
            for row in rows
        ]

    # -- Limits of a run --

    def is_short(self, turn_id: int) -> bool:
        """The ceiling belongs to the day of the digest: a run that goes on after midnight takes nothing
        from the digest of the next day."""
        row = self._db.one(
            "SELECT COALESCE(SUM(cost_micros), 0) AS spent FROM usage WHERE turn_id IN (SELECT turn_id FROM digest_runs "
            "WHERE day = (SELECT day FROM digest_runs WHERE turn_id = ?))",
            (turn_id,),
        )
        return self._budget.spending().digest_left_after(row["spent"] if row else 0) < WRAP_UP_LEFT

    def is_wrapping_up(self, turn_id: int) -> bool:
        """The model was told to finish. False for a turn of the dialog too."""
        run = self._db.one("SELECT wrap_up_usage_id FROM digest_runs WHERE turn_id = ?", (turn_id,))
        return run is not None and run["wrap_up_usage_id"] is not None

    def wrap_up(self, turn_id: int) -> None:
        """From now on only FINAL_CALLS are left. Call in the transaction of the step that says so."""
        self._db.execute(
            "UPDATE digest_runs SET wrap_up_usage_id = COALESCE(wrap_up_usage_id, (SELECT COALESCE(MAX(id), 0) FROM usage)) "
            "WHERE turn_id = ?",
            (turn_id,),
        )

    def final_calls_left(self, turn_id: int) -> int:
        """Counted by usage: an answer that broke off is paid for as well."""
        row = self._db.one(
            "SELECT count(*) AS n FROM usage WHERE turn_id = ? "
            "AND id > (SELECT wrap_up_usage_id FROM digest_runs WHERE turn_id = ?)",
            (turn_id, turn_id),
        )
        return FINAL_CALLS - (row["n"] if row else 0)

    def may_call(self, turn_id: int) -> bool:
        return self.final_calls_left(turn_id) > 0 if self.is_wrapping_up(turn_id) else not self.is_short(turn_id)

    def ask_format(self, turn_id: int, seq: int) -> None:
        """The digest is written and one correction is asked: the checks are over as well."""
        self._db.execute("UPDATE digest_runs SET format_seq = ? WHERE turn_id = ?", (seq, turn_id))
        self.wrap_up(turn_id)
