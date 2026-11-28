"""Pydantic request schemas for the HTTP API."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StartSessionRequest(StrictModel):
    flow_id: str = Field(min_length=1, max_length=80)
    medium_id: str = Field(min_length=1, max_length=80)


class RegisterMediumRequest(StrictModel):
    medium_id: str = Field(min_length=1, max_length=80)
    kind: str = Field(min_length=1, max_length=80)
    private_capable: bool


class HandoffCreateRequest(StrictModel):
    to_medium_id: str = Field(min_length=1, max_length=80)


class HandoffConfirmRequest(StrictModel):
    handoff_id: str = Field(min_length=8)
    code: str = Field(min_length=4, max_length=64)


class AnswerRequest(StrictModel):
    occ: int = Field(ge=1)
    value: str = Field(min_length=1, max_length=200)


class OccRequest(StrictModel):
    occ: int = Field(ge=1)


class PickupRequest(StrictModel):
    """Optional pickup payload on the session end action."""

    reservation_id: str = Field(min_length=1, max_length=80)
    reservation_token: str = Field(min_length=8)
    item_code: str = Field(min_length=1, max_length=80)


class EndRequest(StrictModel):
    occ: int = Field(ge=1)
    pickup: PickupRequest | None = None


class BranchRequest(StrictModel):
    branch_id: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=200)


class MediumBranchRequest(StrictModel):
    medium_id: str = Field(min_length=1, max_length=80)
    branch_id: str = Field(min_length=1, max_length=80)


class TitleRequest(StrictModel):
    title_id: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=500)


class CopyRequest(StrictModel):
    item_code: str = Field(min_length=1, max_length=80)
    title_id: str = Field(min_length=1, max_length=80)
    branch_id: str = Field(min_length=1, max_length=80)


class ReturnRequest(StrictModel):
    item_code: str = Field(min_length=1, max_length=80)
    return_branch: str = Field(min_length=1, max_length=80)


class ReservationRequest(StrictModel):
    title_id: str = Field(min_length=1, max_length=80)
    # Ordered branch preference list; may be empty to accept any branch.
    preferred_branches: list[str] = Field(default_factory=list, max_length=50)


class ReservationTokenRequest(StrictModel):
    reservation_token: str = Field(min_length=8)
    # Optional: pin the confirmation to the exact offer that was shown.
    proposal_id: str | None = Field(default=None, min_length=1, max_length=80)


class StaffLoanRequest(StrictModel):
    reservation_id: str = Field(min_length=1, max_length=80)
    item_code: str = Field(min_length=1, max_length=80)


# --------------------------------------------------------------------------- #
# branch inventory
# --------------------------------------------------------------------------- #


class InventoryOpenRequest(StrictModel):
    branch_id: str = Field(min_length=1, max_length=80)


class InventoryScanRequest(StrictModel):
    # A barcode of a physical copy on the shelves — never a loan/return
    # request identifier.
    item_code: str = Field(min_length=1, max_length=80)


class InventoryRecoveryRequest(StrictModel):
    item_code: str = Field(min_length=1, max_length=80)
    branch_id: str = Field(min_length=1, max_length=80)
    # The marked_missing disposition that created the current missing round.
    disposition_id: str = Field(min_length=8, max_length=80)
