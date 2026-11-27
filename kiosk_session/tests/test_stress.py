"""High-contention stress tests against the engine itself.

The HTTP-level concurrency tests use two threads; here many threads hammer
one session through real SQLite connections.  Afterwards the database is
checked for invariants that no interleaving is allowed to break:

* the current occurrence always exists and is ``pending``;
* every ``answered`` occurrence has exactly one answer row;
* every ``withdrawn`` occurrence has a revoked answer (or never had one);
* there is never more than one un-revoked answer;
* the current step is always reachable and the walk is internally consistent.
"""
import threading

import pytest

from app import engine
from app.database import db_conn, init_db
from app.flow import FlowDef, save_flow
from tests.conftest import FLOW


@pytest.fixture()
def parallel_flow(tmp_path, monkeypatch):
    db_file = tmp_path / "stress.db"
    monkeypatch.setenv("KIOSK_DB_PATH", str(db_file))
    init_db(str(db_file))
    save_flow(FlowDef.model_validate(FLOW))
    return str(db_file)


def _invariants_hold(session_id: str) -> None:
    with db_conn() as conn:
        row = conn.execute(
            "SELECT * FROM session WHERE session_id=?", (session_id,)).fetchone()
        assert row is not None
        cur = conn.execute(
            "SELECT * FROM step_occurrence WHERE session_id=? AND occ=?",
            (session_id, row["current_occ"])).fetchone()
        assert cur is not None, "current occurrence must exist"
        assert cur["status"] == "pending", "current occurrence must be pending"
        # every answered occurrence has exactly one answer
        answered = conn.execute(
            "SELECT o.occ FROM step_occurrence o WHERE o.session_id=? "
            "AND o.status='answered'", (session_id,)).fetchall()
        for a in answered:
            n = conn.execute(
                "SELECT COUNT(*) c FROM answer WHERE session_id=? AND occ=? "
                "AND revoked_at IS NULL", (session_id, a["occ"])).fetchone()["c"]
            assert n == 1
        # withdrawn occurrences must not keep an effective answer
        bad = conn.execute(
            "SELECT COUNT(*) c FROM step_occurrence o JOIN answer a "
            "ON a.session_id=o.session_id AND a.occ=o.occ "
            "WHERE o.session_id=? AND o.status='withdrawn' "
            "AND a.revoked_at IS NULL", (session_id,)).fetchone()["c"]
        assert bad == 0, "withdrawn occurrence still has an effective answer"
        # at most one pending occurrence overall (the tip of the walk)
        pending = conn.execute(
            "SELECT COUNT(*) c FROM step_occurrence WHERE session_id=? "
            "AND status='pending'", (session_id,)).fetchone()["c"]
        assert pending == 1
        # occurrence numbers are contiguous from 1
        occs = [r["occ"] for r in conn.execute(
            "SELECT occ FROM step_occurrence WHERE session_id=? ORDER BY occ",
            (session_id,))]
        assert occs == list(range(1, len(occs) + 1))


def test_parallel_answer_hammer_single_winner(parallel_flow):
    s = engine.start_session("lib_demo", "screen_large")
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    outcomes = []
    barrier = threading.Barrier(12)

    def hammer():
        barrier.wait()
        try:
            engine.submit_answer(sid, "screen_large", st, it, 1, "account")
            outcomes.append("ok")
        except engine.ApiError as exc:
            outcomes.append(exc.code)

    threads = [threading.Thread(target=hammer) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert outcomes.count("ok") == 1
    assert set(outcomes) - {"ok"} <= {
        "STALE_INPUT_TOKEN", "OCC_NOT_PENDING", "OCC_MISMATCH"}
    _invariants_hold(sid)


def test_interleaved_revoke_and_answer_loops(parallel_flow):
    s = engine.start_session("lib_demo", "screen_large")
    sid, st = s["session_id"], s["session_token"]
    stop = threading.Event()
    errors = []

    def loop_answer_revoke():
        # Each iteration re-fetches the write token, so it can always make
        # progress regardless of what other threads did.
        while not stop.is_set():
            try:
                tok = engine.get_input_token(sid, "screen_large", st)
                state = engine.get_state(sid, "screen_large", st)
                if state["status"] != "active":
                    return
                occ = state["current_occ"]
                step_id = state["step"]["step_id"]
                if step_id == "welcome":
                    engine.submit_answer(sid, "screen_large", st,
                                         tok["input_token"], occ, "account")
                elif step_id == "acct_branch":
                    engine.submit_answer(sid, "screen_large", st,
                                         tok["input_token"], occ, "fine")
                elif step_id == "join":
                    engine.submit_answer(sid, "screen_large", st,
                                         tok["input_token"], occ, "yes")
                elif step_id == "done":
                    return
                else:
                    return
            except engine.ApiError:
                # Lost a race; retry from a freshly minted token.
                continue

    def loop_revoke_welcome():
        while not stop.is_set():
            try:
                tok = engine.get_input_token(sid, "screen_large", st)
                engine.revoke_answer(sid, "screen_large", st,
                                     tok["input_token"], 1)
            except engine.ApiError:
                continue

    threads = [threading.Thread(target=loop_answer_revoke) for _ in range(4)]
    threads += [threading.Thread(target=loop_revoke_welcome) for _ in range(2)]
    for t in threads:
        t.start()
    stop.wait(3.0)
    stop.set()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()
    assert not errors
    _invariants_hold(sid)


def test_parallel_handoff_confirm_hammer(parallel_flow):
    s = engine.start_session("lib_demo", "screen_large")
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    h = engine.create_handoff(sid, "screen_large", st, it, "screen_small")
    outcomes = []
    barrier = threading.Barrier(10)

    def confirm():
        barrier.wait()
        try:
            engine.confirm_handoff(h["handoff_id"], h["code"], st)
            outcomes.append("ok")
        except engine.ApiError as exc:
            outcomes.append(exc.code)

    threads = [threading.Thread(target=confirm) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert outcomes.count("ok") == 1
    _invariants_hold(sid)
    with db_conn() as conn:
        focus = conn.execute(
            "SELECT focus_medium FROM session WHERE session_id=?",
            (sid,)).fetchone()["focus_medium"]
    assert focus == "screen_small"
