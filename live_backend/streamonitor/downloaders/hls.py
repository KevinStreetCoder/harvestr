# streamonitor/downloaders/hls.py
# Fixed native HLS downloader with rolling playlist and stall detection

import collections
import os
import re
from typing import Any, Callable, Dict, List, Optional
import m3u8
import subprocess
import time
import threading
from urllib.parse import urljoin, urlparse, urlunparse, urlencode, parse_qsl

# Platform-specific imports for file locking
try:
    if os.name == 'nt':
        import msvcrt  # Windows file locking
    else:
        import fcntl   # Unix file locking
except ImportError:
    pass  # File locking not available

from parameters import DEBUG, CONTAINER, FFMPEG_PATH
from streamonitor.bot import Bot, exc_text
from streamonitor.downloaders import spawn_guard
import requests

# Optional VPN-rotation ride-through (see vpn_rotator.in_grace): during a Mullvad
# rotation the tunnel is briefly down, so the playlist writer + ffmpeg watchdog
# skip their aborts and let the SAME capture resume on the new IP instead of
# tearing it down into a fresh file. Safe no-op when rotation isn't active.
try:
    from streamonitor.utils import vpn_rotator as _vpnrot
except Exception:
    _vpnrot = None


def _in_vpn_grace() -> bool:
    try:
        return bool(_vpnrot and _vpnrot.in_grace())
    except Exception:
        return False


TEMP_DIR_NAME = "M3U8_TMP"

# A Windows Application Control / Smart App Control refusal to start ffmpeg
# ([WinError 4551]) is tracked and reported by spawn_guard: one clear ERROR,
# repeated at most every 10 min, launches paused while it lasts.

try:
    from parameters import HLS_TMP_DIR as _HLS_TMP_DIR
except Exception:
    _HLS_TMP_DIR = None


def _get_tmp_root(self: Bot) -> str:
    """Get temporary directory for M3U8 files."""
    if _HLS_TMP_DIR:
        os.makedirs(_HLS_TMP_DIR, exist_ok=True)
        return _HLS_TMP_DIR

    # Try repo root
    try:
        here = os.path.abspath(__file__)
        repo_root = os.path.abspath(os.path.join(here, "..", ".."))
        repo_root = os.path.abspath(os.path.join(repo_root, ".."))
        candidate = os.path.join(repo_root, TEMP_DIR_NAME)
        os.makedirs(candidate, exist_ok=True)
        return candidate
    except Exception:
        pass

    # Try near downloads
    try:
        downloads_parent = os.path.abspath(os.path.join(self.outputFolder, ".."))
        candidate = os.path.join(downloads_parent, TEMP_DIR_NAME)
        os.makedirs(candidate, exist_ok=True)
        return candidate
    except Exception:
        pass

    # Fallback: cwd
    candidate = os.path.join(os.getcwd(), TEMP_DIR_NAME)
    os.makedirs(candidate, exist_ok=True)
    return candidate


def sweep_stale_tmp_dirs(max_age_sec: float = 120.0, logger: Any = None) -> int:
    """Purge idle per-model temp dirs the rolling-playlist writer leaves behind
    when a recording ends (and leftovers from past runs). A dir is stale only when
    its NEWEST file has been idle >= max_age_sec -- active writers rewrite
    rolling.m3u8 every ~1.5s, so live recordings (and VPN grace-window pauses) are
    spared. Returns the count removed. Safe no-op if the temp root is missing."""
    import time as _t
    import shutil as _sh
    root = _HLS_TMP_DIR
    if not root:
        try:
            here = os.path.abspath(__file__)  # .../live_backend/streamonitor/downloaders/hls.py
            root = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(here))), TEMP_DIR_NAME)
        except Exception:
            return 0
    if not os.path.isdir(root):
        return 0
    now = _t.time()
    removed = 0
    try:
        names = os.listdir(root)
    except Exception:
        return 0
    for name in names:
        d = os.path.join(root, name)
        if not os.path.isdir(d):
            continue
        try:
            newest = os.path.getmtime(d)
            try:
                for f in os.listdir(d):
                    m = os.path.getmtime(os.path.join(d, f))
                    if m > newest:
                        newest = m
            except OSError:
                pass
            if (now - newest) >= max_age_sec:
                _sh.rmtree(d, ignore_errors=True)
                if not os.path.isdir(d):
                    removed += 1
        except OSError:
            continue
    if removed and logger is not None:
        try:
            logger.info(f"[live] tmp-sweep removed {removed} stale M3U8_TMP dirs")
        except Exception:
            pass
    return removed


def _abs_with_parent_query(base_url: str, maybe_rel: str) -> str:
    """Make URL absolute and inherit parent query parameters."""
    base = urlparse(base_url)
    base_dir = base._replace(path=(base.path.rsplit("/", 1)[0] + "/"), query="", fragment="")
    absu = maybe_rel if maybe_rel.startswith(("http://", "https://")) else urljoin(urlunparse(base_dir), maybe_rel)
    up = urlparse(absu)

    q_child = dict(parse_qsl(up.query or ""))
    q_parent = dict(parse_qsl(base.query or ""))
    merged = dict(q_parent)
    merged.update(q_child)
    return urlunparse(up._replace(query=urlencode(merged)))


def _rewrite_playlist_abs_and_tokens(base_url: str, playlist_text: str) -> str:
    """Rewrite playlist URIs to absolute with inherited query tokens."""
    out = []
    saw_header = False
    
    for line in playlist_text.splitlines():
        if line.startswith("#EXTM3U"):
            saw_header = True
            out.append(line)
            continue

        if line.startswith("#EXT-X-MAP:"):
            m = re.search(r'URI="([^"]+)"', line)
            if m:
                newu = _abs_with_parent_query(base_url, m.group(1))
                line = re.sub(r'URI="[^"]+"', f'URI="{newu}"', line)
            out.append(line)
            continue

        if line.startswith("#EXT-X-KEY:"):
            m = re.search(r'URI="([^"]+)"', line)
            if m:
                newu = _abs_with_parent_query(base_url, m.group(1))
                line = re.sub(r'URI="[^"]+"', f'URI="{newu}"', line)
            out.append(line)
            continue

        if not line or line.startswith("#"):
            out.append(line)
            continue

        # Segment URI
        out.append(_abs_with_parent_query(base_url, line))

    if not saw_header:
        out.insert(0, "#EXTM3U")
    
    return "\n".join(out) + "\n"


# fMP4 init segments are served to ffmpeg from a local copy (see
# _RollingM3UWriter._localize_init). Kill switch: STRMNTR_HLS_LOCAL_INIT=0.
_LOCAL_INIT = os.environ.get("STRMNTR_HLS_LOCAL_INIT", "1") != "0"
# How ffmpeg gets the init segment (EXT-X-MAP):
#   "local"  a local copy (needs -http_persistent 0, see _ffmpeg_dump_to_ts)
#   "once"   the remote init, listed only until ffmpeg has opened the stream
#            (and for 20 s after the init changes), so ffmpeg doesn't re-fetch
#            it after every playlist reload and can keep its segment
#            connections alive
#   "remote" the remote init in every playlist (the original behaviour)
# "once" is the default: A/B on one live stream, both captures at the same time
# on the loaded link (2026-10-26 18:31): 2 skipped segments / 5.3 % missing with
# "once" vs 9 / 12.9 % with "local" -- a reused connection is much faster than a
# new TLS handshake + TCP slow start for every 2 s segment.
_INIT_MODE = os.environ.get("STRMNTR_HLS_INIT_MODE", "once" if _LOCAL_INIT else "remote")
_RX_MAP_LINE = re.compile(r'^(#EXT-X-MAP:[^\n]*?URI=")([^"]+)(")', re.M)

# Segment prefetch (sites that set bot.hls_prefetch, i.e. StripChat): the writer
# downloads every new segment itself, moments after it is listed, and ffmpeg
# reads local files. StripChat's live playlist holds only 3 segments (~6 s), and
# ffmpeg -- reloading its playlist every ~2 s, re-fetching the init each time and
# opening a new TLS connection per segment on a loaded link -- regularly fell
# more than 6 s behind: "skipping N segments ahead, expired from playlists".
# Measured on 24 finished StripChat recordings (2026-10-26): 481 gaps, 8 % of the
# recorded time missing (35 % in one file).
#
# OFF unless STRMNTR_HLS_PREFETCH=1. On one stream it removed every gap (A/B
# against today's path on the same stream: 0 gaps vs 4 in 2 min). Fleet-wide
# (2026-10-26 17:27, ~50 StripChat captures, link saturated at ~12 MB/s) it did
# far worse than ffmpeg fetching: downloads run inside this one Python process
# next to ~1250 bot threads, fell behind, and 10 captures/min stalled with up to
# 40 % of their segments missing. Needs its own process and load shedding
# (drop stale queued segments, no head-of-line wait) before it can be default.
_PREFETCH = os.environ.get("STRMNTR_HLS_PREFETCH", "0") == "1"
_PREFETCH_WINDOW = 15        # segments kept in the local playlist (~30 s)
_PREFETCH_WORKERS = 2        # parallel downloads per capture
_PREFETCH_DEADLINE = 12.0    # s to get one segment before it is given up
_SEG_EXTS = (".mp4", ".m4s", ".ts", ".aac", ".m4a", ".m4v")

# Longer local playlist (sites that set bot.hls_ext_window): the writer keeps
# listing the last N segments it has seen (remote URLs, ffmpeg still fetches
# them) instead of only the CDN's current window. OFF (0) by default: tried on
# StripChat 2026-10-26 17:48 and it made things worse -- the CDN deletes a
# segment as soon as it leaves the 3-segment playlist, so a lagging ffmpeg spent
# its time on 404s (32 % skipped, 16 "Output stalled" in 5 min, vs ~9 % before).
# Only useful for a CDN that keeps segments past the playlist window.
try:
    _EXT_WINDOW = max(0, int(os.environ.get("STRMNTR_HLS_EXT_WINDOW", "0")))
except ValueError:
    _EXT_WINDOW = 0


class _RollingM3UWriter:
    """
    Periodically polls live media playlist and writes fixed version.
    Thread-safe with proper error handling.
    """
    
    def __init__(self, media_url: str, sess: requests.Session, headers: Dict[str, str], m3u_processor: Optional[Callable[[str], str]], tmp_root: str, model_key: str, poll_sec: float = 1.5, logger: Any = None, bot_instance: Any = None, reauth_cb: Optional[Callable[[], Optional[str]]] = None, audio_url: Optional[str] = None, prefetch: bool = False, ext_window: int = 0, init_mode: Optional[str] = None):
        self.media_url = media_url
        # Separate audio-rendition media playlist (CB cmaf). When set, the writer
        # also mirrors it to rolling_audio.m3u8 and ffmpeg reads a local master
        # that muxes both -> audio is captured. None = audio muxed (SC), single file.
        self.audio_url = audio_url
        # Called (no args) to fetch a FRESH media-playlist URL (new CDN token) when
        # the current one 403s -- lets the recording continue IN-PLACE across the
        # cam CDN's periodic token rotation instead of finalizing the .tmp.ts and
        # starting a new fragment.
        self.reauth_cb = reauth_cb
        self._reauth_used = 0
        self._reauth_since_success = 0
        self.sess = sess
        self.headers = dict(headers or {})
        self.m3u_processor = m3u_processor
        self.poll_sec = poll_sec
        self.logger = logger
        self.bot_instance = bot_instance  # Reference to bot for status checks
        self._stop = threading.Event()
        self._ready = threading.Event()  # NEW: signals first valid playlist
        self._thr = None
        self._error = None
        # When the media sequence last moved forward (read by the ffmpeg
        # watchdog to tell a stream frozen at the source from a stalled capture).
        self.last_advance_at = time.monotonic()
        # Remote EXT-X-MAP URI -> local copy, and recent failures (see _localize_init).
        self._init_local: Dict[str, str] = {}
        self._init_fail: Dict[str, Any] = {}
        self._init_seq = 0
        self._init_missing = False
        self.init_mode = init_mode or _INIT_MODE
        if self.init_mode not in ("local", "once", "remote"):
            self.init_mode = "local"
        self._map_needed = True        # "once": until ffmpeg has opened the stream
        self._map_keep_until = 0.0     # "once": monotonic time to keep listing it
        self._map_last_path = None     # "once": init in use (URL path)
        self._map_ok: Dict[str, str] = {}   # "once": listed init URI -> URI that answers
        # Segment prefetch state (see _PREFETCH). Not with a separate audio
        # rendition: that path mirrors two playlists for ffmpeg as before.
        self.prefetch = bool(prefetch) and _PREFETCH and not audio_url
        self._pf_lock = threading.RLock()
        self._pf_pending: "collections.OrderedDict[int, Dict[str, Any]]" = collections.OrderedDict()
        self._pf_local: "collections.deque" = collections.deque()   # published, in order
        self._pf_lseq: Optional[int] = None    # next LOCAL sequence number
        self._pf_max_seq: Optional[int] = None # highest upstream seq queued
        self._pf_q = None                      # download queue (created on first use)
        self._dl_sess: Optional[requests.Session] = None
        self._pf_trash: List[str] = []         # old segment files still to delete
        self._pf_ended = False                 # upstream sent EXT-X-ENDLIST
        self._pf_header = {"version": "6", "target": "2", "independent": False}
        self.pf_stats: "collections.Counter" = collections.Counter()
        # Extended local window (see _EXT_WINDOW): upstream seq -> segment.
        self.ext_window = int(ext_window or 0) if not audio_url else 0
        self._ext: "collections.OrderedDict[int, Dict[str, Any]]" = collections.OrderedDict()

        # Create unique directory to avoid conflicts between multiple instances
        process_id = os.getpid()
        thread_id = threading.get_ident()
        unique_model_key = f"{model_key}_{process_id}_{thread_id}"
        self.model_dir = os.path.join(tmp_root, unique_model_key)
        os.makedirs(self.model_dir, exist_ok=True)

        # Clean up old files from THIS process only
        for fname in os.listdir(self.model_dir):
            if fname.endswith(".m3u8") or fname.endswith(".part") or \
                    fname.startswith("seg_") or \
                    (fname.startswith("init_") and fname.endswith(".mp4")):
                try:
                    os.remove(os.path.join(self.model_dir, fname))
                except Exception:
                    pass

        self.path = os.path.join(self.model_dir, "rolling.m3u8")
        self.audio_path = os.path.join(self.model_dir, "rolling_audio.m3u8")
        self.master_path = os.path.join(self.model_dir, "master.m3u8")
        # ffmpeg keeps its -i file open for the whole capture, so on Windows
        # rolling.m3u8 can't be os.replace()d while ffmpeg reads it directly, and
        # rewriting it in place leaves it EMPTY for a few ms (measured live: p50
        # 17ms, max 103ms). A reload landing in that window reads an empty
        # playlist -> "[hls] Failed to reload playlist 0" -> ffmpeg exits rc=0
        # -> the bot starts a new file although the stream never stopped. So
        # ffmpeg reads this static one-variant master instead and re-opens
        # rolling.m3u8 only for the few ms of each reload, which lets the writer
        # swap it atomically. Kill switch: STRMNTR_HLS_ATOMIC_PLAYLIST=0.
        self.index_path = os.path.join(self.model_dir, "index.m3u8")
        self.ffmpeg_input = self.path
        if os.environ.get("STRMNTR_HLS_ATOMIC_PLAYLIST", "1") != "0":
            try:
                with open(self.index_path, "w", encoding="utf-8") as f:
                    # ABSOLUTE variant path: ffmpeg resolves a relative variant
                    # against the master's path as a URL, so a '#' anywhere in
                    # model_dir (username or tmp root) would start a fragment and
                    # rolling.m3u8 would be looked up in the wrong directory.
                    f.write("#EXTM3U\n#EXT-X-VERSION:6\n"
                            "#EXT-X-STREAM-INF:BANDWIDTH=5000000\n"
                            + os.path.abspath(self.path) + "\n")
                self.ffmpeg_input = self.index_path
            except Exception:
                pass  # keep today's direct shape rather than a broken input
        if self.audio_url:
            # Placeholder audio playlist so ffmpeg always finds the file even if
            # the first mirror hasn't landed yet; _mirror_audio fills in segments.
            try:
                with open(self.audio_path, "w", encoding="utf-8") as f:
                    f.write("#EXTM3U\n#EXT-X-VERSION:6\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n")
            except Exception:
                pass
            # Static local master muxing the two local rolling playlists. ffmpeg
            # reads this; each rolling file carries absolute (remote) segment URLs
            # that fetch direct (not fingerprint-blocked).
            try:
                with open(self.master_path, "w", encoding="utf-8") as f:
                    f.write('#EXTM3U\n#EXT-X-VERSION:6\n'
                            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="a",DEFAULT=YES,AUTOSELECT=YES,URI="rolling_audio.m3u8"\n'
                            '#EXT-X-STREAM-INF:BANDWIDTH=5000000,AUDIO="aud"\n'
                            'rolling.m3u8\n')
            except Exception:
                pass

    def _write_playlist(self, text: str) -> None:
        """Replace rolling.m3u8 so a concurrent ffmpeg reload never sees it empty."""
        if self.ffmpeg_input == self.path:      # direct-input shape: old behaviour
            with open(self.path, "w", encoding="utf-8") as f:
                f.write(text)
            return
        tmp = self.path + ".part"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        for _ in range(40):          # ffmpeg only holds rolling.m3u8 during a reload
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError:
                time.sleep(0.005)
        with open(self.path, "w", encoding="utf-8") as f:   # still locked: old way
            f.write(text)

    def _finish(self, last_text) -> None:
        """Append EXT-X-ENDLIST so ffmpeg drains what it has and exits rc=0 with a
        finalized file, instead of idling until the 60s watchdog kills it."""
        if self.prefetch:
            # ffmpeg reads the LOCAL list: let downloads in flight land
            # (bounded), then end that list. The remote text is never written.
            end = time.monotonic() + 8.0
            while time.monotonic() < end and not self._stop.is_set():
                with self._pf_lock:
                    busy = any(x.get("state") == "queued" for x in self._pf_pending.values())
                if not busy:
                    break
                time.sleep(0.2)
            self._pf_ended = True
            try:
                self._pf_publish(force=True)
            except Exception:
                pass
            return
        if last_text:
            try:
                self._write_playlist(last_text.rstrip("\n") + "\n#EXT-X-ENDLIST\n")
            except Exception:
                pass
        # Dual-input audio mode: ffmpeg reads rolling_audio.m3u8 as its own -i
        # and, with the writer gone, would reload it until the 60s watchdog.
        # Append-only (never truncates), and only this thread writes the file.
        if self.audio_url:
            try:
                with open(self.audio_path, "r", encoding="utf-8") as fh:
                    a = fh.read()
                if a.strip() and "#EXT-X-ENDLIST" not in a:
                    with open(self.audio_path, "a", encoding="utf-8") as fh:
                        fh.write(("" if a.endswith("\n") else "\n") + "#EXT-X-ENDLIST\n")
            except Exception:
                pass

    def _mirror_audio(self):
        """Fetch the audio media playlist and mirror it to rolling_audio.m3u8.
        Best-effort: a miss just means a brief audio gap; ffmpeg tolerates it."""
        if not self.audio_url:
            return
        try:
            r = self.sess.get(self.audio_url, headers=self.headers, timeout=10)
            if r.status_code != 200:
                return
            txt = r.content.decode("utf-8", errors="ignore")
            if callable(self.m3u_processor):
                txt = self.m3u_processor(txt)
            if "#EXTM3U" not in txt:
                return
            fixed = _rewrite_playlist_abs_and_tokens(self.audio_url, txt)
            if self._stop.is_set():
                return   # stop() may already have removed our files
            with open(self.audio_path, "w", encoding="utf-8") as f:
                f.write(fixed)
        except Exception:
            pass

    def _localize_init(self, text: str) -> str:
        """Point EXT-X-MAP at a local copy of the init segment.

        ffmpeg's HLS demuxer builds a new init-section entry on every playlist
        reload, so it re-requests EXT-X-MAP before the next segment, i.e. about
        every 2 s for a whole capture, and ONE failed request ends the capture
        ("Failed to open an initialization section"). On 2026-10-26 that ended
        121 of 270 StripChat captures in 37 min, 50 of them while the stream
        went on (restarted within a minute, ~18 s lost and a split file each).
        A session's init never changes, so fetch it once and let ffmpeg re-read
        the copy. If the copy can't be made, the remote URI stays: ffmpeg then
        fetches it itself, exactly as before."""
        self._init_missing = False
        if self.init_mode != "local" or "#EXT-X-MAP:" not in text:
            return text

        def _sub(m):
            uri = m.group(2)
            eol = m.string.find("\n", m.start())
            tag_line = m.string[m.start():eol if eol >= 0 else None]
            if "BYTERANGE" in tag_line or not uri.startswith(("http://", "https://")):
                return m.group(0)   # a byte range of a bigger file: leave it to ffmpeg
            local = self._init_local.get(uri) or self._fetch_init(uri)
            if not local:
                self._init_missing = True
            return m.group(1) + local + m.group(3) if local else m.group(0)

        try:
            return _RX_MAP_LINE.sub(_sub, text)
        except Exception:
            return text

    def _fetch_init(self, uri: str) -> Optional[str]:
        now = time.monotonic()
        fails, last = self._init_fail.get(uri, (0, 0.0))
        if fails and now - last < min(2.0 * fails, 10.0):
            return None   # failed moments ago: ffmpeg keeps the remote URI meanwhile
        data, status = b"", None
        for attempt in range(2):
            # A new session's init 404s for its first ~20 s and Cloudflare
            # caches that 404: ask once more past the cache before giving up.
            u = uri if not attempt else uri + ("&" if "?" in uri else "?") + f"_r={int(time.time() * 1000)}"
            try:
                r = self.sess.get(u, headers=self.headers, timeout=(4, 6))
                status = r.status_code
                if status in (200, 206):
                    data = r.content
                    break
                if status != 404:
                    break
            except requests.RequestException as e:
                status = type(e).__name__
                break
        if not data or len(data) > 2 * 1024 * 1024 or b"moov" not in data:
            self._init_fail[uri] = (fails + 1, now)
            if self.logger and not fails:
                self.logger.debug(f"init segment not cached locally ({status}, {len(data)} B); "
                                  f"ffmpeg fetches it itself")
            return None
        if self._stop.is_set():
            return None   # stop() may already have removed our directory
        self._init_seq += 1
        path = os.path.abspath(os.path.join(self.model_dir, f"init_{self._init_seq}.mp4"))
        try:
            with open(path, "wb") as f:
                f.write(data)
        except OSError:
            return None
        # Forward slashes: ffmpeg reads quoted m3u8 attributes with '\' as an
        # escape character, so "C:\Users\..." arrived as "C:Users..." (ENOENT).
        self._init_local[uri] = path.replace("\\", "/")
        self._init_fail.pop(uri, None)
        return self._init_local[uri]

    # ── init listed once ────────────────────────────────────────────────────
    def init_consumed(self) -> None:
        """ffmpeg has opened the stream (read the init): later playlists can
        leave EXT-X-MAP out (init_mode "once")."""
        if self._map_needed:
            self._map_needed = False
            self._map_keep_until = max(self._map_keep_until, time.monotonic() + 4.0)

    def _check_init(self, uri: str) -> Optional[str]:
        """The init URL ffmpeg should use: as listed; with a cache-buster when
        the listed one answers 404 (a new session's init 404s for its first
        ~20 s and Cloudflare caches that); None while neither answers."""
        now = time.monotonic()
        fails, last = self._init_fail.get(uri, (0, 0.0))
        if fails and now - last < min(2.0 * fails, 10.0):
            return None
        for attempt in range(2):
            u = uri if not attempt else uri + ("&" if "?" in uri else "?") + f"_r={int(time.time() * 1000)}"
            try:
                r = self.sess.get(u, headers=self.headers, timeout=(4, 6))
                if r.status_code in (200, 206) and b"moov" in r.content:
                    self._init_fail.pop(uri, None)
                    return u
                if r.status_code != 404:
                    break
            except requests.RequestException:
                break
        self._init_fail[uri] = (fails + 1, now)
        return None

    def _map_once(self, text: str) -> str:
        """init_mode "once": drop EXT-X-MAP once ffmpeg has the init. Without
        it ffmpeg stops re-requesting the init after every reload (which also
        closed its keep-alive connection, so each segment needed a new TLS
        connection) and a session's later inits keep working as before: a
        changed init is listed again for 20 s. While it is listed, it is the
        URL checked to answer (see _check_init)."""
        maps = re.findall(r'#EXT-X-MAP:URI="([^"]+)"', text)
        if not maps:
            return text
        path = urlparse(maps[-1]).path
        now = time.monotonic()
        if path != self._map_last_path:
            if self._map_last_path is not None:
                self._map_keep_until = now + 20.0
            self._map_last_path = path
        if not (self._map_needed or now < self._map_keep_until):
            return re.sub(r"(?m)^#EXT-X-MAP:[^\n]*\n?", "", text)
        for uri in set(maps):
            if uri not in self._map_ok:
                good = self._check_init(uri)
                if good is None:
                    self._init_missing = True
                    continue
                self._map_ok[uri] = good
                if len(self._map_ok) > 50:
                    self._map_ok.pop(next(iter(self._map_ok)))
            if self._map_ok[uri] != uri:
                text = text.replace(f'URI="{uri}"', f'URI="{self._map_ok[uri]}"')
        return text

    # ── segment prefetch ────────────────────────────────────────────────────
    def _pf_parse(self, text: str):
        """[segment dicts] from a playlist whose URIs are absolute (init already
        localized), or None when it uses something not copied here (encryption,
        byte ranges). Each dict: seq, uri, tags (EXTINF/PDT/DISCONTINUITY) and
        init (the EXT-X-MAP URI in force for it)."""
        if "#EXT-X-KEY" in text or "#EXT-X-BYTERANGE" in text:
            return None
        m = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", text)
        first = int(m.group(1)) if m else 0
        segs: List[Dict[str, Any]] = []
        tags: List[str] = []
        init = None
        hdr = self._pf_header
        for ln in text.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            if ln.startswith("#"):
                if ln.startswith("#EXT-X-MAP:"):
                    mm = re.search(r'URI="([^"]+)"', ln)
                    init = mm.group(1) if mm else None
                elif ln.startswith("#EXT-X-VERSION:"):
                    hdr["version"] = ln.split(":", 1)[1].strip() or "6"
                elif ln.startswith("#EXT-X-TARGETDURATION:"):
                    hdr["target"] = ln.split(":", 1)[1].strip() or "2"
                elif ln.startswith("#EXT-X-INDEPENDENT-SEGMENTS"):
                    hdr["independent"] = True
                elif ln.startswith(("#EXTINF", "#EXT-X-PROGRAM-DATE-TIME")) or ln == "#EXT-X-DISCONTINUITY":
                    tags.append(ln)
                continue
            segs.append({"seq": first + len(segs), "uri": ln, "tags": tags, "init": init})
            tags = []
        return segs

    def _pf_ingest(self, text: str) -> bool:
        """Queue every segment not seen before. False = this playlist can't be
        prefetched (the caller records it the old way)."""
        segs = self._pf_parse(text)
        if segs is None:
            return False
        with self._pf_lock:
            if self._pf_max_seq is None:
                # First playlist: start from the newest 2 segments. All ~60
                # captures start at once after a restart, and 3 segments each
                # saturated the link for 10+ s, past the ready timeout.
                segs = segs[-2:]
            for sg in segs:
                if self._pf_max_seq is not None and sg["seq"] <= self._pf_max_seq:
                    continue
                ext = os.path.splitext(urlparse(sg["uri"]).path)[1].lower()
                if ext not in _SEG_EXTS:
                    ext = ".ts"
                sg["path"] = os.path.abspath(os.path.join(
                    self.model_dir, f"seg_{sg['seq']}{ext}")).replace("\\", "/")
                sg["state"] = "queued"
                sg["t"] = time.monotonic()
                self._pf_pending[sg["seq"]] = sg
                self._pf_max_seq = sg["seq"]
                self._pf_queue().put(sg)
            if "#EXT-X-ENDLIST" in text:
                self._pf_ended = True
        return True

    def _pf_queue(self):
        if self._pf_q is None:
            import queue as _queue
            self._pf_q = _queue.Queue()
            ds = requests.Session()
            try:   # same route as the playlist polls (proxy / cookies), own pool
                ds.proxies.update(self.sess.proxies or {})
                ds.cookies.update(self.sess.cookies)
                ds.verify = self.sess.verify
            except Exception:
                pass
            self._dl_sess = ds
            for i in range(_PREFETCH_WORKERS):
                threading.Thread(target=self._pf_worker, name=f"hls-prefetch-{i}",
                                 daemon=True).start()
        return self._pf_q

    def _pf_worker(self) -> None:
        while not self._stop.is_set():
            try:
                sg = self._pf_q.get(timeout=0.5)
            except Exception:
                continue
            ok = self._pf_download(sg)
            with self._pf_lock:
                sg["state"] = "done" if ok else "failed"
            try:
                self._pf_publish()
            except Exception as e:
                if self.logger:
                    self.logger.debug(f"prefetch publish error: {e}")

    def _pf_download(self, sg) -> bool:
        deadline = time.monotonic() + _PREFETCH_DEADLINE
        attempt, why = 0, None
        while not self._stop.is_set() and time.monotonic() < deadline:
            u = sg["uri"]
            if attempt >= 2:   # an error cached at the edge: ask past the cache
                u += ("&" if "?" in u else "?") + f"_r={int(time.time() * 1000)}"
            try:
                left = max(2.0, deadline - time.monotonic())
                r = self._dl_sess.get(u, headers=self.headers, timeout=(min(5.0, left), left))
                if r.status_code in (200, 206) and r.content and r.content[:1] != b"<":
                    if self._stop.is_set():
                        return False
                    tmp = sg["path"] + ".part"
                    with open(tmp, "wb") as f:
                        f.write(r.content)
                    os.replace(tmp, sg["path"])
                    self.pf_stats["segments"] += 1
                    self.pf_stats["bytes"] += len(r.content)
                    if attempt:
                        self.pf_stats["retried"] += 1
                    return True
                why = r.status_code
            except (requests.RequestException, OSError) as e:
                why = type(e).__name__
            attempt += 1
            if self._stop.wait(min(0.5 * attempt, 2.0)):
                break
        if not self._stop.is_set():
            self.pf_stats["failed"] += 1
            sg["why"] = why
            if self.logger:
                self.logger.debug(f"segment {sg['seq']} not downloaded ({why}, {attempt} tries)")
        return False

    def _pf_publish(self, force: bool = False) -> None:
        """Move finished downloads, in order, into the local playlist and write
        it. A segment still downloading holds back the ones after it; one that
        failed is left out (a short gap, like ffmpeg's own skip). force: give up
        on whatever is still in flight (end of capture)."""
        with self._pf_lock:
            changed = False
            now = time.monotonic()
            while self._pf_pending:
                seq, sg = next(iter(self._pf_pending.items()))
                st = sg.get("state")
                if st == "queued" and not force and now - sg["t"] < _PREFETCH_DEADLINE + 15:
                    break
                self._pf_pending.popitem(last=False)
                if st != "done":
                    self.pf_stats["dropped"] += 1
                    continue
                if self._pf_lseq is None:
                    self._pf_lseq = seq
                sg["lseq"] = self._pf_lseq
                self._pf_lseq += 1
                self._pf_local.append(sg)
                changed = True
            while len(self._pf_local) > _PREFETCH_WINDOW:
                self._pf_trash.append(self._pf_local.popleft()["path"])
            if self._pf_trash:
                keep = []
                for fp in self._pf_trash:
                    try:
                        os.unlink(fp)
                    except FileNotFoundError:
                        pass
                    except OSError:
                        keep.append(fp)   # ffmpeg still reading it: next time
                self._pf_trash = keep[-200:]
            end = self._pf_ended and not self._pf_pending
            if not self._pf_local or self._stop.is_set() or not (changed or end):
                return
            text = self._pf_render(end)
            if text == getattr(self, "_pf_last_text", None):
                return
            self._write_playlist(text)
            self._pf_last_text = text
        if not self._ready.is_set():
            self._ready.set()

    def _pf_render(self, end: bool) -> str:
        h = self._pf_header
        out = ["#EXTM3U", f"#EXT-X-VERSION:{h['version']}", f"#EXT-X-TARGETDURATION:{h['target']}"]
        if h["independent"]:
            out.append("#EXT-X-INDEPENDENT-SEGMENTS")
        segs = list(self._pf_local)
        out.append(f"#EXT-X-MEDIA-SEQUENCE:{segs[0]['lseq']}")
        cur = None
        for sg in segs:
            if sg["init"] and sg["init"] != cur:
                cur = sg["init"]
                out.append(f'#EXT-X-MAP:URI="{cur}"')
            tags = sg["tags"]
            if not any(t.startswith("#EXTINF") for t in tags):
                tags = list(tags) + [f"#EXTINF:{h['target']},"]
            out.extend(tags)
            out.append(sg["path"])
        if end:
            out.append("#EXT-X-ENDLIST")
        return "\n".join(out) + "\n"

    # ── extended window ─────────────────────────────────────────────────────
    def _extend(self, text: str) -> str:
        """The playlist to hand ffmpeg: the last `ext_window` consecutive
        segments seen so far (remote URLs, upstream sequence numbers), so a
        segment stays listed after the CDN's short window moved past it."""
        segs = self._pf_parse(text)
        if not segs:
            return text   # encryption / byte ranges / nothing parsed: as is
        for sg in segs:
            self._ext.setdefault(sg["seq"], sg)
        newest = max(self._ext)
        run = [newest]    # newest consecutive run (a hole = never seen: start after it)
        while len(run) < self.ext_window and (run[-1] - 1) in self._ext:
            run.append(run[-1] - 1)
        oldest = run[-1]
        for k in [k for k in self._ext if k < oldest]:
            del self._ext[k]
        h = self._pf_header
        out = ["#EXTM3U", f"#EXT-X-VERSION:{h['version']}", f"#EXT-X-TARGETDURATION:{h['target']}"]
        if h["independent"]:
            out.append("#EXT-X-INDEPENDENT-SEGMENTS")
        out.append(f"#EXT-X-MEDIA-SEQUENCE:{oldest}")
        cur = None
        for k in reversed(run):
            sg = self._ext[k]
            if sg["init"] and sg["init"] != cur:
                cur = sg["init"]
                out.append(f'#EXT-X-MAP:URI="{cur}"')
            tags = sg["tags"]
            if not any(t.startswith("#EXTINF") for t in tags):
                tags = list(tags) + [f"#EXTINF:{h['target']},"]
            out.extend(tags)
            out.append(sg["uri"])
        if "#EXT-X-ENDLIST" in text:
            out.append("#EXT-X-ENDLIST")
        return "\n".join(out) + "\n"

    def start(self):
        self._thr = threading.Thread(target=self._loop, daemon=True)
        self._thr.start()

    def wait_ready(self, timeout=10):
        """Wait for first valid playlist. Returns True if ready, False on timeout
        -- or as soon as the writer thread has given up (403, too many errors),
        instead of sitting out the whole timeout."""
        end = time.monotonic() + timeout
        while not self._ready.wait(0.5):
            if time.monotonic() >= end or (self._thr is not None and not self._thr.is_alive()):
                return self._ready.is_set()
        return True

    # A live playlist advances every target duration (~2 s on StripChat). If the
    # fetches keep succeeding but the media sequence hasn't moved for this long,
    # refetch once on a NEW connection with a cache-busting parameter.
    STUCK_REFRESH_SEC = 3.0   # half StripChat's 3-segment window (was 6: a full window)

    @staticmethod
    def _cache_hdrs(r) -> str:
        try:
            h = r.headers
            return ",".join(f"{k}={h[k]}" for k in ("cf-cache-status", "x-cache", "age", "server") if k in h)
        except Exception:
            return ""

    def _loop(self):
        last_text = None
        last_seq = None
        seq_back = 0
        consecutive_errors = 0
        # Stale-playlist recovery (2026-10-26). Live probes of stalled StripChat
        # captures found the writer's playlist 4-7 segments (8-14 s) BEHIND a
        # fresh fetch of the very same URL, while the stream itself was healthy
        # (master 200, fresh segments 206): the keep-alive connection was being
        # served a stale copy. A stale copy a few segments older was also
        # WRITTEN (only drops > 5 counted as a sequence reset), rewinding
        # ffmpeg's window; and while the window was frozen on a segment the
        # edge had 404'd (Cloudflare caches 404s), ffmpeg retried that one
        # segment until the 60 s watchdog split the recording. Now: an older
        # copy is never written, and a playlist that stops advancing is
        # refetched on a new connection with a cache-buster.
        last_advance = time.monotonic()
        last_refresh = 0.0
        refresh_next = False
        refreshing = False
        stale_seen = 0
        last_init = None
        # Tolerate more transient playlist-fetch blips before giving up. At the
        # 1.5s poll interval this is ~30s of CDN flakiness, so a brief
        # doppiocdn hiccup doesn't tear down an otherwise-live recording.
        max_errors = 20
        
        while not self._stop.is_set():
            try:
                fetch_url = self.media_url
                refreshing = False
                if refresh_next:
                    refresh_next = False
                    refreshing = True
                    try:
                        self.sess.close()   # drop pooled connections: next request reconnects
                    except Exception:
                        pass
                    fetch_url = (fetch_url + ("&" if "?" in fetch_url else "?")
                                 + f"_hv={int(time.time() * 1000)}")
                r = self.sess.get(fetch_url, headers=self.headers, timeout=10)
                
                if r.status_code != 200:
                    consecutive_errors += 1
                    
                    # 403 usually means the playlist TOKEN expired (cam CDNs rotate
                    # it every few minutes), NOT that the show went private. Re-fetch
                    # a fresh token and keep polling the SAME rolling.m3u8 so ffmpeg
                    # records straight through the rotation -> fewer, longer files.
                    # Bounded: if the fresh token ALSO 403s (or no URL) a few times
                    # in a row, the show really is private/offline -> stop.
                    if r.status_code == 403:
                        if self.reauth_cb is not None and self._reauth_since_success < 3:
                            fresh = None
                            try:
                                fresh = self.reauth_cb()
                            except Exception as e:
                                if self.logger:
                                    self.logger.debug(f"token reauth error: {e}")
                            if fresh:
                                if isinstance(fresh, (tuple, list)):
                                    self.media_url = fresh[0]
                                    if len(fresh) > 1 and fresh[1]:
                                        self.audio_url = fresh[1]   # refresh audio token too
                                else:
                                    self.media_url = fresh
                                self._reauth_used += 1
                                self._reauth_since_success += 1  # cleared on next 200
                                if self.logger:
                                    self.logger.debug(f"playlist token refreshed in-place (#{self._reauth_used})")
                                continue  # poll the fresh URL right away
                        # No fresh token -> genuinely private/offline. Confirm + stop.
                        if self.logger:
                            self.logger.debug("Playlist 403 and no fresh token - stopping")
                        if self.bot_instance and hasattr(self.bot_instance, 'getStatus'):
                            try:
                                self.bot_instance.getStatus()
                            except Exception:
                                pass
                        self._error = "Playlist access forbidden (likely private show)"
                        self._finish(last_text)
                        break
                    
                    if self.logger and consecutive_errors <= 3:
                        self.logger.debug(f"Playlist fetch returned {r.status_code}")

                    if consecutive_errors >= max_errors and not _in_vpn_grace():
                        self._error = f"Too many failed fetches ({consecutive_errors})"
                        self._finish(last_text)
                        break
                    
                    time.sleep(self.poll_sec)
                    continue
                
                # Reset error counter on success
                consecutive_errors = 0
                self._reauth_since_success = 0  # a good fetch clears the reauth budget
                self._mirror_audio()             # keep rolling_audio.m3u8 fresh (no-op if muxed)

                txt = r.content.decode("utf-8", errors="ignore")
                
                # Apply custom processor
                if callable(self.m3u_processor):
                    txt = self.m3u_processor(txt)
                
                # Validate it's actually a playlist
                if not txt.strip() or "#EXTM3U" not in txt:
                    if self.logger:
                        self.logger.debug("Invalid playlist format")
                    time.sleep(self.poll_sec)
                    continue
                
                # Check for segments (basic validation)
                has_segments = any(
                    line and not line.startswith("#") 
                    for line in txt.splitlines()
                )
                
                if not has_segments:
                    if self.logger and not self._ready.is_set():
                        self.logger.warning("Playlist has no segments yet")
                    time.sleep(self.poll_sec)
                    continue
                
                # Fix URLs
                fixed = _rewrite_playlist_abs_and_tokens(self.media_url, txt)

                # Upstream restarted the stream (media sequence went backwards,
                # new init). ffmpeg would wait for sequence numbers above the old
                # one and sit silent until the 60s watchdog. End this file now so
                # the bot opens a new one on the new session. Two polls in a row,
                # so one stale CDN-edge response can't end a healthy capture.
                m_seq = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", fixed)
                seq = int(m_seq.group(1)) if m_seq else None
                # Same fMP4 init segment as the playlist already written = same
                # broadcast session, where the sequence can't really go back: a
                # lower number is a stale copy (seen 7 segments behind), not the
                # restart the branch below ends the file for.
                m_init = re.search(r'#EXT-X-MAP:URI="([^"]+)"', fixed)
                same_session = bool(m_init and last_init and m_init.group(1) == last_init)
                if seq is not None and last_seq is not None and seq + 5 < last_seq and last_text \
                        and not same_session:
                    seq_back += 1
                    if seq_back >= 2:
                        self._finish(last_text)
                        self._error = f"media sequence reset {last_seq} -> {seq}"
                        break
                    self._stop.wait(self.poll_sec)
                    continue
                seq_back = 0
                now_m = time.monotonic()
                if seq is not None and last_seq is not None and seq < last_seq:
                    # Older than what ffmpeg already has: a stale CDN copy.
                    stale_seen += 1
                    if stale_seen == 1 and self.logger:
                        self.logger.info(f"Stale playlist copy ignored: seq {seq} < {last_seq} "
                                         f"[{self._cache_hdrs(r)}]")
                    if now_m - last_advance > self.STUCK_REFRESH_SEC and \
                            now_m - last_refresh > self.STUCK_REFRESH_SEC:
                        refresh_next = True
                        last_refresh = now_m
                    self._stop.wait(self.poll_sec)
                    continue
                if seq is not None and (last_seq is None or seq > last_seq):
                    if refreshing and last_seq is not None and self.logger:
                        self.logger.info(f"Playlist unstuck by a fresh fetch: seq {last_seq} -> {seq}")
                    last_advance = now_m
                    self.last_advance_at = now_m
                elif seq is not None and now_m - last_advance > self.STUCK_REFRESH_SEC and \
                        now_m - last_refresh > self.STUCK_REFRESH_SEC:
                    # Fetches succeed but the sequence is frozen: maybe a stale edge.
                    refresh_next = True
                    last_refresh = now_m
                    if self.logger:
                        self.logger.debug(f"Playlist stuck at seq {seq} for {now_m - last_advance:.0f}s "
                                          f"[{self._cache_hdrs(r)}] - refetching on a new connection")
                if seq is not None:
                    last_seq = seq

                # m_init/last_init above keep the REMOTE init URI (session check).
                fixed = self._localize_init(fixed)
                if self.init_mode == "once":
                    fixed = self._map_once(fixed)

                if self.ext_window and not self.prefetch:
                    fixed = self._extend(fixed)

                if self.prefetch and not self._pf_local and not self._pf_pending \
                        and self._pf_parse(fixed) is None:
                    self.prefetch = False   # encrypted / byte ranges: the old way
                    if self.logger:
                        self.logger.debug("segment prefetch off for this stream (EXT-X-KEY/BYTERANGE)")
                if self.prefetch:
                    if self._stop.is_set():
                        break
                    if self._pf_ingest(fixed):
                        last_text = fixed   # the session-reset check only needs "had one"
                        last_init = m_init.group(1) if m_init else None
                    self._pf_publish()      # releases failures stuck at the head
                elif self._init_missing and last_text is None:
                    # The capture hasn't started and its init segment isn't
                    # downloadable yet (a session that just began): starting
                    # ffmpeg now only ends in "Failed to open an initialization
                    # section" (6 such alerts in 25 min). Keep polling; ready
                    # follows as soon as the init can be fetched.
                    pass
                # Write if changed
                elif fixed != last_text:
                    if self._stop.is_set():
                        break   # stop() may already have removed our directory
                    try:
                        self._write_playlist(fixed)
                        last_text = fixed
                        last_init = m_init.group(1) if m_init else None
                    except Exception as e:
                        if self.logger:
                            self.logger.warning(f"Failed to write playlist: {e}")
                        # Continue anyway - don't break the loop
                    
                    # Signal ready on first valid write
                    if not self._ready.is_set():
                        self._ready.set()
            
            except requests.RequestException as e:
                consecutive_errors += 1
                if self.logger and consecutive_errors <= 3:
                    self.logger.debug(f"Playlist fetch error: {e}")

                if consecutive_errors >= max_errors and not _in_vpn_grace():
                    self._error = f"Network errors: {e}"
                    self._finish(last_text)
                    break
            
            except Exception as e:
                if self.logger:
                    self.logger.error(f"Unexpected writer error: {e}")
                self._error = str(e)
                break
            
            self._stop.wait(self.poll_sec)

    def stop(self):
        self._stop.set()
        if self._thr:
            try:
                self._thr.join(timeout=3.0)
            except Exception:
                pass
        
        # Clean up our files
        try:
            if os.path.exists(self.path):
                os.unlink(self.path)
        except Exception:
            pass
        try:
            if os.path.exists(self.index_path):
                os.unlink(self.index_path)
        except Exception:
            pass
        try:
            pp = self.path + ".part"
            if os.path.exists(pp):
                os.unlink(pp)
        except Exception:
            pass
        for p in (self.audio_path, self.master_path):   # dual-audio scratch
            try:
                if os.path.exists(p):
                    os.unlink(p)
            except Exception:
                pass
        for p in list(self._init_local.values()):        # local init copies
            try:
                if os.path.exists(p):
                    os.unlink(p)
            except Exception:
                pass
        if self._dl_sess is not None:
            try:
                self._dl_sess.close()
            except Exception:
                pass
        if self.prefetch or self._pf_q is not None:      # prefetched segments
            try:
                for fname in os.listdir(self.model_dir):
                    if fname.startswith("seg_"):
                        try:
                            os.unlink(os.path.join(self.model_dir, fname))
                        except Exception:
                            pass
            except Exception:
                pass
        
        # Remove empty dir
        try:
            if not os.listdir(self.model_dir):
                os.rmdir(self.model_dir)
        except Exception:
            pass


def _playlist_has_segments(path: str) -> bool:
    """True if `path` is an m3u8 carrying at least one real segment URI.

    The writer pre-creates rolling_audio.m3u8 as a header-only placeholder, so
    existence and non-zero size both lie about whether there is audio to mux.
    """
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return any(ln.strip() and not ln.startswith("#") for ln in f)
    except OSError:
        return False


def _capture_fail_log(self: Bot, msg: str) -> None:
    """Log a capture attempt that produced nothing usable.

    WARNING per attempt, ERROR on the attempt that escalates (3rd in a row on
    the default backoff). These are almost always the model -- the show went
    private or ended between the playlist fetch and the first segment -- and
    the run loop's own escalation line is INFO, so a real "ffmpeg never
    writes" breakage still reaches the ERROR log through this escalation."""
    _thr = getattr(self, "_dl_fail_threshold", lambda: 3)()
    (self.logger.error if getattr(self, "_consec_dl_fail", 0) >= _thr - 1
     else self.logger.warning)(msg)


def _format_bytes(size: int) -> str:
    """Convert bytes to human readable format."""
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if size < 1024.0:
            if unit == 'B':
                return f"{size:,.0f} {unit}"
            else:
                return f"{size:,.1f} {unit}"
        size /= 1024.0
    return f"{size:,.1f} PB"


def getVideoNativeHLS(self: Bot, url: str, filename: str,  m3u_processor: Optional[Callable[[str], str]] = None) -> bool:
    """
    Robust HLS capture that writes to .tmp.ts for post-processing.
    NO RENAME - file stays as .tmp.ts for external post-processing.
    """
    # A model that just left public yields an empty/None URL (getVideoUrl
    # returns no URL when room_status != public). Don't fetch '' -> that logged
    # "Fetch failed: Invalid URL ''" at ERROR; it's an expected transition.
    if not url:
        self.logger.debug("No stream URL (model left public) - skipping capture")
        return False
    self._ffmpeg_spawn_blocked = False
    if spawn_guard.blocked():
        # Windows is refusing to start ffmpeg (see spawn_guard): starting the
        # playlist writer would only poll the CDN for a capture that can't run.
        self._ffmpeg_spawn_blocked = True
        self.logger.debug("ffmpeg is blocked by Windows Application Control - skipping capture")
        return False
    self.stopDownloadFlag = False
    writer_ref = {"w": None}
    ffmpeg_proc_ref = {"p": None}

    def _stop_both():
        self.stopDownloadFlag = True
        try:
            if ffmpeg_proc_ref["p"] is not None:
                ffmpeg_proc_ref["p"].terminate()
        except Exception:
            pass
        try:
            if writer_ref["w"] is not None:
                writer_ref["w"].stop()
        except Exception:
            pass

    self.stopDownload = _stop_both

    # CRITICAL: Always write to .tmp.ts - NO RENAME, leave for post-processing
    base_name = os.path.splitext(filename)[0]
    output_path = base_name + '.tmp.ts'
    self._current_output = output_path  # for live write-speed measurement
    out_dir = os.path.dirname(output_path)
    os.makedirs(out_dir, exist_ok=True)

    # Headers
    headers = dict(self.headers or {})
    headers.setdefault("User-Agent", "Mozilla/5.0")
    headers.setdefault("Accept", "*/*")
    headers.setdefault("Connection", "keep-alive")

    # Session (not curl_cffi for thread safety)
    sess = requests.Session()
    # Only route the PLAYLIST fetches through the proxy when capture_via_proxy is
    # set. Chaturbate keeps it False: its playlist/segments (mmcdn edge) are NOT
    # Cloudflare-gated -- only the chaturbate.com ajax is, and the bot's session
    # still proxies that. Routing 1000s of 1.5s playlist polls through one
    # residential exit overloads it (ProxyError / multi-second latency), which
    # stalled CB capture. Playlist + segments go DIRECT; tokens are not IP-bound
    # (verified: ajax-via-proxy + playlist/segment-via-direct both 200).
    if getattr(self, 'proxy', None) and getattr(self, 'capture_via_proxy', True):
        sess.proxies.update({'http': self.proxy, 'https': self.proxy})
    if self.cookies:
        try:
            if isinstance(self.cookies, dict):
                for k, v in self.cookies.items():
                    sess.cookies.set(k, v)
            else:
                for c in self.cookies:
                    sess.cookies.set(getattr(c, "name", ""), getattr(c, "value", ""))
        except Exception:
            pass

    def fetch_text(u):
        try:
            r = sess.get(u, headers=headers, timeout=10)
            if r.status_code != 200:
                return None, r.status_code
            return r.content.decode("utf-8", errors="ignore"), 200
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout,
                requests.exceptions.ChunkedEncodingError) as e:
            # The network, not the stream (reset, timeout, DNS): the run loop
            # retries. At ERROR, one VPN reconnect put a line per active capture
            # into the error log (26 at once on 2026-10-10 15:21).
            self.logger.warning(f"Fetch failed: {exc_text(e)}")
            return None, 0
        except Exception as e:
            self.logger.error(f"Fetch failed: {exc_text(e)}")
            return None, 0

    # Resolve master
    text0, code0 = fetch_text(url)
    if text0 is None and (code0 in (403, 404, 410) or callable(m3u_processor)):
        # 403/404/410: the show went private or ended (a CDN master can keep
        # answering 200 after that, so the bot still got a URL). ffmpeg on the
        # same URL only re-requests it ~6x over ~26s and then trips the 30s
        # "No data" watchdog -- it never produced a recording this way. With an
        # m3u_processor (StripChat's mouflon) direct ffmpeg can't even decode the
        # segment URIs. Nothing to record: let the run loop own the retry.
        self.logger.debug(f"Playlist fetch {code0} - not starting ffmpeg")
        try:
            sess.close()
        except Exception:
            pass
        return False
    if text0 is None:
        self.logger.debug(f"Master fetch failed ({code0}), trying direct FFmpeg")
        ok = _ffmpeg_dump_to_ts(self, url, headers, output_path, ffmpeg_proc_ref)
        try:
            sess.close()
        except Exception:
            pass
        return bool(ok)

    if callable(m3u_processor):
        text0 = m3u_processor(text0)

    try:
        pl0 = m3u8.loads(text0)
    except Exception:
        pl0 = None

    def _pick_video_audio(pl, base):
        """From a parsed master, return (video_media_url, audio_media_url). audio is
        None when muxed (no separate EXT-X-MEDIA:TYPE=AUDIO). CB's cmaf/LL-HLS splits
        them, so without this we'd capture video-only -> silent recordings."""
        v, a = base, None
        pls = getattr(pl, "playlists", []) or []
        if getattr(pl, "is_variant", False) and pls:
            best = max(pls, key=lambda p: (getattr(p.stream_info, "bandwidth", 0) or 0))
            v = best.uri if best.uri.startswith(("http://", "https://")) else urljoin(base, best.uri)
            grp = getattr(best.stream_info, "audio", None)
            for m in (getattr(pl, "media", []) or []):
                if getattr(m, "type", "") == "AUDIO" and getattr(m, "uri", None) and \
                        (grp is None or getattr(m, "group_id", None) == grp):
                    a = m.uri if m.uri.startswith(("http://", "https://")) else urljoin(base, m.uri)
                    break
        return v, a

    # Select best video variant + detect a SEPARATE audio rendition.
    #
    # OPT-IN (STRMNTR_CB_AUDIO=1), DEFAULT OFF — CB records video-only.
    #
    # Two separate attempts at muxing CB's separate audio rendition have now
    # been reverted after breaking recording outright on the live fleet:
    #
    #  1. bf0700a — local master with an EXT-X-MEDIA audio group.
    #  2. this flag's brief default-ON — audio playlist as a SECOND ffmpeg -i.
    #
    # Attempt 2 passes against synthetic HLS (verified video+audio out, and
    # graceful video-only fallback when the audio playlist has no segments),
    # but on real Chaturbate streams every capture failed with "Output file
    # does not exist" while StripChat recorded normally on the same run. The
    # likely reason the '?' on -map 1:a:0? doesn't save it: '?' makes the
    # STREAM optional, not the INPUT — if the second input itself fails to
    # open (expired segment token, playlist momentarily empty/403), ffmpeg
    # aborts the whole process, and CB's audio playlist carries its own
    # short-lived token that expires independently of the video one.
    #
    # A silent recording beats no recording, so the default stays OFF until
    # that is solved against a live CB stream. The dual-playlist machinery
    # below is intact and correct for the cases it does handle — set
    # STRMNTR_CB_AUDIO=1 to work on it, and check that CB models actually
    # produce files (not just that a captured file has an audio stream).
    _audio_enabled = os.environ.get("STRMNTR_CB_AUDIO") == "1"
    audio_url = None
    if getattr(pl0, "is_variant", False):
        url, _aud = _pick_video_audio(pl0, url)
        if _aud and _audio_enabled:
            audio_url = _aud
            self.logger.debug("separate audio rendition -> dual-playlist capture (audio+video)")

    # Fetch media playlist
    text1, code1 = fetch_text(url)
    if text1 is None and (code1 in (403, 404, 410) or callable(m3u_processor)):
        self.logger.debug(f"Media playlist fetch {code1} - not starting ffmpeg")
        try:
            sess.close()
        except Exception:
            pass
        return False
    if text1 is None:
        self.logger.debug(f"Media fetch failed ({code1}), trying direct FFmpeg")
        ok = _ffmpeg_dump_to_ts(self, url, headers, output_path, ffmpeg_proc_ref)
        try:
            sess.close()
        except Exception:
            pass
        return bool(ok)

    if callable(m3u_processor):
        text1 = m3u_processor(text1)

    def _resolve_media_url():
        """Re-fetch a fresh stream URL from the bot and resolve it to the media
        playlist URL (same steps as the initial resolution above). Lets the writer
        refresh an expired CDN token WITHOUT ending the recording. Returns the
        media URL, or None if the model is no longer public (-> writer stops)."""
        try:
            fresh = self.getVideoUrl()
        except Exception:
            fresh = None
        if not fresh:
            return None
        t, _c = fetch_text(fresh)
        if t is None:
            return None
        if callable(m3u_processor):
            t = m3u_processor(t)
        try:
            p = m3u8.loads(t)
        except Exception:
            p = None
        if getattr(p, "is_variant", False):
            v, a = _pick_video_audio(p, fresh)
            # Only refresh audio when audio muxing is enabled; otherwise return the
            # bare video URL so the writer never flips into dual-playlist on re-auth.
            return (v, a) if _audio_enabled else v
        return fresh

    # Start writer (dual-playlist when a separate audio rendition exists)
    tmp_root = _get_tmp_root(self)
    model_key = f"[{getattr(self, 'siteslug', 'SITE')}]{self.username}"
    writer = _RollingM3UWriter(
        media_url=url, sess=sess, headers=headers, m3u_processor=m3u_processor,
        tmp_root=tmp_root, model_key=model_key, poll_sec=1.5, logger=self.logger,
        bot_instance=self, reauth_cb=_resolve_media_url, audio_url=audio_url,
        prefetch=getattr(self, "hls_prefetch", False),
        ext_window=_EXT_WINDOW if getattr(self, "hls_ext_window", False) else 0,
    )
    writer.start()
    writer_ref["w"] = writer

    # CRITICAL FIX: Wait for valid playlist with segments. With prefetch the
    # first segment must be DOWNLOADED first, which right after a restart (all
    # captures starting together on a saturated link) took 13+ s: allow the
    # same 30 s that ffmpeg's no-data watchdog would have given it.
    if not writer.wait_ready(timeout=30 if writer.prefetch else 25):
        if getattr(writer, "_init_missing", False) and writer._thr is not None and writer._thr.is_alive():
            # The model's stream (re)started moments ago and its init segment
            # isn't served yet: the stream's state, not a recorder fault. The
            # run loop retries shortly (and still escalates if it persists).
            self.logger.info("Stream session just (re)started: its init segment isn't "
                             "downloadable yet - retrying shortly")
        else:
            _capture_fail_log(self, "Playlist writer failed to produce valid playlist")
        try:
            writer.stop()
        except Exception:
            pass
        try:
            sess.close()
        except Exception:
            pass
        return False

    # Video always comes from the rolling video playlist. When a separate audio
    # rendition was captured, hand its rolling playlist over as a SECOND input
    # rather than via a local master with an audio group (see bf0700a).
    ff_audio = None
    if audio_url:
        # Non-zero size isn't enough: the writer pre-creates a HEADER-ONLY
        # placeholder so ffmpeg always finds the file, and that placeholder is
        # ~90 bytes of #EXT tags with no segments. Require a real segment line.
        if _playlist_has_segments(writer.audio_path):
            ff_audio = writer.audio_path
        else:
            # Mirror never landed — record video-only rather than fail outright.
            self.logger.warning("audio playlist has no segments yet; recording video-only")
    self._last_hls_end_reason = None
    self._hls_writer = writer   # lets the watchdog see whether the source froze
    try:
        ok = _ffmpeg_dump_to_ts(self, writer.ffmpeg_input, headers, output_path, ffmpeg_proc_ref,
                                local_m3u=True, audio_path=ff_audio)
    finally:
        self._hls_writer = None

    # Cleanup
    try:
        writer.stop()
    except Exception:
        pass
    try:
        self._last_hls_pf_stats = dict(writer.pf_stats) if writer.prefetch else {}
    except Exception:
        self._last_hls_pf_stats = {}
    self._last_hls_writer_error = getattr(writer, "_error", None)
    try:
        sess.close()
    except Exception:
        pass

    # Validate output (.tmp.ts file - no rename)
    try:
        if not os.path.exists(output_path) and getattr(self, "_ffmpeg_spawn_blocked", False):
            # ffmpeg never started (Application Control); spawn_guard has
            # already reported it -- don't add a misleading per-model warning.
            return False
        if not os.path.exists(output_path):
            # Usually a restart right after a capture ended, or the show going
            # private between the playlist fetch and the first segment (43 of 93
            # recorded fine on the very next try).
            _d = getattr(self, "_last_hls_stderr_digest", "")
            _capture_fail_log(self, "Output file does not exist"
                              + (f" [ffmpeg: {_d}]" if _d else ""))
            return False
        
        size = os.path.getsize(output_path)
        if size == 0:
            _capture_fail_log(self, "Output file is empty")
            # Same no-delete policy as the rest of the recordings tree.
            from streamonitor.bot import _may_delete
            if _may_delete(output_path, self.logger, "empty capture"):
                os.remove(output_path)
            return False
        
        if size < 1024:  # Less than 1KB is suspicious
            self.logger.warning(f"Output file is very small ({_format_bytes(size)})")
        
        _why = getattr(self, "_last_hls_end_reason", None)
        _notes = []
        _pf = getattr(self, "_last_hls_pf_stats", None) or {}
        if _pf.get("dropped"):
            _notes.append(f"{_pf['dropped']} of {_pf.get('segments', 0) + _pf['dropped']} segments "
                          f"could not be downloaded")
        _sk = getattr(self, "_last_hls_skipped", 0)
        if _sk:
            _notes.append(f"ffmpeg skipped {_sk} segments")
        _we = getattr(self, "_last_hls_writer_error", None)
        if _we:
            _notes.append(f"playlist: {_we}")
        self.logger.info(f"Captured {_format_bytes(size)} to {os.path.basename(output_path)}"
                         + (f" (ffmpeg: {_why})" if _why else "")
                         + (f" [{'; '.join(_notes)}]" if _notes else ""))
        return bool(ok) or (size > 0)
    
    except Exception as e:
        self.logger.error(f"Output validation failed: {e}")
        return False


_END_REASON_MAX_AGE = 15.0   # s: a give-up line older than this was a recovered blip

# ffmpeg stderr lines worth summarising when a capture is aborted or ends empty:
# they say WHY segments failed (404 = gone, 403 = auth, timeouts = network),
# which "Output stalled 60s" / "Output file does not exist" alone never did.
_DIGEST_KEYS = ("HTTP error", "Server returned", "Failed to open", "Failed to reload",
                "timed out", "Connection", "I/O error", "Invalid data", "failed too many",
                "expired from playlists")
_DIGEST_NORM = (
    (re.compile(r" @ (?:0x)?[0-9a-fA-F]+\]"), "]"),         # [hls @ 000001d1ac9e1d40] -> [hls]
    (re.compile(r"(segment|playlist) \d+"), r"\1 N"),
    (re.compile(r"https?://\S+"), "<url>"),
)


def _stderr_digest(lines, top: int = 3) -> str:
    """'[https] HTTP error 404 Not Found x9; [hls] Failed to open segment N of
    playlist N x9' from the last ffmpeg stderr lines (empty if nothing notable)."""
    counts = collections.Counter()
    for ln in lines:
        if not any(k in ln for k in _DIGEST_KEYS):
            continue
        t = ln.strip()
        for rx, sub in _DIGEST_NORM:
            t = rx.sub(sub, t)
        counts[t[:110]] += 1
    return "; ".join(f"{k} x{n}" if n > 1 else k for k, n in counts.most_common(top))


# Full context of each aborted capture (ffmpeg log with timestamps, its progress
# lines, the local playlist it was reading) so silent "Output stalled" aborts can
# be diagnosed from the file instead of by reproducing them. One block per
# abort; the file rotates to .1 at 5 MB.
_STALL_DIAG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "logs", "hls-stalls.log")
_STALL_DIAG_MAX = 5 * 1024 * 1024
_stall_diag_lock = threading.Lock()
_RX_RELOAD = re.compile(r"Opening '[^']*(\.m3u8|[\\/]init_\d+\.mp4)' for reading")
_RX_SIZE = re.compile(r"size=\s*(\d+)\s*(KiB|kB|MiB|MB|B)?")
_RX_TIME = re.compile(r"time=\s*(\S+)")


def _progress_span(prog_hist) -> str:
    """'size 12345->12345KiB, time 00:01:02.33->00:01:02.33' across the kept
    progress lines (ffmpeg's own view of the output), or ''."""
    try:
        items = list(prog_hist)
        if len(items) < 2:
            return ""
        a, b = items[0][1], items[-1][1]
        sa, sb = _RX_SIZE.search(a), _RX_SIZE.search(b)
        ta, tb = _RX_TIME.search(a), _RX_TIME.search(b)
        out = []
        if sa and sb:
            out.append(f"size {sa.group(1)}->{sb.group(1)}{sb.group(2) or ''}")
        if ta and tb:
            out.append(f"time {ta.group(1)}->{tb.group(1)}")
        return f"{', '.join(out)} over {int(items[-1][0] - items[0][0])}s" if out else ""
    except Exception:
        return ""


def _ffmpeg_activity(recent, window: float) -> str:
    """'2 segment opens, 57 playlist reloads, last line 1s ago' for the last
    `window` seconds of ffmpeg's (non-progress) log."""
    try:
        now = time.monotonic()
        seg = rel = 0
        last_t = None
        for t, _w, ln in list(recent):
            last_t = t
            if t < now - window or "Opening '" not in ln:
                continue
            m = _RX_RELOAD.search(ln)
            if m:
                rel += m.group(1) == ".m3u8"   # local init re-reads are not counted
            else:
                seg += 1
        age = f"{int(now - last_t)}s ago" if last_t is not None else "none"
        return f"{seg} segment opens, {rel} playlist reloads, last log line {age}"
    except Exception:
        return ""


def _write_stall_diag(bot, kind: str, out_path: str, recent, prog_hist, writer) -> None:
    try:
        parts = [f"===== {time.strftime('%Y-%m-%d %H:%M:%S')} {kind} "
                 f"[{getattr(bot, 'siteslug', '?')}] {getattr(bot, 'username', '?')} "
                 f"-> {os.path.basename(out_path)}"]
        try:
            parts.append(f"output size now: {os.path.getsize(out_path)} bytes")
        except OSError:
            pass
        if writer is not None:
            now = time.monotonic()
            parts.append(f"writer: seq last advanced {now - getattr(writer, 'last_advance_at', now):.0f}s ago, "
                         f"error={getattr(writer, '_error', None)!r}, alive={bool(writer._thr and writer._thr.is_alive())}")
            if getattr(writer, "prefetch", False):
                try:
                    with writer._pf_lock:
                        pend = [(k, v.get("state"), round(now - v.get("t", now)), v.get("why"))
                                for k, v in list(writer._pf_pending.items())[:6]]
                    parts.append(f"prefetch: stats={dict(writer.pf_stats)} pending={pend} "
                                 f"local={len(writer._pf_local)}")
                except Exception:
                    pass
            try:
                with open(writer.path, encoding="utf-8", errors="replace") as fh:
                    pl = fh.read()
                parts.append(f"local playlist ({os.path.basename(writer.path)}):")
                parts.extend("  " + ln[:260] for ln in pl.splitlines()[:40])
            except Exception as e:
                parts.append(f"local playlist: <{e}>")
        parts.append("ffmpeg progress (~5 s apart):")
        parts.extend(f"  {w} {ln[:200]}" for _t, w, ln in [(i[0], i[2], i[1]) for i in list(prog_hist)])
        parts.append("ffmpeg log (playlist reloads collapsed):")
        run = None   # [first_wall, last_wall, count] of consecutive reload lines
        for _t, w, ln in list(recent):
            if _RX_RELOAD.search(ln):
                if run is None:
                    run = [w, w, 0]
                run[1] = w
                run[2] += 1
                continue
            if run is not None:
                parts.append(f"  {run[0]}-{run[1]} ({run[2]} playlist reloads)")
                run = None
            parts.append(f"  {w} {ln[:260]}")
        if run is not None:
            parts.append(f"  {run[0]}-{run[1]} ({run[2]} playlist reloads)")
        blob = "\n".join(parts) + "\n"
        with _stall_diag_lock:
            try:
                if os.path.getsize(_STALL_DIAG_PATH) > _STALL_DIAG_MAX:
                    os.replace(_STALL_DIAG_PATH, _STALL_DIAG_PATH + ".1")
            except OSError:
                pass
            with open(_STALL_DIAG_PATH, "a", encoding="utf-8") as fh:
                fh.write(blob)
    except Exception:
        pass   # diagnostics must never break a capture


def _ffmpeg_dump_to_ts(self: Bot, url_or_path: str, headers: Dict[str, str], out_path: str, proc_ref: Dict[str, Optional[subprocess.Popen]], local_m3u=False, audio_path: Optional[str] = None, http_persistent: Optional[bool] = None) -> bool:
    """
    Fixed FFmpeg runner with proper flags and stall detection.

    `audio_path` — optional SECOND playlist carrying the audio rendition. When
    given, ffmpeg muxes video from `url_or_path` and audio from `audio_path` as
    two separate inputs (see the input section for why that beats a local
    master with an audio group).
    """
    # Build headers
    hdrs = {
        "User-Agent": headers.get("User-Agent", "Mozilla/5.0"),
        "Accept": headers.get("Accept", "*/*"),
        "Connection": headers.get("Connection", "keep-alive"),
        "Accept-Language": headers.get("Accept-Language", "en-US,en;q=0.9"),
    }
    if "Cookie" in headers:
        hdrs["Cookie"] = headers["Cookie"]
    hdr_blob = "\r\n".join(f"{k}: {v}" for k, v in hdrs.items()) + "\r\n"

    # Base command - FIXED FLAGS (CRITICAL: All fflags combined into ONE argument)
    cmd = [
        FFMPEG_PATH,
        "-hide_banner", "-loglevel", "info", "-nostdin",
        # Resilient live capture: ignore broken DTS, generate PTS, discard
        # corrupt packets. '+nobuffer' was REMOVED — for archival recording we
        # want ffmpeg to buffer; nobuffer made capture hypersensitive to
        # doppiocdn keepalive jitter so ffmpeg exited early, which the bot loop
        # turned into many tiny restart files.
        "-fflags", "+igndts+genpts+discardcorrupt",
        "-probesize", "4M",
        "-analyzeduration", "10000000",  # 10 seconds
    ]

    is_remote = str(url_or_path).startswith(("http://", "https://"))
    # Options that must be repeated for EACH -i (they're per-input, not global).
    # -protocol_whitelist is a per-INPUT option: in the base cmd it only reached
    # input #0, so the local rolling_audio.m3u8 (2nd -i) fell back to the file
    # protocol's default 'file,crypto,data' and every https segment was refused.
    _per_input: List[str] = ["-protocol_whitelist", "file,http,https,tcp,tls,crypto,pipe"]

    # HTTP *protocol* options only apply when the INPUT itself is an http(s)
    # URL. Our local rolling .m3u8 (local_m3u=True) is opened via the file
    # protocol, so passing these there makes ffmpeg abort at input-open with
    # "Option headers not found". Only add them for a genuinely remote input.
    if is_remote:
        _per_input.extend([
            "-headers", hdr_blob,
            "-rw_timeout", "30000000",       # 30s I/O timeout (was 5s)
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_on_network_error", "1",
            "-reconnect_on_http_error", "4xx,5xx",
            "-reconnect_at_eof", "1",
            "-reconnect_delay_max", "30",    # was 10
        ])
    else:
        # -rw_timeout is a generic URLContext option: unlike -headers/-reconnect
        # it is accepted for the local playlist, and the HLS demuxer copies it
        # onto every segment/init request. Without it a segment fetch whose TCP
        # path dies mid-request (VPN/CDN blip) blocks forever and only the 60s
        # watchdog ends the capture. 15s of zero I/O >> a 2s segment's fetch.
        _per_input.extend(["-rw_timeout", "15000000"])

    # HLS *demuxer* options apply whether the playlist is remote or our local
    # rolling file — the demuxer fetches the (remote doppiocdn) segments
    # itself. -max_reload (default 3) is what used to end StripChat shows after
    # a few seconds: every failed segment open counts as a reload pass, and
    # past the limit the demuxer returns EOF. -m3u8_hold_counters lets ffmpeg
    # tolerate a briefly-stalled playlist, then still finalize cleanly once the
    # model genuinely goes offline.
    #
    # -seg_max_retry: a failed segment is re-requested back to back, with no
    # delay, then skipped. 100 (the old value) turned one 404 -- Cloudflare
    # caches 404s, so every retry gets the same answer -- into a long stall:
    # the retries also count toward -max_reload / -m3u8_hold_counters, so the
    # capture either hit the 60 s watchdog ("Output stalled ... HTTP error 404")
    # or ended with "Failed to open segment N" (26 of 355 StripChat captures on
    # 2026-10-26). StripChat's playlist only holds 3 segments (~6 s), so the
    # stream had moved on by then anyway. A few retries ride out a dropped
    # connection; after that a 2 s gap beats a split recording.
    _per_input.extend([
        "-live_start_index", "-3",       # start from last 3 segments
        "-max_reload", "100",            # keep reloading the playlist
        "-seg_max_retry", "3",           # a few quick retries, then skip the segment
        "-m3u8_hold_counters", "60",     # tolerate a stalled playlist, then finalize on true offline
    ])
    if http_persistent is None:
        _w0 = getattr(self, "_hls_writer", None)
        http_persistent = not (local_m3u and getattr(_w0, "init_mode", _INIT_MODE) == "local")
    if not http_persistent:
        # Required with the writer's LOCAL init copy (_localize_init): with
        # persistent connections the demuxer keeps the finished segment's HTTP
        # connection in the same slot it opens the init from, and opening a
        # local file there would overwrite it without closing it -- one leaked
        # TLS connection per playlist reload. It saves nothing anyway: the
        # demuxer re-reads the init after each reload and closes that
        # connection afterwards, so most segments already get a new one.
        _per_input.extend(["-http_persistent", "0"])

    # Input(s). When the site splits audio into its own rendition (Chaturbate
    # cmaf/LL-HLS), give ffmpeg TWO independent inputs rather than one local
    # master with an EXT-X-MEDIA audio group. Measured across full / sparse /
    # empty audio playlists: the local-master shape writes a 0-byte file with NO
    # streams as soon as the audio rendition has no segments yet, while two
    # inputs keep producing a full recording (with audio when it's there, video
    # alone when it isn't). That 0-byte case is what took CB recording down and
    # got audio disabled in bf0700a.
    cmd.extend(_per_input)
    cmd.extend(["-i", url_or_path])
    if audio_path:
        cmd.extend(_per_input)
        cmd.extend(["-i", audio_path])
        # '?' on the audio map is load-bearing: if the audio rendition turns out
        # to be empty at open time, ffmpeg degrades to video-only instead of
        # aborting. Measured on the local-master shape, an empty audio playlist
        # produced a 0-byte file with NO streams at all; here the same input
        # still yields a full video recording.
        cmd.extend(["-map", "0:v:0", "-map", "1:a:0?", "-dn", "-sn"])
    else:
        cmd.extend(["-map", "0:v:0?", "-map", "0:a?", "-dn", "-sn"])

    if audio_path:
        # Video copied, audio RE-ENCODED. This is the part an earlier attempt
        # here got wrong by using "-c copy" for both.
        #
        # The audio rendition is a separate CMAF stream whose timestamps do not
        # line up with the video's. Copying preserves that skew, which shows up
        # as audio drifting out of sync -- and can leave ffmpeg unable to
        # interleave at all, producing nothing. Decoding and re-encoding puts
        # audio back on a clean timeline derived from the muxer's clock.
        # Matches the fix the upstream community converged on for CB
        # (lossless1024/StreaMonitor#346, vnm03's cb-audio-fix branch).
        cmd.extend(["-c:v", "copy", "-c:a", "aac", "-b:a", "192k"])
    else:
        # Single muxed input: copy both, no re-encode needed.
        cmd.extend(["-c", "copy"])

    # Timestamp handling for live streams
    cmd.extend([
        "-avoid_negative_ts", "make_zero",
        "-muxpreload", "0",
        "-muxdelay", "0",
        # ffmpeg's own default (10s) rather than 0. Measurement showed 0 was NOT
        # what broke CB audio (identical output either way across full/sparse/
        # empty audio) -- the input shape was. But 0 documents as "buffer until
        # every stream has a packet, however far apart", which is unbounded
        # memory if a stream really does go silent for a long stretch, so there
        # is no reason to keep it.
        "-max_interleave_delta", "10000000",
        "-f", "mpegts",
        out_path,
    ])

    # Log command
    if DEBUG:
        try:
            dbg_cmd = " ".join(_shlex_quote(c) for c in cmd)
            self.debug(f"FFmpeg CMD: {dbg_cmd}")
        except Exception:
            pass

    # Spawn
    startupinfo = None
    creationflags = 0
    if os.name == "nt":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        try:
            creationflags = subprocess.CREATE_NO_WINDOW
        except Exception:
            creationflags = 0

    # capture_via_proxy=False (Chaturbate): the writer already fetched the
    # fingerprint-blocked playlist via the proxy, but the SEGMENTS aren't IP-
    # bound and ffmpeg can't use an AUTHENTICATED proxy via http_proxy env -- so
    # let ffmpeg pull segments DIRECT (fast, unlimited exit) while only the
    # Cloudflare-gated ajax + playlist went through the proxy. Verified: chunklist
    # via proxy + segment via direct exit both return 200.
    _proxy = getattr(self, 'proxy', None) if getattr(self, 'capture_via_proxy', True) else None
    _env = {**os.environ, 'http_proxy': _proxy, 'https_proxy': _proxy,
            'HTTP_PROXY': _proxy, 'HTTPS_PROXY': _proxy} if _proxy else None
    if not spawn_guard.acquire_launch():
        # Windows refused ffmpeg moments ago and a probe is pending/held off.
        self._ffmpeg_spawn_blocked = True
        return False
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            # ffmpeg writes UTF-8; the cp1252 locale codec raised on one
            # undecodable byte and stopped the stderr drain.
            text=True, encoding="utf-8", errors="replace",
            bufsize=1,
            startupinfo=startupinfo,
            creationflags=creationflags,
            env=_env,
        )
    except OSError as e:
        if spawn_guard.is_block(e):
            # Windows Application Control / Smart App Control: nothing that
            # needs ffmpeg can record until it is allowed (see spawn_guard).
            self._ffmpeg_spawn_blocked = True
            spawn_guard.note_block(e, self.logger, FFMPEG_PATH)
        else:
            spawn_guard.release_probe()
            self.logger.error(f"ffmpeg failed to launch: {e} (ffmpeg={FFMPEG_PATH!r})")
        return False
    except BaseException:
        spawn_guard.release_probe()   # never leave a probe slot held
        raise
    spawn_guard.note_ok(self.logger)
    proc_ref["p"] = proc

    # Watchdog: bound the recording by TIME, not retry count. A model can be
    # "online" yet yield no real stream (ghost / still connecting / just
    # ended); with seg_max_retry high, ffmpeg would otherwise retry dead
    # segments for many minutes, holding a 0-byte file AND a recording slot.
    # The watchdog aborts ffmpeg when:
    #   - no bytes at all within NO_DATA_GRACE   -> ghost/offline, give up fast
    #   - had data, then no growth for STALL_MAX -> stalled, give up
    # This is what makes a high seg_max_retry safe: real transient hiccups
    # recover (bytes keep flowing) while dead streams die quickly. (The old
    # stderr stall-check never fired — it compared now-last_output right after
    # setting last_output — and `for line in proc.stderr` blocks on a silent
    # hang, so nothing bounded these.)
    NO_DATA_GRACE = 30
    # Last NON-progress stderr lines as (monotonic, HH:MM:SS, line) for abort
    # diagnostics. ffmpeg 7 prints a progress line every 0.5 s even while no
    # data arrives; kept in this window they pushed out every error older than
    # ~15 s, so a stall that began with a failed segment 40 s before the abort
    # was logged with no cause at all.
    _recent = collections.deque(maxlen=150)
    _prog_hist = collections.deque(maxlen=16)   # (monotonic, line, HH:MM:SS), ~5 s apart
    self._last_hls_stderr_digest = ""
    _io = {"prog_at": 0.0, "skipped": 0, "seg_opens": 0, "seg_fails": 0}
    self._last_hls_skipped = 0

    def _digest_now() -> str:
        # Never let a diagnostic stop the watchdog from aborting ffmpeg.
        try:
            return _stderr_digest([ln for _t, _w, ln in list(_recent)])
        except Exception:
            return ""
    STALL_MAX = 60
    _wd_stop = threading.Event()

    # Downloading-but-not-writing: after a segment arrives cut short (dropped
    # connection) the MP4 demuxer inside ffmpeg loses its place in the stream
    # and discards everything after it while ffmpeg keeps fetching segments.
    # Measured: nothing written for the full 60 s while 12-20 segments were
    # opened. A live stream writes something for every segment, so segment
    # downloads with no output growth means this ffmpeg can't recover.
    #
    # Tightened from 20 s / 5 segments: the old gate often didn't trip until
    # ~45-50 s (5 segments only accrue that slowly on a flaky edge), and every
    # one of those seconds is lost capture -- the restart then resyncs to the
    # live edge (-live_start_index) and recovers. 3 segments opened with zero
    # bytes written across 15 s is already an unambiguous desync (a healthy
    # stream grows the file for every segment, so no-growth never reaches 15 s),
    # so ending here is safe and loses ~30 s less per event.
    DESYNC_SEC, DESYNC_SEGMENTS = 15, 3

    def _watchdog():
        start = time.monotonic()
        last_sz = 0
        last_growth = start
        opens_at_growth = fails_at_growth = 0
        while not _wd_stop.wait(5):
            # Ride through a VPN rotation: the tunnel is briefly down. Skip the
            # abort AND push the stall timers forward, so the gap isn't counted
            # and the stream gets a FULL fresh window to resume on the new IP
            # after grace ends -- otherwise a stream that wedged on the bounce
            # would abort the instant grace expires (the split we saw in testing).
            if _in_vpn_grace():
                start = time.monotonic()
                last_growth = time.monotonic()
                opens_at_growth, fails_at_growth = _io["seg_opens"], _io["seg_fails"]
                continue
            try:
                sz = os.path.getsize(out_path) if os.path.exists(out_path) else 0
            except Exception:
                sz = last_sz
            now = time.monotonic()
            if sz > last_sz:
                last_sz = sz
                last_growth = now
                opens_at_growth, fails_at_growth = _io["seg_opens"], _io["seg_fails"]
            if last_sz > 0 and (now - last_growth) >= DESYNC_SEC:
                _fails = _io["seg_fails"] - fails_at_growth
                _ok = _io["seg_opens"] - opens_at_growth - _fails
                _end = None
                if _ok >= DESYNC_SEGMENTS:
                    _end = ("warning", f"ffmpeg downloaded {_ok} segments in {int(now - last_growth)}s but "
                                       f"wrote nothing (stream data out of step after a dropped segment) "
                                       f"- ending this file", "desync")
                elif _fails >= 6:
                    # Segments answer 404 (or keep failing) and ffmpeg skips them:
                    # nothing more will come from this URL.
                    _w = getattr(self, "_hls_writer", None)
                    _frz = (now - getattr(_w, "last_advance_at", now)) if _w is not None else 0
                    if _frz >= 15:
                        _end = ("info", f"Stream stopped at the source (playlist not advancing for "
                                        f"{int(_frz)}s, its last segments fail) - ending capture", None)
                    else:
                        _d = _digest_now()
                        _end = ("warning", f"Segments not downloadable for {int(now - last_growth)}s"
                                           + (f" [ffmpeg: {_d}]" if _d else "") + " - ending this file",
                                "seg-fail")
                if _end:
                    getattr(self.logger, _end[0])(_end[1])
                    if _end[2]:
                        _write_stall_diag(self, _end[2], out_path, _recent, _prog_hist,
                                          getattr(self, "_hls_writer", None))
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    return
            if last_sz == 0 and (now - start) > NO_DATA_GRACE:
                _d = _digest_now()
                self.logger.warning(f"No data within {NO_DATA_GRACE}s - aborting (likely offline/ghost stream)"
                                    + (f" [ffmpeg: {_d}]" if _d else ""))
                _write_stall_diag(self, "no-data", out_path, _recent, _prog_hist,
                                  getattr(self, "_hls_writer", None))
                try:
                    proc.terminate()
                except Exception:
                    pass
                return
            if last_sz > 0 and (now - last_growth) > STALL_MAX:
                _d = _digest_now()
                # The writer re-fetches a stuck playlist on a fresh connection
                # every 6 s; if it STILL hasn't advanced for (almost) the whole
                # stall, the broadcast froze at the source (model-side) and this
                # is not a recorder fault: INFO, not an alert. Otherwise it is.
                _w = getattr(self, "_hls_writer", None)
                _frozen = (now - getattr(_w, "last_advance_at", now)) if _w is not None else None
                if _frozen is not None and _frozen >= STALL_MAX - 10:
                    self.logger.info(f"Stream frozen at the source (playlist not advancing for "
                                     f"{int(_frozen)}s) - ending capture"
                                     + (f" [ffmpeg: {_d}]" if _d else ""))
                else:
                    _act = _ffmpeg_activity(_recent, STALL_MAX)
                    _span = _progress_span(_prog_hist)
                    self.logger.warning(f"Output stalled {STALL_MAX}s - aborting"
                                        + (" [playlist still advancing]" if _frozen is not None else "")
                                        + (f" [ffmpeg: {_d}]" if _d else "")
                                        + (f" [ffmpeg last {STALL_MAX}s: {_act}]" if _act else "")
                                        + (f" [ffmpeg progress: {_span}]" if _span else ""))
                    _write_stall_diag(self, "stall", out_path, _recent, _prog_hist, _w)
                try:
                    proc.terminate()
                except Exception:
                    pass
                return

    _wd_thread = threading.Thread(target=_watchdog, daemon=True)
    _wd_thread.start()

    # Drain stderr (for logging only; the watchdog above owns stall/abort).
    end_reason = None
    end_at = 0.0
    try:
        for line in proc.stderr:
            line = (line or "").rstrip("\r\n")
            if not line:
                continue
            _t_line = time.monotonic()
            if "time=" in line and "speed=" in line:
                # Progress line (every 0.5 s in ffmpeg 7): keep one per ~5 s
                # for diagnostics; it carries nothing else to act on.
                if _t_line - _io["prog_at"] >= 5:
                    _io["prog_at"] = _t_line
                    _prog_hist.append((_t_line, " ".join(line.split()), time.strftime("%H:%M:%S")))
                continue
            _recent.append((_t_line, time.strftime("%H:%M:%S"), line))
            if "Opening 'http" in line:
                _io["seg_opens"] += 1
            elif "Failed to open segment" in line:
                _io["seg_fails"] += 1
            elif line.startswith("Input #0"):
                _w1 = getattr(self, "_hls_writer", None)
                if _w1 is not None and hasattr(_w1, "init_consumed"):
                    _w1.init_consumed()
            if line.startswith("[out#") and ("Terminating thread with return code" in line
                                             or "Task finished with error code" in line):
                # ffmpeg 7 runs the muxer in its own thread: when it fails
                # ("Error muxing a packet ... Invalid data", e.g. the stream's
                # encoder restarted with new parameters) nothing is written any
                # more, but the process keeps downloading until the 60 s
                # watchdog. End the file now; the bot starts a fresh one.
                if not _io.get("out_dead"):
                    _io["out_dead"] = True
                    end_reason = "output stopped: " + line.split("] ", 1)[-1][:120]
                    end_at = time.monotonic()
                    self.logger.warning(f"ffmpeg stopped writing ({line.split('] ', 1)[-1][:100]}) "
                                        f"- ending this file")
                    _write_stall_diag(self, "output-died", out_path, _recent, _prog_hist,
                                      getattr(self, "_hls_writer", None))
                    try:
                        proc.terminate()
                    except Exception:
                        pass
            if "segments ahead, expired from playlists" in line:
                _m_sk = re.search(r"skipping (\d+) segments", line)
                _io["skipped"] += int(_m_sk.group(1)) if _m_sk else 1
            elif "failed too many times, skipping" in line:
                _io["skipped"] += 1
            # Remember the last demuxer give-up line so an ffmpeg that ends on its
            # own ("natural" end) can be attributed next to the Captured line.
            if ("Failed to reload playlist" in line or "failed too many times" in line
                    or "Failed to open an initialization section" in line
                    or "Failed to open segment" in line):
                end_reason = line.strip()[:160]
                end_at = time.monotonic()
            if DEBUG:
                self.logger.debug(f"[ffmpeg] {line}")
            low = line.lower()
            if "invalid" in low or "error" in low:
                if "No such" in line or "failed" in line:
                    # ffmpeg surfaces transient, self-recovering HLS hiccups on
                    # stderr ("keepalive request failed ... retrying with new
                    # connection", segment I/O errors it retries). These do NOT
                    # fail the capture (the watchdog/writer own that), so they're
                    # benign edge churn -- log at DEBUG, not ERROR, so they stop
                    # reading as a flood of [CB]/[SC] errors. Genuine non-retry
                    # failures still surface at ERROR.
                    if any(k in low for k in ("retry", "keepalive", "reconnect",
                                              "connection to", "connection reset",
                                              "timed out", "timeout", "broken pipe",
                                              "end of file")):
                        # Transient CDN drops ffmpeg recovers from via -reconnect
                        # (e.g. "Connection to tcp://edgeNN-rtm... failed"); the
                        # recording keeps going (seen: 144 MB captured right after
                        # one). Real persistent failures still surface via the
                        # stall watchdog + the run-loop 3-strike, so this is debug.
                        self.logger.debug(f"[ffmpeg] transient: {line}")
                    else:
                        self.logger.error(f"FFmpeg error: {line}")
    except Exception:
        pass

    rc = proc.wait()
    _wd_stop.set()
    proc_ref["p"] = None
    self._last_hls_stderr_digest = _digest_now()
    self._last_hls_skipped = _io["skipped"]
    # Only a give-up line from the last 15 s explains the end: an older one was
    # a blip ffmpeg recovered from, and a deliberate stop is not an ffmpeg end.
    self._last_hls_end_reason = (
        end_reason if end_reason and not getattr(self, "stopDownloadFlag", False)
        and time.monotonic() - end_at <= _END_REASON_MAX_AGE else None)
    
    try:
        proc.stderr.close()
    except Exception:
        pass

    # Validate output
    try:
        if os.path.exists(out_path):
            size = os.path.getsize(out_path)
            return (rc == 0) or (size > 0)
    except Exception:
        pass
    
    return rc == 0


def StopBot(self: Bot, proc: subprocess.Popen = None):
    """Legacy stop function for compatibility."""
    if proc is not None:
        try:
            proc.terminate()
        except Exception:
            pass
    self.recording = False
    self.stopDownload = None


def _shlex_quote(s: str) -> str:
    """Simple shell quoting for logging."""
    if re.match(r'^[a-zA-Z0-9._/\-+=:@%,\\]+$', s):
        return s
    return "'" + s.replace("'", "'\"'\"'") + "'"