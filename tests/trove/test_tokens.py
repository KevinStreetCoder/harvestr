"""Entitlement-token mint (service) + verify (app). Spec §7."""

from __future__ import annotations

import pytest

from license_service import _crypto as svc_crypto
from license_service import tokens as svc_tokens
from trove_license import tokens as app_tokens


@pytest.fixture
def svc_keys():
    seed = svc_crypto.gen_private_seed()
    return seed, svc_crypto.public_from_seed(seed)


def _mint(seed, **over):
    base = dict(
        private_seed=seed,
        account_id="acct123",
        tier="paid",
        machine_fingerprint="fp-abc",
        activation_id="act-1",
        expiry=2_000_000_000,
        issued_at=1_700_000_000,
    )
    base.update(over)
    return svc_tokens.mint_entitlement(**base)


def test_app_verifies_service_minted_token(svc_keys):
    seed, pub = svc_keys
    token = _mint(seed)
    ent = app_tokens.verify_token(
        token,
        public_key=pub,
        expected_account_id="acct123",
        expected_fingerprint="fp-abc",
        now=1_700_000_100,
    )
    assert ent.is_paid
    assert ent.account_id == "acct123"
    assert ent.machine_fingerprint == "fp-abc"


def test_tampered_payload_fails(svc_keys):
    seed, pub = svc_keys
    token = _mint(seed)
    body_b64, sig_b64 = token.split(".")
    import json

    from trove_license import crypto

    payload = json.loads(crypto.b64u_decode(body_b64))
    payload["tier"] = "paid" if payload["tier"] != "paid" else "paid"
    payload["expiry"] = 9_999_999_999  # try to extend
    forged = crypto.b64u_encode(crypto.canonical_bytes(payload)) + "." + sig_b64
    with pytest.raises(app_tokens.TokenError):
        app_tokens.verify_token(forged, public_key=pub)


def test_wrong_public_key_fails(svc_keys):
    seed, _pub = svc_keys
    other_pub = svc_crypto.public_from_seed(svc_crypto.gen_private_seed())
    token = _mint(seed)
    with pytest.raises(app_tokens.TokenError):
        app_tokens.verify_token(token, public_key=other_pub)


def test_expired_token_rejected(svc_keys):
    seed, pub = svc_keys
    token = _mint(seed, expiry=1_700_000_000)
    with pytest.raises(app_tokens.TokenError):
        app_tokens.verify_token(token, public_key=pub, now=1_700_000_500)
    # ...but decodes with check_expiry=False (used for offline grace).
    ent = app_tokens.verify_token(
        token, public_key=pub, now=1_700_000_500, check_expiry=False
    )
    assert ent.is_expired(1_700_000_500)


def test_account_and_fingerprint_binding(svc_keys):
    seed, pub = svc_keys
    token = _mint(seed)
    with pytest.raises(app_tokens.TokenError):
        app_tokens.verify_token(token, public_key=pub, expected_account_id="other")
    with pytest.raises(app_tokens.TokenError):
        app_tokens.verify_token(token, public_key=pub, expected_fingerprint="other-fp")


def test_pubkey_resolution_from_env(svc_keys, monkeypatch):
    seed, pub = svc_keys
    from trove_license import crypto

    monkeypatch.setenv("TROVE_LICENSE_PUBKEY", crypto.b64u_encode(pub))
    token = _mint(seed)
    ent = app_tokens.verify_token(token, now=1_700_000_100)  # no explicit key
    assert ent.account_id == "acct123"
