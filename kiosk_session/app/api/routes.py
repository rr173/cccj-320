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

from fastapi import APIRouter, Header, Response

from .. import engine, inventory, transfer
from ..database import db_conn
from ..engine import ApiError
from ..flow import FlowDef, save_flow
from ..schemas import (AnswerRequest, BranchRequest, CopyRequest, EndRequest,
                       HandoffConfirmRequest, HandoffCreateRequest,
                       InventoryOpenRequest, InventoryRecoveryRequest,
                       InventoryScanRequest, MediumBranchRequest,
                       OccRequest, RegisterMediumRequest, ReservationRequest,
                       ReservationTokenRequest, ReturnRequest,
                       StaffLoanRequest, StartSessionRequest,
                       TransferDispatchRequest, TransferRegisterRequest,
                       TransferReturnRequest, TransferSignRequest,
                       TransferUnboxingRequest, TitleRequest)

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
def end_session(session_id: str, req: EndRequest,
                x_medium_id: str = Header(...),
                x_session_token: str = Header(...),
                x_input_token: str = Header(...)):
    pickup = req.pickup.model_dump() if req.pickup is not None else None
    return engine.end_session(session_id, x_medium_id, x_session_token,
                              x_input_token, req.occ, pickup)


# --------------------------------------------------------------------------- #
# library reservations / hold pickup
# --------------------------------------------------------------------------- #

@router.post("/admin/branches", status_code=201)
def register_branch(req: BranchRequest):
    return engine.register_branch(req.branch_id, req.name)


@router.post("/admin/media/{medium_id}/branch")
def register_medium_branch(medium_id: str, req: MediumBranchRequest):
    if req.medium_id != medium_id:
        raise ApiError(422, "MEDIUM_MISMATCH",
                       "path and body medium ids differ")
    return engine.register_medium_branch(medium_id, req.branch_id)


@router.post("/admin/titles", status_code=201)
def register_title(req: TitleRequest):
    return engine.register_title(req.title_id, req.title)


@router.post("/admin/copies", status_code=201)
def register_copy(req: CopyRequest):
    return engine.register_copy(req.item_code, req.title_id, req.branch_id)


@router.post("/admin/returns", status_code=201)
def register_return(req: ReturnRequest):
    return engine.register_return(req.item_code, req.return_branch)


@router.post("/admin/loans", status_code=201)
def register_loan(req: StaffLoanRequest):
    return engine.register_loan(req.reservation_id, req.item_code)


@router.post("/reservations", status_code=201)
def create_reservation(req: ReservationRequest):
    return engine.create_reservation(req.title_id, req.preferred_branches)


def _reservation_token(x_reservation_token: str) -> str:
    return x_reservation_token


@router.get("/reservations/{reservation_id}")
def get_reservation(reservation_id: str,
                    x_reservation_token: str = Header(...)):
    return engine.get_reservation(reservation_id,
                                  _reservation_token(x_reservation_token))


@router.post("/reservations/{reservation_id}/confirm")
def confirm_reservation(reservation_id: str, req: ReservationTokenRequest,
                        x_reservation_token: str = Header(...)):
    if req.reservation_token != x_reservation_token:
        raise ApiError(401, "BAD_RESERVATION_TOKEN",
                       "body and header credentials differ")
    return engine.confirm_reservation(reservation_id, x_reservation_token,
                                      req.proposal_id)


@router.post("/reservations/{reservation_id}/cancel")
def cancel_reservation(reservation_id: str, req: ReservationTokenRequest,
                       x_reservation_token: str = Header(...)):
    if req.reservation_token != x_reservation_token:
        raise ApiError(401, "BAD_RESERVATION_TOKEN",
                       "body and header credentials differ")
    return engine.cancel_reservation(reservation_id, x_reservation_token)


# --------------------------------------------------------------------------- #
# branch inventory (staff): open / scan / close / dispose / recovery
#
# Scans observe physical copies on the shelves while loans and returns keep
# running; they are a separate workflow from reservation pickup.
# --------------------------------------------------------------------------- #


@router.post("/admin/inventories", status_code=201)
def open_inventory(req: InventoryOpenRequest):
    return inventory.open_inventory(req.branch_id)


@router.get("/admin/inventories")
def list_inventories(branch_id: str | None = None):
    return inventory.list_inventories(branch_id)


@router.get("/admin/inventories/{inventory_id}")
def get_inventory(inventory_id: str):
    return inventory.get_inventory(inventory_id)


@router.post("/admin/inventories/{inventory_id}/scans", status_code=201)
def scan_inventory(inventory_id: str, req: InventoryScanRequest, response: Response):
    payload = inventory.scan_inventory(inventory_id, req.item_code)
    # A repeated scan changes nothing: acknowledge it as an idempotent 200
    # rather than a new 201 resource creation.
    if payload["scan"]["duplicate"]:
        response.status_code = 200
    return payload


@router.post("/admin/inventories/{inventory_id}/close")
def close_inventory(inventory_id: str):
    return inventory.close_inventory(inventory_id)


@router.post("/admin/inventories/{inventory_id}/dispose")
def dispose_inventory(inventory_id: str):
    return inventory.dispose_inventory(inventory_id)


@router.post("/admin/recoveries", status_code=201)
def register_recovery(req: InventoryRecoveryRequest):
    return inventory.register_recovery(
        req.item_code, req.branch_id, req.disposition_id)


@router.get("/admin/dispositions/{disposition_id}")
def get_disposition(disposition_id: str):
    return inventory.get_disposition(disposition_id)


# --------------------------------------------------------------------------- #
# inter-branch transfers (staff): sealed boxes with optional relay branch
#
# Registration only records the manifest/route; the first dispatch is the
# point where copies leave borrowable stock.  Every leg has its own receipt
# that the named receiving branch signs to take custody of the sealed box.
# --------------------------------------------------------------------------- #


@router.post("/admin/transfers", status_code=201)
def register_transfer_box(req: TransferRegisterRequest):
    return transfer.register_box(
        req.box_code, req.origin_branch, req.destination_branch,
        req.item_codes, req.transit_branch)


@router.get("/admin/transfers")
def list_transfer_boxes(status: str | None = None,
                        branch_id: str | None = None):
    return transfer.list_boxes(status, branch_id)


@router.get("/admin/transfers/{box_code}")
def get_transfer_box(box_code: str):
    # Staff look a box up by its barcode to see who holds it, what the next
    # required action is, and the final per-copy outcome.
    return transfer.get_box(box_code)


@router.post("/admin/transfers/{box_code}/dispatch", status_code=201)
def dispatch_transfer_box(box_code: str, req: TransferDispatchRequest):
    return transfer.dispatch_box(box_code, req.from_branch, req.to_branch)


@router.post("/admin/transfers/receipts/{receipt_id}/sign")
def sign_transfer_receipt(receipt_id: str, req: TransferSignRequest):
    return transfer.sign_receipt(receipt_id, req.signing_branch)


@router.get("/admin/transfers/receipts/{receipt_id}")
def get_transfer_receipt(receipt_id: str):
    return transfer.get_receipt(receipt_id)


@router.post("/admin/transfers/{box_code}/unboxing")
def confirm_transfer_unboxing(box_code: str, req: TransferUnboxingRequest):
    return transfer.confirm_unboxing(
        box_code, req.branch_id,
        [line.model_dump() for line in req.decisions])


@router.post("/admin/transfers/{box_code}/return-confirm")
def confirm_transfer_return(box_code: str, req: TransferReturnRequest):
    return transfer.confirm_return(box_code, req.branch_id, req.item_codes)
