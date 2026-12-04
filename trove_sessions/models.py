"""The :class:`Session` record stored in the vault.

A session is the user's own logged-in state for one site: the cookies, the
matching User-Agent (pinned, because a UA mismatch invalidates a borrowed
session -- see research in ``docs/PHASE2_FEATURES.md`` §2.2), and a little
metadata the UI needs. Cookie *values* are the only sensitive part; cookie
*names* (``sessionid``, ``auth_token``, ...) are not secret and are safe to
show. :meth:`Session.masked` returns a UI-safe view that never includes a
value.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# Capture scope for a session. "public_only" = use it to improve public
# captures (quality / soft geo-gates); "private_ok" = also allowed to attempt
# the per-site private/paid-show capture path (Feature A), which the owner has
# attested legitimate paid access for.
SCOPE_PUBLIC_ONLY = "public_only"
SCOPE_PRIVATE_OK = "private_ok"
VALID_SCOPES = frozenset({SCOPE_PUBLIC_ONLY, SCOPE_PRIVATE_OK})

# Validation status (set by the per-site validator in a later phase).
STATUS_UNKNOWN = "unknown"
STATUS_VALID = "valid"
STATUS_EXPIRED = "expired"
STATUS_BLOCKED = "blocked"
VALID_STATUSES = frozenset(
    {STATUS_UNKNOWN, STATUS_VALID, STATUS_EXPIRED, STATUS_BLOCKED}
)


def _now() -> int:
    return int(time.time())


@dataclass
class Session:
    """One site's imported login session. ``cookies`` values are SENSITIVE."""

    site: str
    cookies: Dict[str, str]
    user_agent: str = ""
    # Extra request headers to pin alongside the cookies (e.g. an x.com bearer).
    # Values here can be sensitive too, so they are masked like cookies.
    extra_headers: Dict[str, str] = field(default_factory=dict)
    scope: str = SCOPE_PUBLIC_ONLY
    status: str = STATUS_UNKNOWN
    imported_at: int = field(default_factory=_now)
    last_validated_at: Optional[int] = None

    def __post_init__(self) -> None:
        if not self.site or not str(self.site).strip():
            raise ValueError("Session.site is required")
        self.site = str(self.site).strip()
        if not isinstance(self.cookies, dict):
            raise TypeError("Session.cookies must be a dict of name->value")
        # Normalise everything to str so serialization and header-building are
        # predictable (a cookie value that arrives as int/None breaks ffmpeg's
        # Cookie header).
        self.cookies = {str(k): str(v) for k, v in self.cookies.items() if k}
        self.extra_headers = {
            str(k): str(v) for k, v in (self.extra_headers or {}).items() if k
        }
        if self.scope not in VALID_SCOPES:
            raise ValueError(f"invalid scope {self.scope!r}")
        if self.status not in VALID_STATUSES:
            raise ValueError(f"invalid status {self.status!r}")

    # --- serialization (plaintext dict; the WHOLE vault is encrypted) ------

    def to_dict(self) -> Dict[str, Any]:
        return {
            "site": self.site,
            "cookies": dict(self.cookies),
            "user_agent": self.user_agent,
            "extra_headers": dict(self.extra_headers),
            "scope": self.scope,
            "status": self.status,
            "imported_at": self.imported_at,
            "last_validated_at": self.last_validated_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Session":
        return cls(
            site=data["site"],
            cookies=dict(data.get("cookies") or {}),
            user_agent=data.get("user_agent", "") or "",
            extra_headers=dict(data.get("extra_headers") or {}),
            scope=data.get("scope", SCOPE_PUBLIC_ONLY) or SCOPE_PUBLIC_ONLY,
            status=data.get("status", STATUS_UNKNOWN) or STATUS_UNKNOWN,
            imported_at=int(data.get("imported_at") or _now()),
            last_validated_at=(
                int(data["last_validated_at"])
                if data.get("last_validated_at") is not None
                else None
            ),
        )

    # --- UI-safe view -------------------------------------------------------

    def cookie_names(self) -> List[str]:
        """Cookie names only (names are not secret; values never leave here)."""
        return sorted(self.cookies.keys())

    def masked(self) -> Dict[str, Any]:
        """A summary safe to render or log -- never includes a secret value."""
        return {
            "site": self.site,
            "scope": self.scope,
            "status": self.status,
            "cookie_names": self.cookie_names(),
            "cookie_count": len(self.cookies),
            "extra_header_names": sorted(self.extra_headers.keys()),
            "user_agent_set": bool(self.user_agent),
            "imported_at": self.imported_at,
            "last_validated_at": self.last_validated_at,
        }

    def __repr__(self) -> str:  # never leak values via repr/logging
        return (
            f"Session(site={self.site!r}, cookies=<{len(self.cookies)} hidden>, "
            f"scope={self.scope!r}, status={self.status!r})"
        )
