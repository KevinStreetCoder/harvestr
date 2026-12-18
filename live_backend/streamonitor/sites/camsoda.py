import os
import re
import time
import random
import hashlib
import collections
import threading
import requests
from typing import Optional, Dict, List, Any, Union
from urllib.parse import urljoin, urlparse, urlunparse, urlencode, parse_qsl
from streamonitor.bot import Bot, exc_text, is_network_error
from streamonitor.enums import Status


def _getVideoCamSoda(self_bot, url: str, filename: str) -> bool:
    """
    CamSoda-specific HLS downloader that uses curl_cffi (via self.session) to
    fetch both the playlist and segments.  CamSoda's CDN rejects plain
    requests / ffmpeg based on TLS fingerprint, so we must use the bot's
    impersonated session for every HTTP call.

    Writes raw MPEG-TS segments sequentially into *filename* (already ends
    with the correct extension set by genOutFilename).
    """
    sess = self_bot.session          # curl_cffi CFSessionManager
    headers = dict(self_bot.headers or {})
    stop_flag = threading.Event()

    def _stop():
        stop_flag.set()

    self_bot.stopDownload = _stop

    # ── Resolve the base URL for relative segment URIs ──
    parsed = urlparse(url)
    base_dir = parsed._replace(
        path=parsed.path.rsplit("/", 1)[0] + "/",
        query="", fragment=""
    )
    base_url_str = urlunparse(base_dir)
    parent_qs = dict(parse_qsl(parsed.query or ""))

    def abs_url(maybe_rel: str) -> str:
        """Make URL absolute and inherit parent query parameters."""
        if maybe_rel.startswith(("http://", "https://")):
            absu = maybe_rel
        else:
            absu = urljoin(base_url_str, maybe_rel)
        up = urlparse(absu)
        q_child = dict(parse_qsl(up.query or ""))
        merged = dict(parent_qs)
        merged.update(q_child)
        return urlunparse(up._replace(query=urlencode(merged)))

    # ── ensure output dir exists ──
    out_dir = os.path.dirname(filename)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    # Change extension to .tmp.ts for compatibility with the rest of the system
    base_name = os.path.splitext(filename)[0]
    output_path = base_name + ".tmp.ts"

    seen_segs: set = set()
    total_bytes = 0
    consecutive_errors = 0
    fetch_errors = 0        # consecutive playlist fetches that raised (timeouts...)
    stall_since = time.monotonic()
    MAX_STALL = 90          # seconds with no new data → give up (raised from 45:
                            # CamSoda edges often go briefly unresponsive — curl 28,
                            # 0 bytes — and 45s ended the file too eagerly, churning
                            # end→restart→end. 90s rides out the blip; a truly-dead
                            # stream is still caught fast by the 403/500 path below.)
    POLL_INTERVAL = 2.0     # how often to poll the media playlist
    init_url_last: Optional[str] = None
    init_bytes: Optional[bytes] = None
    fp = None               # opened on the first NEW media segment, not up front
    reached = False         # did the playlist answer 200 at least once?

    # Cross-capture dedup. When a broadcaster freezes, CamSoda keeps serving the
    # last 4-segment window (no ENDLIST) while the API still lists the model as
    # live, so every restart re-downloaded that window into a new, byte-identical
    # file (29 such copies in one night). Skip segments whose bytes this bot
    # already wrote in the last few minutes -- a new session has new bytes.
    _PREV_TTL = 600
    prev_at, prev_tail = getattr(self_bot, "_cs_prev_hashes", (0.0, ()))
    prev_tail = tuple(prev_tail)
    if time.monotonic() - prev_at > _PREV_TTL:
        prev_tail = ()
    prev_hashes = frozenset(prev_tail)
    written = collections.deque(maxlen=64)   # only the tail can be re-served

    def _stalled() -> bool:
        return time.monotonic() - stall_since > MAX_STALL

    def _write(data: bytes) -> None:
        nonlocal fp, total_bytes
        if fp is None:
            fp = open(output_path, "wb")
            if init_bytes:
                fp.write(init_bytes)
                total_bytes += len(init_bytes)
        fp.write(data)
        fp.flush()
        total_bytes += len(data)

    try:
        while not stop_flag.is_set():
            # Stall guard on EVERY pass. It used to run only after a successful
            # playlist fetch, so an edge hanging on an old token (curl 28, 0 bytes)
            # or answering 404 forever looped for hours -- the UI showed the model
            # "recording" while it streamed unrecorded on a new URL.
            if _stalled():
                if fp is not None:
                    self_bot.logger.warning("Stream stalled – ending capture")
                break

            # ── fetch media playlist ──
            try:
                r = sess.get(url, headers=headers, timeout=20)
                if r.status_code != 200:
                    consecutive_errors += 1
                    # 403 = token expired, 500 = stream ended on CDN
                    if r.status_code in (403, 500):
                        if consecutive_errors >= 3:
                            self_bot.logger.warning(
                                f"Persistent HTTP {r.status_code} — stream likely ended, stopping capture"
                            )
                            break
                    elif consecutive_errors == 1:
                        self_bot.logger.warning(f"Playlist HTTP {r.status_code}")
                    else:
                        self_bot.logger.debug(f"Playlist HTTP {r.status_code} (x{consecutive_errors})")
                    time.sleep(POLL_INTERVAL)
                    continue
                playlist_text = r.content.decode("utf-8", errors="ignore")
                consecutive_errors = 0
                fetch_errors = 0
                reached = True
            except Exception as e:
                # One WARNING per run of failures: an edge that times out keeps
                # failing every pass until the stall guard ends the capture, and
                # each pass used to add another alert line (3 in 45 s).
                fetch_errors += 1
                (self_bot.logger.warning if fetch_errors == 1 else self_bot.logger.debug)(
                    f"Playlist fetch error: {exc_text(e)}"
                    + (f" (x{fetch_errors})" if fetch_errors > 1 else ""))
                # Back off a little on consecutive failures instead of hammering a
                # slow/unresponsive edge every POLL_INTERVAL — give it room to
                # recover within the (now 90s) stall window. Capped at 8s.
                time.sleep(min(POLL_INTERVAL * fetch_errors, 8.0))
                continue

            # ── parse EXT-X-MAP (init segment) ──
            map_match = re.search(r'#EXT-X-MAP:URI="([^"]+)"', playlist_text)
            if map_match:
                map_uri = abs_url(map_match.group(1))
                if map_uri != init_url_last:
                    try:
                        ri = sess.get(map_uri, headers=headers, timeout=10)
                        if ri.status_code == 200 and ri.content:
                            init_bytes = ri.content
                            init_url_last = map_uri
                            if fp is not None:   # init changed mid-capture
                                fp.write(init_bytes)
                                fp.flush()
                                total_bytes += len(init_bytes)
                    except Exception:
                        pass

            # ── collect segment URIs (skip PART lines for simplicity) ──
            new_segs: list = []
            for line in playlist_text.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                seg_url = abs_url(line)
                if seg_url not in seen_segs:
                    new_segs.append(seg_url)
                    seen_segs.add(seg_url)

            # ── download new segments ──
            # Bound this loop from the later of the last write and the start of
            # this pass: a playlist GET that succeeded slowly (cf_session retries,
            # ~43 s) must not discard the fresh window it just returned. The
            # top-of-loop _stalled() check still ends a capture that writes nothing.
            seg_pass_start = time.monotonic()
            for seg_url in new_segs:
                # A failing segment GET can take over a minute (cf_session
                # retries), so the stall guard bounds this loop too.
                if stop_flag.is_set() or \
                        time.monotonic() - max(stall_since, seg_pass_start) > MAX_STALL:
                    break
                try:
                    rs = sess.get(seg_url, headers=headers, timeout=15)
                except Exception as e:
                    self_bot.logger.debug(f"Segment error: {e}")
                    continue
                if rs.status_code == 200 and rs.content:
                    h = hashlib.blake2b(rs.content, digest_size=16).digest()
                    if h in prev_hashes or h in written:
                        continue     # this or the previous capture has it
                    # open()/write() errors (EACCES, EMFILE, ENOSPC, a corrupt
                    # folder) must reach the outer handler -- ERROR + False, so
                    # the bot's 3-strike backoff sees them -- not read as a
                    # silent "frozen stream" success every ~47 s.
                    _write(rs.content)
                    written.append(h)
                    stall_since = time.monotonic()

            # ── endlist? ──
            if "#EXT-X-ENDLIST" in playlist_text:
                self_bot.logger.info("Playlist ended (ENDLIST)")
                break

            time.sleep(POLL_INTERVAL)

    except Exception as e:
        self_bot.logger.error(f"CamSoda download error: {exc_text(e)}")
        return False
    finally:
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        # What the next capture must not write again. A frozen window can
        # straddle two captures (freeze, a <4-segment burst, freeze), so keep
        # the previous tail AND this capture's writes, bounded, oldest first --
        # replacing it made the two halves alternate as duplicate files.
        self_bot._cs_prev_hashes = (time.monotonic(), (prev_tail + tuple(written))[-64:])

    if fp is None:
        # Nothing new, so no file was created (nothing to clean up either).
        if reached:
            # Frozen window we already have: an ordinary end, so the bot
            # restarts at once on a fresh URL instead of the error backoff.
            self_bot.logger.info("No new segments (frozen stream) – no file written")
            return True
        # The URL never answered (dead edge/token): let the run loop back off
        # and build a fresh URL from the next status poll.
        self_bot.logger.warning("Playlist unreachable – no file written")
        return False

    size = os.path.getsize(output_path)
    self_bot.logger.info(f"Captured {size / 1024 / 1024:.1f} MB")
    return True


class CamSoda(Bot):
    site: str = 'CamSoda'
    siteslug: str = 'CS'
    API_BASE: str = "https://www.camsoda.com/api/v1/chat/react"

    bulk_update: bool = True  # Use bulk status manager instead of per-bot polling
    # getStatusBulk stops a pass after this many network failures in a row.
    _NET_ABORT_AFTER: int = 3

    # Status-poll self-throttle (see getStatusBulk). One shared session polls
    # every running CamSoda model back-to-back, then the bulk manager loops
    # again after 10 s -- effectively continuous polling. A fixed ~1 req/s drew
    # a 429 STORM across the roster (nothing failed -- we honor the 2 s retry --
    # but the volume risks a harder/longer block). So pace adaptively: a base
    # gap between models that grows while 429s keep coming and eases back when
    # they stop, Retry-After honored when CamSoda sends it, and jitter so we
    # don't sit on CamSoda's rate-window boundary. NB: 'status' requests fall
    # into cf_session's fast 'hls' bucket (12 burst / 30 rps), so this method is
    # the only real brake on status-poll pressure.
    _PACE_MIN: float = 1.5      # s between models when 429-free
    _PACE_MAX: float = 6.0      # s between models while being rate-limited
    _PACE_JITTER: float = 0.5   # + [0, J) random, to break lockstep
    _RL_BACKOFF_BASE: float = 3.0   # first wait after a 429 (no Retry-After)
    _RL_BACKOFF_CAP: float = 60.0   # exponential ceiling on that wait

    @staticmethod
    def _retryAfter(r) -> float:
        """Seconds from a Retry-After header in its integer form, else 0.0.
        CamSoda sends plain seconds; an HTTP-date form is ignored (-> backoff)."""
        try:
            v = (getattr(r, "headers", None) or {}).get("Retry-After")
            return max(0.0, float(v)) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    def __init__(self, username: str) -> None:
        super().__init__(username)
        self.vr = False  # CamSoda doesn't have VR
        self.url = self.getWebsiteURL()
        self.lastInfo: Dict[str, Any] = {}
        # Use custom CamSoda downloader that uses curl_cffi for all HTTP calls.
        # CamSoda's CDN blocks ffmpeg and plain requests via TLS fingerprinting.
        self.getVideo = lambda _, url, filename: _getVideoCamSoda(self, url, filename)

    def get_site_color(self):
        """Return the color scheme for this site"""
        return ("blue", [])

    # ──────────────── Core API ────────────────
    @staticmethod
    def _isNoSuchUser(r) -> bool:
        """CamSoda now answers an unknown username with HTTP 404 and
        {"error": "No username found."} (it used to be a 200). The non-200
        branch caught it first, so dead accounts read as UNKNOWN and were
        re-polled every cycle instead of being reported as NOTEXIST."""
        if r.status_code != 404:
            return False
        try:
            data = r.json()
        except Exception:
            return False
        return isinstance(data, dict) and data.get("error") == "No username found."

    @staticmethod
    def _isRoomUnavailable(r) -> bool:
        """HTTP 400 {"error": "Sorry this room is unavailable.", "suggestions":
        [...]}: CamSoda won't show this room to us -- closed, banned, or blocked
        for our region. It is not a fault: report RESTRICTED ("maybe geo-block")
        instead of UNKNOWN, which put the same WARNING with a 200-character body
        into the alert feed every ~13 min for one model (curvymelanin) and
        counted it as an error."""
        if getattr(r, "status_code", 0) != 400:
            return False
        try:
            data = r.json()
        except Exception:
            return False
        return isinstance(data, dict) and "room is unavailable" in str(data.get("error", "")).lower()

    # code -> monotonic time it was last logged at WARNING (see _noteHttp)
    _http_note_at: Dict[int, float] = {}
    _http_note_lock = threading.Lock()

    @classmethod
    def _noteHttp(cls, bot, r) -> None:
        """Log an unexpected API status -- with the start of the body -- at
        WARNING the first time in 10 min a code shows up, DEBUG after that.

        The bulk poller used to turn every non-200 into a silent UNKNOWN. After
        the 12:25 restart ~30 models sat at "Unknown error" for ~9 minutes and
        the only trace was "HTTP 400 for user X", with no hint of what CamSoda
        objected to."""
        code = getattr(r, "status_code", 0)
        now = time.monotonic()
        with cls._http_note_lock:
            loud = now - cls._http_note_at.get(code, -1e9) >= 600
            if loud:
                cls._http_note_at[code] = now
        if not loud:
            bot.logger.debug(f"HTTP {code} for user {bot.username}")
            return
        try:
            body = " ".join((r.text or "")[:200].split())
        except Exception:
            body = ""
        bot.logger.warning(f"HTTP {code} for user {bot.username}"
                           + (f" -- {body}" if body else ""))

    @classmethod
    def getStatusBulk(cls, streamers):
        """
        Bulk status check: polls each CamSoda streamer sequentially with pacing
        to avoid 429 rate limits. Called by BulkStatusManager every ~10s.
        Individual bots don't call getStatus() when bulk_update=True.
        """
        # Use the first streamer's session for API calls (curl_cffi with TLS impersonation)
        if not streamers:
            return

        # Pick any running streamer's session
        sess = None
        for s in streamers:
            if hasattr(s, 'session') and s.session:
                sess = s.session
                break
        if sess is None:
            return

        headers = cls.headers
        consecutive_net = 0
        pending = [s for s in streamers if s.running]

        # Adaptive pacing state for this pass (see the _PACE_* / _RL_* notes).
        pace = cls._PACE_MIN        # current gap between models
        rl_backoff = cls._RL_BACKOFF_BASE   # current wait after a 429

        def _pause(secs: float) -> None:
            time.sleep(max(0.0, secs) + random.uniform(0.0, cls._PACE_JITTER))

        for i, streamer in enumerate(pending):
            # Several network failures in a row (DNS, timeout, reset) mean the
            # network is down, not these models: stop this pass, mark the rest
            # rate-limited and let the bulk poller back off. Polling all ~100
            # models on, each failing after five attempts, kept this loop
            # failing every few seconds all through the 2026-10-10/11 outage.
            if consecutive_net >= cls._NET_ABORT_AFTER:
                for rest in pending[i:]:
                    rest.setStatus(Status.RATELIMIT)
                break

            try:
                r = sess.get(
                    f"{cls.API_BASE}/{streamer.username}",
                    headers=headers,
                    timeout=15,
                    bucket='status'
                )

                consecutive_net = 0
                if r.status_code in (403, 429):
                    streamer.setStatus(Status.RATELIMIT)
                    # Ease the whole pass off for every further model, and wait
                    # out the server's Retry-After (or an exponential backoff)
                    # before the next one so we stop feeding the storm.
                    pace = min(pace * 1.5, cls._PACE_MAX)
                    wait = cls._retryAfter(r) or rl_backoff
                    rl_backoff = min(rl_backoff * 2.0, cls._RL_BACKOFF_CAP)
                    _pause(wait)
                    continue

                # Clean response: relax the pace and reset the 429 backoff.
                rl_backoff = cls._RL_BACKOFF_BASE
                pace = max(cls._PACE_MIN, pace * 0.85)

                if cls._isNoSuchUser(r):
                    streamer.setStatus(Status.NOTEXIST)
                elif cls._isRoomUnavailable(r):
                    streamer.setStatus(Status.RESTRICTED)
                elif r.status_code != 200:
                    cls._noteHttp(streamer, r)
                    streamer.setStatus(Status.UNKNOWN)
                else:
                    data = r.json()
                    streamer.lastInfo = data
                    if "error" in data and data["error"] == "No username found.":
                        streamer.setStatus(Status.NOTEXIST)
                    elif "stream" not in data:
                        streamer.setStatus(Status.UNKNOWN)
                    else:
                        stream_data = data["stream"]
                        if "edge_servers" in stream_data and len(stream_data["edge_servers"]) > 0:
                            streamer.setStatus(Status.PUBLIC)
                        elif "private_servers" in stream_data and len(stream_data["private_servers"]) > 0:
                            streamer.setStatus(Status.PRIVATE)
                        elif "token" in stream_data:
                            streamer.setStatus(Status.OFFLINE)
                        else:
                            streamer.setStatus(Status.UNKNOWN)

            except Exception as e:
                # A network failure (DNS, timeout -- all OSError subclasses)
                # is transient, not a broken model: RATELIMIT, like the
                # per-bot path. Only anything else is an ERROR.
                if is_network_error(e):
                    consecutive_net += 1
                    streamer.logger.debug(f"status poll failed: {exc_text(e)}")
                    streamer.setStatus(Status.RATELIMIT)
                else:
                    streamer.logger.warning(f"status poll failed: {exc_text(e)}")
                    streamer.setStatus(Status.ERROR)

            # Pace the next request -- grows under 429 pressure, eases when clear.
            _pause(pace)

    def fetchInfo(self) -> Dict[str, Any]:
        """Fetch raw JSON info for the performer."""
        try:
            response = self.session.get(
                f"{self.API_BASE}/{self.username}",
                headers=self.headers,
                timeout=30,
                bucket='status'
            )

            if response.status_code in (403, 429):
                return {"__status__": Status.RATELIMIT}
            elif self._isNoSuchUser(response):
                return {"error": "No username found."}
            elif self._isRoomUnavailable(response):
                return {"__status__": Status.RESTRICTED}
            elif response.status_code != 200:
                self._noteHttp(self, response)
                return {"__status__": Status.UNKNOWN}

            data = response.json()
            self.lastInfo = data
            return data

        except requests.exceptions.RequestException as e:
            # 2026-05-09: was returning ERROR, but transient network
            # failures should trigger adaptive backoff (RATELIMIT) so
            # the bot doesn't keep retrying every poll cycle and spam
            # the log with "Error on downloading".
            self.logger.debug(f"Network error fetching info: "
                               f"{type(e).__name__}: {e}")
            return {"__status__": Status.RATELIMIT}
        except (TimeoutError, ConnectionError, OSError) as e:
            # curl_cffi (CFSessionManager) raises a parallel exception
            # tree from requests.exceptions — its TimeoutError /
            # ConnectionError / DNSError all subclass OSError, NOT
            # requests.exceptions.RequestException. Without this catch,
            # transient socket failures fall through to the noisy
            # catch-all and are logged as ERROR instead of RATELIMIT.
            # 2026-05-09: must wrap in {"__status__": ...} dict — the
            # caller (getStatus) does `if "__status__" in data` which
            # raises TypeError on a bare Status enum, sending the bot
            # into an Exception path that gets coerced to ERROR.
            self.logger.debug(f"Network/timeout {type(e).__name__}: {e}")
            return {"__status__": Status.RATELIMIT}
        except (KeyError, ValueError) as e:
            self.logger.error(f"Error parsing response: {e}")
            return {"__status__": Status.ERROR}
        except Exception as e:
            self.logger.error(f"Unexpected error [{type(e).__name__}]: {e!r}")
            return {"__status__": Status.ERROR}

    # ──────────────── Convenience methods ────────────────
    def getWebsiteURL(self) -> str:
        """Get the website URL for this streamer."""
        return f"https://www.camsoda.com/{self.username}"

    # ──────────────── Status evaluation ────────────────
    def getStatus(self) -> Status:
        """Check the current status of the stream."""
        data = self.fetchInfo()
        if "__status__" in data:
            return data["__status__"]

        if "error" in data and data["error"] == "No username found.":
            return Status.NOTEXIST

        if "stream" not in data:
            return Status.UNKNOWN

        stream_data = data["stream"]
        if "edge_servers" in stream_data and len(stream_data["edge_servers"]) > 0:
            return Status.PUBLIC
        if "private_servers" in stream_data and len(stream_data["private_servers"]) > 0:
            return Status.PRIVATE
        if "token" in stream_data:
            return Status.OFFLINE
        return Status.UNKNOWN

    # ──────────────── Video URL ────────────────
    def getVideoUrl(self) -> Optional[str]:
        """Get the video stream URL."""
        if not self.lastInfo:
            return None

        stream = self.lastInfo.get("stream", {})
        servers = stream.get("edge_servers", [])
        stream_name = stream.get("stream_name")
        token = stream.get("token")

        if not servers or not stream_name or not token:
            return None

        base = servers[0]
        if not base.startswith("http"):
            base = "https://" + base

        track_params = "filter=tracks:v4v3v2v1a1a2&multitrack=true"
        master_url = f"{base}/{stream_name}_v1/index.ll.m3u8?{track_params}&token={token}"

        # Let the shared resolution selector handle variant picking
        return self.getWantedResolutionPlaylist(master_url)

    def isMobile(self) -> bool:
        """Check if this is a mobile broadcast."""
        return False
