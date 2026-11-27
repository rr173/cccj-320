from .conftest import auth
from .test_revocation import _answer


def _walk_to_terminal(client, medium="screen_large", choice="account"):
    """Walk the fully parallel account branch by default (3 answers)."""
    s = client.post("/api/sessions",
                    json={"flow_id": "lib_demo", "medium_id": medium}).json()
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    b = _answer(client, sid, st, it, 1, choice, medium=medium)
    b = _answer(client, sid, st, b["input_token"], b["current_occ"], "fine",
                medium=medium)
    b = _answer(client, sid, st, b["input_token"], b["current_occ"], "yes",
                medium=medium)
    assert b["step"]["terminal"] is True
    return sid, st, b


def test_end_only_on_terminal_and_by_current_focus_occ(client):
    s = client.post("/api/sessions",
                    json={"flow_id": "lib_demo",
                          "medium_id": "screen_large"}).json()
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    # cannot end on a non-terminal step
    r = client.post(f"/api/sessions/{sid}/end",
                    headers=auth("screen_large", st, it), json={"occ": 1})
    assert r.status_code == 422
    # non-focus medium cannot end
    r = client.post(f"/api/sessions/{sid}/end",
                    headers=auth("screen_small", st, it), json={"occ": 1})
    assert r.status_code == 409
    sid2, st2, b = _walk_to_terminal(client)
    # wrong occurrence rejected
    r = client.post(f"/api/sessions/{sid2}/end",
                    headers=auth("screen_large", st2, b["input_token"]),
                    json={"occ": b["current_occ"] - 1})
    assert r.status_code == 409
    # correct end
    r = client.post(f"/api/sessions/{sid2}/end",
                    headers=auth("screen_large", st2, b["input_token"]),
                    json={"occ": b["current_occ"]})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ended"
    assert body["public_end_marker"]["status"] == "completed"
    assert body["private_end_receipt"]["effective_answers"] == 3


def test_after_end_public_sees_only_marker_private_needs_credential(client):
    sid, st, b = _walk_to_terminal(client)
    client.post(f"/api/sessions/{sid}/end",
                headers=auth("screen_large", st, b["input_token"]),
                json={"occ": b["current_occ"]})
    # public medium: marker only, no private receipt
    pub = client.get(f"/api/sessions/{sid}",
                     headers=auth("screen_small")).json()
    assert pub["status"] == "ended"
    assert pub["public_end_marker"]["status"] == "completed"
    assert "private_end_receipt" not in pub
    # credential reconnect on any medium can view the receipt
    priv = client.get(f"/api/sessions/{sid}",
                      headers=auth("screen_small", st)).json()
    assert priv["private_end_receipt"]["terminal_step_id"] == "done"
    # no writes after end
    r = client.post(f"/api/sessions/{sid}/answers",
                    headers=auth("screen_large", st, b["input_token"]),
                    json={"occ": 1, "value": "book"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "SESSION_ENDED"


def test_answer_rejects_unknown_value_and_wrong_occ(client):
    s = client.post("/api/sessions",
                    json={"flow_id": "lib_demo",
                          "medium_id": "screen_large"}).json()
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    r = client.post(f"/api/sessions/{sid}/answers",
                    headers=auth("screen_large", st, it),
                    json={"occ": 1, "value": "nonsense"})
    assert r.status_code == 422
    r = client.post(f"/api/sessions/{sid}/answers",
                    headers=auth("screen_large", st, it),
                    json={"occ": 7, "value": "book"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "OCC_MISMATCH"
    r = client.post(f"/api/sessions/{sid}/answers",
                    headers=auth("screen_large", st, "bogus"),
                    json={"occ": 1, "value": "book"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "STALE_INPUT_TOKEN"


def test_public_medium_blocked_from_entering_private_step(client):
    s = client.post("/api/sessions",
                    json={"flow_id": "lib_demo",
                          "medium_id": "screen_large"}).json()
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    # "book" leads into the private id_ask step: confirmation is refused
    r = client.post(f"/api/sessions/{sid}/answers",
                    headers=auth("screen_large", st, it),
                    json={"occ": 1, "value": "book"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "MEDIUM_NOT_CAPABLE"
    # nothing moved: still on welcome, occ 1
    state = client.get(f"/api/sessions/{sid}",
                       headers=auth("screen_large", st)).json()
    assert state["current_occ"] == 1
    assert state["step"]["step_id"] == "welcome"
    # the same token remains usable to pick the parallel branch instead
    r = client.post(f"/api/sessions/{sid}/answers",
                    headers=auth("screen_large", st, it),
                    json={"occ": 1, "value": "account"})
    assert r.status_code == 201
    assert r.json()["step"]["step_id"] == "acct_branch"


def test_missing_required_headers_rejected(client):
    r = client.post("/api/sessions",
                    json={"flow_id": "lib_demo",
                          "medium_id": "screen_large"})
    sid = r.json()["session_id"]
    r = client.get(f"/api/sessions/{sid}")  # no X-Medium-Id
    assert r.status_code == 422
