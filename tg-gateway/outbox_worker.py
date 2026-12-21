"""
Outbox worker: resends telegram_outbox rows the first attempt of /send left behind.

One loop per gateway process (started in main.lifespan). Every POLL_SECONDS it claims due
rows with db.outbox_claim_due — pending with next_attempt_at reached, or sending with an
expired lease; the database clock decides — and hands each row to the attempt callable
from main (one Telegram call and the row update).

Rows are claimed in groups of CONCURRENCY and their Telegram calls start right after the
claim, so every call (bounded by main.OUTBOX_ATTEMPT_DEADLINE_SECONDS) ends inside the
lease. Claiming the whole batch at once and working through it one by one would let the
leases of the last rows run out while they wait. CONCURRENCY = 5 keeps a backlog well under
the Telegram limit of about 30 messages per second per bot; a chat that gets too much
answers 429 and its row waits for retry_after. A tick that took a full BATCH means a backlog:
the next one starts after BACKLOG_PAUSE_SECONDS instead of POLL_SECONDS, which keeps a backlog
at about BATCH messages per second at most.

Stopping is soft: stop() asks the loop to take no more rows and gives the group in flight up to
STOP_TIMEOUT_SECONDS to finish its Telegram calls and record them; only then the loop is cancelled.
"""
from __future__ import annotations

import asyncio
import logging
import os
import random
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import db

logger = logging.getLogger(__name__)


def _positive_env(name: str, default, cast):
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = cast(raw)
    except ValueError:
        logger.warning("%s=%r is not a number, using %s", name, raw, default)
        return default
    return value if value > 0 else default


# Rollback switch of the worker alone (0/false/no/off): the synchronous outbox keeps working.
WORKER_ENABLED: bool = db._env_flag("TG_GATEWAY_OUTBOX_WORKER_ENABLED")
POLL_SECONDS: float = _positive_env("TG_GATEWAY_OUTBOX_POLL_SECONDS", 5.0, float)
# Rows taken per tick at most.
BATCH: int = _positive_env("TG_GATEWAY_OUTBOX_BATCH", 20, int)
# A row older than this (since /send created it) that fails again becomes failed_permanent
# (OUTBOX_GAVE_UP). Retries are bounded by time, not by count: an outage of the server's network
# for minutes or hours must not exhaust them. Default 7 days.
MAX_AGE_SECONDS: float = _positive_env("TG_GATEWAY_OUTBOX_MAX_AGE_SECONDS", 604800.0, float)
# An ambiguous failure (read timeout, deadline) may have delivered the message: each repeat may be
# a duplicate for the recipient, so they end the row after this many, whatever its age.
MAX_AMBIGUOUS_ATTEMPTS: int = _positive_env("TG_GATEWAY_OUTBOX_MAX_AMBIGUOUS_ATTEMPTS", 5, int)
# Failures without a Telegram call (no stored token, token mismatch) do not depend on the network:
# a shorter window keeps such rows from cycling for a week.
NO_TELEGRAM_OUTCOMES = frozenset({"no_token", "token_mismatch"})
NO_TELEGRAM_MAX_AGE_SECONDS = 86400.0
# Rows claimed and sent at the same time.
CONCURRENCY = 5
CLAIM_TIMEOUT_SECONDS = 10
STOP_TIMEOUT_SECONDS = 5
# Pause between ticks while a backlog is being worked off (the last tick took a full BATCH).
BACKLOG_PAUSE_SECONDS = 1.0

BACKOFF_BASE_SECONDS = 5
# Keeps the wait after the network is back short: at most 300 s · 1.5 = 7.5 min.
BACKOFF_CAP_SECONDS = 300
# The message may have reached Telegram: wait longer (same as main._OUTBOX_AMBIGUOUS_RETRY_SECONDS).
AMBIGUOUS_MIN_SECONDS = 60
_BACKOFF_MAX_EXPONENT = 16  # 5·2^16 is far above the cap; keeps the power small

Claim = Callable[[int], Awaitable[list]]
Attempt = Callable[[Any, float], Awaitable[None]]


def backoff_seconds(
    attempts: int, retry_after: int | None = None, rng: Any = None, *, ambiguous: bool = False,
) -> float:
    """Pause after the attempts-th failed attempt:
    max(min(5·2^(attempts−1), 300) · U(0.5, 1.5), retry_after); ambiguous — at least 60 s."""
    rng = rng or random
    exponent = min(max(int(attempts), 1) - 1, _BACKOFF_MAX_EXPONENT)
    delay = min(BACKOFF_BASE_SECONDS * 2 ** exponent, BACKOFF_CAP_SECONDS) * rng.uniform(0.5, 1.5)
    if ambiguous:
        delay = max(delay, float(AMBIGUOUS_MIN_SECONDS))
    return max(delay, float(retry_after or 0))


def row_age_seconds(created_at: datetime | None, now: datetime | None = None) -> float:
    if created_at is None:
        return 0.0
    now = now or datetime.now(timezone.utc)
    return (now - created_at).total_seconds()


def gives_up(
    created_at: datetime | None, now: datetime | None = None, *, outcome: str = "",
    ambiguous_attempts: int = 0,
) -> bool:
    """True when the row that has just failed again must become failed_permanent.

    ambiguous_attempts counts the ambiguous failures including the one that has just happened.
    The age limit is MAX_AGE_SECONDS, or NO_TELEGRAM_MAX_AGE_SECONDS for failures without a
    Telegram call."""
    if outcome == "ambiguous" and ambiguous_attempts >= MAX_AMBIGUOUS_ATTEMPTS:
        return True
    window = NO_TELEGRAM_MAX_AGE_SECONDS if outcome in NO_TELEGRAM_OUTCOMES else MAX_AGE_SECONDS
    return row_age_seconds(created_at, now) >= window


class WorkerState:
    """What /health reports: not_started | disabled | alive | stalled, and the last tick."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.status = "not_started"
        self.last_tick: datetime | None = None

    def disable(self) -> None:
        self.status = "disabled"
        self.last_tick = None

    def start(self) -> None:
        self.status = "running"
        self.tick()

    def tick(self) -> None:
        """A successful claim: /health stays alive while these keep coming."""
        self.last_tick = datetime.now(timezone.utc)

    def health(self, stall_after: float, now: datetime | None = None) -> str:
        if self.status != "running":
            return self.status
        now = now or datetime.now(timezone.utc)
        if self.last_tick is not None and (now - self.last_tick).total_seconds() < stall_after:
            return "alive"
        return "stalled"

    def last_tick_iso(self) -> str | None:
        return self.last_tick.isoformat() if self.last_tick else None


state = WorkerState()
# Set by stop(): the loop takes no more rows. Created by start() in the running loop.
_stopping: asyncio.Event | None = None


async def run_tick(
    claim: Claim, attempt: Attempt, *, batch: int, start_window: float,
    stopping: asyncio.Event | None = None,
) -> int:
    """Claim and process up to batch due rows → number of rows claimed.

    attempt(row, start_by) must not call Telegram after loop.time() > start_by: the lease was
    taken no earlier than claim_started, and a call that starts later may outlive it.
    Once stopping is set no further group is claimed."""
    loop = asyncio.get_running_loop()
    done = 0
    while done < batch:
        if stopping is not None and stopping.is_set():
            break
        claim_started = loop.time()
        rows = await asyncio.wait_for(claim(min(CONCURRENCY, batch - done)), CLAIM_TIMEOUT_SECONDS)
        if not rows:
            break
        start_by = claim_started + start_window
        results = await asyncio.gather(*(attempt(row, start_by) for row in rows), return_exceptions=True)
        for row, result in zip(rows, results):
            if isinstance(result, Exception):
                logger.error("outbox worker id=%s: attempt crashed: %s", row["id"], type(result).__name__)
        done += len(rows)
        state.tick()
    return done


async def run_forever(
    claim: Claim, attempt: Attempt, *, start_window: float, stopping: asyncio.Event | None = None,
) -> None:
    """The worker loop: never stops on an error, only when stopping is set or on cancellation.

    last_tick moves only on successful claims, so a loop whose every tick fails (no database)
    turns stalled in /health."""
    if stopping is None:
        stopping = asyncio.Event()
    state.start()
    logger.info("Outbox worker started: poll=%ss batch=%s max_age=%ss", POLL_SECONDS, BATCH, MAX_AGE_SECONDS)
    while not stopping.is_set():
        done = 0
        try:
            done = await run_tick(claim, attempt, batch=BATCH, start_window=start_window, stopping=stopping)
            state.tick()
        except Exception as exc:
            logger.error("OUTBOX_WORKER_TICK_FAILED %s: %s", type(exc).__name__, exc)
        pause = BACKLOG_PAUSE_SECONDS if done >= BATCH else POLL_SECONDS
        try:
            await asyncio.wait_for(stopping.wait(), pause)
        except asyncio.TimeoutError:
            pass
    logger.info("Outbox worker stopped")


def start(claim: Claim, attempt: Attempt, *, start_window: float) -> asyncio.Task:
    global _stopping
    _stopping = asyncio.Event()
    return asyncio.create_task(
        run_forever(claim, attempt, start_window=start_window, stopping=_stopping), name="outbox_worker",
    )


async def stop(task: asyncio.Task | None) -> None:
    """Ask the loop to stop and wait up to STOP_TIMEOUT_SECONDS: the group in flight finishes its
    Telegram calls and records them. Past the timeout the loop is cancelled; rows it left in
    sending are claimed again once their lease runs out (a message may then go out twice)."""
    if task is not None and not task.done():
        if _stopping is not None:
            _stopping.set()
        try:
            await asyncio.wait_for(task, STOP_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            # wait_for has cancelled the loop by now.
            logger.warning("Outbox worker did not stop within %ss, cancelled", STOP_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # pragma: no cover — run_forever catches its errors
            logger.error("Outbox worker stopped with %s", type(exc).__name__)
    state.reset()
