"""Session control engine.

Concurrency model
-----------------
SQLite WAL plus one ``BEGIN IMMEDIATE`` transaction per request means every
check and the mutation it guards are atomic together.  Two concurrent
requests can never both pass an invariant check.

Token model
-----------
* ``session_token``  – the personal credential, stable for the whole session.
  Required on every personal request; its holder reconnecting on the focus
  medium is the only way to see private data or the private end receipt.
* ``input_token``    – identifies the *current write focus at the current
  occurrence*.  It is rotated on every state transition (answer, revocation,
  confirmed handoff, end).  An old medium's input token therefore cannot
  rewrite a newer occurrence, and late/duplicate requests are rejected.

Visibility model
----------------
A step is ``parallel`` (all media) or ``private`` (only the focus medium,
which must be private-capable).  Prompts, choices, answer values, progress
details and handoff/timeout receipts are all projected through the same
filter: anything private is redacted for non-focus media and the handoff
confirmation payload itself never contains step content.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta

from .database import db_conn
from .errors import ApiError
from .flow import FlowDef
from .security import (expires_iso, hash_token, new_token, now_iso, now_utc,
                       parse_iso)

HANDOFF_TTL_SECONDS = float(os.environ.get("KIOSK_HANDOFF_TTL", "300"))


def _pickup_ttl_seconds() -> float:
    """How long a confirmed hold survives before pickup.

    Read from the environment on every use so deployments (and tests) can
    adjust it without restarting an importer; the deadline itself is
    materialised into ``proposal.expires_at`` when the reader confirms.
    """
    return float(os.environ.get("KIOSK_PICKUP_TTL", "86400"))


# --------------------------------------------------------------------------- #
# internal helpers
# --------------------------------------------------------------------------- #

def _locked_session(conn: sqlite3.Connection, session_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM session WHERE session_id = ?", (session_id,)
    ).fetchone()
    if row is None:
        raise ApiError(404, "SESSION_NOT_FOUND", "unknown session")
    return row


def _load_flow(conn: sqlite3.Connection, flow_id: str) -> FlowDef:
    row = conn.execute(
        "SELECT definition FROM flow WHERE flow_id = ?", (flow_id,)
    ).fetchone()
    if row is None:  # pragma: no cover - flows cannot be deleted
        raise ApiError(404, "FLOW_NOT_FOUND", "unknown flow")
    return FlowDef.model_validate(json.loads(row["definition"]))


def _medium(conn: sqlite3.Connection, medium_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM medium WHERE medium_id = ?", (medium_id,)
    ).fetchone()
    if row is None:
        raise ApiError(404, "MEDIUM_NOT_FOUND", f"unknown medium {medium_id}")
    return row


def _require_active(row: sqlite3.Row) -> None:
    if row["status"] != "active":
        raise ApiError(409, "SESSION_ENDED", "session has already ended")


def _expire_handoff_if_needed(conn: sqlite3.Connection,
                              row: sqlite3.Row) -> sqlite3.Row:
    """Lazy expiry: a handoff dies on its deadline without a background job."""
    if row["handoff_id"] and parse_iso(row["handoff_expires_at"]) <= now_utc():
        conn.execute(
            "UPDATE handoff SET status='expired' "
            "WHERE handoff_id=? AND status='pending'",
            (row["handoff_id"],))
        conn.execute(
            "UPDATE session SET handoff_id=NULL, handoff_expires_at=NULL "
            "WHERE session_id=?", (row["session_id"],))
        row = _locked_session(conn, row["session_id"])
    return row


def _auth_focus(conn: sqlite3.Connection, row: sqlite3.Row, medium_id: str,
                session_token: str | None, input_token: str | None = None) -> None:
    if row["focus_medium"] != medium_id:
        raise ApiError(409, "NOT_FOCUS",
                       "this medium does not hold the write focus")
    if not session_token or hash_token(session_token) != row["session_token_hash"]:
        raise ApiError(401, "BAD_CREDENTIAL", "invalid session credential")
    if input_token is not None and (
            not input_token or hash_token(input_token) != row["input_token_hash"]):
        raise ApiError(409, "STALE_INPUT_TOKEN",
                       "input token does not match the current occurrence")


def _choice_label(flow: FlowDef, step_id: str, value: str) -> str:
    for choice in flow.step(step_id).choices:
        if choice.value == value:
            return choice.label
    return value  # pragma: no cover - answers are validated against choices


def _progress(conn: sqlite3.Connection, session_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT o.occ, o.step_id, o.status, o.entered_at, "
        "a.value AS answer_value, a.submitted_at, a.revoked_at "
        "FROM step_occurrence o LEFT JOIN answer a "
        "ON a.session_id=o.session_id AND a.occ=o.occ "
        "WHERE o.session_id=? ORDER BY o.occ", (session_id,)).fetchall()


def _full_state(conn: sqlite3.Connection, row: sqlite3.Row,
                flow: FlowDef) -> dict:
    step = flow.step(row["current_step_id"])
    progress = []
    for p in _progress(conn, row["session_id"]):
        item = {
            "occ": p["occ"],
            "step_id": p["step_id"],
            "title": flow.step(p["step_id"]).title,
            "visibility": flow.step(p["step_id"]).visibility,
            "status": p["status"],
            "entered_at": p["entered_at"],
            "answer": None,
        }
        if p["answer_value"] is not None:
            item["answer"] = {
                "value": p["answer_value"],
                "label": _choice_label(flow, p["step_id"], p["answer_value"]),
                "submitted_at": p["submitted_at"],
                "revoked": p["revoked_at"] is not None,
                "revoked_at": p["revoked_at"],
            }
        progress.append(item)

    handoff = None
    if row["handoff_id"]:
        h = conn.execute(
            "SELECT * FROM handoff WHERE handoff_id=?",
            (row["handoff_id"],)).fetchone()
        handoff = {
            "handoff_id": h["handoff_id"],
            "from_medium": h["from_medium"],
            "to_medium": h["to_medium"],
            "occ": h["occ"],
            "status": h["status"],
            "created_at": h["created_at"],
            "expires_at": h["expires_at"],
        }

    # Library loan receipts are private: they belong to the reader and are
    # only attached when the caller has already passed the focus+credential
    # check (i.e. inside the full projection).  The public projection never
    # contains them.  The key is omitted for sessions with no pickup, so an
    # ordinary session keeps exactly its previous shape.
    loan_receipts = [
        json.loads(r["payload"]) for r in conn.execute(
            "SELECT payload FROM loan_receipt WHERE session_id=? "
            "ORDER BY created_at, receipt_id", (row["session_id"],))]

    payload = {
        "session_id": row["session_id"],
        "flow_id": row["flow_id"],
        "status": row["status"],
        "focus_medium": row["focus_medium"],
        "current_occ": row["current_occ"],
        "step": {
            "step_id": step.step_id,
            "title": step.title,
            "prompt": step.prompt,
            "visibility": step.visibility,
            "terminal": step.terminal,
            "choices": [c.model_dump() for c in step.choices],
        },
        "progress": progress,
        "handoff": handoff,
        "ended_at": row["ended_at"],
        "public_end_marker": json.loads(row["public_end_marker"])
        if row["public_end_marker"] else None,
        "private_end_receipt": json.loads(row["private_end_receipt"])
        if row["private_end_receipt"] else None,
    }
    if loan_receipts:
        payload["loan_receipts"] = loan_receipts
    return payload


def _public_state(conn: sqlite3.Connection, row: sqlite3.Row,
                  flow: FlowDef, requester_medium: str,
                  credential_ok: bool) -> dict:
    """Projection for any medium that is not the authenticated focus.

    Private step content never appears: no id, title, prompt, choice or
    answer value.  Parallel steps are shown in full.
    """
    step = flow.step(row["current_step_id"])
    progress, ordinal = [], 0
    for p in _progress(conn, row["session_id"]):
        vis = flow.step(p["step_id"]).visibility
        if vis == "private":
            progress.append({
                "ordinal": None,
                "kind": "private_step",
                "visibility": "private",
                "status": p["status"],
            })
            continue
        ordinal += 1
        progress.append({
            "ordinal": ordinal,
            "step_id": p["step_id"],
            "title": flow.step(p["step_id"]).title,
            "visibility": "parallel",
            "status": p["status"],
        })

    if step.visibility == "private":
        step_view = {
            "kind": "private_step",
            "visibility": "private",
            "requires_private_capable_medium": True,
        }
    else:
        step_view = {
            "step_id": step.step_id,
            "title": step.title,
            "prompt": step.prompt,
            "visibility": "parallel",
            "terminal": step.terminal,
            "choices": [c.model_dump() for c in step.choices],
        }

    payload = {
        "session_id": row["session_id"],
        "flow_id": row["flow_id"],
        "status": row["status"],
        "focus_medium": row["focus_medium"],
        "requester_medium": requester_medium,
        "current_occ": row["current_occ"],
        "step": step_view,
        "progress": progress,
        "handoff": None,
        "ended_at": row["ended_at"],
        "public_end_marker": json.loads(row["public_end_marker"])
        if row["public_end_marker"] else None,
    }
    # After the end action there is no live step to present: the credential
    # holder may reconnect on any medium to read the private receipt, while
    # an unauthenticated public terminal keeps seeing the marker only.
    if row["status"] == "ended" and credential_ok:
        payload["private_end_receipt"] = (
            json.loads(row["private_end_receipt"])
            if row["private_end_receipt"] else None)
        payload["loan_receipts"] = [
            json.loads(r["payload"]) for r in conn.execute(
                "SELECT payload FROM loan_receipt WHERE session_id=? "
                "ORDER BY created_at, receipt_id", (row["session_id"],))]
    return payload


def _state_payload(conn: sqlite3.Connection, row: sqlite3.Row,
                   flow: FlowDef, requester_medium: str,
                   session_token: str | None) -> dict:
    is_focus = row["focus_medium"] == requester_medium
    credential_ok = bool(
        session_token
        and hash_token(session_token) == row["session_token_hash"])
    if is_focus and credential_ok:
        return _full_state(conn, row, flow)
    return _public_state(conn, row, flow, requester_medium, credential_ok)


def get_input_token(session_id: str, medium_id: str,
                    session_token: str) -> dict:
    """Credential reconnect: the current focus re-obtains its write token.

    The plaintext exists only inside the response of the call that created
    it (start/answer/revoke/handoff-confirm); because only its hash is stored,
    a reconnecting user proves identity with the session token on the focus
    medium and receives a freshly minted input token for the same occurrence.
    """
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _locked_session(conn, session_id)
        _auth_focus(conn, row, medium_id, session_token)
        _require_active(row)
        new_input_token = new_token()
        conn.execute(
            "UPDATE session SET input_token_hash=? WHERE session_id=?",
            (hash_token(new_input_token), row["session_id"]))
        conn.commit()
    return {"session_id": session_id, "focus_medium": medium_id,
            "current_occ": row["current_occ"],
            "input_token": new_input_token}


def _max_occ(conn: sqlite3.Connection, session_id: str) -> int:
    r = conn.execute(
        "SELECT MAX(occ) AS m FROM step_occurrence WHERE session_id=?",
        (session_id,)).fetchone()
    return r["m"] or 0


# --------------------------------------------------------------------------- #
# library reservations / hold pickup
#
# Allocation model
# ----------------
# A title's ``available`` copies are pooled per branch.  Copies that are
# out on loan are gone from the pool, and one copy at a branch is deducted
# for every *live* hold (``proposal.status='confirmed'`` and not yet past
# ``expires_at``) at that branch.  The remainder is the free stock that may
# be proposed to waiting readers.
#
# Expired holds are released lazily at the start of every transaction that
# works on a title, so a lapsed confirmation frees its copy even if staff
# never touch the row.
#
# Proposal selection is a bipartite maximum matching:
#
#   1. Maximise the number of readers covered.
#   2. Among maximum matchings, prefer the server-receipt-earliest readers
#      (Kuhn's algorithm extending readers in ``queue_seq`` order; augmenting
#      paths only ever displace later readers).
#   3. Among those, satisfy branch preferences lexicographically by queue
#      order: each reader is moved to the earliest personal branch that does
#      not evict anybody already covered, and this is done in ``queue_seq``
#      order so the earliest reader's preference wins every tie.
#
# Because (3) never changes *which* readers are covered, the "first request
# that makes a difference is served first" rule of (2) is preserved.  Worked
# example: A (early; East+West) and B (late; East only) with one copy at
# each branch must give A→West, B→East.
# --------------------------------------------------------------------------- #

_LIVE_HOLD = "p.status='confirmed' AND p.expires_at > ?"


def _live_holds(conn: sqlite3.Connection, title_id: str,
                now: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT p.branch_id AS branch_id, COUNT(*) AS n FROM proposal p "
        "JOIN reservation r ON r.reservation_id = p.reservation_id "
        "WHERE r.title_id=? AND " + _LIVE_HOLD + " GROUP BY p.branch_id",
        (title_id, now)).fetchall()
    return {r["branch_id"]: r["n"] for r in rows}


def _sync_title(conn: sqlite3.Connection, title_id: str,
                now: str | None = None) -> None:
    """Lazily expire dead proposals and reassign pending offers.

    Called inside the caller's write transaction.  First every hold whose
    deadline has passed is closed (freeing its copy and re-queueing the
    reader), then the waiting readers are re-matched against the remaining
    free stock.  A pending offer keeps its row only while the branch the
    matching chose for it is unchanged; otherwise it is reassigned (a new
    ``proposal_id``) or cancelled.  Confirmed, still-live holds are *not*
    re-matched: their reader left the waiting queue and their copy stays
    deducted, so they can never be displaced by a later request.
    """
    now = now or now_iso()

    # Lazy expiry: a hold whose deadline passed frees its copy and returns
    # the reader to the waiting queue.  ``queue_seq`` is the server-side
    # receipt order and is never rewritten, so allocation always respects
    # the order in which requests arrived.
    for row in conn.execute(
            "SELECT p.reservation_id FROM proposal p "
            "JOIN reservation r ON r.reservation_id = p.reservation_id "
            "WHERE r.title_id=? AND p.status='confirmed' "
            "AND p.expires_at <= ?", (title_id, now)).fetchall():
        rid = row["reservation_id"]
        conn.execute(
            "UPDATE proposal SET status='expired', closed_at=? "
            "WHERE reservation_id=? AND status='confirmed'", (now, rid))
        conn.execute(
            "UPDATE reservation SET status='waiting', updated_at=? "
            "WHERE reservation_id=? AND status='confirmed'", (now, rid))

    waiting = conn.execute(
        "SELECT r.reservation_id, r.queue_seq FROM reservation r "
        "WHERE r.title_id=? AND r.status='waiting' "
        "ORDER BY r.queue_seq", (title_id,)).fetchall()
    if not waiting:
        # No queue: any pending offer has become unusable.
        conn.execute(
            "UPDATE proposal SET status='cancelled', closed_at=? "
            "WHERE reservation_id IN (SELECT reservation_id FROM reservation "
            "WHERE title_id=?) AND status='pending'", (now, title_id))
        return

    prefs: dict[str, list[str]] = {}
    for w in waiting:
        rid = w["reservation_id"]
        prefs[rid] = [p["branch_id"] for p in conn.execute(
            "SELECT branch_id FROM reservation_pref WHERE reservation_id=? "
            "ORDER BY position", (rid,))]

    stock: dict[str, int] = {}
    for c in conn.execute(
            "SELECT branch_id, COUNT(*) AS n FROM copy "
            "WHERE title_id=? AND status='available' GROUP BY branch_id",
            (title_id,)):
        stock[c["branch_id"]] = c["n"]
    for branch, n in _live_holds(conn, title_id, now).items():
        stock[branch] = stock.get(branch, 0) - n

    allocation = _match_reservations(waiting, prefs, stock)

    pending = {r["reservation_id"]: r for r in conn.execute(
        "SELECT p.reservation_id, p.proposal_id, p.branch_id FROM proposal p "
        "JOIN reservation r ON r.reservation_id = p.reservation_id "
        "WHERE r.title_id=? AND p.status='pending'", (title_id,))}

    for rid, branch in allocation.items():
        if rid in pending:
            held = pending[rid]
            if held["branch_id"] == branch:
                continue
            # Offer moved: the previous proposal is dead (a new row follows,
            # with a fresh id, so it can never be confirmed as the old one).
            conn.execute(
                "UPDATE proposal SET status='cancelled', closed_at=? "
                "WHERE reservation_id=? AND status='pending'", (now, rid))
        conn.execute(
            "INSERT INTO proposal(reservation_id, proposal_id, branch_id, "
            "status, proposed_at) VALUES (?, ?, ?, 'pending', ?)",
            (rid, new_token(12), branch, now))

    for rid in pending:
        if rid not in allocation:
            conn.execute(
                "UPDATE proposal SET status='cancelled', closed_at=? "
                "WHERE reservation_id=? AND status='pending'", (now, rid))


def _match_reservations(waiting: list[sqlite3.Row],
                        prefs: dict[str, list[str]],
                        stock: dict[str, int]) -> dict[str, str]:
    """Maximum-cardinality, queue-fair, preference-greedy matching.

    Returns ``{reservation_id: branch_id}`` for the readers to cover.  Each
    free copy is a distinct slot, so several readers can share a branch as
    long as enough copies exist there.
    """
    readers = [w["reservation_id"] for w in waiting]

    slots: list[str] = []
    for branch in sorted(stock):
        for i in range(max(stock[branch], 0)):
            slots.append(f"{branch}#{i}")
    slot_branch = {s: s.rsplit("#", 1)[0] for s in slots}

    options: dict[str, list[str]] = {}
    for rid in readers:
        opts: list[str] = []
        for branch in prefs.get(rid, []):
            opts.extend(s for s in slots if slot_branch[s] == branch)
        options[rid] = opts

    # 1. Who can be covered: maximum bipartite matching in arrival order.
    #    Augmenting paths only displace later readers, so among all maximum
    #    matchings this is the earliest-first one.
    cover: dict[str, str] = {}          # slot -> reservation_id

    def _augment(rid: str, seen: set[str]) -> bool:
        for slot in options.get(rid, []):
            if slot in seen:
                continue
            seen.add(slot)
            holder = cover.get(slot)
            if holder is None or _augment(holder, seen):
                cover[slot] = rid
                return True
        return False

    for rid in readers:
        _augment(rid, set())
    covered_ids = set(cover.values())

    # 2. Keep that coverage but optimise branch preferences.  Process the
    #    covered readers in queue order and give each the earliest branch
    #    that still leaves a perfect matching for all remaining covered
    #    readers.  Queue order makes the earliest reader's preference win
    #    every tie (lexicographic by receipt order) while coverage stays
    #    maximal.
    def _matchable(pending: list[str], free: set[str]) -> bool:
        match: dict[str, str] = {}      # slot -> rid

        def _try(r: str, seen: set[str]) -> bool:
            for slot in options.get(r, []):
                if slot not in free or slot in seen:
                    continue
                seen.add(slot)
                holder = match.get(slot)
                if holder is None or _try(holder, seen):
                    match[slot] = r
                    return True
            return False

        return all(_try(r, set()) for r in pending)

    result: dict[str, str] = {}
    free = set(slots)
    remaining = [r for r in readers if r in covered_ids]
    for rid in readers:
        if rid not in covered_ids:
            continue
        remaining.remove(rid)
        for slot in options.get(rid, []):
            if slot not in free:
                continue
            free.discard(slot)
            if _matchable(remaining, free):
                result[rid] = slot_branch[slot]
                break
            free.add(slot)
        else:  # pragma: no cover - the augmenting phase guarantees this
            raise ApiError(500, "ALLOCATION_FAILED",
                           "could not place a covered reservation")
    return result


# --------------------------------------------------------------------------- #
# library: staff registration
# --------------------------------------------------------------------------- #

def register_branch(branch_id: str, name: str) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT OR REPLACE INTO branch(branch_id, name) VALUES (?, ?)",
            (branch_id, name))
        conn.commit()
    return {"branch_id": branch_id, "name": name}


def register_medium_branch(medium_id: str, branch_id: str) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM medium WHERE medium_id=?",
                        (medium_id,)).fetchone() is None:
            raise ApiError(404, "MEDIUM_NOT_FOUND",
                           f"unknown medium {medium_id}")
        if conn.execute("SELECT 1 FROM branch WHERE branch_id=?",
                        (branch_id,)).fetchone() is None:
            raise ApiError(404, "BRANCH_NOT_FOUND",
                           f"unknown branch {branch_id}")
        conn.execute(
            "INSERT OR REPLACE INTO medium_branch(medium_id, branch_id) "
            "VALUES (?, ?)", (medium_id, branch_id))
        conn.commit()
    return {"medium_id": medium_id, "branch_id": branch_id}


def register_title(title_id: str, title: str) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        exists = conn.execute("SELECT 1 FROM catalog_title WHERE title_id=?",
                              (title_id,)).fetchone()
        if exists:
            raise ApiError(409, "TITLE_EXISTS", "title id already registered")
        conn.execute(
            "INSERT INTO catalog_title(title_id, title, created_at) "
            "VALUES (?, ?, ?)", (title_id, title, now_iso()))
        conn.commit()
    return {"title_id": title_id, "title": title}


def register_copy(item_code: str, title_id: str, branch_id: str) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM catalog_title WHERE title_id=?",
                        (title_id,)).fetchone() is None:
            raise ApiError(404, "TITLE_NOT_FOUND", f"unknown title {title_id}")
        if conn.execute("SELECT 1 FROM branch WHERE branch_id=?",
                        (branch_id,)).fetchone() is None:
            raise ApiError(404, "BRANCH_NOT_FOUND",
                           f"unknown branch {branch_id}")
        if conn.execute("SELECT 1 FROM copy WHERE item_code=?",
                        (item_code,)).fetchone() is not None:
            # Copy barcodes are unique for the lifetime of the catalogue.
            raise ApiError(409, "COPY_EXISTS",
                           "a copy with this barcode already exists")
        ts = now_iso()
        conn.execute(
            "INSERT INTO copy(item_code, title_id, branch_id, status, "
            "created_at) VALUES (?, ?, ?, 'available', ?)",
            (item_code, title_id, branch_id, ts))
        _sync_title(conn, title_id, ts)
        conn.commit()
    return {"item_code": item_code, "title_id": title_id,
            "branch_id": branch_id, "status": "available"}


def register_return(item_code: str, return_branch: str) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        copy = conn.execute("SELECT * FROM copy WHERE item_code=?",
                            (item_code,)).fetchone()
        if copy is None:
            raise ApiError(404, "COPY_NOT_FOUND", "unknown copy")
        if conn.execute("SELECT 1 FROM branch WHERE branch_id=?",
                        (return_branch,)).fetchone() is None:
            raise ApiError(404, "BRANCH_NOT_FOUND",
                           f"unknown branch {return_branch}")
        if copy["status"] == "missing":
            raise ApiError(409, "COPY_MISSING",
                           "a missing copy must be registered as a recovery "
                           "against its disposition, not a return")
        if copy["status"] == "in_transfer":
            raise ApiError(409, "COPY_IN_TRANSFER",
                           "a copy sealed in a transfer box cannot be returned "
                           "until it is checked back into a branch")
        if copy["status"] != "on_loan":
            raise ApiError(409, "COPY_NOT_ON_LOAN",
                           "this copy is not currently on loan")
        loan = conn.execute(
            "SELECT * FROM loan WHERE item_code=? AND returned_at IS NULL "
            "ORDER BY borrowed_at DESC LIMIT 1", (item_code,)).fetchone()
        if loan is None:
            # Copy status is the source of truth; a missing open loan means
            # the record was corrupted elsewhere, not a normal race.
            raise ApiError(409, "COPY_NOT_ON_LOAN",
                           "no open loan attaches to this copy")
        ts = now_iso()
        conn.execute(
            "UPDATE loan SET returned_at=?, return_branch=? WHERE loan_id=?",
            (ts, return_branch, loan["loan_id"]))
        # The copy physically arrives at the branch that accepted it.
        conn.execute(
            "UPDATE copy SET status='available', branch_id=? WHERE item_code=?",
            (return_branch, item_code))
        _record_stock_event(conn, item_code, return_branch,
                            "entered", "return", ts)
        _sync_title(conn, copy["title_id"], ts)
        conn.commit()
    return {"item_code": item_code, "loan_id": loan["loan_id"],
            "title_id": copy["title_id"], "return_branch": return_branch,
            "returned_at": ts}


def register_loan(reservation_id: str, item_code: str) -> dict:
    """Staff back-office checkout, independent of a kiosk session.

    A side door for staff, but it obeys the same invariants: a title copy
    cannot be lent twice, and an active reservation holding a copy is not
    broken by a loan from the same title/branch.
    """
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        res = conn.execute("SELECT * FROM reservation WHERE reservation_id=?",
                           (reservation_id,)).fetchone()
        if res is None:
            raise ApiError(404, "RESERVATION_NOT_FOUND", "unknown reservation")
        if res["status"] != "confirmed":
            raise ApiError(409, "RESERVATION_NOT_CONFIRMED",
                           "only a confirmed reservation can be checked out")
        ts = now_iso()
        _sync_title(conn, res["title_id"], ts)
        prop = _proposal_for_reservation(conn, reservation_id)
        if prop["status"] != "confirmed" or parse_iso(prop["expires_at"]) <= now_utc():
            raise ApiError(409, "PROPOSAL_NOT_CONFIRMED",
                           "the reservation no longer holds a live confirmation")
        copy = conn.execute("SELECT * FROM copy WHERE item_code=?",
                            (item_code,)).fetchone()
        if copy is None:
            raise ApiError(404, "COPY_NOT_FOUND", "unknown copy")
        if copy["status"] == "missing":
            raise ApiError(409, "COPY_MISSING",
                           "this copy is marked missing and cannot be lent")
        if copy["status"] == "in_transfer":
            raise ApiError(409, "COPY_IN_TRANSFER",
                           "this copy is sealed in a transfer box and cannot "
                           "be lent")
        if copy["status"] != "available":
            raise ApiError(409, "COPY_NOT_AVAILABLE",
                           "this copy is already on loan")
        if copy["title_id"] != res["title_id"]:
            raise ApiError(409, "WRONG_TITLE",
                           "copy does not belong to this title")
        if copy["branch_id"] != prop["branch_id"]:
            raise ApiError(409, "WRONG_BRANCH",
                           "copy is not held at the confirmed branch")
        _checkout(conn, res, prop, copy, ts, session_id=None, medium_id=None)
        conn.commit()
    return {"reservation_id": reservation_id, "item_code": item_code,
            "branch_id": copy["branch_id"], "borrowed_at": ts}


# --------------------------------------------------------------------------- #
# library: reader operations
# --------------------------------------------------------------------------- #

def _reservation_public(conn: sqlite3.Connection, res: sqlite3.Row,
                        now: datetime) -> dict:
    prop = _proposal_for_reservation(conn, res["reservation_id"])
    prefs = [r["branch_id"] for r in conn.execute(
        "SELECT branch_id FROM reservation_pref WHERE reservation_id=? "
        "ORDER BY position", (res["reservation_id"],))]
    proposal_view = None
    if prop is not None:
        live = (prop["status"] == "confirmed"
                and prop["expires_at"]
                and parse_iso(prop["expires_at"]) > now)
        status = prop["status"]
        if prop["status"] == "confirmed" and not live:
            status = "expired"
        proposal_view = {
            "proposal_id": prop["proposal_id"],
            "status": status,
            "branch_id": prop["branch_id"],
            "proposed_at": prop["proposed_at"],
            "confirmed_at": prop["confirmed_at"],
            "expires_at": prop["expires_at"],
            "live": live,
        }
        if prop["status"] == "claimed" and prop["copy_item_code"]:
            proposal_view["copy_item_code"] = prop["copy_item_code"]
    queue_position = None
    if res["status"] == "waiting":
        queue_position = conn.execute(
            "SELECT COUNT(*) AS c FROM reservation WHERE title_id=? "
            "AND status='waiting' AND queue_seq < ?",
            (res["title_id"], res["queue_seq"])).fetchone()["c"] + 1
    title = conn.execute("SELECT title FROM catalog_title WHERE title_id=?",
                         (res["title_id"],)).fetchone()
    return {
        "reservation_id": res["reservation_id"],
        "title_id": res["title_id"],
        "title": title["title"] if title else None,
        "status": res["status"],
        "preferred_branches": prefs,
        "queue_position": queue_position,
        "proposal": proposal_view,
        "created_at": res["created_at"],
        "updated_at": res["updated_at"],
    }


def create_reservation(title_id: str, preferred_branches: list[str]) -> dict:
    durable = new_token(16)
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM catalog_title WHERE title_id=?",
                        (title_id,)).fetchone() is None:
            raise ApiError(404, "TITLE_NOT_FOUND", f"unknown title {title_id}")
        for branch in preferred_branches:
            if conn.execute("SELECT 1 FROM branch WHERE branch_id=?",
                            (branch,)).fetchone() is None:
                raise ApiError(404, "BRANCH_NOT_FOUND",
                               f"unknown branch {branch}")
        rid = new_token(12)
        ts = now_iso()
        seq = (conn.execute(
            "SELECT COALESCE(MAX(queue_seq), 0) AS m FROM reservation"
        ).fetchone()["m"] or 0) + 1
        conn.execute(
            "INSERT INTO reservation(reservation_id, title_id, status, "
            "queue_seq, created_at, updated_at, credential_hash) "
            "VALUES (?, ?, 'waiting', ?, ?, ?, ?)",
            (rid, title_id, seq, ts, ts, hash_token(durable)))
        conn.executemany(
            "INSERT INTO reservation_pref(reservation_id, position, branch_id) "
            "VALUES (?, ?, ?)",
            [(rid, pos, b) for pos, b in enumerate(preferred_branches)])
        _sync_title(conn, title_id, ts)
        conn.commit()
        res = conn.execute("SELECT * FROM reservation WHERE reservation_id=?",
                           (rid,)).fetchone()
        payload = _reservation_public(conn, res, now_utc())
    payload["reservation_token"] = durable
    payload["queue_seq"] = seq
    return payload


def _locked_reservation(conn: sqlite3.Connection,
                        reservation_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM reservation WHERE reservation_id=?",
                       (reservation_id,)).fetchone()
    if row is None:
        raise ApiError(404, "RESERVATION_NOT_FOUND", "unknown reservation")
    return row


def _auth_reservation(row: sqlite3.Row, token: str | None) -> None:
    if not token or hash_token(token) != row["credential_hash"]:
        raise ApiError(401, "BAD_RESERVATION_TOKEN",
                       "invalid reservation credential")


def get_reservation(reservation_id: str, token: str) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        res = _locked_reservation(conn, reservation_id)
        _auth_reservation(res, token)
        ts = now_iso()
        _sync_title(conn, res["title_id"], ts)
        res = _locked_reservation(conn, reservation_id)
        payload = _reservation_public(conn, res, now_utc())
        conn.commit()
    return payload


def confirm_reservation(reservation_id: str, token: str,
                        proposal_id: str | None = None) -> dict:
    """Accept the currently offered branch; hold a copy until the deadline.

    Confirmation succeeds only while the reservation still carries the
    *current* pending proposal at the *current* branch.  Because the
    allocation routine cancels any proposal it reassigns or interrupts, a
    stale confirmation attempt (or one after an expiry-triggered
    reallocation) finds no live offer and fails instead of pinning a copy.
    """
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        res = _locked_reservation(conn, reservation_id)
        _auth_reservation(res, token)
        ts = now_iso()
        _sync_title(conn, res["title_id"], ts)
        res = _locked_reservation(conn, reservation_id)
        if res["status"] == "cancelled":
            raise ApiError(409, "RESERVATION_CANCELLED",
                           "this reservation was cancelled")
        if res["status"] == "fulfilled":
            raise ApiError(409, "ALREADY_FULFILLED",
                           "this reservation was already picked up")
        if res["status"] == "confirmed":
            raise ApiError(409, "ALREADY_CONFIRMED",
                           "this reservation is already confirmed")
        prop = _proposal_for_reservation(conn, reservation_id)
        if prop is None or prop["status"] != "pending":
            raise ApiError(409, "NO_LIVE_PROPOSAL",
                           "there is no current pickup offer to confirm")
        if proposal_id is not None and proposal_id != prop["proposal_id"]:
            # The reader is confirming an offer that was interrupted or
            # reassigned; a later offer for the same branch is not the same
            # offer and must be confirmed afresh.
            raise ApiError(409, "PROPOSAL_SUPERSEDED",
                           "the pickup offer has changed; review the new one")
        copy = conn.execute(
            "SELECT item_code FROM copy WHERE title_id=? AND branch_id=? "
            "AND status='available' ORDER BY created_at, item_code LIMIT 1",
            (res["title_id"], prop["branch_id"])).fetchone()
        expires = (now_utc() + timedelta(seconds=_pickup_ttl_seconds())).isoformat()
        conn.execute(
            "UPDATE proposal SET status='confirmed', copy_item_code=?, "
            "confirmed_at=?, expires_at=? "
            "WHERE reservation_id=? AND proposal_id=? AND status='pending'",
            (copy["item_code"] if copy else None, ts, expires,
             reservation_id, prop["proposal_id"]))
        conn.execute(
            "UPDATE reservation SET status='confirmed', updated_at=? "
            "WHERE reservation_id=?", (ts, reservation_id))
        conn.commit()
        res = _locked_reservation(conn, reservation_id)
        payload = _reservation_public(conn, res, now_utc())
    return payload


def cancel_reservation(reservation_id: str, token: str) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        res = _locked_reservation(conn, reservation_id)
        _auth_reservation(res, token)
        ts = now_iso()
        _sync_title(conn, res["title_id"], ts)
        res = _locked_reservation(conn, reservation_id)
        if res["status"] == "fulfilled":
            raise ApiError(409, "ALREADY_FULFILLED",
                           "a fulfilled reservation cannot be cancelled")
        if res["status"] == "cancelled":
            # Idempotent: repeating a cancellation is harmless and reports
            # the same terminal state.
            payload = _reservation_public(conn, res, now_utc())
            conn.commit()
            return payload
        conn.execute(
            "UPDATE proposal SET status='cancelled', closed_at=? "
            "WHERE reservation_id=? AND status IN ('pending', 'confirmed')",
            (ts, reservation_id))
        conn.execute(
            "UPDATE reservation SET status='cancelled', updated_at=? "
            "WHERE reservation_id=?", (ts, reservation_id))
        _sync_title(conn, res["title_id"], ts)
        conn.commit()
        res = _locked_reservation(conn, reservation_id)
        payload = _reservation_public(conn, res, now_utc())
    return payload


# --------------------------------------------------------------------------- #
# library: checkout (shared by session end and staff loan)
# --------------------------------------------------------------------------- #

def _record_stock_event(conn: sqlite3.Connection, item_code: str,
                        branch_id: str, kind: str, reason: str,
                        ts: str) -> None:
    """Append a borrowable-stock membership transition.

    The append-only log is what lets inventory decide whether a copy ever
    left a branch's borrowable stock while a sheet was open, without any
    background reconciliation.
    """
    conn.execute(
        "INSERT INTO stock_event(item_code, branch_id, kind, reason, "
        "created_at) VALUES (?, ?, ?, ?, ?)",
        (item_code, branch_id, kind, reason, ts))


def _checkout(conn: sqlite3.Connection, res: sqlite3.Row,
              prop: sqlite3.Row, copy: sqlite3.Row, ts: str,
              session_id: str | None,
              medium_id: str | None) -> dict:
    """Atomically: copy available→on_loan, hold→claimed, reservation→fulfilled.

    Callers have already verified every precondition while holding the write
    lock, so the invariant "one copy, one loan, one receipt" cannot be split.
    """
    receipt_id = new_token(12)
    loan_id = new_token(12)
    conn.execute(
        "UPDATE copy SET status='on_loan' WHERE item_code=?",
        (copy["item_code"],))
    # Leaving the shelves means leaving the branch's borrowable stock, even
    # though the row still names its home branch.
    _record_stock_event(conn, copy["item_code"], prop["branch_id"],
                        "left", "checkout", ts)
    conn.execute(
        "INSERT INTO loan(loan_id, reservation_id, item_code, title_id, "
        "branch_id, session_id, checkout_medium, borrowed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (loan_id, res["reservation_id"], copy["item_code"],
         res["title_id"], prop["branch_id"], session_id, medium_id, ts))
    conn.execute(
        "UPDATE proposal SET status='claimed', copy_item_code=?, closed_at=? "
        "WHERE reservation_id=? AND proposal_id=?",
        (copy["item_code"], ts, res["reservation_id"], prop["proposal_id"]))
    conn.execute(
        "UPDATE reservation SET status='fulfilled', updated_at=? "
        "WHERE reservation_id=?", (ts, res["reservation_id"]))
    receipt = {
        "loan_id": loan_id,
        "receipt_id": receipt_id,
        "reservation_id": res["reservation_id"],
        "title_id": res["title_id"],
        "item_code": copy["item_code"],
        "branch_id": prop["branch_id"],
        "borrowed_at": ts,
        "return_branch": None,
        "returned_at": None,
        "session_id": session_id,
        "checkout_medium": medium_id,
    }
    if session_id is not None:
        conn.execute(
            "INSERT INTO loan_receipt(receipt_id, session_id, loan_id, "
            "payload, created_at) VALUES (?, ?, ?, ?, ?)",
            (receipt_id, session_id, loan_id, json.dumps(receipt), ts))
    _sync_title(conn, res["title_id"], ts)
    return receipt


def _proposal_for_reservation(conn: sqlite3.Connection,
                              reservation_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM proposal WHERE reservation_id=? "
        "ORDER BY id DESC LIMIT 1", (reservation_id,)).fetchone()


def _branch_of_medium(conn: sqlite3.Connection, medium_id: str) -> str | None:
    row = conn.execute(
        "SELECT branch_id FROM medium_branch WHERE medium_id=?",
        (medium_id,)).fetchone()
    return row["branch_id"] if row else None


def _pickup_error_code(conn: sqlite3.Connection, res: sqlite3.Row,
                       prop: sqlite3.Row | None, copy: sqlite3.Row,
                       medium_id: str, now: datetime) -> tuple[int, str, str] | None:
    """Why a pickup cannot proceed, or ``None`` when everything matches.

    Reservation state is judged before the scanned copy: the most useful
    answer for a reader whose hold lapsed is "expired", not "this copy is
    on loan for someone else".
    """
    branch = _branch_of_medium(conn, medium_id)
    if branch is None:
        return (409, "MEDIUM_NOT_BOUND",
                "this kiosk is not assigned to a branch")
    if res["status"] == "cancelled":
        return (409, "RESERVATION_CANCELLED", "reservation was cancelled")
    if res["status"] == "fulfilled":
        return (409, "ALREADY_FULFILLED", "reservation was already picked up")
    if res["status"] != "confirmed" or prop is None:
        return (409, "RESERVATION_NOT_CONFIRMED",
                "reservation is not confirmed for pickup")
    if prop["status"] == "claimed":
        return (409, "ALREADY_FULFILLED", "reservation was already picked up")
    if prop["status"] != "confirmed":
        return (409, "PROPOSAL_NOT_CONFIRMED",
                "the pickup offer is no longer valid")
    if not prop["expires_at"] or parse_iso(prop["expires_at"]) <= now:
        return (410, "PICKUP_EXPIRED", "the pickup window has elapsed")
    if prop["branch_id"] != branch:
        # The hold is for another branch; no physical copy here can serve it.
        return (409, "WRONG_BRANCH",
                "reservation is held for another branch")
    if copy["title_id"] != res["title_id"]:
        return (409, "WRONG_TITLE", "scanned copy belongs to another title")
    if branch != copy["branch_id"]:
        return (409, "WRONG_BRANCH",
                "scanned copy is not held at this kiosk's branch")
    if copy["status"] == "missing":
        return (409, "COPY_MISSING",
                "scanned copy is marked missing and cannot be picked up")
    if copy["status"] == "in_transfer":
        return (409, "COPY_IN_TRANSFER",
                "scanned copy is sealed in a transfer box and cannot be "
                "picked up")
    if copy["status"] != "available":
        return (409, "COPY_NOT_AVAILABLE", "scanned copy is not on the shelf")
    return None


def _redeem_pickup(conn: sqlite3.Connection, session_id: str,
                   medium_id: str, reservation_id: str, res_token: str,
                   item_code: str, ts: str) -> dict:
    """Validate and perform a kiosk pickup; returns the private receipt.

    Raises before mutating anything when any of kiosk branch, reservation
    state and copy fail to line up.
    """
    res = _locked_reservation(conn, reservation_id)
    _auth_reservation(res, res_token)
    _sync_title(conn, res["title_id"], ts)
    res = _locked_reservation(conn, reservation_id)
    copy = conn.execute("SELECT * FROM copy WHERE item_code=?",
                        (item_code,)).fetchone()
    if copy is None:
        raise ApiError(404, "COPY_NOT_FOUND", "unknown copy")
    prop = _proposal_for_reservation(conn, reservation_id)
    problem = _pickup_error_code(conn, res, prop, copy, medium_id, now_utc())
    if problem is not None:
        raise ApiError(*problem)
    return _checkout(conn, res, prop, copy, ts, session_id, medium_id)


# --------------------------------------------------------------------------- #
# public operations
# --------------------------------------------------------------------------- #

def start_session(flow_id: str, medium_id: str) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        flow = _load_flow(conn, flow_id)
        medium = _medium(conn, medium_id)
        start = flow.step(flow.start_step_id)
        if start.visibility == "private" and not medium["private_capable"]:
            raise ApiError(409, "MEDIUM_NOT_CAPABLE",
                           "the first step is private and this medium cannot "
                           "present private steps")
        sid = new_token(16)
        session_token, input_token = new_token(), new_token()
        ts = now_iso()
        conn.execute(
            "INSERT INTO session(session_id, flow_id, status, current_step_id, "
            "current_occ, focus_medium, session_token_hash, input_token_hash, "
            "created_at) VALUES (?, ?, 'active', ?, 1, ?, ?, ?, ?)",
            (sid, flow_id, start.step_id, medium_id,
             hash_token(session_token), hash_token(input_token), ts))
        conn.execute(
            "INSERT INTO step_occurrence(session_id, occ, step_id, entered_at, "
            "status) VALUES (?, 1, ?, ?, 'pending')", (sid, start.step_id, ts))
        conn.commit()
        row = _locked_session(conn, sid)
        payload = _state_payload(conn, row, flow, medium_id, session_token)
    payload["session_token"] = session_token
    payload["input_token"] = input_token
    return payload


def get_state(session_id: str, medium_id: str,
              session_token: str | None = None) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _medium(conn, medium_id)
        row = _locked_session(conn, session_id)
        row = _expire_handoff_if_needed(conn, row)
        flow = _load_flow(conn, row["flow_id"])
        payload = _state_payload(conn, row, flow, medium_id, session_token)
        conn.commit()
    return payload


def create_handoff(session_id: str, medium_id: str, session_token: str,
                   input_token: str, to_medium_id: str) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _locked_session(conn, session_id)
        _require_active(row)
        row = _expire_handoff_if_needed(conn, row)
        _auth_focus(conn, row, medium_id, session_token, input_token)
        target = _medium(conn, to_medium_id)
        if target["medium_id"] == medium_id:
            raise ApiError(409, "SAME_MEDIUM",
                           "target medium must differ from the current focus")
        # Any earlier pending handoff is rendered unusable; the old focus is
        # unaffected until a new handoff is actually confirmed.
        if row["handoff_id"]:
            conn.execute(
                "UPDATE handoff SET status='superseded' WHERE handoff_id=? "
                "AND status='pending'", (row["handoff_id"],))
        handoff_id, code = new_token(12), new_token(9)
        ts, expiry = now_iso(), expires_iso(HANDOFF_TTL_SECONDS)
        conn.execute(
            "INSERT INTO handoff(handoff_id, session_id, from_medium, to_medium, "
            "step_id, occ, code_hash, status, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
            (handoff_id, session_id, medium_id, to_medium_id,
             row["current_step_id"], row["current_occ"], hash_token(code),
             ts, expiry))
        conn.execute(
            "UPDATE session SET handoff_id=?, handoff_expires_at=? "
            "WHERE session_id=?", (handoff_id, expiry, session_id))
        conn.commit()
    # Deliberately contains no step/prompt/answer material: only the session,
    # the current occurrence and a short-lived code.
    return {
        "handoff_id": handoff_id,
        "code": code,
        "session_id": session_id,
        "from_medium": medium_id,
        "to_medium": to_medium_id,
        "occ": row["current_occ"],
        "created_at": ts,
        "expires_at": expiry,
        "ttl_seconds": HANDOFF_TTL_SECONDS,
    }


def confirm_handoff(handoff_id: str, code: str, session_token: str) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        h = conn.execute(
            "SELECT * FROM handoff WHERE handoff_id=?", (handoff_id,)
        ).fetchone()
        if h is None:
            raise ApiError(404, "HANDOFF_NOT_FOUND", "unknown handoff")
        row = _locked_session(conn, h["session_id"])
        _require_active(row)
        if not session_token or hash_token(session_token) != row["session_token_hash"]:
            raise ApiError(401, "BAD_CREDENTIAL", "invalid session credential")
        if h["status"] != "pending":
            raise ApiError(410, "HANDOFF_NOT_PENDING",
                           f"handoff is {h['status']}")
        if parse_iso(h["expires_at"]) <= now_utc():
            conn.execute(
                "UPDATE handoff SET status='expired' WHERE handoff_id=?",
                (handoff_id,))
            conn.execute(
                "UPDATE session SET handoff_id=NULL, handoff_expires_at=NULL "
                "WHERE session_id=?", (row["session_id"],))
            conn.commit()
            raise ApiError(410, "HANDOFF_EXPIRED", "handoff has expired")
        if not code or hash_token(code) != h["code_hash"]:
            raise ApiError(403, "BAD_HANDOFF_CODE", "invalid confirmation code")
        if h["occ"] != row["current_occ"]:
            # The session moved on (an answer or revocation happened on the
            # old focus).  This handoff can never take the focus.
            conn.execute(
                "UPDATE handoff SET status='superseded' WHERE handoff_id=?",
                (handoff_id,))
            conn.commit()
            raise ApiError(409, "OCC_MOVED",
                           "session advanced past this handoff's occurrence")
        target = _medium(conn, h["to_medium"])
        flow = _load_flow(conn, row["flow_id"])
        cur_step = flow.step(row["current_step_id"])
        if cur_step.visibility == "private" and not target["private_capable"]:
            # Focus must not move: old medium keeps it.  The pending handoff
            # stays open so another, capable medium can still be chosen.
            raise ApiError(409, "TARGET_NOT_CAPABLE",
                           "target medium cannot present the current private step")
        ts = now_iso()
        conn.execute(
            "UPDATE handoff SET status='confirmed', confirmed_at=? "
            "WHERE handoff_id=?", (ts, handoff_id))
        conn.execute(
            "UPDATE session SET focus_medium=?, handoff_id=NULL, "
            "handoff_expires_at=NULL WHERE session_id=?",
            (target["medium_id"], row["session_id"]))
        new_input_token = new_token()
        conn.execute(
            "UPDATE session SET input_token_hash=? WHERE session_id=?",
            (hash_token(new_input_token), row["session_id"]))
        conn.commit()
        row = _locked_session(conn, row["session_id"])
        payload = _state_payload(conn, row, flow, target["medium_id"],
                                 session_token)
    # Caller cannot recover the plaintext otherwise; it is delivered exactly
    # once, to the newly confirmed focus.
    payload["input_token"] = new_input_token
    return payload


def submit_answer(session_id: str, medium_id: str, session_token: str,
                  input_token: str, occ: int, value: str) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _locked_session(conn, session_id)
        _require_active(row)
        row = _expire_handoff_if_needed(conn, row)
        _auth_focus(conn, row, medium_id, session_token, input_token)
        if occ != row["current_occ"]:
            raise ApiError(409, "OCC_MISMATCH",
                           "answer does not target the current occurrence")
        occ_row = conn.execute(
            "SELECT * FROM step_occurrence WHERE session_id=? AND occ=?",
            (session_id, occ)).fetchone()
        if occ_row["status"] != "pending":
            raise ApiError(409, "OCC_NOT_PENDING",
                           "this occurrence is no longer awaiting an answer")
        flow = _load_flow(conn, row["flow_id"])
        step = flow.step(row["current_step_id"])
        if step.terminal:
            raise ApiError(422, "TERMINAL_STEP",
                           "terminal step requires the end action, not an answer")
        allowed = {c.value for c in step.choices}
        if value not in allowed:
            raise ApiError(422, "INVALID_VALUE",
                           f"{value!r} is not a declared choice of this step")
        next_id = flow.next_step_id(step.step_id, value)
        next_step = flow.step(next_id)
        focus = _medium(conn, medium_id)
        if next_step.visibility == "private" and not focus["private_capable"]:
            # A private step may only be presented on a medium that holds the
            # private credential; the public medium must hand the session off
            # first.  No state changes when this is raised.
            raise ApiError(409, "MEDIUM_NOT_CAPABLE",
                           "the next step is private; hand the session to a "
                           "private-capable medium before confirming")
        ts = now_iso()
        conn.execute(
            "INSERT INTO answer(session_id, occ, value, submitted_at) "
            "VALUES (?, ?, ?, ?)", (session_id, occ, value, ts))
        conn.execute(
            "UPDATE step_occurrence SET status='answered' "
            "WHERE session_id=? AND occ=?", (session_id, occ))
        new_occ = _max_occ(conn, session_id) + 1
        conn.execute(
            "INSERT INTO step_occurrence(session_id, occ, step_id, entered_at, "
            "status) VALUES (?, ?, ?, ?, 'pending')",
            (session_id, new_occ, next_id, ts))
        conn.execute(
            "UPDATE session SET current_step_id=?, current_occ=? "
            "WHERE session_id=?", (next_id, new_occ, session_id))
        new_input_token = new_token()
        conn.execute(
            "UPDATE session SET input_token_hash=? WHERE session_id=?",
            (hash_token(new_input_token), session_id))
        conn.commit()
        row = _locked_session(conn, session_id)
        payload = _state_payload(conn, row, flow, medium_id, session_token)
    payload["input_token"] = new_input_token
    return payload


def revoke_answer(session_id: str, medium_id: str, session_token: str,
                  input_token: str, occ: int) -> dict:
    """Withdraw a historical answer and everything it led into.

    The target answer, the occurrence it answered and every later occurrence
    (plus their submitted answers) are marked withdrawn/revoked.  The target
    step is re-entered under a brand-new occurrence number, so even when the
    walk reconverges on the same step its answer must be given again.
    Confirmations shared before the withdrawn branch are never erased.
    """
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _locked_session(conn, session_id)
        _require_active(row)
        row = _expire_handoff_if_needed(conn, row)
        _auth_focus(conn, row, medium_id, session_token, input_token)
        answer = conn.execute(
            "SELECT * FROM answer WHERE session_id=? AND occ=?",
            (session_id, occ)).fetchone()
        if answer is None:
            raise ApiError(404, "ANSWER_NOT_FOUND",
                           "no answer exists at this occurrence")
        if answer["revoked_at"] is not None:
            raise ApiError(409, "ANSWER_ALREADY_REVOKED",
                           "answer has already been withdrawn")
        flow = _load_flow(conn, row["flow_id"])
        target_occ_row = conn.execute(
            "SELECT * FROM step_occurrence WHERE session_id=? AND occ=?",
            (session_id, occ)).fetchone()
        target_step = flow.step(target_occ_row["step_id"])
        focus = _medium(conn, medium_id)
        if target_step.visibility == "private" and not focus["private_capable"]:
            raise ApiError(409, "MEDIUM_NOT_CAPABLE",
                           "withdrawing a private answer requires a "
                           "private-capable focus medium")
        ts = now_iso()
        # Withdraw the target answer and its occurrence.
        conn.execute(
            "UPDATE answer SET revoked_at=? WHERE session_id=? AND occ=?",
            (ts, session_id, occ))
        conn.execute(
            "UPDATE step_occurrence SET status='withdrawn' "
            "WHERE session_id=? AND occ=?", (session_id, occ))
        # Everything entered from that answer is downstream: all later occs.
        later = conn.execute(
            "SELECT occ FROM step_occurrence WHERE session_id=? AND occ > ?",
            (session_id, occ)).fetchall()
        for later_row in later:
            conn.execute(
                "UPDATE answer SET revoked_at=? WHERE session_id=? AND occ=? "
                "AND revoked_at IS NULL",
                (ts, session_id, later_row["occ"]))
            conn.execute(
                "UPDATE step_occurrence SET status='withdrawn' "
                "WHERE session_id=? AND occ=?",
                (session_id, later_row["occ"]))
        # Re-enter the target step under a fresh occurrence.
        new_occ = _max_occ(conn, session_id) + 1
        conn.execute(
            "INSERT INTO step_occurrence(session_id, occ, step_id, entered_at, "
            "status) VALUES (?, ?, ?, ?, 'pending')",
            (session_id, new_occ, target_step.step_id, ts))
        conn.execute(
            "UPDATE session SET current_step_id=?, current_occ=? "
            "WHERE session_id=?",
            (target_step.step_id, new_occ, session_id))
        new_input_token = new_token()
        conn.execute(
            "UPDATE session SET input_token_hash=? WHERE session_id=?",
            (hash_token(new_input_token), session_id))
        conn.commit()
        row = _locked_session(conn, session_id)
        payload = _state_payload(conn, row, flow, medium_id, session_token)
    payload["input_token"] = new_input_token
    return payload


def end_session(session_id: str, medium_id: str, session_token: str,
                input_token: str, occ: int,
                pickup: dict | None = None) -> dict:
    """End the session, optionally redeeming a confirmed hold for a copy.

    ``pickup`` carries ``reservation_id``, ``reservation_token`` and
    ``item_code``.  When present, the end only succeeds if the kiosk's
    registered branch, the reservation's live confirmation and the scanned
    copy all agree; the session end, hold redemption and loan creation then
    happen in one transaction so a failed pickup leaves the session running
    and a successful end can never lack a borrowing record.
    """
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _locked_session(conn, session_id)
        _require_active(row)
        row = _expire_handoff_if_needed(conn, row)
        _auth_focus(conn, row, medium_id, session_token, input_token)
        if occ != row["current_occ"]:
            raise ApiError(409, "OCC_MISMATCH",
                           "end action does not target the current occurrence")
        flow = _load_flow(conn, row["flow_id"])
        step = flow.step(row["current_step_id"])
        if not step.terminal:
            raise ApiError(422, "NOT_TERMINAL",
                           "the end action is only valid on a terminal step")
        ts = now_iso()

        receipt = None
        if pickup is not None:
            # All pickup checks run before any state change; nothing below
            # this point may raise for a pickup-shaped reason.
            receipt = _redeem_pickup(
                conn, session_id, medium_id, pickup["reservation_id"],
                pickup["reservation_token"], pickup["item_code"], ts)

        answered = conn.execute(
            "SELECT COUNT(*) AS c FROM answer WHERE session_id=? "
            "AND revoked_at IS NULL", (session_id,)).fetchone()["c"]
        public_marker = json.dumps({"status": "completed", "ended_at": ts})
        private_payload = {
            "ended_at": ts,
            "flow_id": row["flow_id"],
            "terminal_step_id": step.step_id,
            "effective_answers": answered,
        }
        if receipt is not None:
            private_payload["loan_receipt"] = receipt
        private_receipt = json.dumps(private_payload)
        conn.execute(
            "UPDATE session SET status='ended', ended_at=?, "
            "public_end_marker=?, private_end_receipt=?, "
            "handoff_id=NULL, handoff_expires_at=NULL WHERE session_id=?",
            (ts, public_marker, private_receipt, session_id))
        if row["handoff_id"]:
            conn.execute(
                "UPDATE handoff SET status='cancelled' WHERE handoff_id=? "
                "AND status='pending'", (row["handoff_id"],))
        # Rotate even on end: late writes from any medium fail token check.
        conn.execute(
            "UPDATE session SET input_token_hash=? WHERE session_id=?",
            (hash_token(new_token()), session_id))
        conn.commit()
        row = _locked_session(conn, session_id)
        payload = _state_payload(conn, row, flow, medium_id, session_token)
    return payload


def get_handoff_receipt(handoff_id: str, session_token: str) -> dict:
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        h = conn.execute(
            "SELECT * FROM handoff WHERE handoff_id=?", (handoff_id,)
        ).fetchone()
        if h is None:
            raise ApiError(404, "HANDOFF_NOT_FOUND", "unknown handoff")
        row = _locked_session(conn, h["session_id"])
        if not session_token or hash_token(session_token) != row["session_token_hash"]:
            raise ApiError(401, "BAD_CREDENTIAL", "invalid session credential")
        if h["status"] == "pending" and parse_iso(h["expires_at"]) <= now_utc():
            conn.execute(
                "UPDATE handoff SET status='expired' WHERE handoff_id=?",
                (handoff_id,))
            conn.execute(
                "UPDATE session SET handoff_id=NULL, handoff_expires_at=NULL "
                "WHERE session_id=?", (row["session_id"],))
            conn.commit()
            h = conn.execute(
                "SELECT * FROM handoff WHERE handoff_id=?", (handoff_id,)
            ).fetchone()
        else:
            conn.commit()
    # Receipt carries only handoff metadata, never step content, so it is
    # safe under both visibilities.
    return {
        "handoff_id": h["handoff_id"],
        "session_id": h["session_id"],
        "from_medium": h["from_medium"],
        "to_medium": h["to_medium"],
        "occ": h["occ"],
        "status": h["status"],
        "created_at": h["created_at"],
        "expires_at": h["expires_at"],
        "confirmed_at": h["confirmed_at"],
    }
