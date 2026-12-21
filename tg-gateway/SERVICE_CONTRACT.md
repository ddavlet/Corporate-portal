# Service Contract — Messaging Gateway

Version: 2.10
Base URL:
- Internal (backend -> gateway): `http://tg-gateway:8080`
- Public (Telegram -> gateway webhook only): `https://<TG_GATEWAY_PUBLIC_HOST>`

This gateway is a **platform adapter**. The backend sends and receives platform-neutral messages; the
gateway translates them to/from the target platform (Telegram, Slack, etc.). Switching platforms
requires deploying a different gateway — no backend changes.

---

## Authentication and Network Model

No token authentication between backend and gateway.

Access is split by path and network:
- `POST /v1/messaging/send` and webhook management endpoints are **internal-only** (Docker network).
- `POST /v1/messaging/webhook/{bot_token}` is exposed externally via Traefik on a dedicated host/path
  so Telegram can deliver updates.

The backend callback endpoint (`/api/messaging-gateway/webhook/`) remains internal-only and is not
exposed via Traefik.

---

## Endpoints

### POST /v1/messaging/send

Send, edit, or delete a message on any platform.

**Request body:**

```json
{
  "action":       "send_interactive",
  "bot_token":    "110201543:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw",
  "tenant_id":    "lemonfit",
  "recipient_id": "123456789",
  "text":         "<b>New request #42</b>\nAmount: 1 000 000 UZS",
  "format":       "html",
  "message_id":   null,
  "buttons": [
    [
      { "label": "✅ Approve", "value": "v2_42:a" },
      { "label": "❌ Reject",  "value": "v2_42:r" }
    ]
  ],
  "request_id":  42,
  "approval_id": 17
}
```

**Fields:**

| Field          | Type            | Required | Description |
|----------------|-----------------|----------|-------------|
| `action`       | string (enum)   | yes      | See action table below |
| `bot_token`    | string          | yes      | Platform credential (Telegram bot token, Slack bot token, etc.) |
| `tenant_id`    | string          | no       | Echoed in response and logs |
| `recipient_id` | string          | yes      | Platform-agnostic channel/chat/user identifier |
| `text`         | string          | no | Message body (`null/empty` is passed through to platform API) |
| `format`       | `html` / `markdown` / `plain` | no | Default: `html` |
| `message_id`   | integer         | yes (edit/delete) | ID of the message to edit or delete |
| `reply_to_message_id` | integer  | no       | Send actions only: send as a reply to this message (`reply_parameters`, `allow_sending_without_reply: true`) |
| `buttons`      | array of rows   | no       | `[[{label, value}, ...], ...]` |
| `request_id`   | integer         | no       | Passed through; echoed in logs |
| `approval_id`  | string/integer  | no       | Passed through; echoed in logs |

**Actions:**

| Action             | Telegram method    | Notes |
|--------------------|--------------------|-------|
| `send`             | `sendMessage`      | Plain send |
| `send_interactive` | `sendMessage`      | If `buttons` present, sent as inline keyboard |
| `edit`             | `editMessageText`  | If `buttons` present, they are updated |
| `edit_interactive` | `editMessageText`  | Same behavior as `edit`, semantic alias |
| `delete`           | `deleteMessage`    | Deletes message by id |
| `typing`           | `sendChatAction`   | Shows "typing" in the chat; response `message_id` is `null` |

For `edit`/`edit_interactive`, passing `buttons: []` clears buttons.

**Success response (200):**

```json
{
  "ok":                true,
  "tenant":            "lemonfit",
  "recipient_id":      "123456789",
  "message_id":        7712,
  "telegram_response": { ... }
}
```

**Error responses:**

| Code | Cause |
|------|-------|
| 400  | Missing `message_id` for edit/delete |
| 422  | Unknown `action` or invalid field types |
| 502  | Telegram API error or network failure (see "Retries to Telegram") |

**Retries to Telegram:** the gateway repeats a Telegram call once (after 0.3 s) only on a connection
error where the request never left the gateway (`ConnectError`, `ConnectTimeout`, `PoolTimeout`).
Read and write timeouts and any other failures are **not** retried: the request may already have
reached Telegram, and a repeat could deliver the message twice. A non-JSON or non-object Telegram
response is treated as an error (`ok=false`, `error_code` = HTTP status). In the gateway log each
failure is classified as `temporary`, `permanent` or `ambiguous` (`outcome`; for HTTP 429 also
`retry_after`); the response to the backend is unchanged.

**Edge case:** Telegram returns 400 "message is not modified" on edits with identical content. The
gateway treats this as success (200) and returns the original `message_id`.

#### Idempotent sends (`idempotency_key`)

Optional field `idempotency_key` (`^[A-Za-z0-9:._-]{1,200}$`, otherwise 422) for `send` and
`send_interactive`. The key is unique forever and must be built from the source of the event's
uniqueness **including the tenant and the source** (e.g. `t<tenant>:req-approval:<id>:to:<user>:g<n>`):
it is global in the gateway, not scoped per tenant or bot. Edit/delete/typing and requests without a
key take the legacy path; so does any key while the outbox is not available (no DB, failed outbox
init, token store `none`), a malformed token (see below), or a non-numeric `recipient_id`.

One `telegram_outbox` row per key (`pending` / `sending` / `sent` / `failed_permanent`); at most one
Telegram call at a time per key. Responses:

| Code | Body | Meaning |
|------|------|---------|
| 200  | legacy fields + `outbox_id` (+ `duplicate: true`) | Sent now, or already sent earlier (no Telegram call) |
| 202  | `{ok: true, queued: true, outbox_id, status}` | Not confirmed within `TG_GATEWAY_SYNC_BUDGET_SECONDS`, temporary or ambiguous failure, or another attempt holds the key |
| 409  | `{detail, status: "key_conflict"}` | The key already belongs to another message (different `tenant_id`, bot, `action` or `recipient_id`); nothing is sent |
| 502  | `{detail, status: "failed_permanent", error_code}` | Telegram refused (400/401/403/404); repeats of the key answer the same without a call |
| 503  | `{detail, status: "outbox_unavailable"}` | Outbox DB error; nothing is sent. Repeat later **with the same key** (the key may already be sent, so the gateway does not fall back to the legacy path) |

Rules of the attempt:
- A `sending` row is leased for 30 s; one Telegram call (connect retry included) is cut at 25 s and
  then counts as `ambiguous`. Row updates after a failure apply only for the attempt that holds the
  lease; "sent" is always recorded (it is the truth) and retried up to 3 times.
- If "sent" still cannot be recorded, the row stays `sending` and the log has
  `OUTBOX_SENT_NOT_RECORDED idempotency_key=… outbox_id=… message_id=…`. Therefore a `sending` row
  with an expired lease is **ambiguous**: the message may already be delivered. The outbox worker
  takes such a row again after the lease expires (at-least-once), so the recipient may get a duplicate.
- `ambiguous` (read timeout, deadline) → `pending` with `next_attempt_at` +60 s; `temporary` →
  `pending` with +5 s ± jitter, at least `retry_after`.
- The outbox worker resends `pending` rows once `next_attempt_at` has passed (and `sending` rows with an
  expired lease), polling every `TG_GATEWAY_OUTBOX_POLL_SECONDS` (default 5), `TG_GATEWAY_OUTBOX_BATCH`
  rows per tick (default 20, claimed atomically in groups of 5 with `FOR UPDATE SKIP LOCKED`). Backoff
  after a failed attempt n is the same as above (5 s ± jitter, 60 s for ambiguous, at least `retry_after`);
  the pause is capped at 300 s ± jitter. A permanent Telegram error ends the row at once; a row that fails
  again when older than `TG_GATEWAY_OUTBOX_MAX_AGE_SECONDS` (default 604800, 7 days since `/send` created it)
  becomes `failed_permanent` (log `OUTBOX_GAVE_UP`). Retries are bounded by time, not by count, so an
  outage of the network for minutes, hours or days with `temporary` failures (connection refused or
  timed out, 429, 5xx) does not exhaust them. Two exceptions: `ambiguous` failures (read timeout,
  broken response, the 25 s deadline — the message may have arrived, a repeat may be a duplicate) end
  the row at the `TG_GATEWAY_OUTBOX_MAX_AMBIGUOUS_ATTEMPTS`-th one (default 5, the first attempt in
  `/send` included, counted in the column `ambiguous_attempts`), so a recipient gets at most that many
  copies; failures without a Telegram call (`no_token`, `token_mismatch`) end after 24 h. A repeat of the same key still
  works as before.
- The bot token is kept in a separate store (`gateway_private.bot_tokens`, fallback
  `public.telegram_bot_tokens` closed to the MCP role) for the worker: stored when the bot id is seen
  first, replaced only after Telegram accepted a call with the new token. Neither `telegram_outbox`
  nor `gateway_logs` holds the token.
- The outbox and its worker have no off switch (removed in v2.10). Rollback is a revert in `main` and
  `make deploy`; `make rollback` does not touch the gateway. v2.7–v2.9 use the outbox too, so going
  back to them does not turn it off. Code without the outbox ignores the key: a backend repeat of a
  message whose row is still `pending` goes out the legacy way, and the worker sends the row once more
  when the outbox returns. Check the `pending` rows before bringing it back. The age of a row is
  checked only after a failure: a row older than the resend window still gets one attempt.
  Deploy order: gateway before backend.
- The outbox takes only a well-formed token (`<digits>:<A-Za-z0-9_->`); any other token goes the legacy
  path. The row keeps `bot_token_hash` (sha256 of the caller's token, hidden from the MCP role).

#### Outbox worker (v2.8)

- The worker resends rows left `pending` (or `sending` with an expired lease) with the **stored** token
  of the bot, and only if its sha256 equals the row's `bot_token_hash`. Otherwise Telegram is not
  called: the row goes back to `pending` with `last_error = token_mismatch` and the usual backoff, and
  becomes `failed_permanent` once it is older than 24 h. So a `/send` with a real bot id and a wrong secret
  never gets the stored token used for it; rows created before v2.8 (no hash) are never resent.
- Token rotation: the store takes a new token only after Telegram accepted a call with it. A row whose
  first attempt with the new token was not confirmed waits (`token_mismatch`) until any later send
  with the new token succeeds, then goes out with it. A row created with the old token after the old
  one was revoked is not sent with the new one; it ends `failed_permanent`. Runbook: after rotating a
  bot token, send one message with the new token (or let the backend do it) and check that no rows
  stay in `token_mismatch`.
- `/health` `outbox_worker`: `alive` while the last **successful** claim of due rows is younger than
  3 × `TG_GATEWAY_OUTBOX_POLL_SECONDS` + 25 s (one group may wait for Telegram up to the attempt
  deadline); `stalled` when ticks keep failing (e.g. no database) or the loop hangs; `disabled`;
  `not_started`. `outbox_worker_last_tick` is the time of that claim.
- Throughput: up to 20 rows per tick in groups of 5; after a full tick the next one starts in 1 s instead
  of the poll interval, so a backlog drains at about 20 messages per second at most.
- Shutdown is soft: the worker takes no more rows and gives the group in flight up to 5 s to finish its
  Telegram calls and record them, then it is cancelled. Residual risk: a call cut there leaves its row
  `sending`; once the lease expires it is sent again, and the recipient may get the message twice —
  the same at-least-once case as an ambiguous attempt.

---

### POST /v1/messaging/webhook/{bot_token}

Receive platform events (Telegram updates). The gateway filters for:
0. **owner delete** (`-` reply from an owner to a message of this bot) → handled in the gateway,
   nothing is forwarded (see "Filter 0 — owner delete" below)
1. **interactive events** (button clicks) → `event=interaction`
2. **known slash commands** (`/bank_ostatki`, `/cash_ostatki`, `/card_ostatki`) → `event=command`

3. **messages addressed to the bot** → `event=message` (private chats: every non-command text/caption
   message; groups/supergroups: only @mentions of the bot and replies to any message)

Other non-interactive events (unaddressed group chatter, etc.) are acknowledged with `{"ok": true}`
and not forwarded as business events (they may still be discovery-logged / event-logged).

**Telegram registers this URL as the bot webhook.** The `{bot_token}` in the path is used to
identify which bot received the event. The **secret** part of the token is never logged or
forwarded. For commands, only the numeric **bot id** (token prefix before `:`) is sent as
`bot_id` so the backend can resolve the tenant.

**Cooldown:** Rapid duplicate button clicks from the same `(recipient_id, value)` pair within
`CALLBACK_COOLDOWN_SECS` (default 10 s) are silently dropped. The gateway returns 200 to Telegram
immediately regardless.

**Forwarded payload — interaction (gateway → backend):**

```json
{
  "event":        "interaction",
  "payload":      "v2_42:a",
  "user_id":      "789012345",
  "recipient_id": "123456789",
  "message_id":   7712,
  "platform":     "telegram"
}
```

**Forwarded payload — command (gateway → backend):**

```json
{
  "event":        "command",
  "payload":      "bank_ostatki",
  "user_id":      "789012345",
  "recipient_id": "123456789",
  "message_id":   7712,
  "platform":     "telegram",
  "bot_id":       "110201543"
}
```

| Field          | Type    | Description |
|----------------|---------|-------------|
| `event`        | string  | `"interaction"` for button clicks, `"command"` for known slash commands |
| `payload`      | string  | Button value, or command name without leading `/` |
| `user_id`      | string  | Platform user ID of the person who clicked / sent the command |
| `recipient_id` | string  | Channel/chat the message was in |
| `message_id`   | integer | ID of the message containing the button / command |
| `platform`     | string  | `"telegram"`, `"slack"`, etc. — for logging only; business logic must not branch on this |
| `bot_id`       | string  | (commands only) Numeric Telegram bot id — **not** the bot secret |

**Forwarded payload — message (gateway → backend):**

```json
{
  "event": "message", "payload": "<text or caption>", "user_id": "<from.id>",
  "recipient_id": "<chat.id>", "message_id": 123, "platform": "telegram",
  "bot_id": "110201543", "chat_type": "private|group|supergroup",
  "sender_name": "<first last>", "mentions_bot": true,
  "reply_to_message_id": 120, "reply_to_text": "...", "reply_to_from_id": "<id or ''>",
  "reply_to_is_bot": true
}
```

`reply_to_*` are `null` / `""` / `false` when the message is not a reply. `reply_to_is_bot` is `true` only when the replied-to message was sent by this bot itself (`reply_to_message.from.id == bot_id`); a reply to another bot gives `false`. `mentions_bot` is true for an
`@bot_username` mention (case-insensitive) or a `text_mention` of the bot user; in private chats it is
informational. Commands (starting with `/`) never produce `event=message`.

**Filter 0 — owner delete.** Checked first for non-callback updates, before discovery logging,
command handling and any forward. It fires only when all of these hold:
- the update has `message` (not `edited_message`, `channel_post`, `callback_query`, etc.);
- `message.text.strip() == "-"` (so `" - "` also matches; captions and other texts do not);
- `str(message.from.id)` is listed in `OWNER_TELEGRAM_IDS`;
- `message.reply_to_message.from.id` equals this bot's id (token prefix before `:`);
- `OWNER_TELEGRAM_IDS` is non-empty (empty or unset → the feature is off, behaviour unchanged).

Works in private chats and groups/supergroups. Actions, best effort:
1. `deleteMessage(chat_id, reply_to_message.message_id)` — the bot's message;
2. `deleteMessage(chat_id, message_id)` — the owner's `-`; attempted even if step 1 failed.

In groups deleting the owner's `-` needs the bot to be an admin with "delete messages"; Telegram also
refuses to delete messages older than 48 h. Failures (`ok=false` or a network error) are logged with
the Telegram `description` / exception type only (never the token) and do not change the response.

Nothing is sent to the backend or the event log. Exactly one `gateway_logs` row is written:
`direction="in"`, `action="owner_delete"`, `recipient_id=<chat.id>`, `message_id=<bot message id>`,
`ok=<bot message deleted>`, `error_text=<description on failure>`; `payload` holds only ids and
result flags (`chat_id`, `chat_type`, `actor_user_id` — the owner's Telegram user id, `bot_message_id`,
`minus_message_id`, `bot_message_deleted`, `minus_message_deleted`, `minus_message_error`) — no message texts. This is an exception from
filter 3: an owner's `-` reply to the bot is **not** forwarded as `event=message`. A `-` from anyone
else, or a `-` not replying to this bot, goes through filters 1–3 as before.

Response to Telegram: `{"ok": true}`.

The backend is not told about owner deletes, so its `TelegramMessageHistory` still shows such a message
as live. A later `delete` / `edit` of it through `/v1/messaging/send` fails with the Telegram description
(e.g. `message to delete not found`) and HTTP 502; the backend command `delete_telegram_messages` reports
it as a gateway error.

**Privacy:** group/supergroup messages that are not forwarded are dropped without their text: it is not
written to logs, `db.log_event` payload, or the event log.

**Backend webhook URL:** configured via `BACKEND_WEBHOOK_URL` env var.
No auth header is sent — network isolation is the only access control.

**Response to Telegram:** always `{"ok": true}` (Telegram requires a 200 within 10 s).

---

### POST /v1/messaging/webhook/set

Create/update Telegram webhook for a bot.

**Request body:**
```json
{
  "bot_token": "123:abc",
  "webhook_url": "https://tg-gateway.example.com/v1/messaging/webhook/123:abc"
}
```

- `webhook_url` is optional.
- If omitted, gateway builds URL as:
  `PUBLIC_WEBHOOK_BASE_URL + "/v1/messaging/webhook/{bot_token}"`.

**Response (200 on success, 502 on Telegram failure):**
```json
{
  "ok": true,
  "webhook_url": "https://tg-gateway.example.com/v1/messaging/webhook/123:abc",
  "telegram_status": 200,
  "telegram": { "ok": true, "result": true }
}
```

---

### POST /v1/messaging/description/set

Set the bot's profile texts (Telegram `setMyDescription` + `setMyShortDescription`).

**Request body:**
```json
{
  "bot_token": "123:abc",
  "description": "up to 512 chars",
  "short_description": "up to 120 chars"
}
```

**Response (200 only if both Telegram calls succeed, otherwise 502):**
```json
{
  "ok": true,
  "telegram_status": 200,
  "telegram": { "ok": true, "result": true },
  "short_telegram_status": 200,
  "short_telegram": { "ok": true, "result": true }
}
```

The gateway logs only text lengths, never the texts or the full token.

---

### POST /v1/messaging/menu-button/set

Set the default menu button for all private chats (Telegram `setChatMenuButton`, no `chat_id`).

**Request body:**
```json
{
  "bot_token": "123:abc",
  "text": "Портал",
  "url": "https://tenant.example.com/app/tg/"
}
```

- `text`: 1..64 chars. `url`: `https://` only (422 otherwise).
- Sent to Telegram as `{"menu_button": {"type": "web_app", "text": ..., "web_app": {"url": ...}}}`.

**Response (200 on success, 502 on Telegram failure):**
```json
{ "ok": true, "telegram_status": 200, "telegram": { "ok": true, "result": true } }
```

---

### GET /v1/messaging/webhook/info/{bot_token}

Read Telegram webhook status for a bot.

**Response:**
```json
{
  "ok": true,
  "connected": true,
  "url": "https://tg-gateway.example.com/v1/messaging/webhook/123:abc",
  "pending_update_count": 0,
  "last_error_date": null,
  "last_error_message": null,
  "telegram_status": 200,
  "telegram": { "...": "..." }
}
```

---

### POST /v1/messaging/webhook/delete

Delete Telegram webhook for a bot.

**Request body:**
```json
{
  "bot_token": "123:abc",
  "drop_pending_updates": true
}
```

**Response (200 on success, 502 on Telegram failure):**
```json
{
  "ok": true,
  "telegram_status": 200,
  "telegram": { "ok": true, "result": true }
}
```

---

### GET /health

Liveness check.

**Response (200):**
```json
{ "ok": true, "db": true, "outbox": "enabled", "token_store": "private", "outbox_worker": "alive", "outbox_worker_last_tick": "2026-12-20T10:00:00+05:00" }
```

`db` is `false` if `DATABASE_URL` is unset or the pool is down. The gateway remains functional
without a database (all DB ops are no-ops).

- `outbox`: `enabled` when the pool is up, `telegram_outbox` is ready and a token store exists;
  otherwise `disabled` (requests with `idempotency_key` go the legacy way).
- `token_store`: `private` (`gateway_private.bot_tokens`), `public_revoked`
  (`public.telegram_bot_tokens`, revoked from PUBLIC and the MCP role) or `none`.
- `outbox_worker`: `alive` / `stalled` / `disabled` / `not_started`, with `outbox_worker_last_tick`
  (ISO time of the last successful claim); see "Outbox worker (v2.8)".

---

## Logging

Every send/edit/delete call and every inbound callback is written to the `gateway_logs` table when
`DATABASE_URL` is set:

| Column       | Notes |
|--------------|-------|
| `direction`  | `"out"` (to platform) or `"in"` (from platform) |
| `endpoint`   | Request path |
| `action`     | Action name |
| `tenant_id`  | From request payload |
| `recipient_id` | Chat/channel identifier |
| `message_id` | Platform message ID |
| `ok`         | Whether the operation succeeded |
| `status_code`| HTTP status returned or received |
| `error_text` | On failure |
| `payload`    | Full request payload (bot_token excluded) |
| `tg_response`| Raw platform API response |

The column `error_text` is hidden from the read-only `mcp_readonly` role used by the Postgres MCP
server, as are `telegram_outbox.last_error` and `telegram_outbox.bot_token_hash`; `payload` and `tg_response` (Telegram users' names and phones) are readable by it
(see `docs/POSTGRES_MCP.md`). A new column in this table must be
hidden or marked as reviewed in `backend_v2/apps/common/test_postgres_mcp_role.py`, otherwise CI fails.

---

## Environment Variables

| Variable               | Required | Default | Description |
|------------------------|----------|---------|-------------|
| `BACKEND_WEBHOOK_URL`  | yes      | —       | Where to forward interaction callbacks (internal URL) |
| `PUBLIC_WEBHOOK_BASE_URL` | no    | —       | Public base URL used by `/v1/messaging/webhook/set` when `webhook_url` is omitted |
| `DATABASE_URL`         | no       | —       | PostgreSQL DSN; omit to disable logging |
| `CALLBACK_COOLDOWN_SECS` | no     | `10`    | Dedup window for identical button clicks |
| `OWNER_TELEGRAM_IDS`   | no       | empty   | Comma-separated Telegram user ids allowed to delete bot messages by replying `-` (spaces ignored); empty → owner delete off. In compose: `TG_GATEWAY_OWNER_TELEGRAM_IDS` |
| `TG_GATEWAY_SYNC_BUDGET_SECONDS` | no | `8` | How long `/send` waits for the first outbox attempt before answering 202 |
| `TG_GATEWAY_OUTBOX_POLL_SECONDS` | no | `5` | Poll interval of the outbox worker |
| `TG_GATEWAY_OUTBOX_BATCH` | no | `20` | Rows the worker takes per tick at most |
| `TG_GATEWAY_OUTBOX_MAX_AGE_SECONDS` | no | `604800` | Resend window since `/send` (7 days); a row that fails later becomes `failed_permanent` |
| `TG_GATEWAY_OUTBOX_MAX_AMBIGUOUS_ATTEMPTS` | no | `5` | Ambiguous failures per message, the first attempt included, before `failed_permanent` |
| `TG_GATEWAY_MCP_ROLE`  | no       | `mcp_readonly` | Postgres MCP role revoked from the fallback token table; in compose taken from `POSTGRES_MCP_USER`. If other roles still hold a grant on that table, the store is refused and the outbox stays off |

`BACKEND_TOKEN` and `N8N_INTEGRATION_TOKEN` are **removed** — network isolation replaces them.
Bot tokens are passed per-request in the `bot_token` field, not as env vars.

---

## Button Value Format (Approval Callbacks)

The backend currently uses a compact format to stay within Telegram's 64-byte callback_data limit:

```
v2_{approval_id}:{decision_code}

Examples:
  v2_2267:a   →  approval 2267, approved
  v2_2267:r   →  approval 2267, rejected
```

This format is owned by the backend — the gateway forwards it as an opaque string. Any new
interactive flows should follow the same `v2_{entity_id}:{code}` convention.
