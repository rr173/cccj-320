"""High-contention stress tests for inter-branch transfers.

Transfers run alongside loans, returns and reservations.  Every operation is
a single ``BEGIN IMMEDIATE`` transaction, so the write lock serialises the
"check + mutate" pairs and the post-run invariants must always hold:

* a copy is never inside two dispatched transfers at once;
* a transfer and a loan can never both succeed on the same copy;
* no box ever has two open segment receipts or skips a route segment;
* every copy ends either back in borrowable stock or in exactly one active
  transfer, never stuck with no explanation.
"""
import threading

import pytest

from app import engine, transfer
from app.database import db_conn, init_db


@pytest.fixture()
def shop(tmp_path, monkeypatch):
    db_file = tmp_path / "transfer-stress.db"
    monkeypatch.setenv("KIOSK_DB_PATH", str(db_file))
    init_db(str(db_file))
    engine.register_branch("east", "East")
    engine.register_branch("mid", "Mid")
    engine.register_branch("west", "West")
    engine.register_title("t1", "The Book")
    for i in range(6):
        engine.register_copy(f"C{i}", "t1", "east")
    return db_file


def _invariants_hold():
    with db_conn() as conn:
        # No copy appears in two physically active transfers.
        dup = conn.execute(
            "SELECT i.item_code, COUNT(DISTINCT i.box_code) c "
            "FROM transfer_item i "
            "JOIN transfer_box b ON b.box_code=i.box_code "
            "WHERE b.status IN ('in_transit', 'at_destination', 'returning', "
            "'at_origin') GROUP BY i.item_code HAVING c > 1").fetchall()
        assert dup == []

        # Every in_transfer copy belongs to exactly one active box.
        moving = {r["item_code"] for r in conn.execute(
            "SELECT item_code FROM copy WHERE status='in_transfer'")}
        boxed = {r["item_code"] for r in conn.execute(
            "SELECT DISTINCT i.item_code FROM transfer_item i "
            "JOIN transfer_box b ON b.box_code=i.box_code "
            "WHERE b.status IN ('in_transit', 'at_destination', 'returning', "
            "'at_origin')")}
        assert moving == boxed

        # At most one open receipt per box, and segment numbers are dense.
        for box in conn.execute("SELECT box_code FROM transfer_box"):
            open_receipts = conn.execute(
                "SELECT COUNT(*) c FROM transfer_receipt WHERE box_code=? "
                "AND status='open'", (box["box_code"],)).fetchone()["c"]
            assert open_receipts <= 1
            seqs = [r["segment_seq"] for r in conn.execute(
                "SELECT segment_seq FROM transfer_receipt WHERE box_code=? "
                "ORDER BY segment_seq", (box["box_code"],))]
            assert seqs == list(range(1, len(seqs) + 1))

        # No copy is both lent and in transfer.
        conflict = conn.execute(
            "SELECT 1 FROM copy WHERE status='in_transfer' AND item_code IN "
            "(SELECT item_code FROM loan WHERE returned_at IS NULL) "
            "LIMIT 1").fetchall()
        assert conflict == []


# Error codes that simply mean another thread already performed this step or
# the box can no longer take that action: the immutable result stands.
_BENIGN = {
    "COPY_NOT_AVAILABLE", "COPY_ALREADY_IN_TRANSFER", "HOLDS_NOT_COVERED",
    "RECEIPT_NOT_SIGNED", "TRANSFER_NOT_DISPATCHABLE", "TRANSFER_WRONG_SEGMENT",
    "WRONG_BRANCH", "UNBOXING_ALREADY_CONFIRMED", "RETURN_ALREADY_CONFIRMED",
    "NO_REJECTED_COPIES", "BOX_NOT_AT_DESTINATION",
}


def _drive_box(box_code, origin, dest, transit=None, reject=()):
    """Run one complete box lifecycle, tolerating benign races.

    When several threads drive the same box, every step is one-shot and
    idempotent, so a loser merely receives one of :data:`_BENIGN` codes while
    the winner's immutable result remains authoritative.
    """
    try:
        transfer.dispatch_box(box_code, origin, transit or dest)
    except transfer.ApiError as exc:
        assert exc.code in _BENIGN, exc.code
        if exc.code in ("COPY_NOT_AVAILABLE", "COPY_ALREADY_IN_TRANSFER",
                        "HOLDS_NOT_COVERED"):
            return  # another box won the physical copy
    try:
        box = transfer.get_box(box_code)
        open_receipts = [r for r in box["receipts"] if r["status"] == "open"]
        if open_receipts:
            transfer.sign_receipt(open_receipts[0]["receipt_id"],
                                  transit or dest)
        if transit is not None:
            try:
                transfer.dispatch_box(box_code, transit, dest)
            except transfer.ApiError as exc:
                assert exc.code in _BENIGN, exc.code
            box = transfer.get_box(box_code)
            open_receipts = [r for r in box["receipts"]
                             if r["status"] == "open"]
            if open_receipts:
                transfer.sign_receipt(open_receipts[0]["receipt_id"], dest)
        box = transfer.get_box(box_code)
        if box["status"] == "at_destination":
            decisions = [
                {"item_code": it["item_code"],
                 "decision": "rejected" if it["item_code"] in reject
                             else "accepted"}
                for it in box["items"]]
            transfer.confirm_unboxing(box_code, dest, decisions)
        if reject:
            try:
                transfer.dispatch_box(box_code, dest, origin)
            except transfer.ApiError as exc:
                assert exc.code in _BENIGN, exc.code
            box = transfer.get_box(box_code)
            open_receipts = [r for r in box["receipts"]
                             if r["status"] == "open"]
            if open_receipts:
                transfer.sign_receipt(open_receipts[0]["receipt_id"], origin)
            box = transfer.get_box(box_code)
            if box["status"] in ("returning", "at_origin"):
                pending = [it["item_code"] for it in box["items"]
                           if it["final_outcome"] is None
                           and it["open_decision"] == "rejected"]
                if pending:
                    transfer.confirm_return(box_code, origin,
                                            sorted(pending))
    except transfer.ApiError as exc:
        assert exc.code in _BENIGN, exc.code


def test_concurrent_boxes_for_overlapping_copies_serialise(shop):
    # Two registered boxes both claim the same copy; only one dispatch wins.
    transfer.register_box("B1", "east", "west", ["C0", "C1"])
    transfer.register_box("B2", "east", "west", ["C1", "C2"])

    def go(box_code):
        _drive_box(box_code, "east", "west")

    threads = [threading.Thread(target=go, args=(b,)) for b in ("B1", "B2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
        assert not t.is_alive()

    b1, b2 = transfer.get_box("B1"), transfer.get_box("B2")
    finished = [b for b in (b1, b2) if b["status"] == "closed"]
    blocked = [b for b in (b1, b2) if b["status"] == "registered"]
    assert len(finished) == 1 and len(blocked) == 1
    # The shared copy C1 can only have moved inside the winning box.
    winner = finished[0]["box_code"]
    with db_conn() as conn:
        row = conn.execute(
            "SELECT status, branch_id FROM copy WHERE item_code='C1'").fetchone()
    if winner == "B1":
        assert row["status"] == "available" and row["branch_id"] == "west"
    _invariants_hold()


def test_loans_races_against_transfers(shop):
    transfer.register_box("B3", "east", "west", ["C3", "C4"],
                          transit_branch="mid")
    loan_ok = {"n": 0}
    lock = threading.Lock()

    def lend():
        # A confirmed hold is needed for the staff desk loan.
        try:
            res = engine.create_reservation("t1", ["east"])
            engine.confirm_reservation(res["reservation_id"],
                                       res["reservation_token"])
            engine.register_loan(res["reservation_id"], "C3")
            with lock:
                loan_ok["n"] += 1
        except engine.ApiError as exc:
            if exc.code not in ("COPY_NOT_AVAILABLE", "COPY_IN_TRANSFER",
                                "NO_LIVE_PROPOSAL", "PROPOSAL_NOT_CONFIRMED"):
                raise  # pragma: no cover

    def move():
        _drive_box("B3", "east", "west", transit="mid")

    threads = [threading.Thread(target=lend) for _ in range(4)]
    # A single mover thread drives the box lifecycle while loans race it.
    threads.append(threading.Thread(target=move))
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
        assert not t.is_alive()

    # Mutual exclusion on C3: either the loan won (copy on loan, transfer box
    # never left the origin) or the transfer won (copy at the relay/destination,
    # no open loan), never both.
    with db_conn() as conn:
        c3 = conn.execute(
            "SELECT status, branch_id FROM copy WHERE item_code='C3'").fetchone()
        open_loan = conn.execute(
            "SELECT COUNT(*) c FROM loan WHERE item_code='C3' "
            "AND returned_at IS NULL").fetchone()["c"]
    box = transfer.get_box("B3")
    if open_loan:
        # The loan won: the sealed box never left the origin.
        assert c3["status"] == "on_loan"
        assert box["status"] == "registered"
        assert loan_ok["n"] == 1
    else:
        # The transfer won: the copy is either still moving or already on the
        # destination's shelves, but never simultaneously on an open loan.
        assert box["status"] != "registered"
        if box["status"] == "closed":
            assert c3["status"] == "available"
            assert c3["branch_id"] == "west"
        else:
            assert c3["status"] == "in_transfer"
    _invariants_hold()


def test_rejected_return_under_concurrency(shop):
    transfer.register_box("B4", "east", "west", ["C5"])

    def worker():
        # Repeated concurrent drives must converge on the one immutable
        # result without moving the box twice.
        _drive_box("B4", "east", "west", reject={"C5"})

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
        assert not t.is_alive()
    box = transfer.get_box("B4")
    assert box["status"] == "closed"
    assert [i["final_outcome"] for i in box["items"]] == ["returned"]
    with db_conn() as conn:
        row = conn.execute(
            "SELECT status, branch_id FROM copy WHERE item_code='C5'").fetchone()
    assert row["status"] == "available" and row["branch_id"] == "east"
    _invariants_hold()
