"""
PostgreSQL helpers: connection pool, table init, event logging, callback cooldown.
All functions are no-ops when DATABASE_URL is not set.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

DATABASE_URL: str = os.environ.get("DATABASE_URL", "")
CALLBACK_COOLDOWN_SECS: int = int(os.environ.get("CALLBACK_COOLDOWN_SECS", "10"))

_pool = None


async def create_pool():
    global _pool
    if not DATABASE_URL:
        logger.warning("DATABASE_URL not set — DB logging disabled")
        return None
    try:
        import asyncpg
        _pool = await asyncpg.create_pool(DATABASE_URL, min_size=2, max_size=10)
        logger.info("DB pool created")
        return _pool
    except Exception as exc:
        logger.error("DB pool creation failed: %s", exc)
        return None


def get_pool():
    return _pool


async def init_tables(pool) -> None:
    if pool is None:
        return
    await pool.execute("""
        CREATE TABLE IF NOT EXISTS gateway_logs (
            id           BIGSERIAL PRIMARY KEY,
            ts           TIMESTAMPTZ DEFAULT NOW(),
            direction    VARCHAR(10)  NOT NULL,
            endpoint     VARCHAR(200),
            action       VARCHAR(50),
            tenant_id    VARCHAR(100),
            recipient_id VARCHAR(100),
            message_id   INT,
            ok           BOOLEAN,
            status_code  INT,
            error_text   TEXT,
            payload      JSONB,
            tg_response  JSONB
        )
    """)
    # Migrate old schema: rename chat_id → recipient_id if the old column still exists
    await pool.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name='gateway_logs' AND column_name='chat_id'
            ) THEN
                ALTER TABLE gateway_logs RENAME COLUMN chat_id TO recipient_id;
            END IF;
        END $$
    """)
    # Ensure columns added in later versions exist on older tables
    await pool.execute("""
        ALTER TABLE gateway_logs
            ADD COLUMN IF NOT EXISTS tenant_id    VARCHAR(100),
            ADD COLUMN IF NOT EXISTS recipient_id VARCHAR(100)
    """)
    await pool.execute("""
        CREATE TABLE IF NOT EXISTS callback_cooldown (
            recipient_id VARCHAR(100) NOT NULL,
            cb_key       TEXT         NOT NULL,
            last_called  TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
            PRIMARY KEY (recipient_id, cb_key)
        )
    """)
    logger.info("DB tables ready")


async def log_event(
    *,
    direction: str,
    endpoint: str,
    action: str | None = None,
    tenant_id: str | None = None,
    recipient_id: str | None = None,
    message_id: int | None = None,
    ok: bool,
    status_code: int | None = None,
    error_text: str | None = None,
    payload: dict[str, Any] | None = None,
    tg_response: dict[str, Any] | None = None,
) -> None:
    pool = get_pool()
    if pool is None:
        logger.debug("log_event skipped (no pool): action=%s ok=%s error=%s", action, ok, error_text)
        return
    try:
        await pool.execute(
            """
            INSERT INTO gateway_logs
              (direction, endpoint, action, tenant_id, recipient_id, message_id,
               ok, status_code, error_text, payload, tg_response)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10::jsonb,$11::jsonb)
            """,
            direction, endpoint, action, tenant_id, recipient_id, message_id,
            ok, status_code, error_text,
            json.dumps(payload)     if payload     else None,
            json.dumps(tg_response) if tg_response else None,
        )
    except Exception as exc:
        logger.error("DB log_event failed: %s", exc)


async def is_cooldown_ok(recipient_id: str, cb_key: str) -> bool:
    """Return True if callback is allowed, False if still in cooldown."""
    pool = get_pool()
    if pool is None:
        return True
    try:
        row = await pool.fetchrow(
            "SELECT last_called FROM callback_cooldown WHERE recipient_id=$1 AND cb_key=$2",
            recipient_id, cb_key,
        )
        now = datetime.now(timezone.utc)
        if row:
            elapsed = (now - row["last_called"]).total_seconds()
            if elapsed < CALLBACK_COOLDOWN_SECS:
                return False
        await pool.execute(
            """
            INSERT INTO callback_cooldown (recipient_id, cb_key, last_called)
            VALUES ($1, $2, NOW())
            ON CONFLICT (recipient_id, cb_key) DO UPDATE SET last_called = NOW()
            """,
            recipient_id, cb_key,
        )
        return True
    except Exception as exc:
        logger.error("DB cooldown check failed: %s", exc)
        return True


# ── Outbox (idempotent sends) and bot token store ─────────────────────────────
#
# telegram_outbox lives in public and is readable through Postgres MCP (default
# privileges of the grant script), so it never holds a secret: payload excludes
# bot_token, last_error is redacted and hidden by the grant script, bot_token_hash (sha256 of
# the caller's token) is hidden too.
# Bot tokens are kept apart, in the first store that can be set up:
#   private        — gateway_private.bot_tokens (schema without USAGE for anyone else);
#   public_revoked — public.telegram_bot_tokens, REVOKE in the same transaction;
#   none           — outbox disabled, requests go the legacy way.

def _env_flag(name: str, default: str = "1") -> bool:
    value = (os.environ.get(name) or default).strip().lower()
    return value not in ("0", "false", "no", "off")


# Rollback switch: 0/false/no turns the outbox off, idempotency_key is ignored.
OUTBOX_ENABLED: bool = _env_flag("TG_GATEWAY_OUTBOX_ENABLED")
# Role of the Postgres MCP reader; revoked from the public token table (fallback store).
MCP_ROLE: str = (os.environ.get("TG_GATEWAY_MCP_ROLE", "mcp_readonly") or "").strip()

# pg_advisory_xact_lock key: serialises gateway DDL between processes.
_DDL_LOCK_KEY = 7_301_812_190

TOKEN_STORE_PRIVATE = "private"
TOKEN_STORE_PUBLIC = "public_revoked"
TOKEN_STORE_NONE = "none"
_TOKEN_TABLES = {
    TOKEN_STORE_PRIVATE: "gateway_private.bot_tokens",
    TOKEN_STORE_PUBLIC: "public.telegram_bot_tokens",
}

_outbox_ready = False
_token_store = TOKEN_STORE_NONE


def get_token_store() -> str:
    return _token_store


def outbox_enabled() -> bool:
    """True when idempotent sends may go through telegram_outbox."""
    return OUTBOX_ENABLED and _pool is not None and _outbox_ready and _token_store != TOKEN_STORE_NONE


async def init_outbox(pool) -> bool:
    """Create telegram_outbox and its index (additive, idempotent). Raises on DB errors."""
    global _outbox_ready
    _outbox_ready = False
    if pool is None:
        return False
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _DDL_LOCK_KEY)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS telegram_outbox (
                    id              BIGSERIAL PRIMARY KEY,
                    idempotency_key VARCHAR(200) NOT NULL UNIQUE,
                    tenant_id       VARCHAR(100),
                    bot_id          VARCHAR(32)  NOT NULL,
                    action          VARCHAR(50)  NOT NULL,
                    recipient_id    VARCHAR(100) NOT NULL,
                    payload         JSONB        NOT NULL,
                    status          VARCHAR(20)  NOT NULL,
                    attempts        INT          NOT NULL DEFAULT 0,
                    next_attempt_at TIMESTAMPTZ,
                    lease_until     TIMESTAMPTZ,
                    last_error      TEXT,
                    last_error_code INT,
                    message_id      BIGINT,
                    bot_token_hash  VARCHAR(64),
                    ambiguous_attempts INT       NOT NULL DEFAULT 0,
                    created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                    updated_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                    sent_at         TIMESTAMPTZ
                )
            """)
            # sha256 of the caller's token: the worker sends a row only with a stored token
            # that hashes the same (nullable, no default — a metadata-only change).
            await conn.execute("""
                ALTER TABLE telegram_outbox
                    ADD COLUMN IF NOT EXISTS bot_token_hash VARCHAR(64)
            """)
            # Failed attempts whose message may have reached Telegram (read timeout, deadline):
            # they are capped apart from the age of the row (constant default — metadata-only).
            await conn.execute("""
                ALTER TABLE telegram_outbox
                    ADD COLUMN IF NOT EXISTS ambiguous_attempts INT NOT NULL DEFAULT 0
            """)
            await conn.execute("""
                CREATE INDEX IF NOT EXISTS telegram_outbox_due_idx
                    ON telegram_outbox (next_attempt_at)
                    WHERE status IN ('pending', 'sending')
            """)
    _outbox_ready = True
    logger.info("Outbox table ready")
    return True


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


async def _revoke_from_mcp_role(conn, table: str) -> None:
    """REVOKE ALL on the token table from the MCP role; skipped when the role does not exist."""
    if not MCP_ROLE:
        logger.warning("Token store: TG_GATEWAY_MCP_ROLE is empty, no MCP revoke on %s", table)
        return
    if not await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", MCP_ROLE):
        logger.warning("Token store: MCP role %r not found, no MCP revoke on %s", MCP_ROLE, table)
        return
    await conn.execute(f"REVOKE ALL ON TABLE {table} FROM {_quote_ident(MCP_ROLE)}")


async def _assert_owner_only_acl(conn, table: str) -> None:
    """Raise if anyone but the table owner holds a privilege on it (rolls the transaction back)."""
    foreign = await conn.fetchval(
        """
        SELECT count(*)
          FROM pg_class c, aclexplode(c.relacl) a
         WHERE c.oid = $1::regclass AND a.grantee <> c.relowner
        """,
        table,
    )
    if foreign:
        raise RuntimeError(f"{table} is readable by roles other than its owner")


async def _init_private_token_store(pool) -> None:
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _DDL_LOCK_KEY)
            await conn.execute("CREATE SCHEMA IF NOT EXISTS gateway_private")
            await conn.execute("REVOKE ALL ON SCHEMA gateway_private FROM PUBLIC")
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS gateway_private.bot_tokens (
                    bot_id     VARCHAR(32) PRIMARY KEY,
                    bot_token  TEXT        NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            await conn.execute("REVOKE ALL ON TABLE gateway_private.bot_tokens FROM PUBLIC")
            await _revoke_from_mcp_role(conn, "gateway_private.bot_tokens")


async def _init_public_token_store(pool) -> None:
    # One transaction: default privileges grant SELECT to the MCP role on CREATE, and the
    # REVOKE lands before anyone else can see the table.
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _DDL_LOCK_KEY)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS public.telegram_bot_tokens (
                    bot_id     VARCHAR(32) PRIMARY KEY,
                    bot_token  TEXT        NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            await conn.execute("REVOKE ALL ON TABLE public.telegram_bot_tokens FROM PUBLIC")
            await _revoke_from_mcp_role(conn, "public.telegram_bot_tokens")
            # The MCP role may have another name than TG_GATEWAY_MCP_ROLE: any grant left by
            # default privileges keeps the table out (store "none", outbox disabled).
            await _assert_owner_only_acl(conn, "public.telegram_bot_tokens")


async def init_token_store(pool) -> str:
    """Pick and set up the bot token store → "private" | "public_revoked" | "none". Never raises."""
    global _token_store
    _token_store = TOKEN_STORE_NONE
    if pool is None:
        return _token_store
    try:
        can_create = await pool.fetchval(
            "SELECT has_database_privilege(current_user, current_database(), 'CREATE')"
        )
        if can_create:
            await _init_private_token_store(pool)
            _token_store = TOKEN_STORE_PRIVATE
    except Exception as exc:
        logger.error("Token store: private schema failed: %s: %s", type(exc).__name__, exc)
    if _token_store == TOKEN_STORE_NONE:
        try:
            await _init_public_token_store(pool)
            _token_store = TOKEN_STORE_PUBLIC
        except Exception as exc:
            logger.error("Token store: public table failed: %s: %s", type(exc).__name__, exc)
    if _token_store == TOKEN_STORE_NONE:
        logger.error("Token store unavailable — outbox disabled")
    else:
        logger.info("Token store ready: %s", _token_store)
    return _token_store


# Outbox and token functions below return None/False without a pool or token store and
# raise on DB errors (the caller answers 503 then, see main._dispatch_via_outbox).

async def store_bot_token_if_absent(bot_id: str, bot_token: str) -> bool:
    """Keep a token for a bot seen for the first time; an existing token is never replaced
    here (the caller of /send is not authenticated, Telegram has not checked the token yet)."""
    pool = get_pool()
    table = _TOKEN_TABLES.get(_token_store)
    if pool is None or table is None:
        return False
    await pool.execute(
        f"INSERT INTO {table} (bot_id, bot_token, updated_at) VALUES ($1, $2, NOW()) "
        "ON CONFLICT (bot_id) DO NOTHING",
        bot_id, bot_token,
    )
    return True


async def upsert_bot_token(bot_id: str, bot_token: str) -> bool:
    """Store or replace the token; call only after Telegram accepted a call with it."""
    pool = get_pool()
    table = _TOKEN_TABLES.get(_token_store)
    if pool is None or table is None:
        return False
    await pool.execute(
        f"""
        INSERT INTO {table} AS t (bot_id, bot_token, updated_at)
        VALUES ($1, $2, NOW())
        ON CONFLICT (bot_id) DO UPDATE
            SET bot_token = EXCLUDED.bot_token, updated_at = NOW()
            WHERE t.bot_token IS DISTINCT FROM EXCLUDED.bot_token
        """,
        bot_id, bot_token,
    )
    return True


async def get_bot_token(bot_id: str) -> str | None:
    pool = get_pool()
    table = _TOKEN_TABLES.get(_token_store)
    if pool is None or table is None:
        return None
    return await pool.fetchval(f"SELECT bot_token FROM {table} WHERE bot_id = $1", bot_id)


async def outbox_insert_or_get(
    *,
    idempotency_key: str,
    tenant_id: str | None,
    bot_id: str,
    action: str,
    recipient_id: str,
    payload: dict[str, Any],
    lease_seconds: float,
    bot_token_hash: str | None = None,
):
    """Insert a new row in status "sending" with a lease → (row, True);
    if the key exists → (existing row, False). (None, False) without a pool.
    bot_token_hash — sha256 of the caller's token; a row without it is never sent by the worker."""
    pool = get_pool()
    if pool is None:
        return None, False
    row = await pool.fetchrow(
        """
        INSERT INTO telegram_outbox
          (idempotency_key, tenant_id, bot_id, action, recipient_id, payload,
           status, attempts, lease_until, bot_token_hash)
        VALUES ($1, $2, $3, $4, $5, $6::jsonb, 'sending', 0,
                NOW() + $7::double precision * INTERVAL '1 second', $8)
        ON CONFLICT (idempotency_key) DO NOTHING
        RETURNING *
        """,
        idempotency_key, tenant_id, bot_id, action, recipient_id,
        json.dumps(payload), float(lease_seconds), bot_token_hash,
    )
    if row is not None:
        return row, True
    row = await pool.fetchrow("SELECT * FROM telegram_outbox WHERE idempotency_key = $1", idempotency_key)
    return row, False


async def outbox_mark_sent(outbox_id: int, message_id: int | None):
    pool = get_pool()
    if pool is None:
        return None
    # A delivered message is the truth even if another attempt already moved the row on.
    return await pool.fetchrow(
        """
        UPDATE telegram_outbox
           SET status = 'sent', message_id = $2, sent_at = NOW(), updated_at = NOW(),
               attempts = attempts + 1, lease_until = NULL, next_attempt_at = NULL
         WHERE id = $1 AND status <> 'sent'
        RETURNING *
        """,
        outbox_id, message_id,
    )


async def outbox_mark_failed_permanent(
    outbox_id: int, code: int | None, error: str | None, *, lease_until: datetime,
):
    """Only the attempt that holds the lease (lease_until it was given) may fail the row."""
    pool = get_pool()
    if pool is None:
        return None
    return await pool.fetchrow(
        """
        UPDATE telegram_outbox
           SET status = 'failed_permanent', last_error_code = $2, last_error = $3,
               updated_at = NOW(), attempts = attempts + 1,
               lease_until = NULL, next_attempt_at = NULL
         WHERE id = $1 AND status = 'sending' AND lease_until = $4
        RETURNING *
        """,
        outbox_id, code, error, lease_until,
    )


async def outbox_mark_retry(
    outbox_id: int,
    next_attempt_at: datetime,
    code: int | None,
    error: str | None,
    outcome: str,
    *,
    lease_until: datetime,
):
    """Back to "pending" until next_attempt_at; last_error is prefixed with the outcome, and an
    "ambiguous" outcome is counted in ambiguous_attempts.
    Only the attempt that holds the lease (lease_until it was given) may move the row."""
    pool = get_pool()
    if pool is None:
        return None
    last_error = f"{outcome}: {error}" if error else outcome
    return await pool.fetchrow(
        """
        UPDATE telegram_outbox
           SET status = 'pending', next_attempt_at = $2, last_error_code = $3, last_error = $4,
               updated_at = NOW(), attempts = attempts + 1, lease_until = NULL,
               ambiguous_attempts = ambiguous_attempts + CASE WHEN $6::text = 'ambiguous' THEN 1 ELSE 0 END
         WHERE id = $1 AND status = 'sending' AND lease_until = $5
        RETURNING *
        """,
        outbox_id, next_attempt_at, code, last_error, lease_until, outcome,
    )


async def outbox_try_lease(outbox_id: int, lease_seconds: float):
    """Atomically take a due pending row or a sending row with an expired lease → row or None."""
    pool = get_pool()
    if pool is None:
        return None
    return await pool.fetchrow(
        """
        UPDATE telegram_outbox
           SET status = 'sending', updated_at = NOW(),
               lease_until = NOW() + $2::double precision * INTERVAL '1 second'
         WHERE id = $1
           AND ((status = 'pending' AND (next_attempt_at IS NULL OR next_attempt_at <= NOW()))
             OR (status = 'sending' AND lease_until < NOW()))
        RETURNING *
        """,
        outbox_id, float(lease_seconds),
    )


async def outbox_claim_due(limit: int, lease_seconds: float) -> list:
    """Atomically lease up to limit rows for the outbox worker → list of rows ([] without a pool).

    Takes the same rows as outbox_try_lease: pending with next_attempt_at reached, or sending
    with an expired lease; the database clock decides. SKIP LOCKED: a row another worker or a
    repeated /send is leasing right now is left to it. The status predicate repeats the
    partial index condition, so the scan goes through telegram_outbox_due_idx."""
    pool = get_pool()
    if pool is None:
        return []
    return await pool.fetch(
        """
        UPDATE telegram_outbox
           SET status = 'sending', updated_at = NOW(),
               lease_until = NOW() + $2::double precision * INTERVAL '1 second'
         WHERE id IN (
                SELECT id
                  FROM telegram_outbox
                 WHERE status IN ('pending', 'sending')
                   AND ((status = 'pending' AND (next_attempt_at IS NULL OR next_attempt_at <= NOW()))
                     OR (status = 'sending' AND lease_until < NOW()))
                 ORDER BY next_attempt_at NULLS FIRST, id
                 LIMIT $1
                   FOR UPDATE SKIP LOCKED
               )
        RETURNING *
        """,
        int(limit), float(lease_seconds),
    )
