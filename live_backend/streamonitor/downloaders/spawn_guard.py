"""Shared state for "Windows will not let ffmpeg run" ([WinError 4551]).

Windows Application Control -- in practice Smart App Control, which has no
per-app allow list -- refuses to start an unsigned ffmpeg.exe. Each refused
launch still costs ~10 s (Windows asks its cloud reputation service first)
and writes Code Integrity events 3033/3077, and every capture that needs
ffmpeg fails. On 2026-10-26 that silently stopped every site except CamSoda
(pure-Python capture) for two hours: the hint was logged once per process,
later refusals went to DEBUG, and each failed capture surfaced only as the
misleading "Output file does not exist".

This module makes that state loud and cheap:
  * note_block() logs ONE clear ERROR (live-errors.log + UI alerts) when the
    block is first seen, then again at most every 10 minutes while it lasts;
  * while blocked, launches are skipped for HOLD_SEC instead of costing ~10 s
    each; after that a single caller probes (acquire_launch) and the rest keep
    skipping until the probe answers;
  * note_ok() logs the recovery once and clears the state, so captures resume
    by themselves as soon as ffmpeg is allowed again (no restart needed).
"""
import threading
import time

BLOCK_WINERROR = 4551   # ERROR_SYSTEM_INTEGRITY_POLICY_VIOLATION
HOLD_SEC = 60           # skip launches this long after a refusal
LOG_EVERY_SEC = 600     # repeat the ERROR at most this often while blocked

HINT = ("Windows Application Control blocked ffmpeg ([WinError 4551]) -- "
        "usually Smart App Control (Windows Security > App & browser control > "
        "Smart App Control settings), which has no per-app allow list. Every "
        "site that captures through ffmpeg (StripChat, BongaCams, StreaMate, "
        "Cam4, XLoveCam, MFC) records NOTHING until ffmpeg may run; CamSoda "
        "(pure-Python capture) is unaffected.")

_lock = threading.Lock()
_blocked_until = 0.0     # monotonic; 0 = not blocked
_probe_in_flight = False
_last_logged = 0.0
_blocked_count = 0
_since = None            # wall-clock time the current block was first seen


def is_block(exc) -> bool:
    """True for the Application Control refusal (WinError 4551)."""
    return getattr(exc, "winerror", None) == BLOCK_WINERROR


def blocked() -> bool:
    """True while launching ffmpeg is known to be pointless (cheap check)."""
    with _lock:
        return _blocked_until > 0 and time.monotonic() < _blocked_until


def acquire_launch() -> bool:
    """May the caller launch ffmpeg now?

    Always yes when no block is known. While blocked: no until HOLD_SEC has
    passed, then yes for exactly one caller (the probe) until it reports back
    via note_block / note_ok / release_probe."""
    global _probe_in_flight
    with _lock:
        if _blocked_until == 0:
            return True
        if time.monotonic() < _blocked_until or _probe_in_flight:
            return False
        _probe_in_flight = True
        return True


def release_probe() -> None:
    """The launch failed for another reason: let the next caller probe."""
    global _probe_in_flight
    with _lock:
        _probe_in_flight = False


def note_block(exc, logger=None, exe="ffmpeg") -> None:
    """Record a refused launch; log the ERROR when due."""
    global _blocked_until, _probe_in_flight, _last_logged, _blocked_count, _since
    now = time.monotonic()
    with _lock:
        _blocked_count += 1
        _blocked_until = now + HOLD_SEC
        _probe_in_flight = False
        if _since is None:
            _since = time.strftime("%Y-%m-%d %H:%M:%S")
        due = _last_logged == 0 or (now - _last_logged) >= LOG_EVERY_SEC
        if due:
            _last_logged = now
        n, since = _blocked_count, _since
    if logger is None:
        return
    try:
        if due:
            logger.error(f"{HINT} ffmpeg={exe!r}; refused {n} time(s) since {since}. "
                         f"Launches are retried every {HOLD_SEC}s and resume on their own "
                         f"once allowed.")
        else:
            logger.debug(f"ffmpeg launch refused again ([WinError 4551]); {n} since {since}")
    except Exception:
        pass


def note_ok(logger=None) -> None:
    """A launch succeeded: clear any block state (logs the recovery once)."""
    global _blocked_until, _probe_in_flight, _last_logged, _blocked_count, _since
    with _lock:
        was_blocked = _blocked_count > 0
        n, since = _blocked_count, _since
        _blocked_until = 0.0
        _probe_in_flight = False
        _last_logged = 0.0
        _blocked_count = 0
        _since = None
    if was_blocked and logger is not None:
        try:
            logger.warning(f"ffmpeg launches allowed again (after {n} refused since {since}); "
                           f"captures resume normally.")
        except Exception:
            pass


def status() -> dict:
    """Snapshot for health/UI endpoints."""
    with _lock:
        return {"blocked": _blocked_until > 0, "refused": _blocked_count, "since": _since}
