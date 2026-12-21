"""
Tests for the outbox path of /v1/messaging/send (idempotency_key), the bot token store
and the outbox DDL (db.py).

Tests marked needs_db run against a real PostgreSQL from TEST_DATABASE_URL (a superuser:
they create scratch databases and roles) and are skipped without it. Telegram is always
mocked (httpx.AsyncClient). DATABASE_URL stays empty, so the gateway itself has no pool
unless a test sets one.

Run (CI):
    TEST_DATABASE_URL=postgresql://user:pass@127.0.0.1:5432/db pytest test_outbox.py -v
"""
import asyncio
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlsplit, urlunsplit

import httpx
import pytest

os.environ.setdefault("DATABASE_URL", "")  # the gateway module starts without a DB

from fastapi.testclient import TestClient  # noqa: E402

import db  # noqa: E402
import main  # noqa: E402
from models import DispatchRequest  # noqa: E402

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
needs_db = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL is not set")

BOT = "110201543:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"  # fake — never reaches Telegram
BOT_ID = "110201543"
SECRET = BOT.split(":", 1)[1]
RECIPIENT = "12345"
TENANT = "test-tenant"
SEND = "/v1/messaging/send"


# ── Mock factories ────────────────────────────────────────────────────────────

def _resp(status: int, data: dict):
    r = MagicMock()
    r.status_code = status
    r.text = ""
    r.json.return_value = data
    return r


def _tg_ok(message_id: int = 555):
    return _resp(200, {"ok": True, "result": {"message_id": message_id}})


def _client(*effects):
    """AsyncClient mock whose successive post() calls return/raise the given items."""
    m = AsyncMock()
    m.__aenter__ = AsyncMock(return_value=m)
    m.__aexit__ = AsyncMock(return_value=False)
    m.post = AsyncMock(side_effect=list(effects))
    return m


def _key() -> str:
    return f"t1:test:{uuid.uuid4().hex}"


def _send(key: str | None = None, **extra) -> DispatchRequest:
    data = {
        "action": "send", "bot_token": BOT, "tenant_id": TENANT,
        "recipient_id": RECIPIENT, "text": "hello", "idempotency_key": key,
    }
    data.update(extra)
    return DispatchRequest(**data)


def _body(resp) -> dict:
    return json.loads(resp.body)


@pytest.fixture(autouse=True)
def _gateway_state():
    """Every test starts and ends with the module state of a DB-less gateway."""
    saved = (db._pool, db._outbox_ready, db._token_store, db.OUTBOX_ENABLED, db.MCP_ROLE)
    with patch("main._CONNECT_RETRY_DELAY", 0), patch("main.BACKEND_EVENT_LOG_URL", ""):
        db.OUTBOX_ENABLED = True
        yield
    db._pool, db._outbox_ready, db._token_store, db.OUTBOX_ENABLED, db.MCP_ROLE = saved


# ── Scratch databases (superuser connection from TEST_DATABASE_URL) ───────────

def _dsn(database: str | None = None, user: str | None = None, password: str | None = None) -> str:
    parts = urlsplit(TEST_DATABASE_URL)
    netloc = parts.netloc
    if user:
        host = parts.hostname or "127.0.0.1"
        netloc = f"{user}:{password}@{host}:{parts.port or 5432}"
    path = f"/{database}" if database else parts.path
    return urlunsplit(parts._replace(netloc=netloc, path=path))


async def _admin(sql: str, database: str | None = None):
    import asyncpg
    conn = await asyncpg.connect(_dsn(database))
    try:
        return await conn.fetchval(sql)
    finally:
        await conn.close()


def _create_scratch_db() -> str:
    name = f"tgw_outbox_{uuid.uuid4().hex[:10]}"
    asyncio.run(_admin(f'CREATE DATABASE "{name}"'))
    return name


@pytest.fixture(scope="module")
def scratch_db():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not set")
    return _create_scratch_db()


def _run(dsn: str, fn, *, setup_outbox: bool = True):
    """Run fn(pool) in a fresh event loop with db._pool set to a pool on dsn."""
    import asyncpg

    async def runner():
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4)
        db._pool = pool
        try:
            if setup_outbox:
                await db.init_tables(pool)
                await db.init_outbox(pool)
                await db.init_token_store(pool)
            return await fn(pool)
        finally:
            db._pool = None
            await pool.close()

    return asyncio.run(runner())


async def _row(pool, key: str):
    return await pool.fetchrow("SELECT * FROM telegram_outbox WHERE idempotency_key = $1", key)


# ── DDL and token store ───────────────────────────────────────────────────────

@needs_db
def test_init_is_idempotent(scratch_db):
    async def check(pool):
        for _ in range(2):
            assert await db.init_outbox(pool) is True
            assert await db.init_token_store(pool) == db.TOKEN_STORE_PRIVATE
        assert await pool.fetchval("SELECT to_regclass('public.telegram_outbox') IS NOT NULL")
        assert await pool.fetchval("SELECT to_regclass('public.telegram_outbox_due_idx') IS NOT NULL")
        assert await pool.fetchval("SELECT to_regclass('gateway_private.bot_tokens') IS NOT NULL")
        # The fallback table is not created when the private schema works.
        assert await pool.fetchval("SELECT to_regclass('public.telegram_bot_tokens') IS NULL")
        assert db.outbox_enabled() is True

    _run(_dsn(scratch_db), check, setup_outbox=False)


@needs_db
def test_insert_or_get_returns_existing_row_for_same_key(scratch_db):
    key = _key()

    async def check(pool):
        args = dict(
            idempotency_key=key, tenant_id=TENANT, bot_id=BOT_ID, action="send",
            recipient_id=RECIPIENT, payload={"text": "hello"}, lease_seconds=30,
        )
        first, created = await db.outbox_insert_or_get(**args)
        assert created is True
        assert first["status"] == "sending" and first["attempts"] == 0
        assert first["lease_until"] is not None
        second, created_again = await db.outbox_insert_or_get(**{**args, "payload": {"text": "other"}})
        assert created_again is False
        assert second["id"] == first["id"]
        assert json.loads(second["payload"]) == {"text": "hello"}
        assert await pool.fetchval("SELECT count(*) FROM telegram_outbox WHERE idempotency_key = $1", key) == 1

    _run(_dsn(scratch_db), check)


@needs_db
def test_bot_token_upsert_and_get(scratch_db):
    bot_id = str(900000000 + uuid.uuid4().int % 99999999)

    async def check(pool):
        assert await db.get_bot_token(bot_id) is None
        assert await db.upsert_bot_token(bot_id, f"{bot_id}:first") is True
        assert await db.get_bot_token(bot_id) == f"{bot_id}:first"
        await db.upsert_bot_token(bot_id, f"{bot_id}:second")
        assert await db.get_bot_token(bot_id) == f"{bot_id}:second"

    _run(_dsn(scratch_db), check)


def test_db_functions_are_noops_without_pool():
    async def check():
        assert await db.init_outbox(None) is False
        assert await db.init_token_store(None) == db.TOKEN_STORE_NONE
        assert await db.upsert_bot_token(BOT_ID, BOT) is False
        assert await db.store_bot_token_if_absent(BOT_ID, BOT) is False
        assert await db.get_bot_token(BOT_ID) is None
        assert await db.outbox_insert_or_get(
            idempotency_key="k", tenant_id=None, bot_id=BOT_ID, action="send",
            recipient_id=RECIPIENT, payload={}, lease_seconds=30,
        ) == (None, False)
        now = datetime.now(timezone.utc)
        assert await db.outbox_mark_sent(1, 1) is None
        assert await db.outbox_mark_failed_permanent(1, 403, "x", lease_until=now) is None
        assert await db.outbox_mark_retry(1, now, 429, "x", "temporary", lease_until=now) is None
        assert await db.outbox_try_lease(1, 30) is None

    asyncio.run(check())
    assert db.outbox_enabled() is False


def _gateway_without_create_and_mcp_role():
    """Scratch DB with a gateway role lacking CREATE on the database and an MCP role that
    reads every new gateway table through default privileges (as in prod).
    → (database, gw_role, gw_pass, mcp_role, mcp_pass)"""
    database = _create_scratch_db()
    sfx = uuid.uuid4().hex[:8]
    gw_role, gw_pass = f"tgw_gw_{sfx}", f"gw_{sfx}_pass"
    mcp_role, mcp_pass = f"tgw_mcp_{sfx}", f"mcp_{sfx}_pass"

    async def prepare():
        await _admin(f"CREATE ROLE {gw_role} LOGIN PASSWORD '{gw_pass}'")
        await _admin(f"CREATE ROLE {mcp_role} LOGIN PASSWORD '{mcp_pass}'")
        await _admin(f"GRANT USAGE, CREATE ON SCHEMA public TO {gw_role}", database)
        # As in prod: postgres_mcp_grant_extra_db.sql opens future tables of the gateway owner.
        await _admin(
            f"ALTER DEFAULT PRIVILEGES FOR ROLE {gw_role} IN SCHEMA public GRANT SELECT ON TABLES TO {mcp_role}",
            database,
        )
        assert not await _admin(
            f"SELECT has_database_privilege('{gw_role}', current_database(), 'CREATE')", database
        )

    asyncio.run(prepare())
    return database, gw_role, gw_pass, mcp_role, mcp_pass


@needs_db
def test_public_token_store_is_revoked_from_mcp_role():
    """A role without CREATE on the database gets public.telegram_bot_tokens; the MCP role,
    which reads every new table through default privileges, cannot read it."""
    import asyncpg

    database, gw_role, gw_pass, mcp_role, mcp_pass = _gateway_without_create_and_mcp_role()
    db.MCP_ROLE = mcp_role

    async def check(pool):
        assert await db.init_outbox(pool) is True
        assert await db.init_token_store(pool) == db.TOKEN_STORE_PUBLIC
        assert await db.init_token_store(pool) == db.TOKEN_STORE_PUBLIC  # idempotent
        assert db.outbox_enabled() is True
        assert await db.upsert_bot_token(BOT_ID, BOT) is True
        assert await db.get_bot_token(BOT_ID) == BOT

    _run(_dsn(database, gw_role, gw_pass), check, setup_outbox=False)

    async def mcp_reads():
        conn = await asyncpg.connect(_dsn(database, mcp_role, mcp_pass))
        try:
            # Control: default privileges are in effect for other gateway tables.
            assert await conn.fetchval("SELECT count(*) FROM telegram_outbox") == 0
            with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
                await conn.fetchval("SELECT bot_token FROM public.telegram_bot_tokens")
            with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
                await conn.fetchval("SELECT bot_id FROM public.telegram_bot_tokens")
        finally:
            await conn.close()
        assert not await _admin(
            f"SELECT has_any_column_privilege('{mcp_role}', 'public.telegram_bot_tokens', 'SELECT')",
            database,
        )

    asyncio.run(mcp_reads())


@needs_db
def test_public_token_store_refused_when_mcp_role_name_differs():
    """TG_GATEWAY_MCP_ROLE does not name the real MCP role: the grant from default privileges
    survives the REVOKE, so the table is rolled back and the outbox stays off."""
    database, gw_role, gw_pass, _mcp_role, _ = _gateway_without_create_and_mcp_role()
    db.MCP_ROLE = f"tgw_absent_{uuid.uuid4().hex[:8]}"

    async def check(pool):
        assert await db.init_outbox(pool) is True
        assert await db.init_token_store(pool) == db.TOKEN_STORE_NONE
        assert db.outbox_enabled() is False
        assert await pool.fetchval("SELECT to_regclass('public.telegram_bot_tokens') IS NULL")

    _run(_dsn(database, gw_role, gw_pass), check, setup_outbox=False)


def test_revoke_warns_when_mcp_role_is_missing(caplog):
    conn = MagicMock()
    conn.fetchval = AsyncMock(return_value=None)
    conn.execute = AsyncMock()
    db.MCP_ROLE = "custom_mcp_reader"
    with caplog.at_level(logging.WARNING, logger=db.logger.name):
        asyncio.run(db._revoke_from_mcp_role(conn, "public.telegram_bot_tokens"))
    conn.execute.assert_not_awaited()
    assert "custom_mcp_reader" in caplog.text and "not found" in caplog.text


def test_token_store_none_when_both_stores_fail():
    pool = MagicMock()
    pool.fetchval = AsyncMock(return_value=True)
    with patch("db._init_private_token_store", AsyncMock(side_effect=RuntimeError("no schema"))), \
         patch("db._init_public_token_store", AsyncMock(side_effect=RuntimeError("no table"))):
        assert asyncio.run(db.init_token_store(pool)) == db.TOKEN_STORE_NONE

    db._pool = pool
    db._outbox_ready = True
    assert db.outbox_enabled() is False
    data = TestClient(main.app).get("/health").json()
    assert data["outbox"] == "disabled"
    assert data["token_store"] == "none"
    assert data["outbox_worker"] == "not_started"
    assert data["ok"] is True and data["db"] is True


def test_token_store_falls_back_to_public_when_private_fails():
    pool = MagicMock()
    pool.fetchval = AsyncMock(return_value=True)
    with patch("db._init_private_token_store", AsyncMock(side_effect=RuntimeError("no schema"))), \
         patch("db._init_public_token_store", AsyncMock()) as public:
        assert asyncio.run(db.init_token_store(pool)) == db.TOKEN_STORE_PUBLIC
    public.assert_awaited_once()


def _fake_pool():
    pool = MagicMock()
    pool.close = AsyncMock()
    pool.execute = AsyncMock()  # gateway_logs writes of the legacy path
    return pool


@pytest.mark.parametrize("failing", ["init_outbox", "init_token_store"])
def test_outbox_init_failure_does_not_break_startup(failing):
    pool = _fake_pool()

    async def create_pool():
        db._pool = pool
        return pool

    mocks = {"init_outbox": AsyncMock(return_value=True), "init_token_store": AsyncMock(return_value="none")}
    mocks[failing] = AsyncMock(side_effect=RuntimeError("ddl failed"))
    with patch("db.create_pool", create_pool), patch("db.init_tables", AsyncMock()), \
         patch("db.init_outbox", mocks["init_outbox"]), \
         patch("db.init_token_store", mocks["init_token_store"]), \
         patch("httpx.AsyncClient", return_value=_client(_tg_ok(7))):
        with TestClient(main.app) as c:
            health = c.get("/health")
            assert health.status_code == 200
            assert health.json()["outbox"] == "disabled"
            # Old path keeps working, the key is ignored.
            resp = c.post(SEND, json={**_send().model_dump(), "idempotency_key": _key()})
            assert resp.status_code == 200
            assert resp.json()["message_id"] == 7
            assert "outbox_id" not in resp.json()
    mocks[failing].assert_awaited_once()


def test_outbox_flag_off_skips_init():
    db.OUTBOX_ENABLED = False
    with patch("db.init_outbox", AsyncMock()) as init_outbox, \
         patch("db.init_token_store", AsyncMock()) as init_store:
        asyncio.run(main._init_outbox_safely(_fake_pool()))
    init_outbox.assert_not_awaited()
    init_store.assert_not_awaited()


# ── idempotency_key validation ────────────────────────────────────────────────

@pytest.mark.parametrize("key", ["", "bad key", "a/b", "ключ", "x" * 201, "a\n"])
def test_invalid_idempotency_key_is_422(key):
    with patch("httpx.AsyncClient") as http:
        resp = TestClient(main.app).post(SEND, json={**_send().model_dump(), "idempotency_key": key})
    assert resp.status_code == 422
    http.assert_not_called()


def test_valid_idempotency_key_formats():
    for key in ("t1:req-approval:5:to:42:g0", "a", "A.b_c-d:9", "x" * 200):
        assert _send(key).idempotency_key == key


# ── Legacy path stays as before ───────────────────────────────────────────────

def test_key_without_db_goes_legacy_path():
    m = _client(_tg_ok(101))
    with patch("httpx.AsyncClient", return_value=m):
        resp = TestClient(main.app).post(SEND, json={**_send().model_dump(), "idempotency_key": _key()})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "tenant": TENANT, "recipient_id": RECIPIENT, "message_id": 101}
    assert m.post.await_count == 1


@needs_db
def test_flag_off_ignores_key(scratch_db):
    key = _key()
    m = _client(_tg_ok(201))

    async def check(pool):
        db.OUTBOX_ENABLED = False
        resp = await main.dispatch(_send(key))
        assert resp.status_code == 200
        assert _body(resp) == {"ok": True, "tenant": TENANT, "recipient_id": RECIPIENT, "message_id": 201}
        assert await _row(pool, key) is None

    with patch("httpx.AsyncClient", return_value=m):
        _run(_dsn(scratch_db), check)


@needs_db
def test_edit_with_key_and_send_without_key_go_legacy_path(scratch_db):
    key = _key()
    m = _client(_tg_ok(301), _tg_ok(302))

    async def check(pool):
        before = await pool.fetchval("SELECT count(*) FROM telegram_outbox")
        edit = await main.dispatch(_send(key, action="edit", message_id=301))
        assert _body(edit) == {"ok": True, "tenant": TENANT, "recipient_id": RECIPIENT, "message_id": 301}
        plain = await main.dispatch(_send(None))
        assert _body(plain) == {"ok": True, "tenant": TENANT, "recipient_id": RECIPIENT, "message_id": 302}
        assert await pool.fetchval("SELECT count(*) FROM telegram_outbox") == before

    with patch("httpx.AsyncClient", return_value=m):
        _run(_dsn(scratch_db), check)
    assert m.post.await_count == 2


@needs_db
def test_malformed_bot_token_goes_legacy_path(scratch_db):
    key = _key()
    m = _client(_tg_ok(401))

    async def check(pool):
        resp = await main.dispatch(_send(key, bot_token="no-colon-token-value"))
        assert "outbox_id" not in _body(resp)
        assert await _row(pool, key) is None

    with patch("httpx.AsyncClient", return_value=m):
        _run(_dsn(scratch_db), check)


# ── Outbox path ───────────────────────────────────────────────────────────────

@needs_db
def test_same_key_twice_sends_once(scratch_db):
    key = _key()
    m = _client(_tg_ok(555))

    async def check(pool):
        first = await main.dispatch(_send(key))
        assert first.status_code == 200
        b1 = _body(first)
        assert b1["ok"] is True and b1["message_id"] == 555 and "duplicate" not in b1
        second = await main.dispatch(_send(key))
        assert second.status_code == 200
        b2 = _body(second)
        assert b2 == {
            "ok": True, "tenant": TENANT, "recipient_id": RECIPIENT, "message_id": 555,
            "outbox_id": b1["outbox_id"], "duplicate": True,
        }
        row = await _row(pool, key)
        assert row["status"] == "sent" and row["message_id"] == 555 and row["attempts"] == 1
        assert row["sent_at"] is not None and row["lease_until"] is None
        assert await pool.fetchval("SELECT count(*) FROM telegram_outbox WHERE idempotency_key = $1", key) == 1

    with patch("httpx.AsyncClient", return_value=m):
        _run(_dsn(scratch_db), check)
    assert m.post.await_count == 1


@needs_db
def test_read_timeout_queues_without_resend(scratch_db):
    key = _key()
    m = _client(httpx.ReadTimeout(f"timed out https://api.telegram.org/bot{BOT}/sendMessage"))

    async def check(pool):
        before = datetime.now(timezone.utc)
        resp = await main.dispatch(_send(key))
        assert resp.status_code == 202
        body = _body(resp)
        assert body["ok"] is True and body["queued"] is True and body["status"] == "pending"
        row = await _row(pool, key)
        assert row["status"] == "pending" and row["attempts"] == 1 and row["ambiguous_attempts"] == 1
        assert row["next_attempt_at"] >= before + timedelta(seconds=60)
        assert row["last_error"].startswith("ambiguous")
        assert SECRET not in row["last_error"]
        # Not due yet: the same key answers 202 without calling Telegram.
        again = await main.dispatch(_send(key))
        assert again.status_code == 202
        assert _body(again)["outbox_id"] == body["outbox_id"]

    with patch("httpx.AsyncClient", return_value=m):
        _run(_dsn(scratch_db), check)
    assert m.post.await_count == 1


@needs_db
def test_due_pending_row_is_leased_and_sent(scratch_db):
    key = _key()
    m = _client(httpx.ReadTimeout("timed out"), _tg_ok(777))

    async def check(pool):
        assert (await main.dispatch(_send(key))).status_code == 202
        await pool.execute(
            "UPDATE telegram_outbox SET next_attempt_at = NOW() - INTERVAL '1 second' WHERE idempotency_key = $1",
            key,
        )
        resp = await main.dispatch(_send(key))
        assert resp.status_code == 200
        assert _body(resp)["message_id"] == 777
        row = await _row(pool, key)
        assert row["status"] == "sent" and row["attempts"] == 2

    with patch("httpx.AsyncClient", return_value=m):
        _run(_dsn(scratch_db), check)
    assert m.post.await_count == 2


@needs_db
def test_slow_telegram_answers_202_then_row_becomes_sent(scratch_db):
    key = _key()

    async def slow_post(*args, **kwargs):
        await asyncio.sleep(0.6)
        return _tg_ok(888)

    m = _client()
    m.post = AsyncMock(side_effect=slow_post)

    async def check(pool):
        resp = await main.dispatch(_send(key))
        assert resp.status_code == 202
        assert _body(resp)["status"] == "sending"
        for _ in range(50):
            row = await _row(pool, key)
            if row["status"] == "sent":
                break
            await asyncio.sleep(0.1)
        assert row["status"] == "sent" and row["message_id"] == 888
        dup = await main.dispatch(_send(key))
        assert dup.status_code == 200 and _body(dup)["duplicate"] is True

    with patch("httpx.AsyncClient", return_value=m), patch("main.SYNC_BUDGET_SECONDS", 0.2):
        _run(_dsn(scratch_db), check)
    assert m.post.await_count == 1


@needs_db
def test_403_is_failed_permanent_and_not_resent(scratch_db):
    key = _key()
    m = _client(_resp(403, {"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked by the user"}))

    async def check(pool):
        resp = await main.dispatch(_send(key))
        assert resp.status_code == 502
        body = _body(resp)
        assert body["status"] == "failed_permanent" and body["error_code"] == 403
        assert "bot was blocked" in body["detail"]
        again = await main.dispatch(_send(key))
        assert again.status_code == 502
        assert _body(again)["status"] == "failed_permanent" and _body(again)["error_code"] == 403
        row = await _row(pool, key)
        assert row["status"] == "failed_permanent" and row["last_error_code"] == 403

    with patch("httpx.AsyncClient", return_value=m):
        _run(_dsn(scratch_db), check)
    assert m.post.await_count == 1


@needs_db
def test_429_waits_at_least_retry_after(scratch_db):
    key = _key()
    m = _client(_resp(429, {
        "ok": False, "error_code": 429, "description": "Too Many Requests: retry after 30",
        "parameters": {"retry_after": 30},
    }))

    async def check(pool):
        before = datetime.now(timezone.utc)
        resp = await main.dispatch(_send(key))
        assert resp.status_code == 202
        assert _body(resp)["status"] == "pending"
        row = await _row(pool, key)
        assert row["status"] == "pending" and row["last_error_code"] == 429
        assert row["next_attempt_at"] >= before + timedelta(seconds=30)
        assert row["last_error"].startswith("temporary")

    with patch("httpx.AsyncClient", return_value=m):
        _run(_dsn(scratch_db), check)
    assert m.post.await_count == 1


@needs_db
def test_no_bot_token_in_outbox_or_gateway_logs(scratch_db):
    key = _key()
    m = _client(_tg_ok(999))

    async def check(pool):
        buttons = [[{"label": "OK", "value": "v"}]]
        await main.dispatch(_send(key, action="send_interactive", buttons=buttons))
        # The same message again (same action): the duplicate is logged too.
        await main.dispatch(_send(key, action="send_interactive", buttons=buttons))
        row = await _row(pool, key)
        payload = json.loads(row["payload"])
        assert "bot_token" not in payload and payload["idempotency_key"] == key
        dump = json.dumps(dict(row), default=str)
        assert SECRET not in dump
        logs = await pool.fetch(
            "SELECT * FROM gateway_logs WHERE payload->>'idempotency_key' = $1 ORDER BY id", key,
        )
        assert [r["status_code"] for r in logs] == [200, 200]
        for log in logs:
            assert "bot_token" not in json.loads(log["payload"])
            assert SECRET not in json.dumps(dict(log), default=str)
        # The token is kept only in the private store.
        assert await pool.fetchval("SELECT bot_token FROM gateway_private.bot_tokens WHERE bot_id = $1", BOT_ID) == BOT

    with patch("httpx.AsyncClient", return_value=m):
        _run(_dsn(scratch_db), check)


# ── Storage errors, key ownership, leases, token store ────────────────────────

@needs_db
@pytest.mark.parametrize("failing", ["store_bot_token_if_absent", "outbox_insert_or_get"])
def test_storage_error_answers_503_without_telegram_call(scratch_db, failing):
    """The key is already sent; a DB error on its repeat must not send it the legacy way."""
    key = _key()
    m = _client(_tg_ok(1201))

    async def check(pool):
        assert (await main.dispatch(_send(key))).status_code == 200
        with patch(f"db.{failing}", AsyncMock(side_effect=ConnectionError("db down"))):
            resp = await main.dispatch(_send(key))
        assert resp.status_code == 503
        assert _body(resp)["status"] == "outbox_unavailable"
        assert (await _row(pool, key))["status"] == "sent"

    with patch("httpx.AsyncClient", return_value=m):
        _run(_dsn(scratch_db), check)
    assert m.post.await_count == 1


@needs_db
@pytest.mark.parametrize("other", [{"recipient_id": "67890"}, {"tenant_id": "other-tenant"},
                                   {"action": "send_interactive"}])
def test_key_reused_for_another_message_is_409(scratch_db, other):
    key = _key()
    m = _client(_tg_ok(1301))

    async def check(pool):
        first = await main.dispatch(_send(key))
        assert first.status_code == 200
        resp = await main.dispatch(_send(key, **other))
        assert resp.status_code == 409
        assert _body(resp)["status"] == "key_conflict"
        assert "message_id" not in _body(resp)
        row = await _row(pool, key)
        assert row["status"] == "sent" and row["recipient_id"] == RECIPIENT and row["tenant_id"] == TENANT

    with patch("httpx.AsyncClient", return_value=m):
        _run(_dsn(scratch_db), check)
    assert m.post.await_count == 1


@needs_db
def test_bad_token_does_not_replace_stored_token(scratch_db):
    bot_id = str(800000000 + uuid.uuid4().int % 99999999)
    good, bad, rotated = f"{bot_id}:{'A' * 35}", f"{bot_id}:garbage", f"{bot_id}:{'B' * 35}"
    m = _client(
        _tg_ok(1401),
        _resp(401, {"ok": False, "error_code": 401, "description": "Unauthorized"}),
        _tg_ok(1402),
    )

    async def check(pool):
        assert (await main.dispatch(_send(_key(), bot_token=good))).status_code == 200
        assert await db.get_bot_token(bot_id) == good
        assert (await main.dispatch(_send(_key(), bot_token=bad))).status_code == 502
        assert await db.get_bot_token(bot_id) == good
        # A token Telegram accepted replaces the stored one (token rotation).
        assert (await main.dispatch(_send(_key(), bot_token=rotated))).status_code == 200
        assert await db.get_bot_token(bot_id) == rotated

    with patch("httpx.AsyncClient", return_value=m):
        _run(_dsn(scratch_db), check)


@needs_db
def test_first_token_of_a_bot_is_stored_before_the_attempt(scratch_db):
    """A row left pending needs a token for the worker even if the first call fails."""
    bot_id = str(700000000 + uuid.uuid4().int % 99999999)
    token = f"{bot_id}:{'C' * 35}"
    m = _client(httpx.ReadTimeout("timed out"))

    async def check(pool):
        assert (await main.dispatch(_send(_key(), bot_token=token))).status_code == 202
        assert await db.get_bot_token(bot_id) == token

    with patch("httpx.AsyncClient", return_value=m):
        _run(_dsn(scratch_db), check)


def test_attempt_deadline_is_inside_the_lease():
    assert 0 < main.OUTBOX_ATTEMPT_DEADLINE_SECONDS < main.OUTBOX_LEASE_SECONDS


@needs_db
def test_attempt_past_deadline_is_ambiguous_and_releases_the_row(scratch_db):
    key = _key()

    async def slow_post(*args, **kwargs):
        await asyncio.sleep(2)
        return _tg_ok(1501)

    m = _client()
    m.post = AsyncMock(side_effect=slow_post)

    async def check(pool):
        resp = await main.dispatch(_send(key))
        assert resp.status_code == 202
        assert _body(resp)["status"] == "pending"
        row = await _row(pool, key)
        assert row["status"] == "pending" and row["lease_until"] is None and row["attempts"] == 1
        assert row["last_error"].startswith("ambiguous")

    with patch("httpx.AsyncClient", return_value=m), \
         patch("main.OUTBOX_ATTEMPT_DEADLINE_SECONDS", 0.1), patch("main.SYNC_BUDGET_SECONDS", 1.5):
        _run(_dsn(scratch_db), check)


@needs_db
def test_stale_attempt_does_not_overwrite_a_newer_lease(scratch_db):
    key = _key()

    async def check(pool):
        first, _ = await db.outbox_insert_or_get(
            idempotency_key=key, tenant_id=TENANT, bot_id=BOT_ID, action="send",
            recipient_id=RECIPIENT, payload={"text": "hello"}, lease_seconds=30,
        )
        await pool.execute(
            "UPDATE telegram_outbox SET lease_until = NOW() - INTERVAL '1 second' WHERE id = $1", first["id"],
        )
        stale_lease = (await _row(pool, key))["lease_until"]
        second = await db.outbox_try_lease(first["id"], 30)
        assert second is not None and second["lease_until"] > stale_lease

        later = datetime.now(timezone.utc) + timedelta(seconds=60)
        assert await db.outbox_mark_retry(
            first["id"], later, None, "x", "ambiguous", lease_until=stale_lease,
        ) is None
        assert await db.outbox_mark_failed_permanent(first["id"], 403, "x", lease_until=stale_lease) is None
        row = await _row(pool, key)
        assert row["status"] == "sending" and row["lease_until"] == second["lease_until"]
        # The current owner still can.
        done = await db.outbox_mark_failed_permanent(
            first["id"], 403, "x", lease_until=second["lease_until"],
        )
        assert done is not None and done["status"] == "failed_permanent"

    _run(_dsn(scratch_db), check)


def _ok_result(message_id: int = 42):
    return main.TgResult(ok=True, outcome="ok", data={"ok": True}, message_id=message_id)


def test_mark_sent_is_retried_after_db_error():
    mark_sent = AsyncMock(side_effect=[ConnectionError("db"), {"status": "sent"}])
    with patch("main._tg_call", AsyncMock(return_value=_ok_result())), \
         patch("db.outbox_mark_sent", mark_sent), patch("db.upsert_bot_token", AsyncMock()), \
         patch("main._OUTBOX_MARK_SENT_PAUSE", 0):
        result, row = asyncio.run(main._outbox_attempt(_send(_key()), 7, {}, datetime.now(timezone.utc)))
    assert result.ok and row == {"status": "sent"}
    assert mark_sent.await_count == 2


def test_mark_sent_failure_is_logged_with_message_id(caplog):
    key = _key()
    mark_sent = AsyncMock(side_effect=ConnectionError("db"))
    with patch("main._tg_call", AsyncMock(return_value=_ok_result(4242))), \
         patch("db.outbox_mark_sent", mark_sent), patch("db.upsert_bot_token", AsyncMock()), \
         patch("main._OUTBOX_MARK_SENT_PAUSE", 0), \
         caplog.at_level(logging.ERROR, logger=main.logger.name):
        result, row = asyncio.run(main._outbox_attempt(_send(key), 7, {}, datetime.now(timezone.utc)))
    assert result.ok and row is None
    assert mark_sent.await_count == main._OUTBOX_MARK_SENT_TRIES
    marker = [r.getMessage() for r in caplog.records if "OUTBOX_SENT_NOT_RECORDED" in r.getMessage()]
    assert len(marker) == 1
    assert "outbox_id=7" in marker[0] and "message_id=4242" in marker[0] and key in marker[0]
