"""Concurrent and late-arriving requests.

All mutating endpoints take a writer lock inside BEGIN IMMEDIATE, so races
resolve into a deterministic winner; losers get 409 and never corrupt state.
"""
import threading

from .conftest import auth


def test_concurrent_answers_only_one_wins(client):
    s = client.post("/api/sessions",
                    json={"flow_id": "lib_demo",
                          "medium_id": "screen_large"}).json()
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    results = []
    barrier = threading.Barrier(2)

    def worker():
        barrier.wait()
        r = client.post(f"/api/sessions/{sid}/answers",
                        headers=auth("screen_large", st, it),
                        json={"occ": 1, "value": "account"})
        results.append((r.status_code, r.json()))

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start(); t2.start(); t1.join(); t2.join()

    codes = sorted(c for c, _ in results)
    assert codes == [201, 409]
    loser = next(b for c, b in results if c == 409)
    assert loser["error"]["code"] in {"OCC_NOT_PENDING", "STALE_INPUT_TOKEN",
                                      "OCC_MISMATCH"}
    state = client.get(f"/api/sessions/{sid}",
                       headers=auth("screen_large", st)).json()
    assert state["current_occ"] == 2
    answered = [p for p in state["progress"] if p["status"] == "answered"]
    assert len(answered) == 1


def test_concurrent_handoff_confirmations_single_transfer(client):
    s = client.post("/api/sessions",
                    json={"flow_id": "lib_demo",
                          "medium_id": "screen_large"}).json()
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    h = client.post(f"/api/sessions/{sid}/handoffs",
                    headers=auth("screen_large", st, it),
                    json={"to_medium_id": "screen_small"}).json()
    results = []
    barrier = threading.Barrier(2)

    def worker():
        barrier.wait()
        r = client.post("/api/handoffs/confirm", headers=auth("x", st),
                        json={"handoff_id": h["handoff_id"],
                              "code": h["code"]})
        results.append(r.status_code)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start(); t2.start(); t1.join(); t2.join()
    assert sorted(results) == [200, 410]
    state = client.get(f"/api/sessions/{sid}",
                       headers=auth("screen_small", st)).json()
    assert state["focus_medium"] == "screen_small"


def test_late_answer_from_old_focus_after_handoff_rejected(client):
    s = client.post("/api/sessions",
                    json={"flow_id": "lib_demo",
                          "medium_id": "screen_large"}).json()
    sid, st, old_it = s["session_id"], s["session_token"], s["input_token"]
    h = client.post(f"/api/sessions/{sid}/handoffs",
                    headers=auth("screen_large", st, old_it),
                    json={"to_medium_id": "screen_small"}).json()
    confirmed = client.post(
        "/api/handoffs/confirm", headers=auth("x", st),
        json={"handoff_id": h["handoff_id"], "code": h["code"]}).json()
    new_it = confirmed["input_token"]
    # old medium, old token: rejected (no longer focus)
    r = client.post(f"/api/sessions/{sid}/answers",
                    headers=auth("screen_large", st, old_it),
                    json={"occ": 1, "value": "account"})
    assert r.status_code == 409
    # even presenting the new token on the old medium fails focus check
    r = client.post(f"/api/sessions/{sid}/answers",
                    headers=auth("screen_large", st, new_it),
                    json={"occ": 1, "value": "account"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "NOT_FOCUS"
    # new focus works
    r = client.post(f"/api/sessions/{sid}/answers",
                    headers=auth("screen_small", st, new_it),
                    json={"occ": 1, "value": "account"})
    assert r.status_code == 201


def test_duplicate_answer_cannot_double_submit(client):
    s = client.post("/api/sessions",
                    json={"flow_id": "lib_demo",
                          "medium_id": "screen_large"}).json()
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    r1 = client.post(f"/api/sessions/{sid}/answers",
                     headers=auth("screen_large", st, it),
                     json={"occ": 1, "value": "account"})
    assert r1.status_code == 201
    # exact replay of the same request
    r2 = client.post(f"/api/sessions/{sid}/answers",
                     headers=auth("screen_large", st, it),
                     json={"occ": 1, "value": "account"})
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "STALE_INPUT_TOKEN"
