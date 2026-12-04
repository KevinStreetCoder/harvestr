"""Rate limiting: the sliding-window unit + a per-account 429 through the app."""

from __future__ import annotations

from dataclasses import replace

from license_service.ratelimit import SlidingWindowLimiter


def test_sliding_window_allows_then_blocks():
    t = {"v": 1000.0}
    lim = SlidingWindowLimiter(3, 60, now_fn=lambda: t["v"])
    assert [lim.hit("k")[0] for _ in range(3)] == [True, True, True]
    allowed, retry = lim.hit("k")
    assert allowed is False and retry >= 1
    t["v"] += 61  # whole window elapses -> refills
    assert lim.hit("k")[0] is True


def test_limiter_is_per_key():
    lim = SlidingWindowLimiter(1, 60)
    assert lim.hit("a")[0] is True
    assert lim.hit("b")[0] is True  # different key unaffected
    assert lim.hit("a")[0] is False


def test_limiter_zero_disables():
    lim = SlidingWindowLimiter(0, 60)
    assert lim.hit("k") == (True, 0)


def test_account_rate_limit_returns_429(settings, pg_engine, clock, state_dir):
    from fastapi.testclient import TestClient

    from license_service.app import create_app
    from license_service.store import Store
    from trove_license import signing
    from trove_license.account import Account

    s = replace(settings, rl_account_max=3, rl_account_window=60)
    app = create_app(settings=s, store=Store(pg_engine), time_fn=clock)
    acct = Account.load_or_create()

    with TestClient(app) as tc:
        codes = []
        for _ in range(4):
            headers, _ = signing.sign_request(
                acct, method="GET", path="/license/status",
                body={"machine_fingerprint": "fp"}, timestamp=clock.t,
            )
            r = tc.request("GET", "/license/status",
                           json={"machine_fingerprint": "fp"}, headers=headers)
            codes.append(r.status_code)

    assert codes[:3] == [200, 200, 200]
    assert codes[3] == 429
