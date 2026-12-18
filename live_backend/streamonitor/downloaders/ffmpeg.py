# streamonitor/downloaders/ffmpeg.py
# Fixed FFmpeg HLS downloader with adaptive stall detection

import os
import sys
import time
import subprocess
import signal
import re
import queue
import threading
import collections
from shlex import quote as shlex_quote
from typing import TYPE_CHECKING

import requests.cookies
from parameters import DEBUG, SEGMENT_TIME, CONTAINER, FFMPEG_PATH, FFMPEG_READRATE
from .ffsettings import FFSettings
from . import spawn_guard

# Optional VPN-rotation ride-through. When the Mullvad exit is mid-rotation the
# tunnel is briefly down, so every Mullvad-routed recording sees a gap. We skip
# the Python stall/no-data aborts during that window and let ffmpeg's own
# -reconnect resume the SAME file on the new IP, rather than killing it and
# starting a new file. Safe no-op when rotation isn't configured/active.
try:
    from streamonitor.utils import vpn_rotator as _vpnrot
except Exception:
    _vpnrot = None


def _in_vpn_grace() -> bool:
    try:
        return bool(_vpnrot and _vpnrot.in_grace())
    except Exception:
        return False


if TYPE_CHECKING:
    from streamonitor.bot import Bot


# ── ffmpeg exit codes ────────────────────────────────────────────────────────
# On Windows ffmpeg's negative AVERROR return value arrives as an unsigned
# 32-bit number, so the log said "Abnormal exit code 3199971767" -- unreadable
# without a calculator. Name the common ones.
def _mktag(a, b, c, d) -> int:
    o = lambda x: x if isinstance(x, int) else ord(x)
    return o(a) | (o(b) << 8) | (o(c) << 16) | (o(d) << 24)


_RC_NAMES = {
    -_mktag(0xF8, '4', '0', '0'): "HTTP 400 Bad Request",
    -_mktag(0xF8, '4', '0', '1'): "HTTP 401 Unauthorized",
    -_mktag(0xF8, '4', '0', '3'): "HTTP 403 Forbidden",
    -_mktag(0xF8, '4', '0', '4'): "HTTP 404 Not Found",
    -_mktag(0xF8, '4', 'X', 'X'): "HTTP 4xx",
    -_mktag(0xF8, '5', 'X', 'X'): "HTTP 5xx",
    -_mktag('I', 'N', 'D', 'A'): "invalid data (not a playable stream, e.g. a private-show error page)",
    -_mktag('E', 'O', 'F', ' '): "end of file",
    -_mktag('E', 'X', 'I', 'T'): "exit requested",
    -5: "I/O error (EIO; on Windows ffmpeg builds that use GnuTLS this is "
        "often an HTTPS certificate check failing -- upstream #373)",
    -22: "invalid argument (EINVAL)",
    0xC000013A - (1 << 32): "terminated (console closed / Ctrl+C)",
}
# Socket errno values differ between the Windows CRT and Linux.
_RC_NAMES.update({-138: "connection timed out", -110: "host unreachable",
                  -107: "connection refused", -108: "connection reset"}
                 if sys.platform == 'win32' else
                 {-110: "connection timed out", -113: "host unreachable",
                  -111: "connection refused", -104: "connection reset"})


# Exit codes meaning the stream URL itself is gone (see the abnormal-exit branch).
_RC_URL_GONE = {
    -_mktag(0xF8, '4', '0', '3'): "warning",   # private show / token rejected
    -_mktag(0xF8, '4', '0', '4'): "info",      # show ended
    -_mktag(0xF8, '4', 'X', 'X'): "warning",   # 401/410/429...
}


def describe_ffmpeg_rc(rc) -> str:
    """'3199971767 (invalid data ...)' for a raw ffmpeg return code."""
    try:
        r = int(rc)
    except (TypeError, ValueError):
        return str(rc)
    signed = r - (1 << 32) if r > 0x7FFFFFFF else r
    name = _RC_NAMES.get(signed)
    return f"{rc} ({name})" if name else str(rc)


# ── ffmpeg build / TLS backend ───────────────────────────────────────────────
_BUILD_INFO = None
_BUILD_LOCK = threading.Lock()


def ffmpeg_build_info(logger=None) -> dict:
    """Version line + TLS backend of the ffmpeg in use, probed once.

    Logged once so a support question can be answered from the log. On
    Windows a GnuTLS build is called out: those builds fail the HTTPS
    certificate check on some cam CDNs, and Cam4 captures then die at once
    with return code 4294967291 (EIO) -- upstream #373, fixed there by
    switching to a build that uses Windows' own TLS (Schannel)."""
    global _BUILD_INFO
    with _BUILD_LOCK:
        if _BUILD_INFO is not None:
            return _BUILD_INFO
        info = {"version": "", "tls": "unknown"}
        try:
            out = subprocess.check_output(
                [FFMPEG_PATH, '-hide_banner', '-version'],
                stderr=subprocess.STDOUT, timeout=10, text=True, errors='replace',
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            info["version"] = (out.splitlines() or [""])[0].strip()
            for tls in ("schannel", "openssl", "gnutls", "mbedtls", "securetransport"):
                if f"--enable-{tls}" in out:
                    info["tls"] = tls
                    break
        except Exception as e:
            info["version"] = f"unavailable ({type(e).__name__}: {e})"
            if spawn_guard.is_block(e):
                # Windows Application Control / Smart App Control refused it:
                # say so at ERROR right at boot (live-errors.log + UI alerts).
                info["blocked"] = True
                spawn_guard.note_block(e, logger, FFMPEG_PATH)
        else:
            spawn_guard.note_ok(logger)
        _BUILD_INFO = info
    if logger is not None:
        try:
            logger.info(f"ffmpeg: {info['version'] or '?'} (TLS: {info['tls']})")
            if sys.platform == 'win32' and info["tls"] == "gnutls":
                logger.warning(
                    "This ffmpeg build uses GnuTLS. On Windows such builds fail "
                    "HTTPS certificate checks on some CDNs (Cam4 captures exit "
                    "4294967291, upstream issue #373); if that happens, install "
                    "an ffmpeg build that uses Schannel.")
        except Exception:
            pass
    return info


def getVideoFfmpeg(self: 'Bot', url, filename: str) -> bool:
    """
    Live HLS recorder with adaptive stall detection.
    Writes using CONTAINER from parameters (recommended: 'mkv' for safety).
    Returns True on overall success, False otherwise.
    """
    
    # Get format settings based on CONTAINER
    fmt = FFSettings.get_format_settings(CONTAINER)
    MUX = CONTAINER.lower().strip() if CONTAINER else 'mkv'
    if MUX not in ('ts', 'mkv', 'mp4'):
        MUX = 'mkv'
    
    EXT_SINGLE = fmt['ext']
    SEGMENT_FMT = fmt['segment_format']
    
    # Cache FFmpeg HLS capabilities
    if not getattr(self, '_hls_help_cache', ""):
        # Only a real answer is cached. A refused (Smart App Control) or
        # timed-out probe used to cache "" for the life of the bot, which made
        # hls_supports() false for every option until Harvestr restarted.
        if spawn_guard.blocked():
            return False   # Windows is refusing ffmpeg right now (see spawn_guard)
        try:
            self._hls_help_cache = subprocess.check_output(
                [FFMPEG_PATH, '-hide_banner', '-h', 'demuxer=hls'],
                stderr=subprocess.STDOUT, timeout=5, text=True, errors='replace',
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)
            )
        except OSError as e:
            if spawn_guard.is_block(e):
                spawn_guard.note_block(e, self.logger, FFMPEG_PATH)
                return False
            self._hls_help_cache = ""
        except Exception:
            self._hls_help_cache = ""
    
    def hls_supports(opt):
        return opt in self._hls_help_cache
    
    # Stopper for graceful shutdown
    class _Stopper:
        def __init__(self):
            self.stop = False
        def pls_stop(self):
            self.stop = True
    
    stopping = _Stopper()
    self.stopDownload = stopping.pls_stop
    
    # Regex patterns for parsing FFmpeg output
    time_pattern = re.compile(r"time=(\d+):(\d+):(\d+)(?:\.(\d+))?")
    speed_pattern = re.compile(r"speed=\s*([0-9.]+)x")
    lag_pattern = re.compile(r"after a lag of ([0-9.]+)s")
    skip_pattern = re.compile(r"skipping\s+\d+\s+segments ahead")
    
    # Playlist change tracking
    last_playlist_id = None
    # A site may hand us (video_url, audio_url) when audio is a separate
    # rendition. Everything below treats `url` as the video playlist.
    _audio_url = None
    if isinstance(url, (tuple, list)):
        url, _audio_url = (list(url) + [None, None])[:2]

    last_playlist_change = time.monotonic()
    
    # Some CDNs issue a SINGLE-USE playlist token: probing the URL consumes it
    # and ffmpeg, the next consumer, then gets 403. Those bots set
    # playlist_probe = False and rely on the no-data watchdog instead.
    _probe_allowed = (FFSettings.PLAYLIST_PROBE_ENABLED
                      and getattr(self, "playlist_probe", True))
    if _probe_allowed:
        import requests as _req
        
        def probe_playlist():
            nonlocal last_playlist_id, last_playlist_change
            try:
                r = _req.get(
                    url,
                    headers={"User-Agent": self.headers.get('User-Agent', 'Mozilla/5.0')},
                    timeout=5,
                    verify=False
                )
                if r.status_code != 200:
                    return
                
                txt = r.text
                pid = None
                
                # Try to get media sequence number
                for line in txt.splitlines():
                    if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                        pid = "SEQ:" + line.split(":", 1)[1].strip()
                        break
                
                # Fallback to last segment filename
                if pid is None:
                    for line in reversed(txt.splitlines()):
                        if line and not line.startswith("#"):
                            pid = "SEG:" + line.strip()
                            break
                
                if pid and pid != last_playlist_id:
                    last_playlist_id = pid
                    last_playlist_change = time.monotonic()
            except Exception:
                pass
        
        probe_playlist()
    else:
        def probe_playlist():
            pass
    
    def playlist_stale():
        return (time.monotonic() - last_playlist_change) > FFSettings.PLAYLIST_STALE_THRESHOLD_SEC
    
    def _compose_headers():
        """Extract and format headers for FFmpeg."""
        try:
            hdrs = dict(self.headers or {})
        except Exception:
            hdrs = {}
        
        ua = hdrs.pop("User-Agent", None)
        header_lines = ""
        
        for k, v in hdrs.items():
            if not k or v is None:
                continue
            header_lines += f"{k}: {v}\r\n"
        
        return ua or "Mozilla/5.0", header_lines
    
    def _compose_cookies():
        """Extract and format cookies for FFmpeg."""
        if isinstance(self.cookies, requests.cookies.RequestsCookieJar):
            parts = []
            for c in self.cookies:
                parts.append(f"{c.name}={c.value}")
            if parts:
                return ";".join(parts)  # No space after semicolon for RFC compliance
        elif isinstance(self.cookies, dict):
            parts = [f"{k}={v}" for k, v in self.cookies.items()]
            if parts:
                return ";".join(parts)
        return None
    
    def build_cmd():
        """Build FFmpeg command with all necessary parameters."""
        ua, extra_headers = _compose_headers()
        # -nostdin: ffmpeg must never stop to ask "Overwrite? [y/N]" on the
        # console -- nobody answers, and the monitor below used to sit in
        # readline() forever with the bot parked as "recording" a 0-byte file.
        cmd = [FFMPEG_PATH, '-hide_banner', '-nostdin', '-loglevel', 'info', '-user_agent', ua]
        
        if FFMPEG_READRATE:
            cmd.insert(1, '-re')
        
        if extra_headers:
            cmd.extend(['-headers', extra_headers])
        
        ck = _compose_cookies()
        if ck:
            cmd.extend(['-cookies', ck])
        
        # Timeout settings
        # Per-bot socket/read timeout. The 5s default is fine for CDNs that
        # push segments steadily, but a low-latency HLS edge can pause longer
        # than that between segments, and ffmpeg then gives up before writing
        # anything. Bots on such a CDN raise it via ffmpeg_timeout_sec.
        _tmo = getattr(self, "ffmpeg_timeout_sec", None)
        _rw_sec = _tmo if _tmo else FFSettings.RW_TIMEOUT_SEC
        _sock_sec = _tmo if _tmo else FFSettings.SOCKET_TIMEOUT_SEC
        rw_us = str(int(_rw_sec * 1_000_000))
        sock_us = str(int(_sock_sec * 1_000_000))
        cmd.extend([
            '-timeout', sock_us,
            '-rw_timeout', rw_us,
            '-reconnect', '1',
            '-reconnect_streamed', '1',
            '-reconnect_on_network_error', '1',
            '-reconnect_on_http_error', '4xx,5xx',
            '-reconnect_delay_max', str(FFSettings.RECONNECT_DELAY_MAX)
        ])
        # -reconnect_at_eof treats the normal EOF of every (small) HLS playlist
        # load as a dropped connection: 0+1+3+7s of reconnect sleeps per load,
        # three loads at open -> first bytes at ~49s on BongaCams, past the 45s
        # no-data abort. The HLS demuxer reloads playlists itself, so this only
        # helps a progressive (non-HLS) body; a bot that needs it opts in.
        if getattr(self, 'ffmpeg_reconnect_at_eof', False):
            cmd.extend(['-reconnect_at_eof', '1'])

        # HLS-specific options
        if FFSettings.LIVE_LAST_SEGMENTS is not None and hls_supports('live_start_index'):
            cmd.extend(['-live_start_index', f'-{FFSettings.LIVE_LAST_SEGMENTS}'])
        if hls_supports('max_reload'):
            cmd.extend(['-max_reload', '30'])
        if hls_supports('seg_max_retry'):
            cmd.extend(['-seg_max_retry', '30'])
        if hls_supports('m3u8_hold_counters'):
            cmd.extend(['-m3u8_hold_counters', '30'])
        
        # FFmpeg flags - CRITICAL FIX: Combine all fflags into ONE argument
        fflags_parts = []
        # nobuffer is per-bot overridable. Bisected against a live Chaturbate
        # stream: with nobuffer the capture writes 0 bytes and dies; without
        # it the same command yields audio+video. hls.py removed it for the
        # same reason -- it makes capture hypersensitive to CDN keepalive
        # jitter so ffmpeg exits before writing anything.
        if FFSettings.ENABLE_FFLAGS_NOBUFFER and getattr(self, "ffmpeg_nobuffer", True):
            fflags_parts.append('nobuffer')
        if FFSettings.ENABLE_FFLAGS_DISCARDCORRUPT:
            fflags_parts.append('+discardcorrupt')
        if FFSettings.USE_GENPTS:
            fflags_parts.append('+genpts')
        # CRITICAL: Always add +igndts to ignore broken DTS from long-running live streams
        fflags_parts.append('+igndts')
        
        if fflags_parts:
            cmd.extend(['-fflags', ''.join(fflags_parts)])
        
        cmd.extend(['-probesize', FFSettings.PROBESIZE, '-analyzeduration', FFSettings.ANALYSEDURATION_US])
        
        if FFSettings.USE_PROGRESS_FORCED_STATS:
            cmd.extend(['-progress', 'pipe:2', '-stats_period', '5'])
        
        # Options that legitimately apply PER INPUT, so they can be repeated
        # for a second -i. Deliberately NOT cmd[1:]: that also caught the
        # global flags (-hide_banner, -loglevel, -progress), and repeating
        # those after -i made the command malformed so ffmpeg wrote nothing.
        _GLOBAL_ONLY = {"-hide_banner", "-nostdin", "-loglevel", "-progress",
                        "-stats_period", "-re"}
        _input_opts, _skip = [], False
        for _i, _tok in enumerate(cmd[1:]):
            if _skip:
                _skip = False
                continue
            if _tok in _GLOBAL_ONLY:
                # -hide_banner, -nostdin and -re are bare; the rest take a value.
                _skip = _tok not in ("-hide_banner", "-nostdin", "-re")
                continue
            _input_opts.append(_tok)
        # Input(s). A (video_url, audio_url) tuple means the site split audio
        # into its own rendition: pass them as TWO inputs so each carries its
        # own -user_agent/-headers. ffmpeg does not apply those options when it
        # follows an EXT-X-MEDIA audio group itself (trac #5358), so that
        # request goes out bare and a header-checking CDN 403s it.
        if _audio_url:
            cmd.extend(['-i', url])
            cmd.extend(_input_opts)
            cmd.extend(['-i', _audio_url])
        else:
            cmd.extend(['-i', url])
        
        # Stream mapping (video optional, audio optional, no data/subtitles)
        if _audio_url:
            # '?' on audio so a momentarily-empty rendition degrades to
            # video-only rather than aborting the whole capture.
            cmd.extend(['-map', '0:v:0', '-map', '1:a:0?', '-dn', '-sn'])
        else:
            cmd.extend(['-map', '0:v:0?', '-map', '0:a?', '-dn', '-sn'])
        
        # Stream copy by default. A bot can ask for a re-encoded audio track
        # (ffmpeg_audio_codec) when its audio arrives as a SEPARATE rendition
        # whose timestamps don't line up with the video -- copying preserves
        # that skew and the result drifts out of sync.
        _acodec = getattr(self, "ffmpeg_audio_codec", None)
        if _acodec:
            cmd.extend(['-c:v', 'copy', '-c:a', _acodec, '-b:a', '192k'])
        else:
            cmd.extend(['-c', 'copy'])
        
        # MP4-specific: AAC ADTS to ASC bitstream filter
        if MUX == 'mp4':
            cmd.extend(['-bsf:a', 'aac_adtstoasc'])
        
        # Common muxer tuning for MKV and MP4
        # NOTE: Removed -reset_timestamps since +igndts+genpts handles it better
        if MUX in ('mkv', 'mp4'):
            cmd.extend([
                '-avoid_negative_ts', 'make_zero',
                '-muxpreload', '0',
                '-muxdelay', '0',
                '-max_interleave_delta', '0'
            ])
        
        # Output configuration
        if SEGMENT_TIME is not None:
            # Segmented output
            # Safe filename parsing - handle files without enough dashes
            parts = filename.rsplit('-', maxsplit=2)
            base = parts[0] if parts else os.path.splitext(filename)[0]
            
            cmd.extend([
                '-f', 'segment',
                '-segment_format', SEGMENT_FMT,
                '-segment_time', str(SEGMENT_TIME),
                '-strftime', '1'
            ])
            
            # MP4 segment options - CRITICAL FIX: No faststart!
            if MUX == 'mp4':
                # Use correct syntax without '=' prefix and no faststart
                cmd.extend(['-segment_format_options', fmt['segment_movflags']])
            
            pattern_ext = EXT_SINGLE
            cmd.append(f'{base}-%Y%m%d-%H%M%S{pattern_ext}')
        else:
            # Single file output
            out_path = os.path.splitext(filename)[0] + EXT_SINGLE
            
            if MUX == 'ts':
                cmd.extend(['-f', 'mpegts', out_path])
            elif MUX == 'mkv':
                cmd.extend(['-f', 'matroska', out_path])
            else:
                # MP4 single file - CRITICAL FIX: fragmented ONLY (no faststart)
                # faststart is incompatible with live fragmented streaming!
                cmd.extend(['-f', 'mp4', '-movflags', fmt['movflags'], out_path])
        
        return cmd
    
    # Stall tracking
    stall_count = 0
    last_agg_log_time = 0.0
    
    def log_stall(message):
        nonlocal stall_count, last_agg_log_time
        stall_count += 1
        if stall_count <= FFSettings.STALL_LOG_SUPPRESS_AFTER:
            # One stall or abnormal exit that the next attempt recovers from is
            # a WARNING; a capture that stalls again is an ERROR. After the
            # 2026-10-10 fixes, single low-speed blips were most of what still
            # reached the error log.
            (self.logger.warning if stall_count == 1 else self.logger.error)(message)
        else:
            now = time.monotonic()
            if now - last_agg_log_time >= FFSettings.AGG_LOG_INTERVAL_SEC:
                self.logger.error(f"Stalls x{stall_count} (last: {message})")
                last_agg_log_time = now
    
    # Main loop state
    overall_success = False
    attempt = 0
    consecutive_stalls = 0
    ever_started = False
    # Ghost/offline guard: count consecutive ABNORMAL exits that produced no
    # real data. An offline/ghost model makes ffmpeg exit abnormally on every
    # attempt; without this it burns all MAX_RESTARTS_ON_STALL attempts (the
    # "Abnormal exit code" churn) leaving fragmented/0-byte files. Once a real
    # recording exists the counter resets, so a genuine mid-show ffmpeg exit
    # keeps its full retry budget.
    abnormal_no_data = 0
    _NO_DATA_BYTES = 256 * 1024      # threshold for "produced real data"
    _MAX_ABNORMAL_NO_DATA = 3        # give up after this many no-data abnormal exits
    
    self.last_ffmpeg_stats = {
        'attempts': 0,
        'stalls': 0,
        'last_reason': None,
        'started_at': time.time()
    }
    
    def tail_debug(lines):
        """Output last N lines for debugging."""
        if not DEBUG:
            return
        for ln in lines[-FFSettings.DEBUG_TAIL_LINES:]:
            l = ln.strip()
            if l:
                self.logger.debug('[ffmpeg] ' + l)
    
    # Main restart loop
    while attempt < FFSettings.MAX_RESTARTS_ON_STALL and not stopping.stop:
        attempt += 1
        self.last_ffmpeg_stats['attempts'] = attempt
        stalled = False
        stall_reason = None

        # Never start ffmpeg on a path that already exists -- on ANY attempt.
        # ffmpeg (-nostdin, and no -y: that would overwrite a recording) exits
        # rc 0 on an existing output, which reads as success with nothing
        # recorded. A restart therefore continues in the next free file, and
        # genOutFilename's answer is re-checked because its lock-timeout/OSError
        # fallbacks return '<folder>/1<ext>' unconditionally. It never deletes
        # anything and stays on the recordings drive (no C: fallback).
        if SEGMENT_TIME is None and \
                os.path.exists(os.path.splitext(filename)[0] + EXT_SINGLE):
            try:
                filename = self.genOutFilename()
            except Exception as e:
                self.logger.warning(f"No free output file ({e}); ending capture")
                break
            if os.path.exists(os.path.splitext(filename)[0] + EXT_SINGLE):
                self.logger.warning(f"Output {filename} already exists; not starting ffmpeg")
                break

        cmd = build_cmd()
        if DEBUG:
            try:
                dbg = " ".join(shlex_quote(c) for c in cmd)
                self.logger.debug("FFmpeg CMD attempt %d: %s", attempt, dbg)
            except Exception:
                pass
        
        # Start FFmpeg process
        process = None
        if not spawn_guard.acquire_launch():
            # Windows refused ffmpeg moments ago (see spawn_guard); retrying
            # now would only cost another ~10 s reputation lookup.
            self.logger.debug("ffmpeg is blocked by Windows Application Control - skipping capture")
            break
        try:
            startupinfo = None
            creationflags = 0
            if sys.platform == 'win32':
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startupinfo.wShowWindow = subprocess.SW_HIDE
                # CREATE_NO_WINDOW is the fix for the popup storm: pythonw.exe has
                # no console, so WITHOUT this flag every ffmpeg capture spawn makes
                # Windows allocate a fresh visible console window -- and with a
                # fleet restarting captures constantly that floods the screen with
                # terminal popups. Keep CREATE_NEW_PROCESS_GROUP for signalling.
                creationflags = (subprocess.CREATE_NO_WINDOW
                                 | subprocess.CREATE_NEW_PROCESS_GROUP)
            
            _proxy = getattr(self, 'proxy', None)
            _env = {**os.environ, 'http_proxy': _proxy, 'https_proxy': _proxy,
                    'HTTP_PROXY': _proxy, 'HTTPS_PROXY': _proxy} if _proxy else None
            process = subprocess.Popen(
                args=cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                # ffmpeg writes UTF-8. The locale codec here is cp1252, and one
                # undecodable byte (e.g. a non-ASCII name in the output path)
                # killed the reader while ffmpeg blocked on a full stderr pipe.
                text=True, encoding='utf-8', errors='replace',
                bufsize=0,
                startupinfo=startupinfo,
                creationflags=creationflags,
                env=_env,
            )
            ever_started = True
        except OSError as e:
            if spawn_guard.is_block(e):
                spawn_guard.note_block(e, self.logger, FFMPEG_PATH)
            else:
                spawn_guard.release_probe()
                self.logger.error(f"FFmpeg start failed: {e}")
            break
        except BaseException:
            spawn_guard.release_probe()   # never leave a probe slot held
            raise
        spawn_guard.note_ok(self.logger)
        
        # Monitoring state
        attempt_start = time.monotonic()
        last_pts_value = None
        last_pts_change = attempt_start
        last_stderr_activity = attempt_start
        last_output_growth = attempt_start
        last_output_size = 0
        low_speed_start = None
        consecutive_skips = 0
        suspect_trigger = None
        
        out_path = None
        if SEGMENT_TIME is None:
            out_path = os.path.splitext(filename)[0] + EXT_SINGLE
            self._current_output = out_path  # for live write-speed measurement
        
        ring = collections.deque(maxlen=FFSettings.DEBUG_TAIL_LINES)

        # Drain stderr on a helper thread so the checks below run on a clock,
        # not only when ffmpeg prints a full line. A silent ffmpeg (a prompt, a
        # hung socket) used to park this loop in readline() and no watchdog ran.
        _lines = queue.Queue()

        def _drain(pipe=process.stderr, q=_lines):
            try:
                for ln in iter(pipe.readline, ''):
                    q.put(ln)
            except Exception as e:
                self.logger.debug(f"ffmpeg stderr reader ended: {e!r}")

        threading.Thread(target=_drain, name=f"ffmpeg-stderr-{process.pid}",
                         daemon=True).start()

        last_probe_at = 0.0

        # Monitor FFmpeg output
        while process.poll() is None and not stopping.stop:
            try:
                line = _lines.get(timeout=FFSettings.LOOP_SLEEP_SEC)
            except queue.Empty:
                line = ''
            now = time.monotonic()

            if line:
                ring.append(line)
                if len(line) >= FFSettings.STDERR_MIN_APPEND_BYTES:
                    last_stderr_activity = now
                
                s = line.strip()
                
                # Parse time/PTS
                m = time_pattern.search(s)
                if m:
                    h, mm, ss, frac = m.groups()
                    pts = int(h) * 3600 + int(mm) * 60 + int(ss)
                    if frac:
                        pts += float("0." + frac)
                    if last_pts_value is None or pts > last_pts_value + 0.0001:
                        last_pts_value = pts
                        last_pts_change = now
                
                # Parse speed
                m = speed_pattern.search(s)
                if m:
                    spd = float(m.group(1))
                    if spd < FFSettings.SPEED_LOW_THRESHOLD:
                        if low_speed_start is None:
                            low_speed_start = now
                    else:
                        low_speed_start = None
                
                # Check for single large lag (skip during a VPN rotation: a big
                # catch-up lag right after the tunnel returns is expected, not a stall)
                m = lag_pattern.search(s)
                if m and (now - attempt_start) > FFSettings.STARTUP_GRACE_SEC and not _in_vpn_grace():
                    lag_s = float(m.group(1))
                    if lag_s >= FFSettings.MAX_SINGLE_LAG_SEC:
                        stalled = True
                        stall_reason = f"lag {lag_s:.2f}s"
                        break

                # Check for consecutive skip messages
                if skip_pattern.search(s):
                    consecutive_skips += 1
                    if consecutive_skips >= FFSettings.MAX_CONSEC_SKIP_LINES and \
                       (now - attempt_start) > FFSettings.STARTUP_GRACE_SEC and not _in_vpn_grace():
                        stalled = True
                        stall_reason = f"skip lines {consecutive_skips}"
                        break
                else:
                    consecutive_skips = 0
            # (no sleep on an empty read: the queue.get timeout paces the loop)

            # Check output file growth
            if SEGMENT_TIME is None and out_path:
                if os.path.exists(out_path):
                    try:
                        sz = os.path.getsize(out_path)
                        if sz > last_output_size:
                            last_output_size = sz
                            last_output_growth = now
                    except OSError:
                        pass
            else:
                # Segmented output - check for any recent segments
                if (now - last_output_growth) > 1.0:
                    parts = filename.rsplit('-', maxsplit=2)
                    base_prefix = parts[0] if parts and SEGMENT_TIME is not None else None
                    if base_prefix:
                        try:
                            for entry in os.scandir('.'):
                                if not entry.is_file():
                                    continue
                                if not entry.name.endswith(EXT_SINGLE):
                                    continue
                                if base_prefix not in entry.name:
                                    continue
                                if entry.stat().st_size > 300:
                                    last_output_growth = now
                                    break
                        except Exception:
                            pass
            
            # Periodic playlist probe
            # At most one probe per interval. The loop now wakes every 0.15 s,
            # and a probe that never sees a change (403 without the Referer
            # ffmpeg gets, or a frozen playlist) fired on every wake-up.
            if FFSettings.PLAYLIST_PROBE_ENABLED and \
               (now - last_playlist_change > FFSettings.PLAYLIST_PROBE_INTERVAL_SEC) and \
               (now - last_probe_at >= FFSettings.PLAYLIST_PROBE_INTERVAL_SEC):
                last_probe_at = now
                probe_playlist()
            
            # Skip checks during startup grace period
            if (now - attempt_start) < FFSettings.STARTUP_GRACE_SEC:
                continue

            # Ride through a VPN rotation: the Mullvad tunnel is briefly down.
            # Skip the stall/no-data aborts AND push the stall timers forward so
            # the gap isn't counted and the stream gets a full fresh window to
            # resume on the new IP after grace ends (else it stall-aborts the
            # instant grace expires). ffmpeg's -reconnect resumes the SAME file.
            if _in_vpn_grace():
                last_pts_change = now
                last_output_growth = now
                last_stderr_activity = now
                low_speed_start = None
                suspect_trigger = None
                continue

            # No-data abort: a ghost stream (model "online" but serving no real
            # segments) keeps ffmpeg + its stderr busy for MINUTES while writing
            # ZERO bytes -- the growth/stderr checks below miss it because stderr
            # stays active (reconnect logs). If a single-file capture has written
            # nothing at all within NO_DATA_ABORT_SEC of starting, the stream is
            # dead: abort the whole recording instead of hanging or burning every
            # restart attempt. (This is what left a CB card stuck "recording" for
            # 10 min with only a 0-byte .filename.lock on disk.)
            _no_data_abort = getattr(FFSettings, 'NO_DATA_ABORT_SEC', 45)
            if out_path and last_output_size == 0 and \
               (now - attempt_start) > _no_data_abort:
                self.logger.warning(
                    f"No data written in {int(now - attempt_start)}s - aborting "
                    "(likely offline/ghost stream)")
                try:
                    if process and process.poll() is None:
                        process.kill()
                except Exception:
                    pass
                self.stopDownload = None
                return False

            # Frozen PTS check
            if last_pts_value is not None and \
               (now - last_pts_change) > FFSettings.STALL_SAME_TIME_SEC:
                stalled = True
                stall_reason = f"frozen pts {int(now - last_pts_change)}s"
                break
            
            # Sustained low speed check. A bot can ask for it to count only
            # while the output has ALSO stopped growing: XLoveCam's free HLS
            # edge runs below real time (speed < 0.8x) while still delivering
            # a usable stream, and killing ffmpeg every ~35 s for that split
            # one show into dozens of files without ever recovering speed --
            # a restart cannot make the CDN faster. A real stall still ends in
            # frozen-pts / inactivity below, or here once growth stops.
            if low_speed_start is not None and \
               (now - low_speed_start) > FFSettings.SPEED_LOW_SUSTAIN_SEC:
                _low_for = now - low_speed_start
                # needs_stall bots tolerate low speed while the file keeps
                # growing (don't split a slow-but-working edge) -- BUT only up
                # to a hard ceiling, past which a stream stuck below real time
                # is ended regardless, so it can't limp along ~200s behind the
                # live edge until its segments expire.
                _grace = (getattr(self, "ffmpeg_low_speed_needs_stall", False)
                          and out_path
                          and (now - last_output_growth) < FFSettings.SPEED_LOW_GROWTH_GRACE_SEC)
                if not _grace or _low_for > FFSettings.SPEED_LOW_HARD_SUSTAIN_SEC:
                    stalled = True
                    stall_reason = f"sustained low speed {int(_low_for)}s"
                    break
            
            # Triple inactivity detection (suspect → confirm)
            no_size = (now - last_output_growth) > FFSettings.SUSPECT_STALL_SEC
            no_stderr = (now - last_stderr_activity) > FFSettings.SUSPECT_STALL_SEC
            no_pts = (last_pts_value is None) or \
                     ((now - last_pts_change) > FFSettings.SUSPECT_STALL_SEC)
            
            if (no_size and no_stderr and no_pts) and suspect_trigger is None:
                suspect_trigger = now
            
            if suspect_trigger is not None:
                elapsed = now - suspect_trigger
                head_recent = (now - last_playlist_change) < FFSettings.SUSPECT_STALL_SEC
                needed = FFSettings.CONFIRM_STALL_EXTRA_SEC if head_recent else 0
                
                if elapsed >= needed:
                    no_size2 = (now - last_output_growth) > FFSettings.SUSPECT_STALL_SEC
                    no_stderr2 = (now - last_stderr_activity) > FFSettings.SUSPECT_STALL_SEC
                    no_pts2 = (last_pts_value is None) or \
                              ((now - last_pts_change) > FFSettings.SUSPECT_STALL_SEC)
                    
                    if no_size2 and no_stderr2 and no_pts2:
                        stalled = True
                        stall_reason = "triple inactivity"
                        break
            
            # Fallback generic inactivity check
            if ((now - last_output_growth) > FFSettings.FALLBACK_NO_OUTPUT_SEC and
                (now - last_stderr_activity) > FFSettings.FALLBACK_NO_STDERR_SEC):
                stalled = True
                stall_reason = "generic inactivity"
                break
        
        # Handle stop request
        if stopping.stop:
            if process and process.poll() is None:
                # CTRL_BREAK only reaches ffmpeg when we share a console with
                # it; under pythonw (production) it raises WinError 6, so don't
                # sit out the full graceful timeout for a signal never sent.
                delivered = False
                if sys.platform == 'win32':
                    try:
                        process.send_signal(signal.CTRL_BREAK_EVENT)
                        delivered = True
                    except Exception:
                        pass
                try:
                    process.wait(timeout=FFSettings.GRACEFUL_QUIT_TIMEOUT_SEC if delivered else 0.5)
                except subprocess.TimeoutExpired:
                    try:
                        process.kill()
                        process.wait(timeout=5)
                    except Exception:
                        pass
            overall_success = process.returncode in FFSettings.RETCODE_OK
            try:
                while True:
                    ring.append(_lines.get_nowait())
            except queue.Empty:
                pass
            tail_debug(list(ring))
            break
        
        # Keep the last stderr lines the drain thread queued for the debug tail.
        try:
            while True:
                ring.append(_lines.get_nowait())
        except queue.Empty:
            pass

        ret = process.returncode if process else -1
        tail_debug(list(ring))

        # Handle stall
        if stalled:
            # The monitor broke out but ffmpeg is still running. End it before the
            # next attempt, or it is orphaned: it keeps downloading into the old
            # file while the restart records the same stream into a new one.
            # CTRL_BREAK lets ffmpeg finalize the container, but only when this
            # process shares a console with it. Under pythonw (production) the
            # signal cannot be sent, and a frozen input ignores a single one
            # anyway, so wait for a graceful exit only when it was delivered.
            if process and process.poll() is None:
                delivered = False
                if sys.platform == 'win32':
                    try:
                        process.send_signal(signal.CTRL_BREAK_EVENT)
                        delivered = True
                    except Exception:
                        pass  # no shared console (pythonw)
                try:
                    process.wait(timeout=FFSettings.GRACEFUL_QUIT_TIMEOUT_SEC if delivered else 0.5)
                except Exception:
                    try:
                        process.kill()
                        process.wait(timeout=5)
                    except Exception:
                        pass
            consecutive_stalls += 1
            self.last_ffmpeg_stats['stalls'] = consecutive_stalls
            self.last_ffmpeg_stats['last_reason'] = stall_reason
            log_stall(f"Stall ({stall_reason}); restarting (attempt {attempt}/{FFSettings.MAX_RESTARTS_ON_STALL})")
            
            # Cooldown after multiple consecutive stalls
            if consecutive_stalls >= FFSettings.COOLDOWN_AFTER_CONSEC_STALLS:
                # A consequence of the stall logged just above, not a stall of
                # its own: counting it inflated the stall count and put a second
                # ERROR line in the alert feed for the same event.
                self.logger.info(f"Cooldown {FFSettings.COOLDOWN_SLEEP_SEC}s after {consecutive_stalls} "
                                 f"stalls in a row (playlist {'stale' if playlist_stale() else 'active'})")
                end_cd = time.monotonic() + FFSettings.COOLDOWN_SLEEP_SEC
                while time.monotonic() < end_cd and not stopping.stop:
                    time.sleep(1)
                    if FFSettings.PLAYLIST_PROBE_ENABLED and \
                       (time.monotonic() - last_playlist_change > FFSettings.PLAYLIST_PROBE_INTERVAL_SEC):
                        probe_playlist()
                consecutive_stalls = 0
            continue
        else:
            consecutive_stalls = 0
        
        # Handle normal exit
        if ret in FFSettings.RETCODE_OK:
            overall_success = True
            self.logger.info("FFmpeg ended normally.")
            break
        else:
            _signed = ret - (1 << 32) if isinstance(ret, int) and ret > 0x7FFFFFFF else ret
            _gone = _RC_URL_GONE.get(_signed)
            if _gone:
                # The stream URL itself answered 4xx: the show ended or went
                # private, or the URL's token expired. Restarting ffmpeg on the
                # SAME URL only gets the same answer (2026-10-26: [C4] three
                # 404s in 50 s, one ERROR line each, then the no-data give-up).
                # End this recording; the bot re-checks the status and starts
                # again with a fresh URL if the show is still on.
                getattr(self.logger, _gone)(
                    f"ffmpeg exited with {describe_ffmpeg_rc(ret)}: stream URL gone "
                    f"(show ended/private or token expired) - ending this recording")
                break
            log_stall(f"Abnormal exit code {describe_ffmpeg_rc(ret)}; restarting (attempt {attempt}/{FFSettings.MAX_RESTARTS_ON_STALL})")
            # Early give-up for ghost/offline streams (single-file output only):
            # if ffmpeg keeps exiting abnormally without ever writing real data,
            # stop instead of burning every attempt. A recording that already
            # has data resets the counter and keeps the full retry budget; even
            # a false give-up self-heals (the bot's main loop re-detects PUBLIC
            # and starts a fresh capture).
            if out_path is not None:
                cur_size = 0
                if os.path.exists(out_path):
                    try:
                        cur_size = os.path.getsize(out_path)
                    except OSError:
                        cur_size = 0
                if cur_size < _NO_DATA_BYTES:
                    abnormal_no_data += 1
                    if abnormal_no_data >= _MAX_ABNORMAL_NO_DATA:
                        self.logger.warning("No data after repeated abnormal exits - giving up (likely offline/ghost stream)")
                        break
                else:
                    abnormal_no_data = 0
            continue
    
    self.stopDownload = None
    return overall_success if ever_started else False