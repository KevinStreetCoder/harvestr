"""Signed-request auth: app signs (trove_license.signing), service verifies
(license_service.auth). Spec §9.1."""

from __future__ import annotations

import pytest

from license_service import auth
from trove_license import signing
from trove_license.account import Account


def _headers(acct, *, method, path, body, ts):
    headers, _ = signing.sign_request(
        acct, method=method, path=path, body=body, timestamp=ts
    )
    return headers


def test_valid_signed_request_authenticates():
    acct = Account.generate()
    body = {"machine_fingerprint": "fp"}
    headers = _headers(acct, method="POST", path="/session/start", body=body, ts=1000)
    ctx = auth.verify_request(
        method="POST",
        path="/session/start",
        headers=headers,
        body=body,
        now=1000,
    )
    assert ctx.account_id == acct.account_id


def test_account_id_is_bound_to_public_key():
    acct = Account.generate()
    assert auth.derive_account_id(acct.public_key) == acct.account_id


def test_tampered_body_rejected():
    acct = Account.generate()
    body = {"machine_fingerprint": "fp"}
    headers = _headers(acct, method="POST", path="/session/start", body=body, ts=1000)
    with pytest.raises(auth.AuthError):
        auth.verify_request(
            method="POST",
            path="/session/start",
            headers=headers,
            body={"machine_fingerprint": "TAMPERED"},
            now=1000,
        )


def test_tampered_path_rejected():
    acct = Account.generate()
    body = {"x": 1}
    headers = _headers(acct, method="POST", path="/session/start", body=body, ts=1000)
    with pytest.raises(auth.AuthError):
        auth.verify_request(
            method="POST", path="/license/activate", headers=headers, body=body, now=1000
        )


def test_stale_timestamp_rejected():
    acct = Account.generate()
    body = {"x": 1}
    headers = _headers(acct, method="POST", path="/session/start", body=body, ts=1000)
    with pytest.raises(auth.AuthError):
        auth.verify_request(
            method="POST",
            path="/session/start",
            headers=headers,
            body=body,
            now=1000 + 10_000,
            max_skew_seconds=300,
        )


def test_spoofed_account_id_rejected():
    """Present a real signature but claim someone else's account id."""
    acct = Account.generate()
    body = {"x": 1}
    headers = _headers(acct, method="POST", path="/session/start", body=body, ts=1000)
    headers[signing.H_ACCOUNT] = "deadbeef" * 4  # id that doesn't match the pubkey
    with pytest.raises(auth.AuthError):
        auth.verify_request(
            method="POST", path="/session/start", headers=headers, body=body, now=1000
        )


def test_missing_headers_rejected():
    with pytest.raises(auth.AuthError):
        auth.verify_request(
            method="POST", path="/session/start", headers={}, body={}, now=1000
        )
