"""HTTP routes.

Auth headers
------------
``X-Medium-Id``    – the physical access point issuing the request.
``X-Session-Token`` – the personal credential (private proof of identity).
``X-Input-Token``  – the current focus/occurrence write token.

A missing session token is allowed only on read-only state inspection, which
then receives the redacted public projection.
"""
from __future__ import annotations

from fastapi import APIRouter, Header, Request

from .. import engine
from ..database import db_conn
from ..engine import ApiError
from ..flow import FlowDef, save_flow
from ..schemas import (AnswerRequest, HandoffConfirmRequest,
                       HandoffCreateRequest, OccRequest,
                       RegisterMediumRequest, StartSessionRequest)

router = APIRouter(prefix="/api")


def _session_token(x_session_token: str | None) -> str | None:
    return x_session_token


@router.post("/admin/flows", status_code=201)
def create_flow(flow: FlowDef):
    """Staff endpoint: register a directed step graph."""
    try:
        save_flow(flow)
    except ValueError as exc:
        raise ApiError(400, "INVALID_FLOW", str(exc))
    return {"flow_id": flow.flow_id, "steps": len(flow.steps),
            "edges": len(flow.edges)}


@router.post("/admin/media", status_code=201)
def register_medium(req: RegisterMediumRequest):
    with db_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO medium(medium_id, kind, private_capable) "
            "VALUES (?, ?, ?)",
            (req.medium_id, req.kind, int(req.private_capable)))
    return {"medium_id": req.medium_id, "kind": req.kind,
            "private_capable": req.private_capable}


@router.get("/media")
def list_media():
    with db_conn() as conn:
        rows = conn.execute("SELECT * FROM medium ORDER BY medium_id").fetchall()
    return [{"medium_id": r["medium_id"], "kind": r["kind"],
             "private_capable": bool(r["private_capable"])} for r in rows]


@router.post("/sessions", status_code=201)
def start_session(req: StartSessionRequest):
    return engine.start_session(req.flow_id, req.medium_id)


@router.get("/sessions/{session_id}")
def get_state(session_id: str, x_medium_id: str = Header(...),
              x_session_token: str | None = Header(default=None)):
    return engine.get_state(session_id, x_medium_id,
                            _session_token(x_session_token))


@router.post("/sessions/{session_id}/input-token")
def get_input_token(session_id: str, x_medium_id: str = Header(...),
                    x_session_token: str = Header(...)):
    return engine.get_input_token(session_id, x_medium_id, x_session_token)


@router.post("/sessions/{session_id}/handoffs", status_code=201)
def create_handoff(session_id: str, req: HandoffCreateRequest,
                   x_medium_id: str = Header(...),
                   x_session_token: str = Header(...),
                   x_input_token: str = Header(...)):
    return engine.create_handoff(session_id, x_medium_id, x_session_token,
                                 x_input_token, req.to_medium_id)


@router.post("/handoffs/confirm")
def confirm_handoff(req: HandoffConfirmRequest,
                    x_session_token: str = Header(...)):
    return engine.confirm_handoff(req.handoff_id, req.code, x_session_token)


@router.get("/handoffs/{handoff_id}/receipt")
def handoff_receipt(handoff_id: str,
                    x_session_token: str = Header(...)):
    return engine.get_handoff_receipt(handoff_id, x_session_token)


@router.post("/sessions/{session_id}/answers", status_code=201)
def submit_answer(session_id: str, req: AnswerRequest,
                  x_medium_id: str = Header(...),
                  x_session_token: str = Header(...),
                  x_input_token: str = Header(...)):
    return engine.submit_answer(session_id, x_medium_id, x_session_token,
                                x_input_token, req.occ, req.value)


@router.post("/sessions/{session_id}/revocations", status_code=201)
def revoke_answer(session_id: str, req: OccRequest,
                  x_medium_id: str = Header(...),
                  x_session_token: str = Header(...),
                  x_input_token: str = Header(...)):
    return engine.revoke_answer(session_id, x_medium_id, x_session_token,
                                x_input_token, req.occ)


@router.post("/sessions/{session_id}/end")
def end_session(session_id: str, req: OccRequest,
                x_medium_id: str = Header(...),
                x_session_token: str = Header(...),
                x_input_token: str = Header(...)):
    return engine.end_session(session_id, x_medium_id, x_session_token,
                              x_input_token, req.occ)
