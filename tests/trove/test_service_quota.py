"""End-to-end service behaviour: rolling-window quota + 1h cap backstop + auth.

Spec §3 (5 sessions / rolling 24h, 1h cap), §5 (endpoints), §9 (signed requests).
Runs through the real FastAPI app via TestClient with signed requests and an
injected clock (tiny window=100s, cap=10s -- see the ``settings`` fixture).
"""

from __future__ import annotations


def test_pubkey_is_public_and_unsigned(client, settings):
    r = client.get("/pubkey")
    assert r.status_code == 200
    assert r.json()["public_key"] == settings.public_key_b64


def test_unsigned_request_is_rejected(client):
    r = client.post("/session/start", json={"machine_fingerprint": "fp"})
    assert r.status_code == 401
    assert r.json()["reason"] == "missing_auth_headers"


def test_free_quota_allows_five_then_blocks(client, account, call):
    remainings = []
    for _ in range(5):
        r = call(client, account, "POST", "/session/start", {"machine_fingerprint": "fp"})
        assert r.status_code == 200
        data = r.json()
        assert data["allowed"] is True
        assert data["limit"] == 5
        assert data["session_id"]
        remainings.append(data["remaining"])
    assert remainings == [4, 3, 2, 1, 0]

    # 6th within the same window is blocked, with a reset time in the future.
    r = call(client, account, "POST", "/session/start", {"machine_fingerprint": "fp"})
    assert r.status_code == 200
    data = r.json()
    assert data["allowed"] is False
    assert data["reason"] == "free_quota_exhausted"
    assert data["remaining"] == 0
    assert data["session_id"] is None
    assert data["window_reset_at"] is not None


def test_quota_rolls_over_after_window(client, account, call, clock, settings):
    for _ in range(5):
        assert call(client, account, "POST", "/session/start", {"machine_fingerprint": "fp"}).json()["allowed"]
    assert not call(client, account, "POST", "/session/start", {"machine_fingerprint": "fp"}).json()["allowed"]

    # Advance past the rolling window: the old sessions age out, quota refills.
    clock.advance(settings.free_window_seconds + 1)
    data = call(client, account, "POST", "/session/start", {"machine_fingerprint": "fp"}).json()
    assert data["allowed"] is True
    assert data["remaining"] == 4


def test_quota_is_per_account(client, account, call, state_dir):
    """A second account has its own counter (server is per-account_id)."""
    from trove_license.account import Account

    for _ in range(5):
        call(client, account, "POST", "/session/start", {"machine_fingerprint": "fp"})
    assert not call(client, account, "POST", "/session/start", {"machine_fingerprint": "fp"}).json()["allowed"]

    other = Account.generate()
    data = call(client, other, "POST", "/session/start", {"machine_fingerprint": "fp2"}).json()
    assert data["allowed"] is True
    assert data["remaining"] == 4


def test_heartbeat_backstop_stops_at_cap(client, account, call, clock, settings):
    start = call(client, account, "POST", "/session/start", {"machine_fingerprint": "fp"}).json()
    sid = start["session_id"]

    # Before the cap: keep going.
    clock.advance(settings.max_session_seconds - 2)
    hb = call(client, account, "POST", "/session/heartbeat", {"session_id": sid, "elapsed_seconds": 0}).json()
    assert hb["should_stop"] is False
    assert hb["seconds_left"] == 2

    # At/after the cap: server orders a stop even if the client under-reports.
    clock.advance(5)
    hb = call(client, account, "POST", "/session/heartbeat", {"session_id": sid, "elapsed_seconds": 0}).json()
    assert hb["should_stop"] is True
    assert hb["reason"] == "max_session_reached"

    # Session is now closed; further heartbeats say so.
    hb = call(client, account, "POST", "/session/heartbeat", {"session_id": sid, "elapsed_seconds": 0}).json()
    assert hb["should_stop"] is True
    assert hb["reason"] == "session_already_ended"


def test_heartbeat_honours_client_elapsed_even_if_server_clock_lags(client, account, call, settings):
    start = call(client, account, "POST", "/session/start", {"machine_fingerprint": "fp"}).json()
    sid = start["session_id"]
    # Server clock hasn't moved, but the client reports it already hit the cap.
    hb = call(
        client, account, "POST", "/session/heartbeat",
        {"session_id": sid, "elapsed_seconds": settings.max_session_seconds + 5},
    ).json()
    assert hb["should_stop"] is True
    assert hb["reason"] == "max_session_reached"


def test_heartbeat_unknown_session(client, account, call):
    r = call(client, account, "POST", "/session/heartbeat", {"session_id": "nope", "elapsed_seconds": 1})
    assert r.status_code == 404


def test_activate_requires_entitlement_then_mints_token(client, account, call, app, service_public_key):
    # Phase 1: no payments -> activation refused without a voucher.
    r = call(client, account, "POST", "/license/activate", {"machine_fingerprint": "fp"})
    assert r.status_code == 402
    assert r.json()["reason"] == "no_entitlement"

    # Inject a dev voucher (placeholder for the later BTCPay/IPSP webhook).
    app.state.vouchers = {"VOUCHER-1"}
    r = call(client, account, "POST", "/license/activate", {"machine_fingerprint": "fp", "voucher": "VOUCHER-1"})
    assert r.status_code == 200
    token = r.json()["token"]

    # The app can verify the minted token against the service public key.
    from trove_license import tokens as app_tokens

    ent = app_tokens.verify_token(
        token,
        public_key=service_public_key,
        expected_account_id=account.account_id,
        expected_fingerprint="fp",
        now=1_700_000_001,
    )
    assert ent.is_paid


def test_status_returns_free_token_for_free_account(client, account, call, service_public_key):
    r = call(client, account, "GET", "/license/status", {"machine_fingerprint": "fp"})
    assert r.status_code == 200
    data = r.json()
    assert data["entitlements"]["tier"] == "free"
    from trove_license import tokens as app_tokens

    ent = app_tokens.verify_token(
        data["token"], public_key=service_public_key, now=1_700_000_001
    )
    assert ent.tier == "free"
