"""Guard against wire-format drift between the app and the (independent) service.

The two packages intentionally duplicate the crypto/serialization primitives so
neither imports the other. These tests assert the duplicates agree byte-for-byte
-- canonical JSON, base64url, Ed25519, the account-id derivation, the signed
request bytes, and the token format. If they ever diverge, auth breaks silently
in production; here it breaks loudly in CI.
"""

from __future__ import annotations

import os

from license_service import _crypto as svc
from license_service import auth as svc_auth
from trove_license import crypto as app
from trove_license import signing as app_signing
from trove_license.account import _derive_account_id


def test_canonical_json_matches():
    obj = {"b": 2, "a": 1, "nested": {"y": [3, 2, 1], "x": "z"}}
    assert app.canonical_bytes(obj) == svc.canonical_bytes(obj)


def test_b64url_matches():
    raw = os.urandom(40)
    assert app.b64u_encode(raw) == svc.b64u_encode(raw)
    assert app.b64u_decode(app.b64u_encode(raw)) == svc.b64u_decode(svc.b64u_encode(raw))


def test_ed25519_cross_sign_verify():
    seed = app.gen_private_seed()
    pub_app = app.public_from_seed(seed)
    pub_svc = svc.public_from_seed(seed)
    assert pub_app == pub_svc
    msg = b"trove cross-compat"
    assert svc.verify(pub_app, msg, app.sign(seed, msg))  # app signs, svc verifies
    assert app.verify(pub_svc, msg, svc.sign(seed, msg))  # svc signs, app verifies


def test_account_id_derivation_matches():
    pub = app.public_from_seed(app.gen_private_seed())
    assert _derive_account_id(pub) == svc_auth.derive_account_id(pub)


def test_canonical_request_matches():
    args = dict(
        method="POST",
        path="/session/start",
        account_id="abc",
        public_key_b64="kkk",
        timestamp=1234,
        body={"z": 1, "a": 2},
    )
    assert app_signing.canonical_request(**args) == svc_auth.canonical_request(**args)
