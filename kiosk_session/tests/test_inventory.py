"""Branch inventory: open / scan / close / dispose / recovery.

The feature runs while normal loans and returns keep working, so these tests
interleave inventory with the existing reservation/loan surface and assert:

* the object set is frozen at opening and scans only count valid copies;
* the closing report is fixed (circulated / seen / shortage) and immutable;
* disposition only marks shortages that are still in the same in-stock period,
  skips the rest with reasons, and is idempotent;
* recovery must cite the disposition of the current missing round;
* missing copies immediately leave lendable stock and cannot be lent or
  picked up, while confirmed holds keep their branch/deadline;
* concurrent scans, loans, closes, dispositions and reservations serialise
  through the write lock without double-occupying a copy.
"""
import itertools
import threading
import uuid

from app.database import db_conn
from tests.test_reservations import confirm, reserve, view

# The session-scoped test database is shared by every test, so identifiers
# must be globally unique.  The shared ``uid`` helper only uses 10 hex chars,
# which collides often enough across hundreds of entities; combine a process
# counter with a full UUID to make collisions impossible in practice.
_seq = itertools.count()


def _uid(prefix):
    return f"{prefix}-{next(_seq)}-{uuid.uuid4().hex}"


def make_branch(client, name="Branch"):
    bid = _uid("br")
    r = client.post("/api/admin/branches",
                    json={"branch_id": bid, "name": name})
    assert r.status_code == 201, r.text
    return bid


def __title_with_copies(client, title="A Book"):
    tid = _uid("title")
    r = client.post("/api/admin/titles",
                    json={"title_id": tid, "title": title})
    assert r.status_code == 201, r.text
    return tid


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _copy_status(item_code):
    with db_conn() as conn:
        return conn.execute("SELECT status FROM copy WHERE item_code=?",
                            (item_code,)).fetchone()["status"]


def _add_copy(client, tid, branch, prefix="copy"):
    code = _uid(prefix)
    r = client.post("/api/admin/copies", json={
        "item_code": code, "title_id": tid, "branch_id": branch})
    assert r.status_code == 201, r.text
    return code


def _title_with_copies(client, branches):
    """Register a title with one uniquely coded copy per listed branch."""
    tid = __title_with_copies(client)
    codes = []
    for branch in branches:
        codes.append(_add_copy(client, tid, branch))
    return tid, codes


def _stock(client, tid, branch, n=3):
    codes = []
    for _ in range(n):
        codes.append(_add_copy(client, tid, branch))
    return codes


def open_sheet(client, branch):
    r = client.post("/api/admin/inventories", json={"branch_id": branch})
    assert r.status_code == 201, r.text
    return r.json()


def scan(client, inventory_id, code):
    return client.post(f"/api/admin/inventories/{inventory_id}/scans",
                       json={"item_code": code})


def close(client, inventory_id):
    return client.post(f"/api/admin/inventories/{inventory_id}/close")


def dispose(client, inventory_id):
    return client.post(f"/api/admin/inventories/{inventory_id}/dispose")


def recover(client, code, branch, disposition_id):
    return client.post("/api/admin/recoveries", json={
        "item_code": code, "branch_id": branch,
        "disposition_id": disposition_id})


def _line(sheet, code):
    return next(ln for ln in sheet["lines"] if ln["item_code"] == code)


def _result_map(sheet):
    return {ln["item_code"]: ln["result"] for ln in sheet["lines"]}


def _staff_loan(client, res, code):
    """Lend a copy through the staff back-office desk against a hold."""
    r = client.post("/api/admin/loans", json={
        "reservation_id": res["reservation_id"], "item_code": code})
    assert r.status_code == 201, r.text
    return r


def _reserve_confirm_loan(client, tid, branch, code):
    """Full lend cycle for a copy that needs to leave the shelves."""
    res = reserve(client, tid, [branch])
    assert confirm(client, res).status_code == 200
    _staff_loan(client, res, code)
    return res


def _bind_kiosk(client, branch, medium="screen_large"):
    """Bind a kiosk medium to a branch (idempotent within a test)."""
    r = client.post(f"/api/admin/media/{medium}/branch",
                    json={"medium_id": medium, "branch_id": branch})
    assert r.status_code == 200, r.text


def _new_kiosk(client, branch):
    """Register and bind a kiosk medium unique to this test/branch.

    The seeded ``screen_large`` is shared across the whole session-scoped
    database, so rebinding it leaks one test's branch into the next; a fresh
    medium per pickup test keeps branch checks hermetic.
    """
    medium = _uid("kiosk")
    r = client.post("/api/admin/media", json={
        "medium_id": medium, "kind": "large_screen",
        "private_capable": False})
    assert r.status_code == 201, r.text
    _bind_kiosk(client, branch, medium)
    return medium


def _checkout_via_pickup(client, res, code, branch):
    """Drive a kiosk session to its terminal step and pick the copy up.

    A freshly bound kiosk at the branch is used so the pickup branch check is
    hermetic against other tests.
    """
    medium = _new_kiosk(client, branch)
    s = client.post("/api/sessions",
                    json={"flow_id": "lib_demo", "medium_id": medium}).json()
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    occ = 1
    for value in ("account", "fine", "yes"):
        r = client.post(f"/api/sessions/{sid}/answers",
                        headers={"X-Medium-Id": medium,
                                 "X-Session-Token": st, "X-Input-Token": it},
                        json={"occ": occ, "value": value})
        assert r.status_code == 201, r.text
        body = r.json()
        it, occ = body["input_token"], body["current_occ"]
    r = client.post(f"/api/sessions/{sid}/end",
                    headers={"X-Medium-Id": medium,
                             "X-Session-Token": st, "X-Input-Token": it},
                    json={"occ": occ, "pickup": {
                        "reservation_id": res["reservation_id"],
                        "reservation_token": res["reservation_token"],
                        "item_code": code}})
    assert r.status_code == 200, r.text
    return r


# --------------------------------------------------------------------------- #
# open / object set freezing
# --------------------------------------------------------------------------- #


def test_open_freezes_available_copies_only(client):
    branch = make_branch(client)
    tid, (code_a,) = _title_with_copies(client, [branch])
    code_b = _add_copy(client, tid, branch)
    # A copy lent out before opening is not on the shelves.
    res = _reserve_confirm_loan(client, tid, branch, code_b)
    sheet = open_sheet(client, branch)
    assert sheet["status"] == "open"
    assert sheet["counts"]["total"] == 1
    assert [ln["item_code"] for ln in sheet["lines"]] == [code_a]
    # A copy returned (entering stock) after opening is never added.
    r = client.post("/api/admin/returns",
                    json={"item_code": code_b, "return_branch": branch})
    assert r.status_code == 201
    again = client.get(f"/api/admin/inventories/{sheet['inventory_id']}").json()
    assert again["counts"]["total"] == 1
    assert code_b not in {ln["item_code"] for ln in again["lines"]}


def test_second_open_same_branch_rejected_until_closed(client):
    branch = make_branch(client)
    _title_with_copies(client, [branch])
    first = open_sheet(client, branch)
    r = client.post("/api/admin/inventories", json={"branch_id": branch})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "INVENTORY_ALREADY_OPEN"
    # Closing frees the branch for a new sheet, even before disposition.
    assert close(client, first["inventory_id"]).status_code == 200
    second = open_sheet(client, branch)
    assert second["inventory_id"] != first["inventory_id"]


def test_open_unknown_branch_404(client):
    r = client.post("/api/admin/inventories", json={"branch_id": "nope"})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "BRANCH_NOT_FOUND"


# --------------------------------------------------------------------------- #
# scans
# --------------------------------------------------------------------------- #


def test_valid_scan_counts_once_and_duplicate_is_flagged(client):
    branch = make_branch(client)
    tid, codes = _title_with_copies(client, [branch])
    codes += _stock(client, tid, branch, n=2)
    sheet = open_sheet(client, branch)
    code = codes[0]
    r1 = scan(client, sheet["inventory_id"], code)
    assert r1.status_code == 201, r1.text
    assert r1.json()["scan"]["duplicate"] is False
    assert r1.json()["counts"]["scanned"] == 1
    r2 = scan(client, sheet["inventory_id"], code)
    assert r2.status_code == 200, r2.text
    assert r2.json()["scan"]["duplicate"] is True
    assert r2.json()["counts"]["scanned"] == 1
    detail = client.get(
        f"/api/admin/inventories/{sheet['inventory_id']}").json()
    line = _line(detail, code)
    assert line["scanned"] is True and line["scanned_at"]


def test_scan_unknown_and_non_object_codes_rejected(client):
    branch = make_branch(client)
    tid, (code,) = _title_with_copies(client, [branch])
    sheet = open_sheet(client, branch)
    r = scan(client, sheet["inventory_id"], "no-such-barcode")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "COPY_NOT_FOUND"
    # A copy that entered stock after opening exists but is not an object.
    late = _add_copy(client, tid, branch)
    r = scan(client, sheet["inventory_id"], late)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "NOT_INVENTORY_OBJECT"


def test_scan_after_loan_is_invalid_even_if_returned_before_close(client):
    branch = make_branch(client)
    tid, (code,) = _title_with_copies(client, [branch])
    reserve_code = _add_copy(client, tid, branch)  # spare copy for the hold
    res = reserve(client, tid, [branch])
    assert confirm(client, res).status_code == 200
    sheet = open_sheet(client, branch)
    # The object copy leaves the shelves (checkout) after opening.
    _checkout_via_pickup(client, res, code, branch)
    r = scan(client, sheet["inventory_id"], code)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "COPY_CIRCULATED"
    # Even after it returns to the same branch, the scan stays invalid.
    client.post("/api/admin/returns",
                json={"item_code": code, "return_branch": branch})
    r = scan(client, sheet["inventory_id"], code)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "COPY_CIRCULATED"


def test_scan_accepted_then_loan_makes_it_circulated(client):
    branch = make_branch(client)
    tid, (code,) = _title_with_copies(client, [branch])
    spare = _add_copy(client, tid, branch)
    sheet = open_sheet(client, branch)
    assert scan(client, sheet["inventory_id"], code).status_code == 201
    res = _reserve_confirm_loan(client, tid, branch, code)
    # Re-scanning an already counted copy: it circulated, so invalid now.
    r = scan(client, sheet["inventory_id"], code)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "COPY_CIRCULATED"
    # The earlier valid scan remains recorded (it is not undone).
    detail = client.get(
        f"/api/admin/inventories/{sheet['inventory_id']}").json()
    assert _line(detail, code)["scanned"] is True


def test_scan_rejected_after_close(client):
    branch = make_branch(client)
    tid, (code,) = _title_with_copies(client, [branch])
    sheet = open_sheet(client, branch)
    assert close(client, sheet["inventory_id"]).status_code == 200
    r = scan(client, sheet["inventory_id"], code)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "INVENTORY_NOT_OPEN"


def test_scan_unknown_sheet_404(client):
    r = client.post("/api/admin/inventories/nope/scans",
                    json={"item_code": "x"})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "INVENTORY_NOT_FOUND"


# --------------------------------------------------------------------------- #
# closing report
# --------------------------------------------------------------------------- #


def test_close_classifies_seen_shortage_circulated(client):
    branch = make_branch(client)
    tid, _ = _title_with_copies(client, [branch])
    # Build three copies explicitly for a readable mapping.
    seen_code = _add_copy(client, tid, branch)
    shortage_code = _add_copy(client, tid, branch)
    circulated_code = _add_copy(client, tid, branch)
    spare = _add_copy(client, tid, branch)
    sheet = open_sheet(client, branch)
    assert scan(client, sheet["inventory_id"], seen_code).status_code == 201
    res = _reserve_confirm_loan(client, tid, branch, circulated_code)
    report = close(client, sheet["inventory_id"]).json()
    assert report["status"] == "closed"
    results = _result_map(report)
    assert results[seen_code] == "seen"
    assert results[shortage_code] == "shortage"
    assert results[circulated_code] == "circulated"
    assert report["counts"] == {"total": 5, "scanned": 1, "seen": 1,
                                "shortage": 3, "circulated": 1}


def test_circulated_copy_returned_before_close_still_circulated(client):
    branch = make_branch(client)
    tid, (code,) = _title_with_copies(client, [branch])
    spare = _add_copy(client, tid, branch)
    sheet = open_sheet(client, branch)
    res = _reserve_confirm_loan(client, tid, branch, code)
    client.post("/api/admin/returns",
                json={"item_code": code, "return_branch": branch})
    report = close(client, sheet["inventory_id"]).json()
    assert _result_map(report)[code] == "circulated"


def test_closed_report_immutable_against_later_loans(client):
    branch = make_branch(client)
    tid, (shortage_code,) = _title_with_copies(client, [branch])
    spare = _add_copy(client, tid, branch)
    sheet = open_sheet(client, branch)
    report = close(client, sheet["inventory_id"]).json()
    assert _result_map(report)[shortage_code] == "shortage"
    # The shortage copy is lent and returned after the report is fixed.
    res = _reserve_confirm_loan(client, tid, branch, shortage_code)
    client.post("/api/admin/returns",
                json={"item_code": shortage_code, "return_branch": branch})
    again = close(client, sheet["inventory_id"]).json()
    assert _result_map(again)[shortage_code] == "shortage"
    # No new scan can sneak in after closing.
    r = scan(client, sheet["inventory_id"], shortage_code)
    assert r.status_code == 409


def test_repeated_close_returns_first_report(client):
    branch = make_branch(client)
    tid, (code,) = _title_with_copies(client, [branch])
    sheet = open_sheet(client, branch)
    first = close(client, sheet["inventory_id"]).json()
    second = close(client, sheet["inventory_id"]).json()
    assert first["report"] == second["report"]
    assert first["closed_at"] == second["closed_at"]


# --------------------------------------------------------------------------- #
# disposition
# --------------------------------------------------------------------------- #


def test_dispose_marks_shortage_missing_and_skips_circulated_copies(client):
    branch = make_branch(client)
    tid, (shortage_code,) = _title_with_copies(client, [branch])
    circulated = _add_copy(client, tid, branch)
    sheet = open_sheet(client, branch)
    res = _reserve_confirm_loan(client, tid, branch, circulated)
    close(client, sheet["inventory_id"])
    receipt = dispose(client, sheet["inventory_id"]).json()
    assert receipt["status"] == "disposed"
    assert [m["item_code"] for m in receipt["marked_missing"]] == [shortage_code]
    assert _copy_status(shortage_code) == "missing"
    # The circulated copy was never a shortage: nothing skipped, stays on loan.
    assert receipt["skipped"] == []
    assert _copy_status(circulated) == "on_loan"
    disposition_id = receipt["marked_missing"][0]["disposition_id"]
    with db_conn() as conn:
        assert conn.execute(
            "SELECT current_disposition_id FROM copy WHERE item_code=?",
            (shortage_code,)).fetchone()["current_disposition_id"] == disposition_id
        event = conn.execute(
            "SELECT kind, reason FROM stock_event WHERE item_code=? "
            "ORDER BY event_id DESC LIMIT 1",
            (shortage_code,)).fetchone()
        assert event["kind"] == "left" and event["reason"] == "marked_missing"


def test_dispose_skips_shortage_that_circulated_after_close(client):
    branch = make_branch(client)
    tid, (shortage_code,) = _title_with_copies(client, [branch])
    sheet = open_sheet(client, branch)
    close(client, sheet["inventory_id"])
    # Before staff confirm, the "shortage" copy is lent and returned.
    res = _reserve_confirm_loan(client, tid, branch, shortage_code)
    client.post("/api/admin/returns",
                json={"item_code": shortage_code, "return_branch": branch})
    receipt = dispose(client, sheet["inventory_id"]).json()
    assert receipt["marked_missing"] == []
    assert len(receipt["skipped"]) == 1
    skip = receipt["skipped"][0]
    assert skip["item_code"] == shortage_code
    assert skip["reason"] == "left_borrowable_stock_since_opening"
    assert _copy_status(shortage_code) == "available"


def test_dispose_skips_copy_marked_missing_by_another_sheet(client):
    branch = make_branch(client)
    tid, (code,) = _title_with_copies(client, [branch])
    # First sheet: shortage becomes missing and stays unconfirmed-again.
    s1 = open_sheet(client, branch)
    close(client, s1["inventory_id"])
    dispose(client, s1["inventory_id"])
    assert _copy_status(code) == "missing"
    # A later sheet at the same branch freezes the currently available set;
    # the missing copy is not in it, so simulate the skip path via a copy that
    # another sheet marks missing between this close and dispose.
    other = _add_copy(client, tid, branch)
    s2 = open_sheet(client, branch)
    close(client, s2["inventory_id"])
    # A parallel older closed sheet also lists ``other`` as shortage and wins
    # the disposition first.
    s3 = open_sheet(client, branch)
    close(client, s3["inventory_id"])
    receipt_first = dispose(client, s3["inventory_id"]).json()
    assert [m["item_code"] for m in receipt_first["marked_missing"]] == [other]
    receipt = dispose(client, s2["inventory_id"]).json()
    assert receipt["marked_missing"] == []
    assert receipt["skipped"][0]["reason"] == (
        "already_marked_missing_by_another_inventory")


def test_dispose_idempotent_and_allowed_after_later_sheets(client):
    branch = make_branch(client)
    tid, (code,) = _title_with_copies(client, [branch])
    s1 = open_sheet(client, branch)
    close(client, s1["inventory_id"])
    # A second sheet may open and even close before the first is confirmed.
    s2 = open_sheet(client, branch)
    close(client, s2["inventory_id"])
    first = dispose(client, s1["inventory_id"]).json()
    second = dispose(client, s1["inventory_id"]).json()
    assert first == second
    # Only one disposition row exists for the copy.
    with db_conn() as conn:
        n = conn.execute(
            "SELECT COUNT(*) c FROM disposition WHERE item_code=? "
            "AND kind='marked_missing'", (code,)).fetchone()["c"]
        assert n == 1


def test_dispose_requires_closed_sheet(client):
    branch = make_branch(client)
    _title_with_copies(client, [branch])
    sheet = open_sheet(client, branch)
    r = dispose(client, sheet["inventory_id"])
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "INVENTORY_NOT_CLOSED"


# --------------------------------------------------------------------------- #
# recovery
# --------------------------------------------------------------------------- #


def _missing_copy(client, branch):
    tid, (code,) = _title_with_copies(client, [branch])
    sheet = open_sheet(client, branch)
    close(client, sheet["inventory_id"])
    receipt = dispose(client, sheet["inventory_id"]).json()
    disposition_id = next(
        m["disposition_id"] for m in receipt["marked_missing"]
        if m["item_code"] == code)
    return tid, code, disposition_id


def test_recovery_restores_copy_and_reallocates(client):
    branch = make_branch(client)
    tid, code, disposition_id = _missing_copy(client, branch)
    r = recover(client, code, branch, disposition_id)
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "available"
    assert _copy_status(code) == "available"
    with db_conn() as conn:
        assert conn.execute(
            "SELECT current_disposition_id FROM copy WHERE item_code=?",
            (code,)).fetchone()["current_disposition_id"] is None
        kinds = [r["kind"] for r in conn.execute(
            "SELECT kind FROM stock_event WHERE item_code=? ORDER BY event_id",
            (code,))]
        assert kinds[-2:] == ["left", "entered"]


def test_recovery_requires_home_branch(client):
    branch = make_branch(client)
    west = make_branch(client, "West")
    _, code, disposition_id = _missing_copy(client, branch)
    r = recover(client, code, west, disposition_id)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "WRONG_BRANCH"


def test_old_disposition_cannot_clear_new_missing_round(client):
    branch = make_branch(client)
    tid, code, first_disposition = _missing_copy(client, branch)
    # First round recovered.
    assert recover(client, code, branch, first_disposition).status_code == 201
    # Second round: a new sheet marks the same copy missing again.
    s2 = open_sheet(client, branch)
    close(client, s2["inventory_id"])
    receipt2 = dispose(client, s2["inventory_id"]).json()
    second_disposition = receipt2["marked_missing"][0]["disposition_id"]
    assert second_disposition != first_disposition
    # The old disposition cannot clear the current missing round.
    r = recover(client, code, branch, first_disposition)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "DISPOSITION_SUPERSEDED"
    assert _copy_status(code) == "missing"
    # Citing the current disposition works.
    assert recover(client, code, branch, second_disposition).status_code == 201
    assert _copy_status(code) == "available"


def test_recovery_rejects_wrong_or_unknown_disposition(client):
    branch = make_branch(client)
    _, code, disposition_id = _missing_copy(client, branch)
    r = recover(client, code, branch, "does-not-exist-123")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "DISPOSITION_NOT_FOUND"
    # A recovered-copy disposition kind cannot be cited.
    recover(client, code, branch, disposition_id)
    recovery_row = None
    with db_conn() as conn:
        recovery_row = conn.execute(
            "SELECT disposition_id FROM disposition WHERE item_code=? "
            "AND kind='recovered'", (code,)).fetchone()["disposition_id"]
    r = client.post("/api/admin/recoveries", json={
        "item_code": code, "branch_id": branch,
        "disposition_id": recovery_row})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "DISPOSITION_WRONG_KIND"


def test_recovery_on_available_copy_rejected(client):
    branch = make_branch(client)
    tid, (code,) = _title_with_copies(client, [branch])
    # Build a disposition for another copy, then try citing it on an
    # available copy.
    _, other, other_disp = _missing_copy(client, branch)
    r = recover(client, code, branch, other_disp)
    assert r.status_code == 409
    assert r.json()["error"]["code"] in {"COPY_NOT_MISSING",
                                         "DISPOSITION_WRONG_COPY"}


# --------------------------------------------------------------------------- #
# missing copies vs. lending / reservations
# --------------------------------------------------------------------------- #


def test_missing_copy_cannot_be_lent_or_picked_up(client):
    branch = make_branch(client)
    tid, code, _ = _missing_copy(client, branch)
    res = reserve(client, tid, [branch])
    # No stock left: no offer can be made for this title at the branch.
    assert view(client, res)["proposal"] is None
    # Staff desk loan refuses: the reservation has no live confirmation.
    r = client.post("/api/admin/loans", json={
        "reservation_id": res["reservation_id"], "item_code": code})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "RESERVATION_NOT_CONFIRMED"
    # A return cannot resurrect it either; only a recovery can.
    r = client.post("/api/admin/returns",
                    json={"item_code": code, "return_branch": branch})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "COPY_MISSING"


def test_confirmed_hold_kept_when_other_copies_go_missing(client):
    branch = make_branch(client)
    tid, (held_code,) = _title_with_copies(client, [branch])
    extra = _add_copy(client, tid, branch)
    # Reader confirms while two copies are on the shelf.
    res = reserve(client, tid, [branch])
    assert confirm(client, res).status_code == 200
    hold = view(client, res)
    assert hold["status"] == "confirmed"
    # Inventory scans the held copy (it stays on the shelf); the other copy
    # is not found and becomes the only shortage.
    sheet = open_sheet(client, branch)
    assert scan(client, sheet["inventory_id"], held_code).status_code == 201
    close(client, sheet["inventory_id"])
    report = client.get(
        f"/api/admin/inventories/{sheet['inventory_id']}").json()
    results = _result_map(report)
    assert results[held_code] == "seen"
    assert results[extra] == "shortage"
    dispose(client, sheet["inventory_id"])
    assert _copy_status(extra) == "missing"
    assert view(client, res)["status"] == "confirmed"
    # The remaining physical copy still fulfils the hold.
    _checkout_via_pickup(client, res, held_code, branch)
    assert _copy_status(held_code) == "on_loan"


def test_missing_copies_not_offered_to_waiting_reservations(client):
    branch = make_branch(client)
    tid, (code,) = _title_with_copies(client, [branch])
    # Two waiting reservations, one physical copy.
    first = reserve(client, tid, [branch])
    second = reserve(client, tid, [branch])
    assert view(client, first)["proposal"]["branch_id"] == branch
    assert view(client, second)["proposal"] is None
    # The only copy goes missing through an inventory round at this branch.
    sheet = open_sheet(client, branch)
    close(client, sheet["inventory_id"])
    receipt = dispose(client, sheet["inventory_id"]).json()
    disp = next(m["disposition_id"] for m in receipt["marked_missing"]
                if m["item_code"] == code)
    assert _copy_status(code) == "missing"
    first_view = view(client, first)
    assert first_view["proposal"] is None or (
        first_view["proposal"]["status"] == "cancelled")
    assert view(client, second)["proposal"] is None
    # Recovery makes the copy proposable again under the existing rules:
    # the earliest waiting reservation receives a fresh pending offer.
    assert recover(client, code, branch, disp).status_code == 201
    refreshed = view(client, first)
    assert refreshed["proposal"] is not None
    assert refreshed["proposal"]["status"] == "pending"
    assert refreshed["proposal"]["branch_id"] == branch
    assert view(client, second)["proposal"] is None


def test_hold_cannot_pick_up_a_copy_that_went_missing_after_confirmation(client):
    branch = make_branch(client)
    tid, (code,) = _title_with_copies(client, [branch])
    res = reserve(client, tid, [branch])
    assert confirm(client, res).status_code == 200
    # The confirmed copy is then marked missing by an inventory round.  The
    # reservation keeps its confirmation, but the physical copy leaves stock.
    sheet = open_sheet(client, branch)
    close(client, sheet["inventory_id"])
    receipt = dispose(client, sheet["inventory_id"]).json()
    assert any(m["item_code"] == code for m in receipt["marked_missing"])
    assert _copy_status(code) == "missing"
    medium = _new_kiosk(client, branch)
    s = client.post("/api/sessions",
                    json={"flow_id": "lib_demo", "medium_id": medium}).json()
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    occ = 1
    for value in ("account", "fine", "yes"):
        r = client.post(f"/api/sessions/{sid}/answers",
                        headers={"X-Medium-Id": medium,
                                 "X-Session-Token": st, "X-Input-Token": it},
                        json={"occ": occ, "value": value})
        it, occ = r.json()["input_token"], r.json()["current_occ"]
    r = client.post(f"/api/sessions/{sid}/end",
                    headers={"X-Medium-Id": medium,
                             "X-Session-Token": st, "X-Input-Token": it},
                    json={"occ": occ, "pickup": {
                        "reservation_id": res["reservation_id"],
                        "reservation_token": res["reservation_token"],
                        "item_code": code}})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "COPY_MISSING"
    # The session stays active and no loan exists.
    with db_conn() as conn:
        assert conn.execute(
            "SELECT COUNT(*) c FROM loan WHERE item_code=?",
            (code,)).fetchone()["c"] == 0


# --------------------------------------------------------------------------- #
# concurrency
# --------------------------------------------------------------------------- #


def test_concurrent_scans_count_only_once(client):
    branch = make_branch(client)
    tid, (code,) = _title_with_copies(client, [branch])
    sheet = open_sheet(client, branch)
    results = []
    barrier = threading.Barrier(4)

    def worker():
        barrier.wait()
        results.append(scan(client, sheet["inventory_id"], code).status_code)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Exactly one first-time 201; the rest are duplicate 200 acknowledgements.
    assert sorted(results) == sorted([201, 200, 200, 200])
    detail = client.get(
        f"/api/admin/inventories/{sheet['inventory_id']}").json()
    assert detail["counts"]["scanned"] == 1
    with db_conn() as conn:
        n = conn.execute(
            "SELECT COUNT(*) c FROM inventory_line WHERE inventory_id=? "
            "AND item_code=? AND scanned=1",
            (sheet["inventory_id"], code)).fetchone()["c"]
        assert n == 1


def test_concurrent_open_only_one_sheet(client):
    branch = make_branch(client)
    _title_with_copies(client, [branch])
    results = []
    barrier = threading.Barrier(3)

    def worker():
        barrier.wait()
        r = client.post("/api/admin/inventories", json={"branch_id": branch})
        results.append(r.status_code)

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results).count(201) == 1
    assert sorted(results).count(409) == 2
    with db_conn() as conn:
        n = conn.execute(
            "SELECT COUNT(*) c FROM inventory_sheet WHERE branch_id=? "
            "AND status='open'", (branch,)).fetchone()["c"]
        assert n == 1


def test_concurrent_loan_and_missing_marking_never_both_occupy_copy(client):
    branch = make_branch(client)
    tid, (code,) = _title_with_copies(client, [branch])
    res = reserve(client, tid, [branch])
    assert confirm(client, res).status_code == 200
    sheet = open_sheet(client, branch)
    close(client, sheet["inventory_id"])
    outcomes = []
    barrier = threading.Barrier(2)

    def mark_missing():
        barrier.wait()
        try:
            r = dispose(client, sheet["inventory_id"])
            outcomes.append(("dispose", r.status_code))
        except Exception as exc:  # pragma: no cover - surface failures
            outcomes.append(("dispose", repr(exc)))

    def lend():
        barrier.wait()
        r = client.post("/api/admin/loans", json={
            "reservation_id": res["reservation_id"], "item_code": code})
        outcomes.append(("loan", r.status_code))

    t1 = threading.Thread(target=mark_missing)
    t2 = threading.Thread(target=lend)
    t1.start(); t2.start(); t1.join(); t2.join()
    statuses = {name: code_ for name, code_ in outcomes}
    assert set(statuses) == {"dispose", "loan"}
    # Exactly one side wins; the copy is either missing or on loan, never both.
    final = _copy_status(code)
    with db_conn() as conn:
        open_loans = conn.execute(
            "SELECT COUNT(*) c FROM loan WHERE item_code=? AND returned_at IS NULL",
            (code,)).fetchone()["c"]
    if final == "missing":
        assert statuses["dispose"] == 200
        assert statuses["loan"] == 409
        assert open_loans == 0
    else:
        assert final == "on_loan"
        assert statuses["loan"] == 201
        assert statuses["dispose"] == 200
        # The loan winner means the disposition skipped the copy.
        receipt = client.post(
            f"/api/admin/inventories/{sheet['inventory_id']}/dispose").json()
        assert receipt["marked_missing"] == []
        assert open_loans == 1


def test_concurrent_scan_and_loan_resolve_by_effective_order(client):
    branch = make_branch(client)
    tid, (code,) = _title_with_copies(client, [branch])
    res = reserve(client, tid, [branch])
    assert confirm(client, res).status_code == 200
    sheet = open_sheet(client, branch)
    outcomes = []
    barrier = threading.Barrier(2)

    def do_scan():
        barrier.wait()
        r = scan(client, sheet["inventory_id"], code)
        outcomes.append(("scan", r.status_code))

    def do_loan():
        barrier.wait()
        r = client.post("/api/admin/loans", json={
            "reservation_id": res["reservation_id"], "item_code": code})
        outcomes.append(("loan", r.status_code))

    t1 = threading.Thread(target=do_scan)
    t2 = threading.Thread(target=do_loan)
    t1.start(); t2.start(); t1.join(); t2.join()
    statuses = dict(outcomes)
    if statuses["scan"] == 201:
        # Scan won first: the loan still succeeds afterwards, and closing
        # classifies the lent, previously scanned copy as circulated.
        assert statuses["loan"] == 201
        report = close(client, sheet["inventory_id"]).json()
        assert _result_map(report)[code] == "circulated"
    else:
        # Loan won first: the scan is rejected as circulated.
        assert statuses["scan"] == 409
        assert statuses["loan"] == 201
        report = close(client, sheet["inventory_id"]).json()
        assert _result_map(report)[code] == "circulated"


def test_concurrent_dispositions_process_once(client):
    branch = make_branch(client)
    tid = _uid("title")
    client.post("/api/admin/titles", json={"title_id": tid, "title": "T"})
    code = _add_copy(client, tid, branch)
    sheet = open_sheet(client, branch)
    close(client, sheet["inventory_id"])
    results = []
    barrier = threading.Barrier(3)

    def worker():
        barrier.wait()
        results.append(dispose(client, sheet["inventory_id"]).status_code)

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [200, 200, 200]
    with db_conn() as conn:
        n = conn.execute(
            "SELECT COUNT(*) c FROM disposition WHERE item_code=? "
            "AND kind='marked_missing'", (code,)).fetchone()["c"]
        assert n == 1
    assert _copy_status(code) == "missing"


# --------------------------------------------------------------------------- #
# cross-branch independence and listing / reads
# --------------------------------------------------------------------------- #


def test_inventories_at_different_branches_are_independent(client):
    east = make_branch(client, "East")
    west = make_branch(client, "West")
    tid, (east_code,) = _title_with_copies(client, [east])
    west_code = _add_copy(client, tid, west)
    e_sheet = open_sheet(client, east)
    # West can run its own sheet concurrently.
    w_sheet = open_sheet(client, west)
    assert scan(client, w_sheet["inventory_id"], west_code).status_code == 201
    r = scan(client, e_sheet["inventory_id"], west_code)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "NOT_INVENTORY_OBJECT"
    listing = client.get(
        f"/api/admin/inventories?branch_id={west}").json()["inventories"]
    assert [s["inventory_id"] for s in listing] == [w_sheet["inventory_id"]]
    all_sheets = client.get("/api/admin/inventories").json()["inventories"]
    assert {s["inventory_id"] for s in all_sheets} >= {
        e_sheet["inventory_id"], w_sheet["inventory_id"]}


def test_disposition_lookup_endpoint(client):
    branch = make_branch(client)
    _, _, disposition_id = _missing_copy(client, branch)
    r = client.get(f"/api/admin/dispositions/{disposition_id}")
    assert r.status_code == 200
    body = r.json()
    assert body["disposition_id"] == disposition_id
    assert body["kind"] == "marked_missing"
    assert client.get("/api/admin/dispositions/nope-12345").status_code == 404
