"""
Tests for the outbox worker (outbox_worker.py, main._outbox_worker_*) and db.outbox_claim_due.

Tests marked needs_db run against a real PostgreSQL from TEST_DATABASE_URL, each in its own
scratch database: the worker claims every due row of the database, so rows left by other
tests must not reach it. Telegram is always mocked (httpx.AsyncClient).

Run (CI):
    TEST_DATABASE_URL=postgresql://user:pass@127.0.0.1:5432/db pytest test_outbox_worker.py -v
"""
import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest

os.environ.setdefault("DATABASE_URL", "")  # the gateway module starts without a DB

from fastapi.testclient import TestClient  # noqa: E402

import db  # noqa: E402
import main  # noqa: E402
import outbox_worker  # noqa: E402
from test_outbox import (  # noqa: E402
    BOT,
    BOT_ID,
    RECIPIENT,
    SECRET,
    SEND,
    TENANT,
    TEST_DATABASE_URL,
    _body,
    _client,
    _create_scratch_db,
    _dsn,
    _key,
    _resp,
    _row,
    _run,
    _send,
    _tg_ok,
    needs_db,
)

LEASE = main.OUTBOX_LEASE_SECONDS
BOT_HASH = main._bot_token_hash(BOT)
ROTATED = f"{BOT_ID}:{'R' * 35}"


@pytest.fixture(autouse=True)
def _worker_state():
    """Every test starts and ends with a DB-less gateway and a worker that never ran."""
    saved = (db._pool, db._outbox_ready, db._token_store, db.OUTBOX_ENABLED, db.MCP_ROLE)
    with patch("main._CONNECT_RETRY_DELAY", 0), patch("main.BACKEND_EVENT_LOG_URL", ""), \
         patch("outbox_worker.WORKER_ENABLED", True), patch("outbox_worker.MAX_AGE_SECONDS", 604800.0):
        db.OUTBOX_ENABLED = True
        outbox_worker.state.reset()
        yield
    outbox_worker.state.reset()
    db._pool, db._outbox_ready, db._token_store, db.OUTBOX_ENABLED, db.MCP_ROLE = saved


@pytest.fixture
def fresh_db():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not set")
    return _dsn(_create_scratch_db())


async def _due_row(
    key: str, *, bot_id: str = BOT_ID, payload=None, attempts: int = 0, token: bool = True,
    token_hash: str | None = BOT_HASH, expired: bool = False, age_seconds: float | None = None,
    ambiguous_attempts: int = 0,
):
    """A pending row whose next attempt is due (as left by a failed first attempt).
    expired: the row was created longer ago than the retry window (MAX_AGE_SECONDS);
    age_seconds: created that long ago."""
    if expired:
        age_seconds = outbox_worker.MAX_AGE_SECONDS + 1
    if token:
        await db.upsert_bot_token(bot_id, BOT)
    row, created = await db.outbox_insert_or_get(
        idempotency_key=key, tenant_id=TENANT, bot_id=bot_id, action="send", recipient_id=RECIPIENT,
        payload=_send(key).model_dump(exclude={"bot_token"}) if payload is None else payload,
        lease_seconds=LEASE, bot_token_hash=token_hash,
    )
    assert created
    return await db.get_pool().fetchrow(
        """
        UPDATE telegram_outbox
           SET status = 'pending', lease_until = NULL, attempts = $2,
               next_attempt_at = NOW() - INTERVAL '1 second',
               created_at = COALESCE(NOW() - make_interval(secs => $3::float8), created_at),
               ambiguous_attempts = $4
         WHERE id = $1
        RETURNING *
        """,
        row["id"], attempts, None if age_seconds is None else float(age_seconds), ambiguous_attempts,
    )


async def _worker_logs(pool, key: str):
    return await pool.fetch(
        "SELECT * FROM gateway_logs WHERE endpoint = 'outbox_worker' AND payload->>'idempotency_key' = $1 "
        "ORDER BY id",
        key,
    )


def _tg_error(code: int, description: str, retry_after: int | None = None):
    data = {"ok": False, "error_code": code, "description": description}
    if retry_after is not None:
        data["parameters"] = {"retry_after": retry_after}
    return _resp(code, data)


# ── Race: first attempt, repeated /send and workers never send a row twice ────

@needs_db
def test_claim_skips_row_while_first_attempt_is_in_flight(fresh_db):
    key = _key()

    async def slow_post(*args, **kwargs):
        await asyncio.sleep(1.0)
        return _tg_ok(2001)

    m = _client()
    m.post = AsyncMock(side_effect=slow_post)

    async def check(pool):
        resp = await main.dispatch(_send(key))
        assert resp.status_code == 202 and _body(resp)["status"] == "sending"
        # The first attempt still holds a live lease: the worker cannot take its row.
        assert await db.outbox_claim_due(10, LEASE) == []
        assert await main._outbox_worker_tick() == 0
        for _ in range(50):
            row = await _row(pool, key)
            if row["status"] == "sent":
                break
            await asyncio.sleep(0.1)
        assert row["status"] == "sent" and row["message_id"] == 2001
        assert await db.outbox_claim_due(10, LEASE) == []
        assert await main._outbox_worker_tick() == 0

    with patch("httpx.AsyncClient", return_value=m), patch("main.SYNC_BUDGET_SECONDS", 0.2):
        _run(fresh_db, check)
    assert m.post.await_count == 1


@needs_db
def test_worker_and_repeated_send_take_a_due_row_once(fresh_db):
    key = _key()
    m = _client(_tg_ok(2101))

    async def check(pool):
        for _ in range(5):
            row = await _due_row(_key())
            claimed, leased = await asyncio.gather(
                db.outbox_claim_due(10, LEASE), db.outbox_try_lease(row["id"], LEASE),
            )
            assert (len(claimed) == 1) != (leased is not None)
            await db.outbox_mark_sent(row["id"], 1)  # out of the way of the next round

        await _due_row(key)
        claimed, resp = await asyncio.gather(main._outbox_worker_tick(), main.dispatch(_send(key)))
        assert resp.status_code in (200, 202)
        row = await _row(pool, key)
        assert row["status"] == "sent" and row["message_id"] == 2101

    with patch("httpx.AsyncClient", return_value=m):
        _run(fresh_db, check)
    assert m.post.await_count == 1


@needs_db
def test_two_workers_take_a_due_row_once(fresh_db):
    key = _key()
    m = _client(_tg_ok(2201))

    async def check(pool):
        for _ in range(5):
            row = await _due_row(_key())
            first, second = await asyncio.gather(db.outbox_claim_due(10, LEASE), db.outbox_claim_due(10, LEASE))
            assert len(first) + len(second) == 1
            await db.outbox_mark_sent(row["id"], 1)

        await _due_row(key)
        first, second = await asyncio.gather(main._outbox_worker_tick(), main._outbox_worker_tick())
        assert first + second == 1
        assert (await _row(pool, key))["status"] == "sent"

    with patch("httpx.AsyncClient", return_value=m):
        _run(fresh_db, check)
    assert m.post.await_count == 1


@needs_db
def test_sending_row_with_expired_lease_is_claimed_again(fresh_db):
    """The process of the first attempt died: its row is taken once the lease runs out."""
    key = _key()
    m = _client(_tg_ok(2301))

    async def check(pool):
        await db.upsert_bot_token(BOT_ID, BOT)
        row, _ = await db.outbox_insert_or_get(
            idempotency_key=key, tenant_id=TENANT, bot_id=BOT_ID, action="send", recipient_id=RECIPIENT,
            payload=_send(key).model_dump(exclude={"bot_token"}), lease_seconds=LEASE,
            bot_token_hash=BOT_HASH,
        )
        assert await main._outbox_worker_tick() == 0
        await pool.execute(
            "UPDATE telegram_outbox SET lease_until = NOW() - INTERVAL '1 second' WHERE id = $1", row["id"],
        )
        assert await main._outbox_worker_tick() == 1
        row = await _row(pool, key)
        assert row["status"] == "sent" and row["message_id"] == 2301 and row["attempts"] == 1

    with patch("httpx.AsyncClient", return_value=m):
        _run(fresh_db, check)
    assert m.post.await_count == 1


@needs_db
@pytest.mark.parametrize("answer", [
    _tg_error(500, "Internal Server Error"),
    _tg_error(403, "Forbidden: bot was blocked by the user"),
])
def test_worker_update_after_lost_lease_keeps_new_owner(fresh_db, answer):
    key = _key()
    stolen = []

    async def check(pool):
        row = await _due_row(key, attempts=1)

        async def post_while_lease_is_lost(*args, **kwargs):
            # Meanwhile the lease ran out and another attempt took the row.
            await pool.execute(
                "UPDATE telegram_outbox SET lease_until = NOW() - INTERVAL '1 second' WHERE id = $1", row["id"],
            )
            stolen.append(await db.outbox_try_lease(row["id"], LEASE))
            return answer

        m.post = AsyncMock(side_effect=post_while_lease_is_lost)
        assert await main._outbox_worker_tick() == 1
        after = await _row(pool, key)
        assert stolen[0] is not None
        assert after["status"] == "sending" and after["lease_until"] == stolen[0]["lease_until"]
        assert after["attempts"] == 1 and after["last_error"] is None

    m = _client()
    with patch("httpx.AsyncClient", return_value=m):
        _run(fresh_db, check)


def test_attempt_deadline_and_margin_fit_in_the_lease():
    assert main.OUTBOX_ATTEMPT_DEADLINE_SECONDS + main.OUTBOX_LEASE_MARGIN_SECONDS < main.OUTBOX_LEASE_SECONDS
    assert main._outbox_worker_start_window() > 0


def _claimed_row(**extra):
    row = {
        "id": 7, "idempotency_key": "k1", "bot_id": BOT_ID, "action": "send", "tenant_id": TENANT,
        "recipient_id": RECIPIENT, "attempts": 1, "lease_until": datetime.now(timezone.utc),
        "payload": json.dumps(_send("k1").model_dump(exclude={"bot_token"})), "bot_token_hash": BOT_HASH,
        "created_at": datetime.now(timezone.utc), "ambiguous_attempts": 0,
    }
    row.update(extra)
    return row


def test_attempt_too_late_for_the_lease_does_not_call_telegram():
    tg_call = AsyncMock()
    marks = {name: AsyncMock() for name in ("outbox_mark_sent", "outbox_mark_retry", "outbox_mark_failed_permanent")}
    with patch("db.get_bot_token", AsyncMock(return_value=BOT)), patch("main._tg_call", tg_call), \
         patch.multiple("db", **marks):
        asyncio.run(main._outbox_worker_attempt(_claimed_row(), -1.0))
    tg_call.assert_not_awaited()
    for mock in marks.values():
        mock.assert_not_awaited()


# ── Outcomes of a worker attempt ──────────────────────────────────────────────

@needs_db
def test_worker_ok_marks_sent_with_message_id(fresh_db):
    key = _key()
    m = _client(_tg_ok(2401))

    async def check(pool):
        await _due_row(key, attempts=1)
        assert await main._outbox_worker_tick() == 1
        row = await _row(pool, key)
        assert row["status"] == "sent" and row["message_id"] == 2401 and row["attempts"] == 2
        assert row["lease_until"] is None and row["sent_at"] is not None
        logs = await _worker_logs(pool, key)
        assert [(r["status_code"], r["ok"], r["message_id"], r["action"]) for r in logs] == [(200, True, 2401, "send")]

    with patch("httpx.AsyncClient", return_value=m):
        _run(fresh_db, check)
    sent_body = m.post.await_args.kwargs["json"]
    assert sent_body["chat_id"] == int(RECIPIENT) and sent_body["text"] == "hello"


@needs_db
def test_worker_429_waits_at_least_retry_after(fresh_db):
    key = _key()
    m = _client(_tg_error(429, "Too Many Requests: retry after 30", retry_after=30))

    async def check(pool):
        await _due_row(key, attempts=1)
        before = datetime.now(timezone.utc)
        await main._outbox_worker_tick()
        row = await _row(pool, key)
        assert row["status"] == "pending" and row["attempts"] == 2 and row["last_error_code"] == 429
        assert row["next_attempt_at"] >= before + timedelta(seconds=30)
        assert row["last_error"].startswith("temporary")
        assert [r["status_code"] for r in await _worker_logs(pool, key)] == [502]

    with patch("httpx.AsyncClient", return_value=m):
        _run(fresh_db, check)


@needs_db
def test_worker_5xx_goes_back_to_pending_with_backoff(fresh_db):
    key = _key()
    m = _client(_tg_error(502, "Bad Gateway"))

    async def check(pool):
        await _due_row(key, attempts=2)
        before = datetime.now(timezone.utc)
        await main._outbox_worker_tick()
        after = datetime.now(timezone.utc)
        row = await _row(pool, key)
        assert row["status"] == "pending" and row["attempts"] == 3 and row["lease_until"] is None
        # Third failed attempt: 5·2² = 20 s, jittered ×0.5…1.5.
        assert before + timedelta(seconds=10) <= row["next_attempt_at"] <= after + timedelta(seconds=30)
        # Not due yet: the next tick leaves it alone.
        assert await main._outbox_worker_tick() == 0

    with patch("httpx.AsyncClient", return_value=m):
        _run(fresh_db, check)
    assert m.post.await_count == 1


@needs_db
def test_worker_403_is_failed_permanent_and_not_resent(fresh_db):
    key = _key()
    m = _client(_tg_error(403, "Forbidden: bot was blocked by the user"))

    async def check(pool):
        await _due_row(key, attempts=1)
        assert await main._outbox_worker_tick() == 1
        row = await _row(pool, key)
        assert row["status"] == "failed_permanent" and row["last_error_code"] == 403
        assert "bot was blocked" in row["last_error"]
        assert await main._outbox_worker_tick() == 0
        assert (await _row(pool, key))["status"] == "failed_permanent"

    with patch("httpx.AsyncClient", return_value=m):
        _run(fresh_db, check)
    assert m.post.await_count == 1


@needs_db
def test_worker_gives_up_when_the_row_is_older_than_the_retry_window(fresh_db, caplog):
    key, young_key = _key(), _key()
    m = _client(_tg_error(500, "Internal Server Error"), _tg_error(500, "Internal Server Error"))

    async def check(pool):
        # Many attempts alone do not end a row: only its age does.
        await _due_row(young_key, attempts=500)
        assert await main._outbox_worker_tick() == 1
        young = await _row(pool, young_key)
        assert young["status"] == "pending" and young["attempts"] == 501
        row = await _due_row(key, attempts=9, expired=True)
        with caplog.at_level(logging.ERROR, logger=main.logger.name):
            await main._outbox_worker_tick()
        after = await _row(pool, key)
        assert after["status"] == "failed_permanent" and after["attempts"] == 10
        assert after["last_error_code"] == 500 and after["next_attempt_at"] is None
        marker = [r.getMessage() for r in caplog.records if "OUTBOX_GAVE_UP" in r.getMessage()]
        assert len(marker) == 1
        assert marker[0].startswith(f"OUTBOX_GAVE_UP outbox_id={row['id']} idempotency_key={key} attempts=10 ambiguous_attempts=0 age_seconds=")
        assert " outcome=temporary " in marker[0]
        assert marker[0].endswith(" last_error_code=500")
        assert int(marker[0].split("age_seconds=")[1].split()[0]) >= 604800
        assert await main._outbox_worker_tick() == 0

    with patch("httpx.AsyncClient", return_value=m):
        _run(fresh_db, check)
    assert m.post.await_count == 2


@needs_db
def test_ambiguous_failures_end_the_row_after_the_limit(fresh_db, caplog):
    """A read timeout may have delivered the message: repeats are capped (each may be a duplicate),
    while a young row with only temporary failures keeps going."""
    key, last_key = _key(), _key()
    limit = outbox_worker.MAX_AMBIGUOUS_ATTEMPTS
    m = _client(httpx.ReadTimeout("read timed out"), httpx.ReadTimeout("read timed out"))

    async def check(pool):
        await _due_row(key, attempts=40, ambiguous_attempts=limit - 2)
        await _due_row(last_key, attempts=40, ambiguous_attempts=limit - 1)
        with caplog.at_level(logging.ERROR, logger=main.logger.name):
            assert await main._outbox_worker_tick() == 2
        row = await _row(pool, key)
        assert row["status"] == "pending" and row["ambiguous_attempts"] == limit - 1
        assert row["last_error"].startswith("ambiguous")
        last = await _row(pool, last_key)
        assert last["status"] == "failed_permanent" and last["ambiguous_attempts"] == limit - 1
        assert last["last_error"].startswith("ambiguous")
        gave_up = [r.getMessage() for r in caplog.records if "OUTBOX_GAVE_UP" in r.getMessage()]
        assert len(gave_up) == 1 and f"idempotency_key={last_key}" in gave_up[0]
        assert f"ambiguous_attempts={limit}" in gave_up[0] and "outcome=ambiguous" in gave_up[0]

    with patch("httpx.AsyncClient", return_value=m), patch("outbox_worker.MAX_AMBIGUOUS_ATTEMPTS", 5):
        _run(fresh_db, check)
    assert m.post.await_count == 2


def test_gives_up_rules():
    now = datetime.now(timezone.utc)
    week, day = outbox_worker.MAX_AGE_SECONDS, outbox_worker.NO_TELEGRAM_MAX_AGE_SECONDS
    young = now - timedelta(hours=1)
    assert not outbox_worker.gives_up(young, now, outcome="temporary")
    assert not outbox_worker.gives_up(now - timedelta(seconds=week - 60), now, outcome="temporary")
    assert outbox_worker.gives_up(now - timedelta(seconds=week + 1), now, outcome="temporary")
    assert not outbox_worker.gives_up(now - timedelta(seconds=day - 60), now, outcome="no_token")
    assert outbox_worker.gives_up(now - timedelta(seconds=day + 1), now, outcome="token_mismatch")
    limit = outbox_worker.MAX_AMBIGUOUS_ATTEMPTS
    assert not outbox_worker.gives_up(young, now, outcome="ambiguous", ambiguous_attempts=limit - 1)
    assert outbox_worker.gives_up(young, now, outcome="ambiguous", ambiguous_attempts=limit)
    # Ambiguous failures in the past do not end a row that now fails for another reason.
    assert not outbox_worker.gives_up(young, now, outcome="temporary", ambiguous_attempts=limit)


@needs_db
def test_worker_without_token_retries_in_a_minute(fresh_db):
    key, last_key = _key(), _key()

    async def check(pool):
        await _due_row(key, bot_id="123450001", attempts=1, token=False)
        # Without a Telegram call the window is a day, not MAX_AGE_SECONDS.
        await _due_row(last_key, bot_id="123450001", attempts=9, token=False, age_seconds=86401)
        before = datetime.now(timezone.utc)
        assert await main._outbox_worker_tick() == 2
        row = await _row(pool, key)
        assert row["status"] == "pending" and row["attempts"] == 2 and row["last_error"] == "no_token"
        assert row["next_attempt_at"] >= before + timedelta(seconds=60)
        # The retry window covers these attempts too.
        last = await _row(pool, last_key)
        assert last["status"] == "failed_permanent" and last["last_error"] == "no_token"
        assert [r["status_code"] for r in await _worker_logs(pool, key)] == [0]

    with patch("httpx.AsyncClient") as http:
        _run(fresh_db, check)
    http.assert_not_called()


@needs_db
@pytest.mark.parametrize("payload", [
    {"text": "no action and recipient"},
    ["not", "an", "object"],
    {"action": "edit", "recipient_id": RECIPIENT, "text": "x", "message_id": 1},
    {"action": "send", "recipient_id": "not-a-number", "text": "x"},
])
def test_worker_bad_payload_is_failed_permanent(fresh_db, payload):
    key = _key()

    async def check(pool):
        await _due_row(key, payload=payload, attempts=1)
        assert await main._outbox_worker_tick() == 1
        row = await _row(pool, key)
        assert row["status"] == "failed_permanent" and row["last_error"] == "bad_payload"
        assert await main._outbox_worker_tick() == 0

    with patch("httpx.AsyncClient") as http:
        _run(fresh_db, check)
    http.assert_not_called()


@needs_db
@pytest.mark.parametrize("token_hash", [main._bot_token_hash(f"{BOT_ID}:garbage"), None])
def test_worker_never_sends_a_row_with_the_stored_token_of_another_caller(fresh_db, token_hash):
    """/send with a real bot id and a wrong secret must not get the stored token used for it."""
    key, last_key = _key(), _key()

    async def check(pool):
        await _due_row(key, attempts=1, token_hash=token_hash)
        await _due_row(last_key, attempts=9, token_hash=token_hash, age_seconds=86401)
        before = datetime.now(timezone.utc)
        assert await main._outbox_worker_tick() == 2
        row = await _row(pool, key)
        assert row["status"] == "pending" and row["attempts"] == 2 and row["last_error"] == "token_mismatch"
        assert row["next_attempt_at"] > before
        last = await _row(pool, last_key)
        assert last["status"] == "failed_permanent" and last["last_error"] == "token_mismatch"
        logs = await _worker_logs(pool, key)
        assert [(r["status_code"], r["ok"]) for r in logs] == [(0, False)]

    with patch("httpx.AsyncClient") as http:
        _run(fresh_db, check)
    http.assert_not_called()


@needs_db
def test_rotated_token_is_not_replaced_by_the_stale_stored_one(fresh_db):
    """The first attempt with a new token ends ambiguous while the store still has the old one:
    the worker waits for the store instead of calling Telegram with the old token (401)."""
    key = _key()
    m = _client(httpx.ReadTimeout("timed out"), _tg_ok(2701))

    async def check(pool):
        await db.upsert_bot_token(BOT_ID, BOT)
        resp = await main.dispatch(_send(key, bot_token=ROTATED))
        assert resp.status_code == 202
        row = await _row(pool, key)
        assert row["bot_token_hash"] == main._bot_token_hash(ROTATED)
        assert await db.get_bot_token(BOT_ID) == BOT
        make_due = "UPDATE telegram_outbox SET next_attempt_at = NOW() - INTERVAL '1 second' WHERE id = $1"
        await pool.execute(make_due, row["id"])
        assert await main._outbox_worker_tick() == 1
        row = await _row(pool, key)
        assert row["status"] == "pending" and row["last_error"] == "token_mismatch"
        assert m.post.await_count == 1
        # Telegram accepted the new token elsewhere, the store took it: the row goes out with it.
        await db.upsert_bot_token(BOT_ID, ROTATED)
        await pool.execute(make_due, row["id"])
        assert await main._outbox_worker_tick() == 1
        row = await _row(pool, key)
        assert row["status"] == "sent" and row["message_id"] == 2701

    with patch("httpx.AsyncClient", return_value=m), patch("main.SYNC_BUDGET_SECONDS", 2):
        _run(fresh_db, check)
    assert m.post.await_count == 2
    assert ROTATED in m.post.await_args.args[0]


@pytest.mark.parametrize("token", [
    f"{BOT_ID}:abc/../getMe?x=",
    f"{BOT_ID}:abc def",
    f"{BOT_ID}:abc\ndef",
    f"{BOT_ID}:abc\x00def",
    f"{BOT_ID}:",
    f" {BOT}",
    f"bot{BOT}",
])
def test_malformed_bot_token_never_reaches_the_outbox(token):
    stores = {name: AsyncMock(return_value=True) for name in ("store_bot_token_if_absent", "outbox_insert_or_get")}
    with patch.multiple("db", **stores):
        assert asyncio.run(main._dispatch_via_outbox(_send(_key(), bot_token=token))) is None
    for mock in stores.values():
        mock.assert_not_awaited()


def test_well_formed_bot_token_is_accepted_for_the_outbox():
    assert main._BOT_TOKEN_RE.fullmatch(BOT)
    assert main._BOT_TOKEN_RE.fullmatch(f"{BOT_ID}:garbage")  # a wrong secret is Telegram's to refuse


@needs_db
def test_no_bot_token_in_outbox_or_gateway_logs_after_worker(fresh_db):
    key = _key()
    m = _client(httpx.ReadTimeout(f"timed out https://api.telegram.org/bot{BOT}/sendMessage"), _tg_ok(2501))

    async def check(pool):
        await _due_row(key, attempts=1)
        before = datetime.now(timezone.utc)
        await main._outbox_worker_tick()
        row = await _row(pool, key)
        assert row["status"] == "pending" and row["last_error"].startswith("ambiguous")
        assert row["next_attempt_at"] >= before + timedelta(seconds=60)
        await pool.execute(
            "UPDATE telegram_outbox SET next_attempt_at = NOW() - INTERVAL '1 second' WHERE id = $1", row["id"],
        )
        await main._outbox_worker_tick()
        row = await _row(pool, key)
        assert row["status"] == "sent"
        assert "bot_token" not in json.loads(row["payload"])
        assert SECRET not in json.dumps(dict(row), default=str)
        logs = await _worker_logs(pool, key)
        assert [r["status_code"] for r in logs] == [0, 200]
        for log in logs:
            assert "bot_token" not in json.loads(log["payload"])
            assert SECRET not in json.dumps(dict(log), default=str)

    with patch("httpx.AsyncClient", return_value=m):
        _run(fresh_db, check)
    assert m.post.await_count == 2


# ── backoff_seconds ───────────────────────────────────────────────────────────

class _Rng:
    def __init__(self, pick: str):
        self.pick = pick

    def uniform(self, low: float, high: float) -> float:
        return low if self.pick == "low" else high


def test_backoff_first_attempt_bounds():
    assert outbox_worker.backoff_seconds(1, None, _Rng("low")) == 2.5
    assert outbox_worker.backoff_seconds(1, None, _Rng("high")) == 7.5
    for _ in range(100):
        assert 2.5 <= outbox_worker.backoff_seconds(1, None) <= 7.5


def test_backoff_grows_and_is_capped():
    assert outbox_worker.backoff_seconds(3, None, _Rng("low")) == 10
    assert outbox_worker.backoff_seconds(30, None, _Rng("high")) == 450
    assert outbox_worker.backoff_seconds(10_000, None, _Rng("low")) == 150
    assert outbox_worker.backoff_seconds(0, None, _Rng("low")) == 2.5


def test_backoff_retry_after_wins():
    assert outbox_worker.backoff_seconds(1, 100, _Rng("high")) == 100
    assert outbox_worker.backoff_seconds(30, 1000, _Rng("high")) == 1000


def test_backoff_ambiguous_is_at_least_a_minute():
    assert outbox_worker.backoff_seconds(1, None, _Rng("high"), ambiguous=True) == 60
    assert outbox_worker.backoff_seconds(30, None, _Rng("high"), ambiguous=True) == 450


# ── Loop: errors do not kill it, cancellation stops it ────────────────────────

def test_run_tick_claims_in_groups_and_survives_a_crashed_attempt(caplog):
    rows = [{"id": i} for i in range(7)]
    claim = AsyncMock(side_effect=[rows[:5], rows[5:], []])
    attempt = AsyncMock(side_effect=[None, RuntimeError("boom")] + [None] * 5)

    with caplog.at_level(logging.ERROR, logger=outbox_worker.logger.name):
        done = asyncio.run(outbox_worker.run_tick(claim, attempt, batch=20, start_window=3))
    assert done == 7
    assert [c.args[0] for c in claim.await_args_list] == [5, 5, 5]
    assert attempt.await_count == 7
    assert "attempt crashed" in caplog.text


def test_run_tick_stops_at_batch():
    claim = AsyncMock(side_effect=lambda n: [{"id": i} for i in range(n)])
    done = asyncio.run(outbox_worker.run_tick(claim, AsyncMock(), batch=7, start_window=3))
    assert done == 7
    assert [c.args[0] for c in claim.await_args_list] == [5, 2]


def test_loop_survives_a_failing_tick_and_stops_on_cancel(caplog):
    claim = AsyncMock(side_effect=[RuntimeError("db down"), [], [], [], [], [], [], [], [], []])

    async def scenario():
        task = asyncio.create_task(outbox_worker.run_forever(claim, AsyncMock(), start_window=3))
        for _ in range(100):
            if claim.await_count >= 3:
                break
            await asyncio.sleep(0.01)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with patch("outbox_worker.POLL_SECONDS", 0.01), \
         caplog.at_level(logging.ERROR, logger=outbox_worker.logger.name):
        asyncio.run(scenario())
    assert claim.await_count >= 3
    assert "OUTBOX_WORKER_TICK_FAILED RuntimeError" in caplog.text


def test_cancelled_error_inside_a_tick_stops_the_loop():
    claim = AsyncMock(side_effect=asyncio.CancelledError())

    async def scenario():
        task = asyncio.create_task(outbox_worker.run_forever(claim, AsyncMock(), start_window=3))
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)

    with patch("outbox_worker.POLL_SECONDS", 0.01):
        asyncio.run(scenario())
    assert claim.await_count == 1


def test_full_batch_starts_the_next_tick_without_the_poll_pause():
    full = [{"id": i} for i in range(5)]
    claim = AsyncMock(side_effect=[full, full, [], [], []])

    async def scenario():
        task = outbox_worker.start(claim, AsyncMock(), start_window=3)
        for _ in range(200):
            if claim.await_count >= 3:
                break
            await asyncio.sleep(0.01)
        count = claim.await_count
        await outbox_worker.stop(task)
        return count

    with patch("outbox_worker.POLL_SECONDS", 60), patch("outbox_worker.BATCH", 5), \
         patch("outbox_worker.BACKLOG_PAUSE_SECONDS", 0.01):
        assert asyncio.run(scenario()) == 3


def test_health_turns_stalled_when_every_tick_fails():
    """last_tick moves only on successful claims: a dead database is not reported alive."""
    async def scenario(claim):
        task = outbox_worker.start(claim, AsyncMock(), start_window=3)
        await asyncio.sleep(0.5)
        calls = claim.await_count
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return calls, outbox_worker.state.health(0.3)

    with patch("outbox_worker.POLL_SECONDS", 0.01):
        calls, health = asyncio.run(scenario(AsyncMock(side_effect=RuntimeError("db down"))))
        assert calls >= 3 and health == "stalled"
        with patch("main._outbox_worker_stall_after", return_value=0.3):
            assert TestClient(main.app).get("/health").json()["outbox_worker"] == "stalled"

        outbox_worker.state.reset()
        calls, health = asyncio.run(scenario(AsyncMock(return_value=[])))
        assert calls >= 3 and health == "alive"


def test_stop_lets_the_group_in_flight_finish_and_claims_no_more():
    finished = []

    async def scenario():
        started = asyncio.Event()

        async def attempt(row, start_by):
            started.set()
            await asyncio.sleep(0.2)  # the Telegram call and the row update
            finished.append(row["id"])

        claim = AsyncMock(return_value=[{"id": 1}])
        task = outbox_worker.start(claim, attempt, start_window=3)
        await asyncio.wait_for(started.wait(), 2)
        await outbox_worker.stop(task)
        assert task.done() and not task.cancelled()
        return claim.await_count

    assert asyncio.run(scenario()) == 1
    assert finished == [1]
    assert outbox_worker.state.status == "not_started"


def test_stop_cancels_a_group_that_outlives_the_timeout(caplog):
    async def scenario():
        started = asyncio.Event()

        async def attempt(row, start_by):
            started.set()
            await asyncio.sleep(60)

        task = outbox_worker.start(AsyncMock(return_value=[{"id": 1}]), attempt, start_window=3)
        await asyncio.wait_for(started.wait(), 2)
        await outbox_worker.stop(task)
        assert task.cancelled()

    with patch("outbox_worker.STOP_TIMEOUT_SECONDS", 0.1), \
         caplog.at_level(logging.WARNING, logger=outbox_worker.logger.name):
        asyncio.run(scenario())
    assert "did not stop within" in caplog.text


def test_stop_cancels_the_loop_and_resets_state():
    async def scenario():
        task = outbox_worker.start(AsyncMock(return_value=[]), AsyncMock(), start_window=3)
        await asyncio.sleep(0)
        assert outbox_worker.state.status == "running"
        await outbox_worker.stop(task)
        assert task.done()
        assert outbox_worker.state.status == "not_started"

    asyncio.run(scenario())


# ── Start in lifespan and /health ─────────────────────────────────────────────

def test_health_reports_worker_state():
    client = TestClient(main.app)
    data = client.get("/health").json()
    assert data["outbox_worker"] == "not_started" and data["outbox_worker_last_tick"] is None

    outbox_worker.state.start()
    data = client.get("/health").json()
    assert data["outbox_worker"] == "alive"
    assert datetime.fromisoformat(data["outbox_worker_last_tick"]) == outbox_worker.state.last_tick

    outbox_worker.state.last_tick -= timedelta(seconds=main._outbox_worker_stall_after() + 1)
    assert client.get("/health").json()["outbox_worker"] == "stalled"

    outbox_worker.state.disable()
    assert client.get("/health").json()["outbox_worker"] == "disabled"
    # Existing fields stay as they were.
    assert {"ok", "db", "outbox", "token_store"} <= set(data)


@needs_db
def test_worker_flag_off_does_not_start_worker_and_sync_path_works(fresh_db):
    with patch("db.DATABASE_URL", fresh_db), patch("outbox_worker.WORKER_ENABLED", False), \
         patch("outbox_worker.start") as start, \
         patch("httpx.AsyncClient", return_value=_client(_tg_ok(2601))):
        with TestClient(main.app) as c:
            health = c.get("/health").json()
            assert health["outbox"] == "enabled"
            assert health["outbox_worker"] == "disabled" and health["outbox_worker_last_tick"] is None
            resp = c.post(SEND, json={**_send().model_dump(), "idempotency_key": _key()})
            assert resp.status_code == 200
            assert resp.json()["message_id"] == 2601 and "outbox_id" in resp.json()
    start.assert_not_called()


@needs_db
def test_worker_starts_with_outbox_and_stops_on_shutdown(fresh_db):
    with patch("db.DATABASE_URL", fresh_db):
        with TestClient(main.app) as c:
            health = c.get("/health").json()
            assert health["outbox"] == "enabled"
            assert health["outbox_worker"] == "alive"
            assert health["outbox_worker_last_tick"] is not None
    assert outbox_worker.state.status == "not_started"


def test_worker_not_started_when_outbox_is_disabled():
    db.OUTBOX_ENABLED = False
    with patch("outbox_worker.start") as start:
        assert main._start_outbox_worker() is None
    start.assert_not_called()
    assert outbox_worker.state.health(60) == "disabled"


# ── Outage: Telegram unreachable for 10 minutes ───────────────────────────────

class _FlakyTelegram:
    """AsyncClient mock: ConnectError on every call while down, then sendMessage succeeds."""

    def __init__(self, message_id: int):
        self.down = True
        self.failed_calls = 0
        self.sent_calls = 0
        self.message_id = message_id
        self.client = AsyncMock()
        self.client.__aenter__ = AsyncMock(return_value=self.client)
        self.client.__aexit__ = AsyncMock(return_value=False)
        self.client.post = AsyncMock(side_effect=self._post)

    async def _post(self, *args, **kwargs):
        if self.down:
            self.failed_calls += 1
            raise httpx.ConnectError("network is unreachable")
        self.sent_calls += 1
        return _tg_ok(self.message_id)


@needs_db
@pytest.mark.parametrize("outage_seconds", [300, 600, 3600])
def test_outage_of_minutes_ends_with_exactly_one_message(fresh_db, outage_seconds):
    """The server loses the network for 5 minutes, 10 minutes or an hour: /send answers 202, the worker keeps failing
    with ConnectError, and after the network is back the message goes out exactly once.

    Time is virtual: after every failed attempt the pause the row got (next_attempt_at − NOW())
    is added to the outage clock and the row is made due at once. Jitter is pinned to its lower
    bound (×0.5), the case that spends the most attempts inside the outage."""
    key = _key()
    telegram = _FlakyTelegram(message_id=3101)

    async def check(pool):
        first = await main.dispatch(_send(key))
        assert first.status_code == 202 and _body(first)["queued"] is True
        elapsed = 0.0
        ticks = 0
        while True:
            row = await _row(pool, key)
            if row["status"] != "pending":
                break
            pause = await pool.fetchval("SELECT EXTRACT(EPOCH FROM ($1::timestamptz - NOW()))", row["next_attempt_at"])
            elapsed += max(float(pause), 0.0)
            telegram.down = elapsed < outage_seconds
            await pool.execute(
                "UPDATE telegram_outbox SET next_attempt_at = NOW() - INTERVAL '1 second' WHERE id = $1", row["id"],
            )
            assert await main._outbox_worker_tick() == 1
            ticks += 1
            assert ticks < 200

        assert row["status"] == "sent", (row["status"], row["attempts"], elapsed)
        assert row["message_id"] == 3101
        assert elapsed >= outage_seconds
        # Back on air, the message waits at most one capped pause (300 s × 0.5 here).
        assert elapsed < outage_seconds + outbox_worker.BACKOFF_CAP_SECONDS
        # Nothing is left for the worker, and a repeat of /send by the backend sends nothing.
        assert await main._outbox_worker_tick() == 0
        dup = await main.dispatch(_send(key))
        assert dup.status_code == 200 and _body(dup)["duplicate"] is True and _body(dup)["message_id"] == 3101

    with patch("httpx.AsyncClient", return_value=telegram.client), \
         patch("random.uniform", lambda low, high: low):
        _run(fresh_db, check)
    assert telegram.sent_calls == 1
    assert telegram.failed_calls > 0
