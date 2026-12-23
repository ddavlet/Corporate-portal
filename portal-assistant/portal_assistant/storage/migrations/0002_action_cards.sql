-- What happened to an action besides its state: cancelled by the owner or for a change, consequences
-- that failed or are not confirmed, and so on. See actions/service.py.
ALTER TABLE actions ADD COLUMN outcome TEXT;
-- The press of the button.
ALTER TABLE actions ADD COLUMN started_at TEXT;
-- Right before the request that changes the portal. Without it nothing has been sent.
ALTER TABLE actions ADD COLUMN sent_at TEXT;
-- The action this one undoes.
ALTER TABLE actions ADD COLUMN undo_of INTEGER REFERENCES actions (id);
CREATE INDEX actions_open_idx ON actions (id) WHERE state IN ('pending', 'executing');
-- Every version of a card reads all its variants.
CREATE INDEX actions_group_idx ON actions (variant_group);
CREATE INDEX actions_undo_idx ON actions (undo_of) WHERE undo_of IS NOT NULL;

-- Grows with every edit of the card: each version is a row of the outbox that edits the previous one.
ALTER TABLE cards ADD COLUMN version INTEGER NOT NULL DEFAULT 0;
CREATE UNIQUE INDEX cards_action_uniq ON cards (action_id) WHERE action_id IS NOT NULL;

-- The last state of an action the model was told in an epoch.
CREATE TABLE action_reports (
    epoch_id   INTEGER NOT NULL REFERENCES epochs (id),
    action_id  INTEGER NOT NULL REFERENCES actions (id),
    state      TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (epoch_id, action_id)
);
