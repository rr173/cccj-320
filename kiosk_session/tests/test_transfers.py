"""Inter-branch transfers: sealed boxes, relay legs and rejected returns.

Covers the full staff workflow end to end and every rule that must not move
a physical copy:

* registration records the manifest/route without touching stock;
* the first dispatch is all-or-nothing: copies must still be available and
  the remaining stock must still cover live confirmed holds;
* each leg has its own receipt and only the named receiving branch signs for
  the sealed whole box; a relay branch never opens a box;
* the destination opens a box exactly once with every copy decided;
* rejected copies travel back on a return leg and re-enter origin stock only
  after the origin checks them in against the return receipt;
* wrong box / wrong branch / wrong segment / mismatched lists are rejected;
* a copy can never be in two dispatched transfers, nor lent while in one;
* late or repeated requests re-read the original result and never move stock;
* reservations, loans/returns and inventory keep working in parallel.
"""
import itertools
import uuid

from app.database import db_conn

_seq = itertools.count()


def _uid(prefix):
    return f"{prefix}-{next(_seq)}-{uuid.uuid4().hex}"


# --------------------------------------------------------------------------- #
# setup / helper layer
# --------------------------------------------------------------------------- #


def branch(client, name="Branch"):
    bid = _uid("br")
    r = client.post("/api/admin/branches",
                    json={"branch_id": bid, "name": name})
    assert r.status_code == 201, r.text
    return bid


def title(client, name="Title"):
    tid = _uid("title")
    r = client.post("/api/admin/titles",
                    json={"title_id": tid, "title": name})
    assert r.status_code == 201, r.text
    return tid


def copy(client, tid, br, prefix="copy"):
    code = _uid(prefix)
    r = client.post("/api/admin/copies", json={
        "item_code": code, "title_id": tid, "branch_id": br})
    assert r.status_code == 201, r.text
    return code


def stock(client, tid, br, n):
    return [copy(client, tid, br) for _ in range(n)]


def reserve(client, tid, prefs):
    r = client.post("/api/reservations",
                    json={"title_id": tid, "preferred_branches": prefs})
    assert r.status_code == 201, r.text
    return r.json()


def confirm(client, res):
    return client.post(
        f"/api/reservations/{res['reservation_id']}/confirm",
        headers={"X-Reservation-Token": res["reservation_token"]},
        json={"reservation_token": res["reservation_token"]})


def register_box(client, origin, dest, codes, transit=None,
                 box_code=None):
    box_code = box_code or _uid("box")
    body = {"box_code": box_code, "origin_branch": origin,
            "destination_branch": dest, "item_codes": codes}
    if transit is not None:
        body["transit_branch"] = transit
    r = client.post("/api/admin/transfers", json=body)
    return r


def get_box(client, box_code):
    return client.get(f"/api/admin/transfers/{box_code}")


def list_boxes(client, **params):
    return client.get("/api/admin/transfers", params=params)


def dispatch(client, box_code, from_br, to_br):
    return client.post(f"/api/admin/transfers/{box_code}/dispatch",
                       json={"from_branch": from_br, "to_branch": to_br})


def sign(client, receipt_id, signing_br):
    return client.post(
        f"/api/admin/transfers/receipts/{receipt_id}/sign",
        json={"signing_branch": signing_br})


def open_box(client, box_code, br, decisions):
    return client.post(f"/api/admin/transfers/{box_code}/unboxing",
                       json={"branch_id": br, "decisions": decisions})


def confirm_return(client, box_code, br, codes):
    return client.post(
        f"/api/admin/transfers/{box_code}/return-confirm",
        json={"branch_id": br, "item_codes": codes})


def open_receipt_id(box):
    return next(r["receipt_id"] for r in box["receipts"]
                if r["status"] == "open")


def signed_receipt(box, seq=None):
    receipts = [r for r in box["receipts"] if r["status"] == "signed"]
    if seq is not None:
        return next(r for r in receipts if r["segment_seq"] == seq)
    return receipts[-1]


def copy_row(item_code):
    with db_conn() as conn:
        return dict(conn.execute("SELECT * FROM copy WHERE item_code=?",
                                 (item_code,)).fetchone())


def available_count(tid, br):
    with db_conn() as conn:
        return conn.execute(
            "SELECT COUNT(*) n FROM copy WHERE title_id=? AND branch_id=? "
            "AND status='available'", (tid, br)).fetchone()["n"]


# --------------------------------------------------------------------------- #
# registration
# --------------------------------------------------------------------------- #


def test_registration_does_not_touch_stock(client):
    east, west = branch(client), branch(client)
    tid = title(client)
    codes = stock(client, tid, east, 2)
    r = register_box(client, east, west, codes)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "registered"
    assert body["custodian_branch"] == east
    assert body["next_action"] == {
        "action": "dispatch", "actor_branch": east, "to_branch": west}
    assert body["receipts"] == []
    # Copies remain available and on the origin shelves.
    for code in codes:
        row = copy_row(code)
        assert row["status"] == "available"
        assert row["branch_id"] == east
    assert available_count(tid, east) == 2


def test_registration_rejects_unknown_copy_wrong_branch_duplicate_and_same_branch(client):
    east, west = branch(client), branch(client)
    tid = title(client)
    good = copy(client, tid, east)
    foreign = copy(client, tid, west)

    r = register_box(client, east, west, [_uid("ghost")])
    assert r.status_code == 404 and r.json()["error"]["code"] == "COPY_NOT_FOUND"

    r = register_box(client, east, west, [foreign])
    assert r.status_code == 409 and r.json()["error"]["code"] == "WRONG_BRANCH"

    r = register_box(client, east, west, [good, good])
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "DUPLICATE_ITEM_IN_BOX"

    r = register_box(client, east, east, [good])
    assert r.status_code == 422 and r.json()["error"]["code"] == "SAME_BRANCH"

    # Packing alone does not occupy the copy: the same copy may sit on two
    # registered (undispatched) manifests.  Exclusion is enforced at dispatch.
    first = _uid("boxA")
    second = _uid("boxB")
    assert register_box(client, east, west, [good],
                        box_code=first).status_code == 201
    assert register_box(client, east, west, [good],
                        box_code=second).status_code == 201
    assert dispatch(client, first, east, west).status_code == 201
    r = dispatch(client, second, east, west)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "COPY_ALREADY_IN_TRANSFER"


def test_transit_branch_must_differ_from_both_ends(client):
    east, west = branch(client), branch(client)
    tid = title(client)
    code = copy(client, tid, east)
    r = register_box(client, east, west, [code], transit=east)
    assert r.status_code == 422 and r.json()["error"]["code"] == "SAME_BRANCH"
    r = register_box(client, east, west, [code], transit=west)
    assert r.status_code == 422 and r.json()["error"]["code"] == "SAME_BRANCH"


# --------------------------------------------------------------------------- #
# direct happy path, custody and receipts
# --------------------------------------------------------------------------- #


def test_direct_transfer_full_happy_path(client):
    east, west = branch(client), branch(client)
    tid = title(client)
    c1, c2 = stock(client, tid, east, 2)

    box_code = _uid("box")
    box = register_box(client, east, west, [c1, c2],
                       box_code=box_code).json()

    # First dispatch leaves stock and opens the origin→destination receipt.
    r = dispatch(client, box_code, east, west)
    assert r.status_code == 201, r.text
    box = r.json()
    assert box["status"] == "in_transit"
    # Open receipt: the sender keeps custody until the receiver signs.
    assert box["custodian_branch"] == east
    receipt = open_receipt_id(box)
    for code in (c1, c2):
        assert copy_row(code)["status"] == "in_transfer"
    assert available_count(tid, east) == 0

    # Only the named receiving branch may sign.
    r = sign(client, receipt, east)
    assert r.status_code == 409 and r.json()["error"]["code"] == "WRONG_BRANCH"
    box = sign(client, receipt, west).json()
    assert box["status"] == "at_destination"
    assert box["custodian_branch"] == west
    assert box["next_action"]["action"] == "confirm_unboxing"
    assert signed_receipt(box)["kind"] == "forward"

    # The destination must decide every copy in one confirmation.
    r = open_box(client, box_code, west, [
        {"item_code": c1, "decision": "accepted"},
        {"item_code": c2, "decision": "accepted"}])
    assert r.status_code == 200, r.text
    box = r.json()
    assert box["status"] == "closed"
    assert {x["item_code"] for x in box["accepted"]} == {c1, c2}
    assert box["rejected"] == [] and box["returned"] == []
    for code in (c1, c2):
        row = copy_row(code)
        assert row["status"] == "available" and row["branch_id"] == west
    assert available_count(tid, west) == 2


def test_lookup_by_box_code_reports_custodian_next_action_and_outcomes(client):
    east, west = branch(client), branch(client)
    tid = title(client)
    code = copy(client, tid, east)
    box_code = _uid("box")
    register_box(client, east, west, [code], box_code=box_code)
    view = get_box(client, box_code).json()
    assert view["custodian_branch"] == east
    assert view["next_action"]["to_branch"] == west
    dispatch(client, box_code, east, west)
    view = get_box(client, box_code).json()
    assert view["status"] == "in_transit"
    assert view["next_action"]["action"] == "sign_receipt"


# --------------------------------------------------------------------------- #
# relay (one transit branch)
# --------------------------------------------------------------------------- #


def test_relay_transfer_sealed_handoff_and_destination_unboxing(client):
    east, mid, west = branch(client, "East"), branch(client, "Mid"), \
        branch(client, "West")
    tid = title(client)
    c1, c2 = stock(client, tid, east, 2)
    box_code = _uid("box")
    register_box(client, east, west, [c1, c2], transit=mid,
                 box_code=box_code)

    # Leg 1: origin → relay.
    box = dispatch(client, box_code, east, mid).json()
    assert box["next_action"] == {
        "action": "sign_receipt", "actor_branch": mid,
        "receipt_id": open_receipt_id(box)}
    r1 = open_receipt_id(box)
    box = sign(client, r1, mid).json()
    # Relay holds a sealed box; it must forward, not open.
    assert box["status"] == "in_transit"
    assert box["custodian_branch"] == mid
    assert box["next_action"] == {
        "action": "dispatch", "actor_branch": mid, "to_branch": west}

    # Wrong-segment dispatch is refused.
    r = dispatch(client, box_code, mid, east)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "TRANSFER_WRONG_SEGMENT"
    # Only the custodian relay may dispatch.
    r = dispatch(client, box_code, east, west)
    assert r.status_code == 409 and r.json()["error"]["code"] == "WRONG_BRANCH"

    # Leg 2: relay → destination.
    box = dispatch(client, box_code, mid, west).json()
    assert len(box["receipts"]) == 2
    r2 = open_receipt_id(box)
    box = sign(client, r2, west).json()
    assert box["status"] == "at_destination"
    assert box["custodian_branch"] == west

    # The relay cannot open the box.
    r = open_box(client, box_code, mid, [
        {"item_code": c1, "decision": "accepted"},
        {"item_code": c2, "decision": "accepted"}])
    assert r.status_code == 409 and r.json()["error"]["code"] == "WRONG_BRANCH"

    box = open_box(client, box_code, west, [
        {"item_code": c1, "decision": "accepted"},
        {"item_code": c2, "decision": "accepted"}]).json()
    assert box["status"] == "closed"
    for code in (c1, c2):
        assert copy_row(code)["branch_id"] == west


# --------------------------------------------------------------------------- #
# first-dispatch reservation coverage
# --------------------------------------------------------------------------- #


def test_dispatch_blocked_when_remaining_stock_would_break_confirmed_holds(client):
    east, west = branch(client), branch(client)
    tid = title(client)
    c1, c2 = stock(client, tid, east, 2)
    # One confirmed hold at the origin for the only title.
    res = reserve(client, tid, [east])
    assert confirm(client, res).status_code == 200

    # Moving both copies leaves zero available for one live hold → blocked.
    box_code = _uid("box")
    register_box(client, east, west, [c1, c2], box_code=box_code)
    r = dispatch(client, box_code, east, west)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "HOLDS_NOT_COVERED"
    # Nothing moved.
    assert available_count(tid, east) == 2
    assert get_box(client, box_code).json()["status"] == "registered"

    # Moving just one copy still leaves one available copy covering the hold.
    other_box = _uid("box2")
    register_box(client, east, west, [c1], box_code=other_box)
    r = dispatch(client, other_box, east, west)
    assert r.status_code == 201, r.text
    assert available_count(tid, east) == 1
    # The confirmed reservation keeps its branch and deadline.
    view = client.get(
        f"/api/reservations/{res['reservation_id']}",
        headers={"X-Reservation-Token": res["reservation_token"]}).json()
    assert view["status"] == "confirmed"
    assert view["proposal"]["branch_id"] == east
    assert view["proposal"]["live"] is True


def test_dispatch_requires_all_copies_available_and_no_partial_move(client):
    east, west = branch(client), branch(client)
    tid = title(client)
    c1, c2 = stock(client, tid, east, 2)
    # Lend one copy out so it is no longer available.
    res = reserve(client, tid, [east])
    assert confirm(client, res).status_code == 200
    loan = client.post("/api/admin/loans", json={
        "reservation_id": res["reservation_id"], "item_code": c1})
    assert loan.status_code == 201

    box_code = _uid("box")
    # Registration itself does not check availability; dispatch does.
    register_box(client, east, west, [c1, c2], box_code=box_code)
    r = dispatch(client, box_code, east, west)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "COPY_NOT_AVAILABLE"
    # The other copy must not have moved on its own.
    assert copy_row(c2)["status"] == "available"


def test_coverage_is_per_title_and_ignores_holds_at_other_branches(client):
    east, west = branch(client), branch(client)
    t1, t2 = title(client, "T1"), title(client, "T2")
    a, b = stock(client, t1, east, 2)
    d = copy(client, t2, east)
    # One confirmed hold for t1 at the origin: one copy must stay behind.
    hold = reserve(client, t1, [east])
    assert confirm(client, hold).status_code == 200
    # A hold at a different branch never constrains the origin's stock.
    other = reserve(client, t1, [west])
    # No stock at west → it stays waiting with no live confirmation.
    other_view = client.get(
        f"/api/reservations/{other['reservation_id']}",
        headers={"X-Reservation-Token": other["reservation_token"]}).json()
    assert other_view["status"] == "waiting"

    # Moving both t1 copies would break the origin hold → blocked.
    blocked = _uid("box-block")
    register_box(client, east, west, [a, b], box_code=blocked)
    r = dispatch(client, blocked, east, west)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "HOLDS_NOT_COVERED"

    # One t1 copy (covers the hold) plus the t2 copy can move together.
    ok_box = _uid("box-ok")
    register_box(client, east, west, [a, d], box_code=ok_box)
    r = dispatch(client, ok_box, east, west)
    assert r.status_code == 201, r.text
    assert available_count(t1, east) == 1
    assert copy_row(d)["status"] == "in_transfer"


# --------------------------------------------------------------------------- #
# rejection and the return leg
# --------------------------------------------------------------------------- #


def test_rejected_copies_return_and_re_enter_origin_stock(client):
    east, west = branch(client), branch(client)
    tid = title(client)
    keep, send_back = stock(client, tid, east, 2)
    box_code = _uid("box")
    register_box(client, east, west, [keep, send_back], box_code=box_code)
    box = dispatch(client, box_code, east, west).json()
    box = sign(client, open_receipt_id(box), west).json()

    # One accepted, one rejected in the single opening confirmation.
    box = open_box(client, box_code, west, [
        {"item_code": keep, "decision": "accepted"},
        {"item_code": send_back, "decision": "rejected"}]).json()
    assert box["status"] == "returning"
    assert {x["item_code"] for x in box["rejected"]} == {send_back}
    # Rejected copy is still out of borrowable stock, held by destination.
    rejected_row = copy_row(send_back)
    assert rejected_row["status"] == "in_transfer"
    assert box["custodian_branch"] == west
    assert copy_row(keep)["status"] == "available"

    # A return leg back to the origin.
    r = dispatch(client, box_code, west, east)
    assert r.status_code == 201, r.text
    box = r.json()
    return_receipt = open_receipt_id(box)
    assert next(r for r in box["receipts"] if r["receipt_id"] ==
                return_receipt)["kind"] == "return"
    # Origin cannot check copies in before signing the return receipt.
    r = confirm_return(client, box_code, east, [send_back])
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "RECEIPT_NOT_SIGNED"

    box = sign(client, return_receipt, east).json()
    assert box["status"] == "at_origin"
    assert box["custodian_branch"] == east

    # Wrong list cannot complete the check-in.
    r = confirm_return(client, box_code, east, [keep])
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "ITEM_LIST_MISMATCH"
    r = confirm_return(client, box_code, east, [send_back, send_back])
    assert r.status_code == 422

    box = confirm_return(client, box_code, east, [send_back]).json()
    assert box["status"] == "closed"
    assert {x["item_code"] for x in box["returned"]} == {send_back}
    row = copy_row(send_back)
    assert row["status"] == "available" and row["branch_id"] == east
    # Final per-copy outcome is queryable by box code.
    final = {it["item_code"]: it["final_outcome"] for it in box["items"]}
    assert final == {keep: "accepted", send_back: "returned"}


def test_unboxing_requires_exact_manifest_and_every_copy_decided(client):
    east, west = branch(client), branch(client)
    tid = title(client)
    c1, c2 = stock(client, tid, east, 2)
    stranger = copy(client, tid, west)
    box_code = _uid("box")
    register_box(client, east, west, [c1, c2], box_code=box_code)
    box = dispatch(client, box_code, east, west).json()
    sign(client, open_receipt_id(box), west)

    def attempt(decisions, code):
        r = open_box(client, box_code, west, decisions)
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == code

    # Missing one manifest copy.
    attempt([{"item_code": c1, "decision": "accepted"}], "ITEM_LIST_MISMATCH")
    # An extra/foreign barcode.
    attempt([
        {"item_code": c1, "decision": "accepted"},
        {"item_code": c2, "decision": "accepted"},
        {"item_code": stranger, "decision": "accepted"}],
        "ITEM_LIST_MISMATCH")
    # A barcode from another box is just not in this manifest.
    attempt([
        {"item_code": c1, "decision": "accepted"},
        {"item_code": stranger, "decision": "rejected"}],
        "ITEM_LIST_MISMATCH")
    # Duplicate decision row.
    r = open_box(client, box_code, west, [
        {"item_code": c1, "decision": "accepted"},
        {"item_code": c1, "decision": "rejected"},
        {"item_code": c2, "decision": "accepted"}])
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "DUPLICATE_ITEM_IN_BOX"


# --------------------------------------------------------------------------- #
# idempotency: late / repeated requests never move anything twice
# --------------------------------------------------------------------------- #


def test_repeated_sign_unboxing_and_return_are_idempotent_or_rejected(client):
    east, west = branch(client), branch(client)
    tid = title(client)
    c1, c2 = stock(client, tid, east, 2)
    box_code = _uid("box")
    register_box(client, east, west, [c1, c2], box_code=box_code)
    box = dispatch(client, box_code, east, west).json()
    receipt = open_receipt_id(box)

    first = sign(client, receipt, west)
    assert first.status_code == 200
    # A late duplicate sign re-reads the same immutable receipt; signed_at
    # and box status are unchanged.
    again = sign(client, receipt, west)
    assert again.status_code == 200
    assert again.json()["status"] == "at_destination"
    assert signed_receipt(again.json())["signed_at"] == \
        signed_receipt(first.json())["signed_at"]

    decisions = [
        {"item_code": c1, "decision": "accepted"},
        {"item_code": c2, "decision": "rejected"}]
    opened = open_box(client, box_code, west, decisions)
    assert opened.status_code == 200
    first_report = opened.json()["unboxing"]
    # A second opening attempt is refused rather than reprocessed.
    r = open_box(client, box_code, west, decisions)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "UNBOXING_ALREADY_CONFIRMED"
    assert get_box(client, box_code).json()["unboxing"] == first_report

    # Return leg and check-in.
    box = dispatch(client, box_code, west, east).json()
    rr = open_receipt_id(box)
    sign(client, rr, east)
    checked = confirm_return(client, box_code, east, [c2])
    assert checked.status_code == 200
    r = confirm_return(client, box_code, east, [c2])
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "RETURN_ALREADY_CONFIRMED"


def test_duplicate_dispatch_does_not_open_a_second_receipt(client):
    east, west = branch(client), branch(client)
    tid = title(client)
    code = copy(client, tid, east)
    box_code = _uid("box")
    register_box(client, east, west, [code], box_code=box_code)
    assert dispatch(client, box_code, east, west).status_code == 201
    # While the first receipt is still open, another dispatch is refused.
    r = dispatch(client, box_code, east, west)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "RECEIPT_NOT_SIGNED"
    box = get_box(client, box_code).json()
    assert len(box["receipts"]) == 1


def test_duplicate_return_dispatch_does_not_open_a_second_return_receipt(client):
    east, west = branch(client), branch(client)
    tid = title(client)
    code = copy(client, tid, east)
    box_code = _uid("box")
    register_box(client, east, west, [code], box_code=box_code)
    box = dispatch(client, box_code, east, west).json()
    sign(client, open_receipt_id(box), west)
    open_box(client, box_code, west,
             [{"item_code": code, "decision": "rejected"}])
    # Open the return leg, then try to dispatch again before it is signed.
    box = dispatch(client, box_code, west, east).json()
    assert len(box["receipts"]) == 2
    r = dispatch(client, box_code, west, east)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "RECEIPT_NOT_SIGNED"
    assert len(get_box(client, box_code).json()["receipts"]) == 2


def test_receipts_and_box_are_re_readable(client):
    east, west = branch(client), branch(client)
    tid = title(client)
    code = copy(client, tid, east)
    box_code = _uid("box")
    register_box(client, east, west, [code], box_code=box_code)
    box = dispatch(client, box_code, east, west).json()
    receipt_id = open_receipt_id(box)
    sign(client, receipt_id, west)
    r = client.get(f"/api/admin/transfers/receipts/{receipt_id}")
    assert r.status_code == 200
    assert r.json()["status"] == "signed"
    assert r.json()["from_branch"] == east
    assert r.json()["to_branch"] == west
    # Unknown receipt is a clean 404.
    r = client.get("/api/admin/transfers/receipts/does-not-exist")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "TRANSFER_RECEIPT_NOT_FOUND"


# --------------------------------------------------------------------------- #
# mutual exclusion with loans and other transfers
# --------------------------------------------------------------------------- #


def test_in_transfer_copy_cannot_be_lent_or_picked_up(client):
    east, west = branch(client), branch(client)
    tid = title(client)
    c1, c2 = stock(client, tid, east, 2)
    # A confirmed hold at the origin (covered by the copy left behind).
    res = reserve(client, tid, [east])
    assert confirm(client, res).status_code == 200
    box_code = _uid("box")
    register_box(client, east, west, [c1], box_code=box_code)
    dispatch(client, box_code, east, west)

    # Staff back-office loan of the sealed copy is refused.
    r = client.post("/api/admin/loans", json={
        "reservation_id": res["reservation_id"], "item_code": c1})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "COPY_IN_TRANSFER"

    # A return against the sealed copy is refused too.
    r = client.post("/api/admin/returns",
                    json={"item_code": c1, "return_branch": east})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "COPY_IN_TRANSFER"


def test_copy_on_loan_cannot_be_dispatched_and_two_transfers_exclude(client):
    east, west = branch(client), branch(client)
    tid = title(client)
    c1, c2, c3 = stock(client, tid, east, 3)
    res = reserve(client, tid, [east])
    assert confirm(client, res).status_code == 200
    client.post("/api/admin/loans", json={
        "reservation_id": res["reservation_id"], "item_code": c1})

    # An on-loan copy cannot be packed into a dispatched box.
    blocked = _uid("box")
    register_box(client, east, west, [c1], box_code=blocked)
    r = dispatch(client, blocked, east, west)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "COPY_NOT_AVAILABLE"

    # One copy cannot be in two dispatched transfers at the same time.
    first, second = _uid("boxA"), _uid("boxB")
    register_box(client, east, west, [c2], box_code=first)
    register_box(client, east, west, [c2], box_code=second)
    assert dispatch(client, first, east, west).status_code == 201
    r = dispatch(client, second, east, west)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "COPY_ALREADY_IN_TRANSFER"
    # After the first transfer completes, the copy is free at the destination.
    box = get_box(client, first).json()
    sign(client, open_receipt_id(box), west)
    open_box(client, first, west,
             [{"item_code": c2, "decision": "accepted"}])
    assert copy_row(c2)["branch_id"] == west


# --------------------------------------------------------------------------- #
# parallel operation with reservations and inventory
# --------------------------------------------------------------------------- #


def test_accepted_copy_re_enters_allocation_at_destination(client):
    east, west = branch(client), branch(client)
    tid = title(client)
    code = copy(client, tid, east)
    # A waiting reader who only accepts the destination branch: while the copy
    # is at the origin there is no stock there, but once it is accepted into
    # the destination the normal reservation matching proposes it.
    res = reserve(client, tid, [west])
    box_code = _uid("box")
    register_box(client, east, west, [code], box_code=box_code)
    box = dispatch(client, box_code, east, west).json()
    sign(client, open_receipt_id(box), west)
    open_box(client, box_code, west,
             [{"item_code": code, "decision": "accepted"}])
    view = client.get(
        f"/api/reservations/{res['reservation_id']}",
        headers={"X-Reservation-Token": res["reservation_token"]}).json()
    assert view["proposal"] is not None
    assert view["proposal"]["branch_id"] == west
    assert view["proposal"]["status"] == "pending"


def test_inventory_distinguishes_transfer_periods_even_on_quick_return(client):
    east, west = branch(client), branch(client)
    tid = title(client)
    rejected = copy(client, tid, east)
    # Open an inventory sheet at the origin while the copy is on the shelf.
    sheet = client.post("/api/admin/inventories",
                        json={"branch_id": east}).json()
    assert client.post(
        f"/api/admin/inventories/{sheet['inventory_id']}/scans",
        json={"item_code": rejected}).status_code == 201

    box_code = _uid("box")
    register_box(client, east, west, [rejected], box_code=box_code)
    box = dispatch(client, box_code, east, west).json()
    sign(client, open_receipt_id(box), west)
    open_box(client, box_code, west,
             [{"item_code": rejected, "decision": "rejected"}])
    box = dispatch(client, box_code, west, east).json()
    sign(client, open_receipt_id(box), east)
    confirm_return(client, box_code, east, [rejected])

    # The copy came back quickly, but the stock-event stream shows it left and
    # re-entered: closing the original sheet marks it circulated, not seen.
    report = client.post(
        f"/api/admin/inventories/{sheet['inventory_id']}/close").json()
    line = next(ln for ln in report["lines"]
                if ln["item_code"] == rejected)
    assert line["result"] == "circulated"
    with db_conn() as conn:
        reasons = [(r["kind"], r["reason"]) for r in conn.execute(
            "SELECT kind, reason FROM stock_event WHERE item_code=? "
            "ORDER BY event_id", (rejected,))]
    assert ("left", "transfer") in reasons
    assert ("entered", "transfer") in reasons


def test_list_boxes_filters_by_status_and_branch(client):
    east, mid, west = branch(client), branch(client), branch(client)
    tid = title(client)
    code = copy(client, tid, east)
    box_code = _uid("box")
    register_box(client, east, west, [code], transit=mid, box_code=box_code)

    listed = list_boxes(client, branch_id=mid).json()["boxes"]
    assert any(b["box_code"] == box_code for b in listed)
    listed = list_boxes(client, status="registered").json()["boxes"]
    assert any(b["box_code"] == box_code for b in listed)
    listed = list_boxes(client, status="closed").json()["boxes"]
    assert all(b["box_code"] != box_code for b in listed)
    # An invalid status filter is a validation error.
    r = list_boxes(client, status="nonsense")
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "INVALID_BOX_STATUS"


# --------------------------------------------------------------------------- #
# additional edge cases
# --------------------------------------------------------------------------- #


def test_unknown_box_and_branch_are_clean_404s(client):
    east, west = branch(client), branch(client)
    r = get_box(client, "no-such-box")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "TRANSFER_BOX_NOT_FOUND"

    tid = title(client)
    code = copy(client, tid, east)
    r = register_box(client, east, "ghost-branch", [code])
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "BRANCH_NOT_FOUND"


def test_all_rejected_box_returns_every_copy_and_closes(client):
    east, west = branch(client), branch(client)
    tid = title(client)
    c1, c2 = stock(client, tid, east, 2)
    box_code = _uid("box")
    register_box(client, east, west, [c1, c2], box_code=box_code)
    box = dispatch(client, box_code, east, west).json()
    sign(client, open_receipt_id(box), west)
    box = open_box(client, box_code, west, [
        {"item_code": c1, "decision": "rejected"},
        {"item_code": c2, "decision": "rejected"}]).json()
    assert box["accepted"] == []
    assert {x["item_code"] for x in box["rejected"]} == {c1, c2}

    box = dispatch(client, box_code, west, east).json()
    sign(client, open_receipt_id(box), east)
    box = confirm_return(client, box_code, east, sorted([c1, c2])).json()
    assert box["status"] == "closed"
    assert {x["item_code"] for x in box["returned"]} == {c1, c2}
    for code in (c1, c2):
        row = copy_row(code)
        assert row["status"] == "available" and row["branch_id"] == east
    # Nothing ever entered the destination stock.
    assert available_count(tid, west) == 0


def test_cannot_sign_forward_receipt_when_box_already_moved_on(client):
    east, mid, west = branch(client), branch(client), branch(client)
    tid = title(client)
    code = copy(client, tid, east)
    box_code = _uid("box")
    register_box(client, east, west, [code], transit=mid, box_code=box_code)
    box = dispatch(client, box_code, east, mid).json()
    first_receipt = open_receipt_id(box)
    sign(client, first_receipt, mid)
    # Relay forwards; the first receipt is now historical.
    box = dispatch(client, box_code, mid, west).json()
    second_receipt = open_receipt_id(box)
    # A late sign against the already-signed first receipt is an idempotent
    # re-read and does not alter the box's current custodian.
    r = sign(client, first_receipt, mid)
    assert r.status_code == 200
    assert r.json()["custodian_branch"] == mid
    # The west branch cannot sign the relay's receipt.
    r = sign(client, first_receipt, west)
    assert r.status_code == 409 and r.json()["error"]["code"] == "WRONG_BRANCH"
    # Only west can sign the open second receipt.
    r = sign(client, second_receipt, mid)
    assert r.status_code == 409 and r.json()["error"]["code"] == "WRONG_BRANCH"
    assert sign(client, second_receipt, west).status_code == 200


def test_registered_box_can_be_cancelled_by_not_dispatching_and_stock_stays(client):
    # A registered-but-never-dispatched box leaves every copy fully available;
    # registration is a no-op against stock and reservations.
    east, west = branch(client), branch(client)
    tid = title(client)
    codes = stock(client, tid, east, 3)
    box_code = _uid("box")
    register_box(client, east, west, codes, box_code=box_code)
    res = reserve(client, tid, [east])
    assert confirm(client, res).status_code == 200
    # Lending still works against copies that were only packed, not dispatched.
    loan = client.post("/api/admin/loans", json={
        "reservation_id": res["reservation_id"], "item_code": codes[0]})
    assert loan.status_code == 201
    assert copy_row(codes[0])["status"] == "on_loan"
    # The packed box now cannot be dispatched because one copy left the shelf,
    # and none of the other copies moved.
    r = dispatch(client, box_code, east, west)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "COPY_NOT_AVAILABLE"
    for code in codes[1:]:
        assert copy_row(code)["status"] == "available"
