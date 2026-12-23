-- 1: a transcription the owner has rejected with the button "correct". It is not his words any more.
ALTER TABLE messages ADD COLUMN is_replaced INTEGER NOT NULL DEFAULT 0;
-- The message whose transcription this one corrects.
ALTER TABLE messages ADD COLUMN replaces_id INTEGER REFERENCES messages (id);

-- The message `owner_words` of a note are from.
ALTER TABLE memory_notes ADD COLUMN owner_message_id INTEGER REFERENCES messages (id);
-- Notes as they are read: while the message is rejected, a note with its words is not trusted.
CREATE VIEW current_notes AS
SELECT n.id, n.note_date, n.text, n.source, n.call_key, n.created_at,
    CASE WHEN m.is_replaced = 1 THEN 0 ELSE n.trusted END AS trusted,
    CASE WHEN m.is_replaced = 1 THEN NULL ELSE n.owner_words END AS owner_words
FROM memory_notes n LEFT JOIN messages m ON m.id = n.owner_message_id;

-- Recognition of a voice message. The turn waits in the queue while its job is `queued`.
CREATE TABLE voice_jobs (
    id          INTEGER PRIMARY KEY,
    message_id  INTEGER NOT NULL UNIQUE REFERENCES messages (id),
    turn_id     INTEGER NOT NULL UNIQUE REFERENCES turns (id),
    -- cancelled: the turn was stopped meanwhile; retried: the button has made a new message of it.
    state       TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'done', 'failed', 'cancelled', 'retried')),
    -- Attempts begun, also those a restart has interrupted.
    starts      INTEGER NOT NULL DEFAULT 0,
    -- Temporary failures: one is repeated.
    failures    INTEGER NOT NULL DEFAULT 0,
    reason      TEXT,
    language    TEXT,
    -- Every change of the message on the screen is a row of the outbox that edits the previous one.
    version     INTEGER NOT NULL DEFAULT 0,
    message_key TEXT,
    created_at  TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX voice_jobs_queued_idx ON voice_jobs (id) WHERE state = 'queued';

-- The owner pressed "correct" and the service waits for the right text.
CREATE TABLE voice_corrections (
    id          INTEGER PRIMARY KEY,
    message_id  INTEGER NOT NULL UNIQUE REFERENCES messages (id),
    topic_id    INTEGER REFERENCES topics (id),
    state       TEXT NOT NULL DEFAULT 'waiting' CHECK (state IN ('waiting', 'corrected', 'kept')),
    -- 1: the button has stopped the turn, so "leave as is" has to ask the question again.
    is_stopped  INTEGER NOT NULL,
    -- Row of the outbox with the request for the text: a reply to it is a correction in any topic.
    prompt_key  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX voice_corrections_waiting_idx ON voice_corrections (id) WHERE state = 'waiting';

ALTER TABLE provider_cleanup ADD COLUMN next_attempt_at TEXT;
CREATE INDEX provider_cleanup_pending_idx ON provider_cleanup (id) WHERE state = 'pending';

-- Place in the current list; empty: the term has left it.
ALTER TABLE keyterms ADD COLUMN position INTEGER;
