-- Queries of the web search, as they were sent.
CREATE TABLE web_searches (
    id         INTEGER PRIMARY KEY,
    turn_id    INTEGER NOT NULL REFERENCES turns (id),
    -- Id of the block in the answer of the model.
    call_id    TEXT NOT NULL UNIQUE,
    query      TEXT NOT NULL,
    -- Number of results. Neither this nor an error: the answer broke off or the search has not run yet.
    found      INTEGER,
    error      TEXT,
    created_at TEXT NOT NULL
);

-- Billed apart from the tokens, already a part of cost_micros.
ALTER TABLE usage ADD COLUMN web_searches INTEGER NOT NULL DEFAULT 0;
