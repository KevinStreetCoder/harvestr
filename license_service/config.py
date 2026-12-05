"""Service configuration + signing-key management.

The service holds the **private** signing key and exposes only the matching
**public** key (spec §7, §9.1). The key is loaded from, in order:

1. ``$TROVE_SERVICE_PRIVKEY`` (base64url raw seed) -- for deployment/secret stores.
2. ``$TROVE_SERVICE_KEY_FILE`` (a file containing the base64url seed).
3. A key file under the data dir (``$TROVE_SERVICE_DATA_DIR`` or ``./.license_service``),
   generated on first run with owner-only permissions if absent.

Tunables (free-tier window/limit, 1h cap, token lifetime, clock skew) are read
from the environment so tests can shrink them, with the spec defaults baked in.

The **admin console** is gated by ``$TROVE_ADMIN_TOKEN`` -- a shared secret,
separate from the per-account keypair auth. When it is unset the admin API and
console are disabled (every admin call returns 403), so a service never exposes
them by accident.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from . import _crypto


def data_dir() -> Path:
    base = Path(os.environ.get("TROVE_SERVICE_DATA_DIR", ".license_service"))
    base.mkdir(parents=True, exist_ok=True)
    return base


def _load_or_create_seed() -> bytes:
    env = os.environ.get("TROVE_SERVICE_PRIVKEY")
    if env:
        return _crypto.b64u_decode(env)

    key_file_env = os.environ.get("TROVE_SERVICE_KEY_FILE")
    key_file = Path(key_file_env) if key_file_env else data_dir() / "service_ed25519.key"
    if key_file.exists():
        return _crypto.b64u_decode(key_file.read_text(encoding="utf-8").strip())

    seed = _crypto.gen_private_seed()
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text(_crypto.b64u_encode(seed), encoding="utf-8")
    try:
        os.chmod(key_file, stat.S_IRUSR | stat.S_IWUSR)  # 0600 best-effort
    except OSError:
        pass
    return seed


@dataclass
class Settings:
    """Runtime settings. Instantiate once and share (see :func:`get_settings`)."""

    private_seed: bytes
    public_key: bytes
    database_url: str
    db_pool_size: int
    db_max_overflow: int
    free_session_limit: int
    free_window_seconds: int
    max_session_seconds: int
    token_ttl_seconds: int
    paid_term_seconds: int
    request_max_skew_seconds: int
    # Multi-device: how many machines one paid account may be activated on at
    # once (spec §6.2). Re-activating an already-bound device is free; a new
    # device past this count is rejected until one is deactivated.
    max_activations: int = 2
    # Referral program (account growth only, spec §6.2): bonus free sessions for
    # the new account that redeems a code, and a smaller bonus for the referrer,
    # capped so codes can't be farmed without limit. Pure account perks, no money.
    referral_bonus_sessions: int = 3
    referral_referrer_bonus: int = 1
    referral_referrer_cap: int = 25
    admin_token: str = ""
    log_level: str = "INFO"
    log_json: bool = True
    # Rate limiting (high-load / abuse protection, spec §9.1). In-memory only;
    # 0 disables a limiter. Generous defaults so normal clients never hit them.
    rl_account_max: int = 120
    rl_account_window: int = 60
    rl_ip_max: int = 300
    rl_ip_window: int = 60
    # --- payments (crypto / BTCPay), spec §7 -------------------------------
    # Single source of truth for whether live checkout is on. Default OFF, so
    # the public /upgrade page stays "coming soon" and NOTHING is charged until
    # the operator flips TROVE_PAYMENTS_ENABLED=1 with a provisioned BTCPay.
    payments_enabled: bool = False
    # "mock" runs the whole invoice -> webhook -> entitlement flow locally with
    # no external server; "real" talks to a BTCPay Greenfield API.
    btcpay_mode: str = "mock"
    plan_price: str = "12.00"
    plan_currency: str = "USD"
    btcpay_url: str = ""
    btcpay_api_key: str = ""
    btcpay_store_id: str = ""
    btcpay_webhook_secret: str = ""

    @property
    def public_key_b64(self) -> str:
        return _crypto.b64u_encode(self.public_key)

    @classmethod
    def from_env(cls) -> "Settings":
        seed = _load_or_create_seed()
        url = os.environ.get("TROVE_DATABASE_URL") or os.environ.get("DATABASE_URL")
        if not url:
            raise RuntimeError(
                "TROVE_DATABASE_URL (or DATABASE_URL) is required, e.g. "
                "postgresql+psycopg://trove:trove@localhost:5432/trove"
            )
        return cls(
            private_seed=seed,
            public_key=_crypto.public_from_seed(seed),
            database_url=url,
            db_pool_size=int(os.environ.get("TROVE_DB_POOL_SIZE", "5")),
            db_max_overflow=int(os.environ.get("TROVE_DB_MAX_OVERFLOW", "10")),
            free_session_limit=int(os.environ.get("TROVE_FREE_LIMIT", "5")),
            free_window_seconds=int(os.environ.get("TROVE_FREE_WINDOW", str(24 * 3600))),
            max_session_seconds=int(os.environ.get("TROVE_MAX_SESSION", str(3600))),
            token_ttl_seconds=int(os.environ.get("TROVE_TOKEN_TTL", str(14 * 24 * 3600))),
            paid_term_seconds=int(os.environ.get("TROVE_PAID_TERM", str(30 * 24 * 3600))),
            request_max_skew_seconds=int(os.environ.get("TROVE_MAX_SKEW", "300")),
            max_activations=max(1, int(os.environ.get("TROVE_MAX_ACTIVATIONS", "2"))),
            referral_bonus_sessions=max(0, int(os.environ.get("TROVE_REFERRAL_BONUS", "3"))),
            referral_referrer_bonus=max(0, int(os.environ.get("TROVE_REFERRAL_REFERRER_BONUS", "1"))),
            referral_referrer_cap=max(0, int(os.environ.get("TROVE_REFERRAL_REFERRER_CAP", "25"))),
            admin_token=os.environ.get("TROVE_ADMIN_TOKEN", "").strip(),
            log_level=os.environ.get("TROVE_LOG_LEVEL", "INFO"),
            log_json=os.environ.get("TROVE_LOG_JSON", "1") not in ("0", "false", "False"),
            rl_account_max=int(os.environ.get("TROVE_RL_ACCOUNT_MAX", "120")),
            rl_account_window=int(os.environ.get("TROVE_RL_ACCOUNT_WINDOW", "60")),
            rl_ip_max=int(os.environ.get("TROVE_RL_IP_MAX", "300")),
            rl_ip_window=int(os.environ.get("TROVE_RL_IP_WINDOW", "60")),
            payments_enabled=os.environ.get("TROVE_PAYMENTS_ENABLED", "0") in ("1", "true", "True", "yes", "on"),
            btcpay_mode=(os.environ.get("BTCPAY_MODE", "mock") or "mock").strip().lower(),
            plan_price=os.environ.get("TROVE_PLAN_PRICE", "12.00").strip() or "12.00",
            plan_currency=os.environ.get("TROVE_PLAN_CURRENCY", "USD").strip() or "USD",
            btcpay_url=os.environ.get("BTCPAY_URL", "").strip(),
            btcpay_api_key=os.environ.get("BTCPAY_API_KEY", "").strip(),
            btcpay_store_id=os.environ.get("BTCPAY_STORE_ID", "").strip(),
            btcpay_webhook_secret=os.environ.get("BTCPAY_WEBHOOK_SECRET", "").strip(),
        )


_SETTINGS: "Settings | None" = None


def get_settings() -> Settings:
    global _SETTINGS
    if _SETTINGS is None:
        _SETTINGS = Settings.from_env()
    return _SETTINGS


def set_settings(settings: Settings) -> None:
    """Override the singleton (used by tests to inject a temp DB + short windows)."""
    global _SETTINGS
    _SETTINGS = settings
