import os
import tempfile

import pytest

# Fresh DB per test run, configured before the app package is imported.
_TMP = tempfile.NamedTemporaryFile(prefix="kiosk-test-", suffix=".db",
                                   delete=False)
_TMP.close()
os.environ["KIOSK_DB_PATH"] = _TMP.name
os.environ.setdefault("KIOSK_HANDOFF_TTL", "1")  # short expiry for tests

from fastapi.testclient import TestClient  # noqa: E402

from app.database import init_db  # noqa: E402
from app.main import create_app  # noqa: E402

FLOW = {
    "flow_id": "lib_demo",
    "start_step_id": "welcome",
    "steps": [
        {"step_id": "welcome", "title": "Welcome", "prompt": "Choose service",
         "visibility": "parallel", "terminal": False,
         "choices": [
             {"value": "book", "label": "Borrow a book"},
             {"value": "account", "label": "Account services"}]},
        {"step_id": "id_ask", "title": "Identity",
         "prompt": "Enter your private ID", "visibility": "private",
         "terminal": False,
         "choices": [{"value": "ok", "label": "Confirmed"}]},
        {"step_id": "book_branch", "title": "Book branch",
         "prompt": "Pick a section", "visibility": "parallel",
         "terminal": False,
         "choices": [{"value": "fic", "label": "Fiction"}]},
        {"step_id": "acct_branch", "title": "Account branch",
         "prompt": "Pick an account action", "visibility": "parallel",
         "terminal": False,
         "choices": [{"value": "fine", "label": "Pay a fine"}]},
        {"step_id": "join", "title": "Summary", "prompt": "Confirm summary",
         "visibility": "parallel", "terminal": False,
         "choices": [{"value": "yes", "label": "Confirm"}]},
        {"step_id": "done", "title": "Done", "prompt": "All finished",
         "visibility": "parallel", "terminal": True, "choices": []},
    ],
    "edges": [
        {"from": "welcome", "on_value": "book", "target": "id_ask"},
        {"from": "welcome", "on_value": "account", "target": "acct_branch"},
        {"from": "id_ask", "on_value": "ok", "target": "book_branch"},
        {"from": "book_branch", "on_value": "fic", "target": "join"},
        {"from": "acct_branch", "on_value": "fine", "target": "join"},
        {"from": "join", "on_value": "yes", "target": "done"},
    ],
}


@pytest.fixture(scope="session")
def client():
    if os.path.exists(_TMP.name):
        os.remove(_TMP.name)
    init_db(_TMP.name)
    app = create_app()
    with TestClient(app) as c:
        r = c.post("/api/admin/flows", json=FLOW)
        assert r.status_code == 201, r.text
        yield c
    for suffix in ("", "-wal", "-shm"):
        p = _TMP.name + suffix
        if os.path.exists(p):
            os.remove(p)


def auth(medium_id, session_token=None, input_token=None):
    headers = {"X-Medium-Id": medium_id}
    if session_token is not None:
        headers["X-Session-Token"] = session_token
    if input_token is not None:
        headers["X-Input-Token"] = input_token
    return headers
