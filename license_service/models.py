"""Pydantic response models (for OpenAPI docs + stable response shapes).

Request bodies are read as raw dicts in :mod:`app` so the signature can be
verified against exactly what the client sent; these models document and shape
the *responses*.
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel


class SessionStartResp(BaseModel):
    allowed: bool
    reason: str
    remaining: Optional[int] = None
    limit: int
    window_reset_at: Optional[int] = None
    max_session_seconds: int
    session_id: Optional[str] = None


class HeartbeatResp(BaseModel):
    ok: bool
    should_stop: bool
    reason: str
    elapsed_seconds: int
    seconds_left: int
    max_session_seconds: int


class Entitlements(BaseModel):
    account_id: str
    tier: str
    expiry: Optional[int] = None
    activation_id: Optional[str] = None
    machine_fingerprint: Optional[str] = None


class LicenseResp(BaseModel):
    token: Optional[str] = None
    entitlements: Entitlements
    reason: str


class PublicKeyResp(BaseModel):
    algorithm: str = "ed25519"
    public_key: str  # base64url raw
