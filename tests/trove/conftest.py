"""Shared fixtures for the Trove licensing tests.

The service is PostgreSQL-backed, so the service/e2e tests run against a **real
Postgres** (never a mock). Point ``TROVE_TEST_DATABASE_URL`` at one:

* the docker-compose ``db`` (``docker compose up -d db``), or
* any local Postgres, or
* leave it unset and, if Docker is available, the suite spins one up via
  ``testcontainers``.

If no Postgres can be reached, the DB-backed tests ``skip`` with a clear reason
(the pure-crypto tests -- mnemonic, tokens, signing -- still run).

The schema is created by running the **real Alembic migrations** once per
session; each test then runs against truncated tables. The clock is injectable
so quota/cap behaviour is deterministic.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

# Make the repo root importable (trove_license / license_service live there).
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from trove_license import signing  # noqa: E402
from trove_license.account import Account  # noqa: E402
from license_service import _crypto as svc_crypto  # noqa: E402
from license_service.app import create_app  # noqa: E402
from license_service.config import Settings  # noqa: E402
from license_service.db import make_engine  # noqa: E402
from license_service.store import Store  # noqa: E402


class Clock:
    """A mutable fake clock; ``now`` is both read by the server and used to sign."""

    def __init__(self, t: int = 1_700_000_000) -> None:
        self.t = int(t)

    def __call__(self) -> int:
        return self.t

    def advance(self, seconds: int) -> None:
        self.t += int(seconds)


# --- real Postgres resolution ---------------------------------------------

_TC_CONTAINER = None  # keep a reference so testcontainers isn't GC'd mid-session


def _resolve_test_db_url() -> Optional[str]:
    url = os.environ.get("TROVE_TEST_DATABASE_URL")
    if url:
        return url
    # Fall back to spinning up a container if Docker + testcontainers are present.
    try:
        from testcontainers.postgres import PostgresContainer  # type: ignore

        global _TC_CONTAINER
        _TC_CONTAINER = PostgresContainer("postgres:16-alpine", driver="psycopg")
        _TC_CONTAINER.start()
        return _TC_CONTAINER.get_connection_url()
    except Exception:
        return None


@pytest.fixture(scope="session")
def database_url() -> str:
    url = _resolve_test_db_url()
    if not url:
        pytest.skip(
            "No test Postgres: set TROVE_TEST_DATABASE_URL (e.g. the compose db) "
            "or install Docker + testcontainers."
        )
    return url


@pytest.fixture(scope="session")
def _migrated(database_url):
    """Run the real Alembic migrations once against the test database."""
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ROOT / "license_service" / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "license_service" / "migrations"))
    os.environ["TROVE_DATABASE_URL"] = database_url
    command.upgrade(cfg, "head")
    return database_url


@pytest.fixture
def pg_engine(_migrated):
    """Function-scoped engine with freshly truncated tables (test isolation)."""
    from sqlalchemy import text

    engine = make_engine(_migrated, pool_size=2, max_overflow=2)
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE accounts, sessions RESTART IDENTITY CASCADE"))
    yield engine
    engine.dispose()


# --- app-side state --------------------------------------------------------

@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    """Isolate the app-side account/entitlement state file in a temp dir."""
    d = tmp_path / "trove_state"
    monkeypatch.setenv("TROVE_STATE_DIR", str(d))
    return d


@pytest.fixture
def account(state_dir) -> Account:
    return Account.load_or_create()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def service_seed() -> bytes:
    return svc_crypto.gen_private_seed()


@pytest.fixture
def settings(database_url, service_seed) -> Settings:
    """Short windows keep quota/cap tests fast; keys are ephemeral per test."""
    return Settings(
        private_seed=service_seed,
        public_key=svc_crypto.public_from_seed(service_seed),
        database_url=database_url,
        db_pool_size=2,
        db_max_overflow=2,
        free_session_limit=5,
        free_window_seconds=100,  # tiny rolling window for fast tests
        max_session_seconds=10,  # tiny "1h" cap for fast tests
        token_ttl_seconds=3600,
        paid_term_seconds=1000,
        request_max_skew_seconds=300,
        log_json=False,
    )


@pytest.fixture
def service_public_key(settings) -> bytes:
    return settings.public_key


@pytest.fixture
def app(settings, clock, pg_engine):
    store = Store(pg_engine)
    application = create_app(settings=settings, store=store, time_fn=clock)
    return application


@pytest.fixture
def client(app):
    from fastapi.testclient import TestClient

    with TestClient(app) as c:
        yield c


@pytest.fixture
def call(clock):
    """Return a helper that sends an account-signed request through a TestClient.

    Signs with the fake clock's time so the server's skew check passes.
    """

    def _call(
        test_client,
        acct: Account,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
    ):
        headers, _ = signing.sign_request(
            acct, method=method, path=path, body=body, timestamp=clock.t
        )
        return test_client.request(method, path, json=(body or {}), headers=headers)

    return _call
