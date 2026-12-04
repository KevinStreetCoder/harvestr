"""Admin API + account-overview tests against a REAL Postgres (no mocks).

Covers the website's server side: the admin-token gate, aggregate stats,
account listing/detail by opaque id, subscription grant/extend/revoke, free
quota override/reset, and the read-only /account/overview the status page uses.

Reuses the shared fixtures in ``conftest.py`` (real migrated Postgres, injectable
clock, request-signing helper). The admin surface needs a non-empty admin token,
so these build the app from ``settings`` with ``admin_token`` set.
"""

from __future__ import annotations

import dataclasses

import pytest
from fastapi.testclient import TestClient

from license_service.app import create_app
from license_service.store import Store
from trove_license.account import Account

ADMIN = "test-admin-secret-0123"


@pytest.fixture
def admin_settings(settings):
    return dataclasses.replace(settings, admin_token=ADMIN)


@pytest.fixture
def admin_app(admin_settings, clock, pg_engine):
    return create_app(settings=admin_settings, store=Store(pg_engine), time_fn=clock)


@pytest.fixture
def admin_client(admin_app):
    with TestClient(admin_app) as c:
        yield c


def _h(token=ADMIN):
    return {"X-Trove-Admin-Token": token}


def _make_account(admin_client, call) -> Account:
    """Register a fresh anonymous account by making one signed read."""
    acct = Account.generate()
    r = call(admin_client, acct, "GET", "/account/overview")
    assert r.status_code == 200
    return acct


# --- auth gate -------------------------------------------------------------

def test_admin_requires_token(admin_client):
    assert admin_client.get("/admin/api/stats").status_code == 401       # missing
    assert admin_client.get("/admin/api/stats", headers=_h("nope")).status_code == 401  # wrong
    assert admin_client.get("/admin/api/stats", headers=_h()).status_code == 200


def test_admin_disabled_without_configured_token(client):
    # The default `client` fixture has admin_token="" -> admin is disabled (403).
    r = client.get("/admin/api/stats", headers=_h())
    assert r.status_code == 403
    assert r.json()["reason"] == "admin_disabled"


def test_admin_accepts_bearer(admin_client):
    r = admin_client.get("/admin/api/stats", headers={"Authorization": f"Bearer {ADMIN}"})
    assert r.status_code == 200


# --- account overview (status page) ---------------------------------------

def test_overview_reports_free_quota_without_consuming(admin_client, call):
    acct = _make_account(admin_client, call)
    for _ in range(3):
        ov = call(admin_client, acct, "GET", "/account/overview").json()
        assert ov["tier"] == "free"
        assert ov["paid"] is False
        assert ov["limit"] == 5
        assert ov["used"] == 0           # overview never creates a session
        assert ov["remaining"] == 5
        assert ov["max_session_seconds"] == 10  # test cap


def test_overview_tracks_session_usage(admin_client, call):
    acct = _make_account(admin_client, call)
    call(admin_client, acct, "POST", "/session/start", {})
    call(admin_client, acct, "POST", "/session/start", {})
    ov = call(admin_client, acct, "GET", "/account/overview").json()
    assert ov["used"] == 2
    assert ov["remaining"] == 3


# --- stats -----------------------------------------------------------------

def test_stats_counts(admin_client, call):
    a1 = _make_account(admin_client, call)
    _make_account(admin_client, call)
    call(admin_client, a1, "POST", "/session/start", {})
    stats = admin_client.get("/admin/api/stats", headers=_h()).json()
    assert stats["total_accounts"] == 2
    assert stats["active_free"] == 2
    assert stats["active_paid"] == 0
    assert stats["total_sessions"] == 1
    assert stats["sessions_last_24h"] == 1
    assert len(stats["sessions_hourly_24h"]) == 24
    assert stats["config"]["free_session_limit"] == 5


# --- account listing + detail ---------------------------------------------

def test_list_and_detail(admin_client, call):
    acct = _make_account(admin_client, call)
    listing = admin_client.get("/admin/api/accounts", headers=_h()).json()
    assert listing["total"] == 1
    row = listing["items"][0]
    assert row["account_id"] == acct.account_id
    assert row["tier"] == "free"
    assert row["active"] is False
    assert row["effective_limit"] == 5

    # prefix filter by opaque id
    pref = acct.account_id[:6]
    filtered = admin_client.get(f"/admin/api/accounts?query={pref}", headers=_h()).json()
    assert filtered["total"] == 1
    miss = admin_client.get("/admin/api/accounts?query=ffffffff", headers=_h()).json()
    assert miss["total"] == 0

    detail = admin_client.get(f"/admin/api/accounts/{acct.account_id}", headers=_h()).json()
    assert detail["account"]["account_id"] == acct.account_id
    assert detail["snapshot"]["tier"] == "free"
    assert detail["usage"]["sessions_total"] == 0


def test_detail_unknown_account(admin_client):
    r = admin_client.get("/admin/api/accounts/" + "a" * 32, headers=_h())
    assert r.status_code == 404


def test_detail_bad_account_id(admin_client):
    assert admin_client.get("/admin/api/accounts/not-hex", headers=_h()).status_code == 400


# --- subscription management ----------------------------------------------

def test_grant_revoke_subscription_reflected_in_overview(admin_client, call):
    acct = _make_account(admin_client, call)

    # Grant 30 days -> account becomes paid; overview reflects it.
    r = admin_client.post(
        f"/admin/api/accounts/{acct.account_id}/subscription",
        headers=_h(), json={"action": "grant", "days": 30},
    )
    assert r.status_code == 200 and r.json()["tier"] == "paid"
    ov = call(admin_client, acct, "GET", "/account/overview").json()
    assert ov["paid"] is True and ov["tier"] == "paid"
    assert ov["remaining"] is None       # unlimited
    assert ov["paid_expiry"] is not None

    # The paid account can start sessions beyond the free limit.
    for _ in range(7):
        assert call(admin_client, acct, "POST", "/session/start", {}).json()["allowed"] is True

    # Revoke -> back to free.
    r = admin_client.post(
        f"/admin/api/accounts/{acct.account_id}/subscription",
        headers=_h(), json={"action": "revoke"},
    )
    assert r.status_code == 200 and r.json()["tier"] == "free"
    ov = call(admin_client, acct, "GET", "/account/overview").json()
    assert ov["paid"] is False and ov["tier"] == "free"


def test_extend_adds_to_expiry(admin_client, call, clock):
    acct = _make_account(admin_client, call)
    g = admin_client.post(
        f"/admin/api/accounts/{acct.account_id}/subscription",
        headers=_h(), json={"action": "grant", "days": 10},
    ).json()
    e = admin_client.post(
        f"/admin/api/accounts/{acct.account_id}/subscription",
        headers=_h(), json={"action": "extend", "days": 5},
    ).json()
    assert e["paid_expiry"] == g["paid_expiry"] + 5 * 86400


def test_subscription_bad_action_and_days(admin_client, call):
    acct = _make_account(admin_client, call)
    assert admin_client.post(
        f"/admin/api/accounts/{acct.account_id}/subscription",
        headers=_h(), json={"action": "grant", "days": 0},
    ).status_code == 400
    assert admin_client.post(
        f"/admin/api/accounts/{acct.account_id}/subscription",
        headers=_h(), json={"action": "bogus"},
    ).status_code == 400


# --- free quota override + reset ------------------------------------------

def test_quota_override_changes_free_limit(admin_client, call):
    acct = _make_account(admin_client, call)
    r = admin_client.post(
        f"/admin/api/accounts/{acct.account_id}/quota",
        headers=_h(), json={"action": "set_limit", "limit": 2},
    )
    assert r.status_code == 200
    ov = call(admin_client, acct, "GET", "/account/overview").json()
    assert ov["limit"] == 2 and ov["remaining"] == 2 and ov["free_limit_override"] == 2

    # Two allowed, third blocked at the custom limit.
    assert call(admin_client, acct, "POST", "/session/start", {}).json()["allowed"] is True
    assert call(admin_client, acct, "POST", "/session/start", {}).json()["allowed"] is True
    assert call(admin_client, acct, "POST", "/session/start", {}).json()["allowed"] is False

    # Clear override -> back to the default 5.
    admin_client.post(
        f"/admin/api/accounts/{acct.account_id}/quota",
        headers=_h(), json={"action": "clear_limit"},
    )
    ov = call(admin_client, acct, "GET", "/account/overview").json()
    assert ov["limit"] == 5 and ov["free_limit_override"] is None


def test_quota_reset_frees_the_window(admin_client, call):
    acct = _make_account(admin_client, call)
    for _ in range(5):
        call(admin_client, acct, "POST", "/session/start", {})
    assert call(admin_client, acct, "POST", "/session/start", {}).json()["allowed"] is False

    r = admin_client.post(
        f"/admin/api/accounts/{acct.account_id}/quota",
        headers=_h(), json={"action": "reset"},
    )
    assert r.status_code == 200 and r.json()["removed"] == 5

    ov = call(admin_client, acct, "GET", "/account/overview").json()
    assert ov["used"] == 0 and ov["remaining"] == 5
    assert call(admin_client, acct, "POST", "/session/start", {}).json()["allowed"] is True


def test_quota_mutations_need_admin(admin_client, call):
    acct = _make_account(admin_client, call)
    assert admin_client.post(
        f"/admin/api/accounts/{acct.account_id}/quota", json={"action": "reset"}
    ).status_code == 401


# --- web pages + static assets served -------------------------------------

def test_pages_served(admin_client):
    for path in ("/", "/account", "/upgrade", "/admin"):
        r = admin_client.get(path)
        assert r.status_code == 200
        assert "Trove" in r.text
        assert "text/html" in r.headers["content-type"]


def test_static_assets_served(admin_client):
    css = admin_client.get("/static/trove.css")
    assert css.status_code == 200 and "text/css" in css.headers["content-type"]
    js = admin_client.get("/static/trove-crypto.js")
    assert js.status_code == 200 and "javascript" in js.headers["content-type"]
    words = admin_client.get("/static/bip39_english.txt")
    assert words.status_code == 200 and len(words.text.split()) == 2048


def test_static_rejects_traversal(admin_client):
    assert admin_client.get("/static/..%2Fapp.py").status_code in (404, 400)
    assert admin_client.get("/static/nonexistent.js").status_code == 404
