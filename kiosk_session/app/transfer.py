"""Inter-branch stock transfers in sealed boxes.

Lifecycle
---------
A transfer box is registered by its origin branch with a frozen copy manifest
and a route that is either direct (origin → destination) or relayed through
exactly one transit branch (origin → transit → destination).

    registered ──dispatch──▶ in_transit ──sign──▶ (in_transit | at_destination)
    at_destination ──open(one-shot)──▶ closed          (everything accepted)
                                     └▶ returning      (some copies rejected)
    returning ──dispatch(return leg)──▶ in_transit ──sign──▶ at_origin
    at_origin ──return check-in──▶ closed

Custody and receipts
--------------------
Every physical leg produces a ``transfer_receipt`` when the sending branch
dispatches the sealed box.  The named receiving branch takes custody only by
signing that exact receipt for the whole box; an open receipt means the box
is still the sender's responsibility.  A relay branch only ever forwards a
sealed box — it never opens one.

Stock semantics
---------------
Registration changes nothing: copies stay on the origin shelves and the
manifest alone is recorded.  The first dispatch is all-or-nothing and only
allowed when every packed copy is still available at the origin and the
remaining available copies of every affected title still cover the branch's
live (confirmed, unexpired) holds.  From that moment until the destination
accepts a copy or the origin checks a rejected copy back in, the copy is
``in_transfer`` and belongs to no branch's borrowable stock.  Existing
confirmed reservations keep their branch and deadline.

The destination opens a box exactly once: each manifest copy must be marked
accepted or rejected in the same confirmation.  Accepted copies enter the
destination's borrowable stock; rejected copies stay in the destination's
custody and travel back on a return leg whose receipts the origin checks
before re-entering them into stock.

Concurrency and idempotency
---------------------------
Every operation runs in one ``BEGIN IMMEDIATE`` transaction, so a copy can
never be lent and transferred at once and can never sit in two dispatched
transfers simultaneously.  Already-performed signs, opening results and
return check-ins are stored immutably: a late or repeated request reads the
original receipt/result back and never moves the physical box again.
"""
from __future__ import annotations

import json
import sqlite3

from .database import db_conn
from .engine import _live_holds, _record_stock_event, _sync_title
from .errors import ApiError
from .security import new_token, now_iso

# Box statuses that still have a copy outside every branch's borrowable
# stock.  A copy appearing in any such box cannot be packed or lent elsewhere.
_ACTIVE_BOX_STATUSES = ("registered", "in_transit", "at_destination",
                        "returning", "at_origin")


# --------------------------------------------------------------------------- #
# internal helpers
# --------------------------------------------------------------------------- #


def _require_branch(conn: sqlite3.Connection, branch_id: str) -> None:
    if conn.execute("SELECT 1 FROM branch WHERE branch_id=?",
                    (branch_id,)).fetchone() is None:
        raise ApiError(404, "BRANCH_NOT_FOUND",
                       f"unknown branch {branch_id}")


def _locked_box(conn: sqlite3.Connection, box_code: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM transfer_box WHERE box_code=?", (box_code,)).fetchone()
    if row is None:
        raise ApiError(404, "TRANSFER_BOX_NOT_FOUND",
                       "unknown transfer box")
    return row


def _box_items(conn: sqlite3.Connection, box_code: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM transfer_item WHERE box_code=? ORDER BY item_code",
        (box_code,)).fetchall()


def _latest_receipt(conn: sqlite3.Connection,
                    box_code: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM transfer_receipt WHERE box_code=? "
        "ORDER BY segment_seq DESC LIMIT 1", (box_code,)).fetchone()


def _receipt(conn: sqlite3.Connection, receipt_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM transfer_receipt WHERE receipt_id=?",
        (receipt_id,)).fetchone()


def _copy_in_active_transfer(conn: sqlite3.Connection,
                             item_code: str) -> sqlite3.Row | None:
    """A copy already physically moving in a dispatched transfer.

    Merely *registered* (never dispatched) boxes do not hold the physical
    copy yet, so the same copy may appear on more than one packing manifest;
    the all-or-nothing dispatch gate decides which box actually takes it.
    """
    return conn.execute(
        "SELECT b.box_code, b.status FROM transfer_item i "
        "JOIN transfer_box b ON b.box_code=i.box_code "
        "WHERE i.item_code=? AND b.status IN "
        "('in_transit', 'at_destination', 'returning', 'at_origin') "
        "LIMIT 1", (item_code,)).fetchone()


def _custodian(box: sqlite3.Row,
               latest: sqlite3.Row | None) -> str | None:
    """Who is physically responsible for the box right now."""
    if box["status"] == "registered":
        return box["origin_branch"]
    if latest is None:  # pragma: no cover - dispatched boxes have receipts
        return box["origin_branch"]
    if latest["status"] == "open":
        # Still with the sender until the receiver signs for it.
        return latest["from_branch"]
    return latest["to_branch"]


def _next_action(box: sqlite3.Row,
                 latest: sqlite3.Row | None) -> dict | None:
    """The concrete next step staff must perform, derived from the state."""
    status = box["status"]
    if status == "registered":
        target = box["transit_branch"] or box["destination_branch"]
        return {"action": "dispatch", "actor_branch": box["origin_branch"],
                "to_branch": target}
    if status == "in_transit":
        if latest is None or latest["status"] == "signed":
            # A relay branch holds a sealed box and must forward it.
            return {"action": "dispatch", "actor_branch": _custodian(box, latest),
                    "to_branch": box["destination_branch"]}
        return {"action": "sign_receipt",
                "actor_branch": latest["to_branch"],
                "receipt_id": latest["receipt_id"]}
    if status == "at_destination":
        return {"action": "confirm_unboxing",
                "actor_branch": box["destination_branch"]}
    if status == "returning":
        if latest is not None and latest["status"] == "open":
            return {"action": "sign_receipt",
                    "actor_branch": latest["to_branch"],
                    "receipt_id": latest["receipt_id"]}
        # Return leg already signed: the origin verifies the rejected copies.
        return {"action": "confirm_return",
                "actor_branch": box["origin_branch"]}
    if status == "at_origin":
        return {"action": "confirm_return",
                "actor_branch": box["origin_branch"]}
    return None  # closed


def _receipt_view(row: sqlite3.Row) -> dict:
    return {
        "receipt_id": row["receipt_id"],
        "box_code": row["box_code"],
        "segment_seq": row["segment_seq"],
        "kind": row["kind"],
        "from_branch": row["from_branch"],
        "to_branch": row["to_branch"],
        "status": row["status"],
        "created_at": row["created_at"],
        "signed_at": row["signed_at"],
    }


def _box_view(conn: sqlite3.Connection, box: sqlite3.Row) -> dict:
    items = _box_items(conn, box["box_code"])
    receipts = [
        _receipt_view(r) for r in conn.execute(
            "SELECT * FROM transfer_receipt WHERE box_code=? "
            "ORDER BY segment_seq", (box["box_code"],))]
    # Custody and the next action are derived from the latest receipt row.
    latest_row = _latest_receipt(conn, box["box_code"])

    accepted, rejected, returned = [], [], []
    for it in items:
        entry = {"item_code": it["item_code"], "title_id": it["title_id"]}
        if it["final_outcome"] == "accepted":
            accepted.append(entry)
        elif it["final_outcome"] == "returned":
            returned.append(entry)
        elif it["open_decision"] == "rejected":
            rejected.append(entry)

    payload = {
        "box_code": box["box_code"],
        "origin_branch": box["origin_branch"],
        "destination_branch": box["destination_branch"],
        "transit_branch": box["transit_branch"],
        "status": box["status"],
        "custodian_branch": _custodian(box, latest_row),
        "next_action": _next_action(box, latest_row),
        "created_at": box["created_at"],
        "opened_at": box["opened_at"],
        "closed_at": box["closed_at"],
        "item_count": len(items),
        "items": [
            {"item_code": it["item_code"], "title_id": it["title_id"],
             "open_decision": it["open_decision"],
             "final_outcome": it["final_outcome"]} for it in items],
        "accepted": accepted,
        "rejected": rejected,
        "returned": returned,
        "receipts": receipts,
    }
    if box["unboxing_json"] is not None:
        payload["unboxing"] = json.loads(box["unboxing_json"])
    return payload


# --------------------------------------------------------------------------- #
# registration (packing; does not touch stock)
# --------------------------------------------------------------------------- #


def register_box(box_code: str, origin_branch: str, destination_branch: str,
                 item_codes: list[str],
                 transit_branch: str | None = None) -> dict:
    if not item_codes:
        raise ApiError(422, "EMPTY_BOX", "a transfer box must contain copies")
    if len(set(item_codes)) != len(item_codes):
        raise ApiError(422, "DUPLICATE_ITEM_IN_BOX",
                       "the packing manifest lists an item code more than once")
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_branch(conn, origin_branch)
        _require_branch(conn, destination_branch)
        if origin_branch == destination_branch:
            raise ApiError(422, "SAME_BRANCH",
                           "origin and destination must differ")
        if transit_branch is not None:
            _require_branch(conn, transit_branch)
            if transit_branch in (origin_branch, destination_branch):
                raise ApiError(422, "SAME_BRANCH",
                               "the transit branch must differ from both ends")
        if conn.execute("SELECT 1 FROM transfer_box WHERE box_code=?",
                        (box_code,)).fetchone() is not None:
            raise ApiError(409, "TRANSFER_BOX_EXISTS",
                           "a transfer box with this code already exists")
        ts = now_iso()
        packed = []
        for item_code in item_codes:
            copy = conn.execute("SELECT * FROM copy WHERE item_code=?",
                                (item_code,)).fetchone()
            if copy is None:
                raise ApiError(404, "COPY_NOT_FOUND",
                               f"unknown copy {item_code}")
            if copy["branch_id"] != origin_branch:
                # A barcode belonging to another branch cannot be packed here.
                raise ApiError(409, "WRONG_BRANCH",
                               f"copy {item_code} is not held at the origin "
                               "branch")
            busy = _copy_in_active_transfer(conn, item_code)
            if busy is not None:
                raise ApiError(409, "COPY_ALREADY_IN_TRANSFER",
                               f"copy {item_code} is already packed in box "
                               f"{busy['box_code']}")
            packed.append((item_code, copy["title_id"]))
        conn.execute(
            "INSERT INTO transfer_box(box_code, origin_branch, "
            "destination_branch, transit_branch, status, created_at) "
            "VALUES (?, ?, ?, ?, 'registered', ?)",
            (box_code, origin_branch, destination_branch, transit_branch, ts))
        conn.executemany(
            "INSERT INTO transfer_item(box_code, item_code, title_id) "
            "VALUES (?, ?, ?)",
            [(box_code, code, title_id) for code, title_id in packed])
        conn.commit()
        box = _locked_box(conn, box_code)
        payload = _box_view(conn, box)
    return payload


# --------------------------------------------------------------------------- #
# dispatch (forward legs and the return leg)
# --------------------------------------------------------------------------- #


def _expected_forward_target(box: sqlite3.Row) -> str:
    """Where the next *forward* leg must go given the current state."""
    if box["status"] == "registered":
        return box["transit_branch"] or box["destination_branch"]
    # Only a relay branch forwards, and the only remaining hop is the
    # destination.
    return box["destination_branch"]


def dispatch_box(box_code: str, from_branch: str,
                 to_branch: str) -> dict:
    """Dispatch the sealed box on its next leg and open a new receipt.

    The first dispatch additionally enforces the all-or-nothing stock rule:
    every packed copy must still be available at the origin and the
    remaining available copies must still cover the branch's live holds.
    A return leg is created automatically once rejected copies exist.
    """
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        box = _locked_box(conn, box_code)
        _require_branch(conn, to_branch)
        latest = _latest_receipt(conn, box_code)
        status = box["status"]

        is_return = False
        if status == "registered":
            if latest is not None:  # pragma: no cover - registered has no legs
                raise ApiError(409, "TRANSFER_ALREADY_DISPATCHED",
                               "this box has already been dispatched")
        elif status == "in_transit":
            # A relay branch may only forward a box it has already signed for.
            if latest is None or latest["status"] != "signed":
                raise ApiError(409, "RECEIPT_NOT_SIGNED",
                               "the current leg must be signed before the box "
                               "can be forwarded")
            if box["transit_branch"] is None:
                raise ApiError(409, "TRANSFER_WRONG_SEGMENT",
                               "a direct transfer has no relay leg to dispatch")
        elif status in ("at_destination", "returning"):
            # Either the first return dispatch (box sits at the destination
            # after opening) or a re-attempt while the return leg is open.
            is_return = True
            if (status == "returning" and latest is not None
                    and latest["kind"] == "return"
                    and latest["status"] == "open"):
                # The return leg already exists and must be signed first; a
                # duplicate dispatch must not open a second return receipt.
                raise ApiError(409, "RECEIPT_NOT_SIGNED",
                               "the return leg must be signed before the box "
                               "can be dispatched again")
        else:
            raise ApiError(409, "TRANSFER_NOT_DISPATCHABLE",
                           f"a box in status {status} cannot be dispatched")

        custodian = _custodian(box, latest)
        if from_branch != custodian:
            raise ApiError(409, "WRONG_BRANCH",
                           "only the current custodian may dispatch this box")

        if is_return:
            expected_to = box["origin_branch"]
            kind = "return"
            rejected = conn.execute(
                "SELECT item_code FROM transfer_item WHERE box_code=? "
                "AND open_decision='rejected' AND final_outcome IS NULL",
                (box_code,)).fetchall()
            if not rejected:
                raise ApiError(409, "NO_REJECTED_COPIES",
                               "there are no rejected copies to send back")
        else:
            expected_to = _expected_forward_target(box)
            kind = "forward"
        if to_branch != expected_to:
            raise ApiError(409, "TRANSFER_WRONG_SEGMENT",
                           "the receiving branch does not match the planned "
                           "route segment")

        ts = now_iso()
        if status == "registered":
            _validate_first_dispatch(conn, box, ts)
        segment_seq = (latest["segment_seq"] + 1) if latest else 1
        receipt_id = new_token(12)
        conn.execute(
            "INSERT INTO transfer_receipt(receipt_id, box_code, segment_seq, "
            "kind, from_branch, to_branch, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'open', ?)",
            (receipt_id, box_code, segment_seq, kind, from_branch,
             to_branch, ts))
        conn.execute(
            "UPDATE transfer_box SET status='in_transit' WHERE box_code=?",
            (box_code,))

        if status == "registered":
            # The first real movement removes every packed copy from the
            # origin's borrowable stock in the same transaction.
            items = _box_items(conn, box_code)
            for it in items:
                conn.execute(
                    "UPDATE copy SET status='in_transfer' WHERE item_code=?",
                    (it["item_code"],))
                _record_stock_event(conn, it["item_code"],
                                    box["origin_branch"], "left",
                                    "transfer", ts)
            for title_id in {it["title_id"] for it in items}:
                _sync_title(conn, title_id, ts)
        conn.commit()
        box = _locked_box(conn, box_code)
        payload = _box_view(conn, box)
    return payload


def _validate_first_dispatch(conn: sqlite3.Connection, box: sqlite3.Row,
                             ts: str) -> None:
    """All-or-nothing gate for the very first dispatch."""
    # Expire lapsed holds first so they no longer count against the stock.
    items = _box_items(conn, box["box_code"])
    titles = {it["title_id"] for it in items}
    for title_id in titles:
        _sync_title(conn, title_id, ts)

    removals: dict[str, int] = {}
    for it in items:
        copy = conn.execute("SELECT * FROM copy WHERE item_code=?",
                            (it["item_code"],)).fetchone()
        if copy is None:  # pragma: no cover - manifest copies cannot vanish
            raise ApiError(404, "COPY_NOT_FOUND",
                           f"unknown copy {it['item_code']}")
        busy = _copy_in_active_transfer(conn, it["item_code"])
        if busy is not None and busy["box_code"] != box["box_code"]:
            # The copy is already physically moving inside another box.
            raise ApiError(409, "COPY_ALREADY_IN_TRANSFER",
                           f"copy {it['item_code']} is already in another "
                           "transfer")
        if copy["status"] != "available":
            raise ApiError(409, "COPY_NOT_AVAILABLE",
                           f"copy {it['item_code']} is not available to "
                           "dispatch")
        if copy["branch_id"] != box["origin_branch"]:
            raise ApiError(409, "WRONG_BRANCH",
                           f"copy {it['item_code']} is no longer held at the "
                           "origin branch")
        removals[copy["title_id"]] = removals.get(copy["title_id"], 0) + 1

    # After removal, each affected title's remaining available copies at the
    # origin must still cover every live confirmed hold at that branch.
    for title_id, removed in removals.items():
        available = conn.execute(
            "SELECT COUNT(*) AS n FROM copy WHERE title_id=? AND branch_id=? "
            "AND status='available'",
            (title_id, box["origin_branch"])).fetchone()["n"]
        holds = _live_holds(conn, title_id, ts).get(box["origin_branch"], 0)
        if available - removed < holds:
            raise ApiError(
                409, "HOLDS_NOT_COVERED",
                "dispatching this box would leave fewer available copies of "
                f"title {title_id} than the branch's confirmed reservations")


# --------------------------------------------------------------------------- #
# signing a segment receipt (taking custody of the sealed box)
# --------------------------------------------------------------------------- #


def sign_receipt(receipt_id: str, signing_branch: str) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        receipt = _receipt(conn, receipt_id)
        if receipt is None:
            raise ApiError(404, "TRANSFER_RECEIPT_NOT_FOUND",
                           "unknown transfer receipt")
        box = _locked_box(conn, receipt["box_code"])
        if receipt["status"] == "signed":
            # Idempotent: a repeated/late sign reads the immutable receipt
            # back and never moves the box again.
            if signing_branch != receipt["to_branch"]:
                raise ApiError(409, "WRONG_BRANCH",
                               "only the receiving branch may sign this receipt")
            conn.commit()
            return _box_view(conn, box)
        if signing_branch != receipt["to_branch"]:
            raise ApiError(409, "WRONG_BRANCH",
                           "only the named receiving branch may sign this "
                           "receipt")
        ts = now_iso()
        conn.execute(
            "UPDATE transfer_receipt SET status='signed', signed_at=? "
            "WHERE receipt_id=?", (ts, receipt_id))
        if receipt["kind"] == "return":
            # Rejected copies are back with the origin, awaiting check-in.
            conn.execute(
                "UPDATE transfer_box SET status='at_origin' WHERE box_code=?",
                (box["box_code"],))
        elif box["transit_branch"] is None or receipt["to_branch"] == \
                box["destination_branch"]:
            # Direct delivery, or the relay has finished forwarding: the
            # destination now holds the sealed box and must open it.
            conn.execute(
                "UPDATE transfer_box SET status='at_destination' "
                "WHERE box_code=?", (box["box_code"],))
        else:
            # The relay branch takes custody of a still-sealed box.
            conn.execute(
                "UPDATE transfer_box SET status='in_transit' WHERE box_code=?",
                (box["box_code"],))
        conn.commit()
        box = _locked_box(conn, box["box_code"])
        payload = _box_view(conn, box)
    return payload


# --------------------------------------------------------------------------- #
# destination opening: one all-or-nothing per-copy decision
# --------------------------------------------------------------------------- #


def confirm_unboxing(box_code: str, branch_id: str,
                     decisions: list[dict]) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        box = _locked_box(conn, box_code)
        if branch_id != box["destination_branch"]:
            raise ApiError(409, "WRONG_BRANCH",
                           "only the destination branch may open this box")
        existing = conn.execute(
            "SELECT COUNT(*) AS n FROM transfer_unboxing WHERE box_code=?",
            (box_code,)).fetchone()["n"]
        if existing or box["status"] == "closed":
            # The opening result is immutable: any repeat (including after the
            # box moved on) is refused with the same code and never reprocessed.
            raise ApiError(409, "UNBOXING_ALREADY_CONFIRMED",
                           "the opening result has already been confirmed")
        if box["status"] != "at_destination":
            raise ApiError(409, "BOX_NOT_AT_DESTINATION",
                           "the box must be signed for at the destination "
                           "before it can be opened")

        items = _box_items(conn, box_code)
        manifest = {it["item_code"]: it for it in items}
        requested = {}
        for d in decisions:
            code, decision = d["item_code"], d["decision"]
            if decision not in ("accepted", "rejected"):
                raise ApiError(422, "INVALID_UNBOXING_DECISION",
                               "each copy must be accepted or rejected")
            if code in requested:
                raise ApiError(422, "DUPLICATE_ITEM_IN_BOX",
                               f"copy {code} is listed more than once")
            requested[code] = decision
        if set(requested) != set(manifest):
            # A barcode from another box, a missing copy or an extra one all
            # block the whole confirmation.
            raise ApiError(409, "ITEM_LIST_MISMATCH",
                           "the opening list must be exactly the box manifest")

        ts = now_iso()
        accepted_titles = set()
        for code, decision in requested.items():
            it = manifest[code]
            copy = conn.execute("SELECT * FROM copy WHERE item_code=?",
                                (code,)).fetchone()
            if copy is None or copy["status"] != "in_transfer":
                raise ApiError(409, "COPY_NOT_IN_TRANSFER",
                               f"copy {code} is not part of an active transfer")
            conn.execute(
                "INSERT INTO transfer_unboxing(box_code, item_code, decision, "
                "decided_at) VALUES (?, ?, ?, ?)",
                (box_code, code, decision, ts))
            conn.execute(
                "UPDATE transfer_item SET open_decision=? WHERE box_code=? "
                "AND item_code=?", (decision, box_code, code))
            if decision == "accepted":
                # The copy joins the destination's borrowable stock.
                conn.execute(
                    "UPDATE copy SET status='available', branch_id=? "
                    "WHERE item_code=?",
                    (box["destination_branch"], code))
                _record_stock_event(conn, code, box["destination_branch"],
                                    "entered", "transfer", ts)
                conn.execute(
                    "UPDATE transfer_item SET final_outcome='accepted' "
                    "WHERE box_code=? AND item_code=?", (box_code, code))
                accepted_titles.add(it["title_id"])

        rejected_codes = [c for c, d in requested.items() if d == "rejected"]
        report = {
            "confirmed_at": ts,
            "branch": branch_id,
            "accepted": sorted(c for c, d in requested.items()
                               if d == "accepted"),
            "rejected": sorted(rejected_codes),
        }
        if rejected_codes:
            # Rejected copies stay in the destination's custody, still out of
            # every branch's borrowable stock, awaiting a return leg.
            new_status = "returning"
        else:
            new_status = "closed"
        conn.execute(
            "UPDATE transfer_box SET status=?, opened_at=?, closed_at=?, "
            "unboxing_json=? WHERE box_code=?",
            (new_status, ts, ts if new_status == "closed" else None,
             json.dumps(report), box_code))
        for title_id in accepted_titles:
            _sync_title(conn, title_id, ts)
        conn.commit()
        box = _locked_box(conn, box_code)
        payload = _box_view(conn, box)
    return payload


# --------------------------------------------------------------------------- #
# origin check-in of the rejected copies
# --------------------------------------------------------------------------- #


def confirm_return(box_code: str, branch_id: str,
                   item_codes: list[str]) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        box = _locked_box(conn, box_code)
        if branch_id != box["origin_branch"]:
            raise ApiError(409, "WRONG_BRANCH",
                           "only the origin branch may check rejected copies "
                           "back in")
        rejected_rows = conn.execute(
            "SELECT * FROM transfer_item WHERE box_code=? "
            "AND open_decision='rejected' AND final_outcome IS NULL "
            "ORDER BY item_code", (box_code,)).fetchall()
        if not rejected_rows:
            if box["status"] == "closed":
                # Already checked in: the closed box is the immutable record.
                raise ApiError(409, "RETURN_ALREADY_CONFIRMED",
                               "the rejected copies were already checked in")
            raise ApiError(409, "NO_REJECTED_COPIES",
                           "this box has no rejected copies awaiting check-in")

        return_receipt = conn.execute(
            "SELECT * FROM transfer_receipt WHERE box_code=? AND kind='return' "
            "ORDER BY segment_seq DESC LIMIT 1", (box_code,)).fetchone()
        if return_receipt is None or return_receipt["status"] != "signed":
            # Check the receipt first: until the origin signs for the sealed
            # return box it has not taken custody and cannot check copies in.
            raise ApiError(409, "RECEIPT_NOT_SIGNED",
                           "the origin must sign the return receipt before "
                           "checking the copies in")
        if box["status"] not in ("returning", "at_origin"):
            raise ApiError(409, "RETURN_NOT_READY",
                           "the rejected copies have not arrived back yet")

        expected = {r["item_code"] for r in rejected_rows}
        if len(set(item_codes)) != len(item_codes):
            raise ApiError(422, "DUPLICATE_ITEM_IN_BOX",
                           "the check-in list contains a duplicate barcode")
        if set(item_codes) != expected:
            # Wrong segment, another box's barcode or a mismatched list:
            # nothing moves.
            raise ApiError(409, "ITEM_LIST_MISMATCH",
                           "the check-in list must be exactly the rejected "
                           "copies of this box")

        ts = now_iso()
        titles = set()
        for row in rejected_rows:
            code = row["item_code"]
            copy = conn.execute("SELECT * FROM copy WHERE item_code=?",
                                (code,)).fetchone()
            if copy is None or copy["status"] != "in_transfer":
                raise ApiError(409, "COPY_NOT_IN_TRANSFER",
                               f"copy {code} is not part of an active transfer")
            conn.execute(
                "UPDATE copy SET status='available', branch_id=? "
                "WHERE item_code=?", (box["origin_branch"], code))
            _record_stock_event(conn, code, box["origin_branch"],
                                "entered", "transfer", ts)
            conn.execute(
                "UPDATE transfer_item SET final_outcome='returned' "
                "WHERE box_code=? AND item_code=?", (box_code, code))
            titles.add(row["title_id"])
        conn.execute(
            "UPDATE transfer_box SET status='closed', closed_at=? "
            "WHERE box_code=?", (ts, box_code))
        for title_id in titles:
            _sync_title(conn, title_id, ts)
        conn.commit()
        box = _locked_box(conn, box_code)
        payload = _box_view(conn, box)
    return payload


# --------------------------------------------------------------------------- #
# reads
# --------------------------------------------------------------------------- #


def get_box(box_code: str) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        box = _locked_box(conn, box_code)
        payload = _box_view(conn, box)
        conn.commit()
    return payload


def list_boxes(status: str | None = None,
               branch_id: str | None = None) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        query = "SELECT * FROM transfer_box WHERE 1=1"
        params: list = []
        if status is not None:
            if status not in _ACTIVE_BOX_STATUSES and status != "closed":
                raise ApiError(422, "INVALID_BOX_STATUS",
                               f"unknown box status {status}")
            query += " AND status=?"
            params.append(status)
        if branch_id is not None:
            _require_branch(conn, branch_id)
            query += (" AND (origin_branch=? OR destination_branch=? "
                      "OR transit_branch=?)")
            params.extend([branch_id, branch_id, branch_id])
        query += " ORDER BY created_at, box_code"
        rows = conn.execute(query, params).fetchall()
        payload = {"boxes": [_box_view(conn, r) for r in rows]}
        conn.commit()
    return payload


def get_receipt(receipt_id: str) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _receipt(conn, receipt_id)
        if row is None:
            raise ApiError(404, "TRANSFER_RECEIPT_NOT_FOUND",
                           "unknown transfer receipt")
        payload = _receipt_view(row)
        conn.commit()
    return payload
