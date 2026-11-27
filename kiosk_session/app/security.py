"""Token generation / hashing and time helpers."""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone


def new_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def hash_token(token: str) -> str:
    # Tokens carry 256 bits of randomness, so a plain SHA-256 at rest is
    # sufficient; bearer secrets are never returned again after issuance
    # except the current input token on an authenticated focus view.
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return now_utc().isoformat()


def parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def expires_iso(ttl_seconds: float) -> str:
    return (now_utc() + timedelta(seconds=ttl_seconds)).isoformat()
