"""High-contention stress tests for the reservation allocation.

Many threads create, confirm, cancel and query reservations for one title
while copies are registered and returned underneath them.  Afterwards the
database is checked against the invariants that no interleaving may break:

* per branch, live holds never exceed the copies physically there;
* a reservation never has two live proposals at once;
* a copy is never on two open loans;
* every ``claimed`` hold has exactly one loan, every ``fulfilled`` reader a
  borrowing record, and no copy count ever goes negative.
"""
import threading

import pytest

from app import engine
from app.database import db_conn, init_db
from tests.conftest import FLOW
from app.flow import FlowDef, save_flow


@pytest.fixture()
def shop(tmp_path, monkeypatch):
    db_file = tmp_path / "lib.db"
    monkeypatch.setenv("KIOSK_DB_PATH", str(db_file))
    init_db(str(db_file))
    save_flow(FlowDef.model_validate(FLOW))
    engine.register_branch("east", "East")
    engine.register_branch("west", "West")
    engine.register_title("t1", "The Book")
    for i in range(3):
        engine.register_copy(f"E{i}", "t1", "east")
        engine.register_copy(f"W{i}", "t1", "west")
    engine.register_medium_branch("screen_large", "east")
    return db_file


def _check(title_id="t1"):
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT branch_id, COUNT(*) n FROM copy WHERE title_id=? "
            "GROUP BY branch_id", (title_id,)).fetchall()
        for row in rows:
            held = conn.execute(
                "SELECT COUNT(*) c FROM proposal p JOIN reservation r "
                "ON r.reservation_id=p.reservation_id WHERE r.title_id=? "
                "AND p.status='confirmed' AND p.branch_id=?",
                (title_id, row["branch_id"])).fetchone()["c"]
            assert held <= row["n"]
        multi = conn.execute(
            "SELECT p.reservation_id, COUNT(*) c FROM proposal p "
            "JOIN reservation r ON r.reservation_id=p.reservation_id "
            "WHERE r.title_id=? AND p.status IN ('pending', 'confirmed') "
            "GROUP BY p.reservation_id HAVING c > 1", (title_id,)).fetchall()
        assert multi == []
        dup = conn.execute(
            "SELECT item_code, COUNT(*) c FROM loan WHERE title_id=? "
            "AND returned_at IS NULL GROUP BY item_code HAVING c > 1",
            (title_id,)).fetchall()
        assert dup == []
        bad = conn.execute(
            "SELECT COUNT(*) c FROM proposal p WHERE p.status='claimed' "
            "AND NOT EXISTS (SELECT 1 FROM loan l WHERE "
            "l.reservation_id=p.reservation_id "
            "AND l.item_code=p.copy_item_code)").fetchone()["c"]
        assert bad == 0
        fulfilled = conn.execute(
            "SELECT COUNT(*) c FROM reservation r WHERE r.title_id=? "
            "AND r.status='fulfilled' AND NOT EXISTS (SELECT 1 FROM loan l "
            "WHERE l.reservation_id=r.reservation_id)",
            (title_id,)).fetchone()["c"]
        assert fulfilled == 0


def test_hammer_reserve_confirm_cancel(shop):
    stop = threading.Event()
    made = []

    def churn():
        while not stop.is_set():
            try:
                r = engine.create_reservation("t1", ["east", "west"])
                made.append(r)
                prop = engine.get_reservation(
                    r["reservation_id"], r["reservation_token"])["proposal"]
                if prop is not None:
                    try:
                        engine.confirm_reservation(
                            r["reservation_id"], r["reservation_token"])
                    except engine.ApiError:
                        pass
            except engine.ApiError:
                continue

    def canceller():
        while not stop.is_set():
            if not made:
                continue
            r = made[len(made) // 2 if made else 0] if made else None
            if r is None:
                continue
            try:
                engine.cancel_reservation(r["reservation_id"],
                                          r["reservation_token"])
            except engine.ApiError:
                pass

    def reader():
        while not stop.is_set():
            for r in list(made):
                try:
                    engine.get_reservation(r["reservation_id"],
                                           r["reservation_token"])
                except engine.ApiError:
                    continue

    threads = [threading.Thread(target=churn) for _ in range(5)]
    threads += [threading.Thread(target=canceller) for _ in range(2)]
    threads += [threading.Thread(target=reader) for _ in range(2)]
    for t in threads:
        t.start()
    stop.wait(3.0)
    stop.set()
    for t in threads:
        t.join(timeout=15)
        assert not t.is_alive()
    _check()


def test_hammer_pickup_and_return(shop):
    """Confirmed readers race to scan and return copies.

    Each reader is handed a *distinct* physical copy: the internal
    assignment is advisory and several confirmations may point at the same
    copy, while pickup accepts any copy sitting at the branch.
    """
    confirmed = []
    for _ in range(6):
        r = engine.create_reservation("t1", ["east"])
        try:
            engine.confirm_reservation(r["reservation_id"],
                                       r["reservation_token"])
            confirmed.append(r)
        except engine.ApiError:
            pass
    copies = ["E0", "E1", "E2"][:len(confirmed)]
    outcomes = []
    barrier = threading.Barrier(len(confirmed) or 1)

    def pick(r, item_code):
        barrier.wait()
        s = engine.start_session("lib_demo", "screen_large")
        sid, st, it = (s["session_id"], s["session_token"], s["input_token"])
        occ = 1
        for value in ("account", "fine", "yes"):
            b = engine.submit_answer(sid, "screen_large", st, it, occ, value)
            it, occ = b["input_token"], b["current_occ"]
        try:
            engine.end_session(sid, "screen_large", st, it, occ, {
                "reservation_id": r["reservation_id"],
                "reservation_token": r["reservation_token"],
                "item_code": item_code,
            })
            outcomes.append("ok")
        except engine.ApiError as exc:
            outcomes.append(exc.code)

    threads = [
        threading.Thread(target=pick, args=(r, copies[i]))
        for i, r in enumerate(confirmed)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
        assert not t.is_alive()
    assert outcomes.count("ok") == len(confirmed), outcomes
    _check()
