"""Ways to get the user's own login session into the vault -- all local.

Three import paths, mirroring what users of these tools actually do
(``docs/PHASE2_FEATURES.md`` §3.2):

1. :func:`from_netscape_cookies` -- paste a ``cookies.txt`` (Netscape format),
   as exported by "Get cookies.txt LOCALLY" / the Firefox cookies.txt addon.
2. :func:`from_pairs` / :func:`from_cookie_header` -- type the one or two tokens
   a site needs (e.g. Chaturbate ``sessionid``).
3. :func:`from_browser` -- read cookies straight from the local browser profile
   (optional; needs ``browser_cookie3``). The User-Agent **must** match the
   browser the cookies came from, so callers should pass that browser's UA.

None of these make a network call. Each returns a :class:`Session`; the caller
decides the scope and stores it via :meth:`Vault.put`.
"""

from __future__ import annotations

import os
import tempfile
from http.cookiejar import MozillaCookieJar
from typing import Dict, Optional

from .models import Session, SCOPE_PUBLIC_ONLY


def _filtered(jar: MozillaCookieJar, domain: Optional[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for c in jar:
        if domain and domain.lower() not in (c.domain or "").lower():
            continue
        if c.name:
            out[c.name] = c.value or ""
    return out


def from_netscape_cookies(
    site: str,
    cookies_path: str,
    *,
    domain: Optional[str] = None,
    user_agent: str = "",
    scope: str = SCOPE_PUBLIC_ONLY,
) -> Session:
    """Build a :class:`Session` from a Netscape ``cookies.txt`` file.

    ``domain`` (substring match against each cookie's domain) narrows a whole
    browser export down to just the site's cookies. Tolerates an export that
    omits the ``# Netscape HTTP Cookie File`` magic header (many extensions do),
    matching the archive side's existing ``load_netscape_cookies`` behaviour.
    """
    if not cookies_path or not os.path.exists(cookies_path):
        raise FileNotFoundError(f"cookies file not found: {cookies_path!r}")
    content = open(cookies_path, encoding="utf-8").read()
    load_path = cookies_path
    tmp_path: Optional[str] = None
    if not content.startswith("# Netscape HTTP Cookie File") and not content.startswith(
        "# HTTP Cookie File"
    ):
        fd, tmp_path = tempfile.mkstemp(suffix=".cookies.txt")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("# Netscape HTTP Cookie File\n")
            fh.write(content)
        load_path = tmp_path
    try:
        jar = MozillaCookieJar(load_path)
        jar.load(ignore_discard=True, ignore_expires=True)
        cookies = _filtered(jar, domain)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)
    if not cookies:
        raise ValueError(
            "no cookies found"
            + (f" for domain {domain!r}" if domain else "")
            + " in the provided cookies.txt"
        )
    return Session(site=site, cookies=cookies, user_agent=user_agent, scope=scope)


def from_pairs(
    site: str,
    cookies: Dict[str, str],
    *,
    user_agent: str = "",
    extra_headers: Optional[Dict[str, str]] = None,
    scope: str = SCOPE_PUBLIC_ONLY,
) -> Session:
    """Build a :class:`Session` from an explicit ``{name: value}`` cookie map."""
    if not cookies:
        raise ValueError("at least one cookie is required")
    return Session(
        site=site,
        cookies=dict(cookies),
        user_agent=user_agent,
        extra_headers=dict(extra_headers or {}),
        scope=scope,
    )


def from_cookie_header(
    site: str,
    header: str,
    *,
    user_agent: str = "",
    scope: str = SCOPE_PUBLIC_ONLY,
) -> Session:
    """Parse a raw ``Cookie:`` header string (``k=v; k2=v2``) into a Session."""
    cookies: Dict[str, str] = {}
    for part in (header or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        if name:
            cookies[name] = value.strip()
    if not cookies:
        raise ValueError("no name=value pairs found in the cookie header")
    return from_pairs(site, cookies, user_agent=user_agent, scope=scope)


def from_browser(
    site: str,
    browser: str,
    domain: str,
    *,
    user_agent: str = "",
    scope: str = SCOPE_PUBLIC_ONLY,
) -> Session:
    """Read cookies for ``domain`` straight from a local browser profile.

    Needs the optional ``browser_cookie3`` dependency (not bundled in Phase 2.1;
    see ``docs/PHASE2_FEATURES.md`` §8 Q4). Known traps, surfaced to the caller:

    * **Close the browser first** -- a locked cookie DB raises here.
    * **Pin the matching User-Agent** -- pass the browser's UA, or a borrowed
      session is rejected server-side.
    """
    try:
        import browser_cookie3  # type: ignore
    except Exception as exc:  # pragma: no cover - optional dependency
        raise RuntimeError(
            "browser import needs the 'browser_cookie3' package. Install it, or "
            "use from_netscape_cookies / from_pairs instead."
        ) from exc

    loader = getattr(browser_cookie3, browser.lower(), None)
    if loader is None:  # pragma: no cover - depends on installed browsers
        raise ValueError(
            f"unsupported browser {browser!r} "
            "(try: chrome, firefox, edge, brave, chromium, opera, safari)"
        )
    try:
        jar = loader(domain_name=domain)
    except Exception as exc:  # pragma: no cover - environment dependent
        raise RuntimeError(
            f"could not read {browser} cookies for {domain!r}: {exc}. "
            "Is the browser fully closed?"
        ) from exc
    cookies = {c.name: (c.value or "") for c in jar if c.name}
    if not cookies:
        raise ValueError(f"no {browser} cookies found for {domain!r}")
    return Session(site=site, cookies=cookies, user_agent=user_agent, scope=scope)
