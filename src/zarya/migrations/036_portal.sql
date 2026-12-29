CREATE TABLE portal_owner (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    login TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    pin_hash TEXT NOT NULL
);

CREATE TABLE portal_devices (
    id TEXT PRIMARY KEY,
    token_hash TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    last_active REAL NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE portal_attempts (at REAL NOT NULL);
