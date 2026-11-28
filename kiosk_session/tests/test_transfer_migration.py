"""In-place migration from a pre-transfer database.

A database created before inter-branch transfers only allows
``available``/``on_loan``/``missing`` copies, has no ``transfer`` stock-event
reason and none of the transfer tables.  Upgrading must preserve every
existing row (including the monotonic stock-event ids) and then support the
full transfer workflow.
"""
from fastapi.testclient import TestClient

from app.database import SCHEMA_SQL, db_conn, init_db
from app.main import create_app

# The copy / stock_event definitions as they were before the transfer
# feature widened their CHECK constraints.
LEGACY_COPY_DDL = """
CREATE TABLE copy (
    item_code   TEXT PRIMARY KEY,
    title_id    TEXT NOT NULL,
    branch_id   TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'available'
                CHECK (status IN ('available', 'on_loan', 'missing')),
    current_disposition_id TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX idx_copy_title_branch ON copy(title_id, branch_id);
CREATE INDEX idx_copy_loan ON copy(status);
"""

LEGACY_EVENT_DDL = """
CREATE TABLE stock_event (
    event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    item_code   TEXT NOT NULL,
    branch_id   TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('entered', 'left')),
    reason      TEXT NOT NULL CHECK (
                    reason IN ('checkout', 'return', 'marked_missing',
                               'recovered')),
    created_at  TEXT NOT NULL
);
CREATE INDEX idx_stock_event_copy ON stock_event(item_code, event_id);
"""


def _build_legacy_transfer_db(path):
    with db_conn(path) as conn:
        conn.executescript(SCHEMA_SQL)
        # Strip everything the transfer feature added.
        conn.executescript(
            "DROP TABLE IF EXISTS transfer_unboxing; "
            "DROP TABLE IF EXISTS transfer_receipt; "
            "DROP TABLE IF EXISTS transfer_item; "
            "DROP TABLE IF EXISTS transfer_box; "
            "DROP TABLE stock_event; "
            "DROP TABLE copy;")
        conn.executescript(LEGACY_COPY_DDL)
        conn.executescript(LEGACY_EVENT_DDL)
        conn.execute(
            "INSERT INTO branch(branch_id, name) VALUES "
            "('east', 'East'), ('west', 'West')")
        conn.execute(
            "INSERT INTO catalog_title(title_id, title, created_at) "
            "VALUES ('t1', 'Title', '2026-01-01T00:00:00+00:00')")
        conn.execute(
            "INSERT INTO copy(item_code, title_id, branch_id, status, "
            "created_at) VALUES ('E-1', 't1', 'east', 'available', "
            "'2026-01-01T00:00:00+00:00')")
        conn.execute(
            "INSERT INTO stock_event(item_code, branch_id, kind, reason, "
            "created_at) VALUES ('E-1', 'east', 'entered', 'return', "
            "'2026-01-01T00:00:00+00:00')")
        assert conn.execute(
            "SELECT COUNT(*) c FROM sqlite_master WHERE type='table' "
            "AND name LIKE 'transfer_%'").fetchone()["c"] == 0


def test_legacy_db_migrates_and_supports_transfers(tmp_path, monkeypatch):
    db_file = tmp_path / "legacy-transfer.db"
    _build_legacy_transfer_db(str(db_file))
    monkeypatch.setenv("KIOSK_DB_PATH", str(db_file))

    init_db(str(db_file))

    with db_conn(str(db_file)) as conn:
        # Existing copy and its stock event survive; the event keeps its id.
        assert conn.execute(
            "SELECT status FROM copy WHERE item_code='E-1'"
        ).fetchone()["status"] == "available"
        event = conn.execute(
            "SELECT event_id, kind, reason FROM stock_event "
            "WHERE item_code='E-1'").fetchone()
        assert event["event_id"] == 1
        assert event["reason"] == "return"
        # The widened constraints are live.
        copy_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='copy'"
        ).fetchone()["sql"]
        assert "in_transfer" in copy_sql
        event_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND "
            "name='stock_event'").fetchone()["sql"]
        assert "'transfer'" in event_sql
        for table in ("transfer_box", "transfer_item", "transfer_receipt",
                      "transfer_unboxing"):
            assert conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,)).fetchone() is not None

    # init_db is idempotent and the migrated database runs a full transfer.
    init_db(str(db_file))
    client = TestClient(create_app())
    box = client.post("/api/admin/transfers", json={
        "box_code": "BOX-1", "origin_branch": "east",
        "destination_branch": "west", "item_codes": ["E-1"]})
    assert box.status_code == 201, box.text
    dispatched = client.post("/api/admin/transfers/BOX-1/dispatch", json={
        "from_branch": "east", "to_branch": "west"})
    assert dispatched.status_code == 201, dispatched.text
    receipt = next(r for r in dispatched.json()["receipts"]
                   if r["status"] == "open")["receipt_id"]
    signed = client.post(
        f"/api/admin/transfers/receipts/{receipt}/sign",
        json={"signing_branch": "west"})
    assert signed.status_code == 200, signed.text
    opened = client.post("/api/admin/transfers/BOX-1/unboxing", json={
        "branch_id": "west",
        "decisions": [{"item_code": "E-1", "decision": "accepted"}]})
    assert opened.status_code == 200, opened.text
    with db_conn(str(db_file)) as conn:
        row = conn.execute(
            "SELECT status, branch_id FROM copy WHERE item_code='E-1'"
        ).fetchone()
        assert row["status"] == "available" and row["branch_id"] == "west"
        # The original event is preserved and new transfer events were appended.
        reasons = [r["reason"] for r in conn.execute(
            "SELECT reason FROM stock_event WHERE item_code='E-1' "
            "ORDER BY event_id")]
        assert reasons == ["return", "transfer", "transfer"]
