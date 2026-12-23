CREATE VIRTUAL TABLE memory_notes_fts USING fts5 (
    text_stem, content = 'memory_notes', content_rowid = 'id', tokenize = 'unicode61 remove_diacritics 0'
);
-- Notes are never changed, so an insert is all there is to follow.
CREATE TRIGGER memory_notes_fts_insert AFTER INSERT ON memory_notes BEGIN
    INSERT INTO memory_notes_fts (rowid, text_stem) VALUES (new.id, new.text_stem);
END;
INSERT INTO memory_notes_fts (memory_notes_fts) VALUES ('rebuild');
CREATE INDEX memory_notes_date_idx ON memory_notes (note_date);

-- tool_use_id of the call that made the row: a call repeated after a restart finds it.
ALTER TABLE memory_notes ADD COLUMN call_key TEXT;
CREATE UNIQUE INDEX memory_notes_call_uniq ON memory_notes (call_key) WHERE call_key IS NOT NULL;
ALTER TABLE memory_docs ADD COLUMN call_key TEXT;
CREATE UNIQUE INDEX memory_docs_call_uniq ON memory_docs (call_key) WHERE call_key IS NOT NULL;
-- The message of the owner a note rests on, written by code. Empty in a trusted note: all of its text is his.
ALTER TABLE memory_notes ADD COLUMN owner_words TEXT;
-- What the file held at the import: the same file again does not overwrite later edits.
ALTER TABLE memory_docs ADD COLUMN import_hash TEXT;

-- When a paused digest is continued by itself.
ALTER TABLE digest_runs ADD COLUMN retry_at TEXT;
-- Last row of usage before the model was told to finish: the calls after it are counted.
ALTER TABLE digest_runs ADD COLUMN wrap_up_usage_id INTEGER;
-- Step of the turn that asked to correct the format.
ALTER TABLE digest_runs ADD COLUMN format_seq INTEGER;
CREATE UNIQUE INDEX digest_runs_turn_uniq ON digest_runs (turn_id) WHERE turn_id IS NOT NULL;
