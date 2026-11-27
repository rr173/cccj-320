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
