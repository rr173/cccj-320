import pytest

from app.flow import FlowDef


def test_seeded_media(client):
    r = client.get("/api/media")
    assert r.status_code == 200
    media = {m["medium_id"]: m for m in r.json()}
    assert media["screen_large"]["private_capable"] is False
    assert media["screen_small"]["private_capable"] is False
    assert media["braille_keyboard"]["private_capable"] is True


def test_register_custom_medium(client):
    r = client.post("/api/admin/media", json={
        "medium_id": "kiosk_7_braille", "kind": "braille",
        "private_capable": True})
    assert r.status_code == 201
    r = client.get("/api/media")
    assert any(m["medium_id"] == "kiosk_7_braille" for m in r.json())


def _base_flow():
    return {
        "flow_id": "fv", "start_step_id": "a",
        "steps": [
            {"step_id": "a", "title": "A", "prompt": "p",
             "visibility": "parallel",
             "choices": [{"value": "x", "label": "X"}]},
            {"step_id": "b", "title": "B", "prompt": "p",
             "visibility": "private", "terminal": True, "choices": []},
        ],
        "edges": [{"from": "a", "on_value": "x", "target": "b"}],
    }


def test_valid_flow_accepted(client):
    r = client.post("/api/admin/flows", json=_base_flow())
    assert r.status_code == 201


def test_unknown_start_rejected(client):
    f = _base_flow()
    f["start_step_id"] = "nope"
    r = client.post("/api/admin/flows", json=f)
    assert r.status_code == 422 or r.status_code == 400


def test_edge_guard_must_match_choice(client):
    f = _base_flow()
    f["edges"][0]["on_value"] = "not-a-choice"
    with pytest.raises(Exception):
        FlowDef.model_validate(f).validate_graph()


def test_duplicate_guard_rejected():
    f = _base_flow()
    f["edges"].append({"from": "a", "on_value": "x", "target": "b"})
    with pytest.raises(ValueError, match="duplicate edge guard"):
        FlowDef.model_validate(f).validate_graph()


def test_choice_without_edge_rejected():
    f = _base_flow()
    f["steps"][0]["choices"].append({"value": "y", "label": "Y"})
    with pytest.raises(ValueError, match="has no edge"):
        FlowDef.model_validate(f).validate_graph()


def test_unreachable_step_rejected():
    f = _base_flow()
    f["steps"].append({"step_id": "ghost", "title": "G", "prompt": "p",
                       "visibility": "parallel", "terminal": True,
                       "choices": []})
    with pytest.raises(ValueError, match="unreachable"):
        FlowDef.model_validate(f).validate_graph()


def test_terminal_with_outgoing_edge_rejected():
    f = _base_flow()
    f["steps"].append({"step_id": "c", "title": "C", "prompt": "p",
                       "visibility": "parallel", "terminal": True,
                       "choices": []})
    f["edges"].append({"from": "a", "on_value": "x", "target": "c"})
    # b becomes unreachable; remove it instead and make b->c
    f["steps"] = [s for s in f["steps"] if s["step_id"] != "b"]
    f["edges"] = [{"from": "a", "on_value": "x", "target": "c"}]
    f["steps"][1]["choices"] = [{"value": "z", "label": "Z"}]
    f["steps"][1]["terminal"] = False
    f["edges"].append({"from": "c", "on_value": "z", "target": "c"})
    with pytest.raises(ValueError, match="terminal step"):
        FlowDef.model_validate(f).validate_graph()


def test_extra_field_forbidden(client):
    r = client.post("/api/admin/flows",
                    json={**_base_flow(), "rogue": 1})
    assert r.status_code == 422
