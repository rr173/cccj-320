#!/usr/bin/env python3
"""End-to-end walk through the reservation → pickup flow over HTTP.

Start the server first:

    uvicorn app.main:app --reload

Then run this script (it uses the example flow registered below):

    python examples/reservation_pickup_demo.py

It prints every request/response pair so the whole lifecycle is visible:
staff catalogue setup, two readers competing for one copy, the second
reader being reassigned when a copy appears, confirmation, and the kiosk
pickup that ends the session and produces a private loan receipt.
"""
from __future__ import annotations

import json
import pprint
import sys

import httpx

BASE = "http://127.0.0.1:8000/api"
FLOW_PATH = __file__.rsplit("/", 1)[0] + "/library_flow.json"


def show(title, resp, expect=None):
    print(f"\n=== {title}  ->  {resp.status_code} ===")
    try:
        pprint.pprint(resp.json())
    except Exception:
        print(resp.text)
    if expect is not None:
        assert resp.status_code == expect, (
            f"{title}: expected {expect}, got {resp.status_code}")
        return resp
    if resp.status_code >= 400:
        sys.exit(f"aborted: {title}")
    return resp


def main() -> None:
    c = httpx.Client(base_url=BASE, timeout=10)

    show("register flow",
         c.post("/admin/flows", json=json.load(open(FLOW_PATH))))
    show("register branch east",
         c.post("/admin/branches", json={"branch_id": "east", "name": "East"}))
    show("register branch west",
         c.post("/admin/branches", json={"branch_id": "west", "name": "West"}))
    show("bind screen_large to east",
         c.post("/admin/media/screen_large/branch",
                json={"medium_id": "screen_large", "branch_id": "east"}))
    show("register title",
         c.post("/admin/titles", json={"title_id": "dune", "title": "Dune"}))
    show("register one copy at east",
         c.post("/admin/copies",
                json={"item_code": "E-DUNE-1", "title_id": "dune",
                      "branch_id": "east"}))

    # Reader A arrives first, accepts either branch.
    a = c.post("/reservations",
               json={"title_id": "dune",
                     "preferred_branches": ["east", "west"]})
    show("A reserves", a)
    a = a.json()

    # Reader B arrives later and only accepts east.  With copies at both
    # branches, A must be moved to west so both are covered.
    show("register second copy at west",
         c.post("/admin/copies",
                json={"item_code": "W-DUNE-1", "title_id": "dune",
                      "branch_id": "west"}))
    b = c.post("/reservations",
               json={"title_id": "dune", "preferred_branches": ["east"]})
    show("B reserves", b)
    b = b.json()
    show("A's reassigned offer",
         c.get(f"/reservations/{a['reservation_id']}",
               headers={"X-Reservation-Token": a["reservation_token"]}))
    show("B's offer",
         c.get(f"/reservations/{b['reservation_id']}",
               headers={"X-Reservation-Token": b["reservation_token"]}))

    show("A confirms", c.post(
        f"/reservations/{a['reservation_id']}/confirm",
        headers={"X-Reservation-Token": a["reservation_token"]},
        json={"reservation_token": a["reservation_token"]}))

    # Walk a session to a terminal step on the east kiosk.
    s = c.post("/sessions",
               json={"flow_id": "library_demo", "medium_id": "screen_large"})
    show("start session", s)
    s = s.json()
    sid, st, it, occ = (s["session_id"], s["session_token"],
                        s["input_token"], s["current_occ"])
    h = {"X-Medium-Id": "screen_large", "X-Session-Token": st,
         "X-Input-Token": it}
    for value in ("account", "fine", "yes"):
        r = c.post(f"/sessions/{sid}/answers", headers=h,
                   json={"occ": occ, "value": value})
        show(f"answer {value}", r)
        body = r.json()
        h["X-Input-Token"], occ = body["input_token"], body["current_occ"]

    show("end + pickup (fails: A's copy is held for west)",
         c.post(f"/sessions/{sid}/end", headers=h,
                json={"occ": occ, "pickup": {
                    "reservation_id": a["reservation_id"],
                    "reservation_token": a["reservation_token"],
                    "item_code": "W-DUNE-1"}}), expect=409)

    # Confirm B (held at east) and pick up at the east kiosk instead.
    show("B confirms", c.post(
        f"/reservations/{b['reservation_id']}/confirm",
        headers={"X-Reservation-Token": b["reservation_token"]},
        json={"reservation_token": b["reservation_token"]}))
    done = c.post(f"/sessions/{sid}/end", headers=h,
                  json={"occ": occ, "pickup": {
                      "reservation_id": b["reservation_id"],
                      "reservation_token": b["reservation_token"],
                      "item_code": "E-DUNE-1"}})
    show("end + pickup (east)", done)
    receipt = done.json()["private_end_receipt"]["loan_receipt"]
    print("\nBorrowing receipt:", receipt)

    # Public screens must not see the receipt.
    pub = c.get(f"/sessions/{sid}", headers={"X-Medium-Id": "screen_small"})
    assert "private_end_receipt" not in pub.json()
    print("\nPublic projection correctly hides the private receipt.")


if __name__ == "__main__":
    main()
