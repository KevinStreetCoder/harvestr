"""Full end-to-end loop against a REAL Postgres (no mocks).

account keypair -> signed request -> service (Postgres-backed) meters the
free-tier quota -> issues a signed entitlement token -> the app verifies it with
the embedded public key. Also asserts the metering rows actually land in
Postgres, so this exercises the real store, not an in-memory stand-in.

Uses the real app-side ``LicenseClient`` + ``EntitlementManager`` over a
transport that speaks to the in-process FastAPI app, with a real clock (so the
client's request timestamps and the server agree).
"""

from __future__ import annotations

from sqlalchemy import text

from license_service.app import create_app
from license_service.store import Store
from trove_license import EntitlementManager, LicenseClient
from trove_license.account import Account


class _TestClientTransport:
    """Adapts a FastAPI TestClient to the LicenseClient Transport protocol."""

    def __init__(self, tc):
        self._tc = tc

    def request(self, method, path, *, headers, json):
        r = self._tc.request(method, path, headers=headers, json=json)
        try:
            body = r.json()
        except Exception:
            body = {}
        return r.status_code, body


def test_full_loop_account_to_entitlement_over_postgres(
    settings, pg_engine, state_dir, service_public_key
):
    from fastapi.testclient import TestClient

    store = Store(pg_engine)
    app = create_app(settings=settings, store=store)  # real clock
    app.state.vouchers = {"E2E-VOUCHER"}

    with TestClient(app) as tc:
        # DB is reachable / healthy.
        assert tc.get("/healthz").json()["db"] == "ok"

        account = Account.load_or_create()  # generates keypair + recovery phrase
        fp = "fp-e2e"
        manager = EntitlementManager(account, public_key=service_public_key, fingerprint=fp)
        client = LicenseClient(
            account, _TestClientTransport(tc), manager=manager, fingerprint=fp
        )

        # 1) Free-tier metering, server-authoritative in Postgres.
        first = client.session_start()
        assert first["allowed"] is True
        assert first["remaining"] == 4
        allowed, reason, remaining = client.manager.can_start_session()
        assert (allowed, reason, remaining) == (True, "free_quota", 4)

        for _ in range(4):
            client.session_start()
        blocked = client.session_start()
        assert blocked["allowed"] is False
        assert blocked["reason"] == "free_quota_exhausted"

        # 2) Prove the usage really persisted to Postgres (5 allowed sessions).
        with pg_engine.connect() as conn:
            n_sessions = conn.execute(
                text("SELECT count(*) FROM sessions WHERE account_id = :a"),
                {"a": account.account_id},
            ).scalar_one()
            tier = conn.execute(
                text("SELECT tier FROM accounts WHERE account_id = :a"),
                {"a": account.account_id},
            ).scalar_one()
        assert n_sessions == 5
        assert tier == "free"

        # 3) Activate (dev voucher) -> server mints a signed entitlement token;
        #    the app verifies it with ONLY the embedded public key.
        act = client.license_activate(voucher="E2E-VOUCHER")
        assert act["token"]
        ent = client.manager.entitlements()
        assert ent["paid"] is True
        assert ent["tier"] == "paid"
        allowed, reason, _ = client.manager.can_start_session()
        assert (allowed, reason) == (True, "paid")

        # 4) The upgrade is reflected in Postgres too.
        with pg_engine.connect() as conn:
            tier = conn.execute(
                text("SELECT tier FROM accounts WHERE account_id = :a"),
                {"a": account.account_id},
            ).scalar_one()
        assert tier == "paid"
