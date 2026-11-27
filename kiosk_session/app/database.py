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

-- ------------------------------------------------------------------ --
-- Library reservations / hold pickup
-- ------------------------------------------------------------------ --

-- A kiosk / access point can (but need not) belong to a branch.  The
-- branch recorded here is what the end-of-session pickup action checks
-- against; it is deliberately *not* the session focus medium, because a
-- session may be handed off between machines.
CREATE TABLE IF NOT EXISTS medium_branch (
    medium_id  TEXT PRIMARY KEY,
    branch_id  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS branch (
    branch_id  TEXT PRIMARY KEY,
    name       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS catalog_title (
    title_id   TEXT PRIMARY KEY,
    title      TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Every physical copy of a title.  ``item_code`` is the unique copy
-- barcode that staff scan.
CREATE TABLE IF NOT EXISTS copy (
    item_code   TEXT PRIMARY KEY,
    title_id    TEXT NOT NULL,
    branch_id   TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'available'
                CHECK (status IN ('available', 'on_loan')),
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_copy_title_branch ON copy(title_id, branch_id);
CREATE INDEX IF NOT EXISTS idx_copy_loan ON copy(status);

-- A reader's request: one title plus branch preferences in priority
-- order.  ``queue_seq`` is the server-side receipt order used to make
-- all allocation decisions deterministic and starvation free.
CREATE TABLE IF NOT EXISTS reservation (
    reservation_id TEXT PRIMARY KEY,
    title_id       TEXT NOT NULL,
    status         TEXT NOT NULL
                   CHECK (status IN ('waiting', 'confirmed', 'fulfilled',
                                     'cancelled')),
    queue_seq      INTEGER NOT NULL UNIQUE,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    -- SHA-256 of the reader's pickup credential (bearer secret, issued
    -- once at creation just like the session token).
    credential_hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reservation_title ON reservation(title_id, status);

CREATE TABLE IF NOT EXISTS reservation_pref (
    reservation_id TEXT NOT NULL,
    position       INTEGER NOT NULL,
    branch_id      TEXT NOT NULL,
    PRIMARY KEY (reservation_id, position)
);

-- Pickup proposals, kept as an append-only history so that "the offer the
-- reader saw" has a stable identity.  The *current* offer is the newest row
-- (highest ``id``) for the reservation; its ``proposal_id`` is what the
-- reader confirms.  Every reassignment appends a row with a fresh id, so an
-- interrupted offer can never be redeemed even when the branch later
-- happens to be the same again.  ``confirmed_at`` anchors the deadline.
-- ``copy_item_code`` is only chosen at confirmation time and kept for the
-- audit trail (pickup may scan any copy of the title at the branch, so it
-- is not a hard pin).
CREATE TABLE IF NOT EXISTS proposal (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    reservation_id TEXT NOT NULL,
    proposal_id    TEXT NOT NULL UNIQUE,
    branch_id      TEXT NOT NULL,
    status         TEXT NOT NULL
                   CHECK (status IN ('pending', 'confirmed', 'cancelled',
                                     'claimed', 'expired')),
    proposed_at    TEXT NOT NULL,
    copy_item_code TEXT,
    confirmed_at   TEXT,
    expires_at     TEXT,
    closed_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_proposal_res
    ON proposal(reservation_id, id);
CREATE INDEX IF NOT EXISTS idx_proposal_branch
    ON proposal(branch_id, status);

CREATE TABLE IF NOT EXISTS loan (
    loan_id              TEXT PRIMARY KEY,
    reservation_id       TEXT NOT NULL,
    item_code            TEXT NOT NULL,
    title_id             TEXT NOT NULL,
    branch_id            TEXT NOT NULL,
    session_id           TEXT,
    checkout_medium      TEXT,
    borrowed_at          TEXT NOT NULL,
    returned_at          TEXT,
    return_branch        TEXT
);
CREATE INDEX IF NOT EXISTS idx_loan_reservation ON loan(reservation_id);
CREATE INDEX IF NOT EXISTS idx_loan_borrowed ON loan(borrowed_at);

-- Reader-facing loan receipts, keyed by the session that produced them.
-- Only the credential holder of that session may read them (same privacy
-- rule as ``private_end_receipt``).
CREATE TABLE IF NOT EXISTS loan_receipt (
    receipt_id  TEXT PRIMARY KEY,
    session_id  TEXT NOT NULL,
    loan_id     TEXT NOT NULL,
    payload     TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_loan_receipt_session
    ON loan_receipt(session_id);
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
