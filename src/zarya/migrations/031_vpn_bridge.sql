CREATE TABLE vpn_state (
    source TEXT PRIMARY KEY, owner TEXT NOT NULL, ack INTEGER NOT NULL,
    sequence INTEGER NOT NULL, snapshot TEXT NOT NULL, received INTEGER NOT NULL
);
CREATE TABLE vpn_events (
    source TEXT NOT NULL, id INTEGER NOT NULL, offer_id INTEGER NOT NULL,
    kind TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(source,id)
);
CREATE INDEX vpn_events_offer ON vpn_events(source,offer_id,kind,id);
CREATE TABLE vpn_offers (
    source TEXT NOT NULL, bot TEXT NOT NULL, owner TEXT NOT NULL, offer_id INTEGER NOT NULL,
    revision TEXT NOT NULL, token TEXT NOT NULL UNIQUE, label TEXT NOT NULL,
    message INTEGER, layout TEXT NOT NULL DEFAULT '', PRIMARY KEY(source,bot,owner,offer_id)
);
CREATE TABLE vpn_commands (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, bot TEXT NOT NULL, owner TEXT NOT NULL,
    offer_id INTEGER NOT NULL, revision TEXT NOT NULL, expires INTEGER NOT NULL,
    result TEXT
);
CREATE INDEX vpn_commands_pending ON vpn_commands(source,owner,result,expires);
CREATE TABLE vpn_notices (
    source TEXT NOT NULL, key TEXT NOT NULL, owner TEXT NOT NULL, bot TEXT,
    text TEXT NOT NULL, attempted INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(source,key)
);
