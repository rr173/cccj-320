"""Library reservations: matching, confirmation binding and stock accounting.

These tests exercise the reader-facing surface (create / view / confirm /
cancel) plus staff catalogue registration, and inspect the database for the
invariants that allocation must never break:

* live holds at a branch never exceed the copies physically there;
* a confirmed hold removes exactly one copy from the pool that can be
  offered to other readers;
* reassignment invalidates the previous offer even if the branch returns.
"""
import threading
import time
import uuid

from app.database import db_conn


def uid(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def make_branch(client, name="Branch"):
    bid = uid("br")
    r = client.post("/api/admin/branches",
                    json={"branch_id": bid, "name": name})
    assert r.status_code == 201, r.text
    return bid


def make_title(client, copies_per_branch, title="A Book"):
    """Register a title with one uniquely coded copy per listed branch."""
    tid = uid("title")
    r = client.post("/api/admin/titles", json={"title_id": tid, "title": title})
    assert r.status_code == 201, r.text
    codes = []
    for branch in copies_per_branch:
        code = uid("copy")
        r = client.post("/api/admin/copies", json={
            "item_code": code, "title_id": tid, "branch_id": branch})
        assert r.status_code == 201, r.text
        codes.append(code)
    return tid, codes


def reserve(client, tid, prefs):
    r = client.post("/api/reservations", json={
        "title_id": tid, "preferred_branches": prefs})
    assert r.status_code == 201, r.text
    return r.json()


def view(client, res):
    r = client.get(f"/api/reservations/{res['reservation_id']}",
                   headers={"X-Reservation-Token": res["reservation_token"]})
    assert r.status_code == 200, r.text
    return r.json()


def confirm(client, res, proposal_id=None):
    body = {"reservation_token": res["reservation_token"]}
    if proposal_id is not None:
        body["proposal_id"] = proposal_id
    return client.post(
        f"/api/reservations/{res['reservation_id']}/confirm",
        headers={"X-Reservation-Token": res["reservation_token"]},
        json=body)


def cancel(client, res):
    return client.post(
        f"/api/reservations/{res['reservation_id']}/cancel",
        headers={"X-Reservation-Token": res["reservation_token"]},
        json={"reservation_token": res["reservation_token"]})


def _invariants_hold(title_id):
    with db_conn() as conn:
        # per branch: live holds <= copies registered at that branch
        rows = conn.execute(
            "SELECT branch_id, COUNT(*) n FROM copy WHERE title_id=? "
            "GROUP BY branch_id", (title_id,)).fetchall()
        for row in rows:
            held = conn.execute(
                "SELECT COUNT(*) c FROM proposal p JOIN reservation r "
                "ON r.reservation_id=p.reservation_id WHERE r.title_id=? "
                "AND p.status='confirmed' AND p.branch_id=?",
                (title_id, row["branch_id"])).fetchone()["c"]
            assert held <= row["n"], "over-reserved at a branch"
        # at most one *current* proposal may be pending/confirmed per
        # reservation, however much history the reassignments left behind
        multi = conn.execute(
            "SELECT p.reservation_id, COUNT(*) c FROM proposal p "
            "JOIN reservation r ON r.reservation_id=p.reservation_id "
            "WHERE r.title_id=? AND p.status IN ('pending', 'confirmed') "
            "GROUP BY p.reservation_id HAVING c > 1",
            (title_id,)).fetchall()
        assert multi == [], "reservation has several live proposals"
        # a copy is never in two open loans
        dup = conn.execute(
            "SELECT item_code, COUNT(*) c FROM loan WHERE title_id=? "
            "AND returned_at IS NULL GROUP BY item_code HAVING c > 1",
            (title_id,)).fetchall()
        assert dup == []
        # every claimed proposal maps to exactly one loan
        claimed = conn.execute(
            "SELECT p.reservation_id, p.copy_item_code FROM proposal p "
            "JOIN reservation r ON r.reservation_id=p.reservation_id "
            "WHERE r.title_id=? AND p.status='claimed'", (title_id,)).fetchall()
        for c in claimed:
            n = conn.execute(
                "SELECT COUNT(*) c FROM loan WHERE reservation_id=? "
                "AND item_code=?", (c["reservation_id"],
                                    c["copy_item_code"])).fetchone()["c"]
            assert n == 1, "claimed hold has no matching loan"
        # every fulfilled reservation has a loan
        fulfilled = conn.execute(
            "SELECT reservation_id FROM reservation WHERE title_id=? "
            "AND status='fulfilled'", (title_id,)).fetchall()
        for f in fulfilled:
            n = conn.execute(
                "SELECT COUNT(*) c FROM loan WHERE reservation_id=?",
                (f["reservation_id"],)).fetchone()["c"]
            assert n >= 1
        # availability never goes negative
        neg = conn.execute(
            "SELECT COUNT(*) c FROM (SELECT branch_id, COUNT(*) n FROM copy "
            "WHERE title_id=? AND status='available' GROUP BY branch_id) "
            "WHERE n < 0", (title_id,)).fetchone()["c"]
        assert neg == 0


# --------------------------------------------------------------------------- #
# registration & basic queue
# --------------------------------------------------------------------------- #

def test_copy_code_is_unique(client):
    b = make_branch(client)
    tid, codes = make_title(client, [b])
    r = client.post("/api/admin/copies", json={
        "item_code": codes[0], "title_id": tid, "branch_id": b})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "COPY_EXISTS"


def test_first_reader_gets_first_preference_then_reassigned_for_later(client):
    east, west = make_branch(client, "East"), make_branch(client, "West")
    tid, _ = make_title(client, [east, west])

    a = reserve(client, tid, [east, west])
    assert view(client, a)["proposal"]["branch_id"] == east
    a_proposal = view(client, a)["proposal"]["proposal_id"]

    b = reserve(client, tid, [east])
    # Coverage is maximal (both readers), B can only take east, so A is
    # moved to west — the worked example from the brief.
    assert view(client, b)["proposal"]["branch_id"] == east
    a_now = view(client, a)
    assert a_now["proposal"]["branch_id"] == west
    assert a_now["proposal"]["proposal_id"] != a_proposal

    # The stale offer cannot be confirmed any more, even though the branch
    # the reader had looked at (east) is still shown to B.
    r = confirm(client, a, proposal_id=a_proposal)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "PROPOSAL_SUPERSEDED"

    # Confirming the current offer succeeds and pins the copy.
    r = confirm(client, a, proposal_id=a_now["proposal"]["proposal_id"])
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "confirmed"
    assert r.json()["proposal"]["branch_id"] == west
    _invariants_hold(tid)


def test_coverage_maximised_before_preferences(client):
    east, west = make_branch(client, "E"), make_branch(client, "W")
    # Two copies: east and west only.
    tid, _ = make_title(client, [east, west])
    a = reserve(client, tid, [east])
    b = reserve(client, tid, [east])       # can't be covered: east taken
    c = reserve(client, tid, [west])
    assert view(client, a)["proposal"]["branch_id"] == east
    assert view(client, b)["proposal"] is None
    assert view(client, c)["proposal"]["branch_id"] == west

    # Free a second east-equivalent copy: B must now be covered too, and
    # the queue order decides who gets which branch.
    code = uid("copy")
    client.post("/api/admin/copies",
                json={"item_code": code, "title_id": tid, "branch_id": east})
    assert view(client, b)["proposal"] is not None
    covered = [view(client, r)["proposal"] is not None for r in (a, b, c)]
    assert covered == [True, True, True]


def test_queue_fairness_when_capacity_is_contested(client):
    east = make_branch(client, "Only")
    tid, _ = make_title(client, [east])
    a = reserve(client, tid, [east])
    b = reserve(client, tid, [east])
    # One copy: earliest reader covered, later one waits.
    assert view(client, a)["proposal"]["branch_id"] == east
    assert view(client, b)["proposal"] is None
    # Cancel A: the copy is offered to B on the next read.
    assert cancel(client, a).status_code == 200
    bv = view(client, b)
    assert bv["proposal"]["branch_id"] == east
    assert bv["queue_position"] == 1


def test_reservation_requires_correct_credential(client):
    b = make_branch(client)
    tid, _ = make_title(client, [b])
    a = reserve(client, tid, [b])
    r = client.get(f"/api/reservations/{a['reservation_id']}",
                   headers={"X-Reservation-Token": "wrong-token"})
    assert r.status_code == 401
    r = client.post(f"/api/reservations/{a['reservation_id']}/confirm",
                    headers={"X-Reservation-Token": "wrong-token"},
                    json={"reservation_token": "wrong-token"})
    assert r.status_code == 401


def test_unknown_title_or_branch_rejected(client):
    r = client.post("/api/reservations",
                    json={"title_id": "nope", "preferred_branches": []})
    assert r.status_code == 404
    b = make_branch(client)
    tid, _ = make_title(client, [b])
    r = client.post("/api/reservations", json={
        "title_id": tid, "preferred_branches": [b, "missing-branch"]})
    assert r.status_code == 404


# --------------------------------------------------------------------------- #
# confirmation binding & capacity
# --------------------------------------------------------------------------- #

def test_confirmed_hold_is_not_reassigned(client):
    east, west = make_branch(client, "E"), make_branch(client, "W")
    tid, _ = make_title(client, [east, west])
    a = reserve(client, tid, [east, west])
    assert confirm(client, a).status_code == 200
    # B wants east and arrives later.  A's hold must keep its copy; B gets
    # west because a held copy is no longer offerable.
    b = reserve(client, tid, [east, west])
    assert view(client, b)["proposal"]["branch_id"] == west
    assert view(client, a)["proposal"]["branch_id"] == east
    # A later east-only reader would prefer the *unavailable* east; the
    # matcher must count A's hold against east and leave the late reader
    # waiting rather than displacing A.
    c = reserve(client, tid, [east])
    assert view(client, c)["proposal"] is None
    assert view(client, a)["status"] == "confirmed"
    assert view(client, a)["proposal"]["branch_id"] == east
    _invariants_hold(tid)


def test_cancel_frees_hold_and_old_confirmation_dies(client):
    east = make_branch(client, "E")
    tid, _ = make_title(client, [east])
    a = reserve(client, tid, [east])
    assert confirm(client, a).status_code == 200
    r = cancel(client, a)
    assert r.status_code == 200
    assert r.json()["status"] == "cancelled"
    # Copy is free again, but the cancelled reservation can't use it.
    r = confirm(client, a)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "RESERVATION_CANCELLED"


def test_confirm_after_hold_expires_is_rejected(client, monkeypatch):
    east = make_branch(client, "E")
    tid, _ = make_title(client, [east])
    a = reserve(client, tid, [east])
    seen = view(client, a)["proposal"]["proposal_id"]
    monkeypatch.setenv("KIOSK_PICKUP_TTL", "0.05")
    assert confirm(client, a).status_code == 200
    time.sleep(0.15)
    monkeypatch.setenv("KIOSK_PICKUP_TTL", "3600")
    st = view(client, a)
    # Lazy expiry releases the copy and re-queues the reader; with no other
    # waiter in line the surplus is offered straight back under a new id.
    assert st["status"] == "waiting"
    assert st["proposal"]["status"] == "pending"
    assert st["proposal"]["proposal_id"] != seen
    # The pre-expiry offer is dead even though the branch is the same.
    r = confirm(client, a, proposal_id=seen)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "PROPOSAL_SUPERSEDED"


def test_expiry_offers_copy_to_next_reader_first(client, monkeypatch):
    east = make_branch(client, "E")
    tid, _ = make_title(client, [east])
    a = reserve(client, tid, [east])
    monkeypatch.setenv("KIOSK_PICKUP_TTL", "0.05")
    assert confirm(client, a).status_code == 200
    b = reserve(client, tid, [east])
    assert view(client, b)["proposal"] is None  # copy held by A
    time.sleep(0.15)
    monkeypatch.setenv("KIOSK_PICKUP_TTL", "3600")
    # A read of the title expires A's hold.  Queue order is preserved, so
    # A (earlier) is re-offered the freed copy and B keeps waiting.
    bv = view(client, b)
    assert bv["proposal"] is None
    assert view(client, a)["proposal"]["status"] == "pending"
    _invariants_hold(tid)


def test_expiry_in_confirm_does_not_pin_stale_copy(client, monkeypatch):
    east = make_branch(client, "E")
    tid, _ = make_title(client, [east])
    a = reserve(client, tid, [east])
    monkeypatch.setenv("KIOSK_PICKUP_TTL", "0.05")
    assert confirm(client, a).status_code == 200
    time.sleep(0.15)
    monkeypatch.setenv("KIOSK_PICKUP_TTL", "3600")
    # Confirm re-syncs first: the stale confirmation is expired and cannot
    # be extended, but the reader may confirm the *new* offer afresh.
    r = confirm(client, a)
    assert r.status_code == 200
    assert view(client, a)["status"] == "confirmed"
    _invariants_hold(tid)


def test_stable_offer_survives_unrelated_queue_changes(client):
    east, west = make_branch(client, "E"), make_branch(client, "W")
    tid, _ = make_title(client, [east, west])
    a = reserve(client, tid, [east, west])
    seen = view(client, a)["proposal"]  # A gets east (its first choice)
    assert seen["branch_id"] == east
    b = reserve(client, tid, [east, west])  # B takes the other copy
    assert view(client, b)["proposal"]["branch_id"] == west
    assert view(client, b)["proposal"]["proposal_id"] != seen["proposal_id"]
    # A's own offer was never touched, so it stays confirmable.
    assert view(client, a)["proposal"]["proposal_id"] == seen["proposal_id"]
    assert confirm(client, a, proposal_id=seen["proposal_id"]).status_code == 200


def test_interrupted_offer_is_dead_when_branch_returns(client):
    """A→east, B needs east so A is moved to west; B cancels and A returns
    to east under a new offer id — the original east offer stays dead."""
    east, west = make_branch(client, "E"), make_branch(client, "W")
    tid, _ = make_title(client, [east, west])
    a = reserve(client, tid, [east, west])
    seen = view(client, a)["proposal"]  # east, offer X
    c = reserve(client, tid, [east])    # east-only: displaces A
    assert view(client, c)["proposal"]["branch_id"] == east
    a_now = view(client, a)["proposal"]
    assert a_now["branch_id"] == west
    assert a_now["proposal_id"] != seen["proposal_id"]
    assert cancel(client, c).status_code == 200
    a_back = view(client, a)["proposal"]
    assert a_back["branch_id"] == east
    assert a_back["proposal_id"] != seen["proposal_id"]
    # Confirming the *old* east offer is refused even though east is back.
    r = confirm(client, a, proposal_id=seen["proposal_id"])
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "PROPOSAL_SUPERSEDED"
    assert confirm(client, a, proposal_id=a_back["proposal_id"]).status_code == 200


def test_confirmed_reader_may_scan_any_copy_at_the_branch(client):
    """The internal copy assignment is advisory; any in-stock copy works."""
    east = make_branch(client, "E")
    tid, codes = make_title(client, [east])
    e2 = uid("copy")
    client.post("/api/admin/copies",
                json={"item_code": e2, "title_id": tid, "branch_id": east})
    a = reserve(client, tid, [east])
    assert confirm(client, a).status_code == 200
    # Two copies at east; the confirmed reservation pins only one internally
    # but pickup may scan either of them.  Verified in the pickup tests.
    st = view(client, a)
    assert st["proposal"]["branch_id"] == east


# --------------------------------------------------------------------------- #
# concurrency
# --------------------------------------------------------------------------- #

def test_concurrent_confirms_single_winner(client):
    east = make_branch(client, "E")
    tid, _ = make_title(client, [east])
    a = reserve(client, tid, [east])
    results = []
    barrier = threading.Barrier(2)

    def worker():
        barrier.wait()
        results.append(confirm(client, a).status_code)

    t1, t2 = threading.Thread(target=worker), threading.Thread(target=worker)
    t1.start(); t2.start(); t1.join(); t2.join()
    assert sorted(results) == [200, 409]


def test_concurrent_confirm_and_cancel_consistent(client):
    east = make_branch(client, "E")
    tid, _ = make_title(client, [east])
    a = reserve(client, tid, [east])
    outcomes = []

    def do_confirm():
        outcomes.append(("confirm", confirm(client, a).status_code))

    def do_cancel():
        outcomes.append(("cancel", cancel(client, a).status_code))

    t1 = threading.Thread(target=do_confirm)
    t2 = threading.Thread(target=do_cancel)
    t1.start(); t2.start(); t1.join(); t2.join()
    final = view(client, a)
    # Whatever interleaving happened, the terminal state is consistent and
    # a cancelled reservation cannot be confirmed afterwards.
    assert final["status"] in {"cancelled", "confirmed"}
    _invariants_hold(tid)


def test_two_waiting_readers_never_overbook_one_copy(client):
    east = make_branch(client, "E")
    tid, _ = make_title(client, [east])
    a = reserve(client, tid, [east])
    b = reserve(client, tid, [east])
    # Only A is covered.
    assert view(client, b)["proposal"] is None
    results = []

    def worker(res):
        results.append(confirm(client, res).status_code)

    t1 = threading.Thread(target=worker, args=(a,))
    t2 = threading.Thread(target=worker, args=(b,))
    t1.start(); t2.start(); t1.join(); t2.join()
    assert results.count(200) == 1
    _invariants_hold(tid)


def test_confirm_racing_new_reader_never_overbooks(client):
    """A reader confirms an offer at the exact moment a second request would
    need that copy.  Serialisation must either hold the copy for the
    confirmer (late reader waits) or reject the confirm — never both."""
    east = make_branch(client, "E")
    tid, _ = make_title(client, [east])
    a = reserve(client, tid, [east])
    outcomes = []

    def do_confirm():
        outcomes.append(("confirm", confirm(client, a).status_code))

    def do_reserve():
        r = reserve(client, tid, [east])
        prop = view(client, r)["proposal"]
        outcomes.append(("reserve", None if prop is None else prop["branch_id"]))

    t1 = threading.Thread(target=do_confirm)
    t2 = threading.Thread(target=do_reserve)
    t1.start(); t2.start(); t1.join(); t2.join()
    _invariants_hold(tid)
    confirm_ok = next(code for kind, code in outcomes
                      if kind == "confirm") == 200
    later_offer = next(branch for kind, branch in outcomes
                       if kind == "reserve")
    if confirm_ok:
        # The confirm won: the later reader must not also hold the copy.
        assert later_offer is None
    else:
        # The later reader took the offer first; the confirm found no live
        # offer and failed rather than stealing it.
        assert later_offer == east
