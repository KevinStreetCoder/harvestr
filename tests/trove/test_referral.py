"""Referral program (spec 6.2) -- account-growth codes only.

An account mints an opaque code; a new account redeeming it grants both sides a
small bonus of free sessions. Zero-PII (random codes + integer counters), one
redeem per account (idempotent), self-referral blocked. Nothing here shares
recordings or any content.

Runs against the real Postgres fixture like the rest of the service tests (skips
when no test DB is available).
"""
from __future__ import annotations

from trove_license.account import Account


def _second_account():
    return Account.generate()


def test_mint_code_and_redeem_grants_both_sides(client, account, call, clock):
    call(client, account, "GET", "/account/overview")  # register referrer A
    code = call(client, account, "POST", "/referral/code").json()["code"]
    assert code and code.isalnum() and code.isupper()

    b = _second_account()
    call(client, b, "GET", "/account/overview")
    r = call(client, b, "POST", "/referral/redeem", {"code": code})
    assert r.status_code == 200 and r.json()["ok"]
    assert r.json()["redeem_bonus"] == 3 and r.json()["new_limit"] == 5 + 3

    ov_b = call(client, b, "GET", "/account/overview").json()
    assert ov_b["limit"] == 8 and ov_b["bonus_sessions"] == 3 and ov_b["referred_by"] == code
    ov_a = call(client, account, "GET", "/account/overview").json()
    assert ov_a["bonus_sessions"] == 1 and ov_a["referral_count"] == 1 and ov_a["limit"] == 6


def test_self_referral_blocked(client, account, call):
    call(client, account, "GET", "/account/overview")
    code = call(client, account, "POST", "/referral/code").json()["code"]
    r = call(client, account, "POST", "/referral/redeem", {"code": code})
    assert r.status_code == 400 and r.json()["reason"] == "self_referral"


def test_invalid_code_rejected(client, account, call):
    call(client, account, "GET", "/account/overview")
    r = call(client, account, "POST", "/referral/redeem", {"code": "ZZZZZZZZZZ"})
    assert r.status_code == 404 and r.json()["reason"] == "invalid_code"
    # Malformed (too short / bad chars) is a 400 before any DB lookup.
    assert call(client, account, "POST", "/referral/redeem", {"code": "a!"}).status_code == 400


def test_redeem_is_idempotent(client, account, call, clock):
    call(client, account, "GET", "/account/overview")
    code = call(client, account, "POST", "/referral/code").json()["code"]
    b = _second_account()
    call(client, b, "GET", "/account/overview")
    assert call(client, b, "POST", "/referral/redeem", {"code": code}).status_code == 200
    again = call(client, b, "POST", "/referral/redeem", {"code": code})
    assert again.status_code == 409 and again.json()["reason"] == "already_redeemed"
    # no double grant
    assert call(client, b, "GET", "/account/overview").json()["bonus_sessions"] == 3


def test_code_is_stable_across_calls(client, account, call):
    call(client, account, "GET", "/account/overview")
    c1 = call(client, account, "POST", "/referral/code").json()["code"]
    c2 = call(client, account, "POST", "/referral/code").json()["code"]
    assert c1 == c2
