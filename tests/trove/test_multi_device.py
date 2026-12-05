"""Multi-device license activations (spec 6.2).

A paid account may be activated on up to ``max_activations`` machines (default
2). Re-activating a bound device is free; the next new device is rejected with a
clear reason until one is deactivated. Everything stays zero-PII (opaque
fingerprints, masked in any UI-facing field).

These run against the real Postgres fixture like the rest of the service tests
(they skip when no test DB is available).
"""
from __future__ import annotations

FP1 = "fingerprint-device-aaaa1111"
FP2 = "fingerprint-device-bbbb2222"
FP3 = "fingerprint-device-cccc3333"


def _make_paid(client, account, clock):
    # First signed call registers the account; then grant paid as a payment would.
    client.app.state.store.set_paid(
        account.account_id,
        paid_expiry=clock.t + 1000,
        activation_id="seed",
        machine_fingerprint="seed",
    )


def test_two_devices_activate_third_blocked(client, account, call, clock):
    call(client, account, "GET", "/account/overview")  # register
    _make_paid(client, account, clock)

    r1 = call(client, account, "POST", "/license/activate", {"machine_fingerprint": FP1})
    r2 = call(client, account, "POST", "/license/activate", {"machine_fingerprint": FP2})
    assert r1.status_code == 200 and r1.json()["token"]
    assert r2.status_code == 200 and r2.json()["token"]
    assert r1.json()["entitlements"]["activation_id"] != r2.json()["entitlements"]["activation_id"]

    r3 = call(client, account, "POST", "/license/activate", {"machine_fingerprint": FP3})
    assert r3.status_code == 409
    body = r3.json()
    assert body["reason"] == "activation_limit_reached"
    assert body["active_devices"] == 2 and body["max_activations"] == 2


def test_reactivating_bound_device_is_free(client, account, call, clock):
    call(client, account, "GET", "/account/overview")
    _make_paid(client, account, clock)
    a = call(client, account, "POST", "/license/activate", {"machine_fingerprint": FP1})
    aid = a.json()["entitlements"]["activation_id"]
    again = call(client, account, "POST", "/license/activate", {"machine_fingerprint": FP1})
    assert again.status_code == 200
    assert again.json()["entitlements"]["activation_id"] == aid
    ov = call(client, account, "GET", "/account/overview").json()
    assert ov["activation_count"] == 1


def test_overview_lists_masked_devices(client, account, call, clock):
    call(client, account, "GET", "/account/overview")
    _make_paid(client, account, clock)
    call(client, account, "POST", "/license/activate", {"machine_fingerprint": FP1})
    ov = call(client, account, "GET", "/account/overview", {"machine_fingerprint": FP1}).json()
    assert ov["activation_count"] == 1 and ov["max_activations"] == 2
    dev = ov["activations"][0]
    assert dev["device_masked"].startswith("trove:")
    assert FP1 not in str(dev)  # raw fingerprint never leaves
    assert dev["current"] is True  # matched the fingerprint we sent


def test_deactivate_frees_a_slot(client, account, call, clock):
    call(client, account, "GET", "/account/overview")
    _make_paid(client, account, clock)
    call(client, account, "POST", "/license/activate", {"machine_fingerprint": FP1})
    call(client, account, "POST", "/license/activate", {"machine_fingerprint": FP2})
    assert call(client, account, "POST", "/license/activate", {"machine_fingerprint": FP3}).status_code == 409

    rd = call(client, account, "POST", "/license/deactivate", {"machine_fingerprint": FP2})
    assert rd.status_code == 200 and rd.json()["active_devices"] == 1 and rd.json()["free_slots"] == 1

    assert call(client, account, "POST", "/license/activate", {"machine_fingerprint": FP3}).status_code == 200


def test_deactivate_by_activation_id_and_edge_cases(client, account, call, clock):
    call(client, account, "GET", "/account/overview")
    _make_paid(client, account, clock)
    a = call(client, account, "POST", "/license/activate", {"machine_fingerprint": FP1})
    aid = a.json()["entitlements"]["activation_id"]
    assert call(client, account, "POST", "/license/deactivate", {"activation_id": aid}).status_code == 200
    assert call(client, account, "POST", "/license/deactivate", {"activation_id": "nope"}).status_code == 404
    assert call(client, account, "POST", "/license/deactivate", {}).status_code == 400
