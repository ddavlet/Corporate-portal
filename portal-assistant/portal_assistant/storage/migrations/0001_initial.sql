-- Times are ISO 8601 in UTC. Days are calendar days of Asia/Tashkent. Money is integer micro-dollars.

CREATE TABLE settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Incoming Telegram updates of the owner. The offset lives in settings and is written in the same transaction.
CREATE TABLE updates (
    update_id    INTEGER PRIMARY KEY,
    payload      TEXT NOT NULL,
    state        TEXT NOT NULL DEFAULT 'new' CHECK (state IN ('new', 'done', 'failed')),
    error        TEXT,
    received_at  TEXT NOT NULL,
    processed_at TEXT
);
CREATE INDEX updates_new_idx ON updates (update_id) WHERE state = 'new';

CREATE TABLE topics (
    id         INTEGER PRIMARY KEY,
    kind       TEXT NOT NULL CHECK (kind IN ('assistant', 'decisions', 'digests', 'case')),
    thread_id  INTEGER UNIQUE,
    title      TEXT NOT NULL,
    -- unavailable: Telegram refused to create the topic, messages go to the general chat with a label.
    state      TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'unavailable')),
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX topics_main_kind_uniq ON topics (kind) WHERE kind <> 'case';

CREATE TABLE messages (
    id            INTEGER PRIMARY KEY,
    direction     TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    kind          TEXT NOT NULL DEFAULT 'text',
    topic_id      INTEGER REFERENCES topics (id),
    update_id     INTEGER UNIQUE REFERENCES updates (update_id),
    turn_id       INTEGER REFERENCES turns (id),
    tg_message_id INTEGER,
    text          TEXT NOT NULL DEFAULT '',
    text_stem     TEXT NOT NULL DEFAULT '',
    quote         TEXT NOT NULL DEFAULT '',
    -- Forwarded by the owner: the text is somebody else's.
    is_forwarded  INTEGER NOT NULL DEFAULT 0,
    file_id       TEXT,
    created_at    TEXT NOT NULL
);
CREATE INDEX messages_created_idx ON messages (created_at);
CREATE UNIQUE INDEX messages_answer_uniq ON messages (turn_id) WHERE direction = 'out';

CREATE VIRTUAL TABLE messages_fts USING fts5 (
    text_stem, content = 'messages', content_rowid = 'id', tokenize = 'unicode61 remove_diacritics 0'
);
CREATE TRIGGER messages_fts_insert AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts (rowid, text_stem) VALUES (new.id, new.text_stem);
END;
CREATE TRIGGER messages_fts_update AFTER UPDATE OF text_stem ON messages BEGIN
    INSERT INTO messages_fts (messages_fts, rowid, text_stem) VALUES ('delete', old.id, old.text_stem);
    INSERT INTO messages_fts (rowid, text_stem) VALUES (new.id, new.text_stem);
END;

-- A stretch of conversation with an unchanged prefix: prompt, tools and context are snapshots.
CREATE TABLE epochs (
    id               INTEGER PRIMARY KEY,
    kind             TEXT NOT NULL CHECK (kind IN ('dialog', 'case', 'digest')),
    topic_id         INTEGER REFERENCES topics (id),
    state            TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'closed')),
    model            TEXT NOT NULL,
    system_prompt    TEXT NOT NULL,
    tools            TEXT NOT NULL,
    tools_incomplete INTEGER NOT NULL DEFAULT 0,
    context          TEXT NOT NULL DEFAULT '',
    context_tokens   INTEGER NOT NULL DEFAULT 0,
    opened_at        TEXT NOT NULL,
    last_used_at     TEXT NOT NULL,
    closed_at        TEXT,
    close_reason     TEXT
);
CREATE UNIQUE INDEX epochs_open_uniq ON epochs (kind, COALESCE(topic_id, 0)) WHERE state = 'open';

CREATE TABLE turns (
    id             INTEGER PRIMARY KEY,
    kind           TEXT NOT NULL DEFAULT 'dialog' CHECK (kind IN ('dialog', 'digest')),
    message_id     INTEGER UNIQUE REFERENCES messages (id),
    topic_id       INTEGER REFERENCES topics (id),
    epoch_id       INTEGER REFERENCES epochs (id),
    state          TEXT NOT NULL DEFAULT 'queued'
                   CHECK (state IN ('queued', 'running', 'paused', 'done', 'stopped', 'failed')),
    -- Grows with every resume: each pause gets its own reply.
    attempt        INTEGER NOT NULL DEFAULT 1,
    pause_reason   TEXT,
    stop_requested INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL,
    started_at     TEXT,
    finished_at    TEXT
);
CREATE INDEX turns_pending_idx ON turns (id) WHERE state IN ('queued', 'running', 'paused');

-- Content is the exact JSON sent to and received from the model.
CREATE TABLE steps (
    id          INTEGER PRIMARY KEY,
    turn_id     INTEGER NOT NULL REFERENCES turns (id),
    epoch_id    INTEGER NOT NULL REFERENCES epochs (id),
    seq         INTEGER NOT NULL,
    -- discarded: a refused or broken answer, kept for the record and never sent back.
    kind        TEXT NOT NULL CHECK (kind IN ('user', 'assistant', 'tool_results', 'discarded')),
    content     TEXT NOT NULL,
    stop_reason TEXT,
    created_at  TEXT NOT NULL,
    UNIQUE (turn_id, seq)
);
CREATE INDEX steps_epoch_idx ON steps (epoch_id, id);

CREATE TABLE tool_calls (
    id          INTEGER PRIMARY KEY,
    turn_id     INTEGER NOT NULL REFERENCES turns (id),
    step_id     INTEGER NOT NULL REFERENCES steps (id),
    tool_use_id TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    arguments   TEXT NOT NULL,
    read_only   INTEGER NOT NULL,
    state       TEXT NOT NULL DEFAULT 'pending'
                CHECK (state IN ('pending', 'running', 'done', 'failed', 'rejected', 'cancelled', 'unknown')),
    result      TEXT,
    created_at  TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX tool_calls_step_idx ON tool_calls (step_id, id);

CREATE TABLE actions (
    id               INTEGER PRIMARY KEY,
    turn_id          INTEGER REFERENCES turns (id),
    company          TEXT NOT NULL,
    tool             TEXT NOT NULL,
    arguments        TEXT NOT NULL,
    preview          TEXT NOT NULL DEFAULT '',
    preview_hash     TEXT NOT NULL DEFAULT '',
    confirm_token    TEXT,
    expires_at       TEXT,
    state            TEXT NOT NULL DEFAULT 'pending'
                     CHECK (state IN ('pending', 'executing', 'done', 'failed', 'unknown', 'cancelled')),
    nonce            TEXT NOT NULL UNIQUE,
    variant_group    TEXT,
    idempotency_key  TEXT NOT NULL UNIQUE,
    portal_action_id INTEGER,
    result           TEXT,
    created_at       TEXT NOT NULL,
    finished_at      TEXT
);

CREATE TABLE decision_items (
    id         INTEGER PRIMARY KEY,
    tag        TEXT NOT NULL,
    step_key   TEXT NOT NULL,
    company    TEXT NOT NULL,
    title      TEXT NOT NULL,
    payload    TEXT NOT NULL DEFAULT '{}',
    can_decide INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    closed_at  TEXT,
    UNIQUE (tag, step_key)
);

CREATE TABLE cards (
    id               INTEGER PRIMARY KEY,
    action_id        INTEGER REFERENCES actions (id),
    decision_item_id INTEGER REFERENCES decision_items (id),
    topic_id         INTEGER REFERENCES topics (id),
    tg_message_id    INTEGER,
    created_at       TEXT NOT NULL,
    closed_at        TEXT,
    CHECK ((action_id IS NULL) <> (decision_item_id IS NULL))
);

-- Outgoing messages. edit_key points to the row whose Telegram message is edited.
CREATE TABLE outbox (
    id               INTEGER PRIMARY KEY,
    dedupe_key       TEXT NOT NULL UNIQUE,
    edit_key         TEXT,
    topic_id         INTEGER REFERENCES topics (id),
    payload          TEXT NOT NULL,
    -- 0 rich message, 1 HTML, 2 plain text: a refused form is replaced with the next one.
    form             INTEGER NOT NULL DEFAULT 0,
    -- 1: a possible duplicate is better than a lost text.
    resend_ambiguous INTEGER NOT NULL DEFAULT 1,
    state            TEXT NOT NULL DEFAULT 'queued'
                     CHECK (state IN ('queued', 'sending', 'sent', 'ambiguous', 'failed')),
    attempts         INTEGER NOT NULL DEFAULT 0,
    ambiguous_count  INTEGER NOT NULL DEFAULT 0,
    next_attempt_at  TEXT,
    tg_message_id    INTEGER,
    error            TEXT,
    created_at       TEXT NOT NULL,
    finished_at      TEXT
);
CREATE INDEX outbox_pending_idx ON outbox (id) WHERE state IN ('queued', 'sending');

CREATE TABLE memory_docs (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('journal', 'reference')),
    version    INTEGER NOT NULL,
    content    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (name, version)
);

CREATE TABLE memory_notes (
    id         INTEGER PRIMARY KEY,
    note_date  TEXT NOT NULL,
    text       TEXT NOT NULL,
    text_stem  TEXT NOT NULL DEFAULT '',
    source     TEXT NOT NULL,
    trusted    INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE digest_runs (
    id          INTEGER PRIMARY KEY,
    day         TEXT NOT NULL,
    trigger     TEXT NOT NULL CHECK (trigger IN ('auto', 'manual')),
    turn_id     INTEGER REFERENCES turns (id),
    state       TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    finished_at TEXT
);
CREATE UNIQUE INDEX digest_runs_auto_uniq ON digest_runs (day) WHERE trigger = 'auto';

CREATE TABLE usage (
    id                    INTEGER PRIMARY KEY,
    day                   TEXT NOT NULL,
    kind                  TEXT NOT NULL CHECK (kind IN ('dialog', 'digest')),
    turn_id               INTEGER REFERENCES turns (id),
    epoch_id              INTEGER REFERENCES epochs (id),
    model                 TEXT NOT NULL,
    input_tokens          INTEGER NOT NULL DEFAULT 0,
    output_tokens         INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens     INTEGER NOT NULL DEFAULT 0,
    cache_write_5m_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_1h_tokens INTEGER NOT NULL DEFAULT 0,
    cost_micros           INTEGER NOT NULL,
    created_at            TEXT NOT NULL
);
CREATE INDEX usage_day_idx ON usage (day, kind);

CREATE TABLE budget_days (
    day            TEXT PRIMARY KEY,
    limit_micros   INTEGER NOT NULL,
    reserve_micros INTEGER NOT NULL,
    extra_micros   INTEGER NOT NULL DEFAULT 0,
    -- Number of one-time raises; a button raises the limit only if it carries the current number.
    raises         INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE keyterms (
    term       TEXT PRIMARY KEY,
    source     TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE provider_cleanup (
    id           INTEGER PRIMARY KEY,
    provider     TEXT NOT NULL,
    external_id  TEXT NOT NULL,
    state        TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'done')),
    attempts     INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL,
    finished_at  TEXT,
    UNIQUE (provider, external_id)
);

CREATE TABLE seen_urls (
    url        TEXT PRIMARY KEY,
    source     TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE files (
    id         INTEGER PRIMARY KEY,
    stored_as  TEXT NOT NULL UNIQUE,
    name       TEXT NOT NULL,
    size       INTEGER NOT NULL,
    sha256     TEXT NOT NULL,
    source     TEXT NOT NULL,
    created_at TEXT NOT NULL
);
