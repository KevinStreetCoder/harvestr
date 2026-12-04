# streamonitor/utils/cf_session.py
# Persistent async loop + sync wrapper for Bot compatibility.
# Buckets: 'api' (serialized), 'web' (moderate), 'hls' (fast).
# Robust network retry for transient curl errors (SSL reset, timeouts, etc.).

import time
import random
import asyncio
import logging
import threading
import concurrent.futures
from typing import Dict, List, Optional, Union
from urllib.parse import urlparse

import parameters

from curl_cffi import requests as crequests
from curl_cffi import Cookies
from curl_cffi.requests.exceptions import (
    Timeout as CurlTimeout,
    ConnectionError as CurlConnectionError,
    SSLError as CurlSSLError,
    RequestException as CurlRequestError,
    HTTPError as CurlHTTPError,
)

from .cf_broker import load_or_mint, mint_cookies_for, mint_cookies_dedup, write
from .CloudflareDetection import looks_like_cf_html


CDN_HOSTS = {"doppiocdn.com", "doppiocdn.org", "doppiocdn.net",
             "doppiocdn.media"}  # Stripchat HLS


def _is_cf_html_block(resp) -> bool:
    """Check if response is a Cloudflare challenge page."""
    ct = (resp.headers.get("content-type") or "").lower()
    if "application/json" in ct:
        return False
    if resp.status_code in (403, 503, 429) and looks_like_cf_html(resp.text or ""):
        return True
    return looks_like_cf_html(resp.text or "")


def _infer_bucket(domain: str, path: str) -> str:
    """Determine rate limit bucket based on domain and path."""
    p = (path or "").lower()
    if domain in CDN_HOSTS:
        return "hls"
    if p.startswith("/api/") or "/api/" in p:
        return "api"
    return "web"


# ---------- Background loop management ----------
_loop: Optional[asyncio.AbstractEventLoop] = None
_loop_thread: Optional[threading.Thread] = None
_loop_lock = threading.Lock()


def _cf_loop_exception_handler(loop, context):
    """Quietly absorb transient network errors on orphaned request tasks.

    curl_cffi errors (DNSError/Timeout/ConnectionError/SSLError) and task
    cancellations are EXPECTED during an outage or VPN reconnect. When one
    lands on a request task whose caller already gave up (the 120s _run
    timeout cancels the future) or whose gather() sibling failed first, no one
    retrieves it, and asyncio would otherwise dump a multi-line "Task exception
    was never retrieved" traceback into the error log for every single blip --
    the top polluter of live-errors.log. Downgrade those to one debug line, and
    defer anything else to the default handler so genuine bugs stay loud."""
    exc = context.get("exception")
    if exc is not None and (
        isinstance(exc, (CurlRequestError, asyncio.TimeoutError,
                         asyncio.CancelledError, concurrent.futures.TimeoutError))
        or (type(exc).__module__ or "").startswith("curl_cffi")
    ):
        _netlog.debug("background request ended with transient network error "
                      "(no waiter): %s: %s", type(exc).__name__, exc)
        return
    loop.default_exception_handler(context)


def _ensure_loop():
    """Ensure background asyncio event loop is running."""
    global _loop, _loop_thread

    with _loop_lock:
        if _loop and _loop.is_running():
            return _loop

        loop = asyncio.new_event_loop()
        loop.set_exception_handler(_cf_loop_exception_handler)

        def run():
            asyncio.set_event_loop(loop)
            try:
                loop.run_forever()
            finally:
                loop.close()

        t = threading.Thread(target=run, daemon=True, name="CFSessionLoop")
        t.start()

        _loop = loop
        _loop_thread = t
        return _loop


_RUN_TIMEOUT_S = 120.0  # 2 minute max wait for one synchronous request


def _run(coro, what: str = "HTTP request"):
    """Run a coroutine in the background loop and wait for its result.

    On timeout the coroutine is now CANCELLED: it used to run on after its
    caller had given up, still holding one of the 32 global HTTP slots, so
    during an outage abandoned requests queued up behind each other. And the
    error now says what happened -- concurrent.futures raises a bare
    TimeoutError() whose str() is empty, which is where log lines such as
    "Error checking room access: " (nothing after the colon) came from."""
    loop = _ensure_loop()
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    try:
        return future.result(timeout=_RUN_TIMEOUT_S)
    except concurrent.futures.TimeoutError:
        future.cancel()
        raise TimeoutError(
            f"{what}: no response within {_RUN_TIMEOUT_S:.0f}s "
            f"(network down, or too many requests queued)") from None


# ---------- Host state ----------
class _HostState:
    """Manages per-host rate limiting, backoff, and session state."""
    
    def __init__(self, domain: str, visit_urls: List[str], profile: str,
                 impersonate: str = "chrome", logger=None, bot_id: str = "",
                 proxy: Optional[str] = None):
        self.domain = domain
        self.visit_urls = visit_urls
        self.profile = profile
        self.bot_id = bot_id
        self.logger = logger
        self.proxy = proxy
        self._impersonate = impersonate

        # Async session with reasonable defaults. Routed through the bot's
        # sticky pool proxy when one is configured; direct connection otherwise.
        self.sess = self._new_session(impersonate)

        # Profile-specific settings
        if profile == "api":
            self.req_lock = asyncio.Lock()  # Serialize API calls
            self.capacity = 1
            self.refill_rate = 1.5          # ~1.5 req/s
            self.backoff_base = 6.0
            self.backoff_cap = 45.0
        elif profile == "web":
            self.req_lock = None
            self.capacity = 3
            self.refill_rate = 2.0
            self.backoff_base = 4.0
            self.backoff_cap = 30.0
        else:  # hls (fast)
            self.req_lock = None
            self.capacity = 12
            self.refill_rate = 30.0
            self.backoff_base = 2.0
            self.backoff_cap = 10.0

        # Token bucket for rate limiting
        self.tokens = float(self.capacity)
        self.last_refill = time.monotonic()

        # 429 shared backoff state
        self.next_ok_time = 0.0
        self.backoff = self.backoff_base
        self._lock = asyncio.Lock()

        # CF cookie mint cooldown
        self.last_mint_ts = 0.0
        self.mint_cooldown = 20 * 60  # 20 minutes
        self.mint_lock = asyncio.Lock()

    def _new_session(self, impersonate: str = "chrome"):
        """Build a curl_cffi session, routed through self.proxy if one is set."""
        kwargs = dict(impersonate=impersonate, timeout=30.0)
        if self.proxy:
            kwargs["proxies"] = {"http": self.proxy, "https": self.proxy}
        return crequests.AsyncSession(**kwargs)

    async def _reset_session(self):
        """Reset the HTTP session to avoid connection reuse issues (e.g., HTTP/2 stream errors)."""
        try:
            await self.sess.close()
        except Exception:
            pass

        # Create a fresh session (same proxy + impersonation as before)
        self.sess = self._new_session(getattr(self, "_impersonate", "chrome"))
        
        # Reapply headers and cookies to the new session
        # (Assuming we have stored them, otherwise they'll be minted fresh on next request)

    def apply_cookie_data(self, data: dict):
        """Apply cookies and headers from broker data."""
        self.sess.headers.clear()
        self.sess.headers.update(data.get("headers", {}))

        jar = Cookies()
        for c in data.get("cookies", []):
            name = c.get("name")
            value = c.get("value")
            domain = c.get("domain") or ""
            path = c.get("path") or "/"
            
            # Handle both formats
            try:
                jar.set(name=name, value=value, domain=domain, path=path)
            except TypeError:
                jar.set(name, value, domain)
            
            # Also set for domain without leading dot
            if domain.startswith("."):
                d2 = domain.lstrip(".")
                try:
                    jar.set(name=name, value=value, domain=d2, path=path)
                except TypeError:
                    jar.set(name, value, d2)
        
        self.sess.cookies = jar

    async def _refill(self):
        """Refill token bucket based on elapsed time."""
        now = time.monotonic()
        elapsed = now - self.last_refill
        if elapsed > 0:
            self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_rate)
            self.last_refill = now

    async def _acquire_slot(self):
        """Wait for rate limit slot to be available."""
        while True:
            # Check backoff
            async with self._lock:
                now = time.monotonic()
                wait_backoff = max(0.0, self.next_ok_time - now)
            
            if wait_backoff > 0:
                if self.logger and parameters.DEBUG:
                    self.logger.debug(
                        f"{self.bot_id} [{self.domain}/{self.profile}] "
                        f"backoff {wait_backoff:.2f}s"
                    )
                await asyncio.sleep(min(wait_backoff, 0.1))
                continue

            # Check token availability
            async with self._lock:
                await self._refill()
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return
                need = (1.0 - self.tokens) / self.refill_rate
            
            await asyncio.sleep(min(need, 0.05))

    async def note_429(self, retry_after_header: Optional[str]):
        """Record 429 rate limit and set backoff."""
        async with self._lock:
            now = time.monotonic()
            ra = 0.0
            
            if retry_after_header:
                try:
                    ra = float(retry_after_header)
                except (ValueError, TypeError):
                    ra = 0.0
            
            if ra <= 0.0:
                ra = self.backoff
                self.backoff = min(self.backoff * 1.5, self.backoff_cap)
            else:
                self.backoff = self.backoff_base
            
            self.next_ok_time = max(self.next_ok_time, now + ra)
            
            if self.logger:
                self.logger.warning(
                    f"{self.bot_id} [{self.domain}/{self.profile}] "
                    f"429 rate limit → retry after {ra:.2f}s"
                )

    async def note_success(self):
        """Record successful request and reset backoff."""
        async with self._lock:
            self.backoff = self.backoff_base
            self.next_ok_time = 0.0


# Process-wide semaphore: cap simultaneous HTTP calls across ALL bots.
# Without this, 745 bots with their own per-bot session pools open 1000s
# of sockets at once and Windows returns WinError 1450 ("insufficient
# system resources"). 32 in-flight requests is a safe upper bound for a
# Windows host with default handle limits — most calls take <1s so this
# rate-limits to ~30 req/sec aggregate, which the OS can sustain.
import asyncio as _asyncio
_GLOBAL_HTTP_SEM: Optional[_asyncio.Semaphore] = None


def _get_global_http_sem() -> _asyncio.Semaphore:
    """Lazy-init the shared semaphore on first use. Each event loop owns
    its own Semaphore (asyncio Semaphore is loop-bound), but in the
    StreaMonitor design every bot shares ONE event loop via the cf_session
    `_run()` helper, so this resolves to a single shared instance."""
    global _GLOBAL_HTTP_SEM
    if _GLOBAL_HTTP_SEM is None:
        _GLOBAL_HTTP_SEM = _asyncio.Semaphore(32)
    return _GLOBAL_HTTP_SEM


# ---------- Robust request with retries ----------
# A request that TIMED OUT is retried once, not four times, and the whole retry
# loop stays inside _RETRY_BUDGET_S (below _run's cap). Each attempt holds one of
# the 32 global HTTP slots for up to its timeout, so during a network drop five
# 10-45 s attempts per request kept every slot busy for minutes after the network
# was back: status checks on every site queued into _run's 120 s cap ("no
# response within 120s") and active captures stalled (2026-10-10 15:16, 15:46).
# Fast failures (connection reset, SSL, HTTP/2 stream errors) keep 5 attempts.
_RETRY_BUDGET_S = 90.0
_TIMEOUT_ATTEMPTS = 2


async def _perform_with_retries(hs: _HostState, method: str, url: str, **kwargs):
    """
    Perform request with retries on transient network errors.
    Retries: SSLError, ConnectionError, Timeout, RequestError, HTTPError, HTTP/2 stream errors
    """
    # Ensure reasonable timeout
    if "timeout" not in kwargs:
        kwargs["timeout"] = 30.0
    base_timeout = kwargs["timeout"]
    deadline = time.monotonic() + _RETRY_BUDGET_S

    last_exc = None
    attempts = 0
    timeouts = 0
    for attempt in range(5):  # 1 initial + 4 retries for extra resilience on HTTP/2
        remaining = deadline - time.monotonic()
        if attempt > 0 and remaining < 1.0:
            break
        if isinstance(base_timeout, (int, float)):
            kwargs["timeout"] = max(1.0, min(float(base_timeout), remaining))
        try:
            if attempt > 0:
                await hs._reset_session()
                await asyncio.sleep(0.1)
            attempts += 1
            # Process-wide concurrency cap (see _get_global_http_sem above)
            async with _get_global_http_sem():
                r = await hs.sess.request(method, url, **kwargs)
            _fleet_note_success()     # any answer means the network is back
            return r
        except (CurlSSLError, CurlConnectionError, CurlTimeout, CurlRequestError, CurlHTTPError) as e:
            last_exc = e
            if isinstance(e, CurlTimeout):
                timeouts += 1
                if timeouts >= _TIMEOUT_ATTEMPTS:
                    break
            error_str = str(e).lower()
            
            # Check if this is an HTTP/2 stream error (error 92)
            is_http2_error = "stream" in error_str and ("internal_error" in error_str or "err 2" in error_str)
            
            # Exponential backoff with jitter
            base = min(0.1 * (2 ** attempt), 1.5)
            jitter = random.uniform(0.0, 0.3)
            
            # Much longer backoff for HTTP/2 errors - these are serious
            if is_http2_error:
                base = min(1.0 * (2 ** attempt), 5.0)  # 1s -> 2s -> 4s -> 8s (capped at 5s)
                # Force immediate session reset on HTTP/2 errors
                try:
                    await hs._reset_session()
                    await asyncio.sleep(0.2)
                except Exception:
                    pass
            
            if hs.logger and parameters.DEBUG:
                hs.logger.debug(
                    f"{hs.bot_id} [{hs.domain}/{hs.profile}] "
                    f"{type(e).__name__} on {method} {url[:80]} "
                    f"(attempt {attempt + 1}/5) → sleep {base + jitter:.2f}s"
                )
            
            await asyncio.sleep(base + jitter)
            continue
    
    # Exhausted retries
    if hs.logger:
        _log_exhausted(hs, last_exc, attempts)
    raise last_exc


# Repeated retry-exhaustion is one FACT (this endpoint is unreachable), not N
# events. A single model whose CDN host was timing out produced 30 of the 53
# errors in one session — enough to bury every other failure in the dashboard's
# event feed. Log the first, then stay quiet and re-state periodically with a
# count, so a persistent problem is still visible but not deafening.
# The first is a WARNING: one network drop gave up on every active capture at
# once and filled the error log with a blip they all recovered from. Only an
# endpoint still failing at the re-statement (5 min on) is logged as an ERROR.
_EXHAUST_RESTATE_SEC = 300.0
# key -> [suppressed_since_last_log, last_logged_monotonic]
_exhausted: Dict[str, list] = {}
_exhausted_lock = threading.Lock()

# The same failure on several hosts at once is the NETWORK, not those hosts.
# During the 3.5 h DNS outage of 2026-10-10/11 every polling bot re-stated its
# own "still failing: DNSError" every 5 min: 8,400 ERROR lines for one fact.
# Once one failure type has hit _FLEET_HOSTS different hosts within the
# re-statement window, the per-bot lines drop to DEBUG and ONE line describes
# the outage instead: a WARNING when it starts, an ERROR every 5 min while it
# lasts, and a WARNING when requests succeed again.
_FLEET_HOSTS = 3
_FLEET_CLEAR_SEC = 60.0      # quiet this long after a success before "cleared"
_fleet_hosts: Dict[str, Dict[str, float]] = {}   # reason -> {host: last failure}
_fleet_bots: Dict[str, Dict[str, float]] = {}    # reason -> {bot|host: last failure}
_fleet_logged: Dict[str, float] = {}             # reason -> last outage line
_fleet_last_fail = 0.0
_netlog = logging.getLogger("streamonitor.network")


def _fleet_note_failure(hs, reason: str, now: float):
    """Record one exhausted request; return (widespread, line, level) with the
    outage line to log, if one is due. Caller holds _exhausted_lock."""
    global _fleet_last_fail
    _fleet_last_fail = now
    hosts = _fleet_hosts.setdefault(reason, {})
    bots = _fleet_bots.setdefault(reason, {})
    hosts[hs.domain] = now
    bots[f"{hs.bot_id}|{hs.domain}"] = now
    for d in (hosts, bots):
        for k in [k for k, t in d.items() if now - t > _EXHAUST_RESTATE_SEC]:
            del d[k]
    if len(hosts) < _FLEET_HOSTS:
        return False, None, None
    last = _fleet_logged.get(reason)
    if last is not None and now - last < _EXHAUST_RESTATE_SEC:
        return True, None, None
    _fleet_logged[reason] = now
    sample = ", ".join(sorted(hosts)[:4]) + (", ..." if len(hosts) > 4 else "")
    if last is None:
        return True, (f"Network problem: {reason} from {len(hosts)} hosts for "
                      f"{len(bots)} model(s) ({sample}); per-model messages are "
                      f"suppressed until it clears"), logging.WARNING
    return True, (f"Network problem continues: {reason} from {len(hosts)} hosts for "
                  f"{len(bots)} model(s) in the last "
                  f"{int(_EXHAUST_RESTATE_SEC // 60)}m ({sample})"), logging.ERROR


def _fleet_note_success() -> None:
    """A request succeeded: close an open outage once failures have stopped."""
    if not _fleet_logged:                     # the common case, no lock
        return
    now = time.monotonic()
    with _exhausted_lock:
        if not _fleet_logged or now - _fleet_last_fail < _FLEET_CLEAR_SEC:
            return
        reasons = ", ".join(sorted(_fleet_logged))
        _fleet_logged.clear()
        _fleet_hosts.clear()
        _fleet_bots.clear()
    _netlog.warning(f"Network problem cleared ({reasons}): requests are succeeding again")


def _log_exhausted(hs, last_exc, attempts: int = 5) -> None:
    key = f"{hs.bot_id}|{hs.domain}"
    now = time.monotonic()
    reason = type(last_exc).__name__
    with _exhausted_lock:
        entry = _exhausted.get(key)
        if entry is None:
            _exhausted[key] = [0, now]
            first, suppressed = True, 0
        elif now - entry[1] >= _EXHAUST_RESTATE_SEC:
            # Count only the ones actually swallowed; this call is being
            # reported, so it isn't one of them.
            first, suppressed = False, entry[0]
            entry[0], entry[1] = 0, now
        else:
            entry[0] += 1
            first, suppressed = None, 0
        widespread, fleet_line, fleet_level = _fleet_note_failure(hs, reason, now)

    label = f"{hs.bot_id} [{hs.domain}/{hs.profile}]"
    tries = f"{attempts} attempt{'' if attempts == 1 else 's'}"
    if widespread:
        if fleet_line:
            _netlog.log(fleet_level, fleet_line)
        hs.logger.debug(f"{label} Failed after {tries}: {reason} (network problem)")
        return
    if first is True:
        hs.logger.warning(f"{label} Failed after {tries}: {reason}")
    elif first is False:
        hs.logger.error(
            f"{label} still failing: {reason} "
            f"({suppressed} more in the last {int(_EXHAUST_RESTATE_SEC // 60)}m)")
    else:
        hs.logger.debug(f"{label} Failed after {tries}: {reason}")


def reset_exhausted(bot_id: str = "") -> None:
    """Clear suppression state (all, or one bot) after a successful request."""
    global _fleet_last_fail
    with _exhausted_lock:
        if not bot_id:
            _exhausted.clear()
            _fleet_hosts.clear()
            _fleet_bots.clear()
            _fleet_logged.clear()
            _fleet_last_fail = 0.0
        else:
            for k in [k for k in _exhausted if k.startswith(f"{bot_id}|")]:
                _exhausted.pop(k, None)


# ---------- Session Manager ----------
class CFSessionManager:
    """
    Manages HTTP sessions with Cloudflare challenge handling and rate limiting.
    Handles async/sync requests transparently.
    """
    
    def __init__(self, max_age=6 * 3600, logger=None, bot_id: str = "", verify: bool = True, proxy: Optional[str] = None):
        self.max_age = max_age
        self._hosts: Dict[str, _HostState] = {}
        self._hosts_lock = asyncio.Lock()
        self.logger = logger
        self.bot_id = bot_id
        self.verify = verify
        self.proxy = proxy
        
        # Bootstrap URLs for cookie minting
        self._bootstrap_urls: Dict[str, List[str]] = {
            "stripchat.com": [
                "https://stripchat.com/",
                "https://hu.stripchat.com/"
            ],
            "doppiocdn.com": ["https://stripchat.com/"],
            "doppiocdn.org": ["https://stripchat.com/"],
            "doppiocdn.net": ["https://stripchat.com/"],
            "doppiocdn.media": ["https://stripchat.com/"],
        }

    async def _ensure_host(self, domain: str, bucket: str) -> _HostState:
        """Ensure host state exists with valid cookies."""
        key = f"{domain}|{bucket}"
        
        async with self._hosts_lock:
            if key not in self._hosts:
                visit = self._bootstrap_urls.get(domain, [f"https://{domain}/"])
                hs = _HostState(
                    domain, visit, profile=bucket,
                    logger=self.logger, bot_id=self.bot_id,
                    proxy=self.proxy,
                )
                
                # Load or mint cookies
                data = await load_or_mint(domain, visit, max_age=self.max_age)
                hs.apply_cookie_data(data)
                self._hosts[key] = hs
            
            return self._hosts[key]

    def _normalize_url(self, url_input: Union[str, tuple]) -> str:
        """Normalize URL input to string, handling tuples."""
        if isinstance(url_input, tuple):
            # Handle trailing comma case: ('url',)
            if len(url_input) == 1:
                url = url_input[0]
            else:
                # Multiple elements, take first
                url = url_input[0]
        else:
            url = url_input
        
        # Ensure string
        if not isinstance(url, str):
            raise TypeError(f"URL must be string, got {type(url).__name__}: {repr(url)}")
        
        return url.strip()

    async def _request_async(self, method: str, url_input: Union[str, tuple], **kwargs):
        """Perform async HTTP request with CF handling and rate limiting."""
        # Add verify parameter if not explicitly set
        if "verify" not in kwargs:
            kwargs["verify"] = self.verify
        
        # Ensure timeout is set (helps with HTTP/2 stream issues)
        if "timeout" not in kwargs:
            kwargs["timeout"] = 45.0  # Increased timeout to handle slower responses
            
        # Normalize URL
        try:
            url = self._normalize_url(url_input)
        except TypeError as e:
            if self.logger:
                self.logger.error(f"{self.bot_id} URL normalization failed: {e}")
            raise
        
        # Parse URL
        try:
            parsed = urlparse(url)
        except Exception as e:
            if self.logger:
                self.logger.error(f"{self.bot_id} URL parsing failed: {e}")
            raise
        
        domain = parsed.hostname or "default"
        bucket = kwargs.pop("bucket", None) or _infer_bucket(domain, parsed.path or "/")
        
        hs = await self._ensure_host(domain, bucket)
        
        if self.logger and parameters.DEBUG:
            self.logger.debug(f"{self.bot_id} [{domain}/{bucket}] {method} {url[:80]}")

        # Rate limiting with optional API serialization
        if bucket == "api" and hs.req_lock:
            async with hs.req_lock:
                await hs._acquire_slot()
                # Small random delay for API calls
                if random.random() < 0.25:
                    await asyncio.sleep(random.uniform(0.005, 0.02))
                r = await _perform_with_retries(hs, method, url, **kwargs)
        else:
            await hs._acquire_slot()
            r = await _perform_with_retries(hs, method, url, **kwargs)

        # Check for CF challenge
        if _is_cf_html_block(r):
            now = time.monotonic()
            if now - hs.last_mint_ts >= hs.mint_cooldown:
                async with hs.mint_lock:
                    # Double-check after acquiring lock
                    now2 = time.monotonic()
                    if now2 - hs.last_mint_ts >= hs.mint_cooldown:
                        if self.logger:
                            self.logger.info(
                                f"{self.bot_id} [{domain}/{bucket}] "
                                f"Cloudflare challenge detected, minting cookies..."
                            )
                        data = await mint_cookies_dedup(domain, hs.visit_urls)
                        write(domain, data)
                        hs.apply_cookie_data(data)
                        hs.last_mint_ts = now2
                
                # Brief pause then retry
                await asyncio.sleep(random.uniform(0.3, 0.7))
                r = await _perform_with_retries(hs, method, url, **kwargs)
            
            return r

        # Handle 429 rate limit
        if r.status_code == 429:
            await hs.note_429(r.headers.get("Retry-After"))
            
            # One retry after partial backoff
            await asyncio.sleep(min(2.0, hs.backoff / 2.0))
            await hs._acquire_slot()
            r2 = await _perform_with_retries(hs, method, url, **kwargs)
            
            if r2.status_code != 429:
                await hs.note_success()
            
            return r2

        await hs.note_success()
        return r

    # --- Sync API for Bot compatibility ---
    
    def request(self, method: str, url: Union[str, tuple], **kwargs):
        """Synchronous request wrapper."""
        url = self._normalize_url(url)
        host = urlparse(url).hostname or url[:60]
        return _run(self._request_async(method, url, **kwargs),
                    what=f"{method} {host}")

    def get(self, url: Union[str, tuple], **kwargs):
        """Synchronous GET request."""
        url = self._normalize_url(url)
        return self.request("GET", url, **kwargs)

    def post(self, url: Union[str, tuple], **kwargs):
        """Synchronous POST request."""
        url = self._normalize_url(url)
        return self.request("POST", url, **kwargs)

    # --- Async API ---
    
    async def arequest(self, method: str, url: Union[str, tuple], **kwargs):
        """Async request."""
        url = self._normalize_url(url)
        return await self._request_async(method, url, **kwargs)

    async def aget(self, url: Union[str, tuple], **kwargs):
        """Async GET request."""
        url = self._normalize_url(url)
        return await self._request_async("GET", url, **kwargs)

    async def apost(self, url: Union[str, tuple], **kwargs):
        """Async POST request."""
        url = self._normalize_url(url)
        return await self._request_async("POST", url, **kwargs)