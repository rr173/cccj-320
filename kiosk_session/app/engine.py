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

from .database import db_conn
from .flow import FlowDef
from .security import expires_iso, hash_token, new_token, now_iso, now_utc, parse_iso

HANDOFF_TTL_SECONDS = float(os.environ.get("KIOSK_HANDOFF_TTL", "300"))


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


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
                input_token: str, occ: int) -> dict:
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
        answered = conn.execute(
            "SELECT COUNT(*) AS c FROM answer WHERE session_id=? "
            "AND revoked_at IS NULL", (session_id,)).fetchone()["c"]
        public_marker = json.dumps({"status": "completed", "ended_at": ts})
        private_receipt = json.dumps({
            "ended_at": ts,
            "flow_id": row["flow_id"],
            "terminal_step_id": step.step_id,
            "effective_answers": answered,
        })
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
