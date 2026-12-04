"""Shared fixtures for the Trove licensing tests.

Keeps every test hermetic: an isolated on-disk state dir for the app side, and a
freshly-keyed service with a temp SQLite DB and an injectable clock so quota and
1h-cap behaviour can be driven deterministically.
"""

from __future__ import annotations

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
from license_service.store import Store  # noqa: E402


class Clock:
    """A mutable fake clock; ``now`` is both read by the server and used to sign."""

    def __init__(self, t: int = 1_700_000_000) -> None:
        self.t = int(t)

    def __call__(self) -> int:
        return self.t

    def advance(self, seconds: int) -> None:
        self.t += int(seconds)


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
def settings(tmp_path, service_seed) -> Settings:
    """Short windows keep quota/cap tests fast; keys are ephemeral per test."""
    return Settings(
        private_seed=service_seed,
        public_key=svc_crypto.public_from_seed(service_seed),
        db_path=str(tmp_path / "metering.sqlite3"),
        free_session_limit=5,
        free_window_seconds=100,  # tiny rolling window for fast tests
        max_session_seconds=10,  # tiny "1h" cap for fast tests
        token_ttl_seconds=3600,
        paid_term_seconds=1000,
        request_max_skew_seconds=300,
    )


@pytest.fixture
def service_public_key(settings) -> bytes:
    return settings.public_key


@pytest.fixture
def app(settings, clock):
    store = Store(settings.db_path)
    application = create_app(settings=settings, store=store, time_fn=clock)
    yield application
    store.close()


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
