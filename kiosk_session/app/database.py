"""SQLite connection handling.

Every request opens its own short-lived connection.  All write paths use
``BEGIN IMMEDIATE`` so that concurrent requests are serialised at the SQLite
writer lock; all invariant checks therefore run inside the same transaction
that performs the mutation.
"""
from __future__ import annotations

import contextlib
import os
import sqlite3

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS flow (
    flow_id     TEXT PRIMARY KEY,
    definition  TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS medium (
    medium_id       TEXT PRIMARY KEY,
    kind            TEXT NOT NULL,
    private_capable INTEGER NOT NULL CHECK (private_capable IN (0, 1))
);

CREATE TABLE IF NOT EXISTS session (
    session_id         TEXT PRIMARY KEY,
    flow_id            TEXT NOT NULL,
    status             TEXT NOT NULL CHECK (status IN ('active', 'ended')),
    current_step_id    TEXT NOT NULL,
    current_occ        INTEGER NOT NULL,
    focus_medium       TEXT NOT NULL,
    session_token_hash TEXT NOT NULL,
    input_token_hash   TEXT NOT NULL,
    handoff_id         TEXT,
    handoff_expires_at TEXT,
    public_end_marker  TEXT,
    private_end_receipt TEXT,
    ended_at           TEXT,
    created_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS step_occurrence (
    session_id  TEXT NOT NULL,
    occ         INTEGER NOT NULL,
    step_id     TEXT NOT NULL,
    entered_at  TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('pending', 'answered', 'withdrawn')),
    PRIMARY KEY (session_id, occ)
);

CREATE TABLE IF NOT EXISTS answer (
    session_id    TEXT NOT NULL,
    occ           INTEGER NOT NULL,
    value         TEXT NOT NULL,
    submitted_at  TEXT NOT NULL,
    revoked_at    TEXT,
    PRIMARY KEY (session_id, occ)
);

CREATE TABLE IF NOT EXISTS handoff (
    handoff_id   TEXT PRIMARY KEY,
    session_id   TEXT NOT NULL,
    from_medium  TEXT NOT NULL,
    to_medium    TEXT NOT NULL,
    step_id      TEXT NOT NULL,
    occ          INTEGER NOT NULL,
    code_hash    TEXT NOT NULL,
    status       TEXT NOT NULL CHECK (
                    status IN ('pending', 'confirmed', 'expired',
                               'cancelled', 'superseded')),
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    confirmed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_handoff_session ON handoff(session_id);
CREATE INDEX IF NOT EXISTS idx_answer_session ON answer(session_id);
"""

SEED_MEDIA = [
    ("screen_large", "large_screen", 0),
    ("screen_small", "small_screen", 0),
    ("braille_keyboard", "braille", 1),
]


def db_path() -> str:
    return os.environ.get("KIOSK_DB_PATH", os.path.join(os.getcwd(), "kiosk.db"))


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=10, check_same_thread=False,
                           isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextlib.contextmanager
def db_conn(path: str | None = None):
    conn = _connect(path or db_path())
    try:
        yield conn
    finally:
        conn.close()


def init_db(path: str | None = None) -> None:
    with db_conn(path) as conn:
        conn.executescript(SCHEMA_SQL)
        if conn.execute("SELECT COUNT(*) AS c FROM medium").fetchone()["c"] == 0:
            conn.executemany(
                "INSERT INTO medium(medium_id, kind, private_capable) "
                "VALUES (?, ?, ?)", SEED_MEDIA)
