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
-- barcode that staff scan.  ``missing`` copies have left the borrowable
-- stock via a confirmed inventory disposition and cannot be lent, picked
-- up or proposed until a recovery brings them back.  ``current_disposition_id``
-- points at the disposition that explains the copy's current non-available
-- state (the latest marked-missing record while it stays missing).
CREATE TABLE IF NOT EXISTS copy (
    item_code   TEXT PRIMARY KEY,
    title_id    TEXT NOT NULL,
    branch_id   TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'available'
                CHECK (status IN ('available', 'on_loan', 'missing')),
    current_disposition_id TEXT,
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

-- ------------------------------------------------------------------ --
-- Branch inventory (stocktaking while loans/returns keep running)
-- ------------------------------------------------------------------ --

-- Append-only history of every transition of a copy into/out of the
-- *borrowable stock* (a copy that is ``available`` and physically held at a
-- branch).  A continuous stretch of rows with no ``left`` event is one
-- "in-stock period".  Inventory uses this log to decide, without any
-- background job, whether a copy ever left the branch's borrowable stock
-- while a sheet was open, and whether it is still in the same in-stock
-- period at disposition time.  The monotonic ``event_id`` makes "since the
-- sheet opened" comparisons independent of clock/timestamp ties.
CREATE TABLE IF NOT EXISTS stock_event (
    event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    item_code   TEXT NOT NULL,
    branch_id   TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('entered', 'left')),
    reason      TEXT NOT NULL CHECK (
                    reason IN ('checkout', 'return', 'marked_missing',
                               'recovered')),
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stock_event_copy
    ON stock_event(item_code, event_id);

-- One stocktaking sheet per branch.  Only a sheet in status ``open`` accepts
-- scans; at most one open sheet may exist per branch.  The object set is
-- frozen at opening: copies that enter stock afterwards are never added.
-- ``base_event_id`` is the high-water mark of stock_event at opening, so a
-- later ``left`` row with a higher id proves the copy left the borrowable
-- stock while this sheet was alive.
CREATE TABLE IF NOT EXISTS inventory_sheet (
    inventory_id  TEXT PRIMARY KEY,
    branch_id     TEXT NOT NULL,
    status        TEXT NOT NULL
                  CHECK (status IN ('open', 'closed', 'disposed')),
    opened_at     TEXT NOT NULL,
    closed_at     TEXT,
    disposed_at   TEXT,
    base_event_id INTEGER NOT NULL,
    report_json   TEXT
);
CREATE INDEX IF NOT EXISTS idx_inventory_branch
    ON inventory_sheet(branch_id, status);

-- One row per frozen inventory object.  ``result`` is computed once at
-- closing and never rewritten by later loans/returns:
--   seen      – scanned and never left the branch's borrowable stock;
--   shortage  – not scanned and never left the stock;
--   circulated – left the borrowable stock at least once after opening,
--                even if it was scanned or later came back.
CREATE TABLE IF NOT EXISTS inventory_line (
    inventory_id TEXT NOT NULL,
    item_code    TEXT NOT NULL,
    title_id     TEXT NOT NULL,
    scanned      INTEGER NOT NULL DEFAULT 0 CHECK (scanned IN (0, 1)),
    scanned_at   TEXT,
    result       TEXT CHECK (result IN ('seen', 'shortage', 'circulated')),
    PRIMARY KEY (inventory_id, item_code)
);
CREATE INDEX IF NOT EXISTS idx_inventory_line_result
    ON inventory_line(inventory_id, result);

-- Disposition records: one per shortage that staff confirm (marked_missing)
-- or one per later recovery (recovered).  A recovery must reference the
-- marked_missing disposition that put *this* copy into its current missing
-- round, so an old disposition can never clear a later missing round.
CREATE TABLE IF NOT EXISTS disposition (
    disposition_id TEXT PRIMARY KEY,
    inventory_id   TEXT NOT NULL,
    item_code      TEXT NOT NULL,
    branch_id      TEXT NOT NULL,
    kind           TEXT NOT NULL CHECK (kind IN ('marked_missing',
                                                 'recovered')),
    note           TEXT,
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_disposition_copy
    ON disposition(item_code, created_at);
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


def _migrate_copy_table(conn: sqlite3.Connection) -> None:
    """Upgrade a pre-inventory database in place.

    The original ``copy`` table only allowed ``available``/``on_loan`` and had
    no ``current_disposition_id`` column.  SQLite cannot alter a CHECK
    constraint, so the table is rebuilt once; existing data, loans and
    reservations are preserved.  Existing available copies are backfilled as
    ``entered`` stock events so the event log covers the full lifecycle.
    """
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(copy)")}
    if "current_disposition_id" in columns:
        return  # created by the current schema, nothing to migrate
    conn.execute("ALTER TABLE copy RENAME TO copy_legacy")
    conn.execute(
        "CREATE TABLE copy ("
        "item_code TEXT PRIMARY KEY, title_id TEXT NOT NULL, "
        "branch_id TEXT NOT NULL, "
        "status TEXT NOT NULL DEFAULT 'available' "
        "CHECK (status IN ('available', 'on_loan', 'missing')), "
        "current_disposition_id TEXT, created_at TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO copy(item_code, title_id, branch_id, status, "
        "current_disposition_id, created_at) "
        "SELECT item_code, title_id, branch_id, status, NULL, created_at "
        "FROM copy_legacy")
    conn.execute("DROP TABLE copy_legacy")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_copy_title_branch "
                 "ON copy(title_id, branch_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_copy_loan ON copy(status)")
    # Backfill the stock-event history for copies that already existed before
    # the upgrade: every currently available copy is an ``entered`` member.
    existing = conn.execute(
        "SELECT COUNT(*) AS c FROM stock_event").fetchone()["c"]
    if existing == 0:
        conn.execute(
            "INSERT INTO stock_event(item_code, branch_id, kind, reason, "
            "created_at) SELECT item_code, branch_id, 'entered', 'return', "
            "created_at FROM copy WHERE status='available'")


def init_db(path: str | None = None) -> None:
    with db_conn(path) as conn:
        conn.executescript(SCHEMA_SQL)
        _migrate_copy_table(conn)
        if conn.execute("SELECT COUNT(*) AS c FROM medium").fetchone()["c"] == 0:
            conn.executemany(
                "INSERT INTO medium(medium_id, kind, private_capable) "
                "VALUES (?, ?, ?)", SEED_MEDIA)
