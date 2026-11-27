import time

from .conftest import auth


def _start(client, medium="screen_large"):
    r = client.post("/api/sessions",
                    json={"flow_id": "lib_demo", "medium_id": medium})
    assert r.status_code == 201
    return r.json()


def test_handoff_keeps_focus_on_old_medium_until_confirmed(client):
    s = _start(client)
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    r = client.post(f"/api/sessions/{sid}/handoffs",
                    headers=auth("screen_large", st, it),
                    json={"to_medium_id": "screen_small"})
    assert r.status_code == 201
    h = r.json()

    # old focus still fully functional
    r2 = client.post(f"/api/sessions/{sid}/answers",
                     headers=auth("screen_large", st, it),
                     json={"occ": h["occ"], "value": "account"})
    assert r2.status_code == 201

    # the confirmation now targets a stale occurrence -> rejected
    r3 = client.post("/api/handoffs/confirm",
                     headers=auth("unused", st),
                     json={"handoff_id": h["handoff_id"], "code": h["code"]})
    assert r3.status_code == 409
    assert r3.json()["error"]["code"] == "OCC_MOVED"

    state = client.get(f"/api/sessions/{sid}",
                       headers=auth("screen_large", st)).json()
    assert state["focus_medium"] == "screen_large"
    receipt = client.get(f"/api/handoffs/{h['handoff_id']}/receipt",
                         headers=auth("x", st)).json()
    assert receipt["status"] == "superseded"


def test_confirmed_handoff_moves_focus_and_rotates_token(client):
    s = _start(client)
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    h = client.post(f"/api/sessions/{sid}/handoffs",
                    headers=auth("screen_large", st, it),
                    json={"to_medium_id": "screen_small"}).json()
    # confirmation request carries no step data
    r = client.post("/api/handoffs/confirm", headers=auth("x", st),
                    json={"handoff_id": h["handoff_id"], "code": h["code"]})
    assert r.status_code == 200
    body = r.json()
    assert body["focus_medium"] == "screen_small"
    new_input = body["input_token"]
    assert new_input != it

    # old medium's input token can no longer write
    r = client.post(f"/api/sessions/{sid}/answers",
                    headers=auth("screen_large", st, it),
                    json={"occ": 1, "value": "account"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "NOT_FOCUS"

    # new focus writes with its fresh token
    r = client.post(f"/api/sessions/{sid}/answers",
                    headers=auth("screen_small", st, new_input),
                    json={"occ": 1, "value": "account"})
    assert r.status_code == 201


def test_wrong_code_rejected_and_focus_unchanged(client):
    s = _start(client)
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    h = client.post(f"/api/sessions/{sid}/handoffs",
                    headers=auth("screen_large", st, it),
                    json={"to_medium_id": "screen_small"}).json()
    r = client.post("/api/handoffs/confirm", headers=auth("x", st),
                    json={"handoff_id": h["handoff_id"], "code": "wrong-code"})
    assert r.status_code == 403
    # correct code still works afterwards
    r = client.post("/api/handoffs/confirm", headers=auth("x", st),
                    json={"handoff_id": h["handoff_id"], "code": h["code"]})
    assert r.status_code == 200


def test_expired_handoff_returns_timeout_receipt_and_old_focus_works(client):
    s = _start(client)
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    h = client.post(f"/api/sessions/{sid}/handoffs",
                    headers=auth("screen_large", st, it),
                    json={"to_medium_id": "screen_small"}).json()
    time.sleep(1.2)
    r = client.post("/api/handoffs/confirm", headers=auth("x", st),
                    json={"handoff_id": h["handoff_id"], "code": h["code"]})
    assert r.status_code == 410
    assert r.json()["error"]["code"] == "HANDOFF_EXPIRED"
    receipt = client.get(f"/api/handoffs/{h['handoff_id']}/receipt",
                         headers=auth("x", st)).json()
    assert receipt["status"] == "expired"
    # old focus untouched: same input token still valid
    r = client.post(f"/api/sessions/{sid}/answers",
                    headers=auth("screen_large", st, it),
                    json={"occ": 1, "value": "account"})
    assert r.status_code == 201


def test_incapable_target_cannot_take_private_focus(client):
    s = _start(client, medium="braille_keyboard")
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    r = client.post(f"/api/sessions/{sid}/answers",
                    headers=auth("braille_keyboard", st, it),
                    json={"occ": 1, "value": "book"})
    assert r.status_code == 201
    it = r.json()["input_token"]
    # now on private step id_ask; handoff to a public screen
    h = client.post(f"/api/sessions/{sid}/handoffs",
                    headers=auth("braille_keyboard", st, it),
                    json={"to_medium_id": "screen_large"}).json()
    r = client.post("/api/handoffs/confirm", headers=auth("x", st),
                    json={"handoff_id": h["handoff_id"], "code": h["code"]})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "TARGET_NOT_CAPABLE"
    # focus stays with braille, which keeps working
    state = client.get(f"/api/sessions/{sid}",
                       headers=auth("braille_keyboard", st)).json()
    assert state["focus_medium"] == "braille_keyboard"
    r = client.post(f"/api/sessions/{sid}/answers",
                    headers=auth("braille_keyboard", st, it),
                    json={"occ": 2, "value": "ok"})
    assert r.status_code == 201

    # user can still pick another capable medium (braille kiosk 7)
    client.post("/api/admin/media", json={
        "medium_id": "bk2", "kind": "braille", "private_capable": True})
    h2 = client.post(f"/api/sessions/{sid}/handoffs",
                     headers=auth("braille_keyboard", st,
                                  r.json()["input_token"]),
                     json={"to_medium_id": "bk2"}).json()
    r = client.post("/api/handoffs/confirm", headers=auth("x", st),
                    json={"handoff_id": h2["handoff_id"], "code": h2["code"]})
    assert r.status_code == 200
    assert r.json()["focus_medium"] == "bk2"
    # first handoff got superseded by the second
    receipt = client.get(f"/api/handoffs/{h['handoff_id']}/receipt",
                         headers=auth("x", st)).json()
    assert receipt["status"] == "superseded"


def test_bad_session_token_cannot_confirm(client):
    s = _start(client)
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    h = client.post(f"/api/sessions/{sid}/handoffs",
                    headers=auth("screen_large", st, it),
                    json={"to_medium_id": "screen_small"}).json()
    r = client.post("/api/handoffs/confirm",
                    headers=auth("x", "forged-token"),
                    json={"handoff_id": h["handoff_id"], "code": h["code"]})
    assert r.status_code == 401


def test_cannot_start_private_flow_on_public_medium(client):
    # craft a flow whose start step is private
    flow = {
        "flow_id": "priv_start", "start_step_id": "p",
        "steps": [
            {"step_id": "p", "title": "P", "prompt": "secret",
             "visibility": "private",
             "choices": [{"value": "go", "label": "Go"}]},
            {"step_id": "t", "title": "T", "prompt": "end",
             "visibility": "parallel", "terminal": True, "choices": []},
        ],
        "edges": [{"from": "p", "on_value": "go", "target": "t"}],
    }
    assert client.post("/api/admin/flows", json=flow).status_code == 201
    r = client.post("/api/sessions",
                    json={"flow_id": "priv_start",
                          "medium_id": "screen_large"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "MEDIUM_NOT_CAPABLE"
    r = client.post("/api/sessions",
                    json={"flow_id": "priv_start",
                          "medium_id": "braille_keyboard"})
    assert r.status_code == 201
