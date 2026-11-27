"""Kiosk pickup: scanning a copy as part of the session end action.

The end action must be all-or-nothing: a session ends, the confirmed hold is
redeemed and a loan record is written together, or none of that happens.  The
kiosk's *branch* (not the session's current focus medium) decides where the
copy may be picked up, so a session that was handed off to another machine
is checked against whoever actually ends it.
"""
import threading
import time

from app.database import db_conn
from tests.conftest import auth
from tests.test_reservations import (cancel, confirm, make_branch, make_title,
                                     reserve, uid, view)


def setup_branch_kiosk(client, name="Branch"):
    """Create a branch, bind the large screen kiosk to it, return branch id."""
    branch = make_branch(client, name)
    r = client.post("/api/admin/media/screen_large/branch",
                    json={"medium_id": "screen_large", "branch_id": branch})
    assert r.status_code == 200, r.text
    return branch


def setup_kiosk(client, medium_id, name):
    branch = make_branch(client, name)
    r = client.post(f"/api/admin/media/{medium_id}/branch",
                    json={"medium_id": medium_id, "branch_id": branch})
    assert r.status_code == 200, r.text
    return branch


def walk_to_terminal(client, medium="screen_large"):
    s = client.post("/api/sessions",
                    json={"flow_id": "lib_demo", "medium_id": medium}).json()
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    occ = 1
    for value in ("account", "fine", "yes"):
        r = client.post(f"/api/sessions/{sid}/answers",
                        headers=auth(medium, st, it),
                        json={"occ": occ, "value": value})
        assert r.status_code == 201, r.text
        body = r.json()
        it, occ = body["input_token"], body["current_occ"]
    assert body["step"]["terminal"] is True
    return sid, st, it, occ


def end_with_pickup(client, sid, st, it, occ, res, item_code,
                    medium="screen_large"):
    return client.post(
        f"/api/sessions/{sid}/end",
        headers=auth(medium, st, it),
        json={"occ": occ, "pickup": {
            "reservation_id": res["reservation_id"],
            "reservation_token": res["reservation_token"],
            "item_code": item_code}})


def _loan_count(item_code):
    with db_conn() as conn:
        return conn.execute(
            "SELECT COUNT(*) c FROM loan WHERE item_code=? AND returned_at IS NULL",
            (item_code,)).fetchone()["c"]


# --------------------------------------------------------------------------- #
# happy path & receipt privacy
# --------------------------------------------------------------------------- #

def test_pickup_ends_session_and_creates_loan_and_private_receipt(client):
    branch = setup_branch_kiosk(client)
    tid, (code,) = make_title(client, [branch])
    res = reserve(client, tid, [branch])
    assert confirm(client, res).status_code == 200

    sid, st, it, occ = walk_to_terminal(client)
    r = end_with_pickup(client, sid, st, it, occ, res, code)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ended"
    receipt = body["private_end_receipt"]["loan_receipt"]
    assert receipt["item_code"] == code
    assert receipt["branch_id"] == branch
    assert receipt["session_id"] == sid
    assert body["loan_receipts"][0]["item_code"] == code
    assert _loan_count(code) == 1
    # Reservation is fulfilled and reports the picked copy.
    st_res = view(client, res)
    assert st_res["status"] == "fulfilled"
    assert st_res["proposal"]["status"] == "claimed"

    # The public projection never exposes the loan receipt.
    pub = client.get(f"/api/sessions/{sid}",
                     headers=auth("screen_small")).json()
    assert "private_end_receipt" not in pub
    assert "loan_receipts" not in pub
    # Credential holder reconnecting elsewhere still sees it.
    priv = client.get(f"/api/sessions/{sid}",
                      headers=auth("screen_small", st)).json()
    assert priv["loan_receipts"][0]["item_code"] == code


def test_pickup_without_pickup_keeps_normal_end_behaviour(client):
    branch = setup_branch_kiosk(client)
    tid, (code,) = make_title(client, [branch])
    res = reserve(client, tid, [branch])
    assert confirm(client, res).status_code == 200
    sid, st, it, occ = walk_to_terminal(client)
    r = client.post(f"/api/sessions/{sid}/end",
                    headers=auth("screen_large", st, it), json={"occ": occ})
    assert r.status_code == 200
    body = r.json()
    assert "loan_receipt" not in body["private_end_receipt"]
    # Ordinary sessions keep their previous response shape: no loan keys.
    assert "loan_receipts" not in body
    assert set(body["private_end_receipt"]) == {
        "ended_at", "flow_id", "terminal_step_id", "effective_answers"}
    # The hold is untouched and still pickable by a later session.
    assert view(client, res)["status"] == "confirmed"
    assert _loan_count(code) == 0


def test_end_requires_terminal_and_focus_even_with_pickup(client):
    branch = setup_branch_kiosk(client)
    tid, (code,) = make_title(client, [branch])
    res = reserve(client, tid, [branch])
    assert confirm(client, res).status_code == 200
    s = client.post("/api/sessions",
                    json={"flow_id": "lib_demo",
                          "medium_id": "screen_large"}).json()
    r = end_with_pickup(client, s["session_id"], s["session_token"],
                        s["input_token"], 1, res, code)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "NOT_TERMINAL"


# --------------------------------------------------------------------------- #
# rejection paths: none of them may end the session
# --------------------------------------------------------------------------- #

def _confirmed_pickup_setup(client):
    branch = setup_branch_kiosk(client)
    tid, (code,) = make_title(client, [branch])
    res = reserve(client, tid, [branch])
    assert confirm(client, res).status_code == 200
    return branch, tid, code, res


def _assert_session_active(client, sid, medium="screen_large"):
    state = client.get(f"/api/sessions/{sid}",
                       headers=auth(medium)).json()
    assert state["status"] == "active"


def test_wrong_copy_code_fails_without_ending_session(client):
    branch, tid, code, res = _confirmed_pickup_setup(client)
    sid, st, it, occ = walk_to_terminal(client)
    r = end_with_pickup(client, sid, st, it, occ, res, "no-such-copy")
    assert r.status_code == 404
    _assert_session_active(client, sid)
    # Same session can still complete a valid pickup.
    r = end_with_pickup(client, sid, st, it, occ, res, code)
    assert r.status_code == 200


def test_wrong_branch_kiosk_rejected(client):
    branch, tid, code, res = _confirmed_pickup_setup(client)
    setup_kiosk(client, "screen_small", "Other")
    sid, st, it, occ = walk_to_terminal(client)
    # Move the *session* focus to a kiosk bound to another branch.
    h = client.post(f"/api/sessions/{sid}/handoffs",
                    headers=auth("screen_large", st, it),
                    json={"to_medium_id": "screen_small"}).json()
    assert "handoff_id" in h, h
    c = client.post("/api/handoffs/confirm", headers=auth("x", st),
                    json={"handoff_id": h["handoff_id"], "code": h["code"]})
    assert c.status_code == 200, c.text
    it2, occ2 = c.json()["input_token"], occ
    r = end_with_pickup(client, sid, st, it2, occ2, res, code,
                        medium="screen_small")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "WRONG_BRANCH"
    _assert_session_active(client, sid, "screen_small")
    # The hold is intact: re-hand off and pick up at the right kiosk.
    h = client.post(f"/api/sessions/{sid}/handoffs",
                    headers=auth("screen_small", st, it2),
                    json={"to_medium_id": "screen_large"}).json()
    c = client.post("/api/handoffs/confirm", headers=auth("x", st),
                    json={"handoff_id": h["handoff_id"], "code": h["code"]})
    assert c.status_code == 200
    r = end_with_pickup(client, sid, st, c.json()["input_token"], occ2,
                        res, code, medium="screen_large")
    assert r.status_code == 200


def test_unbound_kiosk_cannot_do_pickup(client):
    branch, tid, code, res = _confirmed_pickup_setup(client)
    setup_kiosk(client, "screen_small", "Free")   # bound elsewhere
    client.post("/api/admin/media", json={
        "medium_id": "unbound_kiosk", "kind": "large_screen",
        "private_capable": False})
    sid, st, it, occ = walk_to_terminal(client)
    h = client.post(f"/api/sessions/{sid}/handoffs",
                    headers=auth("screen_large", st, it),
                    json={"to_medium_id": "unbound_kiosk"}).json()
    c = client.post("/api/handoffs/confirm", headers=auth("x", st),
                    json={"handoff_id": h["handoff_id"], "code": h["code"]})
    it2 = c.json()["input_token"]
    r = end_with_pickup(client, sid, st, it2, occ, res, code,
                        medium="unbound_kiosk")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "MEDIUM_NOT_BOUND"
    _assert_session_active(client, sid, "unbound_kiosk")


def test_unconfirmed_reservation_cannot_be_picked_up(client):
    branch = setup_branch_kiosk(client)
    tid, (code,) = make_title(client, [branch])
    res = reserve(client, tid, [branch])  # offered, not confirmed
    sid, st, it, occ = walk_to_terminal(client)
    r = end_with_pickup(client, sid, st, it, occ, res, code)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "RESERVATION_NOT_CONFIRMED"
    _assert_session_active(client, sid)


def test_wrong_reservation_token_rejected(client):
    branch, tid, code, res = _confirmed_pickup_setup(client)
    sid, st, it, occ = walk_to_terminal(client)
    r = client.post(f"/api/sessions/{sid}/end",
                    headers=auth("screen_large", st, it),
                    json={"occ": occ, "pickup": {
                        "reservation_id": res["reservation_id"],
                        "reservation_token": "forged-token-123",
                        "item_code": code}})
    assert r.status_code == 401
    _assert_session_active(client, sid)


def test_expired_confirmation_cannot_be_picked_up(client, monkeypatch):
    branch = setup_branch_kiosk(client)
    tid, (code,) = make_title(client, [branch])
    res = reserve(client, tid, [branch])
    monkeypatch.setenv("KIOSK_PICKUP_TTL", "0.05")
    assert confirm(client, res).status_code == 200
    time.sleep(0.15)
    monkeypatch.setenv("KIOSK_PICKUP_TTL", "3600")
    sid, st, it, occ = walk_to_terminal(client)
    r = end_with_pickup(client, sid, st, it, occ, res, code)
    assert r.status_code == 409
    # Lazy expiry freed the copy and returned the reader to the queue.
    assert view(client, res)["status"] == "waiting"
    _assert_session_active(client, sid)
    assert _loan_count(code) == 0


def test_copy_at_other_branch_rejected(client):
    setup_branch_kiosk(client)
    west = make_branch(client, "West")
    tid, (west_code,) = make_title(client, [west])  # copy sits at west
    res = reserve(client, tid, [west])
    # Reservation is confirmed at west, but the session ends at the east kiosk.
    assert confirm(client, res).status_code == 200
    sid, st, it, occ = walk_to_terminal(client)
    r = end_with_pickup(client, sid, st, it, occ, res, west_code,
                        medium="screen_large")  # screen_large -> east
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "WRONG_BRANCH"
    _assert_session_active(client, sid)


def test_cancelled_reservation_cannot_be_picked_up(client):
    branch, tid, code, res = _confirmed_pickup_setup(client)
    assert cancel(client, res).status_code == 200
    sid, st, it, occ = walk_to_terminal(client)
    r = end_with_pickup(client, sid, st, it, occ, res, code)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "RESERVATION_CANCELLED"
    _assert_session_active(client, sid)


# --------------------------------------------------------------------------- #
# copy identity & any-copy rule
# --------------------------------------------------------------------------- #

def test_pickup_may_scan_any_copy_at_the_branch(client):
    branch = setup_branch_kiosk(client)
    tid, codes = make_title(client, [branch])
    extra = uid("copy")
    client.post("/api/admin/copies", json={
        "item_code": extra, "title_id": tid, "branch_id": branch})
    res = reserve(client, tid, [branch])
    assert confirm(client, res).status_code == 200
    internal = view(client, res)["proposal"]["proposal_id"]
    assert internal
    # The other physical copy is accepted: the internal assignment is not a
    # hard pin.
    sid, st, it, occ = walk_to_terminal(client)
    r = end_with_pickup(client, sid, st, it, occ, res, extra)
    assert r.status_code == 200
    assert r.json()["private_end_receipt"]["loan_receipt"]["item_code"] == extra


def test_same_copy_cannot_be_lent_twice(client):
    branch = setup_branch_kiosk(client)
    tid, (code,) = make_title(client, [branch])
    client.post("/api/admin/copies", json={
        "item_code": uid("copy"), "title_id": tid, "branch_id": branch})
    first = reserve(client, tid, [branch])
    assert confirm(client, first).status_code == 200
    sid, st, it, occ = walk_to_terminal(client)
    assert end_with_pickup(client, sid, st, it, occ, first, code).status_code == 200

    second = reserve(client, tid, [branch])
    assert confirm(client, second).status_code == 200
    sid2, st2, it2, occ2 = walk_to_terminal(client)
    r = end_with_pickup(client, sid2, st2, it2, occ2, second, code)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "COPY_NOT_AVAILABLE"
    _assert_session_active(client, sid2)


def test_double_pickup_of_same_reservation_rejected(client):
    branch = setup_branch_kiosk(client)
    tid, (code,) = make_title(client, [branch])
    client.post("/api/admin/copies", json={
        "item_code": uid("copy"), "title_id": tid, "branch_id": branch})
    res = reserve(client, tid, [branch])
    assert confirm(client, res).status_code == 200
    sid, st, it, occ = walk_to_terminal(client)
    assert end_with_pickup(client, sid, st, it, occ, res, code).status_code == 200
    sid2, st2, it2, occ2 = walk_to_terminal(client)
    r = end_with_pickup(client, sid2, st2, it2, occ2, res, code)
    assert r.status_code == 409
    assert r.json()["error"]["code"] in {"ALREADY_FULFILLED",
                                         "COPY_NOT_AVAILABLE"}
    _assert_session_active(client, sid2)


# --------------------------------------------------------------------------- #
# returns & staff loan
# --------------------------------------------------------------------------- #

def test_return_records_branch_and_frees_copy(client):
    branch = setup_branch_kiosk(client)
    tid, (code,) = make_title(client, [branch])
    west = make_branch(client, "West")
    res = reserve(client, tid, [branch])
    assert confirm(client, res).status_code == 200
    sid, st, it, occ = walk_to_terminal(client)
    assert end_with_pickup(client, sid, st, it, occ, res, code).status_code == 200

    # Returning to a *different* branch makes the copy appear there.
    r = client.post("/api/admin/returns",
                    json={"item_code": code, "return_branch": west})
    assert r.status_code == 201, r.text
    assert r.json()["return_branch"] == west
    # And the west-bound copy can serve a west-only request.
    res2 = reserve(client, tid, [west])
    assert view(client, res2)["proposal"]["branch_id"] == west
    # Returning an already-available copy is refused.
    r = client.post("/api/admin/returns",
                    json={"item_code": code, "return_branch": west})
    assert r.status_code == 409


def test_staff_loan_obeys_same_hold_rules(client):
    branch = setup_branch_kiosk(client)
    tid, (code,) = make_title(client, [branch])
    res = reserve(client, tid, [branch])
    assert confirm(client, res).status_code == 200
    r = client.post("/api/admin/loans", json={
        "reservation_id": res["reservation_id"], "item_code": code})
    assert r.status_code == 201
    assert _loan_count(code) == 1
    assert view(client, res)["status"] == "fulfilled"


def test_staff_loan_cannot_double_lend_a_copy(client):
    branch = setup_branch_kiosk(client)
    tid, (code,) = make_title(client, [branch])
    extra = uid("copy")
    client.post("/api/admin/copies", json={
        "item_code": extra, "title_id": tid, "branch_id": branch})
    first = reserve(client, tid, [branch])
    assert confirm(client, first).status_code == 200
    assert client.post("/api/admin/loans", json={
        "reservation_id": first["reservation_id"],
        "item_code": code}).status_code == 201
    # The same physical copy cannot back a second desk checkout even if
    # somebody else has a confirmed hold at the same branch.
    second = reserve(client, tid, [branch])
    assert confirm(client, second).status_code == 200
    r = client.post("/api/admin/loans", json={
        "reservation_id": second["reservation_id"], "item_code": code})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "COPY_NOT_AVAILABLE"


# --------------------------------------------------------------------------- #
# concurrency
# --------------------------------------------------------------------------- #

def test_concurrent_pickups_never_double_lend(client):
    """Two sessions race to redeem the same confirmed hold on one copy."""
    branch = setup_branch_kiosk(client)
    tid, (code,) = make_title(client, [branch])
    res = reserve(client, tid, [branch])
    assert confirm(client, res).status_code == 200
    s1 = walk_to_terminal(client)
    s2 = walk_to_terminal(client)
    results = []
    barrier = threading.Barrier(2)

    def worker(s):
        sid, st, it, occ = s
        barrier.wait()
        results.append(end_with_pickup(client, sid, st, it, occ, res, code))

    t1 = threading.Thread(target=worker, args=(s1,))
    t2 = threading.Thread(target=worker, args=(s2,))
    t1.start(); t2.start(); t1.join(); t2.join()
    codes = sorted(r.status_code for r in results)
    assert codes == [200, 409], [r.text for r in results]
    assert _loan_count(code) == 1
    with db_conn() as conn:
        loans = conn.execute(
            "SELECT COUNT(*) c FROM loan WHERE item_code=?",
            (code,)).fetchone()["c"]
    assert loans == 1


def test_concurrent_redeem_and_expiry(client, monkeypatch):
    """End and lazy expiry race: either a loan exists or the hold expired,
    never both and never a session ended without a borrowing record."""
    branch = setup_branch_kiosk(client)
    tid, (code,) = make_title(client, [branch])
    client.post("/api/admin/copies", json={
        "item_code": uid("copy"), "title_id": tid, "branch_id": branch})
    res = reserve(client, tid, [branch])
    monkeypatch.setenv("KIOSK_PICKUP_TTL", "0.2")
    assert confirm(client, res).status_code == 200
    sid, st, it, occ = walk_to_terminal(client)
    results = []

    def do_end():
        results.append(("end", end_with_pickup(
            client, sid, st, it, occ, res, code).status_code))

    def do_read():
        time.sleep(0.25)
        results.append(("read", view(client, res)["status"]))

    t1 = threading.Thread(target=do_end)
    t2 = threading.Thread(target=do_read)
    t1.start(); t2.start(); t1.join(); t2.join()
    with db_conn() as conn:
        loans = conn.execute(
            "SELECT COUNT(*) c FROM loan WHERE item_code=?", (code,)).fetchone()["c"]
        sess = conn.execute(
            "SELECT status FROM session WHERE session_id=?",
            (sid,)).fetchone()["status"]
    if loans == 1:
        assert sess == "ended"
    else:
        # No loan: the session must still be active and the hold expired.
        assert sess == "active"
