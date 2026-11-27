from .conftest import auth


def _start(client, medium="screen_large"):
    return client.post("/api/sessions",
                       json={"flow_id": "lib_demo",
                             "medium_id": medium}).json()


def _answer(client, sid, st, it, occ, value, medium="screen_large"):
    r = client.post(f"/api/sessions/{sid}/answers",
                    headers=auth(medium, st, it),
                    json={"occ": occ, "value": value})
    assert r.status_code == 201, r.text
    return r.json()


def test_revoke_prunes_downstream_but_keeps_shared_confirmation(client):
    s = _start(client, medium="braille_keyboard")
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    # occ1 welcome -> book ; occ2 id_ask -> ok ; occ3 book_branch -> fic
    b = _answer(client, sid, st, it, 1, "book", medium="braille_keyboard")
    b = _answer(client, sid, st, b["input_token"], 2, "ok",
                medium="braille_keyboard")
    b = _answer(client, sid, st, b["input_token"], 3, "fic",
                medium="braille_keyboard")
    # currently occ4 = join
    assert b["current_occ"] == 4
    assert b["step"]["step_id"] == "join"

    # revoke the answer at occ2 (id_ask): occ2..occ3 withdrawn, occ1 kept
    r = client.post(f"/api/sessions/{sid}/revocations",
                    headers=auth("braille_keyboard", st, b["input_token"]),
                    json={"occ": 2})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["current_occ"] == 5            # fresh occurrence number
    assert body["step"]["step_id"] == "id_ask"
    statuses = {p["occ"]: p["status"] for p in body["progress"]}
    assert statuses[1] == "answered"           # shared earlier confirmation kept
    assert statuses[2] == "withdrawn"
    assert statuses[3] == "withdrawn"
    assert statuses[4] == "withdrawn"
    assert statuses[5] == "pending"
    # revoked answer retains audit record with revoked flag
    ans2 = next(p for p in body["progress"] if p["occ"] == 2)
    assert ans2["answer"]["revoked"] is True
    assert ans2["answer"]["revoked_at"] is not None


def test_reconverging_on_same_step_still_requires_new_answer(client):
    s = _start(client, medium="braille_keyboard")
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    b = _answer(client, sid, st, it, 1, "book", medium="braille_keyboard")
    b = _answer(client, sid, st, b["input_token"], 2, "ok",
                medium="braille_keyboard")
    b = _answer(client, sid, st, b["input_token"], 3, "fic",
                medium="braille_keyboard")
    assert b["step"]["step_id"] == "join"  # occ4
    # revoke join's *upstream* answer at occ3 -> re-enter book_branch
    r = client.post(f"/api/sessions/{sid}/revocations",
                    headers=auth("braille_keyboard", st, b["input_token"]),
                    json={"occ": 3})
    assert r.status_code == 201
    assert r.json()["step"]["step_id"] == "book_branch"
    assert r.json()["current_occ"] == 5
    # walk again through the same steps -> join reappears as a NEW occurrence
    b2 = _answer(client, sid, st, r.json()["input_token"], 5, "fic",
                 medium="braille_keyboard")
    assert b2["step"]["step_id"] == "join"
    assert b2["current_occ"] == 6
    # and its answer must be given again; old occ4 stays withdrawn
    statuses = {p["occ"]: p["status"] for p in b2["progress"]}
    assert statuses[4] == "withdrawn"
    assert statuses[6] == "pending"


def test_revoke_can_repeat_until_end(client):
    s = _start(client)
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    # "account" stays on the fully parallel branch (no private step)
    b = _answer(client, sid, st, it, 1, "account")
    assert b["step"]["step_id"] == "acct_branch"
    # revoke occ1, answer again, revoke again
    r = client.post(f"/api/sessions/{sid}/revocations",
                    headers=auth("screen_large", st, b["input_token"]),
                    json={"occ": 1})
    assert r.status_code == 201
    assert r.json()["current_occ"] == 3
    b = _answer(client, sid, st, r.json()["input_token"], 3, "account")
    assert b["step"]["step_id"] == "acct_branch"
    r = client.post(f"/api/sessions/{sid}/revocations",
                    headers=auth("screen_large", st, b["input_token"]),
                    json={"occ": 3})
    assert r.status_code == 201
    assert r.json()["current_occ"] == 5
    assert r.json()["step"]["step_id"] == "welcome"
    # cannot revoke an already revoked answer
    r2 = client.post(f"/api/sessions/{sid}/revocations",
                     headers=auth("screen_large", st,
                                  r.json()["input_token"]),
                     json={"occ": 1})
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "ANSWER_ALREADY_REVOKED"


def test_revoke_unknown_occ_404(client):
    s = _start(client)
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    r = client.post(f"/api/sessions/{sid}/revocations",
                    headers=auth("screen_large", st, it), json={"occ": 99})
    assert r.status_code == 404


def test_revoke_private_answer_requires_private_capable_focus(client):
    s = _start(client, medium="braille_keyboard")
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    b = _answer(client, sid, st, it, 1, "book", medium="braille_keyboard")
    b = _answer(client, sid, st, b["input_token"], 2, "ok",
                medium="braille_keyboard")
    # handoff to a public screen at the (now parallel) book_branch step
    h = client.post(f"/api/sessions/{sid}/handoffs",
                    headers=auth("braille_keyboard", st, b["input_token"]),
                    json={"to_medium_id": "screen_large"}).json()
    c = client.post("/api/handoffs/confirm", headers=auth("x", st),
                    json={"handoff_id": h["handoff_id"], "code": h["code"]})
    assert c.status_code == 200
    # public focus may not withdraw the private answer at occ2
    r = client.post(f"/api/sessions/{sid}/revocations",
                    headers=auth("screen_large", st,
                                 c.json()["input_token"]),
                    json={"occ": 2})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "MEDIUM_NOT_CAPABLE"
    # revoking a parallel answer is fine
    r = client.post(f"/api/sessions/{sid}/revocations",
                    headers=auth("screen_large", st,
                                 c.json()["input_token"]),
                    json={"occ": 1})
    assert r.status_code == 201


def test_stale_input_token_cannot_revoke_new_occurrence(client):
    s = _start(client)
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    b = _answer(client, sid, st, it, 1, "account")
    fresh = b["input_token"]
    # rotate the input token via a credential reconnect
    rot = client.post(f"/api/sessions/{sid}/input-token",
                      headers=auth("screen_large", st)).json()["input_token"]
    assert rot != fresh
    # late request using the previous token must fail
    r = client.post(f"/api/sessions/{sid}/revocations",
                    headers=auth("screen_large", st, fresh),
                    json={"occ": 1})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "STALE_INPUT_TOKEN"
