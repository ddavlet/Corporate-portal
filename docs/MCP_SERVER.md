# Kolberg MCP Server

Reference documentation for the **Kolberg Data Server** — a [Model Context Protocol](https://modelcontextprotocol.io) server that lets AI assistants (Claude, ChatGPT, the portal's Telegram AI assistant) work with **one company's** Kolberg data: requests, finances, reports, payroll, investments, budgets, tasks and directories.

Source: [`backend_v2/apps/mcp_server/`](../backend_v2/apps/mcp_server/) · Design: [`docs/superpowers/specs/2026-09-30-tenant-mcp-design.md`](superpowers/specs/2026-09-30-tenant-mcp-design.md)

---

## 1. Overview

- **Two ways to connect.** On a company host, `https://<subdomain>.kolberg.uz/mcp` (e.g. `https://lemonfit.kolberg.uz/mcp`), one connector = one company; the tenant comes from the host. On the shared portal host, `https://<PORTAL_SHARED_HOST>/mcp` (`app.kolberg.uz`), one connector serves all the user's companies (§2.1). No tool takes `tenant_id`.
- **61 tools** (count pinned by `McpToolAccessRegistryTests`). Everything is read-only except the tasks tools (`create_task`, `update_task_status`, `add_task_comment`, `edit_task`, `delete_task`) and the assistant action tools (§7.14).
- **Filtered per user.** `list_tools` returns only the tools allowed by the company's enabled modules and the user's roles (§5). Calling a hidden tool behaves exactly like calling a nonexistent one (`Unknown tool: <name>`).
- **Transport:** streamable HTTP (stateless). **Framework:** `MCPServer` from the `mcp` Python SDK 2.x, running inside the Django project (same ORM, same tenant rules as the web API).

The former shared endpoint `https://api.kolberg.uz/mcp` and the stdio mode (`run_mcp_server`, `KOLBERG_JWT_TOKEN`) were removed.

---

## 2. Connecting a client

**Claude** (claude.ai / Desktop): Settings → Connectors → *Add custom connector* → URL `https://<subdomain>.kolberg.uz/mcp`.

**ChatGPT**: Settings → Security and login → enable *Developer mode*; then Connectors → *Create* → URL `https://<subdomain>.kolberg.uz/mcp`, Authentication: **OAuth**.

The client discovers OAuth automatically and opens the company's login page (`https://<subdomain>.kolberg.uz/mcp/login/`). The user enters their portal username and the one-time code sent by **that company's** Telegram bot. Requirements: the company has MCP enabled (§3) and the user is an active member of it.

A user who works in several companies either adds one connector per company, or one connector on the shared host (§2.1).

### 2.1 Shared host (one connector for all companies)

URL `https://app.kolberg.uz/mcp` (the host from `PORTAL_SHARED_HOST`). Login at `/mcp/login/`: portal username and a Telegram one-time code; the code is sent by a company of the user that has MCP and Telegram OTP enabled. The access token is bound to the user, not to a company (claim `mcp_user_scope`).

- Every company tool accepts an optional `company` argument (subdomain, case-insensitive, or numeric id; a subdomain wins over an id). With one available company it can be omitted; with several it is required. Unknown, foreign, inactive and MCP-disabled companies give the same error.
- `list_my_companies()` returns the user's available companies with roles. Call it first.
- `list_tools` is the union of tools visible in any of the user's companies; rights and modules are re-checked on each call in the chosen company.
- OAuth `redirect_uri` is restricted by `MCP_SHARED_REDIRECT_HOSTS` (§3). The login page and the OTP message name the client and the host the code goes to.
- Off switch: `MCP_SHARED_HOST_ENABLED=false` (§3).

---

## 3. Switches

| Switch | Where | Effect |
|---|---|---|
| `MCP_HTTP_ENABLED` | `docker-compose.yml` (`backend_v2` env) | Global on/off. Off → `/mcp` and discovery return 404 on every host. |
| `Tenant.mcp_enabled` | Django admin / DB | Per company. Off (or tenant inactive / unknown subdomain) → 404 on that host. |
| `MCP_ASSISTANT_*` | env (`config/settings.py`) | Limits of the assistant action tools, see §7.14. Emergency stop: set the `*_PER_TENANT_DAY` limits (including `MCP_ASSISTANT_EDIT_PER_TENANT_DAY`) and `MCP_ASSISTANT_NOTIFY_ME_PER_USER_DAY` to `0`, restart `backend_v2`. |
| `MCP_ALLOWED_ORIGINS` | env, default `https://claude.ai,https://claude.com,https://chatgpt.com` | Browser `Origin`s allowed to call `/mcp`. Requests without `Origin` (server-to-server) are allowed; any other `Origin` → 403. |
| `MCP_SHARED_HOST_ENABLED` | `docker-compose.yml` (`backend_v2` env), default `true` | Shared host only: off → `/mcp` and `/.well-known/oauth-*` on `PORTAL_SHARED_HOST` return 404; company hosts are not affected. |
| `MCP_SHARED_REDIRECT_HOSTS` | env, default `claude.ai,claude.com,chatgpt.com` | Shared host only: OAuth `redirect_uri` must be `https` on one of these hosts (exact match) or a loopback address; otherwise `/mcp/register` → 400 `invalid_redirect_uri`, `/mcp/authorize` → `unauthorized_client`. Tenant hosts are not checked. |

---

## 4. Authentication

### 4.1 OAuth (people)

Discovery is served per host by `config/asgi.py`:

- `/.well-known/oauth-protected-resource[/mcp]` → `resource` = `authorization_servers` = `https://<subdomain>.kolberg.uz/mcp`
- `/.well-known/oauth-authorization-server[/mcp]` → issuer `https://<subdomain>.kolberg.uz/mcp`, endpoints `/mcp/authorize`, `/mcp/token`, `/mcp/register`; DCR, PKCE `S256`, `authorization_code` + `refresh_token`.
- Any 401 carries `WWW-Authenticate: Bearer … resource_metadata="https://<subdomain>.kolberg.uz/.well-known/oauth-protected-resource"`.

Flow and checks:

1. `authorize` — if the client sends an RFC 8707 `resource` that is not this host's `/mcp`, the request fails (`invalid_request`). The tenant id is put into the signed login parameters.
2. `/mcp/login/` (Django, `McpLoginView`) — the signed tenant must equal the host tenant; the user must be an active member; the OTP is sent/verified with `tenant=<this company>`. The authorization code stores the tenant.
3. `token` — a code issued for another tenant is rejected. Issued JWTs carry the claim **`mcp_tenant_id`**.
4. Every MCP request — the access token's `mcp_tenant_id` must equal the host tenant, otherwise 401. Refresh tokens are exchanged only on their own host.

On the shared host (§2.1) the flow is the same without a tenant in the login parameters; tokens carry **`mcp_user_scope`** instead of `mcp_tenant_id` and are accepted only there. A token with both claims is rejected. Refresh rotation does not revoke old refresh tokens (`token_blacklist` is not installed): a leaked user-scope refresh token works in all the user's companies until it expires.

Token isolation: tokens with neither claim (portal tokens, tokens from the old shared endpoint) are not accepted by MCP, and the portal API (`PortalJWTAuthentication`, also the n8n integration auth) **rejects** tokens that have `mcp_tenant_id` or `mcp_user_scope`. A leaked connector token cannot be used against the portal API.

Lifetimes: access `MCP_ACCESS_TOKEN_MINUTES` (default 60), refresh `MCP_REFRESH_TOKEN_DAYS` (default 7).

### 4.2 Telegram AI assistant (internal)

The Telegram AI assistant (`apps/modules/ai_assistant/mcp_client.py`) calls MCP over the internal Docker network (`MCP_INTERNAL_URL`) with the company subdomain as `Host`. It mints a short-lived access token (no refresh token) for **the user who asked**, with `mcp_tenant_id=<company>`; the token is checked like an OAuth token (§4.1), so the assistant sees exactly what this user may see.

### 4.3 No other ways in

The only ways in are OAuth on a company host, OAuth on the shared host (§2.1) and the assistant's internal token (§4.2). Service keys (`X-Service-Key`, model `McpServiceCredential`) were removed in December 2026: the header is ignored, and a request without a valid bearer token gets 401.

---

## 5. Tool visibility

A tool is listed and callable when its rule allows the user in this company. Module rules also require the module to be enabled for the company (`TenantModuleConfig`) and the user's role to grant it in `ROLE_MODULE_ACCESS` (`apps/tenants/permissions.py`).

| Rule | Tools |
|---|---|
| always (members) | `get_current_tenant`, `get_my_role`, `list_my_modules` |
| module `requests` | `list_requests`, `summarize_requests`, `get_request`, `list_request_categories` |
| module `cash` | `list_cash_expenses`, `list_cash_revenues` |
| module `bank` | `list_bank_expenses`, `list_bank_revenues` |
| module `corporate_card` | `list_card_expenses`, `list_card_revenues` |
| module `reports` | `get_pnl_report`, `get_cashflow_report` |
| module `payroll` | `list_payroll_documents`, `get_payroll_document` |
| module `investments` | `get_investment_form_config`, `list_invest_returns`, `list_project_investments`, `list_invest_payout_schedule` |
| module `budgets` | `list_budgets`, `get_budget`, `list_budget_spend_requests` |
| module `tasks` | `list_my_tasks`, `get_task`, `update_task_status`, `add_task_comment`, `edit_task`, `delete_task`, `list_assignee_candidates` |
| module `tasks` + admin/director | `create_task` |
| module `vendors` | `list_vendors` |
| module `wallets` | `list_wallets` |
| module `requests` + admin | `get_request_holders`, `resend_request_approval_card`, `send_message_to_approver`, `add_request_comment`, `update_request`, `unlink_expense`, `undo_assistant_action`, `set_request_status`, `set_approval_decision`, `delete_request`, `merge_requests` |
| module `investments` + admin | `resend_invest_return_approval_card`, `resend_project_investment_approval_card` |
| admin or director | `list_active_users`, `get_tenant_info`, `list_module_configs` |
| admin | `list_user_roles`, `list_memberships` |

The map lives in the `@tool(access=...)` decorators in `server.py` and is pinned by `McpToolAccessRegistryTests`. Tool functions in `tools/*.py` still check access themselves (`require_module_access` etc.) as a second line of defence.

---

## 6. Error handling

All tools return `{"error": "..."}` (or `[{"error": "..."}]` for list tools) instead of raising. Messages are in English, e.g. `Access denied: your role does not allow access to module 'cash', or the module is disabled for this tenant`, `Task 5 not found or not accessible.`, `Request 99 not found in this tenant`.

---

## 7. Tools reference

No tool takes `tenant_id` — every tool works on the connector's company (on the shared host, the one given by the optional `company` argument, §2.1). Date filters use **`YYYY-MM-DD`** only. `limit` is clamped to its valid range (out-of-range values are silently corrected, not rejected). Who can see each tool: §5.

### 7.0 Context

- `list_my_companies()` — companies of the current user available through this connector: `id`, `name`, `subdomain`, `roles` (on a company host, only that company). Takes no `company`.
- `get_current_tenant()` — the connector's company: `id`, `name`, `subdomain`.
- `get_my_role()` — the current user's roles in the company.
- `list_my_modules()` — modules that are enabled **and** accessible to the current user.

### 7.1 Requests (заявки) — module `requests`

#### `list_requests`
Lists payment requests with optional filters.

| Parameter | Type | Notes |
|-----------|------|-------|
| `status` | str | `DRAFT`, `1`–`5`, `APPROVED`, `PAYED`, `REJECTED` (deleted requests are never returned) |
| `currency` | str | `UZS`, `USD`, `EUR`, `RUB` |
| `payment_type` | str | `Наличные`, `Перечисление`, `Пополнение`, `Платежная карта`, `Начисление ЗП` |
| `urgency` | str | `Низко`, `Обычно`, `Срочно` |
| `date_from` / `date_to` | str | Filters on `created_at` (date part) |
| `limit` | int | Default 50, max 200 |

Only requests the user sees in the portal are returned (`requests/request_visibility.py`): admin and director see all, a requester their own, accountant and cashier their payment types (only without the requester or approver role, which narrows them to their own), and anyone also sees the requests they are an approver of. The same rule applies to `get_request`, `summarize_requests`, the `requests` list of `get_contract` and the request groups of `search_everywhere`.

Returns a list of request objects (see the field table in §8). Ordered newest-first by `created_at`.

#### `get_request`
Returns one request by `request_id`, including its full approval chain.

The result is a request object plus an `approvals` list, each entry: `id`, `step`, `step_type`, `decision`, `approver_user_id`, `comment`, `decided_at`.

#### `list_request_categories`
Returns all **active** request categories for the tenant: `id`, `name`, `is_active`, `created_at`.

### 7.2 Cash desk (касса) — module `cash`

#### `list_cash_expenses`
Cash outflows. Filters: `date_from`/`date_to` (on `expense_at`), `currency`, `limit` (50/200).
Fields: `id`, `external_id`, `title`, `amount`, `currency`, `expense_at`, `expense_year`, `expense_month`, `expense_day`, `note`, `confirmed`, `vendor_id`, `wallet_id`, `created_at`.

#### `list_cash_revenues`
Cash inflows. Filters: `date_from`/`date_to` (on `revenue_at`), `limit` (50/200).
Fields: `id`, `external_id`, `total_sum` (the revenue amount), `currency`, `revenue_at`, `source_year`, `confirmed`, `created_at`.

### 7.3 Bank — module `bank`

#### `list_bank_expenses`
Bank statement **debit** rows. Filters: `date_from`/`date_to` (on `doc_date`), `limit` (50/200).
Fields: `id`, `doc_no`, `doc_date`, `process_date`, `debit_turnover` (debited amount), `payment_purpose`, `expense_year`, `expense_month`, `expense_day`, `vendor_id`, `wallet_id`, `created_at`.

#### `list_bank_revenues`
Bank statement **credit** rows. Filters: `date_from`/`date_to` (on `doc_date`), `limit` (50/200).
Fields: `id`, `doc_no`, `doc_date`, `process_date`, `kredit_turnover` (credited amount), `payment_purpose`, `account_name`, `inn`, `account_no`, `mfo`, `wallet_id`, `created_at`.
> `account_name`, `inn`, `account_no`, `mfo` describe the **counterparty** on that statement line — not the tenant's own bank account.

### 7.4 Corporate card — module `corporate_card`

#### `list_card_expenses` / `list_card_revenues`
Corporate-card outflows / inflows (top-ups, refunds). Filters: `date_from`/`date_to` (on `expense_at`), `limit` (50/200).
Fields: `id`, `title`, `amount`, `currency`, `expense_at`, `note`, `wallet_id`, `created_at`.

### 7.5 Payroll (начисления ЗП) — module `payroll`

#### `list_payroll_documents`
Payroll documents with totals and workflow state (same fields as the portal list).
Params: `status` (`draft`/`accepted`/`closed`/`cancelled`), `kind` (`salary`/`advance`/`bonus`), `period_from`/`period_to` (on `period_month`), `limit` (50/200).
Fields: `id`, `doc_id`, `label`, `status`, `kind`, `period_month`, `source`, `payout_mode`, `created_at`, `total_sum`, `paid_total`, `lines_count`, `has_request`, `has_paid_request`, `matched_request_id`.

#### `get_payroll_document`
One payroll document by `document_id`, with **all employee lines**.
Returns the list fields plus `remaining_total`, `current_request`, `closed_underpaid_at`, `close_comment`, and:
- `lines[]`: `id`, `line_no`, `employee`, `employee_id`, `item`, `description`, `sum`, `days_plan`, `days_fact`, `period_start`, `period_end`, `approval`;
- `employees[]`: `employee_id`, `full_name`, `accrued`, `paid`, `remaining`;
- `payouts[]`: `cash_expense_id`, `date`, `amount`, `wallet_id`.

### 7.6 Directories (справочники)

#### `list_vendors` — module `vendors`
Vendor directory.
Filters: `kind` (`cash` or `transfer`), `name_search` (case-insensitive substring), `limit` (default **100**, max **500**).
Fields: `id`, `kind`, `name`, `inn`, `account_number`, `created_at`, `created_by_id`.

#### `list_wallets` — module `wallets`
All wallets of the company (no limit).
Fields: `id`, `wallet_type` (`cash` / `bank` / `corporate_card`), `currency`, `opening_balance`, `opening_balance_at`, `is_visible_in_cash_section`, `cash_register_id`, `bank_account_id`, `corporate_card_account_id`.
> Exactly one of the three `*_id` anchor columns is set per wallet, matching `wallet_type`.

### 7.8 Tenant configuration

#### `get_tenant_info`
Tenant metadata and the company's own requisites.
Fields: `id`, `name`, `subdomain`, `is_active`, `mcp_enabled`, `telegram_otp_enabled`, `telegram_bot_username`, `requisites`.
`requisites` is `null` until filled in Django admin (company card), otherwise: `full_name`, `short_name`, `legal_form`, `inn`, `region`, `district`, `address`, `phone`, `ifut_code`, `okonx_code`, `ktut_code`, `registration_date`, `registration_number`, `registration_authority`, `bank_name`, `bank_mfo`, `bank_account`, `director_name`, `director_position`.

#### `list_module_configs`
Every module's enable/disable flag for the company.
Fields per row: `id`, `module_key`, `is_enabled`.

#### `list_user_roles`
All user→role assignments in the tenant.
Fields per row: `id`, `user_id`, `role`.

#### `list_memberships`
All tenant memberships.
Fields per row: `id`, `user_id`, `is_active`.

### 7.9 Reports — module `reports`

#### `get_pnl_report` / `get_cashflow_report`
Full PnL / Cashflow report built from the company's saved rules (`pnl_config` for PnL, `cashflow_config` for Cashflow).

| Parameter | Type | Notes |
|-----------|------|-------|
| `date_from` / `date_to` | str | `YYYY-MM-DD`. Narrows the report window on top of the report's `start_month`. Optional. |
| `aggregate` | bool | Default `false`. When `true`, each bucket collapses to `{total, count, by_month, by_category}` instead of line items. |

> ⚠ **Unfiltered, non-aggregated calls return every line since `start_month`** — for a tenant with a long history this can be thousands of rows and a very large response. Pass `date_from`/`date_to` and/or `aggregate=true` unless individual line items are actually needed.

Response shape (`aggregate=false`): `{ "revenue", "operational_expenses", "other_expenses", "invest_returns" }`, each a list of `{ id, date, amount, category, purpose, description }`, plus `metadata` and `report_settings`.
Response shape (`aggregate=true`): same four keys, each `{ total, count, by_month: {"YYYY-MM": amount}, by_category: {category: amount} }`, plus `"aggregated": true`.

`get_pnl_report` expenses use `billing_date` (accrual, amortization-aware); `get_cashflow_report` expenses use the actual cash payment date (no amortization).

### 7.10 Investments — module `investments`

- `get_investment_form_config()` — which `return_type` values are allowed.
- `list_invest_returns(date_from, date_to, return_type, recipient, confirmed, limit)` — payouts to investors (PnL `invest_returns`).
- `list_project_investments(date_from, date_to, confirmed, limit)` — capital invested into projects.
- `list_invest_payout_schedule(date_from, date_to, is_paid, limit)` — planned payout calendar (plan vs fact).

### 7.11 Budgets — module `budgets`

- `list_budgets(year, period, category_name, is_active, limit)` — limits vs spend (`spent_amount`, `remaining`, `utilization_pct`); spend = APPROVED + PAYED requests by `billing_date`.
- `get_budget(budget_id, year, period)` — one budget with utilization.
- `list_budget_spend_requests(budget_id, year, period, limit)` — requests counted toward the budget.

### 7.12 Tasks — module `tasks` (write tools)

- `list_my_tasks(status, limit)` / `get_task(task_id)` — admins and directors see all tasks, others only their own.
- `create_task(assignee_id, title, description)` — admin/director only.
- `update_task_status(task_id, new_status)` — `new → in_progress | done`, `in_progress → new | done`.
- `add_task_comment(task_id, body)`, `edit_task(task_id, title, description, assignee_id)`, `delete_task(task_id)` — creator, admin or director (comment: assignee too).
- `list_assignee_candidates()` — valid `assignee_id` values.

### 7.13 Users

- `list_active_users()` — active members with roles (`id`, `full_name`, `username`, `roles`); admin or director.

### 7.14 Assistant actions — admin only

Write tools for an AI assistant (`tools/assistant.py`, `assistant_actions.py`). Use only on a direct instruction from the user. Every call (ok, error or limited) is written to the journal `AssistantActionLog` (migrations `0002`, `0004`, `0005`; read-only in Django admin). Rows of the confirmed actions below carry `phase` (`preview` or `execute`).

- `get_request_holders(request_id)` — read-only: pending approvers of the current step (`approval_id`, `user_id`, `has_card`, `card_in_private_chat`, `resend_count`, `resend_available_at`, `can_resend`, `can_message`). Module `requests`.
- `resend_request_approval_card(request_id, approval_id)` — re-sends the Telegram card (old buttons removed). Module `requests`.
- `resend_invest_return_approval_card(approval_id)`, `resend_project_investment_approval_card(approval_id)` — same for investment payouts and project investments; an undelivered first card is sent for the first time (`first_send=true`; after a permanent delivery failure it can be retried at most 3 times, 10 s apart). Module `investments`.
- `send_message_to_approver(request_id, user_id, text)` — reply to the approver's card in their private chat (needs `can_message=true`); text up to 1000 characters, HTML escaped, starts with the mark `Ассистент Kolberg по поручению <name>:`.
- `add_request_comment(request_id, body)` — comment on a request with the prefix `Ассистент: `, written under the current user. Module `requests`.
- `notify_me(text)` — message to the caller's own private Telegram chat only; HTML as in bot notifications (`<b>`, `<i>`), up to 4000 characters.
- `list_assistant_actions(request_id, days, action, limit)` — read-only journal, newest first (`days` 1–90, `limit` 1–200); `result` is `ok | error | limited`, `phase` is `preview | execute` for confirmed actions. Any admin of the company sees all rows, including full message texts.

Queued delivery: when the gateway accepts a message but delivers it later, the card re-send tools, `send_message_to_approver`, `send_message_to_user` and `notify_me` answer `status: "queued"` with a note. The call counts toward the limits (for cards, toward the 3 re-sends too); do not repeat it.

Confirmed actions (`tools/assistant_writes.py`). Callable only by a live tenant admin: a technical account (pk=1, user `app`, `mcp-service-*`), an inactive user, a user without an active membership in the company or without a linked Telegram chat is refused. Each changing tool has `dry_run` (default `true`): the preview changes nothing and shows what will happen; `dry_run=false` executes. The owner's "yes" to the preview is required by the tool descriptions and the server prompt, not enforced by a code or token.

- `find_company_user(query, limit)` — read-only: active members by name or username (`user_id`, `name`, `username`, `roles`, `has_telegram`).
- `send_message_to_user(user_id, text, dry_run)` — message to a member's private chat through the company bot, with the same mark and limits as `send_message_to_approver`.
- `reject_request(request_id, reason, dry_run)` — rejects a request in work on behalf of the caller, as an admin rejection in the portal (`apps/modules/requests/admin_rejection.py`): status `REJECTED`, the reason (up to 1000 characters, prefix `Ассистент: `) goes to the comment of the caller's approval row. Module `requests`.
- `link_expense_to_request(request_id, expense_type, expense_id, allow_mismatch, replace_existing, dry_run)` — links a paid request to a bank, cash or card expense (`expense_type` = `bank | cash | card`) and adds a system comment. The preview lists discrepancies (`amount`, `date_window`, `vendor`), current links and warnings. Without `allow_mismatch` a link with discrepancies is refused; without `replace_existing` the request's existing link (including a hand-typed document number) is refused. Warnings: a link with an amount mismatch is not seen by the compliance report; the portal drops a link that it cannot re-resolve when the request is edited; for a card, a missing `track_from` of the account link may double count days. Module `requests`.

Request edits (`tools/assistant_request_edits.py`, domain logic in `apps/modules/requests/admin_request_edit.py`, `admin_request_status.py`, `admin_request_merge.py`, `admin_request_state.py`, `admin_request_rules.py`). Module `requests`, live tenant admin only; `dry_run` defaults to `true`.

- `update_request(request_id, changes, unlink, allow_mismatch, reason, dry_run, confirm_token)` — edits fields of a request. White list (`EDITABLE_FIELDS`): `amount`, choice fields (`currency`, `payment_type`, `urgency`, `company_payer`, `category`), texts (`vendor` only when there is no `vendor_ref`, `description`, `payment_purpose`), references (`vendor_ref`, `contract_ref`, `wallet_ref`, `requester`), `payed_at`, `expense_year/month/day`, `billing_date`, `amortization_start_date`, `amortization_months`, `created_at`, `submitted_at`. `status`, `title`, `tenant` and the expense link fields (`expense_id`, `expense_ref_*`) are refused with `field_not_editable`; the link changes only through `unlink` / `link_expense_to_request`. `reason` (up to 1000 characters) goes to the comment and the journal text. No approval cards are sent, no approval routing or payment/rejection hooks run; a system comment is added.
- `unlink_expense(request_id, reason, dry_run, confirm_token)` — removes the expense link: clears `expense_id` together with `expense_ref_id` / `expense_ref_target`, otherwise the portal would resolve the document number again on the next read and restore the link. `expense_year/month/day` stay. The expense shows as without a request.
- `undo_assistant_action(action_id, reason, dry_run, confirm_token)` — returns the request to the state before an executed edit (`action_id` from `list_assistant_actions`). An undo can be undone. Counts towards the edit limit. Any live admin of the company may undo.
- `set_request_status(request_id, status, reason, unlink, notify, dry_run, confirm_token)` — sets `1`–`5`, `APPROVED`, `PAYED` or `REJECTED` from any status (a `DELETED` request can get a status back; `DRAFT` and `DELETED` are refused with `status_not_supported`, delete with `delete_request`). `reason` is required (`reason_required`). `PAYED` / `REJECTED` cancel pending approvals; `APPROVED` cancels pending rows except the payment step and puts the payment rows back to `pending` (the request waits for payment); a step `1`–`5` puts the decisions of that step and the following ones back to `pending` with `decided_at` cleared, no new approval rows. When the approvals would lead to another status the preview warns; with `notify=true` a step `1`–`5` is then refused (`status_inconsistent_with_approvals`). `PAYED` / `REJECTED` warn when the payment step is closed by another module. `PAYED` fills an empty `payed_at` and `expense_year/month/day` with today. The expense link stays unless `unlink=true`. Going from `PAYED` to another status warns about cash, bank, payroll, investments, dividends and cash withdrawals records that stay. `check_request_mutation` guards are applied.
- `set_approval_decision(request_id, step, decision, approver_user_id, comment, notify, dry_run, confirm_token)` — decision `approved | rejected | pending | canceled` of one approval row; when the step has several rows `approver_user_id` is required (`approver_required`). `Approval.comment` gets the mark «Решение поставлено помощником по команде владельца.», the request gets a system comment. With `notify=false` the decision is written directly and the status is recalculated from the approvals by `derive_status_from_approvals` (a copy of `_recalculate_request_status`; a rejection cancels the remaining pending rows; lifting the last rejection puts the rows it stopped back to `pending`, and is refused with `status_inconsistent_with_approvals` when the chain would end in `PAYED`) without hooks; the preview lists the skipped PAYED / REJECTED handlers, payroll revert-to-draft included, and warns that a payment step in `create` mode creates no expense. With `notify=true` (approved / rejected only, otherwise `notify_not_supported`) nothing is written in the transaction; after commit the regular `confirm_approval_by_id` runs for the assigned approver, as a decision from Telegram. Its conditions are checked in the preview and under the lock: `approval_not_pending`, `approver_inactive`, `step_not_active`, `notification_step`, `payment_step_suppressed`, the guard text for a rejection.
- `delete_request(request_id, reason, dry_run, confirm_token)` — status `DELETED`, nothing is removed. In one transaction: a system comment with the reason, pending approvals cancelled, the expense link removed (`expense_id` + `expense_ref_*`); existing cards are refreshed after commit. The preview (`related`) shows the expense that becomes "without a request" and records of payroll, investments, contracts, cash desk, dividends and cash withdrawals. Refusals: `request_already_deleted`, `reason_required`, the investments guard (a request collected into an investment), `request_linked_to_payroll_or_investment` (a request of a payroll document: removing its link would free the document for another request). Counts in both the edit and the delete/merge limit.
- `merge_requests(target_id, source_ids, reason, dry_run, confirm_token)` — merges 1–10 source requests into the target (one company, one currency). In one transaction: the target gets the sum of all amounts and one description line per source («Объединена с №… (сумма …)»), its status, approvals and expense link stay; every source gets status `DELETED` (nothing is removed), its pending approvals are cancelled and its expense link is removed (`expense_id` + `expense_ref_*`); a system comment goes to every request (the target's lists the sources' attachments by id — attachments are never copied). All requests are locked by one `SELECT … FOR UPDATE` in ascending id order; the token covers the state of all of them. No notifications and no hooks; existing cards of all requests are refreshed after commit. The preview shows `expense_candidates` for the merged amount (by the document numbers of all requests through the portal resolver, then by amount and year; a warning when none or several fit), `unlinked_expenses` (including the target's expense when its document number stops finding it with the merged amount), `attachments` and `cash_revenues` in the same currency that look related by amount or by the whole request number in their comment, around the payment dates (shown only, never changed). Warnings: different statuses; different payment types, categories, payers, vendor / contract / wallet or expense periods; a paid target (reports of past periods, unpaid sources); an unpaid target with approvals already given (not re-approved); a target link that the portal would drop. Before any request is loaded the ids are checked (1–10 sources, no duplicates, target not among them). The expense is linked afterwards with `link_expense_to_request`. Refusals: `same_request` (the target among the sources or a source twice), `currency_mismatch`, `request_deleted`, `reason_required`, `request_linked_to_payroll_or_investment` (target or any source), `request_has_money_records` (the target or a source is held by a dividend payout, a cash withdrawal receipt or a cash-to-cash transfer; the error names the records), the guard texts. One journal row (`target_id` = target, text `sources=<ids>; <reason>`) with a snapshot per request; undo restores all of them. Counts in both the edit and the delete/merge limit.

Rules shared by the edit tools:

- **Preview and token.** The preview changes nothing and returns the diff, side effects, warnings and a `confirm_token`; execute needs the same arguments, `dry_run=false` and that token. The token is `payload.identity.state.diff`, four parts: the identity MAC covers company, actor, tool and arguments; the state MAC covers the hash of the request state; the diff MAC covers the diff. Lifetime `MCP_ASSISTANT_CONFIRM_TOKEN_TTL_SECONDS`; a token is single-use (table `AssistantConfirmToken` stores only its hash). Refusals: `confirm_token_missing`, `confirm_token_invalid`, `confirm_token_expired`, `confirm_token_used`, `confirm_token_stale` (the request or the diff changed since the preview). Under the lock they are checked in that order. The token is returned to the model, so the owner's "yes" is required by the tool descriptions and the server prompt, not enforced by a code.
- **State hash.** Stable hash of the request state, so that merely opening the request in the portal does not make a token stale.
- **Snapshots.** An executed edit stores `before` / `after` state of every affected request in `AssistantRequestSnapshot`; `undo_assistant_action` restores from it (request fields, status, expense link, approvals' `decision` / `comment` / `decided_at`). Undo is refused with `undo_state_changed` (the request changed after the action), `undo_has_external_records` (records of other modules were added to it, see `RELATED_LINKS` in `admin_request_state.py`, or the expense is now linked to another request; the refusal names the requests), `undo_effects_pending` (notify effects pending or failed), `undo_has_external_records` also after any `notify=true` whose effects ran (`effects_state='done'`: events, status handlers, an expense created in `create` mode are not undone), `undo_already_done`, `undo_not_supported`.
- **notify.** `set_request_status` and `set_approval_decision` take `notify` (default `false`): no routing, no PAYED / REJECTED hooks, no new cards, only existing cards are refreshed after commit. `notify=true` runs in two phases. Phase A (one transaction): before-snapshot, the edit (none for `set_approval_decision`), journal row with `notify=1`, snapshot with `effects_state='pending'`. Phase B (`run_notify_effects`, once, after the commit and after the journal row is finished): `set_request_status` routes approvals, then runs one PAYED or REJECTED dispatch; `set_approval_decision` runs only `confirm_approval_by_id` (its own hooks, no dispatch of ours). Then a separate transaction stores the after-snapshot and `effects_state='done'`. On a failure: `effects_state='failed'`, the error in the journal row (`result=error` for `set_approval_decision`, whose decision was not made), `logger.exception`; undo is refused, check by hand.
- **Domain refusals** (code in the error): `foreign_tenant_reference` (the same answer for an unknown id and for an id of another company), `portal_rule_violation` (the final values break a portal form rule: wallet kind and currency, contract of another vendor, vendor kind, payment type, amortization; checked only when the edit touches the rule's input fields), `request_linked_to_payroll_or_investment` (update, unlink and delete alike), `request_deleted`, `expense_link_would_change` (unlink first), `expense_link_would_break` (refused without `allow_mismatch`). A first link that appears after editing the amount or year is allowed (`link_action = "link"`). Unlinking or relinking also needs access to the expense module (bank, cash, card).
- **Journal.** Actions `update_request`, `unlink_expense`, `undo_action`, `set_request_status`, `set_approval_decision`, `delete_request`, `merge_requests`; `target_type` is `request`, `target_id` the main request; the text of an undo starts with `undo_of=<action id>`, `set_request_status` writes `status=<status>; <reason>`, `set_approval_decision` writes `step=<n>; decision=<d>` and its `approval_id`, `merge_requests` writes `sources=<ids>; <reason>` with `target_id` = the target; with notify `notify=1` is added.

Limits count Asia/Tashkent days and every attempt that reached the side effect (for `reject_request` and `link_expense_to_request` — only executed calls; the limit is checked only with `dry_run=false`). Exceeding a limit returns an error (`... limit reached ...`) and is journaled as `limited`. Checks run under `pg_advisory_xact_lock`, so parallel calls cannot bypass them; if the journal row cannot be written, nothing is sent.

| Setting | Default | Limit |
|---|---|---|
| `MCP_ASSISTANT_MSG_PER_REQUEST_RECIPIENT_DAY` | 3 | messages per request and approver |
| `MCP_ASSISTANT_MSG_PER_RECIPIENT_DAY` | 20 | messages per person (`send_message_to_approver` and `send_message_to_user` together) |
| `MCP_ASSISTANT_MSG_PER_TENANT_DAY` | 100 | messages per company (both message tools together) |
| `MCP_ASSISTANT_MSG_RECIPIENT_COOLDOWN_SECONDS` | 60 | pause between messages to one person (both message tools) |
| `MCP_ASSISTANT_MESSAGE_MAX_CHARS` | 1000 | message length |
| `MCP_ASSISTANT_RESEND_PER_TENANT_DAY` | 50 | card re-sends per company (all kinds); per card also 3 re-sends, 10 s apart |
| `MCP_ASSISTANT_COMMENT_PER_TENANT_DAY` | 50 | comments per company |
| `MCP_ASSISTANT_REJECT_PER_TENANT_DAY` | 20 | executed `reject_request` per company; 0 switches the tool off |
| `MCP_ASSISTANT_LINK_PER_TENANT_DAY` | 50 | executed `link_expense_to_request` per company; 0 switches the tool off |
| `MCP_ASSISTANT_EDIT_PER_TENANT_DAY` | 30 | executed edit tools per company together, undo included; 0 switches all edit tools off |
| `MCP_ASSISTANT_DELETE_MERGE_PER_TENANT_DAY` | 10 | own ceiling for `delete_request` and `merge_requests`; both also count in `MCP_ASSISTANT_EDIT_PER_TENANT_DAY` |
| `MCP_ASSISTANT_CONFIRM_TOKEN_TTL_SECONDS` | 900 | lifetime of a `confirm_token` |
| `MCP_ASSISTANT_NOTIFY_ME_PER_USER_DAY` | 10 | `notify_me` per user across companies |
| `MCP_ASSISTANT_NOTIFY_ME_MAX_CHARS` | 4000 | `notify_me` length |
| `MCP_ASSISTANT_ACTIONS_MAX_DAYS` | 90 | journal look-back |

The journal is not purged automatically.

---

## 8. Field glossary & domain notes

### Request object fields

`get_request` and `list_requests` return the same 29-field shape:

| Field | Meaning |
|-------|---------|
| `id` | Request primary key. |
| `title` | **Auto-set to the tenant's name** on every save — it is not a user-entered subject line. |
| `status` | Lifecycle stage — see *Status codes* below. |
| `amount` / `currency` | Requested payment amount and its currency. |
| `payment_type` | How it will be paid — see *Payment types* below. |
| `urgency` | `Низко` (low) / `Обычно` (normal) / `Срочно` (urgent). |
| `category` | Free-text expense category. |
| `vendor` | Free-text vendor name as typed on the request. |
| `vendor_ref_id` | FK to a `Vendor` directory entry, when the request is linked to one (else `null`). |
| `contract_ref_id` | FK to a `Contract`, when linked (else `null`). |
| `company_payer` | The legal entity that pays. |
| `payment_purpose` | Stated purpose of the payment. |
| `description` | Free-text description. |
| `billing_date` | **Accrual date** — see *Billing date & accrual period* below. |
| `created_at` | When the request record was created. |
| `submitted_at` | When the request was submitted into the approval flow. |
| `payed_at` | Integer timestamp set when the request is paid; `null` until then. |
| `created_by_id` | User who created the request. |
| `requester_id` | User on whose behalf the request is made (may differ from creator; nullable). |
| `expense_id` | Business/transport key carried from external payloads (e.g. n8n). |
| `expense_ref_id` | Primary key of the actual expense document this request became — see *Expense reference* below. |
| `expense_ref_target` | Which table `expense_ref_id` points at: `cash`, `bank`, `card`, or `payroll`. |
| `expense_year` / `expense_month` / `expense_day` | The accrual period expressed as integers (see below). |
| `file_link` | Link to an attached file, if any. |
| `amortization_months` | Number of months the cost is spread across (default 1 = not amortized). |
| `amortization_start_date` | Month the amortization schedule begins (nullable). |

### Billing date & accrual period

`billing_date` answers **"which period is this payment *for*?"** — not when it was created or paid.

A payment is often made in a different calendar month from the one it economically belongs to. Example: a tenant pays **June's** office rent at the end of **May**, one month early. The request is *created* in May, but its `billing_date` falls in **June**, because June is the period the rent covers.

This is why request and expense rows carry both:

- **Operational dates** — `created_at`, `submitted_at`, `payed_at`, `expense_at`, `doc_date` → *when the action happened*.
- **Accrual period** — `billing_date` and the `expense_year` / `expense_month` / `expense_day` triplet → *which period the money belongs to*.

When reporting "spend for month X", filter by the **accrual period**, not by `created_at`. When reporting "cash that moved in month X", filter by the operational date.

`amortization_months` extends the same idea: a 12-month insurance premium paid once can be amortized — `amortization_months = 12` starting at `amortization_start_date` spreads that one payment across 12 accrual periods.

### Status codes (`Request.status`)

| Value | Meaning |
|-------|---------|
| `DRAFT` | Created but not yet submitted for approval. |
| `1`–`5` | In progress — the number is the current approval step the request sits at. |
| `APPROVED` | All approval steps passed; awaiting payment. |
| `PAYED` | Payment has been made. |
| `REJECTED` | Rejected at some approval step. |

### Payment types (`Request.payment_type`)

| Value | English |
|-------|---------|
| `Наличные` | Cash |
| `Перечисление` | Bank transfer |
| `Пополнение` | Top-up / replenishment |
| `Платежная карта` | Payment card |
| `Начисление ЗП` | Payroll accrual (links to `PayrollDocument.doc_id` via `expense_id`) |

### Approval chain

`get_request` includes `approvals[]`, ordered by `step`. Each approval has:

- `step_type` — `serial` (a normal sequential approval), `payment` (the payment-execution step), or `notification` (informational only).
- `decision` — `pending`, `approved`, `rejected`, or `canceled`.
- `approver_user_id`, `comment`, `decided_at`.

The same request may show multiple rows for the same `step` when an approval was re-sent (a new resend batch) — this is expected, not duplication.

### Expense reference

When a request results in a real expense document, `expense_ref_id` + `expense_ref_target` link to it. `expense_ref_target` tells you **which tool** to use to fetch the document, because primary keys are not unique across modules:

| `expense_ref_target` | Lives in | Fetch via |
|----------------------|----------|-----------|
| `cash` | Cash expenses | `list_cash_expenses` |
| `bank` | Bank expenses | `list_bank_expenses` |
| `card` | Corporate-card expenses | `list_card_expenses` |
| `payroll` | Payroll documents | `get_payroll_document` |

### `confirmed` flag (cash & corporate-card rows)

`confirmed` distinguishes a finalized financial record from a provisional/imported one. Treat unconfirmed rows as not-yet-reconciled.

### Wallets

A `Wallet` is the money container for a channel. Its `wallet_type` is `cash`, `bank`, or `corporate_card`, and exactly one anchor FK is populated to match:

- `cash` → `cash_register_id` (a cash register; multiple per currency allowed).
- `bank` → `bank_account_id` (one synthetic bank anchor per tenant).
- `corporate_card` → `corporate_card_account_id` (one per currency).

`opening_balance` / `opening_balance_at` define the starting balance; running balances are computed from the expense/revenue rows, not stored on the wallet.

---

## 9. Recommended workflow for an AI client

1. Call `get_current_tenant()` to confirm which company the connector works on.
2. Use only the tools you are given — they are already filtered to what this user may do. `list_my_modules()` explains what is enabled.
3. For expenses use requests (`list_requests`), not raw cash/bank/card feeds, unless the user explicitly asks for raw transactions.
4. Always check each result for an `error` key before using it.
5. For "spend in month X" questions, filter on the **accrual period** (`billing_date` / `expense_year`+`expense_month`); for "cash movement in month X", filter on operational dates (`expense_at`, `doc_date`, `created_at`).

---

## 10. Routing & file layout

- Traefik router `django-v2-tenant-mcp` (`docker-compose.yml`): tenant hosts × (`/mcp`, `/mcp/*`, `/.well-known/oauth-*`) → `django-v2`; router `django-v2-shared-mcp`: the same paths on `PORTAL_SHARED_HOST_ROUTER`.
- `config/asgi.py` `_shared_mcp`: the same for the shared host (404 if `MCP_SHARED_HOST_ENABLED` is off); no tenant is bound, the company is chosen per call (`companies.py`).
- `config/asgi.py` `_tenant_mcp`: resolves the tenant from `Host` (404 if unknown/disabled), checks `Origin` (403), binds the tenant contextvar, then serves discovery JSON, sends `/mcp/login/` to Django, or `/mcp/*` to the MCP app.

```
backend_v2/apps/mcp_server/
├── server.py            TenantScopedMCPServer + the 61 @tool(access=...) wrappers
├── access.py            Access rules + visible_tools() (list_tools filtering)
├── django_tools.py      @tool decorator: hides tenant_id, sync_to_async, TOOL_ACCESS
├── tenant_context.py    tenant from Host, contextvar, Origin check
├── companies.py         `company` argument → tenant on the shared host, list_my_companies
├── routing.py           path predicates used by config/asgi.py
├── auth.py              tenant-bound JWT decode + tenant/role/module checks
├── assistant_actions.py journal, limits, locks, message mark for assistant write tools
├── request_edit_actions.py  edit limits, journaled_edit (journal + snapshots)
├── request_snapshots.py     stable state hash, snapshot restore
├── edit_tokens.py           confirm_token issue and verification
├── models.py            AssistantActionLog, AssistantRequestSnapshot, AssistantConfirmToken
├── http/
│   ├── app.py           MCP ASGI app (SDK auth wiring)
│   └── middleware.py    401 → per-host resource_metadata
├── oauth/
│   ├── provider.py      KolbergOAuthProvider (tenant-bound codes and tokens)
│   ├── views.py         /mcp/login/ OTP login
│   ├── metadata.py      per-host discovery documents
│   ├── redirects.py     redirect_uri allowlist of the shared host
│   └── tokens.py        JWT pair with mcp_tenant_id or mcp_user_scope
└── tools/               query logic per domain (requests, finance, directories,
                         investments, budgets, tasks, assistant, assistant_request_edits,
                         tenant_config, integrations)
```

**Design split:** `server.py` defines the tool surface, access rules and the uniform error envelope; `tools/` modules hold the query logic and call into `auth.py`. Django models are imported lazily inside functions.
