#!/usr/bin/env python3
"""
Custom scrapers for cam archive sites NOT supported by yt-dlp.

Each scraper implements:
  - probe(username) -> ProbeHit or None
  - enumerate(profile_url, username, limit) -> List[VideoRef]
  - extract_stream(video_url) -> (stream_url, kind, headers)   # kind = "mp4" | "hls"
  - (downloads use shared aria2c for mp4, ffmpeg for hls)

Supported clusters:
  1. KVS family (camwhores.tv, .co, HD, camwhoresbay, camvideos, camhub, camwh, cambro, etc.)
  2. Recordbate (trivial direct MP4)
  3. Archivebate (Livewire + MixDrop)
  4. Camcaps.io (vidello.net HLS)
  5. CamShowArchives (free file hosts -> deferred queue)
  6. Extensible base class for more
"""
from __future__ import annotations

import html as _html
import json
import logging
import os
import re
import time
import urllib.parse
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple

import requests
import cloudscraper

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


# ── Data types (duplicated from universal_downloader for standalone use) ───
@dataclass
class VideoRef:
    site: str
    video_id: str
    video_url: str
    title: str = ""
    uploader: str = ""
    uploader_id: str = ""
    duration: float = 0.0
    performer: str = ""
    # Stream-specific fields populated after extract_stream
    stream_url: str = ""
    stream_kind: str = ""   # "mp4" | "hls" | ""
    stream_headers: Dict[str, str] = field(default_factory=dict)
    # Set with stream_kind="deferred": what the deferred queue stores.
    deferred: Dict[str, Any] = field(default_factory=dict)

    @property
    def global_id(self) -> str:
        return f"{self.site}|{self.video_id}"


@dataclass
class ProbeHit:
    site: str
    url: str
    entry_count: int = 0
    uploader_id: str = ""


class ScraperDriftError(RuntimeError):
    """A page answered HTTP 200 but no longer carries the markup the scraper
    parses (redesign, renamed classes). Raised instead of returning an empty
    list so a broken parser is never mistaken for an empty profile."""

    def __init__(self, site: str, url: str, detail: str = ""):
        self.site = site
        self.url = url
        self.detail = detail
        super().__init__(f"{site}: markup drift at {url}" + (f" ({detail})" if detail else ""))


# ── Shared helpers ────────────────────────────────────────────────────────

def kvs_get_license_token(license_code: str) -> List[int]:
    """KVS license_code → int[] of swap offsets.
    Ported from yt-dlp's _extract_kvs() in extractor/generic.py."""
    license_code = license_code.lstrip("$")
    license_values = [int(c) for c in license_code]
    modlicense = license_code.replace("0", "1")
    middle = len(modlicense) // 2
    fronthalf = int(modlicense[:middle + 1])
    backhalf = int(modlicense[middle:])
    modlicense = str(4 * abs(fronthalf - backhalf))[:middle + 1]
    return [
        (license_values[i + o] + c) % 10
        for i, c in enumerate(int(ch) for ch in modlicense)
        for o in range(4)
    ]


def kvs_get_real_url(video_url: str, license_code: str) -> str:
    """Unshuffle the obfuscated hash in a KVS 'function/0/...' URL."""
    if not video_url.startswith("function/0/"):
        return video_url
    parsed = urllib.parse.urlparse(video_url[len("function/0/"):])
    token = kvs_get_license_token(license_code)
    parts = parsed.path.split("/")
    if len(parts) < 4:
        return video_url
    HASH_LEN = 32
    hash_ = parts[3][:HASH_LEN]
    if len(hash_) < HASH_LEN:
        return video_url
    indices = list(range(HASH_LEN))
    accum = 0
    for src in reversed(range(HASH_LEN)):
        accum += token[src]
        dest = (src + accum) % HASH_LEN
        indices[src], indices[dest] = indices[dest], indices[src]
    parts[3] = "".join(hash_[i] for i in indices) + parts[3][HASH_LEN:]
    return urllib.parse.urlunparse(parsed._replace(path="/".join(parts)))


def parse_kvs_flashvars(html: str) -> Dict[str, str]:
    """Extract the flashvars object from a KVS page. Returns dict of str fields."""
    # Match both `var flashvars = { ... };` and `flashvars = {...`
    m = re.search(r"(?:var\s+)?flashvars\s*=\s*(\{[^}]+\})", html, re.DOTALL)
    if not m:
        return {}
    block = m.group(1)
    out: Dict[str, str] = {}
    # key: 'value', — handle single and double quotes
    for km in re.finditer(r"(\w+)\s*:\s*(['\"])([^'\"]*)\2", block):
        out[km.group(1)] = km.group(3)
    return out


def mixdrop_build_url(html: str) -> str:
    """Extract the direct MP4 URL from a mixdrop embed page.
    Uses the Cyberdrop-DL MDCore.ref algorithm (no jsunpack needed)."""
    # Find the <script> block that contains MDCore.ref assembly
    m = re.search(r"<script[^>]*>([^<]*MDCore\.ref[^<]*)</script>", html, re.DOTALL)
    if not m:
        return ""
    js = m.group(1)

    def between(txt: str, a: str, b: str) -> str:
        i = txt.find(a)
        if i < 0:
            return ""
        i += len(a)
        j = txt.find(b, i)
        return txt[i:j] if j >= 0 else ""

    file_id = between(js, "|v2||", "|")
    if not file_id:
        return ""
    parts = between(js, "MDCore||", "|thumbs").split("|")
    if len(parts) < 4:
        return ""
    secure_key = between(js, f"{file_id}|", "|")
    ts = int((datetime.now() + timedelta(hours=1)).timestamp())
    host = ".".join(parts[:-3])
    ext = parts[-3]
    expires = parts[-1]
    return f"https://s-{host}/v2/{file_id}.{ext}?s={secure_key}&e={expires}&t={ts}"


# ── Robust HTTP layer (shared by enterprise-grade scrapers) ──────────────

# Status codes worth retrying on. Excludes 4xx auth/notfound — those are
# permanent and shouldn't waste retry budget.
_RETRYABLE_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 524})


def _retry_request(session: requests.Session, method: str, url: str, *,
                    log: Optional[logging.Logger] = None,
                    max_retries: int = 3,
                    initial_backoff: float = 1.0,
                    max_backoff: float = 12.0,
                    timeout: float = 20.0,
                    min_wait: float = 0.0,
                    **kwargs: Any) -> Optional[requests.Response]:
    """HTTP request with exponential backoff + jitter + Retry-After honoring.

    Retries on:
      - Network errors (DNS fail, connection refused, read timeout, etc.)
      - 408 / 425 / 429 / 5xx / Cloudflare-ish 52x

    Honors `Retry-After` header for 429 and 503 (RFC 7231 §7.1.3).
    `min_wait` floors every retry sleep (per-site pacing survives retries).

    Returns the final Response on success (incl. final 4xx that's a real
    client error like 404), or None if every attempt failed at the network
    layer. Caller still inspects status_code for app-level decisions."""
    import random
    last_exc: Optional[BaseException] = None
    for attempt in range(max_retries + 1):
        try:
            r = session.request(method, url, timeout=timeout, **kwargs)
        except (requests.exceptions.RequestException, OSError, ConnectionError) as e:
            last_exc = e
            if log is not None:
                log.debug(f"  [http] {method} {url[:80]} attempt "
                          f"{attempt + 1}/{max_retries + 1}: {type(e).__name__}")
            if attempt >= max_retries:
                return None
            delay = min(initial_backoff * (2 ** attempt), max_backoff) + random.uniform(0, 0.5)
            time.sleep(max(delay, min_wait))
            continue
        if r.status_code in _RETRYABLE_STATUSES and attempt < max_retries:
            # Honor Retry-After (seconds form; HTTP-date form is rare)
            ra = r.headers.get("Retry-After")
            try:
                wait = float(ra) if ra is not None else initial_backoff * (2 ** attempt)
            except (TypeError, ValueError):
                wait = initial_backoff * (2 ** attempt)
            wait = max(min(wait + random.uniform(0, 0.5), max_backoff), min_wait)
            if log is not None:
                log.debug(f"  [http] {method} {url[:80]} got {r.status_code}, "
                          f"sleeping {wait:.1f}s (attempt {attempt + 1})")
            time.sleep(wait)
            continue
        return r
    return None  # exhausted


def _validate_stream_url(url: str, headers: Optional[Dict[str, str]] = None,
                          timeout: float = 10.0,
                          log: Optional[logging.Logger] = None) -> bool:
    """Pre-flight check: confirm the extracted stream URL is reachable and
    serves video-ish content before we hand it to ffmpeg/aria2c.

    Strategy:
      1. HEAD request — most CDNs support it cheaply.
      2. If HEAD fails (405/501/timeout), Range GET first byte (200/206).

    Returns True on confirmed reachable, False otherwise. Defensive: any
    exception during validation returns False rather than propagating."""
    if not url:
        return False
    h = dict(headers or {})
    try:
        resp = requests.head(url, headers=h, timeout=timeout, allow_redirects=True)
        if resp.status_code == 200:
            return True
        # 405/501: HEAD not supported — fall through to Range GET.
        # Anything else (4xx) is probably a real failure.
        if resp.status_code not in (405, 501, 403):
            if log is not None:
                log.debug(f"  [validate] HEAD {url[:80]} -> {resp.status_code}")
            return False
    except requests.exceptions.RequestException as e:
        if log is not None:
            log.debug(f"  [validate] HEAD {url[:80]} exc: {type(e).__name__}")
    # Fallback: Range GET first byte.
    try:
        rh = {**h, "Range": "bytes=0-0"}
        resp = requests.get(url, headers=rh, timeout=timeout,
                            allow_redirects=True, stream=True)
        # Don't read the body — we only care about the status.
        resp.close()
        return resp.status_code in (200, 206)
    except Exception as e:
        if log is not None:
            log.debug(f"  [validate] GET {url[:80]} exc: {type(e).__name__}")
        return False


# Common "soft-404" / "user not found" marker patterns. Cam-archive sites
# regularly return HTTP 200 with a "not found" page when the user doesn't
# exist — usually a search-results template seeded with the most popular
# videos on the site. We pattern-match these in the response body and reject.
_SOFT_404_PATTERNS = (
    "user not found",
    "model not found",
    "no videos found",
    "this profile doesn't exist",
    "no results",
    "no se encontraron",
    "kein nutzer gefunden",
    "page not found",
    "404 not found",
    "couldn't find",
)


def _looks_like_soft_404(html: str, *, max_chars_to_scan: int = 8000) -> bool:
    """Quick body sniff for textual soft-404 markers. Limits scanning to the
    first N chars to keep this O(1) on huge pages."""
    if not html:
        return True
    head = html[:max_chars_to_scan].lower()
    return any(p in head for p in _SOFT_404_PATTERNS)


# ── Base class ────────────────────────────────────────────────────────────

def load_netscape_cookies(cookies_file: str) -> Optional[MozillaCookieJar]:
    """Load a Netscape-format cookies.txt file. Used to inject authenticated
    sessions from the user's browser (export via 'Get cookies.txt LOCALLY'
    Chrome extension or Firefox 'cookies.txt' addon)."""
    if not cookies_file or not os.path.exists(cookies_file):
        return None
    try:
        # Normalize: Netscape format requires the first line to be a magic header
        # Many browser extensions write the file without it — add it if missing.
        content = open(cookies_file, encoding="utf-8").read()
        if not content.startswith("# Netscape HTTP Cookie File") and not content.startswith("# HTTP Cookie File"):
            # Write a temporary copy with the header
            tmp_path = cookies_file + ".normalized"
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write("# Netscape HTTP Cookie File\n")
                f.write(content)
            load_path = tmp_path
        else:
            load_path = cookies_file
        cj = MozillaCookieJar(load_path)
        cj.load(ignore_discard=True, ignore_expires=True)
        return cj
    except Exception:
        return None


class SiteScraper(ABC):
    """Abstract base. Subclasses must define NAME, BASE_URL, CATEGORY."""
    NAME: str = ""
    BASE_URL: str = ""
    CATEGORY: str = "adult"
    USE_CLOUDSCRAPER: bool = False
    # Path patterns with {u} substitution for username
    PROFILE_PATTERNS: List[str] = []
    # Minimum playlist size to treat a profile as real (not a placeholder)
    MIN_ENTRIES: int = 1
    # Name of the cookie domain this scraper cares about (substring match against
    # cookie domains). If empty, all cookies loaded are used.
    COOKIE_DOMAIN: str = ""
    # True when the scraper accesses a username-gated API endpoint (e.g. Coomer
    # /api/v1/{service}/user/{u}/posts, RedGifs /v1/users/{u}, Reddit
    # /user/{u}/submitted.json). For these, every returned video is
    # guaranteed-by-URL to belong to the queried user, so the caller should
    # skip the slug-match filter (which would reject legitimate content with
    # opaque titles like "\ud83c\udf51\ud83c\udf46").
    # KVS mirrors and search-based scrapers leave this False (default).
    AUTHORITATIVE_USER: bool = False

    def __init__(self, log: logging.Logger, cookies_file: str = ""):
        self.log = log
        self._session: Optional[requests.Session] = None
        self.cookies_file = cookies_file
        self._cookie_jar: Optional[MozillaCookieJar] = None
        if cookies_file:
            self._cookie_jar = load_netscape_cookies(cookies_file)
            if self._cookie_jar:
                # Count cookies matching our domain
                if self.COOKIE_DOMAIN:
                    n = sum(1 for c in self._cookie_jar if self.COOKIE_DOMAIN in c.domain)
                    if n:
                        log.debug(f"  [{self.NAME}] loaded {n} cookies for domain {self.COOKIE_DOMAIN}")

    def _make_session(self) -> requests.Session:
        if self.USE_CLOUDSCRAPER:
            s = cloudscraper.create_scraper(browser={"browser": "chrome", "platform": "windows"})
        else:
            s = requests.Session()
        s.headers.update({
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })
        # Inject cookies from cookies.txt if provided
        if self._cookie_jar:
            for c in self._cookie_jar:
                if self.COOKIE_DOMAIN and self.COOKIE_DOMAIN not in c.domain:
                    continue
                try:
                    s.cookies.set(c.name, c.value, domain=c.domain, path=c.path or "/")
                except Exception:
                    pass
        return s

    @property
    def session(self) -> requests.Session:
        if self._session is None:
            self._session = self._make_session()
        return self._session

    # -- contract -------------------------------------------------------

    @abstractmethod
    def probe(self, username: str) -> Optional[ProbeHit]:
        """Try to find a profile for `username`. Return ProbeHit or None."""

    @abstractmethod
    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        """List videos for a profile."""

    @abstractmethod
    def extract_stream(self, video: VideoRef) -> bool:
        """Populate video.stream_url / .stream_kind / .stream_headers. Returns success."""


# ── KVS-family scraper ────────────────────────────────────────────────────
class KVSScraper(SiteScraper):
    """Shared scraper for all KVS (Kernel Video Sharing) based sites."""
    CATEGORY = "adult"
    # 1 entry is valid if we got here via the exact URL with no redirect to
    # /notfound/. We already filter those out via _is_valid_profile_response.
    MIN_ENTRIES = 1

    # Subclasses override these
    PROFILE_PATTERNS = [
        "{base}/models/{u}/",
        "{base}/members/{u}/",
        "{base}/users/{u}/",
    ]
    # URL patterns for video pages (used to parse listing HTML)
    VIDEO_LINK_RE = re.compile(r'href="([^"]*/videos/(\d+)/[^"]*/?)"')
    # Pagination pattern for listing pages
    PAGE_PARAM = "?page={n}"

    def _listing_url(self, base_profile_url: str, page: int) -> str:
        if page <= 1:
            return base_profile_url
        sep = "&" if "?" in base_profile_url else "?"
        return f"{base_profile_url.rstrip('/')}/{sep}page={page}"

    # Sentinel path fragments that indicate the server redirected to a "not
    # found" / "missing user" fallback page. If the final URL contains any of
    # these, the probe is a false positive.
    NOT_FOUND_MARKERS: List[str] = [
        "/notfound/", "/not-found/", "/404/", "/error/",
        "user_missing", "invalid_search", "no_results",
    ]

    def _is_valid_profile_response(self, url_requested: str, r: requests.Response) -> bool:
        """Reject responses that redirected to a generic 'not found' fallback page.
        camcaps.io/.tv and similar sites 301 missing users to /notfound/user_missing
        which is a template page showing 8 popular videos — those are NOT the user's."""
        final_url = r.url
        for marker in self.NOT_FOUND_MARKERS:
            if marker in final_url:
                return False
        # Also reject if the final URL doesn't reasonably match the requested one
        # (account for trailing slash, query params)
        req_path = urllib.parse.urlparse(url_requested).path.rstrip("/").lower()
        final_path = urllib.parse.urlparse(final_url).path.rstrip("/").lower()
        if req_path and final_path and not (
            req_path == final_path
            or req_path in final_path
            or final_path in req_path
        ):
            # Very different paths — probably redirected to an unrelated page
            self.log.debug(f"  [{self.NAME}] redirect mismatch {req_path} -> {final_path}")
            return False
        return True

    def probe(self, username: str) -> Optional[ProbeHit]:
        """Try each profile URL pattern. Return the first that has >= MIN_ENTRIES videos."""
        base = self.BASE_URL.rstrip("/")
        candidates: List[Tuple[str, int]] = []  # (url, count)
        for pat in self.PROFILE_PATTERNS:
            url = pat.format(base=base, u=username)
            try:
                r = self.session.get(url, timeout=20, allow_redirects=True)
            except Exception as e:
                self.log.debug(f"  [{self.NAME}] probe {url}: {type(e).__name__}")
                continue
            if r.status_code != 200 or len(r.text) < 1000:
                continue
            if not self._is_valid_profile_response(url, r):
                self.log.debug(f"  [{self.NAME}] probe {url}: rejected (not-found redirect)")
                continue
            matches = self.VIDEO_LINK_RE.findall(r.text)
            unique_ids = {vid for _, vid in matches}
            count = len(unique_ids)
            if count >= self.MIN_ENTRIES:
                candidates.append((url, count))
                self.log.debug(f"  [{self.NAME}] probe hit {url} -> {count} videos")
        if not candidates:
            return None
        # Pick the URL with the most videos
        candidates.sort(key=lambda x: -x[1])
        url, count = candidates[0]
        return ProbeHit(site=self.NAME, url=url, entry_count=count)

    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        videos: List[VideoRef] = []
        seen: set = set()
        max_pages = 100   # increased — user has tag pages with 100+ videos
        for page in range(1, max_pages + 1):
            url = self._listing_url(hit.url, page)
            try:
                r = self.session.get(url, timeout=20)
            except Exception as e:
                self.log.debug(f"  [{self.NAME}] enum page {page}: {e}")
                break
            if r.status_code != 200:
                break
            matches = self.VIDEO_LINK_RE.findall(r.text)
            new = 0
            for path, vid in matches:
                if vid in seen:
                    continue
                seen.add(vid)
                new += 1
                full = path if path.startswith("http") else self.BASE_URL.rstrip("/") + path
                videos.append(VideoRef(
                    site=self.NAME,
                    video_id=vid,
                    video_url=full,
                    performer=username,
                ))
                if limit and len(videos) >= limit:
                    return videos
            if new == 0:
                break
            time.sleep(0.5)
        return videos

    def extract_stream(self, video: VideoRef) -> bool:
        """Fetch the video page, parse flashvars, decode the KVS URL.
        If the page doesn't have flashvars but embeds an iframe to another
        KVS site (e.g. camhub.cc embeds camhub.world), follow the iframe."""
        try:
            r = self.session.get(video.video_url, timeout=20)
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] stream fetch: {e}")
            return False
        if r.status_code != 200:
            self.log.debug(f"  [{self.NAME}] stream HTTP {r.status_code}")
            return False
        html = r.text

        # Title (set early so private-skip message shows it)
        mt = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', html)
        if mt:
            video.title = _html.unescape(mt.group(1))

        # Private-video detection — camwhores.tv family shows a "This video is
        # a private video uploaded by X" message with no flashvars. Private
        # requires friend-authenticated cookies. If cookies are provided but
        # we STILL see the private message, we're either not friends with the
        # uploader or the cookies are stale.
        is_private_msg = re.search(
            r"(private video uploaded by|this video is private|members only|"
            r"only for friends|only friends can watch|friends only)",
            html, re.IGNORECASE,
        )
        if is_private_msg:
            has_auth_cookies = bool(self._cookie_jar) and any(
                self.COOKIE_DOMAIN in c.domain for c in (self._cookie_jar or [])
            )
            if has_auth_cookies:
                # We HAVE cookies but still see private — we're not friends
                # with the uploader. This video is genuinely inaccessible to us.
                self.log.debug(
                    f"  [{self.NAME}] {video.video_id} is PRIVATE "
                    f"(not a friend of uploader even with auth cookies)"
                )
            else:
                self.log.debug(f"  [{self.NAME}] {video.video_id} is PRIVATE (login required)")
            video.stream_kind = "private"
            return False

        fv = parse_kvs_flashvars(html)
        # Two-hop: if no flashvars on main page, try the embed iframe.
        # Filter out ad iframes (traffic.*, banner, promo, live-banner) and
        # prefer /embed/ paths which are typical KVS embed URLs.
        if not fv:
            iframe_candidates = []
            for m in re.finditer(r'<iframe[^>]+src="(https?://[^"]+)"', html, re.IGNORECASE):
                u = m.group(1)
                ul = u.lower()
                # Blacklist ad/tracker iframes
                if any(bad in ul for bad in [
                    "traffic.", "banner", "promo", "live-banner", "aff_id=",
                    "gstatic.", "doubleclick", "adserver", "googlesyn",
                    "cam4pays", "affiliate", "cmsrtb",
                ]):
                    continue
                iframe_candidates.append(u)
            # Prefer URLs containing /embed/
            iframe_candidates.sort(key=lambda u: (0 if "/embed" in u.lower() else 1))
            for iframe_url in iframe_candidates[:3]:
                try:
                    ir = self.session.get(iframe_url, timeout=20,
                                          headers={"Referer": video.video_url})
                    if ir.status_code != 200:
                        continue
                    if re.search(r"(private|members only|friends only)", ir.text, re.IGNORECASE):
                        video.stream_kind = "private"
                        return False
                    fv2 = parse_kvs_flashvars(ir.text)
                    if fv2:
                        fv = fv2
                        video.video_url = iframe_url
                        html = ir.text
                        break
                except Exception as e:
                    self.log.debug(f"  [{self.NAME}] iframe fetch {iframe_url}: {e}")

        if not fv:
            self.log.debug(f"  [{self.NAME}] no flashvars in video page")
            return False

        license_code = fv.get("license_code", "")
        # Collect all video URLs (ordered): prefer video_url, else video_alt_url*
        candidates: List[Tuple[str, str]] = []  # (quality_label, url)
        for key, val in fv.items():
            if not re.match(r"^video_(url|alt_url\d*)$", key):
                continue
            if not val or "/get_file/" not in val:
                continue
            real = kvs_get_real_url(val, license_code) if license_code else val
            # Resolve relative URL
            real = urllib.parse.urljoin(video.video_url, real)
            label = fv.get(f"{key}_text", key)
            candidates.append((label, real))

        if not candidates:
            self.log.debug(f"  [{self.NAME}] no video_url in flashvars")
            return False

        # Pick highest quality — prefer "720p"/"HD"/"480p" over "360p"
        def quality_score(lbl: str) -> int:
            lbl_l = lbl.lower()
            for q, score in [("1080", 100), ("720", 80), ("hd", 70), ("480", 60),
                             ("360", 40), ("240", 20)]:
                if q in lbl_l:
                    return score
            return 0
        candidates.sort(key=lambda c: -quality_score(c[0]))
        video.stream_url = candidates[0][1]
        video.stream_kind = "mp4"
        video.stream_headers = {
            "Referer": video.video_url,
            "User-Agent": USER_AGENT,
        }
        if not video.title:
            video.title = fv.get("video_title", "") or f"{self.NAME}-{video.video_id}"
        self.log.debug(f"  [{self.NAME}] stream OK {video.stream_url[:80]}")
        return True


# Individual KVS site classes (URL variations)

class CamwhoresTV(KVSScraper):
    NAME = "camwhores_tv"
    BASE_URL = "https://www.camwhores.tv"
    COOKIE_DOMAIN = "camwhores.tv"
    # /tags/{username}/ is actually the most reliable on camwhores.tv for cam
    # performers. /models/ and /members/ often 404 while /tags/ finds 10-30+.
    PROFILE_PATTERNS = [
        "{base}/tags/{u}/",
        "{base}/models/{u}/",
        "{base}/members/{u}/",
    ]


class CamwhoresCO(KVSScraper):
    NAME = "camwhores_co"
    BASE_URL = "https://www.camwhores.co"
    PROFILE_PATTERNS = [
        "{base}/tags/{u}/",
        "{base}/models/{u}/",
        "{base}/members/{u}/",
    ]


class CamwhoresHD(KVSScraper):
    NAME = "camwhoreshd"
    BASE_URL = "https://camwhoreshd.com"
    PROFILE_PATTERNS = [
        "{base}/tags/{u}/",
        "{base}/models/{u}/",
        "{base}/members/{u}/",
    ]


class CamwhoresBay(KVSScraper):
    NAME = "camwhoresbay"
    BASE_URL = "https://www.camwhoresbay.com"
    PROFILE_PATTERNS = [
        "{base}/tags/{u}/",
        "{base}/models/{u}/",
        "{base}/members/{u}/",
    ]


class CamVideosTV(KVSScraper):
    NAME = "camvideos_tv"
    BASE_URL = "https://www.camvideos.tv"
    PROFILE_PATTERNS = [
        "{base}/tags/{u}/",
        "{base}/models/{u}/",
        "{base}/members/{u}/",
    ]
    # camvideos uses /{id}/{slug}/ not /videos/{id}/{slug}/
    VIDEO_LINK_RE = re.compile(r'href="(/(\d+)/[a-z0-9-]+/)"')


class CamhubCC(KVSScraper):
    NAME = "camhub_cc"
    BASE_URL = "https://www.camhub.cc"
    PROFILE_PATTERNS = [
        "{base}/tags/{u}/",
        "{base}/models/{u}/",
        "{base}/members/{u}/",
    ]


class CamwhCom(KVSScraper):
    NAME = "camwh_com"
    BASE_URL = "https://camwh.com"
    PROFILE_PATTERNS = [
        "{base}/tags/{u}/",
        "{base}/models/{u}/",
        "{base}/members/{u}/",
    ]


class CambroTV(KVSScraper):
    NAME = "cambro_tv"
    BASE_URL = "https://www.cambro.tv"
    USE_CLOUDSCRAPER = True   # CF challenge
    PROFILE_PATTERNS = [
        "{base}/tags/{u}/",
        "{base}/models/{u}/",
        "{base}/members/{u}/",
    ]
    VIDEO_LINK_RE = re.compile(r'href="(/(\d+)/[a-z0-9-]+/)"')


class CamStreamsTV(KVSScraper):
    """camstreams.tv — another KVS-family tube."""
    NAME = "camstreams_tv"
    BASE_URL = "https://camstreams.tv"
    PROFILE_PATTERNS = [
        "{base}/search/?q={u}",
        "{base}/tags/{u}/",
        "{base}/models/{u}/",
    ]
    VIDEO_LINK_RE = re.compile(r'href="(/videos/(\d+)/[^"]+/)"')


# Additional KVS-family sites discovered in second research pass
class CamwhoresVideo(KVSScraper):
    """camwhores.video — KVS, often has MORE videos per tag than .tv."""
    NAME = "camwhores_video"
    BASE_URL = "https://www.camwhores.video"
    PROFILE_PATTERNS = [
        "{base}/tags/{u}/",
        "{base}/search/{u}/",
        "{base}/models/{u}/",
        "{base}/members/{u}/",
    ]


class CamwhoresBayTV(KVSScraper):
    """camwhoresbay.tv — sister of .com; often works when .com 403s."""
    NAME = "camwhoresbay_tv"
    BASE_URL = "https://www.camwhoresbay.tv"
    PROFILE_PATTERNS = [
        "{base}/tags/{u}/",
        "{base}/search/{u}/",
        "{base}/models/{u}/",
        "{base}/members/{u}/",
    ]


class CamwhoresBZ(KVSScraper):
    """camwhores.bz — another KVS mirror of the family."""
    NAME = "camwhores_bz"
    BASE_URL = "https://camwhores.bz"
    PROFILE_PATTERNS = [
        "{base}/tags/{u}/",
        "{base}/search/{u}/",
        "{base}/models/{u}/",
    ]


class CamwhoresCloud(KVSScraper):
    """camwhorescloud.com — KVS, aggregates CB/MFC/BC/SC/C4/LJ/etc.
    Search endpoint is significantly broader than tag endpoint on this site."""
    NAME = "camwhorescloud"
    BASE_URL = "https://www.camwhorescloud.com"
    PROFILE_PATTERNS = [
        "{base}/videos/search/{u}/",
        "{base}/search/{u}/",
        "{base}/tags/{u}/",
        "{base}/models/{u}/",
    ]


class Porntrex(KVSScraper):
    """porntrex.com — KVS, large general adult archive."""
    NAME = "porntrex"
    BASE_URL = "https://www.porntrex.com"
    PROFILE_PATTERNS = [
        "{base}/models/{u}/",
        "{base}/tags/{u}/",
        "{base}/search/{u}/",
    ]


class CamCapsTV(KVSScraper):
    """CamCaps.tv uses KVS-style listings but video player goes through vtube.to.
    We grab the embed URL from the video page and leave vtube extraction to the
    VideoEmbedResolver (or skip if we can't break vtube — they use click-to-play)."""
    NAME = "camcaps_tv"
    BASE_URL = "https://camcaps.tv"
    PROFILE_PATTERNS = [
        "{base}/user/{u}/videos",
        "{base}/user/{u}",
    ]
    VIDEO_LINK_RE = re.compile(r'href="(/video/(\d+)/[a-z0-9-]+)"')

    def extract_stream(self, video: VideoRef) -> bool:
        """Video page has an iframe to vtube.to/embed-XXX.html.
        vtube has click-to-play JS so direct scraping fails without a browser.
        We try to find fallback sources in the page first; return False otherwise."""
        try:
            r = self.session.get(video.video_url, timeout=20)
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] fetch: {e}")
            return False
        if r.status_code != 200:
            return False
        html = r.text

        # Title
        mt = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', html)
        if mt:
            video.title = _html.unescape(mt.group(1))

        # Check for KVS flashvars first (some sites embed KVS directly)
        fv = parse_kvs_flashvars(html)
        if fv and fv.get("video_url"):
            lic = fv.get("license_code", "")
            real = kvs_get_real_url(fv["video_url"], lic) if lic else fv["video_url"]
            video.stream_url = urllib.parse.urljoin(video.video_url, real)
            video.stream_kind = "mp4"
            video.stream_headers = {"Referer": video.video_url, "User-Agent": USER_AGENT}
            return True

        # Look for vtube iframe — we can't currently extract without a browser
        m = re.search(r'<iframe[^>]+src="(https?://vtube\.[^"]+)"', html)
        if m:
            self.log.debug(f"  [{self.NAME}] vtube embed {m.group(1)} — needs browser")
            return False

        return False


# ── Recordbate.com — direct MP4 ──────────────────────────────────────────

class Recordbate(SiteScraper):
    NAME = "recordbate"
    BASE_URL = "https://recordbate.com"
    CATEGORY = "adult"
    USE_CLOUDSCRAPER = True
    MIN_ENTRIES = 1
    PROFILE_PATTERNS = [
        "{base}/performer/{u}",
    ]
    VIDEO_LINK_RE = re.compile(r'href="(https://recordbate\.com/videos/([a-z0-9_]+\d+))"')

    def probe(self, username: str) -> Optional[ProbeHit]:
        url = f"{self.BASE_URL}/performer/{username}"
        try:
            r = self.session.get(url, timeout=20)
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] probe: {e}")
            return None
        if r.status_code != 200:
            return None
        matches = self.VIDEO_LINK_RE.findall(r.text)
        if not matches:
            return None
        unique = {vid for _, vid in matches}
        return ProbeHit(site=self.NAME, url=url, entry_count=len(unique))

    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        videos: List[VideoRef] = []
        seen: set = set()
        for page in range(1, 20):
            url = hit.url if page == 1 else f"{hit.url}?page={page}"
            try:
                r = self.session.get(url, timeout=20)
            except Exception:
                break
            if r.status_code != 200:
                break
            matches = self.VIDEO_LINK_RE.findall(r.text)
            new = 0
            for full_url, vid in matches:
                if vid in seen:
                    continue
                seen.add(vid)
                new += 1
                videos.append(VideoRef(
                    site=self.NAME,
                    video_id=vid,
                    video_url=full_url,
                    performer=username,
                ))
                if limit and len(videos) >= limit:
                    return videos
            if new == 0:
                break
            time.sleep(0.3)
        return videos

    def extract_stream(self, video: VideoRef) -> bool:
        try:
            r = self.session.get(video.video_url, timeout=20)
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] stream: {e}")
            return False
        if r.status_code != 200:
            return False
        html = r.text
        # <source src="https://*.b-cdn.net/..." type="video/mp4">
        m = re.search(r'<source\s+src="(https?://[^"]+?\.mp4[^"]*)"\s+type="video/mp4"', html)
        if not m:
            # Fallback: any mp4 URL with expires/md5
            m = re.search(r'"(https?://[^"]+\.b-cdn\.net/[^"]+\.mp4\?md5=[^"]+)"', html)
        if not m:
            return False
        video.stream_url = _html.unescape(m.group(1))
        video.stream_kind = "mp4"
        video.stream_headers = {"Referer": video.video_url, "User-Agent": USER_AGENT}
        mt = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', html)
        if mt:
            video.title = _html.unescape(mt.group(1))
        elif not video.title:
            video.title = f"recordbate-{video.video_id}"
        return True


# ── Archivebate (Livewire + MixDrop) ─────────────────────────────────────

class Archivebate(SiteScraper):
    NAME = "archivebate"
    BASE_URL = "https://archivebate.com"
    CATEGORY = "adult"
    USE_CLOUDSCRAPER = True
    MIN_ENTRIES = 1
    PROFILE_PATTERNS = [
        "{base}/profile/{u}",
    ]

    def _get_csrf(self, html: str) -> str:
        m = re.search(r'<meta\s+name="csrf-token"\s+content="([^"]+)"', html)
        return m.group(1) if m else ""

    def _extract_livewire_components(self, html: str) -> List[dict]:
        """Find all wire:initial-data="..." blobs and decode them."""
        out = []
        for m in re.finditer(r'wire:initial-data="([^"]+)"', html):
            try:
                raw = _html.unescape(m.group(1))
                out.append(json.loads(raw))
            except Exception:
                pass
        return out

    def probe(self, username: str) -> Optional[ProbeHit]:
        url = f"{self.BASE_URL}/profile/{username}"
        try:
            r = self.session.get(url, timeout=20)
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] probe: {e}")
            return None
        if r.status_code != 200:
            return None
        # Look for video links directly in HTML (server-rendered) — may find some
        direct_matches = re.findall(r'href="(https?://archivebate\.com/watch/(\d+))"', r.text)
        direct_matches += re.findall(r'href="(/watch/(\d+))"', r.text)
        if direct_matches:
            unique = {vid for _, vid in direct_matches}
            if len(unique) >= self.MIN_ENTRIES:
                return ProbeHit(site=self.NAME, url=url, entry_count=len(unique))
        # If empty, try Livewire call
        components = self._extract_livewire_components(r.text)
        if not components:
            return None
        # Profile page should have a component with profile.model-videos or similar
        csrf = self._get_csrf(r.text)
        if not csrf:
            return None
        for comp in components:
            fp = comp.get("fingerprint", {})
            name = fp.get("name", "")
            if "profile" in name.lower() or "video" in name.lower():
                try:
                    resp = self._livewire_call(comp, csrf, url, "loadVideos", [])
                except Exception as e:
                    self.log.debug(f"  [{self.NAME}] livewire call: {e}")
                    continue
                if not resp:
                    continue
                html_frag = (resp.get("effects") or {}).get("html", "")
                count = len(re.findall(r'href="[^"]*/watch/(\d+)"', html_frag))
                if count >= self.MIN_ENTRIES:
                    return ProbeHit(site=self.NAME, url=url, entry_count=count)
        return None

    def _livewire_call(self, component: dict, csrf: str, referer: str,
                        method: str, params: list) -> Optional[dict]:
        fp = component["fingerprint"]
        name = fp["name"]
        payload = {
            "fingerprint": fp,
            "serverMemo": component["serverMemo"],
            "updates": [{
                "type": "callMethod",
                "payload": {"id": "p1", "method": method, "params": params},
            }],
        }
        headers = {
            "Content-Type": "application/json",
            "X-CSRF-TOKEN": csrf,
            "X-Livewire": "true",
            "Accept": "application/json",
            "Referer": referer,
            "X-Requested-With": "XMLHttpRequest",
        }
        r = self.session.post(
            f"{self.BASE_URL}/livewire/message/{name}",
            json=payload, headers=headers, timeout=20,
        )
        if r.status_code != 200:
            return None
        try:
            return r.json()
        except Exception:
            return None

    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        videos: List[VideoRef] = []
        seen: set = set()
        try:
            r = self.session.get(hit.url, timeout=20)
        except Exception:
            return []
        if r.status_code != 200:
            return []

        # Try direct HTML parse first
        for full, vid in re.findall(r'href="(https?://archivebate\.com/watch/(\d+))"', r.text):
            if vid in seen:
                continue
            seen.add(vid)
            videos.append(VideoRef(
                site=self.NAME, video_id=vid, video_url=full, performer=username,
            ))
            if limit and len(videos) >= limit:
                return videos

        if videos:
            return videos

        # Fallback: Livewire loadVideos
        csrf = self._get_csrf(r.text)
        components = self._extract_livewire_components(r.text)
        for comp in components:
            fp = comp.get("fingerprint", {})
            if "profile" not in fp.get("name", "").lower():
                continue
            resp = self._livewire_call(comp, csrf, hit.url, "loadVideos", [])
            if not resp:
                continue
            frag = (resp.get("effects") or {}).get("html", "")
            for vid_match in re.finditer(r'href="(?:https?://archivebate\.com)?(/watch/(\d+))"', frag):
                vid = vid_match.group(2)
                if vid in seen:
                    continue
                seen.add(vid)
                full_url = f"{self.BASE_URL}/watch/{vid}"
                videos.append(VideoRef(
                    site=self.NAME, video_id=vid, video_url=full_url, performer=username,
                ))
                if limit and len(videos) >= limit:
                    return videos
        return videos

    def extract_stream(self, video: VideoRef) -> bool:
        try:
            r = self.session.get(video.video_url, timeout=20)
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] stream fetch: {e}")
            return False
        if r.status_code != 200:
            return False
        html = r.text

        mt = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', html)
        if mt:
            video.title = _html.unescape(mt.group(1))

        # Find the MixDrop iframe
        mm = re.search(r'<iframe[^>]+src="(https?://mixdrop\.[a-z.]+/e/[a-z0-9]+)"', html)
        if not mm:
            # Might use /f/ form
            mm = re.search(r'<iframe[^>]+src="(https?://mixdrop\.[a-z.]+/[ef]/[a-z0-9]+)"', html)
        if not mm:
            self.log.debug(f"  [{self.NAME}] no mixdrop iframe")
            return False

        mixdrop_url = mm.group(1)
        # Convert /f/ to /e/
        mixdrop_url = mixdrop_url.replace("/f/", "/e/")

        # Fetch mixdrop embed page
        try:
            mr = self.session.get(mixdrop_url, timeout=20, verify=False,
                                  headers={"Referer": video.video_url})
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] mixdrop: {e}")
            return False
        if mr.status_code != 200:
            self.log.debug(f"  [{self.NAME}] mixdrop HTTP {mr.status_code}")
            return False

        stream = mixdrop_build_url(mr.text)
        if not stream:
            # Try fallback: directly in mixdrop page as window.source = "..." or similar
            m2 = re.search(r'MDCore\.\w+\s*=\s*"(//[^"]+\.(?:mp4|m3u8)[^"]*)"', mr.text)
            if m2:
                stream = "https:" + m2.group(1)
        if not stream:
            return False

        video.stream_url = stream
        video.stream_kind = "mp4" if ".mp4" in stream.lower() else "hls"
        video.stream_headers = {
            "Referer": mixdrop_url,
            "User-Agent": USER_AGENT,
        }
        return True


# ── CamCaps.io (vidello.net HLS) ─────────────────────────────────────────

class CamCapsIO(SiteScraper):
    NAME = "camcaps_io"
    BASE_URL = "https://camcaps.io"
    CATEGORY = "adult"
    USE_CLOUDSCRAPER = True
    MIN_ENTRIES = 2
    PROFILE_PATTERNS = [
        "{base}/models/{u}/",
        "{base}/user/{u}",
        "{base}/user/{u}/videos",
    ]
    VIDEO_LINK_RE = re.compile(r'href="(/video/(\d+)/[a-z0-9-]+)"')

    # Inherit NOT_FOUND_MARKERS + _is_valid_profile_response behavior
    NOT_FOUND_MARKERS = KVSScraper.NOT_FOUND_MARKERS

    def _is_valid_profile_response(self, url_requested: str, r: requests.Response) -> bool:
        final_url = r.url
        for marker in self.NOT_FOUND_MARKERS:
            if marker in final_url:
                return False
        req_path = urllib.parse.urlparse(url_requested).path.rstrip("/").lower()
        final_path = urllib.parse.urlparse(final_url).path.rstrip("/").lower()
        if req_path and final_path and not (
            req_path == final_path
            or req_path in final_path
            or final_path in req_path
        ):
            return False
        return True

    def probe(self, username: str) -> Optional[ProbeHit]:
        best: Optional[ProbeHit] = None
        base = self.BASE_URL.rstrip("/")
        for pat in self.PROFILE_PATTERNS:
            url = pat.format(base=base, u=username)
            try:
                r = self.session.get(url, timeout=20)
            except Exception:
                continue
            if r.status_code != 200 or len(r.text) < 1000:
                continue
            if not self._is_valid_profile_response(url, r):
                self.log.debug(f"  [{self.NAME}] probe {url}: rejected (not-found redirect)")
                continue
            matches = self.VIDEO_LINK_RE.findall(r.text)
            unique = {vid for _, vid in matches}
            if len(unique) >= self.MIN_ENTRIES:
                if best is None or len(unique) > best.entry_count:
                    best = ProbeHit(site=self.NAME, url=url, entry_count=len(unique))
        return best

    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        videos: List[VideoRef] = []
        seen: set = set()
        for page in range(1, 20):
            url = hit.url if page == 1 else f"{hit.url.rstrip('/')}/?page={page}"
            try:
                r = self.session.get(url, timeout=20)
            except Exception:
                break
            if r.status_code != 200:
                break
            matches = self.VIDEO_LINK_RE.findall(r.text)
            new = 0
            for path, vid in matches:
                if vid in seen:
                    continue
                seen.add(vid)
                new += 1
                full = self.BASE_URL.rstrip("/") + path
                videos.append(VideoRef(
                    site=self.NAME, video_id=vid, video_url=full, performer=username,
                ))
                if limit and len(videos) >= limit:
                    return videos
            if new == 0:
                break
            time.sleep(0.3)
        return videos

    def extract_stream(self, video: VideoRef) -> bool:
        try:
            r = self.session.get(video.video_url, timeout=20)
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] fetch: {e}")
            return False
        if r.status_code != 200:
            return False
        html = r.text

        mt = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', html)
        if mt:
            video.title = _html.unescape(mt.group(1))

        # Find vidello iframe — could be direct or two-hop via camcaps.io/embed
        vidello_url = None
        # Direct vidello iframe?
        m = re.search(r'<iframe[^>]+src="(https?://vidello\.[^"]+)"', html)
        if m:
            vidello_url = m.group(1)
        else:
            # Two-hop: camcaps embed first
            em = re.search(r'<iframe[^>]+src="(https?://camcaps\.[^"]+/embed/[^"]+)"', html)
            if em:
                try:
                    er = self.session.get(em.group(1), timeout=20,
                                          headers={"Referer": video.video_url})
                    if er.status_code == 200:
                        m2 = re.search(r'<iframe[^>]+src="(https?://vidello\.[^"]+)"', er.text)
                        if m2:
                            vidello_url = m2.group(1)
                except Exception:
                    pass

        if not vidello_url:
            self.log.debug(f"  [{self.NAME}] no vidello iframe found")
            return False

        # Fetch vidello embed
        try:
            vr = self.session.get(vidello_url, timeout=20,
                                  headers={"Referer": self.BASE_URL + "/"})
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] vidello fetch: {e}")
            return False
        if vr.status_code != 200:
            return False

        # Extract sources: [{file: "...m3u8"}]
        ms = re.search(r"file:\s*[\"'](https?://[^\"']+\.m3u8[^\"']*)[\"']", vr.text)
        if not ms:
            ms = re.search(r"sources\s*:\s*\[\s*\{[^}]*file\s*:\s*[\"']([^\"']+)[\"']", vr.text)
        if not ms:
            ms = re.search(r'(https?://[^\s"\'<>]+\.m3u8[^\s"\'<>]*)', vr.text)

        if not ms:
            self.log.debug(f"  [{self.NAME}] no m3u8 in vidello page")
            return False

        video.stream_url = ms.group(1)
        video.stream_kind = "hls"
        video.stream_headers = {
            "Referer": "https://vidello.net/",
            "User-Agent": USER_AGENT,
        }
        return True


# ── camsrip.com (base64-encoded IDs, multi-platform aggregator) ──────────

class Camsrip(SiteScraper):
    """camsrip.com — archives Stripchat/Chaturbate/Camsoda/Bongacams/Cam4.
    Video IDs are base64-encoded numeric IDs. Profile URL: /{user}/profile."""
    NAME = "camsrip"
    BASE_URL = "https://camsrip.com"
    USE_CLOUDSCRAPER = True
    MIN_ENTRIES = 1

    NOT_FOUND_MARKERS = ["/notfound/", "/404/", "/error/", "server error"]
    VIDEO_LINK_RE = re.compile(r'href="(/watch/([A-Za-z0-9+/=]+))"')

    def _is_valid(self, requested: str, r: requests.Response) -> bool:
        if r.status_code != 200:
            return False
        final = r.url.lower()
        for m in self.NOT_FOUND_MARKERS:
            if m in final:
                return False
        if len(r.text) < 500:
            return False
        # Check we're still on the profile page
        if "/profile" not in final and "profile" not in r.text.lower():
            return False
        return True

    def probe(self, username: str) -> Optional[ProbeHit]:
        url = f"{self.BASE_URL}/{username}/profile"
        try:
            r = self.session.get(url, timeout=20)
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] probe: {e}")
            return None
        if not self._is_valid(url, r):
            return None
        matches = self.VIDEO_LINK_RE.findall(r.text)
        unique = {vid for _, vid in matches}
        if len(unique) >= self.MIN_ENTRIES:
            return ProbeHit(site=self.NAME, url=url, entry_count=len(unique))
        return None

    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        videos: List[VideoRef] = []
        seen: set = set()
        for page in range(1, 20):
            url = hit.url if page == 1 else f"{hit.url}?page={page}"
            try:
                r = self.session.get(url, timeout=20)
            except Exception:
                break
            if r.status_code != 200:
                break
            matches = self.VIDEO_LINK_RE.findall(r.text)
            new = 0
            for path, vid_b64 in matches:
                if vid_b64 in seen:
                    continue
                seen.add(vid_b64)
                new += 1
                full = self.BASE_URL + path
                videos.append(VideoRef(
                    site=self.NAME,
                    video_id=vid_b64.rstrip("="),  # cleaner ID
                    video_url=full,
                    performer=username,
                ))
                if limit and len(videos) >= limit:
                    return videos
            if new == 0:
                break
            time.sleep(0.3)
        return videos

    def extract_stream(self, video: VideoRef) -> bool:
        """Fetch watch page, find stream URL (HLS or MP4)."""
        try:
            r = self.session.get(video.video_url, timeout=20)
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] stream fetch: {e}")
            return False
        if r.status_code != 200:
            return False
        html = r.text

        # Title
        mt = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', html)
        if mt:
            video.title = _html.unescape(mt.group(1))

        # Look for various stream sources
        for pat in [
            r'file:\s*["\'](https?://[^"\']+\.m3u8[^"\']*)["\']',
            r'src:\s*["\'](https?://[^"\']+\.m3u8[^"\']*)["\']',
            r'source\s+src="(https?://[^"]+\.m3u8[^"]*)"',
            r'"(https?://[^"]+\.m3u8[^"]*)"',
            r'file:\s*["\'](https?://[^"\']+\.mp4[^"\']*)["\']',
            r'source\s+src="(https?://[^"]+\.mp4[^"]*)"',
        ]:
            m = re.search(pat, html)
            if m:
                url = m.group(1)
                video.stream_url = url
                video.stream_kind = "hls" if ".m3u8" in url else "mp4"
                video.stream_headers = {
                    "Referer": video.video_url,
                    "User-Agent": USER_AGENT,
                }
                return True
        # Look for iframe embed
        m = re.search(r'<iframe[^>]+src="(https?://[^"]+)"', html)
        if m:
            iurl = m.group(1)
            try:
                ir = self.session.get(iurl, timeout=20, headers={"Referer": video.video_url})
                for pat in [
                    r'file:\s*["\'](https?://[^"\']+\.m3u8[^"\']*)["\']',
                    r'(https?://[^\s"\'<>]+\.m3u8[^\s"\'<>]*)',
                    r'(https?://[^\s"\'<>]+\.mp4[^\s"\'<>]*)',
                ]:
                    m2 = re.search(pat, ir.text)
                    if m2:
                        url = m2.group(1)
                        video.stream_url = url
                        video.stream_kind = "hls" if ".m3u8" in url else "mp4"
                        video.stream_headers = {"Referer": iurl, "User-Agent": USER_AGENT}
                        return True
            except Exception:
                pass
        return False


# ── Coomer.st (OnlyFans/Fansly/CandFans mirror, NO auth) ────────────────────

class CoomerKemonoBase(SiteScraper):
    """Shared base for coomer.st and kemono.cr — same API shape.
    Critical: server requires Accept: text/css to bypass DDoS-Guard.

    Kemono's profile endpoint returns post_count=0 when queried by display-name;
    the real count only comes back when the numeric id is used. We therefore
    cache the creators catalog in memory and resolve names → ids lazily.
    """
    CATEGORY = "adult"
    MIN_ENTRIES = 1
    # Username-gated at the API level: /api/v1/{service}/user/{u}/posts.
    AUTHORITATIVE_USER = True
    # List of services this mirror supports (e.g. onlyfans, fansly for coomer)
    SERVICES: List[str] = []
    # When True, resolve username -> numeric id via /api/v1/creators before probing.
    # Required on kemono; unnecessary on coomer (profile-by-name returns real count).
    RESOLVE_VIA_CATALOG: bool = False

    # Class-level catalog cache (shared across instances).
    _catalog_cache: Dict[str, List[dict]] = {}
    _catalog_lock_key = object()

    # CDN-health cache: {base_url: (is_up, checked_at_epoch)}
    # A single pre-flight HEAD to the video-CDN host tells us whether
    # downloads will actually work. Avoids enqueuing hundreds of doomed
    # downloads when the shard CDN is globally null-routed (as happened
    # in 2026-04 when Coomer's 91.149.227.0/24 disappeared from BGP).
    _cdn_health_cache: Dict[str, tuple] = {}
    CDN_HEALTH_TTL = 300   # 5-minute cache

    def _cdn_reachable(self) -> bool:
        """Quick check: can we actually fetch a file from the shard CDN?
        Probes a tiny thumbnail URL with a 6-second timeout. Cached."""
        now = time.time()
        cached = self._cdn_health_cache.get(self.BASE_URL)
        if cached and (now - cached[1]) < self.CDN_HEALTH_TTL:
            return cached[0]
        # Probe: request the 302 redirect target by following one hop
        probe_url = f"{self.BASE_URL}/"
        try:
            r = self.session.get(probe_url, timeout=6, allow_redirects=False)
            # Main site reachable OK. Now try a shard URL explicitly.
            # We synthesize a shard hostname from the BASE_URL host.
            import urllib.parse
            host = urllib.parse.urlparse(self.BASE_URL).hostname or ""
            # Shard hosts are nN.<apex>
            shard = f"n1.{host}"
            try:
                sock = __import__("socket").create_connection((shard, 443), timeout=5)
                sock.close()
                is_up = True
            except OSError as e:
                self.log.warning(f"  [{self.NAME}] shard CDN unreachable "
                                 f"({shard}: {e.__class__.__name__}) — "
                                 f"downloads would fail, skipping download phase")
                is_up = False
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] CDN health probe: {e}")
            is_up = True  # be optimistic if probe itself errors
        self._cdn_health_cache[self.BASE_URL] = (is_up, now)
        return is_up

    def _make_session(self) -> requests.Session:
        s = requests.Session()
        # DDoS-Guard bypass: server instruction is to send Accept: text/css
        s.headers.update({
            "User-Agent": USER_AGENT,
            "Accept": "text/css",
            "Accept-Encoding": "gzip",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": self.BASE_URL + "/",
        })
        return s

    def _load_catalog(self) -> List[dict]:
        """Fetch /api/v1/creators (large JSON) once and cache it."""
        cache_key = self.BASE_URL
        if cache_key in self._catalog_cache:
            return self._catalog_cache[cache_key]
        try:
            r = self.session.get(f"{self.BASE_URL}/api/v1/creators", timeout=60)
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, list):
                    self._catalog_cache[cache_key] = data
                    self.log.debug(f"  [{self.NAME}] cached {len(data)} creators from catalog")
                    return data
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] catalog fetch failed: {e}")
        self._catalog_cache[cache_key] = []
        return []

    def _resolve_via_catalog(self, username: str, service: str) -> Optional[str]:
        """Look up a creator in the catalog. Returns their numeric id or None.
        Matches case-insensitively on `name` or `public_id`."""
        target = username.strip().lower()
        for c in self._load_catalog():
            if c.get("service") != service:
                continue
            if (str(c.get("name", "")).strip().lower() == target
                    or str(c.get("public_id", "")).strip().lower() == target):
                return str(c.get("id"))
        return None

    def probe(self, username: str) -> Optional[ProbeHit]:
        """Probe each service for this username. Returns the one with most posts."""
        best: Optional[ProbeHit] = None
        for service in self.SERVICES:
            # Step 1: figure out which id to query. For coomer, the username
            # itself is a valid id. For kemono we must resolve via catalog.
            query_ids: List[str] = [username]
            if self.RESOLVE_VIA_CATALOG:
                resolved = self._resolve_via_catalog(username, service)
                if resolved:
                    query_ids = [resolved]
                else:
                    # Catalog miss — username probably doesn't exist on this service
                    continue

            for qid in query_ids:
                try:
                    url = f"{self.BASE_URL}/api/v1/{service}/user/{qid}/profile"
                    r = self.session.get(url, timeout=15)
                except Exception:
                    continue
                if r.status_code != 200:
                    continue
                try:
                    data = r.json()
                except Exception:
                    continue
                if not isinstance(data, dict) or "id" not in data:
                    continue
                post_count = int(data.get("post_count", 0) or 0)
                if post_count < self.MIN_ENTRIES:
                    continue
                display_url = f"{self.BASE_URL}/{service}/user/{username}"
                if best is None or post_count > best.entry_count:
                    best = ProbeHit(site=self.NAME, url=display_url, entry_count=post_count,
                                    uploader_id=f"{service}|{data.get('id', qid)}")
        return best

    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        # Extract service and user id from hit.uploader_id
        if "|" in hit.uploader_id:
            service, user_id = hit.uploader_id.split("|", 1)
        else:
            # Fallback: parse from hit.url
            m = re.search(r"/(\w+)/user/([^/]+)", hit.url)
            if not m:
                return []
            service, user_id = m.group(1), m.group(2)

        videos: List[VideoRef] = []
        seen: set = set()
        offset = 0
        while True:
            url = f"{self.BASE_URL}/api/v1/{service}/user/{user_id}/posts?o={offset}"
            try:
                r = self.session.get(url, timeout=20)
            except Exception:
                break
            if r.status_code != 200:
                break
            try:
                posts = r.json()
            except Exception:
                break
            if not posts:
                break
            for post in posts:
                post_id = post.get("id")
                if not post_id or post_id in seen:
                    continue
                seen.add(post_id)
                # Check for video attachments
                # The file field and attachments[] may contain videos
                attachments = []
                if post.get("file") and isinstance(post["file"], dict):
                    attachments.append(post["file"])
                attachments.extend(post.get("attachments", []) or [])
                for att in attachments:
                    if not att.get("path"):
                        continue
                    name = att.get("name", "")
                    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
                    if ext not in ("mp4", "mkv", "webm", "mov", "m4v"):
                        continue
                    media_id = f"{post_id}_{att.get('path', '').split('/')[-1].split('.')[0][:12]}"
                    title = post.get("title", "") or name
                    videos.append(VideoRef(
                        site=self.NAME,
                        video_id=media_id,
                        video_url=self.BASE_URL + "/data" + att["path"],
                        title=title,
                        performer=username,
                        uploader_id=service,
                    ))
                    if limit and len(videos) >= limit:
                        return videos
            if len(posts) < 50:
                break
            offset += 50
            time.sleep(0.8)  # polite — DDoS-Guard is sensitive
        return videos

    def extract_stream(self, video: VideoRef) -> bool:
        """Coomer/Kemono URLs are already direct — just set up download headers.

        Fast-fails when the shard CDN is unreachable from this network
        (common in 2026 due to Coomer's 91.149.227.x subnet being
        null-routed globally). Reports `stream_kind = "cdn_blocked"` so
        the downloader marks the failure permanent and skips the retry.
        """
        if not video.video_url:
            return False
        if not self._cdn_reachable():
            video.stream_kind = "cdn_blocked"
            return False
        video.stream_url = video.video_url
        video.stream_kind = "mp4"
        video.stream_headers = {
            "User-Agent": USER_AGENT,
            "Referer": self.BASE_URL + "/",
            "Accept": "*/*",
        }
        return True


class Coomer(CoomerKemonoBase):
    """coomer.st — OnlyFans/Fansly/CandFans leak mirror."""
    NAME = "coomer"
    BASE_URL = "https://coomer.st"
    SERVICES = ["onlyfans", "fansly", "candfans"]
    COOKIE_DOMAIN = "coomer.st"


class Kemono(CoomerKemonoBase):
    """kemono.cr — Patreon/Fanbox/Gumroad/SubscribeStar/Fantia/Boosty/Discord mirror.

    Kemono's profile-by-name endpoint returns post_count=0 — we must resolve
    the display name to the numeric Patreon/Fanbox id via the creators catalog.
    """
    NAME = "kemono"
    BASE_URL = "https://kemono.cr"
    SERVICES = ["patreon", "fanbox", "gumroad", "subscribestar", "fantia", "boosty", "discord", "dlsite"]
    COOKIE_DOMAIN = "kemono.cr"
    RESOLVE_VIA_CATALOG = True


# ── RedGifs (user profile API, NO auth) ─────────────────────────────────────

class RedGifs(SiteScraper):
    """RedGifs — mostly used for Reddit-linked video content. Has clean v2 API."""
    NAME = "redgifs"
    BASE_URL = "https://api.redgifs.com"
    CATEGORY = "adult"
    MIN_ENTRIES = 1
    AUTHORITATIVE_USER = True   # /v1/users/{u} is username-gated

    def _get_token(self) -> Optional[str]:
        """RedGifs requires a guest temporary token obtained via /v2/auth/temporary."""
        try:
            r = self.session.get(f"{self.BASE_URL}/v2/auth/temporary", timeout=15)
            if r.status_code == 200:
                data = r.json()
                token = data.get("token")
                if token:
                    self.session.headers["Authorization"] = f"Bearer {token}"
                    return token
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] token fetch: {e}")
        return None

    def probe(self, username: str) -> Optional[ProbeHit]:
        if "Authorization" not in self.session.headers:
            if not self._get_token():
                return None
        # RedGifs deprecated /v2/users/{u} for profiles; /v1/users/{u} still works.
        url = f"{self.BASE_URL}/v1/users/{username.lower()}"
        try:
            r = self.session.get(url, timeout=15)
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] probe: {e}")
            return None
        if r.status_code == 401:
            self._get_token()
            try:
                r = self.session.get(url, timeout=15)
            except Exception:
                return None
        if r.status_code != 200:
            return None
        try:
            data = r.json()
        except Exception:
            return None
        count = int(data.get("publishedGifs", data.get("gifs", 0)) or 0)
        if count < self.MIN_ENTRIES:
            return None
        return ProbeHit(site=self.NAME, url=f"https://www.redgifs.com/users/{username}",
                        entry_count=count, uploader_id=username.lower())

    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        if "Authorization" not in self.session.headers:
            if not self._get_token():
                return []
        videos: List[VideoRef] = []
        seen: set = set()
        page = 1
        username_lower = hit.uploader_id or username.lower()
        while True:
            url = f"{self.BASE_URL}/v2/users/{username_lower}/search"
            try:
                r = self.session.get(url, params={"page": page, "count": 80, "order": "best"}, timeout=20)
            except Exception:
                break
            if r.status_code != 200:
                break
            try:
                data = r.json()
            except Exception:
                break
            gifs = data.get("gifs", [])
            if not gifs:
                break
            for g in gifs:
                gid = g.get("id")
                if not gid or gid in seen:
                    continue
                seen.add(gid)
                urls = g.get("urls", {})
                # Prefer hd over sd
                stream = urls.get("hd") or urls.get("sd") or urls.get("vthumbnail")
                if not stream:
                    continue
                videos.append(VideoRef(
                    site=self.NAME,
                    video_id=gid,
                    video_url=stream,
                    title=g.get("description", "") or gid,
                    duration=g.get("duration", 0) or 0,
                    performer=username,
                ))
                # We can skip the extract_stream step — URL is already direct
                videos[-1].stream_url = stream
                videos[-1].stream_kind = "mp4"
                videos[-1].stream_headers = {
                    "User-Agent": USER_AGENT,
                    "Referer": "https://www.redgifs.com/",
                }
                if limit and len(videos) >= limit:
                    return videos
            pages = data.get("pages", 1)
            if page >= pages:
                break
            page += 1
            time.sleep(0.5)
        return videos

    def extract_stream(self, video: VideoRef) -> bool:
        # Already populated during enumerate
        if video.stream_url:
            return True
        # Fallback: fetch single gif by ID
        gid = video.video_id
        if "Authorization" not in self.session.headers:
            self._get_token()
        try:
            r = self.session.get(f"{self.BASE_URL}/v2/gifs/{gid}", timeout=15)
        except Exception:
            return False
        if r.status_code != 200:
            return False
        try:
            data = r.json()
        except Exception:
            return False
        urls = (data.get("gif") or {}).get("urls", {})
        stream = urls.get("hd") or urls.get("sd")
        if not stream:
            return False
        video.stream_url = stream
        video.stream_kind = "mp4"
        video.stream_headers = {
            "User-Agent": USER_AGENT,
            "Referer": "https://www.redgifs.com/",
        }
        return True


# ── X.com / Twitter (requires auth cookies for reliable access) ──────────────

class XCom(SiteScraper):
    """X.com (Twitter) user video scraper. Uses the private GraphQL API with
    auth cookies (auth_token + ct0). Premium accounts work best — higher rate
    limits and access to long videos."""
    NAME = "xcom"
    BASE_URL = "https://x.com"
    CATEGORY = "mainstream"
    USE_CLOUDSCRAPER = False
    MIN_ENTRIES = 1
    COOKIE_DOMAIN = "x.com"
    AUTHORITATIVE_USER = True   # GraphQL UserMedia is keyed by rest_id

    BEARER = ("Bearer AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejR"
              "COuH5E6I8xnZz4puTs%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA")
    # Query IDs — if these rotate, scraper must update. Known working 2026.
    QID_USER_BY_NAME = ["ck5KkZ8t5cOmoLssopN99Q", "1VOOyvKkiI3FMmkeDNxM9A"]
    QID_USER_MEDIA = ["jCRhbOzdgOHp6u9H4g2tEg", "vFPc2LVIu7so2uA_gHQAdg"]

    @staticmethod
    def _stored_creds() -> dict:
        """X credentials from the machine-local secret store, if any.

        Lets a user authenticate without exporting browser cookies. Kept out of
        config.json deliberately — see secret_store's module docstring.
        """
        try:
            import secret_store
            return secret_store.get_all("x")
        except Exception:
            return {}

    def _cookie_creds(self) -> dict:
        """auth_token / ct0 pulled from the loaded cookie jar."""
        out = {}
        for c in (self._cookie_jar or []):
            if "x.com" in c.domain or "twitter.com" in c.domain:
                if c.name in ("auth_token", "ct0"):
                    out[c.name] = c.value
        return out

    def _creds(self) -> dict:
        """Effective credentials: cookie jar first, secret store as fallback."""
        creds = dict(self._stored_creds())
        creds.update({k: v for k, v in self._cookie_creds().items() if v})
        return creds

    def _make_session(self) -> requests.Session:
        s = super()._make_session()
        creds = self._creds()
        ct0 = creds.get("ct0", "")
        auth_token = creds.get("auth_token", "")
        # A user-supplied bearer (X API credential) overrides the public web
        # bearer; the web one is a well-known constant, not a secret.
        bearer = creds.get("bearer") or self.BEARER
        if bearer and not bearer.lower().startswith("bearer "):
            bearer = f"Bearer {bearer}"
        s.headers.update({
            "authorization": bearer,
            "x-csrf-token": ct0,
            "x-twitter-auth-type": "OAuth2Session" if ct0 else "",
            "x-twitter-active-user": "yes",
            "x-twitter-client-language": "en",
            "content-type": "application/json",
            "Referer": "https://x.com/",
        })
        if not ct0:
            del s.headers["x-twitter-auth-type"]
        # auth_token from the secret store won't be in the cookie jar, so set
        # it on the session explicitly.
        if auth_token and not self._cookie_creds().get("auth_token"):
            s.cookies.set("auth_token", auth_token, domain=".x.com")
            if ct0:
                s.cookies.set("ct0", ct0, domain=".x.com")
        return s

    def _check_auth(self) -> bool:
        creds = self._creds()
        return bool(creds.get("auth_token") and creds.get("ct0"))

    def auth_hint(self) -> str:
        """Why X was skipped, in words the user can act on. Never echoes a
        credential value."""
        creds = self._creds()
        have = [k for k in ("auth_token", "ct0") if creds.get(k)]
        if len(have) == 2:
            return ""
        missing = [k for k in ("auth_token", "ct0") if not creds.get(k)]
        return (f"X needs a logged-in session (missing: {', '.join(missing)}). "
                f"Add an x.com cookies.txt, or store credentials with "
                f"secret_store (HARVESTR_X_AUTH_TOKEN / HARVESTR_X_CT0). "
                f"X only serves adult posts to logged-in sessions.")

    def _gql_get(self, qid_list: List[str], op_name: str, variables: dict,
                 features: Optional[dict] = None) -> Optional[dict]:
        features = features or {
            "rweb_tipjar_consumption_enabled": True,
            "responsive_web_graphql_exclude_directive_enabled": True,
            "verified_phone_label_enabled": False,
            "creator_subscriptions_tweet_preview_api_enabled": True,
            "responsive_web_graphql_timeline_navigation_enabled": True,
            "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
            "communities_web_enable_tweet_community_results_fetch": True,
            "c9s_tweet_anatomy_moderator_badge_enabled": True,
            "articles_preview_enabled": True,
            "tweetypie_unmention_optimization_enabled": True,
            "responsive_web_edit_tweet_api_enabled": True,
            "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
            "view_counts_everywhere_api_enabled": True,
            "longform_notetweets_consumption_enabled": True,
            "responsive_web_twitter_article_tweet_consumption_enabled": True,
            "tweet_awards_web_tipping_enabled": False,
            "creator_subscriptions_quote_tweet_preview_enabled": False,
            "freedom_of_speech_not_reach_fetch_enabled": True,
            "standardized_nudges_misinfo": True,
            "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
            "rweb_video_timestamps_enabled": True,
            "longform_notetweets_rich_text_read_enabled": True,
            "longform_notetweets_inline_media_enabled": True,
            "responsive_web_enhance_cards_enabled": False,
        }
        params = {
            "variables": json.dumps(variables, separators=(",", ":")),
            "features": json.dumps(features, separators=(",", ":")),
        }
        for qid in qid_list:
            url = f"{self.BASE_URL}/i/api/graphql/{qid}/{op_name}"
            for attempt in range(3):
                try:
                    r = self.session.get(url, params=params, timeout=30)
                except Exception as e:
                    self.log.debug(f"  [{self.NAME}] {op_name}: {e}")
                    break
                if r.status_code == 200:
                    try:
                        return r.json()
                    except Exception:
                        return None
                if r.status_code == 429:
                    reset = int(r.headers.get("x-rate-limit-reset", 0))
                    wait = max(30, reset - int(time.time())) if reset else 60
                    self.log.debug(f"  [{self.NAME}] rate limited, waiting {wait}s")
                    time.sleep(min(wait, 300))
                    continue
                if r.status_code in (400, 401, 404):
                    break  # try next qid
        return None

    def probe(self, username: str) -> Optional[ProbeHit]:
        if not self._check_auth():
            # WARNING, not debug: with no credentials this scraper returns
            # nothing for every username, and at debug level the user just saw
            # "no results from X" with no way to know auth was the reason.
            # Once per run is enough — it's a config fact, not a per-user one.
            if not getattr(XCom, "_warned_no_auth", False):
                XCom._warned_no_auth = True
                self.log.warning(f"  [{self.NAME}] {self.auth_hint()}")
            return None
        data = self._gql_get(
            self.QID_USER_BY_NAME, "UserByScreenName",
            variables={"screen_name": username, "withSafetyModeUserFields": True},
        )
        if not data:
            return None
        try:
            result = data["data"]["user"]["result"]
            if result.get("__typename") == "UserUnavailable":
                return None
            user_id = result["rest_id"]
            # media_count is on legacy
            media_count = int(result.get("legacy", {}).get("media_count", 0))
        except (KeyError, TypeError):
            return None
        if media_count < 1:
            return None
        return ProbeHit(site=self.NAME, url=f"https://x.com/{username}/media",
                        entry_count=media_count, uploader_id=user_id)

    def _walk_tweets(self, node):
        """Recursively yield Tweet objects from a nested entry."""
        if isinstance(node, dict):
            tt = node.get("__typename")
            if tt == "Tweet":
                yield node
            elif tt == "TweetWithVisibilityResults":
                inner = node.get("tweet")
                if inner:
                    yield inner
            for v in node.values():
                yield from self._walk_tweets(v)
        elif isinstance(node, list):
            for v in node:
                yield from self._walk_tweets(v)

    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        user_id = hit.uploader_id
        if not user_id:
            return []
        videos: List[VideoRef] = []
        seen_media: set = set()
        cursor = None
        for _ in range(50):  # hard cap on pages
            variables = {
                "userId": user_id,
                "count": 100,
                "includePromotedContent": False,
                "withClientEventToken": False,
                "withBirdwatchNotes": False,
                "withVoice": True,
                "withV2Timeline": True,
            }
            if cursor:
                variables["cursor"] = cursor
            data = self._gql_get(
                self.QID_USER_MEDIA, "UserMedia", variables=variables,
            )
            if not data:
                break
            try:
                instructions = (
                    data["data"]["user"]["result"]
                    ["timeline_v2"]["timeline"]["instructions"]
                )
            except (KeyError, TypeError):
                break
            new_count = 0
            next_cursor = None
            for inst in instructions:
                if inst.get("type") not in ("TimelineAddEntries", "TimelineAddToModule"):
                    continue
                for entry in (inst.get("entries") or inst.get("moduleItems") or []):
                    entry_id = entry.get("entryId", "")
                    content = entry.get("content") or entry.get("item", {}).get("itemContent", {})
                    if content.get("entryType") == "TimelineTimelineCursor" or "cursor-bottom" in entry_id:
                        if content.get("cursorType") == "Bottom" or "cursor-bottom" in entry_id:
                            next_cursor = content.get("value")
                        continue
                    for tweet in self._walk_tweets(content):
                        tid = tweet.get("rest_id") or tweet.get("legacy", {}).get("id_str")
                        legacy = tweet.get("legacy", {})
                        media_list = legacy.get("extended_entities", {}).get("media", [])
                        for media in media_list:
                            if media.get("type") not in ("video", "animated_gif"):
                                continue
                            media_id = media.get("id_str") or f"{tid}_{len(videos)}"
                            if media_id in seen_media:
                                continue
                            seen_media.add(media_id)
                            # Pick best variant
                            variants = (media.get("video_info") or {}).get("variants", [])
                            mp4s = [v for v in variants if v.get("content_type") == "video/mp4" and v.get("bitrate")]
                            hls = [v for v in variants if v.get("content_type") == "application/x-mpegURL"]
                            chosen = max(mp4s, key=lambda v: v["bitrate"]) if mp4s else (hls[0] if hls else None)
                            if not chosen:
                                continue
                            title = (legacy.get("full_text", "")[:80] or media_id).replace("\n", " ")
                            vr = VideoRef(
                                site=self.NAME,
                                video_id=f"{tid}_{media_id}",
                                video_url=f"https://x.com/{username}/status/{tid}",
                                title=title,
                                performer=username,
                                duration=(media.get("video_info") or {}).get("duration_millis", 0) / 1000.0,
                            )
                            vr.stream_url = chosen["url"]
                            vr.stream_kind = "hls" if chosen["content_type"] == "application/x-mpegURL" else "mp4"
                            vr.stream_headers = {
                                "User-Agent": USER_AGENT,
                                "Referer": "https://x.com/",
                            }
                            videos.append(vr)
                            new_count += 1
                            if limit and len(videos) >= limit:
                                return videos
            if not next_cursor or new_count == 0:
                break
            cursor = next_cursor
            time.sleep(1.5)  # avoid rate limiting
        return videos

    def extract_stream(self, video: VideoRef) -> bool:
        # Already populated during enumerate
        return bool(video.stream_url)


# ── Reddit (user's submitted videos via .json API) ──────────────────────────

class RedditUser(SiteScraper):
    """Reddit user's video submissions. Uses the public .json API (no auth needed)."""
    NAME = "reddit"
    BASE_URL = "https://www.reddit.com"
    CATEGORY = "mainstream"
    MIN_ENTRIES = 1
    AUTHORITATIVE_USER = True   # /user/{u}/submitted.json is username-gated

    def _make_session(self) -> requests.Session:
        s = super()._make_session()
        # Reddit's .json API blocks Accept: text/html — it serves the HTML page
        # when it detects browser-ish headers. Needs application/json or */*.
        s.headers["User-Agent"] = USER_AGENT
        s.headers["Accept"] = "application/json, */*"
        # Reddit's bot detector fires a 403 when *only* Accept-Language: en-US,en;q=0.9
        # is present (i.e. the minimal browser-y signature with a specific UA).
        # Drop it — Reddit ignores missing Accept-Language just fine.
        s.headers.pop("Accept-Language", None)
        return s

    def probe(self, username: str) -> Optional[ProbeHit]:
        url = f"{self.BASE_URL}/user/{username}/submitted.json?limit=100"
        try:
            r = self.session.get(url, timeout=15)
        except Exception:
            return None
        if r.status_code != 200:
            return None
        try:
            data = r.json()
        except Exception:
            return None
        children = (data.get("data") or {}).get("children", [])
        video_count = sum(
            1 for c in children
            if (c.get("data") or {}).get("is_video") or
               "v.redd.it" in str((c.get("data") or {}).get("url", "")) or
               "redgifs.com" in str((c.get("data") or {}).get("url", ""))
        )
        if video_count < 1:
            return None
        return ProbeHit(site=self.NAME, url=f"https://www.reddit.com/user/{username}/submitted/",
                        entry_count=video_count, uploader_id=username)

    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        videos: List[VideoRef] = []
        seen: set = set()
        after = None
        for _ in range(20):  # max 20 pages × 100 = 2000 submissions
            url = f"{self.BASE_URL}/user/{username}/submitted.json?limit=100"
            if after:
                url += f"&after={after}"
            try:
                r = self.session.get(url, timeout=15)
            except Exception:
                break
            if r.status_code != 200:
                break
            try:
                data = r.json()
            except Exception:
                break
            children = (data.get("data") or {}).get("children", [])
            if not children:
                break
            for c in children:
                post = c.get("data") or {}
                post_id = post.get("id")
                if not post_id or post_id in seen:
                    continue
                seen.add(post_id)
                video_url = None
                is_hls = False
                # v.redd.it video (Reddit's own hosting)
                if post.get("is_video"):
                    media = post.get("media", {})
                    rv = media.get("reddit_video") if media else None
                    if rv:
                        video_url = rv.get("fallback_url") or rv.get("hls_url")
                        if rv.get("hls_url") and ".m3u8" in (rv.get("hls_url") or ""):
                            is_hls = "hls_url" in rv and video_url == rv.get("hls_url")
                # RedGifs, GfyCat links
                elif "redgifs.com" in str(post.get("url", "")):
                    # Let RedGifs scraper handle if we can; otherwise skip
                    continue
                # Direct video URL in post.url
                elif any(ext in str(post.get("url", "")) for ext in [".mp4", ".webm", ".mov"]):
                    video_url = post.get("url")
                if not video_url:
                    continue
                title = post.get("title", "")[:120] or post_id
                vr = VideoRef(
                    site=self.NAME,
                    video_id=post_id,
                    video_url=f"https://www.reddit.com{post.get('permalink', '')}",
                    title=title,
                    performer=username,
                )
                vr.stream_url = video_url
                vr.stream_kind = "hls" if ".m3u8" in video_url or is_hls else "mp4"
                vr.stream_headers = {
                    "User-Agent": USER_AGENT,
                    "Referer": "https://www.reddit.com/",
                }
                videos.append(vr)
                if limit and len(videos) >= limit:
                    return videos
            after = (data.get("data") or {}).get("after")
            if not after:
                break
            time.sleep(1.0)
        return videos

    def extract_stream(self, video: VideoRef) -> bool:
        return bool(video.stream_url)


# ── Recu.me (requires browser cookies — cf_clearance + optional premium) ──

class Recume(SiteScraper):
    """Recu.me — Chaturbate recordings archive. Requires authenticated cookies
    (cf_clearance from a browser session, plus optional premium login cookie
    for unlimited plays).

    Setup: user must export browser cookies for recu.me into cookies.txt and
    point `cookies_file` at it. Free tier allows ~1-5 plays/day; premium is
    unlimited. Without cookies, every request returns Cloudflare challenge."""
    NAME = "recume"
    BASE_URL = "https://recu.me"
    CATEGORY = "adult"
    USE_CLOUDSCRAPER = True
    MIN_ENTRIES = 1
    COOKIE_DOMAIN = "recu.me"

    VIDEO_LINK_RE = re.compile(r'href="(/(?:[\w.-]+/)?video/(\d+)/play)"')
    PLAY_TOKEN_RE = re.compile(
        r'id="play_button"[^>]*data-video-id="(?P<vid>\d+)"[^>]*data-token="(?P<token>[^"]+)"',
        re.DOTALL,
    )
    # Alternative: find token after the video ID appears
    PLAY_TOKEN_RE2 = re.compile(
        r'data-video-id="(?P<vid>\d+)"[^>]*data-token="(?P<token>[^"]+)"',
        re.DOTALL,
    )

    def _is_blocked(self, r: requests.Response) -> bool:
        """Detect Cloudflare challenge or missing cookies."""
        body = r.text[:2000].lower()
        if r.status_code == 403:
            return True
        if "just a moment" in body and "challenge" in body:
            return True
        if "cf_clearance" in body and "cloudflare" in body:
            return True
        if "/account/signin" in r.url:
            return True
        return False

    def _check_cookies(self) -> bool:
        """Verify cookies contain cf_clearance or im18."""
        if not self._cookie_jar:
            return False
        names = [c.name for c in self._cookie_jar if self.COOKIE_DOMAIN in c.domain]
        return "cf_clearance" in names

    def probe(self, username: str) -> Optional[ProbeHit]:
        if not self._check_cookies():
            self.log.debug(f"  [{self.NAME}] no cf_clearance cookie — skipping")
            return None
        url = f"{self.BASE_URL}/performer/{username}"
        try:
            r = self.session.get(url, timeout=20)
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] probe: {e}")
            return None
        if r.status_code != 200 or self._is_blocked(r):
            self.log.debug(f"  [{self.NAME}] probe blocked or {r.status_code}")
            return None
        matches = self.VIDEO_LINK_RE.findall(r.text)
        unique = {vid for _, vid in matches}
        if not unique:
            return None
        return ProbeHit(site=self.NAME, url=url, entry_count=len(unique))

    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        videos: List[VideoRef] = []
        seen: set = set()
        for page in range(1, 50):
            url = hit.url if page == 1 else f"{hit.url}?sort=date&page={page}"
            try:
                r = self.session.get(url, timeout=20)
            except Exception:
                break
            if r.status_code != 200 or self._is_blocked(r):
                break
            matches = self.VIDEO_LINK_RE.findall(r.text)
            new = 0
            for path, vid in matches:
                if vid in seen:
                    continue
                seen.add(vid)
                new += 1
                full = self.BASE_URL + path
                videos.append(VideoRef(
                    site=self.NAME, video_id=vid, video_url=full, performer=username,
                ))
                if limit and len(videos) >= limit:
                    return videos
            if new == 0:
                break
            time.sleep(1.0)
        return videos

    def _sign_ts_url(self, url: str) -> str:
        """Append &check=... signature to a .ts segment URL.
        Algorithm from baconator696/Recu-Download: check = req[:4] + uid[2:6] + expires[-4:]"""
        uid_m = re.search(r'uid=([^&]*)', url)
        exp_m = re.search(r'expires=([^&]*)', url)
        req_m = re.search(r'request_id=([^&]*)', url)
        if not (uid_m and exp_m and req_m):
            return url
        check = req_m.group(1)[:4] + uid_m.group(1)[2:6] + exp_m.group(1)[-4:]
        return f"{url}&check={check}"

    def extract_stream(self, video: VideoRef) -> bool:
        try:
            r = self.session.get(video.video_url, timeout=20)
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] stream fetch: {e}")
            return False
        if r.status_code != 200:
            self.log.debug(f"  [{self.NAME}] HTTP {r.status_code}")
            return False
        if self._is_blocked(r):
            self.log.warning(f"  [{self.NAME}] blocked by Cloudflare — cf_clearance expired?")
            return False
        html = r.text

        # Title
        mt = re.search(r'<title>([^<]+)</title>', html)
        if mt:
            video.title = _html.unescape(mt.group(1).strip())

        # Find token
        m = self.PLAY_TOKEN_RE.search(html) or self.PLAY_TOKEN_RE2.search(html)
        if not m:
            # Fallback: any data-token
            m2 = re.search(r'data-token="([^"]+)"', html)
            if not m2:
                self.log.debug(f"  [{self.NAME}] no data-token in video page")
                return False
            token = m2.group(1)
            vid = video.video_id
        else:
            token = m.group("token")
            vid = m.group("vid")

        # Call API
        api_url = f"{self.BASE_URL}/api/video/{vid}?token={urllib.parse.quote(token, safe='&=-')}"
        try:
            ar = self.session.get(api_url, timeout=15, headers={
                "Referer": video.video_url,
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "*/*",
            })
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] API fetch: {e}")
            return False
        body = ar.text.strip()

        # Sentinel responses
        if body == "shall_subscribe":
            self.log.info(f"  [{self.NAME}] {vid}: daily free quota exhausted (needs premium)")
            video.stream_kind = "private"  # mark permanent-skip
            return False
        if body == "shall_signin":
            self.log.info(f"  [{self.NAME}] {vid}: not signed in (cookies expired?)")
            return False
        if body == "wrong_token":
            self.log.debug(f"  [{self.NAME}] {vid}: token expired (will retry)")
            return False

        # Body is an HTML fragment with <source src="m3u8"> or <video src="mp4">
        ms = re.search(r'<source\s+src="([^"]+)"', body)
        if not ms:
            ms = re.search(r'<video[^>]+src="([^"]+)"', body)
        if not ms:
            self.log.debug(f"  [{self.NAME}] no media source in API response")
            return False

        stream_url = ms.group(1).replace("&amp;", "&")
        video.stream_url = stream_url
        video.stream_kind = "hls" if ".m3u8" in stream_url else "mp4"
        video.stream_headers = {
            "Referer": video.video_url,
            "User-Agent": USER_AGENT,
            "Origin": self.BASE_URL,
        }
        return True


# ── CamSmut.com (VOE.sx video host + optional login) ─────────────────────────

import base64 as _base64


class CamSmut(SiteScraper):
    """camsmut.com — free-to-view cam archive site that hosts videos on
    VOE.sx. No login required.

    camsmut.com uses client-side URL obfuscation: video hashes in the HTML
    have one extra character that is stripped by a JS `pointerover` event
    before navigation. Without that transform every video page 404s — hence
    the `_deobfuscate_path` helper. Credentials are still plumbed through
    for rare cases where the user wants to log in (e.g. to vote or favorite),
    but they are NOT required for downloads.

    Pipeline:
      search/listing page → _deobfuscate_path on each href
      → fetch cleaned /video/<hash>/<slug>
      → parse iframe data-src (reversed base64)
      → decode → VOE.sx embed URL
      → hand to yt-dlp's built-in VoeIE extractor → m3u8 → ffmpeg
    """

    NAME = "camsmut"
    BASE_URL = "https://camsmut.com"
    CATEGORY = "cam"
    MIN_ENTRIES = 1
    COOKIE_DOMAIN = "camsmut.com"

    # Optional credentials — set by the CLI / webui after reading config.
    USERNAME: str = ""
    PASSWORD: str = ""

    VIDEO_LINK_RE = re.compile(r'href="(/video/([a-z0-9]+)/([^"]+))"', re.IGNORECASE)
    PLAYER_DATA_SRC_RE = re.compile(
        r'id="player"[^>]*data-src="([^"]+)"', re.IGNORECASE)
    CSRF_RE = re.compile(
        r'<input[^>]+type="hidden"[^>]+value="([A-Za-z0-9]{16,})"', re.IGNORECASE)

    # When the session isn't authenticated, every video page returns 404.
    # After this many consecutive 404s on extract_stream, abort remaining
    # extractions for the session (saves 200+ HTTP calls on dead searches).
    MAX_CONSECUTIVE_404S = 3
    _consecutive_404s: int = 0
    _extract_circuit_broken: bool = False

    def _make_session(self) -> requests.Session:
        s = super()._make_session()
        # Skip age gate; harmless cookie.
        s.cookies.set("access", "1", domain="camsmut.com", path="/")
        self._logged_in = False
        return s

    def _credentials(self) -> tuple[str, str]:
        """Resolve camsmut credentials from (in order): class attrs,
        CAMSMUT_* env vars, camsmut_credentials.json in script dir."""
        u, p = self.USERNAME, self.PASSWORD
        if not u or not p:
            u = u or os.environ.get("CAMSMUT_USERNAME", "")
            p = p or os.environ.get("CAMSMUT_PASSWORD", "")
        if not u or not p:
            try:
                creds_file = Path(__file__).with_name("camsmut_credentials.json")
                if creds_file.exists():
                    data = json.loads(creds_file.read_text(encoding="utf-8"))
                    u = u or data.get("username", "")
                    p = p or data.get("password", "")
            except Exception:
                pass
        return u, p

    def _login(self) -> bool:
        if self._logged_in:
            return True
        u, p = self._credentials()
        if not u or not p:
            self.log.debug(f"  [{self.NAME}] no credentials — skipping login")
            return False
        try:
            r = self.session.get(f"{self.BASE_URL}/login", timeout=15)
            if r.status_code != 200:
                return False
            csrf = ""
            m = self.CSRF_RE.search(r.text)
            if m:
                csrf = m.group(1)
            # Find the actual field names
            csrf_field = "csrf"
            for mm in re.finditer(r'<input[^>]+name="([^"]+)"[^>]+type="hidden"', r.text):
                csrf_field = mm.group(1)
            payload = {"username": u, "password": p, "remember": "on"}
            if csrf:
                payload[csrf_field] = csrf
            r2 = self.session.post(
                f"{self.BASE_URL}/login",
                data=payload, timeout=15, allow_redirects=True,
                headers={"Referer": f"{self.BASE_URL}/login"},
            )
            # Heuristic: if the login page is NOT in the final URL, we
            # probably succeeded. Verify by hitting any known-good page.
            self._logged_in = "/login" not in r2.url or r2.status_code == 200
            if self._logged_in:
                self.log.debug(f"  [{self.NAME}] login OK for {u}")
            else:
                self.log.warning(f"  [{self.NAME}] login failed for {u}")
            return self._logged_in
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] login exception: {e}")
            return False

    def _has_session_cookie(self) -> bool:
        """Check if we already have a valid session cookie (from cookies.txt)."""
        for c in self.session.cookies:
            if "camsmut.com" in (c.domain or "") and "session" in c.name.lower():
                return True
        return False

    def _ensure_auth(self) -> None:
        """Login via credentials if cookies don't already provide a session."""
        if self._has_session_cookie():
            return
        self._login()

    @staticmethod
    def _decode_data_src(encoded: str) -> str:
        """atob(encoded.split('').reverse().join('')) — camsmut's embed obfuscation.

        The reversed base64 string may be missing '=' padding (JS atob is
        lenient; Python's b64decode isn't). Try all padding lengths.
        """
        reversed_enc = encoded[::-1]
        for extra in range(4):
            try:
                decoded = _base64.b64decode(reversed_enc + "=" * extra).decode("utf-8")
                if decoded.startswith("http"):
                    return decoded
            except Exception:
                continue
        return ""

    def probe(self, username: str) -> Optional[ProbeHit]:
        self._ensure_auth()
        try:
            r = self.session.get(
                f"{self.BASE_URL}/search",
                params={"q": username}, timeout=20,
            )
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] probe: {e}")
            return None
        if r.status_code != 200:
            return None
        matches = self.VIDEO_LINK_RE.findall(r.text)
        if not matches:
            return None
        # Filter to links whose slug contains the username (reduces false positives
        # on cross-performer "similar videos" sections)
        u_lower = username.lower()
        filtered = [m for m in matches if u_lower in m[2].lower()]
        if not filtered:
            # Fall back to all matches if filter is too aggressive
            filtered = matches
        unique = {vhash for _, vhash, _ in filtered}
        if len(unique) < self.MIN_ENTRIES:
            return None
        return ProbeHit(
            site=self.NAME,
            url=f"{self.BASE_URL}/search?q={username}",
            entry_count=len(unique),
        )

    # Real video hashes on camsmut.com are 7 characters. Listing pages append
    # 1-2 random decoy chars to defeat naive scrapers — the count varies per
    # render. The first 7 chars are always the canonical hash.
    _CANONICAL_HASH_LEN = 7

    @classmethod
    def _deobfuscate_path(cls, href: str) -> tuple[str, str]:
        """Undo camsmut's anti-scraper hash obfuscation.

        camsmut.com appends 1-2 random decoy characters to every video
        hash on listing pages. The server only accepts the canonical
        7-char hash for /video/<hash>/<slug> requests. The original JS
        used to drop exactly one char (the obfuscation was 1-char), but
        as of May 2026 the site rotates 1-2 chars and the only safe
        approach is to truncate to the first 7 chars.

        Empirically verified May 2026:
          - 9-char `qjk17l88p`/`qjk17l8o1`/`qjk17l8cp` → all 404
          - 8-char `qjk17l88`/`mgvp97vj` → 404
          - 7-char `qjk17l8`/`mgvp97v` → 200 OK with player iframe

        Returns (clean_href, clean_hash). Empty hash means the input
        wasn't a /video/<hash>/<slug> URL we recognized."""
        if not href.startswith("/video/"):
            return href, ""
        # /video/<hash>/<slug> — split out the hash, truncate, reassemble
        m = re.match(r"^(/video/)([a-z0-9]+)(/.*)$", href, re.IGNORECASE)
        if not m:
            return href, ""
        prefix, raw_hash, suffix = m.group(1), m.group(2), m.group(3)
        if len(raw_hash) < cls._CANONICAL_HASH_LEN:
            # Already shorter than canonical (rare) — pass through unchanged
            return href, raw_hash
        clean_hash = raw_hash[:cls._CANONICAL_HASH_LEN]
        return prefix + clean_hash + suffix, clean_hash

    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        self._ensure_auth()
        videos: List[VideoRef] = []
        seen: set = set()
        u_lower = username.lower()
        for page in range(1, 50):
            url = hit.url if page == 1 else f"{hit.url}&page={page}"
            try:
                r = self.session.get(url, timeout=20)
            except Exception:
                break
            if r.status_code != 200:
                break
            matches = self.VIDEO_LINK_RE.findall(r.text)
            new_this_page = 0
            for path, raw_hash, slug in matches:
                # Apply the client-side URL deobfuscation JS does on hover.
                # Without this, every video page returns 404.
                clean_path, clean_hash = self._deobfuscate_path(path)
                if not clean_hash:
                    continue
                if clean_hash in seen:
                    continue
                if u_lower not in slug.lower() and u_lower not in clean_path.lower():
                    continue
                seen.add(clean_hash)
                new_this_page += 1
                videos.append(VideoRef(
                    site=self.NAME,
                    video_id=clean_hash,
                    video_url=f"{self.BASE_URL}{clean_path}",
                    title=slug.replace("-", " "),
                    performer=username,
                ))
                if limit and len(videos) >= limit:
                    return videos
            if new_this_page == 0:
                break
            time.sleep(0.5)
        return videos

    def extract_stream(self, video: VideoRef) -> bool:
        """Resolve the VOE.sx stream URL for a single video.

        Flow: GET the camsmut video page -> decode the iframe's data-src ->
        yields the VOE embed URL. We then delegate to yt-dlp's built-in
        VoeIE extractor to resolve the m3u8 stream URL.
        """
        # Circuit-breaker: if we've seen N consecutive 404s, the search is
        # returning stale results or we're unauthenticated — stop trying.
        if self._extract_circuit_broken:
            video.stream_kind = "private"
            return False
        self._ensure_auth()
        try:
            r = self.session.get(video.video_url, timeout=20)
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] page fetch: {e}")
            return False
        if r.status_code == 404:
            video.stream_kind = "private"
            self._consecutive_404s += 1
            if self._consecutive_404s >= self.MAX_CONSECUTIVE_404S:
                self._extract_circuit_broken = True
                self.log.info(
                    f"  [{self.NAME}] giving up: {self._consecutive_404s} "
                    f"consecutive 404s (search results are stale / need login). "
                    f"Remaining refs will be marked private without probing."
                )
            return False
        # Reset counter on any non-404 response
        self._consecutive_404s = 0
        if r.status_code != 200:
            return False
        m = self.PLAYER_DATA_SRC_RE.search(r.text)
        if not m:
            return False
        voe_url = self._decode_data_src(m.group(1))
        if not voe_url or "http" not in voe_url:
            return False

        # Multi-tier embed extraction: host-specific no-browser → yt-dlp →
        # Playwright headless Chrome. Replaces the previous NEEDS-BROWSER
        # skip path — we now actually extract everything inline.
        try:
            from embed_extractors import extract_embed_stream
        except Exception as e:
            self.log.warning(f"  [{self.NAME}] embed_extractors unavailable: {e}")
            return False

        res = extract_embed_stream(voe_url, log=self.log, allow_browser=True)
        if not res:
            self.log.debug(f"  [{self.NAME}] {video.video_id}: all extractor tiers "
                           f"failed for {voe_url.split('/')[2]} — marking skip")
            # Still mark skip (not fail) so we can retry on next run when
            # the embed host updates.
            video.stream_kind = "needs_browser"
            return False
        video.stream_url = res.stream_url
        video.stream_kind = res.stream_kind
        video.stream_headers = dict(res.headers)
        self.log.debug(f"  [{self.NAME}] {video.video_id}: extracted via {res.source}")
        return True


# ── Fapello.com (OF/IG/Snap archive, deterministic numbered posts) ───────────

class Fapello(SiteScraper):
    """fapello.com — OnlyFans/Instagram/Snapchat archive mirror.

    Why this scraper exists: Coomer's CDN (91.149.227.0/24) went BGP-null-route
    in April 2026, leaving Harvestr with no OF/Fansly source. Fapello is the
    most resilient no-auth alternative:

      - Profile: https://fapello.com/{slug}/            (slug = username, no _)
      - Per-post: https://fapello.com/{slug}/{N}/       (N = 1..total_posts)
      - Image CDN: https://fapello.com/content/{c1}/{c2}/{slug}/1000/{slug}_NNNN.jpg
        where c1,c2 are the first two chars of slug
      - Video CDN: same pattern, .mp4 extension
      - Domain hops: historically .com → .cc → .io → .su; keep .com unless dead.
    """
    NAME = "fapello"
    BASE_URL = "https://fapello.com"
    CATEGORY = "mirror"   # OF/IG archive — grouped with coomer/kemono in UI
    MIN_ENTRIES = 1
    AUTHORITATIVE_USER = True   # URL path is username-gated → no slug filter

    def _slug_variants(self, username: str) -> List[str]:
        """Fapello uses username-without-underscores. blondie_254 → blondie254."""
        out: List[str] = []
        for v in (username, username.replace("_", ""), username.replace("_", "-"),
                  username.lower(), username.lower().replace("_", ""),
                  username.lower().replace("_", "-")):
            if v and v not in out:
                out.append(v)
        return out

    def probe(self, username: str) -> Optional[ProbeHit]:
        for slug in self._slug_variants(username):
            url = f"{self.BASE_URL}/{slug}/"
            try:
                r = self.session.get(url, timeout=15, allow_redirects=True)
            except Exception as e:
                self.log.debug(f"  [{self.NAME}] probe {slug}: {e}")
                continue
            if r.status_code != 200:
                continue
            # Real profile pages reference per-post URLs /{slug}/N/
            posts = set(re.findall(
                rf'href="(?:https?://[^/]*fapello[^/]+)?/{re.escape(slug)}/(\d+)/?"',
                r.text,
            ))
            if not posts:
                continue
            return ProbeHit(
                site=self.NAME, url=url, entry_count=len(posts),
                uploader_id=slug,
            )
        return None

    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        slug = hit.uploader_id or username
        videos: List[VideoRef] = []
        seen: set = set()
        # Walk pagination /page/N/ until we stop finding new posts
        for page in range(1, 50):
            url = f"{self.BASE_URL}/{slug}/" if page == 1 else f"{self.BASE_URL}/{slug}/page/{page}/"
            try:
                r = self.session.get(url, timeout=15)
            except Exception:
                break
            if r.status_code != 200:
                break
            post_ids = sorted(set(re.findall(
                rf'href="(?:https?://[^/]*fapello[^/]+)?/{re.escape(slug)}/(\d+)/?"',
                r.text,
            )), key=int)
            new_on_page = 0
            for pid in post_ids:
                if pid in seen:
                    continue
                seen.add(pid)
                new_on_page += 1
                videos.append(VideoRef(
                    site=self.NAME,
                    video_id=f"{slug}_{pid}",
                    video_url=f"{self.BASE_URL}/{slug}/{pid}/",
                    title=f"{slug}_{pid}",
                    performer=username,
                    uploader_id=slug,
                ))
                if limit and len(videos) >= limit:
                    return videos
            if new_on_page == 0:
                break
            time.sleep(0.4)
        return videos

    def extract_stream(self, video: VideoRef) -> bool:
        """Fetch the post page and extract the direct media URL from
        <source src="..."> / <video src="..."> / <img src="..."> tags.

        Fapello serves video as .mp4 and images as .jpg/.png from their own
        CDN path /content/{c1}/{c2}/{slug}/1000/{slug}_NNNN.{ext}. We only
        return videos — skip images (Harvestr is a video downloader)."""
        try:
            r = self.session.get(video.video_url, timeout=15,
                                 headers={"Referer": f"{self.BASE_URL}/"})
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] post fetch: {e}")
            return False
        if r.status_code == 404:
            video.stream_kind = "private"
            return False
        if r.status_code != 200:
            return False

        # Look for a direct .mp4 URL first (video posts)
        mp4s = re.findall(
            r'(?:src|data-src)=["\'](https?://[^"\']+?\.mp4[^"\']*)["\']',
            r.text, re.IGNORECASE,
        )
        if mp4s:
            video.stream_url = mp4s[0]
            video.stream_kind = "mp4"
            video.stream_headers = {
                "User-Agent": USER_AGENT,
                "Referer": video.video_url,
            }
            return True

        # If the post is image-only, mark as skip (we are a video downloader)
        imgs = re.findall(
            r'<img[^>]+src=["\'](https?://[^"\']+fapello\.[a-z]+/content/[^"\']+)["\']',
            r.text, re.IGNORECASE,
        )
        if imgs:
            # Try to find a matching .mp4 (sometimes the gallery swaps out
            # the image src for a video at play time)
            guess = re.sub(r"\.(jpg|png|webp)($|\?)", r".mp4\2", imgs[0], flags=re.I)
            if guess != imgs[0]:
                try:
                    h = self.session.head(guess, timeout=8, allow_redirects=True)
                    if h.status_code == 200 and "video" in (h.headers.get("Content-Type","").lower()):
                        video.stream_url = guess
                        video.stream_kind = "mp4"
                        video.stream_headers = {
                            "User-Agent": USER_AGENT,
                            "Referer": video.video_url,
                        }
                        return True
                except Exception:
                    pass
            video.stream_kind = "private"   # image-only, treat as skip
            return False
        return False


# ── Leakedzone.com (OF/IG archive, obfuscated m3u8 URLs) ─────────────────────

class Leakedzone(SiteScraper):
    """leakedzone.com — OnlyFans/Snap/IG leak archive with per-creator pages
    and HLS video streams. Works well from networks where Coomer's CDN is
    null-routed, because Leakedzone serves m3u8 directly from the main
    domain (no shard CDN).

    Architecture:
      - Profile:       /{username}          (mixed photos + videos)
      - Video listing: /{username}/video    (48 per page, paginated ?page=N)
      - Per video:     /{username}/video/{video_id}   (mostly identical HTML)
      - Each <a>-card has  data-video="{&quot;source&quot;:[...]}"  (HTML-entity
        encoded JSON). src value is obfuscated:

            base64-encode( <16 bytes of junk> + "https://.../<id>.m3u8?sig=..." )
            → then reverse the whole string

        To decode: reverse → base64 decode → strip junk by finding "http" →
        take until first control char. Stream URLs are time-signed (short TTL),
        so we enumerate + extract in ONE PASS instead of lazy extract_stream.
    """
    NAME = "leakedzone"
    BASE_URL = "https://leakedzone.com"
    CATEGORY = "mirror"
    MIN_ENTRIES = 1
    AUTHORITATIVE_USER = True

    # The video grid has an <a href="/{slug}/video/{id}"> wrapping element,
    # and the data-video (with obfuscated URL JSON) is on a descendant tag.
    # We find each anchor separately, then look in a forward window for the
    # matching data-video. ~3 KB forward is enough (the card template is
    # tight HTML).
    HREF_RE = re.compile(
        r'href="(/[^/"]+/video/([^"]+))"', re.IGNORECASE,
    )
    DATA_VIDEO_RE = re.compile(
        r'data-video="([^"]+)"', re.IGNORECASE,
    )

    def _make_session(self) -> requests.Session:
        s = super()._make_session()
        s.headers["Accept-Language"] = "en-US,en;q=0.9"
        return s

    def probe(self, username: str) -> Optional[ProbeHit]:
        for slug in (username, username.lower(),
                     username.replace("_", "-"), username.replace("-", "_")):
            url = f"{self.BASE_URL}/{slug}/video"
            try:
                r = self.session.get(url, timeout=15)
            except Exception as e:
                self.log.debug(f"  [{self.NAME}] probe {slug}: {e}")
                continue
            if r.status_code != 200:
                continue
            posts = set(re.findall(
                rf'href="(/{re.escape(slug)}/video/[^"]+)"', r.text,
            ))
            if not posts:
                continue
            return ProbeHit(
                site=self.NAME, url=url, entry_count=len(posts),
                uploader_id=slug,
            )
        return None

    @staticmethod
    def _decode_obfuscated_url(encoded: str) -> str:
        """Leakedzone video URL obfuscation:

            enc = base64( <junk> + url ) then reverse

        Reverse → base64-decode → the decoded bytes contain junk + URL.
        Find "http" / "https" in the bytes and slice from there to the
        first control / quote character.
        """
        reversed_enc = encoded[::-1]
        for extra_pad in range(4):
            try:
                raw = _base64.b64decode(reversed_enc + "=" * extra_pad,
                                        validate=False)
            except Exception:
                continue
            for marker in (b"https://", b"http://"):
                idx = raw.find(marker)
                if idx == -1:
                    continue
                tail = raw[idx:]
                end = len(tail)
                for i, c in enumerate(tail):
                    if c < 0x20 or c in (0x22, 0x27, 0x3c, 0x3e, 0x20):
                        end = i; break
                try:
                    return tail[:end].decode("utf-8")
                except UnicodeDecodeError:
                    return tail[:end].decode("utf-8", errors="replace")
        return ""

    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        slug = hit.uploader_id or username
        videos: List[VideoRef] = []
        seen: set = set()
        for page in range(1, 50):
            url = hit.url if page == 1 else f"{hit.url}?page={page}"
            try:
                r = self.session.get(url, timeout=15)
            except Exception:
                break
            if r.status_code != 200:
                break
            text = r.text

            # Collect (href_start_offset, path, vid) for every card link
            href_hits = [(m.start(), m.group(1), m.group(2))
                         for m in self.HREF_RE.finditer(text)
                         if f"/{slug}/video/" in m.group(1)]
            # Collect data-video attrs with their offsets
            dv_hits = [(m.start(), m.group(1)) for m in self.DATA_VIDEO_RE.finditer(text)]

            new_on_page = 0
            for offset, path, vid in href_hits:
                if vid in seen:
                    continue
                # Find the FIRST data-video whose offset is AFTER this href
                # (cards are ordered top-to-bottom in the HTML)
                data_video = None
                for dv_off, dv_val in dv_hits:
                    if dv_off > offset:
                        # Guard: the data-video must be within ~6 KB of the href
                        if dv_off - offset < 6000:
                            data_video = dv_val
                        break
                if not data_video:
                    continue
                seen.add(vid); new_on_page += 1

                raw = data_video.replace("&quot;", '"').replace("&amp;", "&")
                stream_url = ""
                try:
                    obj = json.loads(raw)
                    for src in obj.get("source", []):
                        decoded = self._decode_obfuscated_url(src.get("src", ""))
                        if decoded:
                            stream_url = decoded
                            break
                except Exception as e:
                    self.log.debug(f"  [{self.NAME}] data-video parse {vid}: {e}")

                ref = VideoRef(
                    site=self.NAME,
                    video_id=vid,
                    video_url=f"{self.BASE_URL}{path}",
                    title=f"{slug}_{vid}",
                    performer=username,
                    uploader_id=slug,
                )
                if stream_url:
                    ref.stream_url = stream_url
                    ref.stream_kind = "hls" if ".m3u8" in stream_url else "mp4"
                    ref.stream_headers = {
                        "User-Agent": USER_AGENT,
                        "Referer": ref.video_url,
                    }
                videos.append(ref)
                if limit and len(videos) >= limit:
                    return videos
            if new_on_page == 0:
                break
            time.sleep(0.5)
        return videos

    def extract_stream(self, video: VideoRef) -> bool:
        """The stream URL is already populated during enumerate (single-pass).
        This handles the edge case where a ref was serialized / cached without
        its stream URL — re-fetch the per-video page and decode fresh."""
        if video.stream_url:
            return True
        try:
            r = self.session.get(video.video_url, timeout=15,
                                 headers={"Referer": f"{self.BASE_URL}/"})
        except Exception as e:
            self.log.debug(f"  [{self.NAME}] page fetch: {e}")
            return False
        if r.status_code == 404:
            video.stream_kind = "private"
            return False
        if r.status_code != 200:
            return False
        m = self.DATA_VIDEO_RE.search(r.text)
        if not m:
            return False
        raw = m.group(1).replace("&quot;", '"').replace("&amp;", "&")
        try:
            obj = json.loads(raw)
        except Exception:
            return False
        for src in obj.get("source", []):
            decoded = self._decode_obfuscated_url(src.get("src", ""))
            if decoded:
                video.stream_url = decoded
                video.stream_kind = "hls" if ".m3u8" in decoded else "mp4"
                video.stream_headers = {
                    "User-Agent": USER_AGENT,
                    "Referer": video.video_url,
                }
                return True
        return False


# ── Erome (production-grade album scraper) ───────────────────────────────
# Profile:  https://www.erome.com/{username}            (paginated ?page=N)
# Album:    https://www.erome.com/a/{album_id}          (1+ <source src=*.mp4>)
#
# Enterprise traits:
#   - Retries with exponential backoff on transient failures
#   - Soft-404 detection (Erome serves 200 + "Page not found" body)
#   - Highest-resolution mp4 selection (parses _NNNNp suffix from filenames)
#   - HEAD-validated stream URLs before returning
#   - Cookie-jar-friendly cloudscraper for the periodic CF challenge
#   - Bounded pagination (30 pages max) with fast-empty-page exit
#   - Username-only profile is AUTHORITATIVE — every album returned belongs
#     to that user, so we set AUTHORITATIVE_USER = True (downstream skips
#     the slug-match filter).
#
# Tested against: lilylyric (36 albums), milashake, lilyrush. Title chars
# include emoji — handled via _html.unescape + UTF-8 throughout.
class Erome(SiteScraper):
    NAME = "erome"
    BASE_URL = "https://www.erome.com"
    CATEGORY = "adult"
    USE_CLOUDSCRAPER = True
    MIN_ENTRIES = 1
    PROFILE_PATTERNS = ["{base}/{u}"]
    AUTHORITATIVE_USER = True

    # Erome's own CDN domains for albums — anchor regex to the host so we
    # don't pick up unrelated <a href="/a/xxx"> elsewhere on the page.
    ALBUM_RE = re.compile(
        r'href="(https?://(?:www\.)?erome\.com/a/([A-Za-z0-9]+))"', re.IGNORECASE
    )
    # Multiple source-tag patterns — Erome occasionally A/B-tests markup.
    SOURCE_RES = (
        re.compile(r'<source[^>]*src="([^"]+\.mp4[^"]*)"[^>]*>', re.IGNORECASE),
        re.compile(r'<video[^>]*src="([^"]+\.mp4[^"]*)"', re.IGNORECASE),
        # data-* lazy-load variant
        re.compile(r'data-src="([^"]+\.mp4[^"]*)"', re.IGNORECASE),
    )
    TITLE_RES = (
        re.compile(r'<meta\s+property="og:title"\s+content="([^"]+)"'),
        re.compile(r'<title>([^<|]+?)(?:\s*[\|—-]\s*Erome)?</title>', re.IGNORECASE),
        re.compile(r'<h1[^>]*class="[^"]*title[^"]*"[^>]*>([^<]+)</h1>', re.IGNORECASE),
    )
    # Resolution preference (descending quality)
    _QUALITY_ORDER = (("1080p", 5), ("720p", 4), ("480p", 3), ("360p", 2), ("240p", 1))

    # Pagination cap — performers with hundreds of albums are rare; cut off.
    _MAX_PAGES = 30
    _PAGE_DELAY = 0.4   # gentle rate-limit between page fetches

    def _fetch(self, url: str, *, referer: str = "", retries: int = 2) -> Optional[requests.Response]:
        headers: Dict[str, str] = {}
        if referer:
            headers["Referer"] = referer
        return _retry_request(
            self.session, "GET", url,
            log=self.log, max_retries=retries, timeout=25.0, headers=headers,
        )

    def _is_real_profile(self, html: str) -> bool:
        """Erome returns 200 for missing users (they show a search bar with
        the word echoed back). Reject those without a single album link."""
        if _looks_like_soft_404(html):
            return False
        return bool(self.ALBUM_RE.search(html))

    def probe(self, username: str) -> Optional[ProbeHit]:
        url = f"{self.BASE_URL}/{username}"
        r = self._fetch(url)
        if r is None or r.status_code != 200:
            self.log.debug(f"  [{self.NAME}] probe {username}: "
                          f"{r.status_code if r is not None else 'no-response'}")
            return None
        if not self._is_real_profile(r.text):
            return None
        ids = {aid for _, aid in self.ALBUM_RE.findall(r.text)}
        if not ids:
            return None
        return ProbeHit(site=self.NAME, url=url, entry_count=len(ids))

    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        videos: List[VideoRef] = []
        seen: set = set()
        consecutive_empty = 0
        for page in range(1, self._MAX_PAGES + 1):
            url = hit.url if page == 1 else f"{hit.url}?page={page}"
            r = self._fetch(url, referer=self.BASE_URL + "/")
            if r is None or r.status_code != 200:
                break
            new = 0
            for full_url, aid in self.ALBUM_RE.findall(r.text):
                if aid in seen:
                    continue
                seen.add(aid)
                new += 1
                videos.append(VideoRef(
                    site=self.NAME,
                    video_id=aid,
                    video_url=full_url,
                    performer=username,
                ))
                if limit and len(videos) >= limit:
                    return videos
            if new == 0:
                consecutive_empty += 1
                if consecutive_empty >= 2:
                    # Two empties in a row = end of pagination
                    break
            else:
                consecutive_empty = 0
            time.sleep(self._PAGE_DELAY)
        return videos

    def _pick_best_quality(self, sources: List[str]) -> str:
        """Choose the highest resolution variant.

        Erome filenames embed quality as `_NNNNp.mp4` (1080p, 720p, etc.).
        Fall back to first source if no quality marker is present."""
        if not sources:
            return ""
        ranked = []
        for s in sources:
            q = 0
            for marker, score in self._QUALITY_ORDER:
                if marker in s:
                    q = score
                    break
            ranked.append((q, s))
        ranked.sort(key=lambda t: t[0], reverse=True)
        return ranked[0][1]

    def _extract_title(self, html: str) -> str:
        for pat in self.TITLE_RES:
            m = pat.search(html)
            if m:
                t = _html.unescape(m.group(1)).strip()
                if t and t.lower() not in ("erome", "page not found"):
                    return t
        return ""

    def extract_stream(self, video: VideoRef) -> bool:
        r = self._fetch(video.video_url, referer=self.BASE_URL + "/")
        if r is None or r.status_code != 200:
            return False
        html = r.text
        # Try every source-tag pattern in priority order, dedup, pick best
        seen: set = set()
        sources: List[str] = []
        for rex in self.SOURCE_RES:
            for m in rex.findall(html):
                u = _html.unescape(m).strip()
                if u and u not in seen:
                    seen.add(u)
                    sources.append(u)
        if not sources:
            self.log.debug(f"  [{self.NAME}] no <source> in {video.video_url}")
            return False
        chosen = self._pick_best_quality(sources)
        if not chosen:
            return False
        headers = {"Referer": video.video_url, "User-Agent": USER_AGENT}
        # Validate before committing — Erome occasionally serves expired
        # CDN URLs that 403; better to fail fast and let the next round
        # find a fresh signed URL.
        if not _validate_stream_url(chosen, headers=headers, log=self.log):
            self.log.debug(f"  [{self.NAME}] stream URL failed HEAD: {chosen[:80]}")
            return False
        video.stream_url = chosen
        video.stream_kind = "mp4"
        video.stream_headers = headers
        title = self._extract_title(html)
        if title:
            video.title = title
        elif not video.title:
            video.title = f"erome-{video.video_id}"
        return True


# ── ShowCamRips (production-grade KVS-like aggregator) ───────────────────
# Profile:        https://www.showcamrips.com/model/en/{username}/         (paginated /page/N/)
# Video page:     https://www.showcamrips.com/show-cam-sex-movies/{id}-{slug}.html
# Loading iframe: /loading_video.php?idd={id}&vv={vv}                      (gate page with play button)
# Player:         /play.php?idd={id}&vv={vv}                               (emits <video src="...mp4">)
#
# Enterprise traits:
#   - Cloudflare bypass via cloudscraper (site is CF-fronted)
#   - Three-step extraction with retries + soft-404 detection at each step
#   - Multi-strategy player parsing (<video src>, jwplayer file:, bare mp4)
#   - HEAD-validated mp4 URLs (CDN signed URLs expire — fail fast)
#   - Bounded pagination with consecutive-empty fast exit
#   - Three title-extraction sources (og:title, page <title>, profile-page <a>)
#
# Tested against: _alexa_gold_ (20 videos), alexa_alex_liepa, april_nelson.
class ShowCamRips(SiteScraper):
    NAME = "showcamrips"
    BASE_URL = "https://www.showcamrips.com"
    CATEGORY = "adult"
    USE_CLOUDSCRAPER = True
    MIN_ENTRIES = 1
    PROFILE_PATTERNS = ["{base}/model/en/{u}/"]
    AUTHORITATIVE_USER = True

    # Profile listing — links to canonical video pages.
    VIDEO_LINK_RE = re.compile(
        r'href="(https?://(?:www\.)?showcamrips\.com/show-cam-sex-movies/'
        r'(\d+)-[^"]+\.html)"', re.IGNORECASE,
    )
    # Loading iframe on the video page (carries idd + vv we need for play.php).
    LOADING_IFRAME_RE = re.compile(
        r'<iframe[^>]*src="([^"]*loading_video\.php\?[^"]+)"', re.IGNORECASE,
    )
    # Some sites use &amp; in the iframe URL — handle both.
    LOADING_QS_RE = re.compile(r'idd=(\d+)&(?:amp;)?vv=(\d+)', re.IGNORECASE)
    # Player parsers (priority order)
    PLAYER_PARSERS = (
        re.compile(r'<video[^>]*src="(https?://[^"]+\.mp4[^"]*)"', re.IGNORECASE),
        re.compile(r'<source[^>]*src="(https?://[^"]+\.mp4[^"]*)"', re.IGNORECASE),
        re.compile(r'(?:file|src)\s*[:=]\s*["\'](https?://[^"\']+\.mp4[^"\']*)["\']', re.IGNORECASE),
        re.compile(r'(https?://[^\s"\'<>]+\.mp4)', re.IGNORECASE),
    )
    OGTITLE_RE = re.compile(r'<meta\s+property="og:title"\s+content="([^"]+)"')
    PAGETITLE_RE = re.compile(r'<title>([^<|]+?)(?:\s*[\|—-].*)?</title>', re.IGNORECASE)
    LISTING_TITLE_RE = re.compile(
        r'href="https?://(?:www\.)?showcamrips\.com/show-cam-sex-movies/{id}-[^"]+\.html"[^>]*>'
        r'\s*(?:<[^>]+>\s*)*([^<]+)<', re.IGNORECASE,
    )

    _MAX_PAGES = 30
    _PAGE_DELAY = 0.4

    def _fetch(self, url: str, *, referer: str = "",
                retries: int = 2) -> Optional[requests.Response]:
        headers: Dict[str, str] = {}
        if referer:
            headers["Referer"] = referer
        return _retry_request(
            self.session, "GET", url,
            log=self.log, max_retries=retries, timeout=25.0, headers=headers,
        )

    def probe(self, username: str) -> Optional[ProbeHit]:
        url = f"{self.BASE_URL}/model/en/{username}/"
        r = self._fetch(url)
        if r is None or r.status_code != 200:
            return None
        if _looks_like_soft_404(r.text):
            return None
        ids = {vid for _, vid in self.VIDEO_LINK_RE.findall(r.text)}
        if not ids:
            return None
        return ProbeHit(site=self.NAME, url=url, entry_count=len(ids))

    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        videos: List[VideoRef] = []
        seen: set = set()
        consecutive_empty = 0
        for page in range(1, self._MAX_PAGES + 1):
            url = hit.url if page == 1 else f"{hit.url}page/{page}/"
            r = self._fetch(url)
            if r is None or r.status_code != 200:
                break
            new = 0
            for full_url, vid in self.VIDEO_LINK_RE.findall(r.text):
                if vid in seen:
                    continue
                seen.add(vid)
                new += 1
                videos.append(VideoRef(
                    site=self.NAME,
                    video_id=vid,
                    video_url=full_url,
                    performer=username,
                ))
                if limit and len(videos) >= limit:
                    return videos
            if new == 0:
                consecutive_empty += 1
                if consecutive_empty >= 2:
                    break
            else:
                consecutive_empty = 0
            time.sleep(self._PAGE_DELAY)
        return videos

    def _normalize_url(self, url: str, base: str) -> str:
        """Resolve //, /, or relative URLs against the given base."""
        if not url:
            return url
        if url.startswith("//"):
            return "https:" + url
        if url.startswith("/"):
            return base.rstrip("/") + url
        return url

    def _player_url_for(self, idd: str, vv: str) -> str:
        return f"{self.BASE_URL}/play.php?idd={idd}&vv={vv}"

    def _parse_player_html(self, html: str) -> Optional[str]:
        for parser in self.PLAYER_PARSERS:
            m = parser.search(html)
            if m:
                return _html.unescape(m.group(1))
        return None

    def extract_stream(self, video: VideoRef) -> bool:
        # ─── Step 1: fetch video page → find idd & vv ────────────────────
        r = self._fetch(video.video_url)
        if r is None or r.status_code != 200:
            return False
        if _looks_like_soft_404(r.text):
            self.log.debug(f"  [{self.NAME}] soft-404 on {video.video_url}")
            return False
        m = self.LOADING_IFRAME_RE.search(r.text)
        if not m:
            self.log.debug(f"  [{self.NAME}] no loading iframe in {video.video_url}")
            return False
        loading_url = self._normalize_url(_html.unescape(m.group(1)), self.BASE_URL)
        qm = self.LOADING_QS_RE.search(loading_url)
        if not qm:
            self.log.debug(f"  [{self.NAME}] no idd/vv in iframe URL: {loading_url[:100]}")
            return False
        idd, vv = qm.group(1), qm.group(2)

        # ─── Step 2: fetch play.php → extract mp4 ────────────────────────
        player_url = self._player_url_for(idd, vv)
        rp = self._fetch(player_url, referer=video.video_url)
        if rp is None or rp.status_code != 200:
            self.log.debug(f"  [{self.NAME}] play.php fetch failed for "
                          f"{video.video_id}: status={rp.status_code if rp else None}")
            return False
        mp4_url = self._parse_player_html(rp.text)
        if not mp4_url:
            self.log.debug(f"  [{self.NAME}] no mp4 in play.php for {video.video_id}")
            return False

        # ─── Step 3: validate the mp4 is reachable ───────────────────────
        headers = {"Referer": player_url, "User-Agent": USER_AGENT}
        if not _validate_stream_url(mp4_url, headers=headers, log=self.log):
            self.log.debug(f"  [{self.NAME}] mp4 failed HEAD: {mp4_url[:80]}")
            return False

        video.stream_url = mp4_url
        video.stream_kind = "mp4"
        video.stream_headers = headers

        # ─── Title: og:title → <title> → fallback ────────────────────────
        title = ""
        for pat in (self.OGTITLE_RE, self.PAGETITLE_RE):
            mt = pat.search(r.text)
            if mt:
                t = _html.unescape(mt.group(1)).strip()
                if t and t.lower() != "showcamrips":
                    title = t
                    break
        if title:
            video.title = title
        elif not video.title:
            video.title = f"showcamrips-{video.video_id}"
        return True


# ── WebCamsRips (production-grade aggregator with rotating embeds) ───────
# Profile:    https://webcamsrips.co/actor/{username}/                 (paginated /page/N/)
# Video page: https://webcamsrips.co/live-sex-chat-with-{slug}/        (single iframe)
# Embed:      <iframe src="https://<embed-host>/e/{token}">            (host rotates over time)
#
# Enterprise traits:
#   - Cloudflare bypass via cloudscraper
#   - Three-tier embed extraction:
#       Tier 1: shared embed_extractors.extract_embed_stream
#               (host-specific dood/voe/mixdrop/filemoon + yt-dlp generic)
#       Tier 2: direct HTML scrape of the embed page for mp4/m3u8
#       Tier 3: regex-fall-through on the parent video page (some embeds
#               leak the source URL into a data-* attr on the parent)
#   - Stale-embed detection — embed hosts return HTTP 404 + "404 not found"
#     body for expired tokens; we mark these as transient (skip not fail)
#     so the video isn't permanently retired from the queue
#   - HEAD validation only when the stream URL looks like a static CDN host
#     (m3u8 master playlists often don't accept HEAD; we skip validation
#     for those and let ffmpeg surface real failures)
#   - Ad/analytics iframe filter (exoclick, googletag, doubleclick, etc.)
#   - Lowercased actor slug (server requires it; many users type CamelCase)
#
# Tested against: _evochka_ (4 videos, embeds 2023-era — all expired so
# extraction returns False — ENUMERATION still works perfectly).
class WebCamsRips(SiteScraper):
    NAME = "webcamsrips"
    BASE_URL = "https://webcamsrips.co"
    CATEGORY = "adult"
    USE_CLOUDSCRAPER = True
    MIN_ENTRIES = 1
    PROFILE_PATTERNS = ["{base}/actor/{u}/"]
    AUTHORITATIVE_USER = True

    VIDEO_LINK_RE = re.compile(
        r'href="(https?://webcamsrips\.co/(live-sex-chat-with-[^/"]+)/)"', re.IGNORECASE,
    )
    IFRAME_RE = re.compile(r'<iframe[^>]*src="([^"]+)"', re.IGNORECASE)
    OGTITLE_RE = re.compile(r'<meta\s+property="og:title"\s+content="([^"]+)"')
    PAGETITLE_RE = re.compile(r'<title>([^<|]+?)(?:\s*[\|—-].*)?</title>', re.IGNORECASE)

    # Iframes we know to skip — ads/analytics aren't the player.
    _AD_HOST_FRAGMENTS = (
        "ads.exoclick", "googletag", "doubleclick", "googlesyndication",
        "google-analytics", "googletagmanager", "amazon-adsystem",
        "trafficjunky", "rtmark", "exosrv", "popcash", "adsterra",
        "mgid.com", "exo.tag", "yandex.metrika", "fastclick",
    )

    # Embed-host fragments that indicate "dead/expired" — distinct from
    # "host changed and we don't recognize it" so we know to skip vs fail.
    _STALE_EMBED_PATTERNS = (
        "404 not found",
        "video not found",
        "video has been deleted",
        "this video has been removed",
    )

    _MAX_PAGES = 30
    _PAGE_DELAY = 0.4

    def _fetch(self, url: str, *, referer: str = "",
                retries: int = 2) -> Optional[requests.Response]:
        headers: Dict[str, str] = {}
        if referer:
            headers["Referer"] = referer
        return _retry_request(
            self.session, "GET", url,
            log=self.log, max_retries=retries, timeout=25.0, headers=headers,
        )

    def probe(self, username: str) -> Optional[ProbeHit]:
        # Server requires lowercase actor slug; many users are CamelCase.
        slug = username.lower()
        url = f"{self.BASE_URL}/actor/{slug}/"
        r = self._fetch(url)
        if r is None or r.status_code != 200:
            return None
        if _looks_like_soft_404(r.text):
            return None
        ids = {vslug for _, vslug in self.VIDEO_LINK_RE.findall(r.text)}
        if not ids:
            return None
        return ProbeHit(site=self.NAME, url=url, entry_count=len(ids))

    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        videos: List[VideoRef] = []
        seen: set = set()
        consecutive_empty = 0
        for page in range(1, self._MAX_PAGES + 1):
            url = hit.url if page == 1 else f"{hit.url}page/{page}/"
            r = self._fetch(url)
            if r is None or r.status_code != 200:
                break
            new = 0
            for full_url, slug in self.VIDEO_LINK_RE.findall(r.text):
                if slug in seen:
                    continue
                seen.add(slug)
                new += 1
                videos.append(VideoRef(
                    site=self.NAME,
                    video_id=slug,
                    video_url=full_url,
                    performer=username,
                ))
                if limit and len(videos) >= limit:
                    return videos
            if new == 0:
                consecutive_empty += 1
                if consecutive_empty >= 2:
                    break
            else:
                consecutive_empty = 0
            time.sleep(self._PAGE_DELAY)
        return videos

    def _normalize_iframe(self, src: str) -> str:
        src = _html.unescape(src).strip()
        if src.startswith("//"):
            src = "https:" + src
        elif src.startswith("/"):
            src = self.BASE_URL.rstrip("/") + src
        return src

    def _is_ad_iframe(self, src: str) -> bool:
        s = src.lower()
        return any(frag in s for frag in self._AD_HOST_FRAGMENTS)

    def _is_stale_embed_response(self, text: str) -> bool:
        """Embed hosts often return 200 with a 'video not found' page.
        Detect those so we can skip them as transient (try later) rather
        than fail-and-retire the video."""
        if not text:
            return False
        head = text[:2000].lower()
        return any(p in head for p in self._STALE_EMBED_PATTERNS)

    def _pick_player_iframe(self, html: str) -> Optional[str]:
        for raw in self.IFRAME_RE.findall(html):
            src = self._normalize_iframe(raw)
            if not src or self._is_ad_iframe(src):
                continue
            return src
        return None

    def _validate_or_pass(self, url: str, headers: Dict[str, str]) -> bool:
        """Validate static CDN URLs; let m3u8 master playlists pass since
        many origins reject HEAD on them. ffmpeg surfaces real errors."""
        if ".m3u8" in url.lower():
            return True
        return _validate_stream_url(url, headers=headers, log=self.log)

    def extract_stream(self, video: VideoRef) -> bool:
        # ─── Step 1: fetch video page → find player iframe ────────────────
        r = self._fetch(video.video_url)
        if r is None or r.status_code != 200:
            return False
        if _looks_like_soft_404(r.text):
            self.log.debug(f"  [{self.NAME}] soft-404 on {video.video_url}")
            return False
        iframe_url = self._pick_player_iframe(r.text)
        if not iframe_url:
            self.log.debug(f"  [{self.NAME}] no player iframe in {video.video_url}")
            return False

        # ─── Tier 1: shared multi-host embed extractor ────────────────────
        try:
            from embed_extractors import extract_embed_stream  # type: ignore
        except Exception:
            extract_embed_stream = None  # type: ignore

        if extract_embed_stream is not None:
            try:
                res = extract_embed_stream(iframe_url, self.log, allow_browser=False)
            except Exception as e:
                self.log.debug(f"  [{self.NAME}] tier1 extract: {type(e).__name__}: {e}")
                res = None
            if res and getattr(res, "stream_url", ""):
                stream_url = res.stream_url
                stream_kind = (getattr(res, "kind", "") or
                               ("hls" if ".m3u8" in stream_url else "mp4"))
                headers = dict(getattr(res, "headers", {}) or {})
                headers.setdefault("Referer", iframe_url)
                headers.setdefault("User-Agent", USER_AGENT)
                if self._validate_or_pass(stream_url, headers):
                    video.stream_url = stream_url
                    video.stream_kind = stream_kind
                    video.stream_headers = headers
                    self._set_title(video, r.text)
                    return True

        # ─── Tier 2: scrape the embed page directly for raw stream URL ────
        re_ifr = self._fetch(iframe_url, referer=video.video_url)
        if re_ifr is not None and re_ifr.status_code == 200:
            if self._is_stale_embed_response(re_ifr.text):
                self.log.debug(f"  [{self.NAME}] stale embed: {iframe_url[:80]}")
                return False
            for pat in (
                r'(https?://[^\s"\'<>]+\.m3u8[^\s"\'<>]*)',
                r'(?:file|src)\s*[:=]\s*["\'](https?://[^"\']+\.mp4[^"\']*)["\']',
                r'(https?://[^\s"\'<>]+\.mp4)',
            ):
                m = re.search(pat, re_ifr.text, re.IGNORECASE)
                if m:
                    stream_url = _html.unescape(m.group(1))
                    headers = {"Referer": iframe_url, "User-Agent": USER_AGENT}
                    if self._validate_or_pass(stream_url, headers):
                        video.stream_url = stream_url
                        video.stream_kind = "hls" if ".m3u8" in stream_url else "mp4"
                        video.stream_headers = headers
                        self._set_title(video, r.text)
                        return True
        elif re_ifr is not None and re_ifr.status_code == 404:
            self.log.debug(f"  [{self.NAME}] embed 404: {iframe_url[:80]}")
            return False

        # ─── Tier 3: parent page leaked source URL (rare but happens) ─────
        for pat in (
            r'(?:data-(?:src|video|file))\s*=\s*["\'](https?://[^"\']+\.(?:m3u8|mp4)[^"\']*)["\']',
            r'(https?://[^\s"\'<>]+\.m3u8)',
        ):
            m = re.search(pat, r.text, re.IGNORECASE)
            if m:
                stream_url = _html.unescape(m.group(1))
                headers = {"Referer": video.video_url, "User-Agent": USER_AGENT}
                if self._validate_or_pass(stream_url, headers):
                    video.stream_url = stream_url
                    video.stream_kind = "hls" if ".m3u8" in stream_url else "mp4"
                    video.stream_headers = headers
                    self._set_title(video, r.text)
                    return True

        return False

    def _set_title(self, video: VideoRef, html: str) -> None:
        for pat in (self.OGTITLE_RE, self.PAGETITLE_RE):
            m = pat.search(html)
            if m:
                t = _html.unescape(m.group(1)).strip()
                if t and t.lower() != "webcamsrips":
                    video.title = t
                    return
        if not video.title:
            video.title = f"webcamsrips-{video.video_id}"


# ── DirectSourceTagScraper — base for sites with <source src=*.mp4> ──────
# Several mainstream tube sites (pornhat.com, ok.xxx, and similar) emit
# the player markup as plain HTML5 <video><source src="..."></video> with
# multiple quality variants. No KVS flashvars, no JS player init — the
# stream URLs are right there in the page. Much simpler than KVS.
#
# Subclasses just configure PROFILE_PATTERNS, VIDEO_LINK_RE, and (if needed)
# the host-specific quality-suffix extraction. extract_stream picks the
# highest-quality variant and HEAD-validates it.
class DirectSourceTagScraper(SiteScraper):
    """Scraper for tube sites that expose mp4 URLs in plain <source> tags."""
    CATEGORY = "adult"
    USE_CLOUDSCRAPER = True
    MIN_ENTRIES = 1
    AUTHORITATIVE_USER = True   # /models/X is the user's own page

    # Subclass overrides
    PROFILE_PATTERNS: List[str] = []
    VIDEO_LINK_RE = re.compile(r'href="(/video/([a-z0-9-]+)/)"')
    SOURCE_RE = re.compile(r'<source[^>]*src="([^"]+\.mp4[^"]*)"', re.IGNORECASE)
    OGTITLE_RE = re.compile(r'<meta\s+property="og:title"\s+content="([^"]+)"')
    PAGETITLE_RE = re.compile(r'<title>([^<|]+?)(?:\s*[\|—-].*)?</title>', re.IGNORECASE)

    # Quality preference order — higher score = preferred
    _QUALITY_ORDER = (
        ("2160p", 6), ("1440p", 5), ("1080p", 4), ("720p", 3),
        ("480p", 2), ("360p", 1), ("240p", 0),
    )

    _MAX_PAGES = 30
    _PAGE_DELAY = 0.4

    def _fetch(self, url: str, *, referer: str = "",
                retries: int = 2) -> Optional[requests.Response]:
        headers: Dict[str, str] = {}
        if referer:
            headers["Referer"] = referer
        return _retry_request(
            self.session, "GET", url,
            log=self.log, max_retries=retries, timeout=25.0, headers=headers,
        )

    def _profile_url(self, username: str) -> str:
        for pat in self.PROFILE_PATTERNS:
            return pat.format(base=self.BASE_URL.rstrip("/"), u=username)
        return ""

    def probe(self, username: str) -> Optional[ProbeHit]:
        for pat in self.PROFILE_PATTERNS:
            url = pat.format(base=self.BASE_URL.rstrip("/"), u=username)
            r = self._fetch(url)
            if r is None or r.status_code != 200:
                continue
            if _looks_like_soft_404(r.text):
                continue
            ids = {vid for _, vid in self.VIDEO_LINK_RE.findall(r.text)}
            if not ids:
                continue
            return ProbeHit(site=self.NAME, url=url, entry_count=len(ids))
        return None

    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        videos: List[VideoRef] = []
        seen: set = set()
        consecutive_empty = 0
        for page in range(1, self._MAX_PAGES + 1):
            url = hit.url if page == 1 else self._listing_url(hit.url, page)
            r = self._fetch(url)
            if r is None or r.status_code != 200:
                break
            new = 0
            for path, vid in self.VIDEO_LINK_RE.findall(r.text):
                if vid in seen:
                    continue
                seen.add(vid)
                new += 1
                full_url = path if path.startswith("http") else self.BASE_URL.rstrip("/") + path
                videos.append(VideoRef(
                    site=self.NAME,
                    video_id=vid,
                    video_url=full_url,
                    performer=username,
                ))
                if limit and len(videos) >= limit:
                    return videos
            if new == 0:
                consecutive_empty += 1
                if consecutive_empty >= 2:
                    break
            else:
                consecutive_empty = 0
            time.sleep(self._PAGE_DELAY)
        return videos

    def _listing_url(self, base_profile_url: str, page: int) -> str:
        sep = "&" if "?" in base_profile_url else "?"
        return f"{base_profile_url.rstrip('/')}/{sep}page={page}"

    def _quality_score(self, url: str) -> int:
        for marker, score in self._QUALITY_ORDER:
            if marker in url:
                return score
        # No quality marker = likely the canonical/full-quality stream
        return 100  # higher than any explicit quality

    def _pick_best_source(self, sources: List[str]) -> str:
        """Return the highest-quality mp4 URL. PornHat/ok.xxx publish
        multiple variants (360p/720p/no-suffix). Prefer no-suffix
        (canonical), then 1080p > 720p > 480p > 360p."""
        if not sources:
            return ""
        ranked = sorted(set(sources), key=self._quality_score, reverse=True)
        return ranked[0]

    def _extract_title(self, html: str) -> str:
        for pat in (self.OGTITLE_RE, self.PAGETITLE_RE):
            m = pat.search(html)
            if m:
                t = _html.unescape(m.group(1)).strip()
                if t and len(t) > 2:
                    return t
        return ""

    def extract_stream(self, video: VideoRef) -> bool:
        r = self._fetch(video.video_url)
        if r is None or r.status_code != 200:
            return False
        if _looks_like_soft_404(r.text):
            return False
        sources = self.SOURCE_RE.findall(r.text)
        if not sources:
            self.log.debug(f"  [{self.NAME}] no <source> tags in {video.video_url}")
            return False
        chosen = self._pick_best_source([_html.unescape(s) for s in sources])
        if not chosen:
            return False
        headers = {"Referer": video.video_url, "User-Agent": USER_AGENT}
        if not _validate_stream_url(chosen, headers=headers, log=self.log):
            self.log.debug(f"  [{self.NAME}] mp4 failed HEAD: {chosen[:80]}")
            return False
        video.stream_url = chosen
        video.stream_kind = "mp4"
        video.stream_headers = headers
        title = self._extract_title(r.text)
        if title:
            video.title = title
        elif not video.title:
            video.title = f"{self.NAME}-{video.video_id}"
        return True


# ── PornHat (direct-source mainstream tube) ──────────────────────────────
# Profile:    https://pornhat.com/models/{u}/      (paginated ?page=N)
# Video page: /video/{slug}/                       (slug is canonical id)
# Stream:     <source src="https://www.pornhat.com/get_file/13/...mp4">
#             plus 3-4 quality variants per page (360p / 720p / no-suffix).
#
# Tested mia-malkova → 60 videos page 1; <source> URLs validated 200/206.
class PornHat(DirectSourceTagScraper):
    NAME = "pornhat"
    BASE_URL = "https://pornhat.com"
    PROFILE_PATTERNS = ["{base}/models/{u}/", "{base}/channels/{u}/"]
    VIDEO_LINK_RE = re.compile(
        r'href="((?:https?://(?:www\.)?pornhat\.com)?/video/([a-z0-9-]+)/)"',
        re.IGNORECASE,
    )
    SOURCE_RE = re.compile(
        r'<source[^>]*src="(https?://(?:www\.)?pornhat\.com/get_file/[^"]+\.mp4[^"]*)"',
        re.IGNORECASE,
    )


# ── OK.XXX (direct-source mainstream tube) ───────────────────────────────
# Sister site to PornHat — same engine, different URL pattern (numeric id).
# Profile:    https://ok.xxx/models/{u}/
# Video page: /video/{numeric}/
# Stream:     <source src="https://ok.xxx/get_file/13/...mp4">
class OkXxx(DirectSourceTagScraper):
    NAME = "okxxx"
    BASE_URL = "https://ok.xxx"
    PROFILE_PATTERNS = ["{base}/models/{u}/", "{base}/channels/{u}/"]
    VIDEO_LINK_RE = re.compile(
        r'href="((?:https?://(?:www\.)?ok\.xxx)?/video/(\d+)/)"',
        re.IGNORECASE,
    )
    SOURCE_RE = re.compile(
        r'<source[^>]*src="(https?://(?:www\.)?ok\.xxx/get_file/[^"]+\.mp4[^"]*)"',
        re.IGNORECASE,
    )


# ── PornDoe (direct-mp4, no KVS) ─────────────────────────────────────────
# Profile:    https://www.porndoe.com/pornstars-profile/{name}        (paginated /page/N)
# Video page: https://www.porndoe.com/watch/{hash}                    (e.g. pd0c0i1i1v9o)
# Stream:     mp4 URLs are inline on the video page at p.cdnc.porndoe.com.
#
# Enterprise traits:
#   - Retries with exponential backoff (transient 5xx + connection errors)
#   - Soft-404 detection (PornDoe shows a search-suggestion page on miss)
#   - Multi-pattern source extraction (mp4 host varies: p.cdnc.porndoe.com,
#     and occasionally an embedded HLS .m3u8 for newer uploads)
#   - HEAD-validated stream URLs before commit
#   - Multi-strategy title extraction (og:title, page title, h1)
#
# Tested against mia-malkova: 24 unique /watch/ links from page 1.
class PornDoe(SiteScraper):
    NAME = "porndoe"
    BASE_URL = "https://www.porndoe.com"
    CATEGORY = "adult"
    USE_CLOUDSCRAPER = True
    MIN_ENTRIES = 1
    PROFILE_PATTERNS = ["{base}/pornstars-profile/{u}"]
    AUTHORITATIVE_USER = True

    # Hrefs are relative on listing pages; match both forms
    VIDEO_LINK_RE = re.compile(
        r'href="((?:https?://(?:www\.)?porndoe\.com)?/watch/([a-z0-9]+))"', re.IGNORECASE,
    )
    # Stream URL strategies, in priority order
    STREAM_RES = (
        re.compile(r'<source[^>]*src="(https?://[^"]+\.(?:mp4|m3u8)[^"]*)"', re.IGNORECASE),
        re.compile(r'(?:file|src)\s*[:=]\s*["\'](https?://[^"\']+\.(?:m3u8|mp4)[^"\']*)["\']', re.IGNORECASE),
        re.compile(r'(https?://p\.cdnc\.porndoe\.com/[^\s"\'<>]+\.mp4)', re.IGNORECASE),
        re.compile(r'(https?://[^\s"\'<>]+\.m3u8[^\s"\'<>]*)', re.IGNORECASE),
        re.compile(r'(https?://[^\s"\'<>]+\.mp4)', re.IGNORECASE),
    )
    OGTITLE_RE = re.compile(r'<meta\s+property="og:title"\s+content="([^"]+)"')
    PAGETITLE_RE = re.compile(r'<title>([^<|]+?)(?:\s*[\|—-].*)?</title>', re.IGNORECASE)
    H1_RE = re.compile(r'<h1[^>]*>([^<]+)</h1>', re.IGNORECASE)

    _MAX_PAGES = 30
    _PAGE_DELAY = 0.4

    def _fetch(self, url: str, *, referer: str = "",
                retries: int = 2) -> Optional[requests.Response]:
        headers: Dict[str, str] = {}
        if referer:
            headers["Referer"] = referer
        return _retry_request(
            self.session, "GET", url,
            log=self.log, max_retries=retries, timeout=25.0, headers=headers,
        )

    def probe(self, username: str) -> Optional[ProbeHit]:
        url = f"{self.BASE_URL}/pornstars-profile/{username}"
        r = self._fetch(url)
        if r is None or r.status_code != 200:
            return None
        if _looks_like_soft_404(r.text):
            return None
        ids = {vid for _, vid in self.VIDEO_LINK_RE.findall(r.text)}
        if not ids:
            return None
        return ProbeHit(site=self.NAME, url=url, entry_count=len(ids))

    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        videos: List[VideoRef] = []
        seen: set = set()
        consecutive_empty = 0
        for page in range(1, self._MAX_PAGES + 1):
            url = hit.url if page == 1 else f"{hit.url}/page/{page}"
            r = self._fetch(url)
            if r is None or r.status_code != 200:
                break
            new = 0
            for path, vid in self.VIDEO_LINK_RE.findall(r.text):
                if vid in seen:
                    continue
                seen.add(vid)
                new += 1
                # Hrefs are relative on listing pages — normalize to absolute
                full_url = path if path.startswith("http") else self.BASE_URL.rstrip("/") + path
                videos.append(VideoRef(
                    site=self.NAME,
                    video_id=vid,
                    video_url=full_url,
                    performer=username,
                ))
                if limit and len(videos) >= limit:
                    return videos
            if new == 0:
                consecutive_empty += 1
                if consecutive_empty >= 2:
                    break
            else:
                consecutive_empty = 0
            time.sleep(self._PAGE_DELAY)
        return videos

    def _extract_stream_url(self, html: str) -> Optional[Tuple[str, str]]:
        """Return (stream_url, kind) on success; None on miss."""
        seen: set = set()
        for rex in self.STREAM_RES:
            for m in rex.findall(html):
                u = _html.unescape(m).strip()
                if u and u not in seen:
                    seen.add(u)
                    kind = "hls" if ".m3u8" in u else "mp4"
                    return u, kind
        return None

    def _extract_title(self, html: str) -> str:
        for pat in (self.OGTITLE_RE, self.PAGETITLE_RE, self.H1_RE):
            m = pat.search(html)
            if m:
                t = _html.unescape(m.group(1)).strip()
                if t and t.lower() not in ("porndoe", "porndoe.com"):
                    return t
        return ""

    def extract_stream(self, video: VideoRef) -> bool:
        r = self._fetch(video.video_url, referer=self.BASE_URL + "/")
        if r is None or r.status_code != 200:
            return False
        if _looks_like_soft_404(r.text):
            self.log.debug(f"  [{self.NAME}] soft-404 on {video.video_url}")
            return False
        result = self._extract_stream_url(r.text)
        if not result:
            self.log.debug(f"  [{self.NAME}] no stream URL in {video.video_url}")
            return False
        stream_url, kind = result
        headers = {"Referer": video.video_url, "User-Agent": USER_AGENT}
        # m3u8 master playlists often reject HEAD; only validate static mp4.
        if kind == "mp4" and not _validate_stream_url(stream_url, headers=headers, log=self.log):
            self.log.debug(f"  [{self.NAME}] mp4 failed HEAD: {stream_url[:80]}")
            return False
        video.stream_url = stream_url
        video.stream_kind = kind
        video.stream_headers = headers
        title = self._extract_title(r.text)
        if title:
            video.title = title
        elif not video.title:
            video.title = f"porndoe-{video.video_id}"
        return True


# ── HQPorner (third-party iframe embed: mydaddy.cc & friends) ────────────
# Profile:    https://hqporner.com/actress/{name}                 (paginated /page/N)
# Video page: https://hqporner.com/hdporn/{id}-{slug}.html        (single iframe)
# Embed:      <iframe src="//mydaddy.cc/video/{id}/">             (host rotates)
#
# Enterprise traits:
#   - Three-tier embed extraction:
#       Tier 1: shared embed_extractors.extract_embed_stream (handles
#               many DoodStream-derivative hosts — mydaddy.cc, etc.)
#       Tier 2: direct HTML scrape of the embed iframe page for raw
#               mp4/m3u8 URLs (works for simple hosts)
#       Tier 3: parent-page leak detection (some embeds expose source
#               URLs in parent's data-* attrs)
#   - Retries with backoff
#   - Soft-404 detection
#   - Multi-strategy title extraction
#
# Tested against mia-malkova: 50 unique /hdporn/ links from page 1.
class HQPorner(SiteScraper):
    NAME = "hqporner"
    BASE_URL = "https://hqporner.com"
    CATEGORY = "adult"
    USE_CLOUDSCRAPER = True
    MIN_ENTRIES = 1
    PROFILE_PATTERNS = ["{base}/actress/{u}"]
    AUTHORITATIVE_USER = True

    VIDEO_LINK_RE = re.compile(
        r'href="(/hdporn/(\d+)-[^"]+\.html)"', re.IGNORECASE,
    )
    IFRAME_RE = re.compile(r'<iframe[^>]*src="([^"]+)"', re.IGNORECASE)
    OGTITLE_RE = re.compile(r'<meta\s+property="og:title"\s+content="([^"]+)"')
    PAGETITLE_RE = re.compile(r'<title>([^<|]+?)(?:\s*[\|—-].*)?</title>', re.IGNORECASE)

    # Iframes we know to skip (ad/analytics)
    _AD_HOST_FRAGMENTS = (
        "ads.exoclick", "googletag", "doubleclick", "googlesyndication",
        "google-analytics", "googletagmanager", "amazon-adsystem",
        "trafficjunky", "rtmark", "exosrv", "popcash", "adsterra",
        "mgid.com", "exo.tag",
    )

    _MAX_PAGES = 30
    _PAGE_DELAY = 0.4

    def _fetch(self, url: str, *, referer: str = "",
                retries: int = 2) -> Optional[requests.Response]:
        headers: Dict[str, str] = {}
        if referer:
            headers["Referer"] = referer
        return _retry_request(
            self.session, "GET", url,
            log=self.log, max_retries=retries, timeout=25.0, headers=headers,
        )

    def probe(self, username: str) -> Optional[ProbeHit]:
        # HQPorner uses dashes in actress names; normalize "Mia Malkova" → "mia-malkova"
        slug = username.lower().replace("_", "-").replace(" ", "-")
        url = f"{self.BASE_URL}/actress/{slug}"
        r = self._fetch(url)
        if r is None or r.status_code != 200:
            return None
        if _looks_like_soft_404(r.text):
            return None
        # HQPorner has a NASTY soft-404: invalid actress names render a generic
        # listing of UNRELATED videos with the typed name reflected in title
        # ("Zzz Not Real Actress Xyz Porn HD Videos for Free" — same shape as
        # a real actress page). The video slugs for an invalid name are random
        # and don't contain the queried name; for a real actress, many slugs
        # embed the actress name (e.g. "...Mia_Malkova...").
        # Use that as the discriminator.
        matches = self.VIDEO_LINK_RE.findall(r.text)
        ids = {vid for _, vid in matches}
        if not ids:
            return None
        # Tokenize: split the username on '-'/'_'/' ' and check at least ONE
        # video href contains any meaningful token (≥4 chars, to avoid stop
        # words). Real actresses have multiple matches; fake names hit zero.
        u_tokens = [t for t in re.split(r'[-_\s]+', username.lower()) if len(t) >= 4]
        if u_tokens:
            confirmations = 0
            for path, _ in matches:
                pl = path.lower()
                if any(tok in pl for tok in u_tokens):
                    confirmations += 1
                    if confirmations >= 2:
                        break
            if confirmations < 2:
                self.log.debug(
                    f"  [{self.NAME}] soft-404 heuristic: 0 video slugs "
                    f"contain any of {u_tokens} — probably not a real actress"
                )
                return None
        return ProbeHit(site=self.NAME, url=url, entry_count=len(ids))

    def enumerate(self, hit: ProbeHit, username: str, limit: int) -> List[VideoRef]:
        videos: List[VideoRef] = []
        seen: set = set()
        consecutive_empty = 0
        for page in range(1, self._MAX_PAGES + 1):
            # HQPorner uses ?p=N for pagination
            url = hit.url if page == 1 else f"{hit.url}?p={page}"
            r = self._fetch(url)
            if r is None or r.status_code != 200:
                break
            new = 0
            for path, vid in self.VIDEO_LINK_RE.findall(r.text):
                if vid in seen:
                    continue
                seen.add(vid)
                new += 1
                full_url = path if path.startswith("http") else self.BASE_URL + path
                videos.append(VideoRef(
                    site=self.NAME,
                    video_id=vid,
                    video_url=full_url,
                    performer=username,
                ))
                if limit and len(videos) >= limit:
                    return videos
            if new == 0:
                consecutive_empty += 1
                if consecutive_empty >= 2:
                    break
            else:
                consecutive_empty = 0
            time.sleep(self._PAGE_DELAY)
        return videos

    def _normalize_iframe(self, src: str) -> str:
        src = _html.unescape(src).strip()
        if src.startswith("//"):
            src = "https:" + src
        elif src.startswith("/"):
            src = self.BASE_URL.rstrip("/") + src
        return src

    def _is_ad_iframe(self, src: str) -> bool:
        s = src.lower()
        return any(frag in s for frag in self._AD_HOST_FRAGMENTS)

    def _pick_player_iframe(self, html: str) -> Optional[str]:
        for raw in self.IFRAME_RE.findall(html):
            src = self._normalize_iframe(raw)
            if not src or self._is_ad_iframe(src):
                continue
            return src
        return None

    def _validate_or_pass(self, url: str, headers: Dict[str, str]) -> bool:
        # HLS master playlists often reject HEAD — let ffmpeg surface real failures.
        if ".m3u8" in url.lower():
            return True
        return _validate_stream_url(url, headers=headers, log=self.log)

    def _set_title(self, video: VideoRef, html: str) -> None:
        for pat in (self.OGTITLE_RE, self.PAGETITLE_RE):
            m = pat.search(html)
            if m:
                t = _html.unescape(m.group(1)).strip()
                if t and t.lower() not in ("hqporner", "hqporner.com"):
                    video.title = t
                    return
        if not video.title:
            video.title = f"hqporner-{video.video_id}"

    def extract_stream(self, video: VideoRef) -> bool:
        r = self._fetch(video.video_url)
        if r is None or r.status_code != 200:
            return False
        if _looks_like_soft_404(r.text):
            return False
        iframe_url = self._pick_player_iframe(r.text)
        if not iframe_url:
            self.log.debug(f"  [{self.NAME}] no player iframe in {video.video_url}")
            return False

        # Tier 1: shared embed extractor — runs host-specific (dood/voe/
        # mixdrop/filemoon) → yt-dlp generic → Playwright headless. The
        # mydaddy.cc embed (and most HQPorner third-party hosts) is JS-
        # rendered with only ~180 bytes of static HTML, so allow_browser=True
        # is REQUIRED here — Playwright executes the JS and intercepts the
        # final stream URL from the player's network requests.
        try:
            from embed_extractors import extract_embed_stream  # type: ignore
        except Exception:
            extract_embed_stream = None  # type: ignore

        if extract_embed_stream is not None:
            try:
                res = extract_embed_stream(iframe_url, self.log, allow_browser=True)
            except Exception as e:
                self.log.debug(f"  [{self.NAME}] tier1: {type(e).__name__}: {e}")
                res = None
            if res and getattr(res, "stream_url", ""):
                stream_url = res.stream_url
                stream_kind = (getattr(res, "kind", "") or
                               ("hls" if ".m3u8" in stream_url else "mp4"))
                headers = dict(getattr(res, "headers", {}) or {})
                headers.setdefault("Referer", iframe_url)
                headers.setdefault("User-Agent", USER_AGENT)
                if self._validate_or_pass(stream_url, headers):
                    video.stream_url = stream_url
                    video.stream_kind = stream_kind
                    video.stream_headers = headers
                    self._set_title(video, r.text)
                    return True

        # Tier 2: direct embed-page scrape with hotlink Referer.
        # Many HQPorner embed hosts (mydaddy.cc, similar) return only ~180
        # bytes WITHOUT a Referer header (anti-hotlink), but full markup
        # WITH the parent page Referer. The full markup contains <source>
        # tags pointing at protocol-relative CDN URLs like
        # //s86.bigcdn.cc/pubs/<hash>/{360,720,1080}.mp4 — multiple quality
        # variants. Pick the highest quality.
        re_ifr = self._fetch(iframe_url, referer=video.video_url)
        if re_ifr is not None and re_ifr.status_code == 200 and len(re_ifr.text) > 1000:
            # Collect all mp4/m3u8 URLs, accepting both absolute and
            # protocol-relative (// prefix) forms.
            all_streams: List[str] = []
            for pat in (
                # JWPlayer-style file: "..." config
                r'(?:file|src)\s*[:=]\s*["\']((?:https?:)?//[^"\']+\.(?:m3u8|mp4)[^"\']*)["\']',
                # <source src="..."> tag
                r'<source[^>]*src="((?:https?:)?//[^"]+\.(?:m3u8|mp4)[^"]*)"',
                # Plain URL anywhere — fall-through
                r'((?:https?:)?//[^\s"\'<>]+\.(?:m3u8|mp4))',
            ):
                for m in re.findall(pat, re_ifr.text, re.IGNORECASE):
                    u = _html.unescape(m).strip()
                    # Normalize protocol-relative URLs
                    if u.startswith("//"):
                        u = "https:" + u
                    if u and u not in all_streams:
                        all_streams.append(u)
            # Quality preference (descending): no-suffix > 1080p > 720p > 480p > 360p > 240p
            def _quality_score(u: str) -> int:
                ul = u.lower()
                # Look for explicit quality markers in either /1080.mp4 or _1080p.mp4 forms
                for marker, score in (
                    ("2160", 6), ("1440", 5), ("1080", 4), ("720", 3),
                    ("480", 2), ("360", 1), ("240", 0),
                ):
                    if marker in ul:
                        return score
                return 100  # canonical (no quality suffix) — usually highest
            all_streams.sort(key=_quality_score, reverse=True)
            for stream_url in all_streams:
                headers = {"Referer": iframe_url, "User-Agent": USER_AGENT}
                if self._validate_or_pass(stream_url, headers):
                    video.stream_url = stream_url
                    video.stream_kind = "hls" if ".m3u8" in stream_url else "mp4"
                    video.stream_headers = headers
                    self._set_title(video, r.text)
                    return True

        # Tier 3: parent-page leak (rare)
        for pat in (
            r'(?:data-(?:src|video|file))\s*=\s*["\'](https?://[^"\']+\.(?:m3u8|mp4)[^"\']*)["\']',
            r'(https?://[^\s"\'<>]+\.m3u8)',
        ):
            m = re.search(pat, r.text, re.IGNORECASE)
            if m:
                stream_url = _html.unescape(m.group(1))
                headers = {"Referer": video.video_url, "User-Agent": USER_AGENT}
                if self._validate_or_pass(stream_url, headers):
                    video.stream_url = stream_url
                    video.stream_kind = "hls" if ".m3u8" in stream_url else "mp4"
                    video.stream_headers = headers
                    self._set_title(video, r.text)
                    return True

        return False


# ── camshowarchives.com ───────────────────────────────────────────────────

@dataclass
class CamShowArchivesRef(VideoRef):
    """VideoRef plus the per-recording fields camshowarchives exposes.
    `download_hash` is the site's own /download/<hash> pointer; the resolved
    file-host URL is never stored."""
    source: str = "camshowarchives"
    username: str = ""
    postid: int = 0
    page_url: str = ""
    download_hash: str = ""
    host: str = ""
    resolution: str = ""
    published_at: Optional[datetime] = None
    host_filename: str = ""

    def deferred_payload(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "username": self.username,
            "postid": self.postid,
            "page_url": self.page_url,
            "download_hash": self.download_hash,
            "host": self.host,
            "duration": self.duration,
            "resolution": self.resolution,
            "published_at": self.published_at.isoformat() if self.published_at else "",
            "host_filename": self.host_filename,
        }


class CamShowArchives(SiteScraper):
    """camshowarchives.com — server-rendered model timelines, 20 cards a page,
    newest first. Each recording sits on a free-tier third-party file host
    (fileboom / tezfiles / upstore), reached through the site's own
    /download/<hash> redirect. Free tier means slow, throttled, one
    connection per host, so items come out of extract_stream as
    stream_kind="deferred" and land in the downloader's deferred queue
    instead of the aria2c/ffmpeg path.

    Cloudflare sometimes fronts the site with a Turnstile check. When it
    does, export cookies (cf_clearance) from a browser that passed it into
    the configured cookies.txt; same UA + IP as that browser."""
    NAME = "camshowarchives"
    BASE_URL = "https://www.camshowarchives.com"
    CATEGORY = "adult"
    USE_CLOUDSCRAPER = False
    MIN_ENTRIES = 1
    COOKIE_DOMAIN = "camshowarchives.com"
    AUTHORITATIVE_USER = True          # /model/{u}/ is username-gated

    # Tunables (load_scrapers may override from config)
    PAGE_SLEEP: float = 1.0            # seconds between page requests, retries included
    TIMEOUT: float = 30.0
    MAX_RETRIES: int = 3
    MAX_PAGES: int = 500               # runaway guard

    KNOWN_HOSTS = ("fileboom", "tezfiles", "upstore")

    _CARD_TAG_RE = re.compile(r'<div\b[^>]*\bdata-postid="\d+"[^>]*>', re.I)
    _TAG_RE = re.compile(r'<(a|div|span)\b([^>]*)>', re.I)
    _ATTR_RE = re.compile(r'([\w:-]+)\s*=\s*"([^"]*)"')
    # Current cards carry a 22-char hex hash; older ones (≈ May 2026 and
    # earlier) point at /download/<postid>. Both are the site's own pointer.
    _HASH_RE = re.compile(r'^/download/([0-9a-z]{6,64})/?$', re.I)
    _MAXPAGE_RE = re.compile(r'\bdata-maxpage="(\d+)"', re.I)
    _PAGE_OF_RE = re.compile(r'\bpage\s+\d+\s+of\s+(\d+)\b', re.I)
    _COUNT_RE = re.compile(r'<title>[^<]*\((\d[\d,]*)\s+Videos?\)', re.I)
    _PAGINATION_RE = re.compile(r'<div\b[^>]*class="pagination"', re.I)
    _PREVIEW_RE = re.compile(r'/([^/\'"]+)\.preview\.webp', re.I)
    _DUR_PART_RE = re.compile(r'(\d+)\s*(hr|hour|min|sec)', re.I)

    def __init__(self, log: logging.Logger, cookies_file: str = ""):
        super().__init__(log, cookies_file=cookies_file)
        self._last_request = 0.0
        # postid -> CamShowArchivesRef from the most recent enumerate, so
        # extract_stream does not refetch the recording page.
        self._items: Dict[int, CamShowArchivesRef] = {}
        self._page1: Dict[str, Tuple[str, str]] = {}   # username -> (url, html)

    # -- http ----------------------------------------------------------

    def _pace(self) -> None:
        wait = self.PAGE_SLEEP - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.monotonic()

    def _get(self, url: str) -> Optional[requests.Response]:
        self._pace()
        r = _retry_request(self.session, "GET", url, log=self.log,
                           max_retries=self.MAX_RETRIES,
                           initial_backoff=max(self.PAGE_SLEEP, 1.0),
                           min_wait=self.PAGE_SLEEP,
                           timeout=self.TIMEOUT)
        self._last_request = time.monotonic()
        return r

    @staticmethod
    def _is_blocked(r: requests.Response) -> bool:
        if r.status_code not in (403, 503):
            return False
        body = r.text[:4000].lower()
        return ("just a moment" in body or "cf-chl" in body
                or "challenge-platform" in body or "turnstile" in body)

    def _model_url(self, username: str, page: int) -> str:
        return f"{self.BASE_URL}/model/{urllib.parse.quote(username)}/page/{page}"

    # -- parsing -------------------------------------------------------

    @classmethod
    def _attrs(cls, attr_src: str) -> Dict[str, str]:
        return {k.lower(): _html.unescape(v) for k, v in cls._ATTR_RE.findall(attr_src)}

    @classmethod
    def _find(cls, chunk: str, tag: str, cls_test) -> Optional[Tuple[Dict[str, str], int]]:
        """First <tag> in chunk whose class list passes cls_test.
        Returns (attrs, end offset of the opening tag)."""
        for m in cls._TAG_RE.finditer(chunk):
            if m.group(1).lower() != tag:
                continue
            a = cls._attrs(m.group(2))
            if cls_test(a.get("class", "").split()):
                return a, m.end()
        return None

    @classmethod
    def _text_after(cls, chunk: str, tag: str, klass: str) -> str:
        hit = cls._find(chunk, tag, lambda c: klass in c)
        if not hit:
            return ""
        _, end = hit
        close = chunk.find(f"</{tag}>", end)
        if close < 0:
            return ""
        return _html.unescape(re.sub(r"<[^>]+>", "", chunk[end:close])).strip()

    @classmethod
    def _parse_duration(cls, text: str) -> float:
        total = 0
        for n, unit in cls._DUR_PART_RE.findall(text or ""):
            u = unit.lower()
            total += int(n) * (3600 if u.startswith("h") else 60 if u == "min" else 1)
        return float(total)

    @staticmethod
    def _parse_showstart(text: str) -> Optional[datetime]:
        from datetime import timezone
        t = (text or "").replace("UTC", "").strip()
        for fmt in ("%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M"):
            try:
                return datetime.strptime(t, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
        return None

    @classmethod
    def _host_slug(cls, classes: List[str]) -> str:
        for c in classes:
            low = c.lower()
            for prefix in ("largefilehosticon", "filehosticon"):
                if low.startswith(prefix) and len(low) > len(prefix):
                    return low[len(prefix):]
        return ""

    @classmethod
    def max_page(cls, html: str) -> int:
        m = cls._MAXPAGE_RE.search(html) or cls._PAGE_OF_RE.search(html)
        return int(m.group(1)) if m else 0

    def parse_page(self, html: str, url: str, username: str) -> List[CamShowArchivesRef]:
        """Parse one model-timeline page. HTTP 200 with zero recording
        cards is markup drift and raises ScraperDriftError."""
        tags = list(self._CARD_TAG_RE.finditer(html))
        cards: List[Tuple[Dict[str, str], str]] = []
        for i, m in enumerate(tags):
            a = self._attrs(m.group(0)[4:-1])
            classes = a.get("class", "").split()
            if "recording" not in classes or any("trap" in c.lower() for c in classes):
                continue
            stop = tags[i + 1].start() if i + 1 < len(tags) else len(html)
            pg = self._PAGINATION_RE.search(html, m.end(), stop)
            if pg:
                stop = pg.start()
            cards.append((a, html[m.end():stop]))
        if not cards:
            raise ScraperDriftError(self.NAME, url, "no div.recording[data-postid] cards")

        out: List[CamShowArchivesRef] = []
        bad = 0
        for a, chunk in cards:
            try:
                postid = int(a["data-postid"])
            except (KeyError, ValueError):
                bad += 1
                continue
            link = self._find(chunk, "a", lambda c: "recordinglink" in c)
            dl = self._find(chunk, "a", lambda c: "downloadbuttonsmall" in c)
            hm = self._HASH_RE.match(dl[0].get("href", "")) if dl else None
            if not link or not hm:
                bad += 1
                self.log.debug(f"  [{self.NAME}] card {postid}: missing link/download")
                continue
            host_tag = self._find(chunk, "a", lambda c: bool(self._host_slug(c)))
            host = self._host_slug(host_tag[0]["class"].split()) if host_tag else ""
            res_tag = self._find(chunk, "span", lambda c: "resolutionbadge" in c)
            camsite_tag = self._find(chunk, "a", lambda c: "recordingmodelcamsite" in c)
            camsite = ""
            if camsite_tag:
                for c in camsite_tag[0].get("class", "").split():
                    if c.startswith("camsitelogo") and c != "camsitelogosmall":
                        camsite = c[len("camsitelogo"):]
            model = self._text_after(chunk, "a", "model") or username
            published = self._parse_showstart(self._text_after(chunk, "div", "recordingmetashowstart"))
            pv = self._PREVIEW_RE.search(chunk)
            host_filename = f"{pv.group(1)}.mp4" if pv else ""
            if not host_filename and published:
                host_filename = (f"{camsite or 'cam'}-{a.get('data-showtype', '')}-"
                                 f"{model}-{published:%Y.%m.%d.%H%M%S}.mp4")
            page_url = urllib.parse.urljoin(self.BASE_URL, link[0].get("href", ""))
            out.append(CamShowArchivesRef(
                site=self.NAME,
                video_id=str(postid),
                video_url=page_url,
                title=host_filename[:-4] if host_filename else f"{model}-{postid}",
                uploader=model,
                uploader_id=model,
                duration=self._parse_duration(self._text_after(chunk, "div", "recordingmetaduration")),
                performer=username,
                username=model,
                postid=postid,
                page_url=page_url,
                download_hash=hm.group(1).lower(),
                host=host,
                resolution=res_tag[0].get("title", "") if res_tag else "",
                published_at=published,
                host_filename=host_filename,
            ))
        if not out:
            raise ScraperDriftError(self.NAME, url,
                                    f"{len(cards)} cards, none with recordinglink + downloadbuttonsmall")
        if bad:
            self.log.debug(f"  [{self.NAME}] {bad} unparsable card(s) on {url}")
        return out

    # -- contract ------------------------------------------------------

    def probe(self, username: str) -> Optional[ProbeHit]:
        url = self._model_url(username, 1)
        r = self._get(url)
        if r is None:
            self.log.debug(f"  [{self.NAME}] probe {username}: network failure")
            return None
        if self._is_blocked(r):
            self.log.warning(f"  [{self.NAME}] Cloudflare check on {url} — export "
                             f"camshowarchives.com cookies (cf_clearance) into the cookies file")
            return None
        if r.status_code != 200:
            return None
        try:
            items = self.parse_page(r.text, url, username)
        except ScraperDriftError as e:
            self.log.warning(f"  [{self.NAME}] {e}")
            return None
        self._page1[username.lower()] = (url, r.text)
        m = self._COUNT_RE.search(r.text)
        count = int(m.group(1).replace(",", "")) if m else 0
        if not count:
            count = max(self.max_page(r.text), 1) * len(items)
        return ProbeHit(site=self.NAME, url=url, entry_count=count, uploader_id=username)

    def enumerate(self, hit: ProbeHit, username: str, limit: int,
                  since: Optional[datetime] = None) -> List[CamShowArchivesRef]:
        """Newest page first. Stops at `since` (exclusive), the last page,
        or `limit` items, whichever comes first."""
        if since is not None and since.tzinfo is None:
            from datetime import timezone
            since = since.replace(tzinfo=timezone.utc)
        out: List[CamShowArchivesRef] = []
        seen: set = set()
        last = 0
        page = 1
        while page <= self.MAX_PAGES:
            url = self._model_url(username, page)
            cached = self._page1.pop(username.lower(), None) if page == 1 else None
            if cached:
                html, final_url = cached[1], cached[0]
            else:
                r = self._get(url)
                if r is None:
                    self.log.warning(f"  [{self.NAME}] page {page}: network failure, stopping")
                    break
                if self._is_blocked(r):
                    self.log.warning(f"  [{self.NAME}] Cloudflare check on page {page}, stopping "
                                     f"(refresh cf_clearance in the cookies file)")
                    break
                if r.status_code == 404:
                    break
                if r.status_code != 200:
                    self.log.warning(f"  [{self.NAME}] page {page}: HTTP {r.status_code}, stopping")
                    break
                html, final_url = r.text, r.url
            # Past the last page the site redirects back to the last one.
            if page > 1 and not final_url.rstrip("/").endswith(f"/page/{page}"):
                break
            items = self.parse_page(html, url, username)   # raises ScraperDriftError
            last = last or self.max_page(html)
            new = 0
            stop = False
            for it in items:
                if it.postid in seen:
                    continue
                if since is not None and it.published_at and it.published_at <= since:
                    stop = True
                    break
                seen.add(it.postid)
                self._items[it.postid] = it
                out.append(it)
                new += 1
                if limit and len(out) >= limit:
                    stop = True
                    break
            if stop or not new or (last and page >= last):
                break
            page += 1
        self.log.debug(f"  [{self.NAME}] {username}: {len(out)} recordings over {page} page(s)")
        return out

    def _from_recording_page(self, video: VideoRef) -> Optional[CamShowArchivesRef]:
        """Fallback when extract_stream runs without a prior enumerate
        (e.g. a retried item): read the hash off the recording page."""
        r = self._get(video.video_url)
        if r is None or r.status_code != 200 or self._is_blocked(r):
            return None
        btn = self._find(r.text, "a", lambda c: "downloadbutton" in c or "downloadbuttonsmall" in c)
        hm = self._HASH_RE.match(btn[0].get("href", "")) if btn else None
        if not hm:
            return None
        host_tag = self._find(r.text, "a", lambda c: bool(self._host_slug(c)))
        try:
            postid = int(video.video_id)
        except ValueError:
            postid = 0
        return CamShowArchivesRef(
            site=self.NAME, video_id=video.video_id, video_url=video.video_url,
            title=video.title, performer=video.performer, duration=video.duration,
            username=video.performer, postid=postid, page_url=video.video_url,
            download_hash=hm.group(1).lower(),
            host=self._host_slug(host_tag[0]["class"].split()) if host_tag else "",
        )

    def extract_stream(self, video: VideoRef) -> bool:
        """No stream to resolve: hand back a deferred item carrying the
        download hash for the downloader's deferred queue."""
        try:
            item = self._items.get(int(video.video_id))
        except ValueError:
            item = None
        if item is None:
            item = self._from_recording_page(video)
        if item is None or not item.download_hash:
            return False
        video.stream_url = ""
        video.stream_kind = "deferred"
        video.deferred = item.deferred_payload()
        if not video.title:
            video.title = item.title
        return False


# ── Registry ──────────────────────────────────────────────────────────────

ALL_SCRAPER_CLASSES = [
    # KVS family (most likely to return results for cam performers)
    CamwhoresTV, CamwhoresVideo, CamwhoresCO, CamwhoresHD,
    CamwhoresBay, CamwhoresBayTV, CamwhoresBZ, CamwhoresCloud,
    CamVideosTV, CamhubCC, CamwhCom, CambroTV, CamCapsTV, CamStreamsTV,
    Porntrex,
    # Multi-platform aggregators
    Camsrip,
    # Direct backends
    Recordbate,
    Archivebate,
    ShowCamRips,
    WebCamsRips,
    CamShowArchives,
    # HLS-based
    CamCapsIO,
    # Subscription-platform mirrors (OnlyFans/Fansly/Patreon content, NO auth needed)
    Coomer, Kemono,
    # Coomer alternatives — CDN-resilient, added April 2026 after coomer.st
    # went BGP null-route. See research/platforms_research.md for context.
    Fapello, Leakedzone,
    # Mainstream with API
    RedGifs, RedditUser,
    # Album-based (mp4 in <source> tag — easy direct downloads)
    Erome,
    # Mainstream tube + cam-archive aggregators (May 2026 expansion)
    PornHat, OkXxx, PornDoe, HQPorner,
    # Auth-required (only activates if cookies_file is set with valid cookies)
    XCom, Recume,
    # Login-required (username/password — auto-login on first probe)
    CamSmut,
]


def load_scrapers(log: logging.Logger, enabled_names: Optional[List[str]] = None,
                   cookies_file: str = "",
                   site_credentials: Optional[Dict[str, Dict[str, str]]] = None,
                   site_options: Optional[Dict[str, Dict[str, Any]]] = None,
                   ) -> List[SiteScraper]:
    """Instantiate all custom scrapers.

    cookies_file: optional Netscape cookies.txt path. Each scraper filters
    cookies by its COOKIE_DOMAIN when present.

    site_credentials: optional dict mapping site name -> {"username": ..., "password": ...}
    for scrapers that support username/password login (e.g. camsmut).

    site_options: optional dict mapping site name -> tunables
    (e.g. {"camshowarchives": {"page_sleep": 1.0}}).
    """
    # Apply credentials to class attributes BEFORE instantiation so __init__
    # can pick them up if needed.
    if site_credentials:
        if "camsmut" in site_credentials:
            CamSmut.USERNAME = site_credentials["camsmut"].get("username", "")
            CamSmut.PASSWORD = site_credentials["camsmut"].get("password", "")
    if site_options and "camshowarchives" in site_options:
        opts = site_options["camshowarchives"]
        if opts.get("page_sleep") is not None:
            CamShowArchives.PAGE_SLEEP = max(0.0, float(opts["page_sleep"]))

    out: List[SiteScraper] = []
    for cls in ALL_SCRAPER_CLASSES:
        if enabled_names and cls.NAME not in enabled_names:
            continue
        try:
            out.append(cls(log, cookies_file=cookies_file))
        except Exception as e:
            log.warning(f"Failed to init {cls.NAME}: {e}")
    return out


def username_variants(username: str) -> List[str]:
    """Generate conservative variant spellings to try if the exact username misses.

    Only generates variants that are UNIQUELY tied to this user. Does NOT
    drop trailing digits (that would turn 'Macy2000' into 'Macy' and match
    every user named Macy). Does NOT generate short stems.
    """
    variants = [username]
    seen = {username.lower()}

    def _add(v: str):
        # Minimum length 6 to avoid generic matches like "Macy" matching many users
        if v and len(v) >= 6 and v.lower() not in seen:
            variants.append(v)
            seen.add(v.lower())

    # missX <-> missyX (e.g. misstrig <-> missytrig)
    # This is a known dialect variation and the stems are still unique
    if re.match(r"^miss[a-z]", username, re.IGNORECASE):
        _add(username[:4] + "y" + username[4:])
    if username.lower().startswith("missy"):
        _add(username[:4] + username[5:])

    # Underscore <-> dash (same user, different slug)
    if "_" in username:
        _add(username.replace("_", "-"))
    if "-" in username:
        _add(username.replace("-", "_"))

    # NOTE: intentionally NOT dropping trailing digits. That generates
    # variants like Macy2000 -> Macy which match many unrelated users.
    return variants


def video_title_matches_user(url_or_slug: str, username: str) -> bool:
    """Check if a video URL/slug/title plausibly belongs to `username`.
    Used to filter out false positives from search-based scrapers
    (e.g. /search/blondie_254/ returning every video with "Blondie" in the
    title — Blondie.Lilllie, Kjbennet-blondie-fuck, etc.).

    Strategy: the *full* username must appear as a unit somewhere in the
    URL or title. We normalize separators (_, -, space) so "blondie_254",
    "blondie-254" and "blondie254" all match interchangeably — but we do
    NOT drop the distinguishing digits/suffix. A username with only a
    common-word stem (e.g. "Blondie" → `blondie_254 → blondie`) would
    otherwise swallow hundreds of unrelated videos.
    """
    if not url_or_slug or not username:
        return True  # can't judge → allow
    low_slug_raw = url_or_slug.lower()
    low_user_raw = username.lower()

    # Build all plausible slug forms of the username:
    #   blondie_254, blondie-254, blondie254, blondie 254, blondie.254
    user_bases = {low_user_raw}
    for a, b in (("_", "-"), ("-", "_"), ("_", ""), ("-", ""),
                 ("_", " "), ("-", " "), ("_", "."), ("-", ".")):
        user_bases.add(low_user_raw.replace(a, b))

    # Build normalized forms of the slug for each separator so e.g.
    # "blondie-254" in a slug written as "blondie254" also matches.
    slug_variants = {
        low_slug_raw,
        low_slug_raw.replace("_", "-"),
        low_slug_raw.replace("-", "_"),
        low_slug_raw.replace("-", ""),
        low_slug_raw.replace("_", ""),
    }
    for u in user_bases:
        for s in slug_variants:
            if u in s:
                return True

    # miss* <-> missy* dialect flips are still safe (full-word still distinguishing)
    if low_user_raw.startswith("miss") and not low_user_raw.startswith("missy"):
        alt = low_user_raw.replace("miss", "missy", 1)
        for s in slug_variants:
            if alt in s:
                return True
    if low_user_raw.startswith("missy"):
        alt = low_user_raw.replace("missy", "miss", 1)
        for s in slug_variants:
            if alt in s:
                return True

    # No generic stem fallback — rejecting is safer than downloading garbage.
    return False


__all__ = [
    "VideoRef", "ProbeHit", "SiteScraper",
    "KVSScraper", "Recordbate", "Archivebate", "CamCapsIO", "CamCapsTV",
    "CamwhoresTV", "CamwhoresCO", "CamwhoresHD", "CamwhoresBay",
    "CamVideosTV", "CamhubCC", "CamwhCom", "CambroTV",
    "CamShowArchives", "CamShowArchivesRef", "ScraperDriftError",
    "ALL_SCRAPER_CLASSES", "load_scrapers",
    "USER_AGENT", "parse_kvs_flashvars", "kvs_get_real_url", "mixdrop_build_url",
]
