"""SQLite schema and connection setup shared by the API and worker."""

import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS user (
    name TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    admin INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS playlist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_id TEXT NOT NULL,
    name TEXT,
    owner TEXT NOT NULL REFERENCES user(name) ON DELETE RESTRICT,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_playlist_owner_pid ON playlist(owner, playlist_id);
CREATE TABLE IF NOT EXISTS sync_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    next_sync_at REAL NOT NULL DEFAULT 0,
    started_at REAL NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO sync_state (id) VALUES (1);
CREATE TABLE IF NOT EXISTS content (
    playlist_row INTEGER NOT NULL REFERENCES playlist(id) ON DELETE CASCADE,
    id TEXT NOT NULL,
    play_order INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('OK', 'DELETED')),
    filename TEXT,
    tags TEXT NOT NULL DEFAULT '{}',
    missed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (playlist_row, id),
    UNIQUE (playlist_row, filename),
    CHECK ((status = 'OK') = (filename IS NOT NULL))
);
"""

PLAYLIST_COLUMNS = {
    "status": "TEXT CHECK (status IN ('SYNCED', 'UNREACHABLE', 'DELETED'))",
    "sync_error": "TEXT",
    "content_initialized": "INTEGER NOT NULL DEFAULT 0",
}


@contextmanager
def connect(path):
    db = sqlite3.connect(path, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    try:
        with db:
            yield db
    finally:
        db.close()


def initialize(path):
    with connect(path) as db:
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(playlist)")}
        for name, definition in PLAYLIST_COLUMNS.items():
            if name not in columns:
                db.execute(f"ALTER TABLE playlist ADD COLUMN {name} {definition}")
