CREATE TABLE vpn_preferences (
    id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL DEFAULT 1,
    style TEXT NOT NULL DEFAULT 'zarya', revision INTEGER NOT NULL DEFAULT 1,
    generation INTEGER NOT NULL DEFAULT 0, awaiting_snapshot INTEGER NOT NULL DEFAULT 0,
    suppress_through INTEGER NOT NULL DEFAULT 0, suppress_source TEXT NOT NULL DEFAULT ''
);
INSERT INTO vpn_preferences(id) VALUES (1);
ALTER TABLE vpn_commands ADD COLUMN generation INTEGER NOT NULL DEFAULT 0;
ALTER TABLE vpn_commands ADD COLUMN issued INTEGER NOT NULL DEFAULT 0;
UPDATE vpn_commands SET issued=1 WHERE result IS NULL;
ALTER TABLE vpn_offers ADD COLUMN generation INTEGER NOT NULL DEFAULT 0;
CREATE TABLE vpn_copy (
    key TEXT PRIMARY KEY, owner TEXT NOT NULL, facts TEXT NOT NULL, button TEXT,
    deadline REAL NOT NULL, state TEXT NOT NULL DEFAULT 'queued', text TEXT, label TEXT
);
CREATE INDEX vpn_copy_pending ON vpn_copy(state,deadline);
ALTER TABLE model_calls ADD COLUMN integration_bot_id TEXT;
