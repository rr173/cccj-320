"""In-place migration from a pre-inventory database.

A database created by the original schema only knows ``available``/
``on_loan`` copies and has no inventory tables.  Upgrading must preserve all
existing data (copies, loans, reservations, sessions) and then support the
full inventory workflow without a manual rebuild.
"""
from fastapi.testclient import TestClient

from app.database import SCHEMA_SQL, db_conn, init_db
from app.main import create_app

# The original ``copy`` table definition, before inventory introduced the
# ``missing`` status and ``current_disposition_id``.
LEGACY_COPY_DDL = """
CREATE TABLE copy (
    item_code   TEXT PRIMARY KEY,
    title_id    TEXT NOT NULL,
    branch_id   TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'available'
                CHECK (status IN ('available', 'on_loan')),
    created_at  TEXT NOT NULL
);
CREATE INDEX idx_copy_title_branch ON copy(title_id, branch_id);
CREATE INDEX idx_copy_loan ON copy(status);
"""


def _build_legacy_db(path):
    with db_conn(path) as conn:
        conn.executescript(SCHEMA_SQL)
        # Revert to the legacy shape: no inventory tables and the old copy
        # table without the ``missing`` status.
        conn.executescript(
            "DROP TABLE IF EXISTS inventory_line; "
            "DROP TABLE IF EXISTS inventory_sheet; "
            "DROP TABLE IF EXISTS stock_event; "
            "DROP TABLE IF EXISTS disposition; "
            "DROP TABLE copy;")
        conn.executescript(LEGACY_COPY_DDL)
        conn.execute(
            "INSERT INTO branch(branch_id, name) VALUES ('east', 'East')")
        conn.execute(
            "INSERT INTO catalog_title(title_id, title, created_at) "
            "VALUES ('t1', 'Title', '2026-01-01T00:00:00+00:00')")
        conn.execute(
            "INSERT INTO copy(item_code, title_id, branch_id, status, "
            "created_at) VALUES ('E-1', 't1', 'east', 'available', "
            "'2026-01-01T00:00:00+00:00')")
        conn.execute(
            "INSERT INTO copy(item_code, title_id, branch_id, status, "
            "created_at) VALUES ('E-2', 't1', 'east', 'on_loan', "
            "'2026-01-01T00:00:00+00:00')")
        # Inventory tables must not exist yet.
        assert conn.execute(
            "SELECT COUNT(*) c FROM sqlite_master WHERE type='table' "
            "AND name IN ('inventory_sheet', 'stock_event', "
            "'disposition', 'inventory_line')").fetchone()["c"] == 0


def test_legacy_db_migrates_and_keeps_data(tmp_path, monkeypatch):
    db_file = tmp_path / "legacy.db"
    _build_legacy_db(str(db_file))
    monkeypatch.setenv("KIOSK_DB_PATH", str(db_file))

    init_db(str(db_file))

    with db_conn(str(db_file)) as conn:
        # Existing rows survive with their statuses.
        rows = {r["item_code"]: r["status"] for r in conn.execute(
            "SELECT item_code, status FROM copy")}
        assert rows == {"E-1": "available", "E-2": "on_loan"}
        # New schema is live.
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(copy)")}
        assert "current_disposition_id" in cols
        for table in ("inventory_sheet", "inventory_line", "stock_event",
                      "disposition"):
            assert conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,)).fetchone() is not None
        # The pre-existing available copy is backfilled as an in-stock entry.
        event = conn.execute(
            "SELECT kind, reason FROM stock_event WHERE item_code='E-1'"
        ).fetchone()
        assert event["kind"] == "entered"

    # Running init again is a no-op (idempotent), and the migrated database
    # supports the complete inventory workflow.
    init_db(str(db_file))
    client = TestClient(create_app())
    sheet = client.post("/api/admin/inventories",
                        json={"branch_id": "east"}).json()
    # Only the available legacy copy is an inventory object.
    assert [ln["item_code"] for ln in sheet["lines"]] == ["E-1"]
    report = client.post(
        f"/api/admin/inventories/{sheet['inventory_id']}/close").json()
    assert report["counts"]["shortage"] == 1
    receipt = client.post(
        f"/api/admin/inventories/{sheet['inventory_id']}/dispose").json()
    assert [m["item_code"] for m in receipt["marked_missing"]] == ["E-1"]
    disposition_id = receipt["marked_missing"][0]["disposition_id"]
    with db_conn(str(db_file)) as conn:
        assert conn.execute(
            "SELECT status FROM copy WHERE item_code='E-1'"
        ).fetchone()["status"] == "missing"
    # Recovery works against the migrated data.
    r = client.post("/api/admin/recoveries", json={
        "item_code": "E-1", "branch_id": "east",
        "disposition_id": disposition_id})
    assert r.status_code == 201, r.text
    with db_conn(str(db_file)) as conn:
        assert conn.execute(
            "SELECT status FROM copy WHERE item_code='E-1'"
        ).fetchone()["status"] == "available"
        # The on-loan legacy copy was never touched.
        assert conn.execute(
            "SELECT status FROM copy WHERE item_code='E-2'"
        ).fetchone()["status"] == "on_loan"
