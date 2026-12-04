"""The clean app-side entitlement API: can_start_session() + entitlements()."""

from __future__ import annotations

import pytest

from license_service import _crypto as svc_crypto
from license_service import tokens as svc_tokens
from trove_license.account import Account
from trove_license.entitlements import EntitlementManager, OFFLINE_GRACE_SECONDS

NOW = 1_700_000_000
FP = "fp-test"


@pytest.fixture
def svc_seed():
    return svc_crypto.gen_private_seed()


@pytest.fixture
def svc_pub(svc_seed):
    return svc_crypto.public_from_seed(svc_seed)


@pytest.fixture
def manager(state_dir, svc_pub):
    acct = Account.load_or_create()
    return EntitlementManager(acct, public_key=svc_pub, fingerprint=FP)


def _paid_token(seed, acct, *, expiry):
    return svc_tokens.mint_entitlement(
        private_seed=seed,
        account_id=acct.account_id,
        tier="paid",
        machine_fingerprint=FP,
        activation_id="act-1",
        expiry=expiry,
        issued_at=NOW,
    )


def test_fresh_account_needs_server(manager):
    allowed, reason, remaining = manager.can_start_session(now=NOW)
    assert allowed is True
    assert reason == "needs_server_confirmation"
    assert remaining is None
    ent = manager.entitlements(now=NOW)
    assert ent["tier"] == "free"
    assert ent["paid"] is False
    assert ent["free_limit"] == 5


def test_free_quota_remaining(manager):
    manager.store_quota(
        {"remaining": 3, "limit": 5, "window_reset_at": NOW + 1000, "max_session_seconds": 3600}
    )
    allowed, reason, remaining = manager.can_start_session(now=NOW)
    assert (allowed, reason, remaining) == (True, "free_quota", 3)


def test_free_quota_exhausted(manager):
    manager.store_quota(
        {"remaining": 0, "limit": 5, "window_reset_at": NOW + 1000, "max_session_seconds": 3600}
    )
    allowed, reason, remaining = manager.can_start_session(now=NOW)
    assert (allowed, reason, remaining) == (False, "free_quota_exhausted", 0)


def test_exhausted_but_window_rolled(manager):
    manager.store_quota(
        {"remaining": 0, "limit": 5, "window_reset_at": NOW - 10, "max_session_seconds": 3600}
    )
    allowed, reason, remaining = manager.can_start_session(now=NOW)
    assert allowed is True
    assert reason == "window_rolled_needs_server"


def test_paid_token_active_is_unlimited(manager, svc_seed):
    token = _paid_token(svc_seed, manager.account, expiry=NOW + 10_000)
    manager.store_token(token)
    allowed, reason, remaining = manager.can_start_session(now=NOW)
    assert (allowed, reason, remaining) == (True, "paid", None)
    ent = manager.entitlements(now=NOW)
    assert ent["paid"] is True
    assert ent["tier"] == "paid"
    assert ent["token_status"] == "active"


def test_paid_token_offline_grace(manager, svc_seed):
    # Expired 1 hour ago, well within the offline-grace window.
    token = _paid_token(svc_seed, manager.account, expiry=NOW - 3600)
    manager.store_token(token)
    allowed, reason, _ = manager.can_start_session(now=NOW)
    assert allowed is True
    assert reason == "paid_offline_grace"
    assert manager.entitlements(now=NOW)["token_status"] == "grace"


def test_paid_token_past_grace_falls_back_to_free(manager, svc_seed):
    token = _paid_token(svc_seed, manager.account, expiry=NOW - OFFLINE_GRACE_SECONDS - 10)
    manager.store_token(token)
    # No quota snapshot cached -> treated as free, must ask the server.
    allowed, reason, _ = manager.can_start_session(now=NOW)
    assert allowed is True
    assert reason == "needs_server_confirmation"
    assert manager.entitlements(now=NOW)["paid"] is False


def test_token_bound_to_other_machine_is_ignored(manager, svc_seed):
    token = svc_tokens.mint_entitlement(
        private_seed=svc_seed,
        account_id=manager.account.account_id,
        tier="paid",
        machine_fingerprint="SOME-OTHER-MACHINE",
        activation_id="act-1",
        expiry=NOW + 10_000,
        issued_at=NOW,
    )
    manager.store_token(token)
    ent = manager.entitlements(now=NOW)
    assert ent["paid"] is False
    assert ent["token_status"] == "invalid"
