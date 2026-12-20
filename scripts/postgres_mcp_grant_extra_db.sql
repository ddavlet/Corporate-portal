-- Params (psql): mcp_user, app_db, profile (tg_gateway | short_term_invest)
-- Grants the existing Postgres MCP read-only role access to one extra database of the db container.
-- The role and its password are created by postgres_mcp_create_readonly_role.sql; this script
-- does not touch them.
-- Safe: GRANT/REVOKE/ALTER DEFAULT PRIVILEGES/COMMENT ON DATABASE only (plus a session-local TEMP table).
-- Guarded by backend_v2/apps/common/test_postgres_mcp_role.py — keep the VALUES formats.

\set ON_ERROR_STOP on
\encoding UTF8

SET mcp_extra.profile = :'profile';
DO $$
BEGIN
    IF current_setting('mcp_extra.profile') NOT IN ('tg_gateway', 'short_term_invest') THEN
        RAISE EXCEPTION 'Unknown profile: %', current_setting('mcp_extra.profile');
    END IF;
END $$;

SELECT format('GRANT CONNECT ON DATABASE %I TO %I', :'app_db', :'mcp_user')\gexec

\connect :app_db

-- \connect opens a new session: custom settings from before it are gone, set them again here.
SET mcp_extra.profile = :'profile';
SET mcp_extra.mcp_user = :'mcp_user';

-- One transaction: re-running the script never leaves hidden columns readable between GRANT and REVOKE.
BEGIN;

SELECT format('GRANT USAGE ON SCHEMA public TO %I', :'mcp_user')\gexec
SELECT format('GRANT SELECT ON ALL TABLES IN SCHEMA public TO %I', :'mcp_user')\gexec
SELECT format('GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO %I', :'mcp_user')\gexec

-- Future tables must grant SELECT to the mcp user. These databases are written by several roles
-- (database owner, tg-gateway, n8n), so every current owner gets default privileges.
-- Accepted risk: a new table becomes readable through MCP without review. For tg_gateway the
-- schema is guarded by test_postgres_mcp_role.py; for short_term_invest (n8n, outside this repo)
-- re-run make inspect-postgres-mcp-extra-dbs after schema changes — see docs/POSTGRES_MCP.md.
SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT SELECT ON %s TO %I',
              o.owner, k.kind, :'mcp_user')
FROM (
    SELECT pg_get_userbyid(datdba) AS owner FROM pg_database WHERE datname = current_database()
    UNION
    SELECT pg_get_userbyid(c.relowner)
    FROM pg_class c
    WHERE c.relnamespace = 'public'::regnamespace
      AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
) AS o
CROSS JOIN (VALUES ('TABLES'), ('SEQUENCES')) AS k(kind)
WHERE o.owner <> :'mcp_user'
ORDER BY o.owner, k.kind\gexec

-- Hidden columns per profile. The table grant is replaced with a column-level grant on every
-- other column, so `SELECT *` on these tables fails — list the columns explicitly.
-- tg_gateway.gateway_logs: error_text holds str(exc) from httpx, which may contain the bot<token> URL.
-- payload / tg_response (Telegram user data: names, phones) stay readable by the owner's decision
-- of 2026-12-04 — see docs/POSTGRES_MCP.md.
-- tg_gateway.telegram_outbox: last_error is redacted by the gateway, hidden as a second line of defence;
-- bot_token_hash (sha256 of the caller's bot token) is hidden as derived from a secret.
-- tg_gateway.telegram_bot_tokens: fallback token store (only when tg-gateway cannot create the
-- gateway_private schema); the gateway already revokes it from the MCP role on creation.
-- gateway_private.* is never granted here: this script works on schema public only.
-- A column added later to one of these tables stays hidden until the script is re-run.
CREATE TEMP TABLE mcp_extra_hidden_columns (profile text, tbl text, col text) ON COMMIT DROP;
INSERT INTO mcp_extra_hidden_columns (profile, tbl, col) VALUES
    ('tg_gateway', 'gateway_logs', 'error_text'),
    ('tg_gateway', 'telegram_outbox', 'last_error'),
    ('tg_gateway', 'telegram_outbox', 'bot_token_hash'),
    ('tg_gateway', 'telegram_bot_tokens', 'bot_token');

-- Table-level REVOKE also drops any column-level grants left from a previous run.
SELECT format('REVOKE SELECT ON TABLE %I FROM %I', t.tbl, :'mcp_user')
FROM (SELECT DISTINCT tbl FROM mcp_extra_hidden_columns WHERE profile = :'profile') AS t
WHERE to_regclass('public.' || quote_ident(t.tbl)) IS NOT NULL\gexec

SELECT format('GRANT SELECT (%s) ON TABLE %I TO %I',
              string_agg(quote_ident(c.column_name), ', ' ORDER BY c.ordinal_position),
              c.table_name, :'mcp_user')
FROM information_schema.columns c
WHERE c.table_schema = 'public'
  AND c.table_name IN (SELECT tbl FROM mcp_extra_hidden_columns WHERE profile = :'profile')
  AND NOT EXISTS (
      SELECT 1 FROM mcp_extra_hidden_columns h
      WHERE h.profile = :'profile' AND h.tbl = c.table_name AND h.col = c.column_name
  )
GROUP BY c.table_name\gexec

-- Description visible to the agent: pg_shdescription joined to pg_database (restricted mode rejects shobj_description()).
SELECT format('COMMENT ON DATABASE %I IS %L', :'app_db', d.descr)
FROM (VALUES
    ('tg_gateway', 'Все сообщения и действия Telegram, которые относятся к финансовому порталу Corporate portal'),
    ('short_term_invest', 'База инвестиционных проектов')
) AS d(profile, descr)
WHERE d.profile = :'profile'\gexec

-- Verify the result, not the statements: a hidden column stays readable through a PUBLIC grant
-- (REVOKE from the mcp user does not remove it) or through a view over it (a view runs with its
-- owner's rights and is covered by GRANT ... ON ALL TABLES). Any such path aborts the transaction.
DO $$
DECLARE
    h record;
    v record;
BEGIN
    FOR h IN
        SELECT tbl, col, to_regclass('public.' || quote_ident(tbl)) AS rel
        FROM mcp_extra_hidden_columns
        WHERE profile = current_setting('mcp_extra.profile')
    LOOP
        CONTINUE WHEN h.rel IS NULL
            OR NOT EXISTS (SELECT 1 FROM pg_attribute a
                           WHERE a.attrelid = h.rel AND a.attname = h.col AND NOT a.attisdropped);
        IF has_column_privilege(current_setting('mcp_extra.mcp_user'), h.rel, h.col, 'SELECT') THEN
            RAISE EXCEPTION 'Hidden column %.% is readable by %', h.tbl, h.col,
                current_setting('mcp_extra.mcp_user');
        END IF;
        FOR v IN
            SELECT DISTINCT r.ev_class::regclass AS view_name
            FROM pg_depend d
            JOIN pg_rewrite r ON r.oid = d.objid
            JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
            WHERE d.classid = 'pg_rewrite'::regclass
              AND d.refclassid = 'pg_class'::regclass
              AND d.refobjid = h.rel
              AND a.attname = h.col
              AND r.ev_class <> h.rel
        LOOP
            IF has_any_column_privilege(current_setting('mcp_extra.mcp_user'), v.view_name, 'SELECT') THEN
                RAISE EXCEPTION 'View % exposes hidden column %.% to %', v.view_name, h.tbl, h.col,
                    current_setting('mcp_extra.mcp_user');
            END IF;
        END LOOP;
    END LOOP;
END $$;

COMMIT;
