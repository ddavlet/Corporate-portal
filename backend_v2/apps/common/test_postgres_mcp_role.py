import re
from pathlib import Path
from unittest import skipUnless

from django.apps import apps
from django.test import SimpleTestCase

ROLE_SQL = Path(__file__).resolve().parents[3] / "scripts" / "postgres_mcp_create_readonly_role.sql"

# Column names that look like credentials: password hashes, tokens, encrypted secrets, sessions.
SECRET_COLUMN_RE = re.compile(r"(password|secret|token|hash|_enc$|webhook_url|^session_(key|data)$)")

# Matches the pattern but holds no secret.
NOT_SECRET = {
    ("mcp_oauth_client", "token_endpoint_auth_method"),
    ("mcp_oauth_client", "client_secret_expires_at"),  # a timestamp, not the secret
    # LLM token counts, not credentials
    ("ai_assistant_usagerecord", "input_tokens"),
    ("ai_assistant_usagerecord", "output_tokens"),
    ("ai_assistant_usagerecord", "cache_read_tokens"),
    ("ai_assistant_usagerecord", "cache_creation_tokens"),
    # Assistant request edits: hashes of request states, not credentials.
    ("mcp_assistant_request_snapshot", "before_hash"),
    ("mcp_assistant_request_snapshot", "after_hash"),
    # SHA-256 of an already used single-use confirm token; the token itself is an HMAC
    # bound to SECRET_KEY, the caller and the request state, and cannot be rebuilt from it.
    ("mcp_assistant_confirm_token", "token_hash"),
}


# The production container mounts only backend_v2/, so the script is checked in CI only.
@skipUnless(ROLE_SQL.exists(), "scripts/ is not available (backend_v2-only checkout)")
class PostgresMcpReadonlyRoleTests(SimpleTestCase):
    """The Postgres MCP read-only role must not be able to read credentials.

    scripts/postgres_mcp_create_readonly_role.sql grants SELECT on every table and then
    revokes secrets (whole tables or single columns). A new secret-looking model field
    must be added to one of those lists, otherwise it becomes readable through MCP.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        sql = ROLE_SQL.read_text()
        tables_block = sql.split("FROM (VALUES", 1)[1].split(") AS t(tbl)", 1)[0]
        cls.hidden_tables = set(re.findall(r"\('([a-z0-9_]+)'\)", tables_block))
        columns_block = sql.split("INSERT INTO mcp_hidden_columns (tbl, col) VALUES", 1)[1].split(";", 1)[0]
        cls.hidden_columns = set(re.findall(r"\('([a-z0-9_]+)',\s*'([a-z0-9_]+)'\)", columns_block))

    def test_known_secrets_are_hidden(self):
        self.assertTrue(
            {"django_session", "accounts_otpchallenge", "mcp_oauth_authorization_code"} <= self.hidden_tables
        )
        self.assertIn(("accounts_user", "password"), self.hidden_columns)
        self.assertIn(("tenant_integration_configs", "n8n_integration_token_enc"), self.hidden_columns)

    def test_telegram_delivery_payload_is_hidden(self):
        # The journal keeps the full text of undelivered messages (names, amounts).
        self.assertIn(("telegram_deliveries", "payload"), self.hidden_columns)

    def test_every_secret_looking_model_column_is_hidden(self):
        exposed = []
        for model in apps.get_models(include_auto_created=True):
            table = model._meta.db_table
            if table in self.hidden_tables:
                continue
            for field in model._meta.concrete_fields:
                key = (table, field.column)
                if SECRET_COLUMN_RE.search(field.column) and key not in NOT_SECRET and key not in self.hidden_columns:
                    exposed.append(f"{table}.{field.column}")
        self.assertEqual(
            exposed,
            [],
            "Add these columns to mcp_hidden_columns (or NOT_SECRET) in "
            "scripts/postgres_mcp_create_readonly_role.sql",
        )

    def test_hidden_entries_point_to_existing_model_columns(self):
        columns_by_table = {}
        for model in apps.get_models(include_auto_created=True):
            columns_by_table[model._meta.db_table] = {f.column for f in model._meta.concrete_fields}
        self.assertEqual(self.hidden_tables - columns_by_table.keys(), set())
        stale = {(t, c) for t, c in self.hidden_columns if c not in columns_by_table.get(t, set())}
        self.assertEqual(stale, set())


EXTRA_SQL = ROLE_SQL.with_name("postgres_mcp_grant_extra_db.sql")
TG_DB_PY = ROLE_SQL.parents[1] / "tg-gateway" / "db.py"

BACKEND_WORKFLOW = ROLE_SQL.parents[1] / ".github" / "workflows" / "backend-tests.yml"

TG_HIDDEN_LOG_COLUMNS = {"error_text"}
# telegram_outbox.last_error is redacted by the gateway and still hidden; bot_token must never be open,
# bot_token_hash (sha256 of the caller's token) is hidden as derived from a secret.
TG_HIDDEN_OUTBOX_COLUMNS = {"last_error", "bot_token_hash"}
TG_HIDDEN_TOKEN_COLUMNS = {"bot_token"}
# Schema of the preferred bot token store: no USAGE for the MCP role, never granted by the script.
TG_PRIVATE_SCHEMA = "gateway_private"
# tg-gateway columns reviewed and left readable through Postgres MCP (no secrets).
# payload / tg_response hold Telegram user data (names, phones); open by the owner's decision
# of 2026-12-04 (inspection found no bot tokens there).
# A new column in tg-gateway/db.py must be added here or to mcp_extra_hidden_columns.
TG_REVIEWED_OPEN_COLUMNS = {
    "gateway_logs": {
        "id", "ts", "direction", "endpoint", "action", "tenant_id", "recipient_id",
        "message_id", "ok", "status_code", "payload", "tg_response",
    },
    "callback_cooldown": {"recipient_id", "cb_key", "last_called"},
    # Outbox of idempotent sends: payload is the send request without bot_token.
    "telegram_outbox": {
        "id", "idempotency_key", "tenant_id", "bot_id", "action", "recipient_id", "payload",
        "status", "attempts", "next_attempt_at", "lease_until", "last_error_code", "message_id",
        "ambiguous_attempts", "created_at", "updated_at", "sent_at",
    },
    # Fallback bot token store (public schema): only the public bot id and the timestamp are open.
    "telegram_bot_tokens": {"bot_id", "updated_at"},
}
DESCRIPTIONS = {
    "tg_gateway": "Все сообщения и действия Telegram, которые относятся к финансовому порталу Corporate portal",
    "short_term_invest": "База инвестиционных проектов",
}


def _gateway_tables():
    """(schema, table, body) of every CREATE TABLE in tg-gateway/db.py; schema "public" if not qualified."""
    source = TG_DB_PY.read_text()
    return [
        (schema or "public", table, body)
        for schema, table, body in re.findall(
            r"CREATE TABLE IF NOT EXISTS (?:(\w+)\.)?(\w+) \((.*?)\"\"\"", source, re.S
        )
    ]


def _gateway_columns():
    """Columns of the tg-gateway tables in schema public, as created by tg-gateway/db.py.

    Tables in other schemas (gateway_private) are not readable through MCP and are left out.
    """
    source = TG_DB_PY.read_text()
    columns = {}
    for schema, table, body in _gateway_tables():
        if schema != "public":
            continue
        columns.setdefault(table, set()).update(re.findall(r"^\s*([a-z_]+)\s+[A-Z]", body, re.M))
    for table, body in re.findall(r"ALTER TABLE (\w+)(.*?)\"\"\"", source, re.S):
        columns.setdefault(table, set()).update(re.findall(r"ADD COLUMN IF NOT EXISTS (\w+)", body))
    return columns


@skipUnless(EXTRA_SQL.exists() and TG_DB_PY.exists(), "scripts/ or tg-gateway/ is not available")
class PostgresMcpExtraDbsTests(SimpleTestCase):
    """scripts/postgres_mcp_grant_extra_db.sql opens tg_gateway and short_term_invest to Postgres MCP.

    In tg_gateway.gateway_logs, error_text may hold a bot token from an httpx error, so it must stay
    hidden from mcp_readonly. payload and tg_response are open by the owner's decision.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.sql = EXTRA_SQL.read_text()
        columns_block = cls.sql.split(
            "INSERT INTO mcp_extra_hidden_columns (profile, tbl, col) VALUES", 1
        )[1].split(";", 1)[0]
        cls.hidden = set(re.findall(r"\('([a-z0-9_]+)',\s*'([a-z0-9_]+)',\s*'([a-z0-9_]+)'\)", columns_block))
        descr_block = cls.sql.split(") AS d(profile, descr)", 1)[0].rsplit("FROM (VALUES", 1)[1]
        cls.descriptions = dict(re.findall(r"\('([a-z0-9_]+)',\s*'([^']+)'\)", descr_block))

    def _hidden_for(self, profile):
        return {(tbl, col) for p, tbl, col in self.hidden if p == profile}

    def test_tg_gateway_hides_error_text(self):
        self.assertTrue(
            {("gateway_logs", col) for col in TG_HIDDEN_LOG_COLUMNS} <= self._hidden_for("tg_gateway")
        )

    def test_tg_hidden_entries_exist_in_gateway_schema(self):
        columns = _gateway_columns()
        self.assertIn("gateway_logs", columns)
        stale = {(t, c) for t, c in self._hidden_for("tg_gateway") if c not in columns.get(t, set())}
        self.assertEqual(stale, set())

    def test_tg_hidden_set_is_exact(self):
        hidden = self._hidden_for("tg_gateway")
        self.assertEqual({col for tbl, col in hidden if tbl == "gateway_logs"}, TG_HIDDEN_LOG_COLUMNS)
        self.assertNotIn("callback_cooldown", {tbl for tbl, _ in hidden})
        self.assertEqual({col for tbl, col in hidden if tbl == "telegram_outbox"}, TG_HIDDEN_OUTBOX_COLUMNS)
        self.assertEqual({col for tbl, col in hidden if tbl == "telegram_bot_tokens"}, TG_HIDDEN_TOKEN_COLUMNS)
        self.assertLessEqual({p for p, _, _ in self.hidden}, set(DESCRIPTIONS))

    def test_every_gateway_column_is_hidden_or_reviewed(self):
        hidden = self._hidden_for("tg_gateway")
        unreviewed = sorted(
            f"{tbl}.{col}"
            for tbl, cols in _gateway_columns().items()
            for col in cols
            if (tbl, col) not in hidden and col not in TG_REVIEWED_OPEN_COLUMNS.get(tbl, set())
        )
        self.assertEqual(
            unreviewed,
            [],
            "Add these tg-gateway columns to mcp_extra_hidden_columns in "
            "scripts/postgres_mcp_grant_extra_db.sql or to TG_REVIEWED_OPEN_COLUMNS",
        )

    def test_reviewed_and_hidden_gateway_columns_do_not_overlap(self):
        overlap = {
            (tbl, col) for tbl, col in self._hidden_for("tg_gateway")
            if col in TG_REVIEWED_OPEN_COLUMNS.get(tbl, set())
        }
        self.assertEqual(overlap, set())

    def test_every_secret_looking_gateway_column_is_hidden(self):
        hidden = self._hidden_for("tg_gateway")
        exposed = sorted(
            f"{tbl}.{col}"
            for tbl, cols in _gateway_columns().items()
            for col in cols
            if SECRET_COLUMN_RE.search(col) and (tbl, col) not in hidden
        )
        self.assertEqual(exposed, [])

    def test_bot_token_columns_are_always_hidden(self):
        hidden = self._hidden_for("tg_gateway")
        self.assertIn(("telegram_bot_tokens", "bot_token"), hidden)
        self.assertIn(("telegram_outbox", "last_error"), hidden)
        columns = _gateway_columns()
        self.assertEqual(columns.get("telegram_bot_tokens"), {"bot_id", "bot_token", "updated_at"})
        exposed = sorted(
            f"{tbl}.{col}" for tbl, cols in columns.items() for col in cols
            if "token" in col and (tbl, col) not in hidden
        )
        self.assertEqual(exposed, [])
        self.assertNotIn("bot_token", columns.get("telegram_outbox", set()))

    def test_private_schema_tables_are_parsed_and_left_out(self):
        tables = {(schema, table) for schema, table, _ in _gateway_tables()}
        self.assertIn((TG_PRIVATE_SCHEMA, "bot_tokens"), tables)
        self.assertIn(("public", "telegram_bot_tokens"), tables)
        self.assertIn(("public", "telegram_outbox"), tables)
        self.assertEqual({schema for schema, _ in tables}, {"public", TG_PRIVATE_SCHEMA})
        self.assertNotIn("bot_tokens", _gateway_columns())

    def test_script_grants_on_schema_public_only(self):
        code = re.sub(r"--[^\n]*", "", self.sql)
        self.assertNotIn(TG_PRIVATE_SCHEMA, code)
        schemas = set(re.findall(r"(?i)\bSCHEMA\s+(\w+)", code))
        self.assertEqual(schemas, {"public"})

    def test_script_verifies_hidden_columns_before_commit(self):
        body = self.sql.rsplit("COMMIT;", 1)[0]
        check = body.rsplit("DO $$", 1)[1]
        self.assertIn("has_column_privilege", check)
        self.assertIn("pg_rewrite", check)  # views over hidden columns
        self.assertIn("RAISE EXCEPTION", check)

    def test_settings_read_after_connect_are_set_after_connect(self):
        # \connect starts a new session, so SET before it is lost; the check DO block after
        # \connect failed in prod with "unrecognized configuration parameter mcp_extra.profile".
        after_connect = self.sql.split("\\connect :app_db", 1)[1]
        for name in set(re.findall(r"current_setting\('(mcp_extra\.[a-z_]+)'\)", after_connect)):
            setter = f"SET {name} = "
            self.assertIn(setter, after_connect, f"{name} is read after \\connect but not set there")
            self.assertLess(
                after_connect.index(setter),
                after_connect.index(f"current_setting('{name}')"),
                f"{name} is read before it is set after \\connect",
            )

    @skipUnless(BACKEND_WORKFLOW.exists(), ".github/ is not available")
    def test_backend_ci_runs_on_guarded_files(self):
        workflow = BACKEND_WORKFLOW.read_text()
        for path in ('"tg-gateway/db.py"', '"scripts/postgres_mcp_*.sql"'):
            self.assertIn(path, workflow)

    def test_descriptions_present(self):
        self.assertEqual(self.descriptions, DESCRIPTIONS)
        self.assertIn("COMMENT ON DATABASE", self.sql)
        # Every described profile is accepted by the profile check, and nothing else is.
        allowed = re.search(r"NOT IN \(([^)]*)\)", self.sql).group(1)
        self.assertEqual(set(re.findall(r"'([a-z0-9_]+)'", allowed)), set(DESCRIPTIONS))

    def test_script_does_not_write_data(self):
        code = re.sub(r"--[^\n]*", "", self.sql).replace("ON COMMIT DROP", "")
        for keyword in ("UPDATE", "DELETE", "DROP", "TRUNCATE", "CREATE ROLE", "ALTER ROLE"):
            self.assertNotRegex(code, rf"(?i)\b{keyword}\b")
        self.assertEqual(set(re.findall(r"(?i)\bINSERT\s+INTO\s+(\w+)", code)), {"mcp_extra_hidden_columns"})
        self.assertEqual(
            re.findall(r"(?i)\bCREATE\s+\w+(?:\s+\w+)?", code), ["CREATE TEMP TABLE"]
        )
        self.assertEqual(set(re.findall(r"(?i)\bALTER\s+(\w+)", code)), {"DEFAULT"})
