# Postgres MCP Pro (production)

DBA-oriented MCP ([crystaldba/postgres-mcp](https://github.com/crystaldba/postgres-mcp)) for Cursor / Claude Desktop / Claude Code.

- **URL:** `https://postgres-mcp.kolberg.uz/sse` (portal), plus two extra databases — see the table below
- **Mode:** `--access-mode=restricted` (read-only SQL)
- **Auth:** HTTP Basic Auth — same user/password as the Postgres role (`POSTGRES_MCP_USER` / `POSTGRES_MCP_PASSWORD`)

This is **not** the Kolberg domain MCP (tenant/JWT business tools). See [`MCP_SERVER.md`](MCP_SERVER.md). Domain MCP stays on `MCP_HOST` (default `api.kolberg.uz`).

## Servers and databases

Three Compose services, one per database of the `db` container. Image, mode, Basic Auth (`POSTGRES_MCP_HTPASSWD`) and the read-only role (`POSTGRES_MCP_USER`) are shared.

Accepted risk: one Basic Auth secret and one role open all three databases, without an IP allowlist or rate limit, so a leaked header exposes the portal, the Telegram log (including message payloads with users' names and phones) and the investment database at once. Mitigations: restricted mode, SELECT-only role, hidden columns. Tracked in [`SECURITY_ISSUES.md`](SECURITY_ISSUES.md) (#21).

| Server (client name) | Compose service | Database | Subdomain (env var) | Description |
|---|---|---|---|---|
| `kolberg-postgres` | `postgres-mcp` | `POSTGRES_V2_DB` (portal) | `postgres-mcp.kolberg.uz` (`POSTGRES_MCP_HOST`) | Database of the Kolberg financial portal (backend_v2) |
| `kolberg-tg-gateway-postgres` | `postgres-mcp-tg` | `tg_gateway` (`POSTGRES_MCP_TG_DB`) | `postgres-mcp-tg.kolberg.uz` (`POSTGRES_MCP_TG_HOST`) | Все сообщения и действия Telegram, которые относятся к финансовому порталу Corporate portal |
| `kolberg-short-term-invest-postgres` | `postgres-mcp-invest` | `short_term_invest` (`POSTGRES_MCP_INVEST_DB`) | `postgres-mcp-invest.kolberg.uz` (`POSTGRES_MCP_INVEST_HOST`) | База инвестиционных проектов (outside this repo, tables are maintained by n8n) |

### Where the description lives

An entry in `mcpServers` (`~/.claude.json`, Cursor, Claude Desktop) has **no `description` field**: a client only knows the server name, its type, URL and headers. So the description is kept in three places:

1. The server name (`kolberg-tg-gateway-postgres`, …) — the agent sees it in the tool names.
2. The database itself: `COMMENT ON DATABASE` is set by `make create-postgres-mcp-role` (`scripts/postgres_mcp_grant_extra_db.sql`, texts as in the table above). The agent reads it with a read-only query (restricted mode rejects `shobj_description()`, so read the catalog directly):

   ```sql
   SELECT d.datname, s.description
   FROM pg_database d
   JOIN pg_shdescription s ON s.objoid = d.oid AND s.classoid = 'pg_database'::regclass
   WHERE d.datname = current_database();
   ```

3. This document (and two lines in the local `CLAUDE.md`).

## One-time setup (after merge)

1. DNS and certificates — see [DNS and TLS](#dns-and-tls) below.
2. On the server `.env`, set:
   - `POSTGRES_MCP_HOST=postgres-mcp.kolberg.uz`
   - `POSTGRES_MCP_TG_HOST=postgres-mcp-tg.kolberg.uz`, `POSTGRES_MCP_INVEST_HOST=postgres-mcp-invest.kolberg.uz` (optional: Compose has these defaults)
   - `POSTGRES_MCP_TG_DB=tg_gateway`, `POSTGRES_MCP_INVEST_DB=short_term_invest` (optional: same defaults)
   - `POSTGRES_MCP_USER=…`
   - `POSTGRES_MCP_PASSWORD=…`
   - `POSTGRES_MCP_HTPASSWD=…` — output of `htpasswd -nbB "$POSTGRES_MCP_USER" "$POSTGRES_MCP_PASSWORD"` with each `$` escaped as `$$` for Compose.
3. Before merge: `make inspect-postgres-mcp-extra-dbs` (read-only, see [Inspection](#inspection-of-the-extra-databases)) and decide on extra hidden columns. Done 2026-12-04, results under [Extra databases](#extra-databases-scriptspostgres_mcp_grant_extra_dbsql).
4. User-triggered: `make deploy`.
5. `make create-postgres-mcp-role` — the portal role script and `up -d` of `postgres-mcp`, then `make grant-postgres-mcp-extra-dbs`: checks that `tg_gateway` and `short_term_invest` exist, runs the extra-database script for each, then `up -d` of `postgres-mcp-tg`, `postgres-mcp-invest`. The portal part runs first, so a missing extra database does not block a password rotation of the role. Both targets are idempotent: run them a second time to check; `make grant-postgres-mcp-extra-dbs` can be run alone.

## Several logins

`POSTGRES_MCP_HTPASSWD` may hold several entries, comma-separated and without spaces. Each client gets its own login; the Postgres role behind them stays the same. The portal assistant uses its own login (`PORTAL_ASSISTANT_POSTGRES_MCP_USER` / `PORTAL_ASSISTANT_POSTGRES_MCP_PASSWORD`), so it can be changed without touching the other clients.

1. `htpasswd -nB <login>` (asks for the password) and escape each `$` of the output as `$$`.
2. Add it on the server `.env` after a comma: `POSTGRES_MCP_HTPASSWD=<first entry>,<second entry>`.
3. `make postgres-mcp-apply-auth` recreates the three services. The logins live in Traefik labels and `make deploy` does not recreate these services, so without this step a new login does not work.
4. Check both logins with the commands from [Verification](#verification).

To remove a login, delete its entry and run the same target.

## DNS and TLS

DNS records and the edge setup live in kolberg-infra (`~/infra/edge`), not in this repo.

- `postgres-mcp-tg.kolberg.uz` and `postgres-mcp-invest.kolberg.uz` must resolve to the same Traefik host as the other `*.kolberg.uz` (a wildcard record or two explicit records).
- Certificates are issued by Traefik's `mytlschallenge` resolver (TLS-ALPN challenge). Without a DNS record the challenge fails and the router serves the default certificate — check both names before deploy:

  ```bash
  dig +short postgres-mcp-tg.kolberg.uz
  dig +short postgres-mcp-invest.kolberg.uz
  ```

- If the edge in front of Traefik terminates or filters TLS per hostname, add both names there as well.

## Hidden secrets

### Portal (`kolberg-postgres`)

`scripts/postgres_mcp_create_readonly_role.sql` grants SELECT on all tables, then revokes credentials:

- **Whole tables:** `django_session`, `accounts_otpchallenge`, `mcp_oauth_authorization_code`.
- **Personal data, whole tables:** `payroll_bank_employees`, `payroll_bank_employee_accounts`, `payroll_card_batches`, `payroll_card_payouts` (salary card payouts from the Kapitalbank transit account 23106: bank names, card accounts, masked cards, payment purposes with names). `ALTER DEFAULT PRIVILEGES` grants SELECT on a new table as soon as its migration runs, so migration `payroll/0008_card_payouts` itself revokes SELECT on these four tables from every role except the table owner; re-running `make create-postgres-mcp-role` later keeps them hidden.
- **Single columns** (`mcp_hidden_columns`): `accounts_user.password`, `*_token_enc` / `*_secret_enc` / webhook URL in `tenants_tenant` and `tenant_integration_configs`, `mcp_oauth_client.client_secret`, `invest_payout_schedule_share_links.token`, `telegram_deliveries.payload`. These tables get a column-level grant, so `SELECT *` on them fails — list columns explicitly. A column added to such a table later stays hidden until `make create-postgres-mcp-role` is re-run.

`tenant_requisites` (legal and bank details of our own companies, director's full name) is readable on purpose: these are details printed in documents. Identity document data must not be stored there.

`apps/common/test_postgres_mcp_role.py` fails CI if a model gains a secret-looking column that is not on these lists.

### Extra databases (`scripts/postgres_mcp_grant_extra_db.sql`)

The script grants CONNECT, USAGE on `public`, SELECT on all tables and sequences, and default privileges for every current owner (database owner plus owners of tables in `public`, e.g. tg-gateway and n8n users). It does not create the role or change its password.

Before `COMMIT` the script checks the result: if a hidden column is still readable by the role (`has_column_privilege`, which also counts PUBLIC grants) or a view over a hidden column is readable, the transaction is rolled back with an error.

Accepted risk: because of default privileges, a table created later (by tg-gateway or an n8n workflow) is readable through MCP immediately, without review. For `tg_gateway` the schema lives in this repo and is guarded by a test (below). For `short_term_invest` nothing guards it: re-run `make inspect-postgres-mcp-extra-dbs` after n8n schema changes and update the list below.

- **tg_gateway:** only `gateway_logs.error_text` is hidden (`str(exc)` from httpx, may contain the `bot<token>` URL). `gateway_logs` gets a column-level grant, so `SELECT *` on it fails — list columns explicitly. `payload`, `tg_response` and `callback_cooldown` are readable.
  Outbox (tg-gateway, `idempotency_key` in `/send`): `telegram_outbox.last_error` is hidden (the gateway redacts it, the column is hidden as a second line of defence); `telegram_outbox.bot_token_hash` (sha256 of the caller's bot token) is hidden too; `telegram_outbox.payload` has no bot token and stays readable. Bot tokens live in the schema `gateway_private` (table `bot_tokens`), which this script never grants, so MCP cannot read it. Only if tg-gateway cannot create that schema, it falls back to `public.telegram_bot_tokens`: the gateway revokes it from PUBLIC and from the MCP role (`TG_GATEWAY_MCP_ROLE`, taken from `POSTGRES_MCP_USER`) on creation, and `bot_token` is also in the hidden list. `GET /health` shows the store in `token_store` (`private`, `public_revoked` or `none`). After deploying the outbox run `make grant-postgres-mcp-extra-dbs`: until then `telegram_outbox.last_error` is readable.
  Inspection 2026-12-04 (63 028 rows in `gateway_logs`): no bot-token matches in `payload`, `tg_response` or `error_text`; `first_name`/`last_name`/`phone_number` keys found in `payload` (about 9.8k / 6.7k / 11 rows) and `tg_response` (about 39k / 27k / 37 rows). Owner's decision (2026-12-04): names and phones of Telegram users are not hidden, `payload` and `tg_response` stay open. `error_text` stays hidden as a precaution against a token in an httpx error. No PUBLIC grants, no views.
- **short_term_invest:** no hidden columns. Inspected 2026-12-04: four tables owned by `ddavlet`, no PUBLIC grants, no views; no token, phone, card, passport, PINFL or e-mail matches in any text/numeric column. Decision: open fully. If n8n adds columns with personal data, hide them in `mcp_extra_hidden_columns` (profile `short_term_invest`).

  | Table | Columns checked | Decision |
  |---|---|---|
  | `project` | `id`, `name` (project name), `comment`, `currency` | open |
  | `investments` | `id`, `amount`, `date`, `comment`, `project`, `currency` | open |
  | `schedule` | `id`, `date`, `sum`, `payed`, `amount_payed`, `comment`, `project`, `currency` | open |
  | `payments` | `id`, `date`, `amount`, `comment`, `project`, `confirmed`, `currency`, `schedule_id` | open |

`apps/common/test_postgres_mcp_role.py` checks the tg_gateway schema in `tg-gateway/db.py`: every column is either hidden or listed as reviewed in `TG_REVIEWED_OPEN_COLUMNS`, and every secret-looking column is hidden. `Backend Tests` also runs on changes to `tg-gateway/db.py` and `scripts/postgres_mcp_*.sql`.

## Inspection of the extra databases

`make inspect-postgres-mcp-extra-dbs` runs `scripts/postgres_mcp_inspect_extra_db.sql` against `tg_gateway` and `short_term_invest` with `default_transaction_read_only=on`. It prints only schema metadata (schemas, tables with owners and ACL, column-level ACL, views with the columns they read, columns with types, columns with suspicious names) and counters — never values. For `tg_gateway`: bot-token and Telegram personal-data keys in `gateway_logs`. For `short_term_invest`: per text/JSON/numeric column, rows matching a bot token, an Uzbek phone, a 16-digit card number, a passport series, a 14-digit PINFL and an e-mail. Names in free text (`fio`, `details`) are not detected by value — decide by the column list. Use it before merge and whenever the schema changes.

## Client config (Claude Code `~/.claude.json`, Cursor, Claude Desktop)

The same Basic Auth header works for all three servers. Do not commit the real value.

```json
{
  "mcpServers": {
    "kolberg-postgres": {
      "type": "sse",
      "url": "https://postgres-mcp.kolberg.uz/sse",
      "headers": {
        "Authorization": "Basic <base64(POSTGRES_MCP_USER:POSTGRES_MCP_PASSWORD)>"
      }
    },
    "kolberg-tg-gateway-postgres": {
      "type": "sse",
      "url": "https://postgres-mcp-tg.kolberg.uz/sse",
      "headers": {
        "Authorization": "Basic <base64(POSTGRES_MCP_USER:POSTGRES_MCP_PASSWORD)>"
      }
    },
    "kolberg-short-term-invest-postgres": {
      "type": "sse",
      "url": "https://postgres-mcp-invest.kolberg.uz/sse",
      "headers": {
        "Authorization": "Basic <base64(POSTGRES_MCP_USER:POSTGRES_MCP_PASSWORD)>"
      }
    }
  }
}
```

## Verification

```bash
for host in postgres-mcp.kolberg.uz postgres-mcp-tg.kolberg.uz postgres-mcp-invest.kolberg.uz; do
  # No auth → 401
  curl -sI "https://$host/sse" | head -n1
  # With auth → not 401
  curl -sI -u "$POSTGRES_MCP_USER:$POSTGRES_MCP_PASSWORD" "https://$host/sse" | head -n1
done
```

From an MCP client: `list_schemas` / read-only `execute_sql` should work; writes should fail. On `kolberg-tg-gateway-postgres`, selecting `gateway_logs.error_text` must fail with permission denied; `gateway_logs.payload` is readable. The same for `telegram_outbox.last_error`; the schema `gateway_private` must be unavailable.

## Failure modes

| Symptom | Likely cause |
|---------|----------------|
| 401 | Wrong Basic Auth / bad `POSTGRES_MCP_HTPASSWD` escaping / a new login without `make postgres-mcp-apply-auth` |
| Certificate error on a new subdomain | No DNS record for it — see [DNS and TLS](#dns-and-tls) |
| SQL auth errors | Role not created or password mismatch — re-run `make create-postgres-mcp-role` |
| `permission denied` on a new n8n table in `short_term_invest` | Table owner appeared after the last run — re-run `make grant-postgres-mcp-extra-dbs` |
| `Hidden column … is readable` / `View … exposes hidden column` from the grant script | A PUBLIC grant or a view over a hidden column — revoke that grant or the role's access to the view, then re-run |
| `permission denied` on `SELECT * FROM gateway_logs` | Expected: `error_text` is hidden; list columns explicitly |
| Writes succeed | Misconfiguration — must be restricted + SELECT-only role; stop and fix before continuing |
