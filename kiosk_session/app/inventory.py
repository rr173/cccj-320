"""Branch inventory (stocktaking) while loans and returns keep running.

Lifecycle
---------
``open`` → zero or more ``scan`` calls → ``close`` (fixed report) →
``dispose`` (confirm the whole report; shortages may become missing copies) →
optional ``recovery`` when a missing copy is found on the shelves.

Frozen object set
-----------------
The objects of a sheet are exactly the copies that are *available* (on the
shelves and lendable) at the sheet's branch when it is opened.  Copies that
enter the branch's borrowable stock afterwards are never added to this sheet.

What makes a scan valid
-----------------------
A scan counts only when the barcode is a frozen object of *this* sheet **and**
the copy has not left the branch's borrowable stock since the sheet opened.
Repeating a valid scan never double counts.  The append-only ``stock_event``
log is the source of truth: any ``left`` row with an ``event_id`` above the
sheet's ``base_event_id`` proves the copy circulated while the sheet was
alive, even if it was scanned or later returned to the same branch.

Fixed closing report
--------------------
Closing classifies every frozen object once and stores the result:

* ``circulated`` – left the branch's borrowable stock at least once after
  opening (scanned or not, returned or not);
* ``seen``       – never left and was scanned;
* ``shortage``   – never left and was not scanned.

After closing the sheet accepts no more scans and the report is never
rewritten by later loans or returns.  Repeating a close (or a disposition)
returns the first result without processing anything again.

Disposition
-----------
Staff confirm the whole closed report.  A shortage becomes a missing copy
only when it is still in the *same* in-stock period* that began before the
sheet opened (no stock transition at all since the opening baseline).  A
shortage that was lent/returned, or marked missing by another inventory in
the meantime, is skipped with an explanatory note and never blocks the rest
of the sheet.  The disposition may happen after later sheets have already
opened or closed.

Recovery
--------
A missing copy is restored only by scanning the physical item at its home
branch and citing the exact disposition that turned *this round* into a
missing round (``copy.current_disposition_id``).  An old disposition cannot
clear a later missing round.  Missing copies leave lendable stock immediately
and stay out of every reservation allocation until recovered.

Concurrency
-----------
Every operation runs in one ``BEGIN IMMEDIATE`` transaction, so a loan and a
missing-marking can never occupy the same copy and reservation re-matching
always observes the stock state that actually won the write lock.
"""
from __future__ import annotations

import json
import sqlite3

from .database import db_conn
from .engine import _record_stock_event, _sync_title
from .errors import ApiError
from .security import new_token, now_iso

# --------------------------------------------------------------------------- #
# internal helpers
# --------------------------------------------------------------------------- #


def _locked_sheet(conn: sqlite3.Connection,
                  inventory_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM inventory_sheet WHERE inventory_id=?",
        (inventory_id,)).fetchone()
    if row is None:
        raise ApiError(404, "INVENTORY_NOT_FOUND", "unknown inventory sheet")
    return row


def _require_branch(conn: sqlite3.Connection, branch_id: str) -> None:
    if conn.execute("SELECT 1 FROM branch WHERE branch_id=?",
                    (branch_id,)).fetchone() is None:
        raise ApiError(404, "BRANCH_NOT_FOUND",
                       f"unknown branch {branch_id}")


def _stock_high_water(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT COALESCE(MAX(event_id), 0) AS m FROM stock_event"
    ).fetchone()["m"]


def _left_stock_since(conn: sqlite3.Connection, item_code: str,
                      base_event_id: int) -> bool:
    """True when the copy left some branch's borrowable stock after the
    sheet's opening baseline (a checkout or a missing-marking)."""
    return conn.execute(
        "SELECT 1 FROM stock_event WHERE item_code=? AND kind='left' "
        "AND event_id > ? LIMIT 1",
        (item_code, base_event_id)).fetchone() is not None


def _line_view(row: sqlite3.Row) -> dict:
    return {
        "item_code": row["item_code"],
        "title_id": row["title_id"],
        "scanned": bool(row["scanned"]),
        "scanned_at": row["scanned_at"],
        "result": row["result"],
    }


def _sheet_payload(conn: sqlite3.Connection, sheet: sqlite3.Row,
                   include_lines: bool = True) -> dict:
    payload = {
        "inventory_id": sheet["inventory_id"],
        "branch_id": sheet["branch_id"],
        "status": sheet["status"],
        "opened_at": sheet["opened_at"],
        "closed_at": sheet["closed_at"],
        "disposed_at": sheet["disposed_at"],
    }
    if include_lines:
        lines = [
            _line_view(r) for r in conn.execute(
                "SELECT * FROM inventory_line WHERE inventory_id=? "
                "ORDER BY item_code", (sheet["inventory_id"],))]
        payload["lines"] = lines
        payload["counts"] = {
            "total": len(lines),
            "scanned": sum(1 for ln in lines if ln["scanned"]),
            "seen": sum(1 for ln in lines if ln["result"] == "seen"),
            "shortage": sum(1 for ln in lines if ln["result"] == "shortage"),
            "circulated": sum(
                1 for ln in lines if ln["result"] == "circulated"),
        }
        if sheet["report_json"] is not None:
            payload["report"] = json.loads(sheet["report_json"])
    return payload


# --------------------------------------------------------------------------- #
# open / scan / close
# --------------------------------------------------------------------------- #


def open_inventory(branch_id: str) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_branch(conn, branch_id)
        open_row = conn.execute(
            "SELECT 1 FROM inventory_sheet WHERE branch_id=? AND status='open'",
            (branch_id,)).fetchone()
        if open_row is not None:
            raise ApiError(409, "INVENTORY_ALREADY_OPEN",
                           "this branch already has an open inventory sheet")
        ts = now_iso()
        base = _stock_high_water(conn)
        inventory_id = new_token(12)
        conn.execute(
            "INSERT INTO inventory_sheet(inventory_id, branch_id, status, "
            "opened_at, base_event_id) VALUES (?, ?, 'open', ?, ?)",
            (inventory_id, branch_id, ts, base))
        # Freeze the object set: lendable copies physically at this branch at
        # opening time.  Later arrivals are deliberately not inserted.
        objects = conn.execute(
            "SELECT item_code, title_id FROM copy WHERE branch_id=? "
            "AND status='available' ORDER BY item_code",
            (branch_id,)).fetchall()
        conn.executemany(
            "INSERT INTO inventory_line(inventory_id, item_code, title_id, "
            "scanned) VALUES (?, ?, ?, 0)",
            [(inventory_id, r["item_code"], r["title_id"]) for r in objects])
        conn.commit()
        sheet = _locked_sheet(conn, inventory_id)
        payload = _sheet_payload(conn, sheet)
    return payload


def scan_inventory(inventory_id: str, item_code: str) -> dict:
    """Record one physical barcode scan against an open sheet.

    Scans observe items on the shelves, never loan/return requests: a copy
    that was lent after opening is refused even if it later comes back.  A
    repeated scan is acknowledged (``duplicate=True``) but never counted
    twice.
    """
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        sheet = _locked_sheet(conn, inventory_id)
        if sheet["status"] != "open":
            raise ApiError(409, "INVENTORY_NOT_OPEN",
                           "this sheet is closed and no longer accepts scans")
        line = conn.execute(
            "SELECT * FROM inventory_line WHERE inventory_id=? AND item_code=?",
            (inventory_id, item_code)).fetchone()
        if line is None:
            # Distinguish an unknown barcode from a copy that exists but was
            # never part of this sheet's frozen object set.
            if conn.execute("SELECT 1 FROM copy WHERE item_code=?",
                            (item_code,)).fetchone() is None:
                raise ApiError(404, "COPY_NOT_FOUND", "unknown copy")
            raise ApiError(409, "NOT_INVENTORY_OBJECT",
                           "this copy is not part of the frozen inventory set")
        if _left_stock_since(conn, item_code, sheet["base_event_id"]):
            raise ApiError(409, "COPY_CIRCULATED",
                           "the copy left the branch's borrowable stock after "
                           "the sheet opened; it cannot be a valid scan")
        copy = conn.execute("SELECT * FROM copy WHERE item_code=?",
                            (item_code,)).fetchone()
        if copy["status"] != "available" or copy["branch_id"] != sheet["branch_id"]:
            raise ApiError(409, "COPY_NOT_AVAILABLE",
                           "the copy is not currently on this branch's shelves")
        duplicate = bool(line["scanned"])
        if not duplicate:
            ts = now_iso()
            conn.execute(
                "UPDATE inventory_line SET scanned=1, scanned_at=? "
                "WHERE inventory_id=? AND item_code=?",
                (ts, inventory_id, item_code))
        conn.commit()
        sheet = _locked_sheet(conn, inventory_id)
        line = conn.execute(
            "SELECT * FROM inventory_line WHERE inventory_id=? AND item_code=?",
            (inventory_id, item_code)).fetchone()
        payload = _sheet_payload(conn, sheet, include_lines=False)
        payload["scan"] = {
            "item_code": item_code,
            "title_id": line["title_id"],
            "duplicate": duplicate,
            "scanned": True,
            "scanned_at": line["scanned_at"],
        }
        payload["counts"] = _scan_counts(conn, inventory_id)
    return payload


def _scan_counts(conn: sqlite3.Connection, inventory_id: str) -> dict:
    rows = conn.execute(
        "SELECT COUNT(*) AS total, "
        "SUM(CASE WHEN scanned=1 THEN 1 ELSE 0 END) AS scanned "
        "FROM inventory_line WHERE inventory_id=?",
        (inventory_id,)).fetchone()
    return {"total": rows["total"], "scanned": rows["scanned"] or 0}


def close_inventory(inventory_id: str) -> dict:
    """Freeze the per-copy report.  Idempotent: repeating a close returns the
    report produced by the first close and never reprocesses anything."""
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        sheet = _locked_sheet(conn, inventory_id)
        if sheet["status"] == "open":
            ts = now_iso()
            lines = conn.execute(
                "SELECT * FROM inventory_line WHERE inventory_id=?",
                (inventory_id,)).fetchall()
            report_lines = []
            for line in lines:
                circulated = _left_stock_since(
                    conn, line["item_code"], sheet["base_event_id"])
                if circulated:
                    result = "circulated"
                elif line["scanned"]:
                    result = "seen"
                else:
                    result = "shortage"
                conn.execute(
                    "UPDATE inventory_line SET result=? "
                    "WHERE inventory_id=? AND item_code=?",
                    (result, inventory_id, line["item_code"]))
                report_lines.append(
                    {"item_code": line["item_code"],
                     "title_id": line["title_id"],
                     "scanned": bool(line["scanned"]),
                     "result": result})
            counts = {
                "total": len(report_lines),
                "seen": sum(1 for r in report_lines if r["result"] == "seen"),
                "shortage": sum(
                    1 for r in report_lines if r["result"] == "shortage"),
                "circulated": sum(
                    1 for r in report_lines
                    if r["result"] == "circulated"),
            }
            report = {"closed_at": ts, "counts": counts,
                      "lines": report_lines}
            conn.execute(
                "UPDATE inventory_sheet SET status='closed', closed_at=?, "
                "report_json=? WHERE inventory_id=?",
                (ts, json.dumps(report), inventory_id))
            conn.commit()
        else:
            # First close already happened: return its frozen report as-is.
            conn.commit()
        sheet = _locked_sheet(conn, inventory_id)
        payload = _sheet_payload(conn, sheet)
    return payload


# --------------------------------------------------------------------------- #
# disposition (confirm the whole report) and recovery
# --------------------------------------------------------------------------- #


def dispose_inventory(inventory_id: str) -> dict:
    """Confirm the whole closed report and turn still-short copies missing.

    Idempotent: a second confirmation returns the first disposition receipt
    and never marks anything again.  Each shortage is judged independently
    inside the single transaction, so one skipped copy cannot block the rest.
    """
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        sheet = _locked_sheet(conn, inventory_id)
        if sheet["status"] == "disposed":
            conn.commit()
            return _disposition_receipt(conn, sheet)
        if sheet["status"] != "closed":
            raise ApiError(409, "INVENTORY_NOT_CLOSED",
                           "the report must be closed before it can be confirmed")
        ts = now_iso()
        shortages = conn.execute(
            "SELECT * FROM inventory_line WHERE inventory_id=? "
            "AND result='shortage' ORDER BY item_code",
            (inventory_id,)).fetchall()
        marked, skipped, synced_titles = [], [], set()
        for line in shortages:
            item_code = line["item_code"]
            copy = conn.execute("SELECT * FROM copy WHERE item_code=?",
                                (item_code,)).fetchone()
            reason = _skip_reason(conn, copy, item_code, sheet, ts)
            if reason is not None:
                skipped.append({"item_code": item_code,
                                "title_id": line["title_id"],
                                "reason": reason})
                continue
            disposition_id = new_token(12)
            conn.execute(
                "INSERT INTO disposition(disposition_id, inventory_id, "
                "item_code, branch_id, kind, note, created_at) "
                "VALUES (?, ?, ?, ?, 'marked_missing', NULL, ?)",
                (disposition_id, inventory_id, item_code,
                 sheet["branch_id"], ts))
            conn.execute(
                "UPDATE copy SET status='missing', "
                "current_disposition_id=? WHERE item_code=?",
                (disposition_id, item_code))
            _record_stock_event(conn, item_code, sheet["branch_id"],
                                "left", "marked_missing", ts)
            marked.append({"item_code": item_code,
                           "title_id": line["title_id"],
                           "disposition_id": disposition_id})
            synced_titles.add(copy["title_id"])
        # The skip explanations are part of the immutable disposition record:
        # freeze them into the stored report so a repeated confirmation reads
        # exactly the first result without re-evaluating any copy.
        report = json.loads(sheet["report_json"]) if sheet["report_json"] else {}
        report["disposed_at"] = ts
        report["skipped"] = skipped
        report["marked_missing"] = [
            {"item_code": m["item_code"], "disposition_id": m["disposition_id"]}
            for m in marked]
        conn.execute(
            "UPDATE inventory_sheet SET status='disposed', disposed_at=?, "
            "report_json=? WHERE inventory_id=?",
            (ts, json.dumps(report), inventory_id))
        # Re-match waiting reservations against the reduced stock; confirmed
        # holds keep their branch and deadline untouched.
        for title_id in synced_titles:
            _sync_title(conn, title_id, ts)
        conn.commit()
        sheet = _locked_sheet(conn, inventory_id)
        payload = _disposition_receipt(conn, sheet)
    return payload


def _skip_reason(conn: sqlite3.Connection, copy: sqlite3.Row | None,
                 item_code: str, sheet: sqlite3.Row, ts: str) -> str | None:
    """Why a shortage row must not be marked missing during confirmation."""
    if copy is None:
        return "copy_no_longer_in_catalogue"
    if copy["status"] == "missing":
        return "already_marked_missing_by_another_inventory"
    if copy["status"] == "on_loan":
        return "on_loan_since_closing"
    if copy["branch_id"] != sheet["branch_id"]:
        return "moved_branch_since_closing"
    # The copy is available, but any stock transition after the opening
    # baseline means it is no longer in the same continuous in-stock period:
    # it was lent/returned (or otherwise cycled) while the sheet was alive.
    if conn.execute(
            "SELECT 1 FROM stock_event WHERE item_code=? "
            "AND event_id > ? LIMIT 1",
            (item_code, sheet["base_event_id"])).fetchone() is not None:
        return "left_borrowable_stock_since_opening"
    return None


def _disposition_receipt(conn: sqlite3.Connection,
                         sheet: sqlite3.Row) -> dict:
    marked = [
        {"item_code": r["item_code"], "title_id": r["title_id"],
         "disposition_id": r["disposition_id"], "created_at": r["created_at"]}
        for r in conn.execute(
            "SELECT d.*, l.title_id FROM disposition d "
            "JOIN inventory_line l ON l.inventory_id=d.inventory_id "
            "AND l.item_code=d.item_code "
            "WHERE d.inventory_id=? AND d.kind='marked_missing' "
            "ORDER BY d.item_code", (sheet["inventory_id"],))]
    # Skip explanations live inside the frozen report payload: they were
    # computed at disposition time and never change afterwards.
    report = json.loads(sheet["report_json"]) if sheet["report_json"] else {}
    skipped = report.get("skipped", [])
    return {
        "inventory_id": sheet["inventory_id"],
        "branch_id": sheet["branch_id"],
        "status": sheet["status"],
        "opened_at": sheet["opened_at"],
        "closed_at": sheet["closed_at"],
        "disposed_at": sheet["disposed_at"],
        "marked_missing": marked,
        "skipped": skipped,
        "counts": {
            "marked_missing": len(marked),
            "skipped": len(skipped),
        },
    }


def register_recovery(item_code: str, branch_id: str,
                      disposition_id: str) -> dict:
    """Restore a missing copy found on the shelves at its home branch.

    The cited disposition must be the exact marked_missing record that put
    this copy into its *current* missing round; an old disposition from a
    previous round is rejected, so it can never clear a later missing round.
    """
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_branch(conn, branch_id)
        copy = conn.execute("SELECT * FROM copy WHERE item_code=?",
                            (item_code,)).fetchone()
        if copy is None:
            raise ApiError(404, "COPY_NOT_FOUND", "unknown copy")
        disposition = conn.execute(
            "SELECT * FROM disposition WHERE disposition_id=?",
            (disposition_id,)).fetchone()
        if disposition is None:
            raise ApiError(404, "DISPOSITION_NOT_FOUND",
                           "unknown disposition record")
        if disposition["kind"] != "marked_missing":
            raise ApiError(409, "DISPOSITION_WRONG_KIND",
                           "a recovery must cite a marked_missing disposition")
        if disposition["item_code"] != item_code:
            raise ApiError(409, "DISPOSITION_WRONG_COPY",
                           "the disposition belongs to another copy")
        if copy["status"] != "missing":
            raise ApiError(409, "COPY_NOT_MISSING",
                           "this copy is not currently marked missing")
        if copy["current_disposition_id"] != disposition_id:
            raise ApiError(409, "DISPOSITION_SUPERSEDED",
                           "a newer disposition governs this copy; the cited "
                           "record cannot clear this missing round")
        if copy["branch_id"] != branch_id or disposition["branch_id"] != branch_id:
            # Recovery scans the physical item at the branch that lost it.
            raise ApiError(409, "WRONG_BRANCH",
                           "recovery must be scanned at the copy's home branch")
        ts = now_iso()
        recovery_id = new_token(12)
        conn.execute(
            "INSERT INTO disposition(disposition_id, inventory_id, item_code, "
            "branch_id, kind, note, created_at) "
            "VALUES (?, ?, ?, ?, 'recovered', ?, ?)",
            (recovery_id, disposition["inventory_id"], item_code, branch_id,
             f"recovered against {disposition_id}", ts))
        conn.execute(
            "UPDATE copy SET status='available', "
            "current_disposition_id=NULL WHERE item_code=?",
            (item_code,))
        _record_stock_event(conn, item_code, branch_id,
                            "entered", "recovered", ts)
        _sync_title(conn, copy["title_id"], ts)
        conn.commit()
    return {
        "item_code": item_code,
        "title_id": copy["title_id"],
        "branch_id": branch_id,
        "status": "available",
        "recovery_id": recovery_id,
        "recovered_disposition_id": disposition_id,
        "recovered_at": ts,
    }


# --------------------------------------------------------------------------- #
# reads
# --------------------------------------------------------------------------- #


def get_inventory(inventory_id: str) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        sheet = _locked_sheet(conn, inventory_id)
        payload = _sheet_payload(conn, sheet)
        conn.commit()
    return payload


def list_inventories(branch_id: str | None = None) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if branch_id is not None:
            _require_branch(conn, branch_id)
            rows = conn.execute(
                "SELECT * FROM inventory_sheet WHERE branch_id=? "
                "ORDER BY opened_at, inventory_id", (branch_id,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM inventory_sheet "
                "ORDER BY opened_at, inventory_id").fetchall()
        payload = {
            "inventories": [_sheet_payload(conn, r, include_lines=False)
                            for r in rows]}
        conn.commit()
    return payload


def get_disposition(disposition_id: str) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM disposition WHERE disposition_id=?",
            (disposition_id,)).fetchone()
        if row is None:
            raise ApiError(404, "DISPOSITION_NOT_FOUND",
                           "unknown disposition record")
        payload = dict(row)
        conn.commit()
    return payload
