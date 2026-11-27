"""Same-visibility rule: prompt, choices, answer values, progress and
receipts all go through one projection filter."""
from .conftest import auth


def _start_on_braille(client):
    r = client.post("/api/sessions",
                    json={"flow_id": "lib_demo", "medium_id": "braille_keyboard"})
    assert r.status_code == 201
    return r.json()


def test_private_step_hidden_from_public_medium(client):
    s = _start_on_braille(client)
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    # answer welcome -> id_ask (private)
    r = client.post(f"/api/sessions/{sid}/answers",
                    headers=auth("braille_keyboard", st, it),
                    json={"occ": 1, "value": "book"})
    assert r.status_code == 201
    assert r.json()["step"]["visibility"] == "private"

    # large screen, no credential: redacted view
    pub = client.get(f"/api/sessions/{sid}",
                     headers=auth("screen_large")).json()
    assert pub["step"]["kind"] == "private_step"
    assert "prompt" not in pub["step"]
    assert "step_id" not in pub["step"]
    assert pub["step"]["requires_private_capable_medium"] is True
    # progress: private entry redacted, parallel entry public
    kinds = [(p.get("kind"), p.get("visibility")) for p in pub["progress"]]
    assert ("private_step", "private") in kinds
    welcome = [p for p in pub["progress"] if p.get("step_id") == "welcome"]
    assert len(welcome) == 1
    # answer value must never leak into the public progress entry
    assert "answer" not in welcome[0]


def test_even_focus_without_token_gets_redacted(client):
    s = _start_on_braille(client)
    sid = s["session_id"]
    client.post(f"/api/sessions/{sid}/answers",
                headers=auth("braille_keyboard", s["session_token"],
                             s["input_token"]),
                json={"occ": 1, "value": "book"})
    # correct medium but no session token -> still public projection
    view = client.get(f"/api/sessions/{sid}",
                      headers=auth("braille_keyboard")).json()
    assert view["step"]["kind"] == "private_step"


def test_full_view_includes_private_content_and_answers(client):
    s = _start_on_braille(client)
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    client.post(f"/api/sessions/{sid}/answers",
                headers=auth("braille_keyboard", st, it),
                json={"occ": 1, "value": "book"})
    view = client.get(f"/api/sessions/{sid}",
                      headers=auth("braille_keyboard", st)).json()
    assert view["step"]["step_id"] == "id_ask"
    assert view["step"]["prompt"] == "Enter your private ID"
    first = view["progress"][0]
    assert first["answer"]["value"] == "book"
    assert first["answer"]["label"] == "Borrow a book"


def test_handoff_payload_has_no_private_material(client):
    s = _start_on_braille(client)
    sid, st, it = s["session_id"], s["session_token"], s["input_token"]
    client.post(f"/api/sessions/{sid}/answers",
                headers=auth("braille_keyboard", st, it),
                json={"occ": 1, "value": "book"})
    r = client.post(f"/api/sessions/{sid}/handoffs",
                    headers=auth("braille_keyboard", st,
                                 _latest_input(client, sid, st,
                                               "braille_keyboard")),
                    json={"to_medium_id": "screen_small"})
    body = r.json()
    text = str(body)
    assert "id_ask" not in text
    assert "Enter your private ID" not in text
    assert set(body) >= {"handoff_id", "code", "session_id", "occ",
                         "expires_at"}


def _latest_input(client, sid, st, medium):
    r = client.post(f"/api/sessions/{sid}/input-token",
                    headers=auth(medium, st))
    assert r.status_code == 200, r.text
    return r.json()["input_token"]
