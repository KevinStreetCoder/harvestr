#!/usr/bin/env python3
"""
Web UI for Harvestr (universal video downloader).

Features:
  - Add/remove performers
  - Select which sites to probe (or all)
  - Start/stop background downloads
  - Live progress: running, completed, failed
  - View history.json / failed.json entries
  - Trigger dedup
  - Browse downloaded files
  - Tail log in real-time

Usage:
  python webui.py [--port 7860] [--host 127.0.0.1]

Then open http://127.0.0.1:7860 in a browser.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

# ---------------------------------------------------------------------------
# Windows: never pop a console window. pythonw.exe has no console, so EVERY
# child console process (ffmpeg, ffprobe, aria2c, pg_ctl, git, ...) spawned
# without CREATE_NO_WINDOW makes Windows allocate a fresh VISIBLE terminal.
# With the fleet's captures plus the Library's per-recording ffprobe duration
# probes, that became a storm of popup terminals. Patch subprocess.Popen once
# so the flag is forced process-wide -- this covers subprocess.run/call/
# check_output/Popen in this file AND every imported module (the downloaders,
# video_repair, progress_tracker, ...), without hunting down each spawn site.
if os.name == "nt":
    _CNW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    _EXCL = (_CNW | getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
             | getattr(subprocess, "DETACHED_PROCESS", 0))
    _orig_popen_init = subprocess.Popen.__init__

    def _popen_no_window(self, *args, **kwargs):
        cf = kwargs.get("creationflags", 0)
        if not (cf & _EXCL):
            kwargs["creationflags"] = cf | _CNW
        _orig_popen_init(self, *args, **kwargs)

    subprocess.Popen.__init__ = _popen_no_window

try:
    from flask import Flask, jsonify, make_response, render_template_string, request, send_file
except ImportError:
    print("ERROR: Flask is required. Install with: pip install flask")
    sys.exit(1)

# ── Resource vs. data directories (packaging aware) ───────────────────────────
# In a normal source checkout these are the same folder, so behaviour is
# unchanged. When the app is frozen into a self-contained build (PyInstaller),
# code and shipped resources live next to / inside the executable (read-only,
# wiped on reinstall) while the user's config, recordings and logs must live in
# a writable per-user "Trove home". TROVE_HOME overrides the data location in
# either mode; the packaged entrypoint (packaging/trove_app.py) sets it.
if getattr(sys, "frozen", False):
    # Read-only resources: PyInstaller unpacks bundled data under _MEIPASS.
    SCRIPT_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    _DEFAULT_HOME = Path(os.environ.get("APPDATA") or Path.home()) / "Trove"
    DATA_DIR = Path(os.environ.get("TROVE_HOME") or _DEFAULT_HOME)
else:
    SCRIPT_DIR = Path(__file__).resolve().parent
    DATA_DIR = Path(os.environ["TROVE_HOME"]) if os.environ.get("TROVE_HOME") else SCRIPT_DIR
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    DATA_DIR = SCRIPT_DIR  # never crash boot over a bad TROVE_HOME
CONFIG_PATH = DATA_DIR / "config.json"
DOWNLOADS_DIR = DATA_DIR / "downloads"
HISTORY_PATH = DOWNLOADS_DIR / "history.json"
FAILED_PATH = DOWNLOADS_DIR / "failed.json"
# HARVESTR_LOG_DIR relocates the log directory (upstream feature request
# lossless1024/StreaMonitor#294). Unset = alongside downloads/, as before.
LOG_DIR = Path(os.environ["HARVESTR_LOG_DIR"]) if os.environ.get("HARVESTR_LOG_DIR") else DOWNLOADS_DIR
try:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    LOG_DIR = DOWNLOADS_DIR  # bad HARVESTR_LOG_DIR -> fall back, never crash boot
LOG_PATH = LOG_DIR / "universal.log"
# Network settings (both gitignored, hold proxy credentials / rotation config):
SITE_PROXIES_PATH = DATA_DIR / "site_proxies.json"
VPN_CONFIG_PATH = DATA_DIR / "vpn_config.json"

app = Flask(__name__)


@app.after_request
def _gzip_json(resp):
    """Transparently gzip large JSON/text responses. The Live status payload is
    ~660 KB for 1000+ models; gzip drops it to ~10% on the wire. Browsers send
    Accept-Encoding: gzip and decompress automatically, so it's invisible to the
    frontend and needs no client change."""
    try:
        if 'gzip' not in (request.headers.get('Accept-Encoding') or '').lower():
            return resp
        if resp.direct_passthrough or resp.headers.get('Content-Encoding'):
            return resp
        ct = resp.content_type or ''
        if 'application/json' not in ct and 'text/' not in ct:
            return resp
        data = resp.get_data()
        if len(data) < 1024:
            return resp
        import gzip as _gzip
        gz = _gzip.compress(data, 5)
        resp.set_data(gz)
        resp.headers['Content-Encoding'] = 'gzip'
        resp.headers['Content-Length'] = str(len(gz))
        resp.headers['Vary'] = 'Accept-Encoding'
    except Exception:
        pass
    return resp


# ── Optional local-UI auth (opt-in; default OFF) ─────────────────────────────
# When TROVE_UI_AUTH=1 AND TROVE_UI_PASSPHRASE is set, the dashboard is gated
# behind a local unlock so a stranger on the same machine or LAN cannot drive the
# recorder. Anonymous: the passphrase is a local secret, verified on-device, no
# third party. Fails OPEN if the passphrase is missing, so the operator can never
# lock themselves out by setting the flag alone.
UI_AUTH_COOKIE = "trove_ui"
_UI_AUTH_OPEN = {"/unlock", "/lock", "/favicon.ico", "/healthz"}


def _ui_auth_passphrase():
    return os.environ.get("TROVE_UI_PASSPHRASE", "")


def _ui_auth_enabled():
    flag = (os.environ.get("TROVE_UI_AUTH", "") or "").strip().lower() in ("1", "true", "yes", "on")
    return flag and bool(_ui_auth_passphrase())


def _ui_secret_key():
    import hashlib as _h
    # Stable signing key derived from the passphrase: the unlock cookie survives
    # restarts and is invalidated the moment the passphrase changes.
    return _h.sha256(("trove-ui-v1:" + _ui_auth_passphrase()).encode("utf-8")).digest()


def _ui_token():
    import hmac as _hm, hashlib as _h
    return "v1." + _hm.new(_ui_secret_key(), b"unlocked", _h.sha256).hexdigest()


def _ui_token_valid(tok):
    import hmac as _hm
    if not tok:
        return False
    try:
        return _hm.compare_digest(str(tok), _ui_token())
    except Exception:  # noqa: BLE001
        return False


@app.before_request
def _ui_auth_guard():
    if not _ui_auth_enabled():
        return None
    p = request.path
    if p in _UI_AUTH_OPEN:
        return None
    if _ui_token_valid(request.cookies.get(UI_AUTH_COOKIE)):
        return None
    # Locked. API/XHR callers get 401 JSON; a document request gets the unlock page.
    accept = (request.headers.get("Accept") or "")
    if p.startswith("/api/") or "application/json" in accept:
        return jsonify({"error": "locked", "reason": "ui_auth_required"}), 401
    return make_response(render_template_string(UNLOCK_HTML, **_brand_ctx()), 200)


# Self-contained unlock screen (no external assets, so it renders while locked).
UNLOCK_HTML = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"/><meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>{{ brand }}, locked</title>
<style>
  :root{ --bg:#1a1815; --bg-2:#232120; --bg-3:#2e2b28; --border:#363330; --border-2:#49453f;
    --text:#ece7de; --text-2:#aaa399; --text-3:#7a746b; --accent:#e0a33b; --accent-contrast:#2a1d07;
    --bad:#d9534f; --r-md:9px; --r-lg:14px; --ring:color-mix(in srgb, var(--accent) 40%, transparent);
    --font:"Inter",-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }
  *{box-sizing:border-box} html,body{margin:0;height:100%}
  body{font:14px/1.55 var(--font);background:var(--bg);color:var(--text);
    display:flex;align-items:center;justify-content:center;padding:20px}
  .card{width:100%;max-width:380px;background:var(--bg-2);border:1px solid var(--border);
    border-radius:var(--r-lg);padding:28px 26px}
  .logo{width:40px;height:40px;border-radius:10px;background:var(--accent);color:var(--accent-contrast);
    display:flex;align-items:center;justify-content:center;margin-bottom:16px}
  .logo svg{width:22px;height:22px}
  h1{font-size:19px;margin:0 0 4px;letter-spacing:-.3px}
  p{color:var(--text-2);font-size:13px;margin:0 0 18px}
  label{display:block;font-size:11px;text-transform:uppercase;letter-spacing:.6px;color:var(--text-3);margin:0 0 6px}
  input{width:100%;padding:10px 12px;border-radius:var(--r-md);border:1px solid var(--border-2);
    background:var(--bg);color:var(--text);font:inherit}
  input:focus-visible{outline:none;box-shadow:0 0 0 3px var(--ring);border-color:var(--accent)}
  button{width:100%;margin-top:14px;padding:11px 16px;border-radius:var(--r-md);border:1px solid var(--accent);
    background:var(--accent);color:var(--accent-contrast);font:inherit;font-weight:600;cursor:pointer;
    display:inline-flex;align-items:center;justify-content:center;gap:7px}
  button:hover{filter:brightness(1.06)} button:active{transform:scale(.98)}
  .err{color:var(--bad);font-size:12.5px;margin-top:12px;min-height:16px}
  .foot{color:var(--text-3);font-size:11.5px;margin-top:16px;display:flex;align-items:center;gap:6px}
</style></head>
<body>
  <form class="card" method="POST" action="/unlock">
    <div class="logo" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg></div>
    <h1>{{ brand }} is locked</h1>
    <p>Enter the local passphrase to unlock this recorder on this device.</p>
    <label for="pp">Passphrase</label>
    <input id="pp" name="passphrase" type="password" autocomplete="current-password" autofocus required/>
    <button type="submit">
      <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 9.9-1"/></svg>
      Unlock
    </button>
    <div class="err">{{ error or "" }}</div>
    <div class="foot">
      <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>
      Local only, no account or third party is contacted.
    </div>
  </form>
</body></html>"""

# ── Live recording manager (built in the BACKGROUND) ─────────────────────────
#
# This used to run inline at import time, which meant Flask didn't bind its
# socket until LiveManager had finished restoring every tracked model. At ~1450
# models that is around ten minutes of the web UI refusing connections outright
#, indistinguishable from "the app is broken", on every single restart.
#
# Build it on a daemon thread instead so the server answers immediately. Routes
# already guard on `if not _live`, so the only new state is "still starting",
# which /api/live/* reports so the UI can say so instead of showing the
# permanent "live recording unavailable" error.
_live = None
_live_available = False
_live_booting = True
_live_boot_error = None
_live_boot_started_at = time.time()


def _boot_live_manager():
    global _live, _live_available, _live_booting, _live_boot_error
    _boot_log = logging.getLogger("webui")
    try:
        from live_recording import (LiveManager as _LiveManager,
                                    available as _av, import_error as _ie)
        _live_available = _av
        if not _av:
            # StreaMonitor itself failed to import, keep the reason so the UI
            # can show something more useful than "unavailable".
            _live_boot_error = _ie
            return
        _live = _LiveManager(downloads_dir=DOWNLOADS_DIR)
    except Exception as _le:
        _live = None
        _live_available = False
        _live_boot_error = f"{type(_le).__name__}: {_le}"
        _boot_log.warning(f"[live] manager failed to start: {_live_boot_error}")
    finally:
        _live_booting = False
        _boot_log.info(
            f"[live] manager ready in {time.time() - _live_boot_started_at:.0f}s")


threading.Thread(target=_boot_live_manager, name="live-boot", daemon=True).start()


def _live_boot_state():
    """Shared 'not ready yet' payload for the /api/live/* endpoints."""
    return {
        "available": bool(_live_available),
        "booting": _live_booting,
        "boot_error": _live_boot_error,
        "boot_elapsed_s": round(time.time() - _live_boot_started_at),
    }

# ── Disk manager ─────────────────────────────────────────────────────────────
try:
    from disk_manager import DiskManager as _DiskManager
    _disk = _DiskManager(downloads_dir=DOWNLOADS_DIR)
except Exception:
    _disk = None


# ── State shared with background task ────────────────────────────────────────
_state = {
    "running": False,
    "pid": None,
    "started_at": None,
    "current_performer": "",
    "last_output_line": "",
    "log_tail": deque(maxlen=500),
}
_state_lock = threading.Lock()
_runner_thread: subprocess.Popen | None = None

# ── Mutual-exclusion helpers (Live ⇄ Archive) ────────────────────────────────
# Only one mode can be active at a time. Starting Archive stops all Live bots
# first; starting Live kills any tracked Archive subprocess first. _mode_lock
# serializes these transitions so two clicks can't race into a half-state.
_mode_lock = threading.Lock()


def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        if sys.platform == "win32":
            import ctypes
            PROCESS_QUERY_INFORMATION = 0x0400
            kernel32 = ctypes.windll.kernel32
            h = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION, False, int(pid))
            if h:
                kernel32.CloseHandle(h)
                return True
            return False
        else:
            os.kill(int(pid), 0)
            return True
    except Exception:
        return False


def _clear_stale_progress() -> bool:
    """Reset _progress.json's session.running flag. Called after killing an
    archive subprocess (to update the UI immediately) and at webui startup
    (to drop stale state from a prior crashed run). Returns True if it
    actually cleared something."""
    pp = DOWNLOADS_DIR / "_progress.json"
    if not pp.exists():
        return False
    try:
        with open(pp, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return False
    sess = data.get("session") or {}
    if not sess.get("running"):
        return False
    sess["running"] = False
    sess["phase"] = "idle"
    sess["phase_label"] = "idle"
    data["session"] = sess
    data["active"] = []   # unstick the UI's active-rows list too
    tmp = pp.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, pp)
    except Exception:
        try: tmp.unlink()
        except Exception: pass
        return False
    return True


def _archive_is_running() -> bool:
    """True if a tracked archive subprocess is alive OR _progress.json says
    running with a PID that's still alive. (External CLI runs would also
    register here.)"""
    with _state_lock:
        proc = _runner_thread
    if proc and proc.poll() is None:
        return True
    try:
        pp = DOWNLOADS_DIR / "_progress.json"
        if pp.exists():
            data = json.loads(pp.read_text(encoding="utf-8"))
            sess = data.get("session") or {}
            if sess.get("running"):
                pid = int(sess.get("pid", 0) or 0)
                if pid and _pid_alive(pid):
                    return True
    except Exception:
        pass
    return False


def _kill_archive_subprocess(timeout: float = 10.0) -> bool:
    """Kill the tracked archive subprocess and clear stale progress state.
    Idempotent, safe to call when no archive is running. Returns True if
    something was actually killed."""
    global _runner_thread
    killed = False
    with _state_lock:
        proc = _runner_thread
    if proc and proc.poll() is None:
        try:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                              capture_output=True, timeout=timeout)
            else:
                proc.terminate()
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                # Subprocess didn't die, try kill() as last resort
                try: proc.kill()
                except Exception: pass
            killed = True
        except Exception:
            pass
    # Also kill any external runner whose PID is in _progress.json (CLI run)
    try:
        pp = DOWNLOADS_DIR / "_progress.json"
        if pp.exists():
            data = json.loads(pp.read_text(encoding="utf-8"))
            sess = data.get("session") or {}
            ext_pid = int(sess.get("pid", 0) or 0)
            our_pid = int(proc.pid) if proc else -1
            if (ext_pid and ext_pid != our_pid and ext_pid != os.getpid()
                    and _pid_alive(ext_pid)):
                if sys.platform == "win32":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(ext_pid)],
                                  capture_output=True, timeout=timeout)
                    killed = True
                else:
                    try:
                        os.kill(ext_pid, 9)
                        killed = True
                    except Exception:
                        pass
    except Exception:
        pass
    with _state_lock:
        _state["running"] = False
        _state["pid"] = None
        _runner_thread = None
    _clear_stale_progress()
    return killed


def _stop_all_live_bots() -> int:
    """Stop every running live bot. Returns count stopped. Safe if _live
    is None or unavailable."""
    if not _live:
        return 0
    try:
        result = _live.toggle_all(False)
        return int(result.get("count", 0)) if isinstance(result, dict) else 0
    except Exception:
        return 0


# At startup: drop any stale archive-running flag from a previous crashed run.
# We're the authority for archive subprocess lifecycle in this process; if the
# webui just (re)started, no archive is running. The flag would otherwise stay
# stuck-true and disable the Start button forever.
try:
    _clear_stale_progress()
except Exception:
    pass


def load_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"performers": [], "enabled_sites": []}


def save_config(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")


# ── Network settings: per-site proxy + Mullvad VPN rotation ───────────────
# Both files are gitignored. site_proxies.json holds proxy URLs WITH credentials;
# vpn_config.json holds the rotation config. The webui reads/writes them so a
# cloner can configure everything from the UI without editing the repo, and so
# OUR working config stays local (never pushed).
_VPN_DEFAULTS = {
    "enabled": True, "cli_path": None,
    "rotate_locations": ["nl", "se", "de", "gb", "ch", "us"],
    "restart_threshold": 10, "rotate_threshold": 25,
    "ratelimit_window_sec": 120, "restart_cooldown_sec": 60,
    "rotate_cooldown_sec": 300, "connect_wait_sec": 40,
}
# site slug -> human label, for the UI dropdown
NET_SITE_LABELS = {
    "CB": "Chaturbate", "SC": "StripChat", "CS": "CamSoda", "SM": "Stripcaster",
    "BC": "BongaCams", "C4": "Cam4", "XLC": "XLoveCam",
}


def load_site_proxies() -> dict:
    d = load_json(SITE_PROXIES_PATH) or {}
    return {str(k).upper(): str(v) for k, v in d.items() if v} if isinstance(d, dict) else {}


def save_site_proxies(d: dict) -> None:
    SITE_PROXIES_PATH.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")


def load_vpn_config() -> dict:
    cfg = dict(_VPN_DEFAULTS)
    data = load_json(VPN_CONFIG_PATH) or {}
    if isinstance(data, dict):
        cfg.update(data)
    cfg.pop("_comment", None)
    return cfg


def save_vpn_config(d: dict) -> None:
    VPN_CONFIG_PATH.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")


def _mask_proxy(url: str) -> str:
    """user:pass@host -> user:***@host so the password isn't shipped to the DOM."""
    try:
        import re as _re
        return _re.sub(r"(://[^:/@]+:)([^@/]+)(@)", r"\1***\3", url or "")
    except Exception:
        return url or ""


def _unmask_proxy(new_url: str, old_url: str) -> str:
    """If the UI sent back a masked password (***), splice the stored one back in
    so host/port edits survive without re-typing credentials."""
    if "***" not in (new_url or ""):
        return new_url
    try:
        import re as _re
        m = _re.search(r"://[^:/@]+:([^@/]+)@", old_url or "")
        if m:
            return new_url.replace("***", m.group(1), 1)
    except Exception:
        pass
    return new_url


def load_json(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_json(path: Path, data: dict) -> None:
    """Atomic-rename write for JSON files. Shared by history/failed-reset
    endpoints so the downloader process doesn't see a half-written file."""
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent),
                                prefix=f"._{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        try: os.remove(tmp)
        except OSError: pass
        raise


def load_sites() -> list[str]:
    """Return a simple list of all site names (yt-dlp + custom scrapers)."""
    return [s["name"] for s in load_sites_detailed()]


# Sites that benefit from or require cookie auth, surfaced in the UI's
# auth panel with inline setup instructions.
AUTH_SITES: dict[str, dict] = {
    "recume": {
        "label": "Recu.me / Recurbate",
        "why": "Cloudflare-blocked without cookies. Free account = 5 plays/day, premium = unlimited + official downloads.",
        "cookies": ["cf_clearance", "PHPSESSID", "im18"],
        "signup_url": "https://recu.me/account/signup",
        "paid_url": "https://recu.me/account/subscribe",
    },
    "xcom": {
        "label": "X.com / Twitter",
        "why": "Premium X = 10x daily quota, full archive, long videos. Without auth you get at most 1k posts/day.",
        "cookies": ["auth_token", "ct0"],
        "signup_url": "https://x.com/i/flow/signup",
        "paid_url": "https://x.com/i/premium_sign_up",
    },
    "camwhores_tv": {
        "label": "camwhores.tv (private videos)",
        "why": "Private uploads need you to be a 'friend' of the uploader. Public videos work without login.",
        "cookies": ["phpsessid"],
        "signup_url": "https://www.camwhores.tv/signup/",
    },
    "camvault": {
        "label": "camvault.to",
        "why": "Premium = full downloads; free = 10-second previews.",
        "cookies": ["session"],
        "signup_url": "https://camvault.to/register",
        "paid_url": "https://camvault.to/premium",
    },
    "archivebate": {
        "label": "archivebate.com",
        "why": "Some archives require login for HD stream access.",
        "cookies": ["laravel_session"],
        "signup_url": "https://archivebate.com/",
    },
    "camshowarchives": {
        "label": "camshowarchives.com",
        "why": "Optional. Only needed when Cloudflare shows a Turnstile check: export cf_clearance from the browser that passed it.",
        "cookies": ["cf_clearance"],
        "signup_url": "https://www.camshowarchives.com/",
    },
    "camsmut": {
        "label": "camsmut.com",
        "why": "Video pages return 404 without a logged-in session. Free account works (no premium tier needed).",
        "cookies": ["laravel_session", "camsmut_session"],
        "signup_url": "https://camsmut.com/register",
        "uses_credentials": True,
    },
    "Tango": {
        "label": "Tango Live (manual URL)",
        "why": (
            "Tango.me streams require a master.m3u8?token=... URL extracted "
            "manually from the browser's Network tab. The bot expects this "
            "URL in the room_id field (NOT the username). Use streams from "
            "the 'Following' tab, those have static tokens that stay valid "
            "for the duration of the live show. Streams from 'For You' or "
            "'Explore' have token-refresh and won't keep recording. "
            "See yt-dlp/yt-dlp#11433 for context."
        ),
        "cookies": [],
        "signup_url": "https://www.tango.me/",
        "uses_credentials": False,
    },
}


def load_sites_detailed() -> list[dict]:
    """Return structured site metadata: name, category, backend, auth_info.

    Categories used by the UI picker:
      mainstream, adult, cam, mirror, archive
    """
    cat_override = {
        # Mirror sites that the downloader treats as the "creator mirror" bucket
        "coomer": "mirror",
        "kemono": "mirror",
        # Cam-archive sites (KVS mirror family, archivebates, recu.me)
        "camwhores_tv": "cam", "camwhores_video": "cam", "camwhores_co": "cam",
        "camwhoreshd": "cam", "camwhoresbay": "cam", "camwhoresbay_tv": "cam",
        "camwhores_bz": "cam", "camwhorescloud": "cam", "camvideos_tv": "cam",
        "camhub_cc": "cam", "camwh_com": "cam", "cambro_tv": "cam",
        "camcaps_tv": "cam", "camcaps_io": "cam", "camstreams_tv": "cam",
        "porntrex": "cam", "camsrip": "cam", "recordbate": "cam",
        "archivebate": "cam", "camvault": "cam", "recume": "cam",
        # New (May 2026): cam-rip aggregators + erome album host
        "showcamrips": "cam", "webcamsrips": "cam",
        "camshowarchives": "cam",
        "erome": "adult",
        # New (May 2026 round 2): theporndude top-tier additions
        "pornhat": "adult", "okxxx": "adult",
        "porndoe": "adult", "hqporner": "adult",
        # New yt-dlp-supported sites in sites.json
        "txxx": "adult", "youjizz": "adult",
    }

    out: list[dict] = []
    seen: set[str] = set()

    # yt-dlp sites from sites.json
    sites_json = SCRIPT_DIR / "sites.json"
    if sites_json.exists():
        try:
            data = json.loads(sites_json.read_text(encoding="utf-8"))
            for name, info in data.get("sites", {}).items():
                if name.startswith("_"):
                    continue
                seen.add(name)
                cat = cat_override.get(name, info.get("category", "mainstream"))
                out.append({
                    "name": name,
                    "category": cat,
                    "backend": "yt-dlp",
                    "notes": info.get("notes", ""),
                    "needs_auth": name in AUTH_SITES,
                    "auth_info": AUTH_SITES.get(name),
                })
        except Exception:
            pass

    # Custom scrapers
    try:
        sys.path.insert(0, str(SCRIPT_DIR))
        from custom_scrapers import ALL_SCRAPER_CLASSES
        for cls in ALL_SCRAPER_CLASSES:
            if cls.NAME in seen:
                continue
            seen.add(cls.NAME)
            cat = cat_override.get(cls.NAME, getattr(cls, "CATEGORY", "adult"))
            has_cookie = bool(getattr(cls, "COOKIE_DOMAIN", "") or "")
            out.append({
                "name": cls.NAME,
                "category": cat,
                "backend": "custom",
                "notes": (cls.__doc__ or "").strip().split("\n")[0][:120],
                "needs_auth": cls.NAME in AUTH_SITES or has_cookie,
                "auth_info": AUTH_SITES.get(cls.NAME),
            })
    except Exception:
        pass

    out.sort(key=lambda s: (s["category"], s["name"]))
    return out


def read_progress() -> dict:
    """Read the live progress JSON written by the downloader."""
    path = DOWNLOADS_DIR / "_progress.json"
    if not path.exists():
        return {"session": {"running": False}, "active": []}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"session": {"running": False}, "active": []}


def cookies_diagnostics() -> dict:
    """Report, per auth-required site, whether usable cookies are loaded."""
    cfg = load_config()
    cookies_file = cfg.get("cookies_file") or ""
    report: dict[str, dict] = {}

    loaded_domains: dict[str, set[str]] = {}
    if cookies_file and Path(cookies_file).exists():
        try:
            from http.cookiejar import MozillaCookieJar
            jar = MozillaCookieJar(cookies_file)
            jar.load(ignore_discard=True, ignore_expires=True)
            for c in jar:
                dom = c.domain.lstrip(".")
                loaded_domains.setdefault(dom, set()).add(c.name)
        except Exception:
            pass

    def _match(dom_needle: str) -> set[str]:
        hits: set[str] = set()
        for d, names in loaded_domains.items():
            if dom_needle in d:
                hits |= names
        return hits

    domain_map = {
        "recume": "recu.me",
        "xcom": "x.com",
        "camwhores_tv": "camwhores.tv",
        "camvault": "camvault.to",
        "archivebate": "archivebate.com",
        "camsmut": "camsmut.com",
        "camshowarchives": "camshowarchives.com",
    }

    cfg_for_creds = cfg  # for scrapers that auth via username/password

    for key, info in AUTH_SITES.items():
        found = _match(domain_map.get(key, key))
        missing = [c for c in info["cookies"] if c.lower() not in {n.lower() for n in found}]
        status = "ok" if not missing else ("partial" if found else "none")
        # Sites authenticating via username/password (camsmut), treat as OK
        # when credentials are present in config even if no cookies are loaded.
        if info.get("uses_credentials"):
            if key == "camsmut" and cfg.get("camsmut_username") and cfg.get("camsmut_password"):
                status = "ok"
                found = found | {"<username>", "<password>"}
                missing = []
        report[key] = {
            "label": info["label"],
            "cookies_required": info["cookies"],
            "cookies_found": sorted(found),
            "missing": missing,
            "status": status,
        }
    return {
        "cookies_file": cookies_file,
        "cookies_file_exists": bool(cookies_file and Path(cookies_file).exists()),
        "sites": report,
    }


# ── HTML UI ──────────────────────────────────────────────────────────────────
ADD_PAGE_HTML = r"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1.0"/>
<title>Add to {{ brand }}</title>
<link rel="icon" href="data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'><rect x='6' y='6' width='52' height='52' rx='14' fill='%23232120'/><path d='M32 18 L32 42 M22 32 L32 42 L42 32' stroke='%23e0a33b' stroke-width='3.5' fill='none' stroke-linecap='round' stroke-linejoin='round'/></svg>"/>
<link rel="preconnect" href="https://fonts.googleapis.com"/>
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin/>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet"/>
<script>
  (function () {
    try {
      var t = localStorage.getItem('harvestr-theme');
      if (!t) t = (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches) ? 'light' : 'dark';
      document.documentElement.setAttribute('data-theme', t);
    } catch (_) { document.documentElement.setAttribute('data-theme', 'dark'); }
  })();
</script>
<style>
  :root {
    --bg: #1a1815; --card: #232120; --border: #363330; --text: #ece7de;
    --text-2: #aaa399; --text-3: #7a746b; --accent: #e0a33b; --accent-contrast: #2a1d07;
    --good: #4cae7c; --bad: #d9534f;
    --font-body: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    --font-display: "Space Grotesk", "Inter", sans-serif;
    --font-mono: "JetBrains Mono", Consolas, monospace;
    color-scheme: dark;
  }
  :root[data-theme="light"] {
    --bg: #f3efe7; --card: #ffffff; --border: #e4ddd0; --text: #231f18;
    --text-2: #5e574b; --text-3: #8c8477; --accent: #ad7513; --accent-contrast: #ffffff;
    --good: #2e8b57; --bad: #c0392b; color-scheme: light;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
    font: 15px/1.55 var(--font-body);
    background: var(--bg);
    color: var(--text); padding: 20px;
  }
  .box {
    background: var(--card); border: 1px solid var(--border); border-radius: 16px;
    padding: 32px 30px; width: min(420px, 100%); text-align: center;
    box-shadow: 0 20px 60px #00000040;
  }
  .spinner {
    width: 46px; height: 46px; margin: 4px auto 18px; border-radius: 50%;
    border: 4px solid color-mix(in srgb, var(--accent) 25%, transparent);
    border-top-color: var(--accent); animation: spin 0.8s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  .icon { width: 54px; height: 54px; margin: 0 auto 16px; display: none; }
  .icon.show { display: block; }
  h1 { font-family: var(--font-display); font-size: 21px; font-weight: 600; margin: 0 0 6px; letter-spacing: -.2px; }
  p { color: var(--text-2); margin: 4px 0; }
  .who { font-weight: 600; color: var(--text); }
  .site { color: var(--accent); font-weight: 600; }
  .actions { margin-top: 22px; display: flex; gap: 10px; justify-content: center; flex-wrap: wrap; }
  a.btn, button.btn {
    appearance: none; cursor: pointer; text-decoration: none;
    font: inherit; font-weight: 600; font-size: 13px;
    padding: 10px 18px; border-radius: 10px; border: 1px solid var(--border);
    background: transparent; color: var(--text);
    transition: transform .15s cubic-bezier(.2,.7,.3,1), background-color .15s, border-color .15s;
  }
  a.btn:hover, button.btn:hover { border-color: var(--text-3); transform: translateY(-1px); }
  a.btn.primary, button.btn.primary {
    background: var(--accent); border-color: var(--accent); color: var(--accent-contrast);
  }
  a.btn.primary:hover { filter: brightness(1.05); }
  .err { color: var(--bad); }
  .ok { color: var(--good); }
  .hint { font-size: 12px; color: var(--text-3); margin-top: 14px; }
  code { font-family: var(--font-mono); font-size: 12px;
         background: color-mix(in srgb, var(--text) 8%, transparent); padding: 1px 5px; border-radius: 4px; }
</style>
</head>
<body>
  <div class="box">
    <div id="spin" class="spinner"></div>
    <svg id="ico-ok" class="icon ok" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>
    <svg id="ico-err" class="icon err" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/></svg>
    <h1 id="title">Adding to {{ brand }}…</h1>
    <p id="msg"></p>
    <div class="actions" id="actions" style="display:none;">
      <a class="btn primary" href="/#live">Open dashboard</a>
      <button class="btn" onclick="window.close()">Close tab</button>
    </div>
    <div class="hint" id="hint"></div>
  </div>
<script>
  const BRAND = "{{ brand }}";
  function qp(k) { try { return new URLSearchParams(location.search).get(k) || ''; } catch (_) { return ''; } }
  function done(ok, title, msg, hint) {
    document.getElementById('spin').style.display = 'none';
    document.getElementById('ico-' + (ok ? 'ok' : 'err')).classList.add('show');
    document.getElementById('title').textContent = title;
    document.getElementById('title').className = ok ? 'ok' : 'err';
    document.getElementById('msg').innerHTML = msg;
    document.getElementById('actions').style.display = 'flex';
    if (hint) document.getElementById('hint').innerHTML = hint;
  }
  (async function () {
    const u = qp('u').trim(), site = qp('site').trim(), room = qp('room').trim();
    if (!u || !site) {
      done(false, 'Missing details',
        'The link needs both a username and a site. Try the bookmarklet from a model’s page.');
      return;
    }
    document.getElementById('msg').innerHTML =
      'Tracking <span class="who">' + u.replace(/[<>&]/g, '') + '</span> on <span class="site">' +
      site.replace(/[<>&]/g, '') + '</span>';
    try {
      const r = await fetch('/api/live/add', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username: u, site: site, room_id: room || null })
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok || data.error) {
        if (r.status === 503) {
          done(false, 'Live recorder not ready',
            BRAND + ' is still starting up. Give it a moment, then click the bookmarklet again.');
        } else {
          done(false, 'Could not add', (data.error || ('HTTP ' + r.status)));
        }
        return;
      }
      const dupe = data.already || data.duplicate || data.exists;
      done(true, dupe ? 'Already tracked' : 'Added!',
        '<span class="who">' + u.replace(/[<>&]/g, '') + '</span> is now tracked on <span class="site">' +
        site.replace(/[<>&]/g, '') + '</span>.' +
        (dupe ? '' : ' Recording starts automatically when they go live.'),
        'You can close this tab.');
    } catch (e) {
      done(false, 'Connection failed',
        'Could not reach ' + BRAND + '. Is the dashboard running on this machine?',
        'Expected at <code>' + location.origin + '</code>');
    }
  })();
</script>
</body>
</html>
"""


INDEX_HTML = r"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1.0"/>
<title>{{ brand }} video downloader</title>
<link rel="icon" href="data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'><rect x='6' y='6' width='52' height='52' rx='14' fill='%23232120'/><path d='M32 14 L32 40 M22 32 L32 42 L42 32' stroke='%23e0a33b' stroke-width='3.5' fill='none' stroke-linecap='round' stroke-linejoin='round'/><path d='M18 48 L46 48' stroke='%23e0a33b' stroke-width='3.5' stroke-linecap='round'/></svg>"/>
<link rel="preconnect" href="https://fonts.googleapis.com"/>
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin/>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet"/>
<style>
  /* ──────────────────────────────────────────────────────────────────
     Design tokens. Dark is the default theme; [data-theme="light"] on
     <html> flips the surface + text + border + accent ramp. Tinted
     chips/pills/health lights are derived with color-mix() against the
     current surface token, so they adapt to either theme automatically
     instead of needing a hand-tuned value per theme.
     ────────────────────────────────────────────────────────────────── */
  /* Palette: warm charcoal + a confident gold (the "trove") + a cool teal
     secondary. Flat color only, no gradients. Deliberately NOT the SaaS
     blue/indigo-on-near-black look. card-top == card-bot so any surface that
     still asks for a gradient renders flat. */
  :root {
    /* Surfaces (page → card → raised) */
    --bg: #1a1815;
    --bg-2: #232120;
    --bg-3: #2e2b28;
    --sunken: #121110;        /* code / log viewer (stays dark in both themes) */
    --card-top: #232120;
    --card-bot: #232120;
    --header-bg: #1e1c1a;
    --th-bg: #1e1c1a;
    --row-hover: #2a2825;
    --input-bg: #1a1815;
    --page-glow: transparent;
    /* Lines */
    --border: #363330;
    --border-2: #49453f;
    /* Text ramp (warm) */
    --text: #ece7de;
    --text-2: #aaa399;
    --text-3: #7a746b;
    /* Brand + semantic */
    --accent: #e0a33b;              /* gold */
    --accent-2: #c6872a;            /* deep gold (hover / borders) */
    --accent-contrast: #2a1d07;     /* readable text ON the gold accent */
    --good: #4cae7c;
    --warn: #d4842e;
    --bad: #d9534f;
    --purple: #4fa396;              /* repurposed to a cool teal secondary */
    /* Derived */
    --ring: color-mix(in srgb, var(--accent) 40%, transparent);
    --shadow: 0 1px 2px #00000033;
    --shadow-lg: 0 18px 48px #00000066;
    /* Type */
    --font-display: "Space Grotesk", "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    --font-body: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    --font-mono: "JetBrains Mono", "SFMono-Regular", Consolas, monospace;
    --fs-xs: 11px; --fs-sm: 12.5px; --fs-md: 14px; --fs-lg: 17px; --fs-xl: 21px; --fs-2xl: 26px;
    /* Radius + spacing */
    --r-sm: 6px; --r-md: 9px; --r-lg: 14px; --r-pill: 999px;
    --sp-1: 4px; --sp-2: 8px; --sp-3: 12px; --sp-4: 16px; --sp-5: 20px; --sp-6: 24px;
    /* Motion */
    --ease: cubic-bezier(.2, .7, .3, 1);
    --dur: .18s;
    color-scheme: dark;
  }
  :root[data-theme="light"] {
    --bg: #f3efe7;            /* warm paper */
    --bg-2: #ffffff;
    --bg-3: #ece7dd;
    --sunken: #121110;        /* keep terminals/log dark on light theme */
    --card-top: #ffffff;
    --card-bot: #ffffff;
    --header-bg: #fbf9f4;
    --th-bg: #f0ebe1;
    --row-hover: #f4efe5;
    --input-bg: #ffffff;
    --page-glow: transparent;
    --border: #e4ddd0;
    --border-2: #d3caba;
    --text: #231f18;
    --text-2: #5e574b;
    --text-3: #8c8477;
    --accent: #ad7513;        /* gold, darkened for contrast on paper */
    --accent-2: #8f6010;
    --accent-contrast: #ffffff;
    --good: #2e8b57;
    --warn: #b0741a;
    --bad: #c0392b;
    --purple: #2c7a6e;        /* teal */
    --shadow: 0 1px 2px #2a211533;
    --shadow-lg: 0 18px 48px #2a211526;
    color-scheme: light;
  }
  @media (max-width: 600px) {
    :root { --fs-2xl: 22px; --fs-xl: 19px; }
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; max-width: 100%; overflow-x: hidden; }
  img, svg, video, canvas { max-width: 100%; }
  /* Any element can be given this to let a wide child (e.g. a table) scroll
     inside it instead of pushing the page wider. */
  .scroll-x { overflow-x: auto; -webkit-overflow-scrolling: touch; }
  body {
    font: 14px/1.55 var(--font-body);
    background: var(--bg);
    color: var(--text);
    min-height: 100vh;
    -webkit-font-smoothing: antialiased;
    text-rendering: optimizeLegibility;
    transition: background-color var(--dur) var(--ease), color var(--dur) var(--ease);
  }
  header {
    background: var(--header-bg);
    padding: 12px 24px; border-bottom: 1px solid var(--border);
    display: flex; align-items: center; gap: 14px;
    position: sticky; top: 0; z-index: 500;
    /* overflow: visible is the default but the sticky + backdrop-filter
       still creates a stacking context that traps tooltips to within its
       own layer. Keep nothing here that clips (no overflow: hidden). */
  }
  .brand { display: flex; align-items: center; gap: 11px; }
  .brand .logo {
    width: 34px; height: 34px; border-radius: 9px; flex: 0 0 auto;
    background: var(--accent); color: var(--accent-contrast);
    display: flex; align-items: center; justify-content: center;
  }
  .brand .logo svg { width: 20px; height: 20px; }
  .brand h1 { margin: 0; font-family: var(--font-display); font-size: 21px; font-weight: 600;
              letter-spacing: -.4px; color: var(--text); line-height: 1.05; white-space: nowrap; }
  .brand .tagline { color: var(--text-3); font-size: 10.5px; font-weight: 500;
                    letter-spacing: 1.2px; text-transform: uppercase; white-space: nowrap; }
  /* Responsive header: wrap to stacked rows on narrow screens instead of
     overflowing. The controls drop to their own full-width row. */
  @media (max-width: 820px) {
    header { flex-wrap: wrap; gap: 10px 12px; padding: 10px 16px; }
    header .header-spacer { display: none; }
    header .status-pill { margin-left: auto; }
    #archive-controls, #live-controls { width: 100%; flex-wrap: wrap; }
    #archive-controls button, #live-controls button { flex: 1 1 auto; justify-content: center; }
  }
  @media (max-width: 560px) {
    .brand .tagline { display: none; }
    .tab-bar { order: 5; width: 100%; }
    .tab-btn { flex: 1 1 auto; justify-content: center; }
  }
  .status-pill {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 5px 11px; border-radius: 8px; background: var(--bg-3);
    border: 1px solid var(--border); font-size: 12px; color: var(--text-2);
  }
  .status-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--text-3); }
  .status-dot.running { background: var(--good); box-shadow: 0 0 8px color-mix(in srgb, var(--good) 50%, transparent); animation: pulse 1.8s infinite; }
  .status-dot.error { background: var(--bad); }
  @keyframes pulse { 0%,100%{opacity:1;} 50%{opacity:.4;} }
  @keyframes spin { to { transform: rotate(360deg); } }
  .spin { animation: spin 1s linear infinite; transform-origin: 50% 50%; }
  .container { max-width: 1480px; margin: 0 auto; padding: 20px 24px; }
  @media (max-width: 560px) { .container { padding: 14px 16px; } }
  .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 18px; }
  @media (max-width: 1100px) { .grid { grid-template-columns: 1fr; } }
  @media (max-width: 560px) { .card { padding: 15px 16px; } }
  .card {
    background: var(--bg-2);
    border: 1px solid var(--border); border-radius: var(--r-lg);
    padding: 18px 20px; margin-bottom: 18px;
    box-shadow: var(--shadow);
    min-width: 0;                 /* grid/flex item must be allowed to shrink */
    overflow-wrap: anywhere;      /* long unbreakable strings wrap, never widen */
  }
  .grid > * { min-width: 0; }
  .card h2 {
    margin: 0 0 12px 0; font-size: 13px; font-weight: 600;
    color: var(--text-2); text-transform: uppercase; letter-spacing: .8px;
    display: flex; align-items: center; gap: 8px;
  }
  .card h2 .icon { width: 15px; height: 15px; color: var(--accent); flex-shrink: 0; }

  button {
    background: var(--bg-3); color: var(--text); border: 1px solid var(--border-2);
    padding: 8px 14px; border-radius: var(--r-md); cursor: pointer;
    font-size: 13px; font-weight: 500; font-family: inherit; line-height: 1.2;
    transition: background-color var(--dur) var(--ease), border-color var(--dur) var(--ease),
                transform var(--dur) var(--ease), box-shadow var(--dur) var(--ease), filter var(--dur) var(--ease);
    display: inline-flex; align-items: center; gap: 6px;
  }
  button:hover { background: color-mix(in srgb, var(--bg-3) 70%, var(--text) 8%); border-color: var(--border-2); }
  button:active { transform: scale(.96); }
  @media (prefers-reduced-motion: reduce) { button:active { transform: none; } }
  button:focus-visible { outline: none; box-shadow: 0 0 0 3px var(--ring); }
  /* Inline SVG icons inside buttons/badges: never let them shrink in a flex
     row, and keep the stroke from looking heavier than the label next to it. */
  .ic { flex: 0 0 auto; vertical-align: -.125em; }
  button .ic { opacity: .85; }
  button:hover .ic { opacity: 1; }
  button:disabled .ic { opacity: .5; }
  /* "Currently downloading", a disabled button alone reads as "unavailable",
     which is indistinguishable from "busy". This says which one it is. */
  button.is-active { opacity: 1 !important; cursor: default; }
  button.primary.is-active { background: var(--accent-2); border-color: var(--accent-2); }
  button.is-active .ic { opacity: 1; animation: pulse 1.6s ease-in-out infinite; }
  button.primary { background: var(--accent); border-color: var(--accent);
                   color: var(--accent-contrast); font-weight: 600; }
  button.primary:hover { filter: brightness(1.06); }
  button.danger { background: var(--bad); border-color: var(--bad); color: #fff; font-weight: 600; }
  button.danger:hover { filter: brightness(1.06); }
  button.success { background: var(--good); border-color: var(--good); color: #fff; font-weight: 600; }
  button.success:hover { filter: brightness(1.06); }
  button.warn { background: var(--warn); border-color: var(--warn); color: #231402; font-weight: 600; }
  button.warn:hover { filter: brightness(1.06); }
  button.ghost { background: transparent; border-color: var(--border); }
  button.ghost:hover { background: var(--bg-3); border-color: var(--border-2); }
  button:disabled { opacity: 0.4; cursor: not-allowed; filter: none; transform: none; }
  button:disabled:hover { background: var(--bg-3); border-color: var(--border-2); }
  button.primary:disabled:hover, button.danger:disabled:hover,
  button.success:disabled:hover, button.warn:disabled:hover { filter: none; }
  button.xs { padding: 4px 9px; font-size: 11px; border-radius: var(--r-sm); gap: 4px; }

  input[type="text"], input[type="password"], input[type="number"], textarea, select {
    width: 100%; background: var(--input-bg); color: var(--text);
    border: 1px solid var(--border); border-radius: var(--r-sm);
    padding: 8px 10px; font-size: 13px; font-family: inherit;
    transition: border-color .15s, box-shadow .15s;
  }
  input:focus, textarea:focus, select:focus {
    outline: none; border-color: var(--accent); box-shadow: 0 0 0 3px var(--ring);
  }
  input::placeholder, textarea::placeholder { color: var(--text-3); }
  textarea { resize: vertical; min-height: 100px; }

  table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  th, td { text-align: left; padding: 7px 10px; border-bottom: 1px solid var(--border); }
  th { background: var(--th-bg); font-weight: 600; color: var(--text-2); position: sticky; top: 0;
       text-transform: uppercase; font-size: 11px; letter-spacing: .5px; }
  tbody tr { transition: background .12s; }
  tbody tr:hover { background: var(--row-hover); }
  td.mono { font-family: "JetBrains Mono", Consolas, monospace; font-size: 11.5px; color: var(--text-2); }

  .log-viewer {
    background: var(--sunken); color: #c8d0da; border: 1px solid var(--border);
    border-radius: 8px; padding: 10px 12px; height: 320px; overflow: auto;
    font-family: "JetBrains Mono", Consolas, monospace;
    font-size: 11.5px; white-space: pre-wrap; line-height: 1.45;
  }
  .log-viewer .INFO { color: #c8d0da; }
  .log-viewer .WARN, .log-viewer .WARNING { color: var(--warn); }
  .log-viewer .ERROR { color: var(--bad); }
  .log-viewer .DEBUG { color: var(--text-3); }

  .pill {
    display: inline-block; padding: 2px 8px; border-radius: 7px; font-size: 11px;
    background: var(--bg-3); color: var(--text-2); border: 1px solid var(--border-2);
    font-weight: 500;
  }
  .pill.ok { background: color-mix(in srgb, var(--good) 16%, var(--bg-2)); color: var(--good); border-color: color-mix(in srgb, var(--good) 40%, var(--bg-2)); }
  .pill.fail { background: color-mix(in srgb, var(--bad) 16%, var(--bg-2)); color: var(--bad); border-color: color-mix(in srgb, var(--bad) 40%, var(--bg-2)); }
  .pill.private { background: color-mix(in srgb, var(--warn) 16%, var(--bg-2)); color: var(--warn); border-color: color-mix(in srgb, var(--warn) 40%, var(--bg-2)); }
  .pill.info { background: color-mix(in srgb, var(--accent) 16%, var(--bg-2)); color: var(--accent); border-color: color-mix(in srgb, var(--accent) 40%, var(--bg-2)); }
  .pill.custom { background: color-mix(in srgb, var(--purple) 16%, var(--bg-2)); color: var(--purple); border-color: color-mix(in srgb, var(--purple) 40%, var(--bg-2)); }
  .pill.ytdlp { background: color-mix(in srgb, var(--accent) 14%, var(--bg-2)); color: color-mix(in srgb, var(--accent) 85%, var(--text)); border-color: color-mix(in srgb, var(--accent) 35%, var(--bg-2)); }

  .flex { display: flex; gap: 10px; align-items: center; }
  .mb { margin-bottom: 12px; }

  /* Add-row: one line, flex-wrap on narrow screens, input grows */
  .add-row {
    display: flex; gap: 8px; align-items: stretch;
    flex-wrap: wrap; margin-bottom: 12px;
  }
  .add-row > input[type="text"],
  .add-row > select { flex: 1 1 200px; min-width: 0; }
  .add-row > button { flex: 0 0 auto; white-space: nowrap; }
  /* Primary buttons are wider so they feel distinct */
  .add-row > button.primary { min-width: 86px; justify-content: center; }
  .add-row > button.ghost   { min-width: 72px; justify-content: center; }
  .add-row svg { flex-shrink: 0; }
  @media (max-width: 540px) {
    .add-row > input, .add-row > select, .add-row > button { flex: 1 1 100%; }
  }

  .perf-row {
    display: flex; align-items: center; gap: 10px; padding: 9px 12px;
    border: 1px solid transparent; border-radius: 7px;
    margin-bottom: 4px; cursor: pointer; transition: all .12s;
  }
  .perf-row:hover { background: var(--bg-3); border-color: var(--border); }
  .perf-row.selected { background: color-mix(in srgb, var(--accent) 16%, var(--bg-2));
                        border-color: var(--accent-2); }
  .perf-row .name { font-weight: 500; }
  .perf-row .count { margin-left: auto; color: var(--text-3); font-size: 11.5px; }
  .perf-list { max-height: clamp(200px, 50vh, 420px); overflow-y: auto; padding-right: 4px; }

  .stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-bottom: 18px; }
  @media (max-width: 768px) { .stats { grid-template-columns: repeat(2, 1fr); } }
  @media (max-width: 480px) { .stats { grid-template-columns: 1fr; } }
  .stat-box {
    background: var(--bg-2);
    border: 1px solid var(--border); border-radius: var(--r-md);
    padding: 15px 16px 14px; text-align: left; min-width: 0;
  }
  .stat-box .value { font-family: var(--font-display); font-size: var(--fs-2xl); font-weight: 600;
                     color: var(--text); line-height: 1.1; letter-spacing: -.5px;
                     overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .stat-box .label { font-size: 11px; color: var(--text-3); margin-top: 4px;
                     text-transform: uppercase; letter-spacing: .5px; display: flex; align-items: center; gap: 4px; }
  .stat-box.good .value { color: var(--good); }
  .stat-box.bad .value { color: var(--bad); }
  .stat-box.warn .value { color: var(--warn); }
  /* KPI trend sparklines: one subtle mini-chart per stat tile */
  .kpi-spark { width: 100%; height: 22px; display: block; margin-top: 10px; opacity: .72; overflow: visible; }
  .kpi-spark polyline { fill: none; stroke-width: 1.4px; stroke-linecap: round; stroke-linejoin: round;
                        vector-effect: non-scaling-stroke; }
  .kpi-spark.s-accent polyline { stroke: var(--accent); }
  .kpi-spark.s-good   polyline { stroke: var(--good); }
  .kpi-spark.s-teal   polyline { stroke: var(--purple); }
  .kpi-spark.s-warn   polyline { stroke: var(--warn); }
  .kpi-spark.s-mut    polyline { stroke: var(--text-3); }

  /* RAG health light */
  .health-pill { display: inline-flex; align-items: center; gap: 9px; padding: 8px 14px;
                 border-radius: 8px; font-size: 13px; font-weight: 600; margin-bottom: 14px;
                 border: 1px solid var(--border); max-width: 100%; }
  .health-pill .hp-dot { width: 10px; height: 10px; border-radius: 50%; flex: 0 0 auto; }
  .health-pill .hp-uptime { color: var(--text-3); font-weight: 400; font-size: 11.5px; margin-left: 4px; }
  .health-pill.green { color: var(--good); background: color-mix(in srgb, var(--good) 14%, var(--bg-2)); border-color: color-mix(in srgb, var(--good) 30%, var(--bg-2)); }
  .health-pill.green .hp-dot { background: var(--good); box-shadow: 0 0 8px var(--good); }
  .health-pill.amber { color: var(--warn); background: color-mix(in srgb, var(--warn) 15%, var(--bg-2)); border-color: color-mix(in srgb, var(--warn) 32%, var(--bg-2)); }
  .health-pill.amber .hp-dot { background: var(--warn); box-shadow: 0 0 8px var(--warn); }
  .health-pill.red   { color: var(--bad);  background: color-mix(in srgb, var(--bad) 15%, var(--bg-2)); border-color: color-mix(in srgb, var(--bad) 34%, var(--bg-2)); }
  .health-pill.red .hp-dot { background: var(--bad); box-shadow: 0 0 8px var(--bad); animation: hp-pulse 1.2s infinite; }
  @keyframes hp-pulse { 0%,100% { opacity: 1; } 50% { opacity: .35; } }

  /* Monitor widgets (sparkline / VPN / per-site / alerts / top recorders) */
  .mon-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 12px; margin-bottom: 14px; }
  .mon-card { background: var(--bg-2); border: 1px solid var(--border); border-radius: 10px; padding: 11px 13px; min-width: 0; }
  .mon-title { font-size: 11px; text-transform: uppercase; letter-spacing: .5px; color: var(--text-3); margin-bottom: 8px; display: flex; align-items: center; gap: 8px; }
  .mon-cur { color: var(--accent); font-weight: 700; text-transform: none; letter-spacing: 0; font-size: 13px; }
  .mon-spark { width: 100%; height: 46px; display: block; }
  .mon-spark polyline { vector-effect: non-scaling-stroke; }
  /* Throughput chart legend (network vs write, two colored series) */
  .mon-title.wrap { flex-wrap: wrap; row-gap: 5px; }
  .spark-legend { margin-left: auto; display: flex; gap: 12px; flex-wrap: wrap; }
  .spark-legend .lg { display: inline-flex; align-items: center; gap: 5px; font-size: 11px;
                      text-transform: none; letter-spacing: 0; color: var(--text-3); font-weight: 500; }
  .spark-legend .lg i { width: 10px; height: 3px; border-radius: 2px; display: inline-block; flex: 0 0 auto; }
  .spark-legend .lg b { color: var(--text); font-weight: 600; }
  .spark-legend .lg-net i { background: var(--purple); }
  .spark-legend .lg-wr  i { background: var(--accent); }
  .mon-sub { font-size: 11.5px; color: var(--text-3); margin-top: 6px; }
  .mon-vpn { font-size: 12.5px; line-height: 1.65; }
  .mon-vpn b { color: var(--text); } .mon-vpn .muted { color: var(--text-3); }
  .vpn-rot-row { display: flex; align-items: center; gap: 8px; margin-top: 2px; }
  .vpn-toggle { position: relative; width: 34px; height: 18px; padding: 0; border-radius: 9px;
                border: 1px solid var(--border-2); background: var(--bg-3); cursor: pointer;
                flex: 0 0 auto; transition: background .15s, border-color .15s; }
  .vpn-toggle .knob { position: absolute; top: 2px; left: 2px; width: 12px; height: 12px;
                      border-radius: 50%; background: var(--text-3); transition: left .15s, background .15s; }
  .vpn-toggle.on { background: #1f4d33; border-color: var(--good); }
  .vpn-toggle.on .knob { left: 18px; background: var(--good); }
  .vpn-toggle:disabled { opacity: .5; cursor: wait; }
  .mon-site-dots { display: flex; flex-wrap: wrap; gap: 6px; }
  .site-dot { display: inline-flex; align-items: center; gap: 5px; font-size: 11.5px; padding: 3px 8px; border-radius: 7px; background: var(--bg); border: 1px solid var(--border); }
  .site-dot .d { width: 8px; height: 8px; border-radius: 50%; flex: 0 0 auto; }
  .site-dot .d.green { background: var(--good); } .site-dot .d.amber { background: var(--warn); }
  .site-dot .d.red { background: var(--bad); box-shadow: 0 0 6px var(--bad); }
  .site-dot .d.off { background: var(--text-3); opacity: .5; }
  /* Clickable per-site recording switch */
  .site-dot.tog { cursor: pointer; user-select: none; transition: border-color .12s, background .12s, opacity .12s; }
  .site-dot.tog:hover { border-color: var(--accent); background: var(--bg-2); }
  .site-dot.tog:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
  .site-dot.tog.disabled { opacity: .55; }
  .site-dot.tog.disabled .nm { text-decoration: line-through; }
  .site-dot.tog.busy { opacity: .4; pointer-events: none; }
  .site-dot .off-tag { font-size: 9.5px; letter-spacing: .4px; color: var(--text-3); border: 1px solid var(--border); border-radius: 6px; padding: 0 3px; }
  .mon-list { max-height: 180px; overflow-y: auto; font-size: 12px; display: flex; flex-direction: column; gap: 2px; }
  .mon-list .ev { display: flex; align-items: center; gap: 8px; padding: 4px 5px; border-radius: 5px; position: relative; }
  .mon-list .ev:hover { background: var(--row-hover); }
  .mon-list .ev .lv { width: 6px; height: 6px; border-radius: 50%; flex: 0 0 auto; background: var(--text-3); }
  .mon-list .ev.WARNING .lv { background: var(--warn); }
  .mon-list .ev.ERROR .lv { background: var(--bad); }
  .mon-list .ev .t { color: var(--text-3); flex: 0 0 auto; font-variant-numeric: tabular-nums; font-size: 11px; }
  .mon-list .ev.WARNING .m { color: var(--warn); } .mon-list .ev.ERROR .m { color: var(--bad); }
  .mon-list .ev .m { color: var(--text-2); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1 1 auto; }
  .mon-list .ev .n { flex: 0 0 auto; font-size: 10px; font-weight: 700; color: var(--text-3);
                     background: color-mix(in srgb, var(--text) 10%, transparent); padding: 0 5px; border-radius: 8px; }
  .mon-list .ev .x { flex: 0 0 auto; cursor: pointer; color: var(--text-3); opacity: 0; font-size: 13px;
                     line-height: 1; padding: 0 2px; border: none; background: none; transition: opacity .12s; }
  .mon-list .ev:hover .x { opacity: 1; }
  .mon-list .ev .x:hover { color: var(--bad); }
  /* Alert toolbar in the card title */
  .alert-count { font-size: 10px; font-weight: 700; color: #fff; background: var(--bad);
                 border-radius: 8px; padding: 0 6px; min-width: 16px; text-align: center; }
  .alert-tools { display: flex; align-items: center; gap: 3px; text-transform: none; letter-spacing: 0; }
  .alert-seg, .alert-clear {
    font: inherit; font-size: 10.5px; font-weight: 600; cursor: pointer;
    padding: 3px 9px; border-radius: 8px; border: 1px solid var(--border);
    background: var(--bg); color: var(--text-3);
  }
  .alert-seg:hover, .alert-clear:hover { color: var(--text); border-color: var(--border-2); }
  .alert-seg.active { background: var(--accent-2); color: #fff; border-color: var(--accent); }
  .alert-clear { margin-left: 4px; }
  .mon-list .toprow { display: flex; justify-content: space-between; gap: 8px; padding: 2px 4px; }
  .mon-list .toprow .mb { color: var(--accent); font-weight: 600; font-variant-numeric: tabular-nums; flex: 0 0 auto; }
  .mon-list .toprow .nm { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

  /* Site picker */
  .site-tabs { display: flex; gap: 2px; background: var(--bg); padding: 3px;
               border-radius: 8px; border: 1px solid var(--border); margin-bottom: 12px; }
  .site-tabs .tab {
    flex: 1; padding: 6px 10px; text-align: center; font-size: 12px;
    border-radius: 5px; cursor: pointer; color: var(--text-2); transition: all .12s;
  }
  .site-tabs .tab.active { background: var(--bg-3); color: var(--accent); font-weight: 600; }
  .site-tabs .tab:hover:not(.active) { background: var(--row-hover); }
  .site-list { max-height: clamp(150px, 40vh, 300px); overflow-y: auto; padding: 2px;
               background: var(--bg); border: 1px solid var(--border); border-radius: 8px; }
  .site-row {
    display: flex; align-items: center; gap: 10px;
    padding: 6px 10px; border-radius: 5px;
    cursor: pointer; font-size: 12.5px; transition: background .1s;
  }
  .site-row:hover { background: var(--row-hover); }
  .site-row input { margin: 0; accent-color: var(--accent); width: 14px; height: 14px; }
  .site-row .site-name { font-weight: 500; flex: 1; }
  .site-row .site-badge { font-size: 10px; padding: 1px 6px; border-radius: 8px;
                          background: var(--bg-3); color: var(--text-3); }
  .site-row .auth-icon {
    width: 12px; height: 12px; color: var(--warn);
    display: inline-flex; align-items: center; position: relative;
  }
  .site-row .auth-icon[data-status="ok"] { color: var(--good); }
  .site-row .auth-icon[data-status="partial"] { color: var(--warn); }
  .site-row .auth-icon[data-status="none"] { color: var(--text-3); }

  /* Progress bar */
  .progress-card { padding: 16px 20px; background: color-mix(in srgb, var(--accent) 10%, var(--bg-2));
                    border: 1px solid #1e4773; }
  .progress-card h2 { color: var(--accent); }
  .dl-active { margin-bottom: 10px; padding: 10px 12px;
                background: #0b1320; border: 1px solid #1c2438; border-radius: 8px;
                transition: border-color .18s, background .18s, opacity .18s; }
  .dl-active:hover { border-color: #284a77; }
  .dl-active.cancelling { opacity: 0.55; border-color: #5b2a2a; background: #1a0f14; }
  .dl-active .top { display: flex; align-items: center; gap: 10px; font-size: 12.5px; margin-bottom: 6px; }
  .dl-active .top .title { flex: 1; color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .dl-active .top .meta { color: var(--text-3); font-size: 11.5px; font-family: "JetBrains Mono", monospace; }
  .dl-cancel {
    display: inline-flex; align-items: center; justify-content: center;
    width: 24px; height: 24px; padding: 0; margin: 0;
    background: transparent; color: var(--text-3);
    border: 1px solid #2a3244; border-radius: 6px;
    cursor: pointer; font-size: 13px; line-height: 1;
    transition: all .15s ease; flex-shrink: 0;
  }
  .dl-cancel:hover {
    background: #3d1420; color: #ff6b7d; border-color: #7a2b3b;
    transform: scale(1.05);
  }
  .dl-cancel:active { transform: scale(0.95); }
  .dl-cancel:disabled { opacity: .5; cursor: not-allowed; transform: none; }
  .dl-cancel svg { width: 12px; height: 12px; }
  .progress-bar {
    height: 8px; background: #0a0e18; border-radius: 4px; overflow: hidden;
    position: relative; border: 1px solid #1c2438;
  }
  .progress-bar .fill {
    height: 100%; width: 0;
    background: var(--accent);
    background-size: 200% 100%; animation: shimmer 2.5s linear infinite;
    transition: width .3s;
  }
  @keyframes shimmer { 0%{background-position:0% 0;} 100%{background-position:200% 0;} }
  .dl-empty { color: var(--text-3); font-size: 12.5px; padding: 12px; text-align: center; }

  .phase-panel {
    background: #0b1320; border: 1px solid #1c2438; border-radius: 8px;
    padding: 10px 12px; margin-bottom: 10px;
  }
  .phase-panel.done { background: #0b2318; border-color: #1d4d31; }
  .phase-panel .phase-line {
    display: flex; align-items: baseline; gap: 10px; margin-bottom: 6px;
  }
  .phase-panel .phase-label {
    font-size: 12.5px; font-weight: 600; color: var(--accent);
  }
  .phase-panel.done .phase-label { color: var(--good); }
  .phase-panel .phase-meta {
    margin-left: auto; font-size: 11.5px; color: var(--text-3);
    font-family: "JetBrains Mono", Consolas, monospace;
  }
  .phase-panel code {
    background: var(--bg-3); padding: 1px 5px; border-radius: 3px;
    font-size: 10.5px; color: var(--accent);
  }

  .hits-row {
    padding: 8px 12px; background: #0a1320; border: 1px solid #1c2438;
    border-radius: 8px; margin-bottom: 10px; line-height: 1.9;
    font-size: 12px;
  }
  .hits-row .hits-label {
    color: var(--text-3); margin-right: 6px; font-weight: 500;
  }
  .pill.hit-pill {
    background: #103d1d; color: #6dea8c; border-color: #225a2d;
  }
  .hit-pill-link {
    display: inline-flex; align-items: center; gap: 5px;
    text-decoration: none;
    transition: background .14s, color .14s, border-color .14s, transform .14s;
    cursor: pointer;
  }
  .hit-pill-link:hover {
    background: #1b5a2e; color: #9cff9c; border-color: #2f7d42;
    transform: translateY(-1px);
    box-shadow: 0 3px 8px #0f3b1f60;
  }
  .hit-pill-link .ext-icon {
    width: 10px; height: 10px; opacity: 0.7; flex-shrink: 0;
    margin-left: 1px; transition: opacity .14s;
  }
  .hit-pill-link:hover .ext-icon { opacity: 1; }

  /* Clickable video title in active download row */
  .dl-active .top .title.clickable {
    cursor: pointer;
    transition: color .15s, text-decoration-color .15s;
    text-decoration: underline dashed transparent;
    text-underline-offset: 3px;
  }
  .dl-active .top .title.clickable:hover {
    color: var(--accent);
    text-decoration-color: var(--accent);
  }

  /* Tooltips, use max z-index + escape via filter so cards can't clip */
  [data-tip] { position: relative; }
  [data-tip]:hover::after,
  [data-tip]:focus-visible::after {
    content: attr(data-tip);
    position: absolute;
    z-index: 9999;
    bottom: calc(100% + 6px);
    left: 50%;
    transform: translateX(-50%);
    background: #0a0e18;
    color: var(--text);
    padding: 6px 10px;
    border-radius: 6px;
    font-size: 11.5px;
    line-height: 1.3;
    white-space: nowrap;
    border: 1px solid var(--border-2);
    box-shadow: 0 4px 12px #00000080;
    pointer-events: none;
    opacity: 0;
    animation: tip-in .14s ease-out forwards;
    animation-delay: .35s;
  }
  [data-tip]:hover::before,
  [data-tip]:focus-visible::before {
    content: '';
    position: absolute;
    z-index: 9999;
    bottom: calc(100% + 2px);
    left: 50%;
    transform: translateX(-50%);
    border: 4px solid transparent;
    border-top-color: var(--border-2);
    pointer-events: none;
    opacity: 0;
    animation: tip-in .14s ease-out forwards;
    animation-delay: .35s;
  }
  @keyframes tip-in { from { opacity: 0; transform: translateX(-50%) translateY(2px); }
                        to   { opacity: 1; transform: translateX(-50%) translateY(0); } }
  @keyframes tip-in-down { from { opacity: 0; transform: translateX(-50%) translateY(-2px); }
                            to   { opacity: 1; transform: translateX(-50%) translateY(0); } }

  /* Tooltips on header buttons: flip to BELOW the element, since going
     above would put them off the top of the viewport (header is sticky-top-0).
     Also applies to any element explicitly marked data-tip-pos="bottom". */
  header [data-tip]:hover::after,
  header [data-tip]:focus-visible::after,
  [data-tip-pos="bottom"][data-tip]:hover::after,
  [data-tip-pos="bottom"][data-tip]:focus-visible::after {
    bottom: auto;
    top: calc(100% + 6px);
    animation-name: tip-in-down;
  }
  header [data-tip]:hover::before,
  header [data-tip]:focus-visible::before,
  [data-tip-pos="bottom"][data-tip]:hover::before,
  [data-tip-pos="bottom"][data-tip]:focus-visible::before {
    bottom: auto;
    top: calc(100% + 2px);
    border-top-color: transparent;
    border-bottom-color: var(--border-2);
    animation-name: tip-in-down;
  }

  /* Cards need visible overflow so tooltips can escape, but inner panels
     with internal scroll areas keep their overflow for real content. */
  .card { overflow: visible; }

  /* Config */
  .config-table { font-size: 13px; }
  .config-table td { padding: 6px 4px; border: none; }
  .config-table td:first-child { color: var(--text-3); width: 42%; font-size: 12.5px; }
  .config-table td:last-child { padding-left: 10px; }
  .config-table tr:not(:last-child) td { border-bottom: 1px solid var(--border); }

  /* Auth panel */
  .auth-site { padding: 10px 12px; border: 1px solid var(--border);
                border-radius: 8px; margin-bottom: 8px; background: var(--bg); }
  .auth-site .header { display: flex; align-items: center; gap: 8px; margin-bottom: 5px; }
  .auth-site .header .title { font-weight: 600; flex: 1; }
  .auth-site .header .status {
    font-size: 10.5px; padding: 2px 8px; border-radius: 8px;
  }
  .auth-site .status.ok { background: color-mix(in srgb, var(--good) 16%, var(--bg-2)); color: var(--good); }
  .auth-site .status.partial { background: color-mix(in srgb, var(--warn) 16%, var(--bg-2)); color: var(--warn); }
  .auth-site .status.none { background: color-mix(in srgb, var(--bad) 16%, var(--bg-2)); color: var(--bad); }
  .auth-site .why { color: var(--text-3); font-size: 12px; margin-bottom: 6px; }
  .auth-site .cookies { font-size: 11.5px; color: var(--text-2); }
  .auth-site .cookies code { background: var(--bg-3); padding: 1px 5px;
                              border-radius: 3px; font-size: 11px; color: var(--accent); }
  .auth-site details { margin-top: 6px; }
  .auth-site details summary { cursor: pointer; color: var(--accent);
                                font-size: 12px; padding: 3px 0; }

  /* Toasts, stacking container */
  #toast-stack {
    position: fixed; top: 74px; right: 24px; z-index: 2000;
    display: flex; flex-direction: column; gap: 8px; max-width: min(420px, 90vw);
    pointer-events: none;
  }
  #toast-stack .toast-item {
    padding: 12px 16px;
    background: var(--accent);
    color: var(--accent-contrast); border-radius: var(--r-md); font-size: 13px; font-weight: 600;
    box-shadow: var(--shadow-lg);
    border: 1px solid var(--accent-2);
    animation: toast-in .28s cubic-bezier(.2,.9,.3,1.4);
    pointer-events: auto;
    display: flex; align-items: center; gap: 10px;
  }
  #toast-stack .toast-item.hide { animation: toast-out .25s forwards; }
  #toast-stack .toast-item.error { background: var(--bad); border-color: var(--bad); color: #fff; }
  #toast-stack .toast-item.success { background: var(--good); border-color: var(--good); color: #fff; }
  #toast-stack .toast-item.info { background: var(--bg-3); border-color: var(--border-2); color: var(--text); }
  #toast-stack .toast-item .icon-small { flex-shrink: 0; width: 15px; height: 15px; opacity: .9; }
  @keyframes toast-in {
    0%   { opacity: 0; transform: translateY(-14px) scale(.92); }
    100% { opacity: 1; transform: translateY(0) scale(1); }
  }
  @keyframes toast-out {
    0%   { opacity: 1; transform: translateX(0); }
    100% { opacity: 0; transform: translateX(40px); }
  }
  /* Back-compat (old .toast if still referenced) */
  .toast { display: none; }

  /* Modal backdrop blur */
  .modal-backdrop { backdrop-filter: blur(4px); -webkit-backdrop-filter: blur(4px); }
  .modal-backdrop.show { animation: modal-in .2s ease-out; }
  @keyframes modal-in { from { opacity: 0; } to { opacity: 1; } }
  .modal-card { animation: card-in .24s cubic-bezier(.2,.9,.3,1.2); }
  @keyframes card-in { from { opacity: 0; transform: translateY(-10px) scale(.97); }
                         to { opacity: 1; transform: translateY(0) scale(1); } }

  /* Scrollbar polish (Webkit) */
  *::-webkit-scrollbar { width: 10px; height: 10px; }
  *::-webkit-scrollbar-track { background: transparent; }
  *::-webkit-scrollbar-thumb { background: var(--border-2); border-radius: 5px;
                                border: 2px solid transparent; background-clip: padding-box; }
  *::-webkit-scrollbar-thumb:hover { background: #4d5570;
                                      border: 2px solid transparent; background-clip: padding-box; }

  /* Professional confirm / prompt dialog */
  .modal-card.dialog {
    width: min(440px, 92vw); padding: 0; overflow: hidden;
    background: var(--bg-2); border: 1px solid var(--border-2);
    box-shadow: 0 24px 60px #00000090;
  }
  .dialog-head { padding: 18px 20px 4px; }
  .dialog-head .icon-wrap {
    width: 38px; height: 38px; border-radius: 50%;
    display: inline-flex; align-items: center; justify-content: center;
    background: var(--bg-3); margin-bottom: 10px;
  }
  .dialog-head .icon-wrap svg { width: 20px; height: 20px; }
  .dialog-head.danger  .icon-wrap { background: color-mix(in srgb, var(--bad) 18%, var(--bg-2)); color: var(--bad); }
  .dialog-head.warn    .icon-wrap { background: color-mix(in srgb, var(--warn) 18%, var(--bg-2)); color: var(--warn); }
  .dialog-head.info    .icon-wrap { background: color-mix(in srgb, var(--accent) 16%, var(--bg-2)); color: var(--accent); }
  .dialog-head h3 { margin: 0 0 6px; font-size: 16px; font-weight: 700; }
  .dialog-head .msg { margin: 0; font-size: 13.5px; line-height: 1.55; color: var(--text-2); }
  .dialog-head .msg code { background: var(--bg-3); padding: 1px 6px; border-radius: 3px;
                            color: var(--accent); font-size: 12px; }
  .dialog-input-wrap { padding: 14px 20px 4px; }
  .dialog-input-wrap input {
    width: 100%; padding: 10px 12px; font-size: 14px;
    font-family: "JetBrains Mono", Consolas, monospace;
  }
  .dialog-actions {
    padding: 14px 20px 16px; display: flex; justify-content: flex-end; gap: 8px;
  }
  .dialog-actions button { min-width: 88px; justify-content: center; }

  /* Bulk-add modal */
  .modal-card.bulkadd {
    width: min(640px, 94vw); padding: 0; overflow: hidden;
    background: var(--bg-2); border: 1px solid var(--border-2);
    box-shadow: 0 24px 60px #00000080;
  }
  .bulkadd-head {
    padding: 18px 20px 12px; display: flex; align-items: flex-start; gap: 12px;
    border-bottom: 1px solid var(--border);
  }
  .bulkadd-head h3 { margin: 0; font-size: 16px; font-weight: 700; }
  .bulkadd-head p { margin: 4px 0 0; font-size: 12.5px; }
  .modal-card.bulkadd textarea {
    width: 100%; min-height: 220px; resize: vertical;
    background: var(--bg); color: var(--text); border: none; outline: none;
    padding: 14px 20px; font: 13px "JetBrains Mono", Consolas, monospace;
    border-bottom: 1px solid var(--border); border-radius: 0;
  }
  .bulkadd-actions {
    padding: 12px 20px; display: flex; align-items: center; gap: 8px;
  }

  /* Live settings modal */
  .modal-card.livesettings-card {
    width: min(640px, 94vw); padding: 0; overflow: hidden;
    background: var(--bg-2); border: 1px solid var(--border-2);
    box-shadow: 0 24px 60px #00000090;
    display: flex; flex-direction: column;
    max-height: 88vh;
  }
  .livesettings-head {
    padding: 18px 22px 14px; display: flex; align-items: flex-start; gap: 12px;
    border-bottom: 1px solid var(--border);
    background: var(--bg-2);
  }
  .livesettings-head h3 {
    margin: 0; font-size: 16.5px; font-weight: 700;
    display: inline-flex; align-items: center; gap: 8px;
  }
  .livesettings-head p { margin: 4px 0 0; font-size: 12.5px; }
  .livesettings-body {
    padding: 8px 22px 18px; overflow-y: auto; flex: 1;
  }
  .ls-section {
    padding: 14px 0; border-bottom: 1px solid var(--border);
  }
  .ls-section:last-child { border-bottom: none; }
  .ls-section-title {
    font-size: 10.5px; color: var(--text-3); font-weight: 600;
    letter-spacing: 1px; text-transform: uppercase; margin-bottom: 10px;
  }
  .ls-row {
    display: grid; grid-template-columns: 1fr auto;
    align-items: center; gap: 12px; padding: 6px 0;
    min-height: 32px;
  }
  .ls-row label {
    font-size: 13px; color: var(--text); font-weight: 500;
    display: inline-flex; align-items: center; gap: 6px;
  }
  .ls-row .ls-unit {
    color: var(--text-3); font-size: 11px; font-weight: 400;
    font-family: "JetBrains Mono", monospace;
    padding: 1px 6px; background: var(--bg-3); border-radius: 4px;
  }
  .ls-row input[type="number"] {
    width: 130px; text-align: right;
    background: var(--bg); border: 1px solid var(--border-2); color: var(--text);
    padding: 6px 10px; border-radius: 6px; font-size: 13px;
    font-family: "JetBrains Mono", monospace;
    transition: border-color .15s;
  }
  .ls-row input[type="number"]:focus {
    outline: none; border-color: var(--accent);
    box-shadow: 0 0 0 3px var(--ring);
  }
  .ls-row.switch-row { grid-template-columns: 1fr auto; }

  /* iOS-style toggle */
  .switch {
    position: relative; display: inline-block; width: 40px; height: 22px;
  }
  .switch input { opacity: 0; width: 0; height: 0; }
  .switch .slider {
    position: absolute; cursor: pointer; inset: 0;
    background: var(--bg-3); border: 1px solid var(--border-2);
    transition: .2s; border-radius: 22px;
  }
  .switch .slider::before {
    content: ''; position: absolute; height: 16px; width: 16px;
    left: 2px; bottom: 2px; background: var(--text-3);
    transition: .2s; border-radius: 50%;
  }
  .switch input:checked + .slider {
    background: var(--accent);
    border-color: var(--accent);
  }
  .switch input:checked + .slider::before {
    transform: translateX(17px); background: #fff;
  }
  .livesettings-actions {
    padding: 12px 22px; display: flex; align-items: center; gap: 8px;
    border-top: 1px solid var(--border); background: var(--bg);
  }
  .livesettings-actions button { min-width: 110px; }
  .livesettings-actions button.primary { margin-left: auto; }
  .file-btn {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 7px 14px; background: var(--bg-3); color: var(--text);
    border: 1px solid var(--border-2); border-radius: 7px; cursor: pointer;
    font-size: 13px; font-weight: 500; transition: all .15s;
  }
  .file-btn:hover { background: color-mix(in srgb, var(--bg-3) 70%, var(--text) 8%); border-color: var(--border-2); }

  /* Skeleton loaders (flat + opacity pulse, no gradient) */
  .skel {
    background: var(--bg-3);
    animation: skel 1.4s ease-in-out infinite;
    border-radius: 4px;
  }
  @keyframes skel { 0%, 100% { opacity: 1; } 50% { opacity: .5; } }

  .muted { color: var(--text-3); font-size: 11.5px; }
  .clickable { cursor: pointer; }

  /* Video preview modal */
  .modal-backdrop {
    position: fixed; inset: 0; background: #000000b0;
    /* Above the sticky header (500) and everything else so a modal is never
       clipped by page chrome. Toasts (2000) + tooltips (9999) still layer above
       so save confirmations and hints show over an open modal. */
    display: none; align-items: center; justify-content: center; z-index: 1000;
  }
  .modal-backdrop.show { display: flex; }
  .modal-card {
    background: var(--bg-2); border: 1px solid var(--border); border-radius: 12px;
    max-width: 90vw; max-height: 90vh; padding: 14px;
  }
  .modal-card video { max-width: 85vw; max-height: 75vh; border-radius: 8px; }
  .modal-card .top { display: flex; align-items: center; margin-bottom: 10px; }
  .modal-card .top .title { flex: 1; font-weight: 600; margin-right: 10px; }

  /* Filter chip row */
  .filter-row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-bottom: 10px; }
  .filter-row input, .filter-row select { width: auto; min-width: 120px; }

  /* ── Library ─────────────────────────────────────────────────────────── */
  .lib-meta { display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
    margin-bottom: 12px; font-size: var(--fs-sm); color: var(--text-2); min-width: 0; }
  .lib-meta .lib-root { font-family: var(--font-mono); font-size: var(--fs-xs);
    color: var(--text-3); background: color-mix(in srgb, var(--text) 7%, transparent);
    padding: 2px 7px; border-radius: var(--r-sm); max-width: 100%;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .lib-player-wrap { display: flex; align-items: center; gap: 6px; margin-left: auto; }
  .lib-player-wrap label { font-size: var(--fs-xs); color: var(--text-3);
    text-transform: uppercase; letter-spacing: .06em; white-space: nowrap; }
  .lib-filters input[type="date"] { min-width: 140px; }
  .lib-date-sep { color: var(--text-3); font-size: var(--fs-sm); }
  table th.sortable { cursor: pointer; user-select: none; white-space: nowrap; }
  table th.sortable:hover { color: var(--accent); }
  table th.sortable .sort-caret { opacity: 0; margin-left: 4px; transition: opacity var(--dur) var(--ease); }
  table th.sortable.sorted .sort-caret { opacity: 1; }
  table th.sortable:focus-visible { outline: none; box-shadow: inset 0 0 0 2px var(--ring); }
  .lib-site-chip { display: inline-block; padding: 2px 8px; border-radius: var(--r-pill);
    background: var(--bg-3); border: 1px solid var(--border-2);
    font-size: var(--fs-xs); color: var(--text-2); white-space: nowrap; }
  .lib-dur { font-family: var(--font-mono); color: var(--text-2); }
  .lib-dur.pending { color: var(--text-3); }
  .lib-user { font-weight: 600; color: var(--text); word-break: break-word; }
  .lib-file { font-family: var(--font-mono); font-size: var(--fs-xs); color: var(--text-3);
    word-break: break-all; }
  .lib-play-btn { display: inline-flex; align-items: center; gap: 5px; }
  .lib-subtabs { display: flex; gap: 6px; margin-bottom: 14px; flex-wrap: wrap; }
  .lib-seg { display: inline-flex; align-items: center; gap: 7px;
    padding: 8px 14px; border-radius: var(--r-md); background: var(--bg-2);
    border: 1px solid var(--border); color: var(--text-2);
    font-size: var(--fs-sm); font-weight: 600; cursor: pointer;
    transition: color var(--dur) var(--ease), background var(--dur) var(--ease), border-color var(--dur) var(--ease); }
  .lib-seg:hover { color: var(--text); background: var(--bg-3); }
  .lib-seg.active { color: var(--accent); background: var(--bg-3); border-color: var(--accent); }
  .lib-seg:focus-visible { outline: none; box-shadow: 0 0 0 3px var(--ring); }
  .lib-seg:active { transform: scale(.96); }
  .acct-run { display: inline-flex; align-items: center; gap: 6px; font-size: var(--fs-sm); }
  .acct-run .dot { width: 8px; height: 8px; border-radius: var(--r-pill); background: var(--text-3); flex: none; }
  .acct-run.on { color: var(--good); }
  .acct-run.on .dot { background: var(--good); }
  @media (max-width: 640px) {
    .lib-col-file, th.lib-col-file { display: none; }
    .lib-player-wrap { margin-left: 0; }
  }
  @media (prefers-reduced-motion: reduce) {
    .lib-seg, .lib-seg:active { transition: none; transform: none; }
    table th.sortable .sort-caret { transition: none; }
  }
  .filter-row .chip {
    padding: 4px 10px; border-radius: 8px; background: var(--bg-3);
    border: 1px solid var(--border-2); font-size: 11.5px; cursor: pointer;
    color: var(--text-2); transition: all .12s;
  }
  .filter-row .chip:hover { border-color: var(--accent); color: var(--accent); }
  .filter-row .chip.active { background: var(--accent-2); color: white; border-color: var(--accent); }

  /* Tab bar (top navigation) */
  .tab-bar { display: flex; gap: 2px; background: var(--bg); padding: 3px;
             border-radius: 9px; border: 1px solid var(--border); margin: 0 8px; }
  .tab-btn {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 7px 14px; background: transparent; border: 1px solid transparent;
    color: var(--text-2); cursor: pointer; font-size: 13px; font-weight: 500;
    border-radius: 6px; transition: all .15s; position: relative;
  }
  .tab-btn .icon { width: 14px; height: 14px; }
  .tab-btn:hover { background: var(--bg-3); color: var(--text); }
  .tab-btn.active { background: var(--bg-3); color: var(--accent);
                    border-color: var(--border-2); font-weight: 600; }
  .tab-btn .tab-badge {
    padding: 1px 7px; border-radius: 7px; font-size: 11px;
    background: var(--good); color: #06121a; font-weight: 700; line-height: 1.2;
    margin-left: 2px;
  }

  /* Pages */
  .page { display: block; }
  .page[hidden] { display: none !important; }

  /* Live model grid */
  .live-grid {
    display: grid; gap: 14px;
    grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  }
  .live-card {
    background: var(--bg-2);
    border: 1px solid var(--border); border-radius: 12px;
    padding: 14px 16px; transition: border-color .15s, transform .15s;
    position: relative; overflow: hidden;
  }
  .live-card:hover { border-color: var(--border-2); transform: translateY(-1px); }
  .live-card.recording {
    border-color: var(--good);
    box-shadow: 0 0 0 1px var(--good), 0 0 12px #4ade8030;
  }
  .live-card.recording::before {
    content: ''; position: absolute; top: 0; left: 0; right: 0; height: 2px;
    background: var(--good);
    animation: scan 2s linear infinite;
  }
  @keyframes scan {
    0% { transform: translateX(-100%); }
    100% { transform: translateX(100%); }
  }
  .live-card .top { display: flex; align-items: baseline; gap: 8px; margin-bottom: 10px; }
  .live-card .username { font-weight: 700; font-size: 15px; color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .live-card .site-chip { font-size: 10.5px; padding: 1px 6px; border-radius: 4px;
                          background: var(--bg-3); color: var(--text-2); font-family: "JetBrains Mono", monospace; }
  .live-card .status-row {
    display: flex; align-items: center; gap: 8px; margin-bottom: 10px;
    font-size: 12px;
  }
  .live-card .state-dot {
    width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0;
  }
  .live-card .state-dot.good     { background: var(--good);  box-shadow: 0 0 6px #4ade80; animation: pulse-dot 1.5s ease-in-out infinite; }
  .live-card .state-dot.accent   { background: var(--accent); box-shadow: 0 0 6px color-mix(in srgb, var(--accent) 70%, transparent); }
  .live-card .state-dot.purple   { background: var(--purple); box-shadow: 0 0 6px color-mix(in srgb, var(--purple) 70%, transparent); }
  .live-card .state-dot.warn     { background: var(--warn);   box-shadow: 0 0 6px #fbbf2450; }
  .live-card .state-dot.bad      { background: var(--bad);    box-shadow: 0 0 6px #f87171; }
  .live-card .state-dot.text-3   { background: #3a4253; }
  @keyframes pulse-dot { 0%,100%{opacity:1;} 50%{opacity:.45;} }
  .live-card .state-label { font-weight: 500; }
  .live-card .state-label.good { color: var(--good); }
  .live-card .state-label.accent { color: var(--accent); }
  .live-card .state-label.purple { color: var(--purple); }
  .live-card .state-label.warn { color: var(--warn); }
  .live-card .state-label.bad { color: var(--bad); }
  .live-card .state-label.text-3 { color: var(--text-3); }
  .live-card .meta { font-size: 11.5px; color: var(--text-3); font-family: "JetBrains Mono", monospace; }
  .live-card .actions { display: flex; gap: 6px; margin-top: 12px; }
  .live-card .actions button { flex: 1; padding: 6px 8px; }
  .live-card .actions button.icon-only { flex: 0 0 34px; padding: 6px; }
  .live-card .actions button svg { width: 12px; height: 12px; }

  /* Thumbnail header, shown when the site returned an avatar/preview */
  .live-card .hero {
    margin: -14px -16px 10px -16px;
    height: 90px;
    background-size: cover; background-position: center;
    background-color: var(--bg-3);
    position: relative; overflow: hidden;
  }
  .live-card .hero::after {
    content: ''; position: absolute; inset: 0;
    box-shadow: inset 0 -42px 30px -26px var(--card-bot);
  }
  .live-card .hero.small { height: 52px; }

  /* Badges row under status */
  .live-card .badges {
    display: flex; flex-wrap: wrap; gap: 4px 5px; margin-bottom: 8px;
  }
  .live-card .badge {
    font-size: 10.5px; padding: 1px 7px; border-radius: 11px;
    background: var(--bg-3); color: var(--text-2); border: 1px solid var(--border);
    display: inline-flex; align-items: center; gap: 3px; line-height: 1.5;
  }
  .live-card .badge.country { background: color-mix(in srgb, var(--accent) 16%, var(--bg-2)); color: color-mix(in srgb, var(--accent) 80%, var(--text)); border-color: color-mix(in srgb, var(--accent) 32%, var(--bg-2)); }
  .live-card .badge.age { background: color-mix(in srgb, var(--purple) 16%, var(--bg-2)); color: color-mix(in srgb, var(--purple) 78%, var(--text)); border-color: color-mix(in srgb, var(--purple) 32%, var(--bg-2)); }
  .live-card .badge.language { background: color-mix(in srgb, var(--good) 16%, var(--bg-2)); color: color-mix(in srgb, var(--good) 80%, var(--text)); border-color: color-mix(in srgb, var(--good) 30%, var(--bg-2)); }
  .live-card .badge.viewers { background: color-mix(in srgb, var(--bad) 15%, var(--bg-2)); color: color-mix(in srgb, var(--bad) 80%, var(--text)); border-color: color-mix(in srgb, var(--bad) 30%, var(--bg-2)); }
  .live-card .badge.duration { background: color-mix(in srgb, var(--warn) 16%, var(--bg-2)); color: color-mix(in srgb, var(--warn) 82%, var(--text)); border-color: color-mix(in srgb, var(--warn) 32%, var(--bg-2)); }
  .live-card .badge .mini-dot {
    width: 5px; height: 5px; border-radius: 50%; display: inline-block;
  }
  .live-card .tags {
    display: flex; flex-wrap: wrap; gap: 3px; margin: 0 0 8px 0;
    font-size: 10.5px; line-height: 1.4;
  }
  .live-card .tag-chip {
    background: var(--input-bg); border: 1px solid var(--border);
    color: color-mix(in srgb, var(--accent) 70%, var(--text)); padding: 1px 6px; border-radius: 10px;
  }

  /* Freq/history row */
  .live-card .freq-grid {
    display: grid; grid-template-columns: 1fr 1fr;
    gap: 4px 10px; font-size: 11px; margin-bottom: 10px;
    padding: 7px 9px; background: var(--input-bg); border-radius: 6px;
    border: 1px solid var(--border);
  }
  .live-card .freq-grid .k {
    color: var(--text-3); font-family: "JetBrains Mono", monospace; font-size: 10px;
    text-transform: uppercase; letter-spacing: .3px;
  }
  .live-card .freq-grid .v {
    color: var(--text); text-align: right;
    font-family: "JetBrains Mono", monospace; font-size: 11px;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .live-card .freq-grid .v.good    { color: var(--good); }
  .live-card .freq-grid .v.accent  { color: var(--accent); }
  .live-card .freq-grid .v.warn    { color: var(--warn); }

  .live-card.error-state { border-color: #6b2a2a; }
  .live-card.paused-state { border-color: #5a4a1e; }
  .live-card.paused-state::after {
    content: 'PAUSED'; position: absolute; top: 10px; right: 12px;
    font-size: 9.5px; font-weight: 700; letter-spacing: 1px;
    color: var(--warn); background: color-mix(in srgb, var(--warn) 18%, var(--bg-2)); padding: 2px 7px;
    border-radius: 4px; border: 1px solid color-mix(in srgb, var(--warn) 38%, var(--bg-2));
  }
  .live-card.live-now {
    background: color-mix(in srgb, var(--good) 12%, var(--bg-2));
    border-color: color-mix(in srgb, var(--good) 45%, var(--bg-2));
  }
  .live-card.live-now::after {
    content: 'LIVE'; position: absolute; top: 10px; right: 12px;
    font-size: 10px; font-weight: 700; letter-spacing: .5px;
    color: var(--good); background: color-mix(in srgb, var(--good) 18%, var(--bg-2)); padding: 2px 8px;
    border-radius: 4px; border: 1px solid color-mix(in srgb, var(--good) 40%, var(--bg-2));
    animation: pulse-dot 1.5s ease-in-out infinite;
  }

  /* Stat-box accent variant */
  .stat-box.accent .value { color: var(--accent); }

  /* Command palette */
  .modal-card.palette {
    width: min(560px, 90vw); padding: 0; overflow: hidden;
    background: var(--bg-2); border: 1px solid var(--border-2);
    box-shadow: 0 20px 60px #00000080;
  }
  .modal-card.palette input {
    border: none; background: transparent; color: var(--text);
    padding: 16px 18px; font-size: 14px; width: 100%;
    border-bottom: 1px solid var(--border);
  }
  .modal-card.palette input:focus { outline: none; box-shadow: none; border-bottom-color: var(--accent); }
  #palette-list { max-height: 340px; overflow-y: auto; padding: 4px; }
  #palette-list .pcmd {
    padding: 9px 12px; border-radius: 6px; cursor: pointer;
    display: flex; align-items: center; gap: 10px; font-size: 13px;
    color: var(--text);
  }
  #palette-list .pcmd:hover,
  #palette-list .pcmd.selected { background: var(--bg-3); }
  #palette-list .pcmd .kbd {
    margin-left: auto; font-size: 11px; color: var(--text-3);
    padding: 1px 6px; border: 1px solid var(--border-2); border-radius: 3px;
    font-family: "JetBrains Mono", monospace;
  }
  #palette-list .pcmd .desc { color: var(--text-3); font-size: 11.5px; margin-left: 4px; }
  .palette-footer {
    padding: 8px 14px; font-size: 11.5px; border-top: 1px solid var(--border);
    display: flex; gap: 16px;
  }
  .palette-footer .pf { display: inline-flex; align-items: center; gap: 5px; }
  /* Keyboard-shortcut chip */
  .kbd-chip {
    font-family: var(--font-mono); font-size: 10.5px; font-weight: 600; line-height: 1;
    color: var(--text-2); background: var(--bg-3); border: 1px solid var(--border-2);
    border-radius: 5px; padding: 3px 6px; white-space: nowrap;
  }

  /* Sort chips */
  .chip[data-sort], .chip[data-disk-sort] { background: var(--bg); }
  .chip[data-sort].active, .chip[data-disk-sort].active { background: var(--accent); color: var(--accent-contrast); border-color: var(--accent); }

  /* Add-from-browser bookmarklet card */
  .bkm-grab { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }
  .bkm-btn {
    display: inline-flex; align-items: center; gap: 8px;
    padding: 11px 20px; border-radius: var(--r-md); cursor: grab;
    font-size: 13.5px; font-weight: 700; text-decoration: none; color: var(--accent-contrast);
    background: var(--accent);
    border: 1px solid var(--accent); box-shadow: 0 6px 16px color-mix(in srgb, var(--accent) 28%, transparent);
    user-select: none; white-space: nowrap;
    transition: transform var(--dur) var(--ease), filter var(--dur) var(--ease);
  }
  .bkm-btn:hover { filter: brightness(1.05); transform: translateY(-1px); }
  .bkm-btn:active { cursor: grabbing; transform: translateY(0); }
  .bkm-btn svg { stroke: var(--accent-contrast); }
  .bkm-arrow { color: var(--text-3); font-size: 12px; display: inline-flex; align-items: center; gap: 6px; }
  @media (max-width: 520px) { .bkm-arrow { display: none; } }

  /* Theme toggle button in the header */
  .theme-toggle {
    width: 34px; height: 34px; padding: 0; justify-content: center;
    border-radius: var(--r-md); background: var(--bg-3); border: 1px solid var(--border-2);
    color: var(--text-2); flex: 0 0 auto;
  }
  .theme-toggle:hover { color: var(--text); }
  .theme-toggle svg { width: 16px; height: 16px; }
  .theme-toggle .moon { display: none; }
  .theme-toggle .sun  { display: block; }
  :root[data-theme="light"] .theme-toggle .moon { display: block; }
  :root[data-theme="light"] .theme-toggle .sun  { display: none; }

  /* Trove account chip: ties this recorder to its anonymous on-device account.
     Reads /api/trove/status; shows tier + masked id only (never the full id or
     the recovery phrase). Links to the account site on :8900. */
  .trove-acct {
    display: inline-flex; align-items: center; gap: 7px;
    padding: 5px 11px; border-radius: var(--r-pill);
    background: var(--bg-3); border: 1px solid var(--border);
    color: var(--text-2); font-size: 12px; font-weight: 500;
    text-decoration: none; white-space: nowrap; flex: 0 0 auto;
    transition: color var(--dur) var(--ease), border-color var(--dur) var(--ease);
  }
  .trove-acct[hidden] { display: none; }
  .trove-acct:hover { color: var(--text); border-color: var(--border-2); }
  .trove-acct .ic { width: 14px; height: 14px; opacity: .8; }
  .trove-acct-dot { width: 8px; height: 8px; border-radius: 50%; flex: 0 0 auto; background: var(--text-3); }
  .trove-acct.is-free  .trove-acct-dot { background: var(--accent); box-shadow: 0 0 8px color-mix(in srgb, var(--accent) 50%, transparent); }
  .trove-acct.is-paid  .trove-acct-dot { background: var(--good);   box-shadow: 0 0 8px color-mix(in srgb, var(--good) 50%, transparent); }
  .trove-acct.is-error .trove-acct-dot { background: var(--bad); }
  .trove-acct-tier { font-weight: 600; color: var(--text); }
  .trove-acct-id { color: var(--text-3); font-family: var(--font-mono); font-size: 11px; letter-spacing: -.2px; }
  @media (max-width: 720px) { .trove-acct-id { display: none; } }

  /* Non-blocking "update available" chip (auto-update notice). */
  .trove-update {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 5px 10px; border-radius: var(--r-pill); flex: 0 0 auto;
    font-size: 12px; font-weight: 600; text-decoration: none; white-space: nowrap;
    color: var(--accent); background: color-mix(in srgb, var(--accent) 14%, var(--bg-2));
    border: 1px solid color-mix(in srgb, var(--accent) 38%, var(--border));
    transition: filter var(--dur) var(--ease);
  }
  .trove-update[hidden] { display: none; }
  .trove-update:hover { filter: brightness(1.06); }
  .trove-update .ic { width: 13px; height: 13px; }

  /* Free-tier quota meter (Live area). Flat, 1px border, no gradients. */
  .trove-quota {
    display: flex; align-items: center; justify-content: space-between; gap: 14px;
    margin: 0 0 14px; padding: 12px 14px; border: 1px solid var(--border);
    border-radius: var(--r-md); background: var(--bg-2);
  }
  .trove-quota[hidden] { display: none; }
  .trove-quota.is-exhausted { border-color: color-mix(in srgb, var(--bad) 45%, var(--border)); background: color-mix(in srgb, var(--bad) 7%, var(--bg-2)); }
  .tq-left { display: flex; align-items: center; gap: 12px; min-width: 0; flex: 1 1 auto; }
  .tq-ic { width: 26px; height: 26px; flex: 0 0 auto; color: var(--accent); }
  .trove-quota.is-exhausted .tq-ic { color: var(--bad); }
  .tq-body { min-width: 0; flex: 1 1 auto; }
  .tq-title { font-size: 12.5px; font-weight: 600; color: var(--text); display: flex; align-items: baseline; gap: 7px; }
  .tq-count { font-family: var(--font-mono); font-size: 12px; font-weight: 600; color: var(--accent); }
  .trove-quota.is-exhausted .tq-count { color: var(--bad); }
  .tq-meter { height: 6px; border-radius: var(--r-pill); background: var(--bg-3); overflow: hidden; margin: 6px 0 5px; max-width: 320px; }
  .tq-fill { height: 100%; width: 0; background: var(--accent); border-radius: var(--r-pill); transition: width var(--dur) var(--ease); }
  .trove-quota.is-exhausted .tq-fill { background: var(--bad); }
  .tq-sub { font-size: 11.5px; color: var(--text-3); display: flex; flex-wrap: wrap; gap: 4px 12px; }
  .tq-cap::before { content: ""; }
  .tq-upgrade { flex: 0 0 auto; }
  @media (max-width: 560px) {
    .trove-quota { flex-wrap: wrap; }
    .tq-upgrade { width: 100%; justify-content: center; }
    .tq-meter { max-width: none; }
  }
  @media (prefers-reduced-motion: reduce) { .tq-fill { transition: none; } }

  /* Upgrade prompt modal close affordance (reuses .modal-card .dialog). */
  #upgrade-modal .modal-card { position: relative; }
  .upgrade-x { position: absolute; top: 10px; right: 10px; }

  /* My-account / usage panel (local, reads /api/trove/status only). */
  .modal-card.acct-card { position: relative; width: min(520px, 94vw); padding: 0; }
  .acct-card .acct-x { position: absolute; top: 12px; right: 12px; z-index: 1; }
  .acct-head { display: flex; align-items: center; gap: 12px; padding: 18px 20px 14px; border-bottom: 1px solid var(--border); }
  .acct-head .icon-wrap {
    width: 38px; height: 38px; flex: 0 0 auto; border-radius: var(--r-md);
    display: flex; align-items: center; justify-content: center;
    background: color-mix(in srgb, var(--accent) 16%, var(--bg-2)); color: var(--accent);
  }
  .acct-head .icon-wrap svg { width: 20px; height: 20px; }
  .acct-head h3 { margin: 0; font-size: 16px; font-weight: 700; }
  .acct-head .sub { margin: 2px 0 0; font-size: 12px; color: var(--text-3); }
  .acct-body { padding: 16px 20px 6px; }
  .acct-hero { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 14px; }
  .acct-badge {
    display: inline-flex; align-items: center; gap: 6px; padding: 4px 11px;
    border-radius: var(--r-pill); font-size: 12px; font-weight: 700;
    background: var(--bg-3); border: 1px solid var(--border); color: var(--text-2);
  }
  .acct-badge .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--text-3); flex: 0 0 auto; }
  .acct-badge.is-paid  { color: var(--good); border-color: color-mix(in srgb, var(--good) 45%, var(--border)); }
  .acct-badge.is-paid  .dot { background: var(--good); box-shadow: 0 0 8px color-mix(in srgb, var(--good) 50%, transparent); }
  .acct-badge.is-free  { color: var(--accent); border-color: color-mix(in srgb, var(--accent) 45%, var(--border)); }
  .acct-badge.is-free  .dot { background: var(--accent); box-shadow: 0 0 8px color-mix(in srgb, var(--accent) 50%, transparent); }
  .acct-badge.is-error { color: var(--bad); border-color: color-mix(in srgb, var(--bad) 45%, var(--border)); }
  .acct-badge.is-error .dot { background: var(--bad); }
  .acct-idwrap { display: inline-flex; align-items: center; gap: 7px; min-width: 0; }
  .acct-id { font-family: var(--font-mono); font-size: 12px; color: var(--text-2); overflow: hidden; text-overflow: ellipsis; }
  .acct-usage {
    margin: 0 0 14px; padding: 12px 14px; border: 1px solid var(--border);
    border-radius: var(--r-md); background: var(--bg-2);
  }
  .acct-usage[hidden] { display: none; }
  .acct-usage.is-exhausted { border-color: color-mix(in srgb, var(--bad) 45%, var(--border)); background: color-mix(in srgb, var(--bad) 7%, var(--bg-2)); }
  .acct-usage-top { display: flex; align-items: baseline; justify-content: space-between; gap: 10px; }
  .acct-usage-top .lbl { font-size: 12.5px; font-weight: 600; color: var(--text); }
  .acct-usage-top .cnt { font-family: var(--font-mono); font-size: 12px; font-weight: 600; color: var(--accent); }
  .acct-usage.is-exhausted .acct-usage-top .cnt { color: var(--bad); }
  .acct-meter { height: 6px; border-radius: var(--r-pill); background: var(--bg-3); overflow: hidden; margin: 7px 0 6px; }
  .acct-meter-fill { height: 100%; width: 0; background: var(--accent); border-radius: var(--r-pill); transition: width var(--dur) var(--ease); }
  .acct-usage.is-exhausted .acct-meter-fill { background: var(--bad); }
  .acct-usage-sub { font-size: 11.5px; color: var(--text-3); }
  .acct-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 14px; }
  .acct-tile { padding: 10px 12px; border: 1px solid var(--border); border-radius: var(--r-md); background: var(--bg-2); min-width: 0; }
  .acct-tile .k { font-size: 10.5px; text-transform: uppercase; letter-spacing: .4px; color: var(--text-3); }
  .acct-tile .v { font-size: 14px; font-weight: 600; color: var(--text); margin-top: 3px; overflow-wrap: anywhere; }
  .acct-tile .v.mono { font-family: var(--font-mono); font-size: 12.5px; }
  .acct-sec-title { font-size: 11px; text-transform: uppercase; letter-spacing: .5px; color: var(--text-3); margin: 0 0 6px; }
  .acct-log { list-style: none; margin: 0 0 14px; padding: 0; max-height: 132px; overflow-y: auto; border: 1px solid var(--border); border-radius: var(--r-md); background: var(--bg); }
  .acct-log li { display: flex; align-items: baseline; gap: 10px; padding: 7px 12px; font-size: 12px; border-bottom: 1px solid var(--border); }
  .acct-log li:last-child { border-bottom: none; }
  .acct-log li .dot { width: 6px; height: 6px; border-radius: 50%; flex: 0 0 auto; background: var(--text-3); align-self: center; }
  .acct-log li.ev-good .dot { background: var(--good); }
  .acct-log li.ev-warn .dot { background: var(--warn); }
  .acct-log li.ev-bad .dot { background: var(--bad); }
  .acct-log li .txt { flex: 1 1 auto; color: var(--text-2); min-width: 0; }
  .acct-log li .when { flex: 0 0 auto; color: var(--text-3); font-family: var(--font-mono); font-size: 11px; }
  .acct-log li.muted { color: var(--text-3); justify-content: center; }
  .acct-privacy {
    margin: 0 0 4px; padding: 10px 12px; font-size: 11.5px; line-height: 1.5; color: var(--text-3);
    background: var(--bg-2); border: 1px solid var(--border); border-radius: var(--r-md);
  }
  .acct-privacy strong { color: var(--text-2); font-weight: 600; }
  /* Locked (encrypted-at-rest) unlock prompt */
  .acct-card:not(.locked) #am-locked { display: none; }
  .am-locked { margin: 0 0 14px; padding: 14px; border: 1px solid color-mix(in srgb, var(--accent) 35%, var(--border)); border-radius: var(--r-md); background: var(--bg-2); }
  .am-locked-msg { font-size: 12.5px; color: var(--text-2); margin: 0 0 10px; line-height: 1.5; }
  .am-locked-input { width: 100%; padding: 8px 10px; border: 1px solid var(--border-2); border-radius: var(--r-md); background: var(--bg); color: var(--text); font-size: 13px; margin-bottom: 8px; }
  .am-locked-input:focus { outline: none; border-color: var(--accent); box-shadow: 0 0 0 3px var(--ring); }
  .am-locked-err { color: var(--bad); font-size: 12px; margin: 0 0 8px; }
  .am-locked-err[hidden] { display: none; }
  .acct-card.locked #am-usage, .acct-card.locked #am-grid, .acct-card.locked .acct-sec-title,
  .acct-card.locked #am-bridge, .acct-card.locked #am-activity, .acct-card.locked .acct-privacy { display: none !important; }
  .acct-actions { display: flex; align-items: center; gap: 8px; padding: 12px 20px 18px; flex-wrap: wrap; }
  .acct-actions .spacer { flex: 1 1 auto; }
  @media (max-width: 480px) { .acct-grid { grid-template-columns: 1fr; } }
  @media (prefers-reduced-motion: reduce) { .acct-meter-fill { transition: none; } }

  /* Remote-access (bridge) block inside the account panel */
  .am-bridge { margin: 0 0 14px; padding: 12px 14px; border: 1px solid var(--border); border-radius: var(--r-md); background: var(--bg-2); }
  .am-bridge .ab-off { font-size: 12px; color: var(--text-3); line-height: 1.5; margin: 0; }
  .am-bridge .ab-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .am-bridge .ab-note { font-size: 11.5px; color: var(--text-3); line-height: 1.5; margin: 8px 0 0; }
  .am-bridge .ab-code { font-family: var(--font-mono); font-size: 26px; font-weight: 700; letter-spacing: 4px; color: var(--accent); text-align: center; padding: 10px; border: 1px dashed var(--border-2); border-radius: var(--r-md); background: var(--sunken); }
  .am-bridge .ab-exp { font-size: 11.5px; color: var(--text-3); text-align: center; margin: 6px 0 0; }

  /* Recording-schedules modal */
  .sch-enforce { padding: 12px 14px; border: 1px solid var(--border); border-radius: var(--r-md); background: var(--bg-2); margin-bottom: 14px; }
  .sch-switch { display: flex; align-items: center; gap: 8px; font-size: 13px; font-weight: 600; color: var(--text); cursor: pointer; }
  .sch-switch input { width: 16px; height: 16px; accent-color: var(--accent); flex: 0 0 auto; }
  .sch-list { display: flex; flex-direction: column; gap: 8px; margin-bottom: 14px; }
  .sch-item { display: flex; align-items: center; gap: 10px; padding: 9px 12px; border: 1px solid var(--border); border-radius: var(--r-md); background: var(--bg-2); }
  .sch-item .k { font-weight: 600; font-size: 13px; color: var(--text); min-width: 0; overflow: hidden; text-overflow: ellipsis; }
  .sch-item .w { font-size: 11.5px; color: var(--text-3); font-family: var(--font-mono); }
  .sch-item .sp { flex: 1 1 auto; }
  .sch-empty { font-size: 12.5px; color: var(--text-3); text-align: center; padding: 8px; }
  .sch-form { padding: 12px 14px; border: 1px solid var(--border); border-radius: var(--r-md); background: var(--bg-2); display: flex; flex-direction: column; gap: 10px; }
  .sch-row { display: flex; gap: 8px; flex-wrap: wrap; }
  .sch-row input { flex: 1 1 140px; min-width: 0; padding: 7px 10px; border: 1px solid var(--border-2); border-radius: var(--r-md); background: var(--bg); color: var(--text); font-size: 13px; }
  .sch-days { display: flex; gap: 5px; flex-wrap: wrap; }
  .sch-day { padding: 4px 9px; border: 1px solid var(--border-2); border-radius: var(--r-pill); background: var(--bg); color: var(--text-2); font-size: 11.5px; cursor: pointer; user-select: none; }
  .sch-day.on { background: var(--accent); border-color: var(--accent); color: var(--accent-contrast); font-weight: 600; }
  .sch-time { display: inline-flex; align-items: center; gap: 6px; font-size: 12.5px; color: var(--text-2); }
  .sch-time input, .sch-time select { padding: 6px 9px; border: 1px solid var(--border-2); border-radius: var(--r-md); background: var(--bg); color: var(--text); font-size: 13px; }

  /* Software update panel */
  .um-meta { margin: 0 20px 4px; display: flex; flex-direction: column; gap: 7px; }
  .um-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; font-size: 12.5px; padding: 8px 12px; border: 1px solid var(--border); border-radius: var(--r-md); background: var(--bg-2); }
  .um-row .k { color: var(--text-3); text-transform: uppercase; font-size: 10.5px; letter-spacing: .4px; }
  .um-row .v { color: var(--text); font-weight: 600; font-family: var(--font-mono); font-size: 12px; }
  .um-row .v.ok { color: var(--good); } .um-row .v.warn { color: var(--warn); } .um-row .v.bad { color: var(--bad); }
  .um-note { margin: 2px 20px 0; font-size: 11.5px; color: var(--text-3); line-height: 1.5; }
  .um-note.warn { color: var(--warn); }
  .um-spin { display: inline-block; width: 13px; height: 13px; border: 2px solid var(--border-2); border-top-color: var(--accent); border-radius: 50%; animation: um-spin .7s linear infinite; vertical-align: -2px; margin-right: 6px; }
  @keyframes um-spin { to { transform: rotate(360deg); } }
  @media (prefers-reduced-motion: reduce) { .um-spin { animation: none; } }

  /* Disk / Storage */
  .drive-bar {
    display: flex; height: 22px; border-radius: 6px; overflow: hidden;
    background: var(--bg); border: 1px solid var(--border);
    transition: all .3s;
  }
  .drive-bar .seg { height: 100%; transition: width .4s ease; }
  .drive-bar .seg-archive { background: var(--accent); }
  .drive-bar .seg-used    { background: var(--bg-3); }
  .drive-bar .seg-free    { background: var(--good); }
  .drive-legend {
    display: flex; gap: 16px; font-size: 12px; padding: 8px 4px 0;
    flex-wrap: wrap;
  }
  .drive-legend .sw {
    display: inline-block; width: 10px; height: 10px; border-radius: 2px;
    margin-right: 4px; vertical-align: middle;
  }
  .drive-legend .sw-archive { background: var(--accent); }
  .drive-legend .sw-used    { background: var(--bg-3); border: 1px solid var(--border-2); }
  .drive-legend .sw-free    { background: #3a7d52; }

  .disk-perf-row {
    display: grid; grid-template-columns: 180px 1fr 90px 70px auto;
    gap: 10px; align-items: center; padding: 8px 10px;
    border-bottom: 1px solid var(--border); font-size: 12.5px;
    transition: background .12s;
  }
  .disk-perf-row:hover { background: var(--bg-3); }
  .disk-perf-row:last-child { border-bottom: none; }
  .disk-perf-row .pname { font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .disk-perf-row .pmeter {
    height: 8px; background: var(--bg); border-radius: 4px; overflow: hidden;
    border: 1px solid var(--border);
  }
  .disk-perf-row .pmeter-fill {
    height: 100%; background: var(--accent);
    transition: width .3s;
  }
  .disk-perf-row .psize { text-align: right; font-family: "JetBrains Mono", monospace; font-size: 11.5px; color: var(--text-2); }
  .disk-perf-row .pcount { text-align: right; color: var(--text-3); font-size: 11.5px; }

  .drive-legend #disk-lbl-warn.warn { color: var(--warn); font-weight: 600; }
  .drive-legend #disk-lbl-warn.bad  { color: var(--bad);  font-weight: 600; }

  /* Recordings-drive-unavailable banner (Live tab) */
  .drive-banner {
    display: flex; align-items: center; gap: 12px; margin: 0 0 14px; padding: 12px 16px;
    border: 1px solid color-mix(in srgb, var(--bad) 45%, var(--border)); border-radius: var(--r-md);
    background: color-mix(in srgb, var(--bad) 9%, var(--bg-2));
  }
  .drive-banner[hidden] { display: none; }
  .drive-banner .ic { width: 22px; height: 22px; flex: 0 0 auto; color: var(--bad); }
  .drive-banner-text { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
  .drive-banner-text strong { font-size: 13.5px; color: var(--bad); font-weight: 700; }
  .drive-banner-text span { font-size: 12px; color: var(--text-2); }

  /* Repair progress banner (Live tab) */
  .repair-banner {
    background: color-mix(in srgb, var(--accent) 9%, var(--bg-2));
    border: 1px solid #1e4773; border-radius: 12px;
    padding: 12px 16px; margin-bottom: 14px;
  }
  .repair-banner.done { background: color-mix(in srgb, var(--good) 12%, var(--bg-2)); border-color: #2f7d42; }
  .repair-banner.error { background: color-mix(in srgb, var(--bad) 12%, var(--bg-2)); border-color: #6b2a2a; }
  .repair-banner-inner { display: flex; flex-direction: column; gap: 8px; }
  .repair-banner-head {
    display: flex; align-items: center; gap: 8px; font-size: 13px;
  }
  .repair-banner-title { font-weight: 600; color: var(--accent); }
  .repair-banner.done .repair-banner-title { color: var(--good); }
  .repair-banner.error .repair-banner-title { color: var(--bad); }
  .repair-banner-pct {
    font-family: "JetBrains Mono", monospace; font-size: 12px; color: var(--text-2);
    margin-left: auto;
  }
  .repair-banner-elapsed {
    font-family: "JetBrains Mono", monospace; font-size: 11px; color: var(--text-3);
  }
  .repair-progress-bar {
    height: 6px; background: #0a0e18; border-radius: 3px; overflow: hidden;
    border: 1px solid #1c2438;
  }
  .repair-progress-bar .fill {
    height: 100%; width: 0;
    background: var(--accent);
    background-size: 200% 100%; animation: shimmer 2.5s linear infinite;
    transition: width .3s;
  }
  .repair-banner.done .repair-progress-bar .fill {
    animation: none;
    background: var(--good);
  }
  .repair-banner-body {
    display: flex; align-items: baseline; gap: 10px; font-size: 11.5px;
  }
  .repair-current {
    flex: 1; color: var(--text-3); font-family: "JetBrains Mono", monospace;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .repair-counts {
    display: inline-flex; gap: 6px; flex-wrap: wrap;
  }
  .repair-counts .repair-chip {
    padding: 1px 7px; border-radius: 10px; font-size: 10.5px;
    background: #121826; color: var(--text-2); border: 1px solid var(--border);
    font-family: "JetBrains Mono", monospace;
  }
  .repair-counts .repair-chip.ok        { background: #0b1320; color: var(--text-3); }
  .repair-counts .repair-chip.remuxed   { background: #0d2916; color: #5ee2a6; border-color: #145a3b; }
  .repair-counts .repair-chip.reencoded { background: color-mix(in srgb, var(--accent) 14%, var(--bg-2)); color: var(--accent); border-color: color-mix(in srgb, var(--accent) 32%, var(--bg-2)); }
  .repair-counts .repair-chip.deleted   { background: #2a1211; color: #ff9595; border-color: #6b2a2a; }
  .repair-counts .repair-chip.failed    { background: #1f1508; color: var(--warn); border-color: #5a4a1e; }

  .repair-spin {
    animation: repair-spin 2s linear infinite;
    color: var(--accent);
  }
  .repair-banner.done .repair-spin { animation: none; color: var(--good); }
  @keyframes repair-spin { 0% { transform: rotate(0deg); } 100% { transform: rotate(360deg); } }

  /* Danger zone (history reset) */
  .danger-zone-title {
    margin-top: 22px; margin-bottom: 4px; font-size: 12.5px;
    color: var(--bad); text-transform: uppercase; letter-spacing: .7px;
    display: inline-flex; align-items: center; gap: 6px;
  }
  .danger-zone {
    background: #1a0f14; border: 1px solid #4b2023; border-radius: 8px;
    padding: 10px 12px; margin-top: 4px;
  }
  .danger-zone .danger-row {
    display: flex; gap: 8px; align-items: center;
  }
  .danger-zone .danger-row select {
    background: #0f0a0c; border-color: #4b2023; color: var(--text);
  }
  .danger-zone button.danger {
    padding: 5px 10px; font-size: 12px; white-space: nowrap;
  }

  /* Empty state */
  .empty-state {
    text-align: center; padding: 48px 24px; color: var(--text-3);
    border: 2px dashed var(--border); border-radius: 12px; font-size: 13.5px;
  }
  .empty-state .big-icon { width: 48px; height: 48px; margin-bottom: 12px; color: var(--border-2); }
</style>
<script>
  // Apply the saved theme BEFORE first paint to avoid a flash of the wrong
  // theme. Falls back to the OS preference when the user hasn't chosen one.
  (function () {
    try {
      var t = localStorage.getItem('harvestr-theme');
      if (!t) t = (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches) ? 'light' : 'dark';
      document.documentElement.setAttribute('data-theme', t);
    } catch (_) { document.documentElement.setAttribute('data-theme', 'dark'); }
  })();
</script>
</head>
<body>
<header>
  <div class="brand">
    <span class="logo" aria-hidden="true">
      <!-- Capture mark: a stream flowing down into a vault/tray -->
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
        <path d="M12 3 L12 13"/>
        <path d="M7.5 9.5 L12 14 L16.5 9.5"/>
        <path d="M4 16 Q4 20 8 20 L16 20 Q20 20 20 16"/>
      </svg>
    </span>
    <div>
      <h1>{{ brand }}</h1>
      <div class="tagline">{{ tagline }}</div>
    </div>
  </div>

  <nav class="tab-bar" role="tablist" aria-label="Main sections">
    <button class="tab-btn active" role="tab" data-page="archive"
            aria-selected="true" aria-controls="page-archive"
            onclick="switchTab('archive')">
      <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg>
      Archive
    </button>
    <button class="tab-btn" role="tab" data-page="live"
            aria-selected="false" aria-controls="page-live"
            onclick="switchTab('live')">
      <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><circle cx="12" cy="12" r="9" opacity=".35"/><circle cx="12" cy="12" r="6" opacity=".55"/></svg>
      Live
      <span id="tab-live-badge" class="tab-badge" hidden>0</span>
    </button>
    <button class="tab-btn" role="tab" data-page="library"
            aria-selected="false" aria-controls="page-library"
            onclick="switchTab('library')">
      <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/></svg>
      Library
      <span id="tab-library-badge" class="tab-badge" hidden>0</span>
    </button>
  </nav>

  <span class="status-pill" role="status" aria-live="polite">
    <span class="status-dot" id="status-dot"></span>
    <span id="status-text">idle</span>
  </span>

  <div class="header-spacer" style="flex:1"></div>

  <button class="trove-update" id="trove-update" type="button" onclick="openUpdateModal()"
     data-tip="A newer version is available" hidden>
    <svg class="ic" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
    <span id="trove-update-label">Update</span>
  </button>

  <a class="trove-acct" id="trove-acct" href="http://127.0.0.1:8900/account"
     target="_blank" rel="noopener" data-tip="Your Trove account, tier and quota"
     aria-label="Your Trove account" onclick="openAccountModal(event)" hidden>
    <span class="trove-acct-dot" id="trove-acct-dot" aria-hidden="true"></span>
    <svg class="ic" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>
    <span class="trove-acct-tier" id="trove-acct-tier">Account</span>
    <span class="trove-acct-id" id="trove-acct-id"></span>
  </a>

  <button class="theme-toggle" onclick="toggleTheme()"
          data-tip="Toggle light / dark theme" aria-label="Toggle light or dark theme">
    <svg class="sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/></svg>
    <svg class="moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>
  </button>

  <button class="ghost" data-tip="Command palette (Ctrl+K)"
          onclick="openPalette()" aria-label="Open command palette">
    <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
    <kbd class="kbd-chip">Ctrl K</kbd>
  </button>

  <div id="archive-controls" style="display:flex; gap:8px;">
    <button class="primary" id="start-btn" onclick="startDownload()"
            data-tip="Run every performer in config">
      <svg class="ic" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="6 3 20 12 6 21 6 3"/></svg>
      <span id="start-btn-label">Start all</span>
    </button>
    <button class="danger" id="stop-btn" onclick="stopDownload()" disabled
            data-tip="Kill the running subprocess">
      <svg class="ic" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="5" y="5" width="14" height="14" rx="2"/></svg>
      Stop
    </button>
    <button onclick="runDedup()" data-tip="Scan + delete duplicate files">
      <svg class="ic" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
      Dedup
    </button>
    <button class="ghost" onclick="refreshAll()" aria-label="Refresh"
            data-tip="Reload config / sites / history">
      <svg class="ic" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg>
    </button>
  </div>
  <div id="live-controls" style="display:none; gap:8px;">
    <button class="success" onclick="liveToggleAll(true)" data-tip="Start polling every model">
      <svg class="ic" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="6 3 20 12 6 21 6 3"/></svg>
      Start all live
    </button>
    <button class="danger" onclick="liveToggleAll(false)" data-tip="Stop polling every model">
      <svg class="ic" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="5" y="5" width="14" height="14" rx="2"/></svg>
      Stop all
    </button>
    <button class="ghost" onclick="liveRepairAll()" data-tip="Check + repair every recording across all models">
      <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" style="margin-right:2px;"><path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/></svg>
      Repair all
    </button>
    <button class="ghost" onclick="openSchedules()" data-tip="Per-model recording windows + quality">
      <svg class="ic" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15 14"/></svg>
      Schedules
    </button>
    <button class="ghost" onclick="liveRefresh()" aria-label="Refresh">
      <svg class="ic" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg>
    </button>
  </div>
  <div id="library-controls" style="display:none; gap:8px;">
    <button class="ghost" onclick="loadLibrary(event, true)" aria-label="Rescan library"
            data-tip="Rescan local recordings from disk">
      <svg class="ic" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg>
      Rescan
    </button>
  </div>
</header>

<div id="toast-stack" role="status" aria-live="polite" aria-atomic="false"></div>

<div class="modal-backdrop" id="preview-modal" onclick="closePreview(event)">
  <div class="modal-card" onclick="event.stopPropagation()">
    <div class="top">
      <div class="title" id="preview-title"></div>
      <button class="xs" onclick="closePreview()" aria-label="Close"><svg class="ic" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg></button>
    </div>
    <video id="preview-video" controls></video>
  </div>
</div>

<div class="container">

<section id="page-archive" class="page" role="tabpanel" aria-labelledby="tab-archive">

  <!-- Header stats strip -->
  <div class="stats">
    <div class="stat-box" data-tip="Performers you are tracking for archive downloads" data-tip-pos="bottom"><div class="value" id="stat-perf">…</div><div class="label">Performers</div></div>
    <div class="stat-box good" data-tip="Videos downloaded and saved to your output folder" data-tip-pos="bottom"><div class="value" id="stat-hist">…</div><div class="label">Downloaded</div></div>
    <div class="stat-box bad" data-tip="Downloads that failed after every retry and were given up on" data-tip-pos="bottom"><div class="value" id="stat-fail">…</div><div class="label">Permanently Failed</div></div>
    <div class="stat-box warn" data-tip="Total disk space used by your downloads so far" data-tip-pos="bottom"><div class="value" id="stat-disk">…</div><div class="label">Total Size</div></div>
  </div>

  <!-- Active downloads progress -->
  <div class="card progress-card" id="progress-card" style="display:none;">
    <h2>
      <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2v4M12 18v4M4.93 4.93l2.83 2.83M16.24 16.24l2.83 2.83M2 12h4M18 12h4M4.93 19.07l2.83-2.83M16.24 7.76l2.83-2.83"/></svg>
      Active downloads
      <span id="progress-session" class="muted" style="text-transform:none; letter-spacing:0; margin-left:auto; font-weight:normal;"></span>
    </h2>
    <div id="progress-list"></div>
  </div>

  <div class="grid">

    <!-- Performers -->
    <div class="card">
      <h2>
        <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75"/></svg>
        Performers
      </h2>
      <div class="add-row">
        <input id="new-perf" type="text" placeholder="Add performer (e.g. blondie_254)"
               aria-label="Performer username"
               onkeydown="if(event.key==='Enter'){addPerformer();}" />
        <button class="primary" onclick="addPerformer()" data-tip="Add one performer">
          <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 5v14M5 12h14"/></svg>
          Add
        </button>
        <button class="ghost" onclick="openBulkAdd()" data-tip="Paste a list or import a JSON config"
                aria-label="Bulk add / Import">
          <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><path d="M12 18v-6M9 15h6"/></svg>
          Bulk
        </button>
      </div>
      <div class="perf-list" id="perf-list"></div>
      <div class="flex" style="margin-top: 12px; border-top: 1px solid var(--border); padding-top: 12px;">
        <button class="success" onclick="runSinglePerformer()"><svg class="ic" viewBox="0 0 24 24" width="12" height="12" fill="currentColor" aria-hidden="true"><path d="M7 4.5v15l12-7.5z"/></svg> Run selected</button>
        <span class="muted">Click a performer to select</span>
      </div>
    </div>

    <!-- Settings -->
    <div class="card">
      <h2>
        <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>
        Settings
      </h2>
      <table class="config-table">
        <!-- Placeholders carry the built-in default. An unset key used to render
             as a blank box, which reads as "broken / not configured" rather than
             "using the default", and gave no clue what value would apply. -->
        <tr><td>Output dir</td><td><input id="cfg-output-dir" type="text" placeholder="downloads"/></td></tr>
        <tr><td>Max videos per site</td><td><input id="cfg-max-videos" type="text" placeholder="200"/></td></tr>
        <tr><td>Max parallel downloads</td><td><input id="cfg-max-parallel" type="text" placeholder="3"/></td></tr>
        <tr><td>aria2c connections</td><td><input id="cfg-aria2c-conn" type="text" placeholder="16"/></td></tr>
        <tr><td>Min disk GB</td><td><input id="cfg-min-disk" type="text" placeholder="5"/></td></tr>
        <tr><td>Min duration (s)</td><td><input id="cfg-min-dur" type="text" placeholder="30"/></td></tr>
        <tr><td>Rate limit</td><td><input id="cfg-rate" type="text" placeholder="e.g. 500K, 2M, blank = unlimited"/></td></tr>
        <tr><td>Cookies file</td><td><input id="cfg-cookies" type="text" placeholder="Path to cookies.txt (Netscape)"/></td></tr>
        <tr><td>Impersonate</td><td><input id="cfg-imp" type="text" placeholder="chrome"/></td></tr>
        <tr><td>Download proxy</td><td>
          <div style="display:flex; gap:6px; align-items:center;">
            <input id="cfg-proxy" type="text" placeholder="http://host:port, socks5://127.0.0.1:9055 (Tor), blank = none" style="flex:1;"/>
            <button class="xs" onclick="enableTor()" data-tip="Auto-start embedded Tor and fill in SOCKS URL">Use Tor</button>
          </div>
        </td></tr>
        <tr><td>CamSmut user</td><td><input id="cfg-cs-user" type="text" placeholder="(empty = skip camsmut)"/></td></tr>
        <tr><td>CamSmut password</td><td><input id="cfg-cs-pass" type="password" placeholder=""/></td></tr>
      </table>

      <div style="margin-top: 12px;">
        <button class="primary" onclick="saveSettings()">Save settings</button>
      </div>

      <!-- Danger zone: reset history per performer or all -->
      <h3 class="danger-zone-title">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="width:13px; height:13px; color:var(--bad);"><path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>
        Danger zone
      </h3>
      <p class="muted" style="font-size: 12px; margin: 4px 0 10px 0;">
        Reset history to re-download videos that were already recorded as OK.
        Useful after deleting files from disk, or when testing scraper changes.
      </p>
      <div class="danger-zone">
        <div class="danger-row">
          <div style="flex:1;">
            <select id="reset-performer-select" style="width:100%;">
              <option value="">Pick a performer…</option>
            </select>
          </div>
          <button class="danger" onclick="resetHistoryOne()" data-tip="Clear this performer's download + failure history">
            <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/></svg>
            Reset this one
          </button>
        </div>
        <div class="danger-row" style="margin-top: 8px;">
          <div class="muted" style="flex:1; font-size:12px;">
            Reset <b>ALL</b> performers' history, next run will re-probe every site.
          </div>
          <button class="danger" onclick="resetHistoryAll()">
            <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
            Reset everything
          </button>
        </div>
      </div>
    </div>

    <!-- Sites picker with category tabs -->
    <div class="card">
      <h2>
        <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M2 12h20M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg>
        Sites to scrape <span class="muted" style="margin-left:auto; font-weight:normal;" id="sites-count"></span>
      </h2>
      <div class="site-tabs" id="site-tabs">
        <div class="tab active" data-cat="all" onclick="setSiteCat('all')">All</div>
        <div class="tab" data-cat="mainstream" onclick="setSiteCat('mainstream')">Mainstream</div>
        <div class="tab" data-cat="adult" onclick="setSiteCat('adult')">Adult</div>
        <div class="tab" data-cat="cam" onclick="setSiteCat('cam')">Cam archives</div>
        <div class="tab" data-cat="mirror" onclick="setSiteCat('mirror')">Mirrors</div>
        <div class="tab" data-cat="archive" onclick="setSiteCat('archive')">Archive</div>
      </div>
      <div class="flex mb">
        <button class="xs" onclick="setSitesAll(true)">Select all visible</button>
        <button class="xs" onclick="setSitesAll(false)">Clear visible</button>
        <span class="muted" style="margin-left:auto;"><svg width="8" height="8" viewBox="0 0 8 8" style="vertical-align:0" aria-hidden="true"><circle cx="4" cy="4" r="4" fill="var(--warn)"/></svg> = needs cookies</span>
      </div>
      <div class="site-list" id="sites-list"></div>
    </div>

    <!-- Live log -->
    <div class="card">
      <h2>
        <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg>
        Live log
        <span class="muted" style="font-weight: normal; margin-left:auto;">
          <label style="display:inline-flex; align-items:center; gap:4px;">
            <input type="checkbox" id="log-autoscroll" checked style="width:12px; height:12px; margin:0;"/>
            auto-scroll
          </label>
        </span>
      </h2>
      <div class="log-viewer" id="log-viewer"></div>
    </div>

    <!-- Auth setup (full width) -->
    <div class="card" style="grid-column: 1 / -1;">
      <h2>
        <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>
        Authentication &amp; paid accounts
        <span class="muted" style="font-weight:normal; margin-left:auto;" id="auth-summary"></span>
      </h2>
      <div id="auth-list"></div>
    </div>

    <!-- Storage / Disk Management -->
    <div class="card" style="grid-column: 1 / -1;">
      <h2>
        <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"/><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/></svg>
        Storage
        <span class="muted" style="margin-left:auto; font-weight:normal;" id="disk-summary"></span>
      </h2>

      <!-- Drive status bar -->
      <div id="disk-drive-bar" class="drive-bar">
        <div class="seg seg-archive" id="disk-seg-archive"
             data-tip="{{ brand }} downloads"></div>
        <div class="seg seg-used" id="disk-seg-other"
             data-tip="Other files on this drive"></div>
        <div class="seg seg-free" id="disk-seg-free" data-tip="Free"></div>
      </div>
      <div class="drive-legend muted">
        <span><span class="sw sw-archive"></span> <span id="disk-lbl-archive">…</span> {{ brand }}</span>
        <span><span class="sw sw-used"></span> <span id="disk-lbl-other">…</span> Other</span>
        <span><span class="sw sw-free"></span> <span id="disk-lbl-free">…</span> Free</span>
        <span style="margin-left:auto;" id="disk-lbl-warn"></span>
      </div>

      <!-- Cleanup actions -->
      <div class="filter-row" style="margin-top: 14px;" role="toolbar" aria-label="Cleanup actions">
        <button onclick="diskPruneOlder()" data-tip="Remove files older than N days">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>
          Prune older than…
        </button>
        <button onclick="diskPruneToFree()" data-tip="Delete oldest until N GB free">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/></svg>
          Free up space…
        </button>
        <button onclick="runDedup()" data-tip="Content-based dedup scan">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="10" height="10" rx="1"/><rect x="11" y="11" width="10" height="10" rx="1"/></svg>
          Dedup
        </button>
        <div style="margin-left:auto; display:flex; gap:6px; align-items:center;">
          <span class="muted" style="font-size:11.5px;">Sort:</span>
          <button class="chip" data-disk-sort="size" onclick="diskSetSort('size')">size</button>
          <button class="chip" data-disk-sort="count" onclick="diskSetSort('count')">count</button>
          <button class="chip" data-disk-sort="name" onclick="diskSetSort('name')">name</button>
          <button class="chip" data-disk-sort="newest" onclick="diskSetSort('newest')">newest</button>
        </div>
      </div>

      <!-- Per-performer usage -->
      <div id="disk-performers" style="margin-top:10px;"></div>
    </div>

    <!-- Downloaded videos -->
    <div class="card" style="grid-column: 1 / -1;">
      <h2>
        <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M7 10l5 5 5-5M12 15V3"/></svg>
        Downloaded (<span id="hist-count">0</span>)
      </h2>
      <div class="filter-row">
        <input id="hist-filter" type="text" placeholder="Search performer or title..." oninput="renderHistory()" style="min-width:240px;"/>
        <select id="hist-site" onchange="renderHistory()"><option value="">All sites</option></select>
        <select id="hist-sort" onchange="renderHistory()">
          <option value="date-desc">Newest first</option>
          <option value="date-asc">Oldest first</option>
          <option value="size-desc">Largest first</option>
          <option value="size-asc">Smallest first</option>
          <option value="perf">By performer</option>
        </select>
      </div>
      <div class="scroll-x" style="max-height: 480px; overflow-y: auto;">
        <table>
          <thead>
            <tr><th>Performer</th><th>Site</th><th>Title</th><th style="text-align:right;">Size</th><th>Date</th><th></th></tr>
          </thead>
          <tbody id="hist-body"></tbody>
        </table>
      </div>
    </div>

    <!-- Failed / skipped -->
    <div class="card" style="grid-column: 1 / -1;">
      <h2>
        <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>
        Failed / Skipped (<span id="fail-count">0</span>)
      </h2>
      <div class="filter-row">
        <select id="fail-perm-filter" onchange="renderFailed()">
          <option value="">All</option>
          <option value="perm">Permanent only</option>
          <option value="retry">Retry-able only</option>
        </select>
        <input id="fail-filter" type="text" placeholder="Search by reason or ID..." oninput="renderFailed()" style="min-width:240px;"/>
      </div>
      <div class="scroll-x" style="max-height: 320px; overflow-y: auto;">
        <table>
          <thead>
            <tr><th>ID</th><th>Site</th><th>Reason</th><th>Attempts</th><th></th></tr>
          </thead>
          <tbody id="fail-body"></tbody>
        </table>
      </div>
    </div>

  </div>
</section><!-- /page-archive -->

<section id="page-live" class="page" role="tabpanel" aria-labelledby="tab-live" hidden>
  <!-- Recordings-drive-unavailable banner. The recorder holds recording when the
       configured drive is unreachable and resumes on its own when it returns;
       this surfaces that state clearly. -->
  <div id="drive-banner" class="drive-banner" hidden>
    <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 12H2"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/><line x1="6" y1="16" x2="6.01" y2="16"/><line x1="10" y1="16" x2="10.01" y2="16"/></svg>
    <div class="drive-banner-text">
      <strong>Recordings drive unavailable</strong>
      <span id="drive-banner-detail">Recording is paused. It resumes automatically when the drive is reconnected.</span>
    </div>
  </div>
  <!-- Shown while the Live manager restores the tracked fleet. At ~1450 models
       that takes minutes, and it is NOT an error, the old UI showed the
       failure card below for the whole window. -->
  <div id="live-booting" class="card" style="display:none;">
    <h2>
      <svg class="icon spin" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-6.219-8.56"/></svg>
      Starting Live recorder
    </h2>
    <p class="muted" style="font-size:13px;">
      Restoring tracked models and reconnecting to each site. Recording starts
      automatically as models come online, you can leave this page.
    </p>
    <p id="live-boot-elapsed" class="muted" style="font-size:12px;"></p>
  </div>

  <div id="live-unavailable" class="card" style="display:none;">
    <h2>
      <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>
      Live recording failed to start
    </h2>
    <p class="muted" style="font-size:13px;">
      The vendored Live backend (<code>live_backend/streamonitor/</code>) failed
      to import. This is unusual, run
      <code>python -c "from live_recording import available; print(available)"</code>
      to see the error, or check <code>downloads/universal.log</code>.
    </p>
    <p id="live-error" class="muted" style="font-size:12px; color: var(--bad);"></p>
  </div>

  <div id="live-available">
    <!-- RAG health light -->
    <div id="live-health" class="health-pill green" data-tip="Overall recorder health (disk, data flow, coverage, errors)">
      <span class="hp-dot"></span><span id="live-health-text">System healthy</span>
      <span id="live-uptime" class="hp-uptime"></span>
    </div>

    <!-- Free-tier quota meter. Populated and shown only for FREE accounts by
         refreshTroveAcct(); hidden for paid and when the link is offline. -->
    <div id="trove-quota" class="trove-quota" hidden>
      <div class="tq-left">
        <svg class="tq-ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><polyline points="12 7 12 12 15 14"/></svg>
        <div class="tq-body">
          <div class="tq-title">Free pass <span class="tq-count" id="tq-count"></span></div>
          <div class="tq-meter" role="progressbar" aria-label="Free sessions remaining"><div class="tq-fill" id="tq-fill"></div></div>
          <div class="tq-sub"><span id="tq-reset"></span><span class="tq-cap" id="tq-cap"></span></div>
        </div>
      </div>
      <a class="btn primary xs tq-upgrade" id="tq-upgrade" href="http://127.0.0.1:8900/upgrade" target="_blank" rel="noopener">
        <svg class="ic" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>
        Upgrade
      </a>
    </div>

    <!-- Live stats strip -->
    <div class="stats">
      <div class="stat-box" data-tip="Performers being monitored for live recording" data-tip-pos="bottom"><div class="value" id="live-stat-total">…</div><div class="label">Models tracked</div>
        <svg class="kpi-spark s-accent" id="kspark-total" viewBox="0 0 100 22" preserveAspectRatio="none" aria-hidden="true"><polyline points=""></polyline></svg></div>
      <div class="stat-box accent" data-tip="Models currently being checked for an active live stream" data-tip-pos="bottom"><div class="value" id="live-stat-running">…</div><div class="label">Polling</div>
        <svg class="kpi-spark s-accent" id="kspark-running" viewBox="0 0 100 22" preserveAspectRatio="none" aria-hidden="true"><polyline points=""></polyline></svg></div>
      <div class="stat-box good" data-tip="Live streams being captured to disk right now" data-tip-pos="bottom"><div class="value" id="live-stat-recording">…</div><div class="label">Recording now</div>
        <svg class="kpi-spark s-good" id="kspark-recording" viewBox="0 0 100 22" preserveAspectRatio="none" aria-hidden="true"><polyline points=""></polyline></svg></div>
      <div class="stat-box accent" data-tip="Current combined download speed across all recordings" data-tip-pos="bottom"><div class="value" id="live-stat-speed">…</div><div class="label"><svg viewBox="0 0 24 24" width="11" height="11" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px"><path d="M12 3v14M6 11l6 6 6-6"/></svg> Network</div>
        <svg class="kpi-spark s-teal" id="kspark-speed" viewBox="0 0 100 22" preserveAspectRatio="none" aria-hidden="true"><polyline points=""></polyline></svg></div>
      <div class="stat-box accent" data-tip="Average download speed over the recent window" data-tip-pos="bottom"><div class="value" id="live-stat-avgspeed">…</div><div class="label">Avg network</div>
        <svg class="kpi-spark s-teal" id="kspark-avgspeed" viewBox="0 0 100 22" preserveAspectRatio="none" aria-hidden="true"><polyline points=""></polyline></svg></div>
      <div class="stat-box warn" data-tip="Total size of live recordings captured this session" data-tip-pos="bottom"><div class="value" id="live-stat-size">…</div><div class="label">Recorded size</div>
        <svg class="kpi-spark s-warn" id="kspark-size" viewBox="0 0 100 22" preserveAspectRatio="none" aria-hidden="true"><polyline points=""></polyline></svg></div>
      <div class="stat-box" id="live-stat-disk-box" data-tip="Free space left on the recording drive" data-tip-pos="bottom"><div class="value" id="live-stat-disk">…</div><div class="label" id="live-stat-disk-label">Free on disk</div>
        <svg class="kpi-spark s-mut" id="kspark-disk" viewBox="0 0 100 22" preserveAspectRatio="none" aria-hidden="true"><polyline points=""></polyline></svg></div>
    </div>

    <!-- Monitor widgets: sparkline + VPN + per-site dots -->
    <div class="mon-row">
      <div class="mon-card">
        <div class="mon-title wrap" data-tip="Live download and disk write speed over the last few minutes">Throughput
          <span class="spark-legend">
            <span class="lg lg-net"><i></i>Network <b id="mon-net-cur">…</b></span>
            <span class="lg lg-wr"><i></i>Write <b id="mon-wr-cur">…</b></span>
          </span>
        </div>
        <svg id="mon-sparkline" class="mon-spark" viewBox="0 0 300 46" preserveAspectRatio="none">
          <polyline id="mon-spark-net" fill="none" stroke="var(--purple)" stroke-width="1.6" points=""></polyline>
          <polyline id="mon-spark-line" fill="none" stroke="var(--accent)" stroke-width="1.6" points=""></polyline>
        </svg>
        <div class="mon-sub" id="mon-continuity">…</div>
      </div>
      <div class="mon-card">
        <div class="mon-title" data-tip="The VPN exit location your recording traffic routes through">VPN exit</div>
        <div id="mon-vpn" class="mon-vpn">…</div>
      </div>
      <div class="mon-card">
        <div class="mon-title" data-tip="Per site recorder status. Click a site to turn its recording on or off">Sites <span class="muted" style="text-transform:none;letter-spacing:0">(click to record on/off)</span></div>
        <div id="mon-site-dots" class="mon-site-dots">…</div>
      </div>
    </div>
    <!-- Alerts feed + top recorders -->
    <div class="mon-row">
      <div class="mon-card mon-grow">
        <div class="mon-title" data-tip="Warnings and errors from the recorder, newest first">
          Recent events
          <span id="alert-count" class="alert-count" hidden>0</span>
          <div class="alert-tools" style="margin-left:auto;">
            <button class="alert-seg active" data-alert-filter="all" onclick="setAlertFilter('all')">All</button>
            <button class="alert-seg" data-alert-filter="WARNING" onclick="setAlertFilter('WARNING')">Warnings</button>
            <button class="alert-seg" data-alert-filter="ERROR" onclick="setAlertFilter('ERROR')">Errors</button>
            <button class="alert-clear" onclick="clearAlerts()" data-tip="Dismiss all current events">Clear</button>
          </div>
        </div>
        <div id="mon-alerts" class="mon-list">…</div>
      </div>
      <div class="mon-card mon-grow">
        <div class="mon-title" data-tip="Models using the most network bandwidth right now">Top recorders (live)</div>
        <div id="mon-top" class="mon-list">…</div>
      </div>
    </div>

    <!-- Add model + site picker -->
    <div class="card">
      <h2>
        <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 5v14M5 12h14"/></svg>
        Track a model
        <button class="ghost" style="margin-left:auto; padding:5px 10px; font-size:12px;"
                onclick="openNetSettings()" data-tip="Proxy &amp; VPN rotation settings"
                aria-label="Open network settings">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg>
          Network
        </button>
        <button class="ghost" style="padding:5px 10px; font-size:12px;"
                onclick="openLiveSettings()" data-tip="Live recording settings"
                aria-label="Open live settings">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>
          Settings
        </button>
      </h2>
      <div class="add-row">
        <input id="live-new-username" type="text" placeholder="Model username"
               aria-label="Model username to add"
               onkeydown="if(event.key==='Enter'){liveAdd()}"/>
        <select id="live-new-site" aria-label="Cam site">
          <option value="">Site</option>
        </select>
        <button class="primary" id="live-add-btn" onclick="liveAdd()"
                data-tip="Auto-resolves the room ID from username">
          <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 5v14M5 12h14"/></svg>
          Track
        </button>
        <button class="ghost" onclick="openLiveBulkAdd()" data-tip="Paste list or import JSON"
                aria-label="Bulk add live models">
          <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><path d="M12 18v-6M9 15h6"/></svg>
          Bulk
        </button>
      </div>
      <p class="muted" style="margin-top: 8px; font-size: 12px;" id="live-site-hint"></p>
    </div>

    <!-- Add-from-browser bookmarklet -->
    <div class="card bkm-card" id="bkm-card">
      <h2>
        <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/></svg>
        Add from your browser
        <span class="muted" style="margin-left:auto; font-weight:normal; text-transform:none; letter-spacing:0;">one click, no extension</span>
      </h2>
      <p class="muted" style="font-size:12.5px; margin:0 0 14px;">
        Drag the button to your bookmarks bar. Then, on any model's page
        (StripChat, Chaturbate, and more), click it to track them here instantly.
      </p>
      <div class="bkm-grab">
        <a id="bkm-link" class="bkm-btn" href="#" draggable="true"
           onclick="return bkmClicked(event);"
           data-tip="Drag me to your bookmarks bar">
          <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 5v14M5 12h14"/></svg>
          Track on {{ brand }}
        </a>
        <span class="bkm-arrow"><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 19V5M6 11l6-6 6 6"/></svg> drag me up to your bookmarks bar</span>
      </div>
      <div class="flex" style="margin-top:14px; gap:8px; flex-wrap:wrap;">
        <button class="xs" onclick="bkmCopy()" data-tip="Copy the bookmarklet code to paste into a new bookmark">
          <svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
          Copy code
        </button>
        <button class="xs ghost" onclick="bkmHelp()">How does this work?</button>
        <span class="muted" style="margin-left:auto; font-size:11.5px;" id="bkm-sites"></span>
      </div>
    </div>

    <!-- Filters -->
    <div class="filter-row" role="toolbar" aria-label="Model filters">
      <input id="live-filter" type="text" placeholder="Filter by username..."
             oninput="renderLiveModels()" style="min-width:220px;"
             aria-label="Filter models"/>
      <select id="live-site-filter" onchange="renderLiveModels()" aria-label="Filter by site">
        <option value="">All sites</option>
      </select>
      <select id="live-status-filter" onchange="renderLiveModels()" aria-label="Filter by status">
        <option value="">All states</option>
        <option value="PUBLIC">Recording (PUBLIC)</option>
        <option value="PRIVATE">Private</option>
        <option value="OFFLINE,LONG_OFFLINE">Offline</option>
        <option value="ONLINE">Connecting</option>
        <option value="RATELIMIT,CLOUDFLARE,RESTRICTED,ERROR">Problems</option>
        <option value="NOTRUNNING">Not polling</option>
      </select>
      <div style="margin-left:auto; display:flex; gap:6px;">
        <button class="chip" data-sort="status"  onclick="liveSetSort('status')">by status</button>
        <button class="chip" data-sort="name"    onclick="liveSetSort('name')">by name</button>
        <button class="chip" data-sort="site"    onclick="liveSetSort('site')">by site</button>
        <button class="chip" data-sort="size"    onclick="liveSetSort('size')">by size</button>
      </div>
    </div>

    <!-- Repair progress banner (shown while a repair job is running) -->
    <div id="live-repair-banner" class="repair-banner" hidden>
      <div class="repair-banner-inner">
        <div class="repair-banner-head">
          <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor"
               stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"
               class="repair-spin">
            <path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/>
          </svg>
          <span class="repair-banner-title" id="repair-banner-title">Repairing...</span>
          <span class="repair-banner-pct" id="repair-banner-pct">0%</span>
          <span class="repair-banner-elapsed" id="repair-banner-elapsed"></span>
        </div>
        <div class="repair-progress-bar"><div class="fill" id="repair-bar-fill"></div></div>
        <div class="repair-banner-body">
          <div class="repair-current" id="repair-current">…</div>
          <div class="repair-counts" id="repair-counts"></div>
        </div>
      </div>
    </div>

    <!-- Model grid -->
    <div id="live-models" class="live-grid"></div>
  </div>
</section><!-- /page-live -->

<section id="page-library" class="page" role="tabpanel" aria-labelledby="tab-library" hidden>
  <div class="lib-subtabs" role="tablist" aria-label="Library sections">
    <button class="lib-seg active" data-sub="recordings" role="tab" aria-selected="true"
            onclick="libSub('recordings')">
      <svg class="ic" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="23 7 16 12 23 17 23 7"/><rect x="1" y="5" width="15" height="14" rx="2" ry="2"/></svg>
      My recordings
    </button>
    <button class="lib-seg" data-sub="accounts" role="tab" aria-selected="false"
            onclick="libSub('accounts')">
      <svg class="ic" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75"/></svg>
      My Models
    </button>
  </div>

  <div id="lib-sub-recordings">
  <div class="card" style="grid-column: 1 / -1;">
    <h2>
      <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/></svg>
      My recordings (<span id="lib-count">0</span>)
    </h2>

    <div class="lib-meta">
      <span>Recordings on local storage</span>
      <span class="lib-root" id="lib-root" data-tip="Recordings folder">…</span>
      <button class="ghost xs" onclick="libOpenRoot()" data-tip="Open the recordings folder">
        <svg class="ic" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>
        Open folder
      </button>
      <div class="lib-player-wrap">
        <label for="lib-player">Play with</label>
        <select id="lib-player" onchange="libSetPlayer()" aria-label="Preferred media player"></select>
      </div>
    </div>

    <div class="filter-row lib-filters">
      <input id="lib-search" type="text" placeholder="Search username, site or file..."
             oninput="renderLibrary()" style="min-width:240px;" aria-label="Search recordings"/>
      <select id="lib-site" onchange="renderLibrary()" aria-label="Filter by site">
        <option value="">All sites</option>
      </select>
      <input id="lib-date-from" type="date" onchange="renderLibrary()" aria-label="From date"/>
      <span class="lib-date-sep">to</span>
      <input id="lib-date-to" type="date" onchange="renderLibrary()" aria-label="To date"/>
      <button class="ghost xs" onclick="libClearFilters()" data-tip="Clear all filters">Clear</button>
    </div>

    <div class="scroll-x" style="max-height: 560px; overflow-y: auto;">
      <table id="lib-table">
        <thead>
          <tr>
            <th class="sortable" data-sort="username" onclick="setLibSort('username')" tabindex="0" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();setLibSort('username');}">Username<span class="sort-caret" aria-hidden="true"></span></th>
            <th class="sortable" data-sort="site" onclick="setLibSort('site')" tabindex="0" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();setLibSort('site');}">Site<span class="sort-caret" aria-hidden="true"></span></th>
            <th class="sortable" data-sort="mtime" onclick="setLibSort('mtime')" tabindex="0" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();setLibSort('mtime');}">Date<span class="sort-caret" aria-hidden="true"></span></th>
            <th class="sortable" data-sort="size" onclick="setLibSort('size')" tabindex="0" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();setLibSort('size');}" style="text-align:right;">Size<span class="sort-caret" aria-hidden="true"></span></th>
            <th class="sortable" data-sort="duration" onclick="setLibSort('duration')" tabindex="0" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();setLibSort('duration');}" style="text-align:right;">Duration<span class="sort-caret" aria-hidden="true"></span></th>
            <th class="sortable lib-col-file" data-sort="file" onclick="setLibSort('file')" tabindex="0" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();setLibSort('file');}">File<span class="sort-caret" aria-hidden="true"></span></th>
            <th aria-label="Actions"></th>
          </tr>
        </thead>
        <tbody id="lib-body">
          <tr><td colspan="7" class="muted" style="text-align:center;padding:20px;">Loading…</td></tr>
        </tbody>
      </table>
    </div>
  </div>
  </div><!-- /lib-sub-recordings -->

  <div id="lib-sub-accounts" hidden>
  <div class="card" style="grid-column: 1 / -1;">
    <h2>
      <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75"/></svg>
      My Models (<span id="acct-count">0</span>)
    </h2>

    <div class="lib-meta">
      <span>Models you track</span>
      <span id="acct-running-pill" class="lib-site-chip" data-tip="Tracked models the recorder is set to poll">0 running</span>
      <span class="lib-root" id="acct-path" data-tip="Tracked models file">…</span>
    </div>

    <div class="filter-row lib-filters">
      <input id="acct-search" type="text" placeholder="Search username..."
             oninput="renderAccounts()" style="min-width:240px;" aria-label="Search models"/>
      <select id="acct-site" onchange="renderAccounts()" aria-label="Filter by site">
        <option value="">All sites</option>
      </select>
      <select id="acct-running" onchange="renderAccounts()" aria-label="Filter by running state">
        <option value="">All</option>
        <option value="running">Running only</option>
        <option value="paused">Paused only</option>
      </select>
      <button class="ghost xs" onclick="acctClearFilters()" data-tip="Clear all filters">Clear</button>
    </div>

    <div class="scroll-x" style="max-height: 560px; overflow-y: auto;">
      <table id="acct-table">
        <thead>
          <tr>
            <th class="sortable" data-sort="username" onclick="setAcctSort('username')" tabindex="0" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();setAcctSort('username');}">Username<span class="sort-caret" aria-hidden="true"></span></th>
            <th class="sortable" data-sort="site" onclick="setAcctSort('site')" tabindex="0" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();setAcctSort('site');}">Site<span class="sort-caret" aria-hidden="true"></span></th>
            <th class="sortable" data-sort="running" onclick="setAcctSort('running')" tabindex="0" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();setAcctSort('running');}">Running<span class="sort-caret" aria-hidden="true"></span></th>
            <th class="lib-col-file">Room ID</th>
          </tr>
        </thead>
        <tbody id="acct-body">
          <tr><td colspan="4" class="muted" style="text-align:center;padding:20px;">Loading…</td></tr>
        </tbody>
      </table>
    </div>
  </div>
  </div><!-- /lib-sub-accounts -->
</section><!-- /page-library -->

</div>

<!-- Command palette -->
<div class="modal-backdrop" id="palette-modal" onclick="closePalette(event)" role="dialog" aria-label="Command palette" aria-modal="true">
  <div class="modal-card palette" onclick="event.stopPropagation()">
    <input id="palette-input" type="text" placeholder="Type a command or search..."
           autocomplete="off" oninput="paletteFilter()"
           onkeydown="paletteKey(event)"/>
    <div id="palette-list" role="listbox"></div>
    <div class="palette-footer muted">
      <span class="pf"><svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 19V5M6 11l6-6 6 6M18 13l-6 6-6-6" opacity=".9"/></svg> navigate</span><span class="pf"><svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 10l-5 5 5 5"/><path d="M20 4v7a4 4 0 0 1-4 4H4"/></svg> run</span><span class="pf"><kbd class="kbd-chip">Esc</kbd> close</span>
    </div>
  </div>
</div>

<!-- Confirm / prompt dialog (replaces native alert/confirm/prompt) -->
<div class="modal-backdrop" id="dialog-modal" onclick="closeDialog(event)"
     role="alertdialog" aria-modal="true" aria-labelledby="dialog-title">
  <div class="modal-card dialog" onclick="event.stopPropagation()">
    <div class="dialog-head" id="dialog-head">
      <div class="icon-wrap" id="dialog-icon"></div>
      <h3 id="dialog-title"></h3>
      <p class="msg" id="dialog-msg"></p>
    </div>
    <div class="dialog-input-wrap" id="dialog-input-wrap" hidden>
      <input id="dialog-input" type="text" autocomplete="off"
             onkeydown="if(event.key==='Enter'){dialogConfirm()}"/>
    </div>
    <div class="dialog-actions">
      <button class="ghost" onclick="dialogCancel()" id="dialog-cancel-btn">Cancel</button>
      <button class="primary" onclick="dialogConfirm()" id="dialog-ok-btn">OK</button>
    </div>
  </div>
</div>

<!-- Graceful upgrade prompt: shown (non-blocking) when a free account's quota
     is exhausted or the 1h cap fires. Recording is never blocked by this modal;
     it only informs and links to the upgrade page. -->
<div class="modal-backdrop" id="upgrade-modal" onclick="closeUpgrade(event)"
     role="alertdialog" aria-modal="true" aria-labelledby="upgrade-title">
  <div class="modal-card dialog" onclick="event.stopPropagation()">
    <button class="xs ghost upgrade-x" onclick="closeUpgrade()" aria-label="Dismiss">
      <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
    </button>
    <div class="dialog-head">
      <div class="icon-wrap">
        <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>
      </div>
      <h3 id="upgrade-title">Free pass limit reached</h3>
      <p class="msg" id="upgrade-msg"></p>
    </div>
    <div class="dialog-actions">
      <button class="ghost" onclick="closeUpgrade()">Maybe later</button>
      <a class="btn primary" id="upgrade-link" href="http://127.0.0.1:8900/upgrade" target="_blank" rel="noopener" onclick="closeUpgrade()">
        <svg class="ic" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>
        See upgrade options
      </a>
    </div>
  </div>
</div>

<!-- My account / usage panel (local; reads /api/trove/status only). -->
<div class="modal-backdrop" id="account-modal" onclick="closeAccountModal(event)"
     role="dialog" aria-modal="true" aria-labelledby="am-title">
  <div class="modal-card acct-card" onclick="event.stopPropagation()">
    <button class="xs ghost acct-x" onclick="closeAccountModal()" aria-label="Close">
      <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
    </button>
    <div class="acct-head">
      <div class="icon-wrap">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>
      </div>
      <div>
        <h3 id="am-title">My account</h3>
        <p class="sub">Anonymous, stored on this device</p>
      </div>
    </div>
    <div class="acct-body">
      <div class="acct-hero">
        <span class="acct-badge" id="am-badge"><span class="dot"></span><span id="am-badge-label">Account</span></span>
        <span class="acct-idwrap"><span class="acct-id" id="am-id"></span></span>
      </div>
      <div class="am-locked" id="am-locked">
        <p class="am-locked-msg">This device's account is encrypted. Enter your passphrase to unlock it, nothing is sent anywhere.</p>
        <input class="am-locked-input" id="am-locked-pass" type="password" autocomplete="current-password" spellcheck="false" placeholder="Passphrase" onkeydown="if(event.key==='Enter'){unlockAccount()}"/>
        <p class="am-locked-err" id="am-locked-err" hidden></p>
        <button class="primary xs" id="am-locked-btn" onclick="unlockAccount()">Unlock</button>
      </div>
      <div class="acct-usage" id="am-usage" hidden>
        <div class="acct-usage-top">
          <span class="lbl">Free sessions this window</span>
          <span class="cnt" id="am-usage-cnt"></span>
        </div>
        <div class="acct-meter"><div class="acct-meter-fill" id="am-usage-fill"></div></div>
        <div class="acct-usage-sub" id="am-usage-sub"></div>
      </div>
      <div class="acct-grid" id="am-grid"></div>
      <div class="acct-sec-title">Remote access</div>
      <div class="am-bridge" id="am-bridge"></div>
      <div class="acct-sec-title">Recent activity</div>
      <ul class="acct-log" id="am-activity"><li class="muted">No activity yet</li></ul>
      <p class="acct-privacy">
        <strong>No personal data.</strong> Your Trove account is an anonymous key pair
        held on this computer, no name, email or payment identity. Usage counts are
        kept as timestamps only. The recovery phrase and full id never leave this device.
      </p>
    </div>
    <div class="acct-actions">
      <button class="ghost xs" onclick="openAccountModal()" data-tip="Re-check with the account service">
        <svg class="ic" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><polyline points="21 3 21 9 15 9"/></svg>
        Refresh
      </button>
      <span class="spacer"></span>
      <a class="ghost xs" id="am-web" href="http://127.0.0.1:8900/account" target="_blank" rel="noopener">
        <svg class="ic" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>
        Open on the web
      </a>
      <button class="primary xs" onclick="closeAccountModal()">Done</button>
    </div>
  </div>
</div>

<!-- Software update panel. Honest about what will happen; never restarts a
     recording without an explicit confirm. -->
<div class="modal-backdrop" id="update-modal" onclick="closeUpdateModal(event)"
     role="dialog" aria-modal="true" aria-labelledby="um-title">
  <div class="modal-card dialog" onclick="event.stopPropagation()" style="position:relative">
    <button class="xs ghost upgrade-x" onclick="closeUpdateModal()" aria-label="Close">
      <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
    </button>
    <div class="dialog-head">
      <div class="icon-wrap">
        <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
      </div>
      <h3 id="um-title">Software update</h3>
      <p class="msg" id="um-msg"></p>
    </div>
    <div class="um-meta" id="um-meta"></div>
    <div class="dialog-actions" id="um-actions"></div>
  </div>
</div>

<!-- Per-model recording schedules + quality (opt-in, non-destructive). -->
<div class="modal-backdrop" id="schedule-modal" onclick="closeSchedules(event)"
     role="dialog" aria-modal="true" aria-labelledby="sch-title">
  <div class="modal-card acct-card" onclick="event.stopPropagation()" style="position:relative">
    <button class="xs ghost acct-x" onclick="closeSchedules()" aria-label="Close">
      <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
    </button>
    <div class="acct-head">
      <div class="icon-wrap">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15 14"/></svg>
      </div>
      <div>
        <h3 id="sch-title">Recording schedules</h3>
        <p class="sub" style="margin:2px 0 0">Record each model only within its window. Opt-in and non-destructive, unscheduled models are untouched.</p>
      </div>
    </div>
    <div class="acct-body">
      <div class="sch-enforce">
        <label class="sch-switch"><input type="checkbox" id="sch-enforce-cb" onchange="toggleEnforce()"/>
          <span>Enforce schedules automatically</span></label>
        <p class="sub" id="sch-enforce-note" style="margin:6px 0 0"></p>
      </div>
      <div class="acct-sec-title">Scheduled models</div>
      <div id="sch-list" class="sch-list"></div>
      <div class="acct-sec-title">Add or edit a schedule</div>
      <div class="sch-form">
        <div class="sch-row">
          <input id="sch-user" type="text" placeholder="username" spellcheck="false"/>
          <input id="sch-site" type="text" placeholder="site (e.g. Chaturbate)" spellcheck="false"/>
        </div>
        <label class="sch-switch"><input type="checkbox" id="sch-enabled"/><span>Schedule enabled for this model</span></label>
        <div class="sch-days" id="sch-days"></div>
        <div class="sch-row">
          <label class="sch-time">From <input id="sch-start" type="time" value="20:00"/></label>
          <label class="sch-time">To <input id="sch-end" type="time" value="02:00"/></label>
        </div>
        <label class="sch-time">Preferred quality
          <select id="sch-quality">
            <option value="">No preference</option>
            <option value="source">Source</option>
            <option value="best">Best</option>
            <option value="1080p">1080p</option>
            <option value="720p">720p</option>
            <option value="480p">480p</option>
            <option value="worst">Lowest</option>
          </select>
        </label>
        <p class="sub" style="margin:2px 0 8px">Quality is applied by the recorder where the site and capture support it.</p>
        <div class="acct-actions" style="padding:0">
          <span class="spacer"></span>
          <button class="primary xs" id="sch-save" onclick="saveSchedule()">Save schedule</button>
        </div>
      </div>
    </div>
  </div>
</div>

<!-- Live settings modal (Live-tab only) -->
<div class="modal-backdrop" id="livesettings-modal" onclick="closeLiveSettings(event)"
     role="dialog" aria-modal="true" aria-labelledby="livesettings-title">
  <div class="modal-card livesettings-card" onclick="event.stopPropagation()">
    <div class="livesettings-head">
      <div>
        <h3 id="livesettings-title">
          <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor"
               stroke-width="2" stroke-linecap="round" stroke-linejoin="round"
               style="vertical-align: -2px; color: var(--accent);">
            <circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>
          </svg>
          Live recording settings
        </h3>
        <p class="muted" style="font-size: 12px; margin: 3px 0 0 0;">
          Applied to new recordings on the next poll cycle. No restart needed.
        </p>
      </div>
      <button class="xs ghost" onclick="closeLiveSettings()" aria-label="Close"><svg class="ic" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg></button>
    </div>

    <div class="livesettings-body">
      <div class="ls-section">
        <div class="ls-section-title">Storage</div>
        <div class="ls-row" style="grid-template-columns: auto 1fr;">
          <label for="cfg-live-output-dir" data-tip="Where live recordings go. Separate from Archive downloads.">Recording folder</label>
          <input id="cfg-live-output-dir" type="text" style="width:100%; text-align:left;"
                 placeholder="(default: <downloads>/_live)"/>
        </div>
      </div>

      <div class="ls-section">
        <div class="ls-section-title">Segmentation</div>
        <div class="ls-row">
          <label for="cfg-live-break-mb" data-tip="Max file size per segment. Recorder rolls to a new file when reached.">Break size
            <span class="ls-unit">MB</span></label>
          <input id="cfg-live-break-mb" type="number" min="0" step="100" placeholder="0 = unlimited"/>
        </div>
        <div class="ls-row">
          <label for="cfg-live-break-min" data-tip="Max recording length before forcing a new segment.">Break length
            <span class="ls-unit">min</span></label>
          <input id="cfg-live-break-min" type="number" min="0" step="5" placeholder="0 = unlimited"/>
        </div>
      </div>

      <div class="ls-section">
        <div class="ls-section-title">Network</div>
        <div class="ls-row">
          <label for="cfg-live-poll-int" data-tip="How often to re-check each model's online status.">Poll interval
            <span class="ls-unit">s</span></label>
          <input id="cfg-live-poll-int" type="number" min="5" step="5" placeholder="30"/>
        </div>
        <div class="ls-row">
          <label for="cfg-live-retry-delay" data-tip="Delay after a failed stream before trying again.">Retry delay
            <span class="ls-unit">s</span></label>
          <input id="cfg-live-retry-delay" type="number" min="1" step="5" placeholder="5"/>
        </div>
        <div class="ls-row">
          <label for="cfg-live-min-speed" data-tip="If the HLS download speed falls below this, log a warning. 0 = no check.">Min speed
            <span class="ls-unit">KB/s</span></label>
          <input id="cfg-live-min-speed" type="number" min="0" step="10" placeholder="0"/>
        </div>
      </div>

      <div class="ls-section">
        <div class="ls-section-title">Reliability</div>
        <div class="ls-row">
          <label for="cfg-live-max-errors" data-tip="Max consecutive errors before auto-pausing. Reset on success.">Max errors, then pause</label>
          <input id="cfg-live-max-errors" type="number" min="1" step="1" placeholder="10"/>
        </div>
        <div class="ls-row switch-row">
          <label for="cfg-live-autoresume" data-tip="Auto-resume paused recorders when they come online again.">Auto-resume on online</label>
          <label class="switch"><input id="cfg-live-autoresume" type="checkbox"/><span class="slider"></span></label>
        </div>
      </div>

      <div class="ls-section">
        <div class="ls-section-title">Post-processing</div>
        <div class="ls-row switch-row">
          <label for="cfg-live-postprocess" data-tip="Convert .ts to .mp4 automatically after each session.">Post-process to MP4</label>
          <label class="switch"><input id="cfg-live-postprocess" type="checkbox"/><span class="slider"></span></label>
        </div>
        <div class="ls-row">
          <label for="cfg-live-keep-n" data-tip="Keep only the last N recorded files per model. 0 = keep all.">Keep last N per model</label>
          <input id="cfg-live-keep-n" type="number" min="0" step="1" placeholder="0 = keep all"/>
        </div>
      </div>
    </div>

    <div class="livesettings-actions">
      <button class="ghost" onclick="closeLiveSettings()">Cancel</button>
      <button class="primary" onclick="saveLiveSettings()">Save live settings</button>
    </div>
  </div>
</div>

<!-- Network settings modal (per-site proxy + Mullvad VPN rotation) -->
<div class="modal-backdrop" id="netsettings-modal" onclick="closeNetSettings(event)" role="dialog" aria-modal="true" aria-labelledby="netsettings-title">
  <div class="modal-card livesettings-card" onclick="event.stopPropagation()">
    <div class="livesettings-head">
      <div>
        <h3 id="netsettings-title">
          <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg>
          Network, Proxy &amp; VPN
        </h3>
        <p class="muted">Pin high-volume sites to a residential proxy, and/or auto-rotate Mullvad on rate-limit. Saved locally only, never pushed.</p>
      </div>
      <button class="xs ghost" onclick="closeNetSettings()" aria-label="Close"><svg class="ic" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg></button>
    </div>

    <div class="livesettings-body">
      <div class="ls-section">
        <div class="ls-section-title">Per-site residential proxy</div>
        <p class="muted" style="font-size:12px; margin:0 0 8px;">Route one site through a dedicated exit IP. Format <code>http://user:pass@host:port</code>. Applies to newly added / restarted bots.</p>
        <div id="net-proxy-rows"></div>
        <button class="ghost xs" onclick="addProxyRow()" style="margin-top:6px;">+ Add site proxy</button>
      </div>

      <div class="ls-section">
        <div class="ls-section-title">Mullvad VPN auto-rotation</div>
        <div class="ls-row">
          <label for="net-vpn-enabled">Enabled</label>
          <input id="net-vpn-enabled" type="checkbox"/>
        </div>
        <div class="ls-row">
          <label for="net-vpn-locations">Locations <span class="muted">(comma-sep Mullvad codes; empty = off)</span></label>
          <input id="net-vpn-locations" type="text" placeholder="nl, se, de, gb, ch, us"/>
        </div>
        <div class="ls-row">
          <label for="net-vpn-restart-thr">Tier 1, restart bots after N rate-limits</label>
          <input id="net-vpn-restart-thr" type="number" min="1" placeholder="10"/>
        </div>
        <div class="ls-row">
          <label for="net-vpn-rotate-thr">Tier 2, rotate VPN after N rate-limits</label>
          <input id="net-vpn-rotate-thr" type="number" min="1" placeholder="25"/>
        </div>
        <div class="ls-row">
          <label for="net-vpn-window">Rate-limit window (sec)</label>
          <input id="net-vpn-window" type="number" min="10" placeholder="120"/>
        </div>
        <div class="ls-row">
          <label for="net-vpn-restart-cd">Restart cooldown (sec)</label>
          <input id="net-vpn-restart-cd" type="number" min="0" placeholder="60"/>
        </div>
        <div class="ls-row">
          <label for="net-vpn-rotate-cd">Rotate cooldown (sec)</label>
          <input id="net-vpn-rotate-cd" type="number" min="0" placeholder="300"/>
        </div>
        <p class="muted" id="net-vpn-clistatus" style="font-size:12px; margin:6px 0 0;"></p>
        <button class="ghost xs" onclick="rotateNow()" style="margin-top:8px;" data-tip="Force-switch the Mullvad exit now; active recordings ride through the gap">Rotate exit now</button>
      </div>
    </div>

    <div class="livesettings-actions">
      <button class="ghost" onclick="resetNetSettings()" style="margin-right:auto;" data-tip="Reset all fields to the shipped defaults">Reset to defaults</button>
      <button class="ghost" onclick="closeNetSettings()">Cancel</button>
      <button class="primary" onclick="saveNetSettings()">Save network settings</button>
    </div>
  </div>
</div>

<!-- Bulk add / import modal (shared between Archive + Live) -->
<div class="modal-backdrop" id="bulkadd-modal" onclick="closeBulkAdd(event)" role="dialog" aria-modal="true" aria-labelledby="bulkadd-title">
  <div class="modal-card bulkadd" onclick="event.stopPropagation()">
    <div class="bulkadd-head">
      <div>
        <h3 id="bulkadd-title">Bulk add</h3>
        <p class="muted" id="bulkadd-sub">Paste one username per line, or upload a JSON config.</p>
      </div>
      <button class="xs ghost" onclick="closeBulkAdd()" aria-label="Close"><svg class="ic" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg></button>
    </div>
    <textarea id="bulkadd-text" rows="10"
              placeholder="alice_example&#10;bob_example&#10;# lines starting with # are comments"
              aria-label="Bulk list"></textarea>
    <div class="bulkadd-actions">
      <label class="file-btn">
        <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M17 8l-5-5-5 5M12 3v12"/></svg>
        Upload JSON
        <input type="file" accept=".json,application/json"
               onchange="bulkaddLoadFile(event)" hidden/>
      </label>
      <div style="flex:1"></div>
      <button class="ghost" onclick="closeBulkAdd()">Cancel</button>
      <button class="primary" onclick="bulkaddSubmit()">Add all</button>
    </div>
  </div>
</div>

<script>
// ── State ────────────────────────────────────────────────────────────────
const BRAND = "{{ brand }}";        // product name (single source of truth, server-injected)
// Small inline icons reused in generated markup.
const CHK_SVG = '<svg viewBox="0 0 24 24" width="11" height="11" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px"><polyline points="20 6 9 17 4 12"/></svg>';
const X_SVG   = '<svg viewBox="0 0 24 24" width="11" height="11" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" style="vertical-align:-1px"><path d="M6 6l12 12M18 6L6 18"/></svg>';
let _config = {};
let _sites = [];                    // [{name, category, backend, needs_auth, auth_info, notes}, ...]
let _history = {};
let _failed = {};
let _auth = {};                     // cookie diagnostics
let _selectedPerformer = null;
let _siteCat = 'all';

// ── Helpers ──────────────────────────────────────────────────────────────
function toast(msg, type = '') {
  const stack = document.getElementById('toast-stack');
  const item = document.createElement('div');
  item.className = 'toast-item ' + (type || 'info');
  const icons = {
    success: '<svg class="icon-small" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>',
    error:   '<svg class="icon-small" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/></svg>',
    info:    '<svg class="icon-small" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>',
  };
  item.innerHTML = (icons[type] || icons.info) + '<span>' + escapeHtml(msg) + '</span>';
  stack.appendChild(item);
  // Keep a rolling max of 5 toasts
  while (stack.children.length > 5) stack.removeChild(stack.firstChild);
  setTimeout(() => {
    item.classList.add('hide');
    setTimeout(() => item.remove(), 300);
  }, 3500);
}
// ── Icons ────────────────────────────────────────────────────────────────
// One inline-SVG set for the whole UI. Previously about half the controls
// used unicode glyphs as icons (▶ ■ ↻ ⌥ ✕ ↗ 👁 🛰 📋 ⬇ ⏳ ⚠). Those render at
// a different weight, size and baseline than the SVG icons next to them, and
// on Windows several fall back to the emoji font and turn up multicoloured —
// so the toolbar never looked like one set. These are stroke-based on
// currentColor, so they inherit button colour and disabled state for free.
const ICONS = {
  play:    '<polygon points="6 3 20 12 6 21 6 3"/>',
  stop:    '<rect x="5" y="5" width="14" height="14" rx="2"/>',
  refresh: '<polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/>',
  dedup:   '<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
  close:   '<line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>',
  external:'<path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/>',
  eye:     '<path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/>',
  satellite:'<circle cx="12" cy="12" r="3"/><path d="M12 2a10 10 0 0 1 10 10M12 6a6 6 0 0 1 6 6"/><path d="M4.9 19.1 9 15M2 22l3-3"/>',
  list:    '<line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/>',
  download:'<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>',
  check:   '<polyline points="20 6 9 17 4 12"/>',
  clock:   '<circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/>',
  alert:   '<path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/>',
  x:       '<circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/>',
};
// size: px. Inline-block so it sits on the text baseline inside buttons.
// ── Theme ──────────────────────────────────────────────────────────────
function setTheme(t) {
  document.documentElement.setAttribute('data-theme', t);
  try { localStorage.setItem('harvestr-theme', t); } catch (_) {}
}
function toggleTheme() {
  const cur = document.documentElement.getAttribute('data-theme') || 'dark';
  const next = cur === 'light' ? 'dark' : 'light';
  setTheme(next);
  try { toast(next === 'light' ? 'Light theme' : 'Dark theme', 'info'); } catch (_) {}
}

// ── Add-from-browser bookmarklet ───────────────────────────────────────
// Sites whose model pages the bookmarklet can read a username from. Keyed by
// a hostname substring → the exact site name the backend expects.
const BKM_SITES = [
  ['stripchat.com', 'StripChat'], ['chaturbate.com', 'Chaturbate'],
  ['bongacams.', 'BongaCams'], ['cam4.com', 'Cam4'], ['camsoda.com', 'CamSoda'],
  ['myfreecams.com', 'MyFreeCams'], ['cams.com', 'CamsCom'],
  ['amateur.tv', 'AmateurTV'], ['cherry.tv', 'CherryTV'],
  ['flirt4free.com', 'Flirt4Free'], ['streamate.com', 'StreaMate'],
  ['manyvids.com', 'ManyVids'], ['dreamcam.com', 'DreamCam'],
  ['xlovecam.com', 'XLoveCam'], ['fansly.com', 'FanslyLive'], ['tango.me', 'Tango'],
];

// The actual code that runs on the cam site. It is stringified + URL-encoded
// into a `javascript:` URL, with the dashboard's own origin baked in so it
// always points back here (works on :7860 prod or :7870 test alike).
function _bkmSource(origin) {
  const map = JSON.stringify(BKM_SITES);
  // Path segments that are clearly navigation, not a username.
  const skip = JSON.stringify(['cam', 'models', 'model', 'girls', 'guys', 'couples',
    'trans', 'tag', 'tags', 'categories', 'category', 'profile', 'rooms', 'room',
    'user', 'users', 'search', 'login', 'signup', 'about', 'live', 'watch', 'c', 'v']);
  return "(function(){try{" +
    "var H=" + JSON.stringify(origin) + ",B=" + JSON.stringify(BRAND) + ";" +
    "var M=" + map + ",S=" + skip + ";" +
    "var host=location.hostname.replace(/^www\\./,'').toLowerCase();" +
    "var site='';for(var i=0;i<M.length;i++){if(host.indexOf(M[i][0])>=0){site=M[i][1];break;}}" +
    "if(!site){alert(B+': '+host+' is not supported yet. Add the model from the dashboard instead.');return;}" +
    "var segs=location.pathname.split('/').filter(Boolean),user='';" +
    "for(var j=0;j<segs.length;j++){var s=decodeURIComponent(segs[j]);" +
    "if(S.indexOf(s.toLowerCase())<0&&/^[A-Za-z0-9_.-]{2,40}$/.test(s)){user=s;break;}}" +
    "if(!user&&location.hash){var h=location.hash.replace(/^#\\/?/,'');if(/^[A-Za-z0-9_.-]{2,40}$/.test(h))user=h;}" +
    "if(!user){user=prompt(B+': enter the '+site+' username to track:','');}" +
    "if(!user)return;user=user.trim();" +
    "window.open(H+'/add?site='+encodeURIComponent(site)+'&u='+encodeURIComponent(user),'_blank');" +
    "}catch(e){alert(B+' bookmarklet error: '+e);}})();";
}
function _bkmUrl() { return 'javascript:' + encodeURIComponent(_bkmSource(location.origin)) + 'void 0'; }

function buildBookmarklet() {
  try {
    const link = document.getElementById('bkm-link');
    if (link) link.setAttribute('href', _bkmUrl());
    const sites = document.getElementById('bkm-sites');
    if (sites) sites.textContent = BKM_SITES.length + ' sites supported';
  } catch (_) {}
}
function bkmClicked(ev) {
  // Clicking it here would run the bookmarklet in the DASHBOARD page (wrong
  // origin, no model). Intercept and tell the user to drag it instead.
  ev.preventDefault();
  toast('Drag this button up to your bookmarks bar, then click it on a model’s page.', 'info');
  return false;
}
async function bkmCopy() {
  try {
    await navigator.clipboard.writeText(_bkmUrl());
    toast('Bookmarklet code copied. Make a new bookmark and paste it as the URL.', 'success');
  } catch (_) {
    // Clipboard API can be blocked on insecure origins; fall back to a prompt.
    promptDialog('Copy this, then create a bookmark and paste it as the URL:',
      { title: 'Bookmarklet code', defaultValue: _bkmUrl(), confirmLabel: 'Done' });
  }
}
function bkmHelp() {
  confirmDialog(
    'This is a <b>bookmarklet</b>, a bookmark that runs a tiny script.<br><br>' +
    '1. Drag the <b>Track on ' + BRAND + '</b> button to your browser’s bookmarks bar ' +
    '(or use <b>Copy code</b> and paste it as a new bookmark’s URL).<br>' +
    '2. Browse to any supported model’s page, e.g. <code>stripchat.com/somebody</code>.<br>' +
    '3. Click the bookmark. ' + BRAND + ' grabs the username and starts tracking them.<br><br>' +
    'No extension, no sign-in. The add happens on this dashboard’s own origin, so it ' +
    'works even though the model’s site is a different domain.',
    { title: 'Add from your browser', tone: 'info', confirmLabel: 'Got it', hideCancel: true });
}

function ico(name, size = 14, extra = '') {
  const body = ICONS[name];
  if (!body) return '';
  return `<svg class="ic" viewBox="0 0 24 24" width="${size}" height="${size}" fill="none"`
    + ` stroke="currentColor" stroke-width="2" stroke-linecap="round"`
    + ` stroke-linejoin="round" aria-hidden="true" ${extra}>${body}</svg>`;
}

function escapeHtml(s) {
  return (s||'').replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function bytesHuman(n) {
  if (!n && n !== 0) return '…';
  const u = ['B','KB','MB','GB','TB']; let i=0; let x=n;
  while (x >= 1024 && i < u.length-1) { x /= 1024; i++; }
  return (i === 0 ? x : x.toFixed(x < 10 ? 2 : 1)) + ' ' + u[i];
}
function secsHuman(n) {
  if (!n || n < 0) return '…';
  if (n < 60) return n + 's';
  if (n < 3600) return Math.floor(n/60) + 'm ' + (n%60).toString().padStart(2,'0') + 's';
  const h = Math.floor(n/3600); const m = Math.floor((n%3600)/60);
  return h + 'h ' + m + 'm';
}
async function api(path, opts={}) {
  const r = await fetch(path, opts);
  if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
  return r.json();
}

// 2026-05-09: defensive POST helper for handlers that just need
// "did the server accept this", not the parsed JSON body. Some browser
// extensions (cookie-extractor, password managers) inject content
// scripts that wrap fetch and break r.json() mid-promise, throwing
// "Cannot read properties of undefined (reading 'useCache')". With the
// regular api() helper that throw collapses callers' success branches
// (toast, counter refresh, modal close) even though the POST itself
// succeeded server-side. apiPostOk bypasses JSON parsing entirely and
// returns a simple {ok, status, error} so callers can react to the
// HTTP result without depending on response-body parsing.
async function apiPostOk(path, body) {
  let ok = false, status = 0, error = '';
  try {
    const r = await fetch(path, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: typeof body === 'string' ? body : JSON.stringify(body),
    });
    status = r.status;
    ok = r.ok;
    if (!r.ok) error = `HTTP ${r.status} ${r.statusText}`;
  } catch (e) {
    error = (e && e.message) || String(e);
  }
  return { ok, status, error };
}

// ── Status + live log ────────────────────────────────────────────────────
async function refreshStatus() {
  try {
    const s = await api('/api/status');
    const dot = document.getElementById('status-dot');
    const txt = document.getElementById('status-text');

    // Build a compact activity label.
    //
    // Deliberately does NOT repeat the recording count, that number already
    // sits in the "Live" tab badge a few pixels away, and showing "58" twice
    // in one header reads as a bug. This pill answers "what is it doing and
    // how fast", the badge answers "how many". Different questions.
    const bits = [];
    if (s.live_recording > 0) {
      const bps = window._liveWriteBps || 0;
      bits.push(`<span style="color:var(--good);">recording</span>`
        + (bps > 0 ? ` <span class="muted">${bytesHuman(bps)}/s</span>` : ''));
    } else if (s.live_running > 0) {
      bits.push(`<span class="muted">${s.live_running.toLocaleString()} armed</span>`);
    }
    if (s.archive_running) {
      const p = s.archive_progress || {};
      if (p.total) {
        bits.push(`<span style="color:var(--accent);">${escapeHtml(p.performer || 'archive')} ${p.done}/${p.total}</span>`);
      } else {
        bits.push(`<span style="color:var(--accent);">${escapeHtml(p.performer || 'archive')}</span>`);
      }
    }

    if (s.any_busy) {
      dot.className = 'status-dot running';
      txt.innerHTML = bits.length ? bits.join(', ') : 'running...';
    } else {
      dot.className = 'status-dot';
      txt.textContent = 'idle';
    }
    // Start button enabled only when NO archive job is running anywhere.
    // Also SAY so: a greyed-out button alone doesn't distinguish "downloading
    // right now" from "unavailable", which is the whole question the user is
    // asking when they look at this control. Swap the label and pulse it.
    const startBtn = document.getElementById('start-btn');
    const startLbl = document.getElementById('start-btn-label');
    const archiveBusy = !!(s.archive_running || s.running);
    startBtn.disabled = archiveBusy;
    document.getElementById('stop-btn').disabled = !archiveBusy;
    startBtn.classList.toggle('is-active', archiveBusy);
    if (startLbl) {
      const p = s.archive_progress || {};
      startLbl.textContent = archiveBusy
        ? (p.total ? `Downloading ${p.done}/${p.total}` : 'Downloading…')
        : 'Start all';
    }
    startBtn.setAttribute('data-tip', archiveBusy
      ? `Downloading${s.current_performer ? ' ' + s.current_performer : ''}, use Stop to cancel`
      : 'Run every performer in config');

    // Live log
    const lv = document.getElementById('log-viewer');
    const autoScroll = document.getElementById('log-autoscroll').checked;
    const shouldScroll = autoScroll && (lv.scrollTop + lv.clientHeight >= lv.scrollHeight - 20);
    lv.innerHTML = (s.log_tail || []).map(line => {
      let cls = '';
      if (line.includes('ERROR')) cls = 'ERROR';
      else if (line.includes('WARN')) cls = 'WARN';
      else if (line.includes('DEBUG')) cls = 'DEBUG';
      return `<span class="${cls}">${escapeHtml(line)}</span>`;
    }).join('\n');
    if (shouldScroll || (autoScroll && s.running)) lv.scrollTop = lv.scrollHeight;
  } catch (e) { console.error(e); }
}

// ── Progress ─────────────────────────────────────────────────────────────
async function refreshProgress() {
  try {
    const p = await api('/api/progress');
    const card = document.getElementById('progress-card');
    const listEl = document.getElementById('progress-list');
    const sessEl = document.getElementById('progress-session');
    const active = p.active || [];
    const sess = p.session || {};
    if (!sess.running && active.length === 0) {
      card.style.display = 'none';
      return;
    }
    card.style.display = 'block';

    // Session summary (top-right of the card header)
    const bits = [];
    if (sess.performer) bits.push('<b>' + escapeHtml(sess.performer) + '</b>');
    if (sess.total_queued) bits.push(`${sess.ok||0}/${sess.total_queued} done`);
    else if ((sess.ok||0) > 0 || (sess.fail||0) > 0) bits.push(`${sess.ok||0} ok`);
    if (sess.fail) bits.push(`<span style="color:var(--bad)">${sess.fail} failed</span>`);
    if (sess.skip) bits.push(`<span style="color:var(--warn)">${sess.skip} skipped</span>`);
    sessEl.innerHTML = bits.join(', ');

    // Phase / activity summary
    const phase = sess.phase || '';
    const phaseIcon = ico({probing: 'satellite', enumerating: 'list',
                           downloading: 'download', done: 'check'}[phase] || 'clock', 13);
    let phaseHtml = '';
    if (phase === 'probing' && sess.probe_total) {
      const pct = Math.min(100, Math.floor(100 * (sess.probe_done||0) / sess.probe_total));
      phaseHtml = `<div class="phase-panel">
        <div class="phase-line">
          <span class="phase-label">${phaseIcon} ${escapeHtml(sess.phase_label || 'Probing sites...')}</span>
          <span class="phase-meta">${sess.probe_done||0} / ${sess.probe_total} probes, ${pct}%${sess.current_site ? ', latest <code>'+escapeHtml(sess.current_site)+'</code>' : ''}</span>
        </div>
        <div class="progress-bar"><div class="fill" style="width:${pct}%"></div></div>
      </div>`;
    } else if (phase === 'enumerating') {
      phaseHtml = `<div class="phase-panel">
        <div class="phase-line">
          <span class="phase-label">${phaseIcon} ${escapeHtml(sess.phase_label || 'Enumerating hits...')}</span>
          <span class="phase-meta">${sess.videos_found||0} videos found so far</span>
        </div>
      </div>`;
    } else if (phase === 'downloading' && sess.total_queued) {
      const done = (sess.ok||0) + (sess.fail||0) + (sess.skip||0);
      const pct = Math.min(100, Math.floor(100 * done / sess.total_queued));
      phaseHtml = `<div class="phase-panel">
        <div class="phase-line">
          <span class="phase-label">${phaseIcon} ${escapeHtml(sess.phase_label || 'Downloading...')}</span>
          <span class="phase-meta">${done} / ${sess.total_queued} videos, ${pct}%</span>
        </div>
        <div class="progress-bar"><div class="fill" style="width:${pct}%"></div></div>
      </div>`;
    } else if (phase === 'done') {
      phaseHtml = `<div class="phase-panel done">
        <span class="phase-label">${phaseIcon} ${escapeHtml(sess.phase_label || 'Done')}</span>
      </div>`;
    }

    // Hits summary: which sites found content
    let hitsHtml = '';
    if ((sess.sites_hit || []).length > 0) {
      hitsHtml = `<div class="hits-row"><span class="hits-label">Sites with videos:</span> ` +
        sess.sites_hit.slice().sort((a,b) => (b.count||0) - (a.count||0))
          .map(h => {
            const url = h.url || '';
            const tip = url
              ? `Open ${escapeHtml(h.site)} page for '${escapeHtml(sess.performer || '')}' in new tab, verify it's the right ${h.count} videos`
              : '';
            const inner = `${escapeHtml(h.site)}, ${h.count}`;
            if (url) {
              return `<a class="pill hit-pill hit-pill-link" href="${escapeHtml(url)}"
                         target="_blank" rel="noopener noreferrer"
                         data-tip="${tip}">${inner}
                         <svg class="ext-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor"
                              stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                           <path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>
                           <polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/>
                         </svg></a>`;
            }
            return `<span class="pill hit-pill">${inner}</span>`;
          })
          .join(' ') + '</div>';
    }

    // Active downloads rows
    let activeHtml = '';
    if (active.length) {
      activeHtml = active.map(a => {
        const pct = Math.min(100, Math.max(0, a.percent || 0));
        const done = bytesHuman(a.bytes_done || 0);
        const total = a.bytes_total ? bytesHuman(a.bytes_total) : '?';
        const speed = a.speed_bps ? bytesHuman(a.speed_bps) + '/s' : '…';
        const eta = a.eta_seconds ? secsHuman(a.eta_seconds) : '…';
        const slot = (a.slot !== undefined && a.slot !== null) ? a.slot : -1;
        const cancelling = (p.cancelled_slots || []).includes(slot);
        const btnTitle = cancelling ? 'Cancelling…' : 'Skip this download';
        // Video-verify link: if we know the source URL, title becomes clickable
        const vurl = a.video_url || '';
        const titleText = escapeHtml(a.title || a.video_id || '');
        const titleFull = escapeHtml(a.title || '');
        const titleEl = vurl
          ? `<a class="title clickable" href="${escapeHtml(vurl)}" target="_blank"
                rel="noopener noreferrer" title="${titleFull}"
                data-tip="Open on ${escapeHtml(a.site || '')} in new tab, verify this is ${escapeHtml(sess.performer || 'the right performer')}">${titleText}</a>`
          : `<span class="title" title="${titleFull}">${titleText}</span>`;
        return `<div class="dl-active${cancelling ? ' cancelling' : ''}" data-slot="${slot}">
          <div class="top">
            <span class="pill ${a.backend === 'yt-dlp' ? 'ytdlp' : 'custom'}">${escapeHtml(a.site || '?')}</span>
            ${titleEl}
            <span class="meta">${done} / ${total}, ${speed}, ETA ${eta}, ${pct.toFixed(1)}%</span>
            <button class="dl-cancel" title="${btnTitle}" aria-label="${btnTitle}"
                    ${slot < 0 || cancelling ? 'disabled' : ''}
                    onclick="cancelSlot(${slot}, event)">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"
                   stroke-linecap="round" stroke-linejoin="round">
                <line x1="18" y1="6" x2="6" y2="18"/>
                <line x1="6" y1="6" x2="18" y2="18"/>
              </svg>
            </button>
          </div>
          <div class="progress-bar"><div class="fill" style="width:${pct}%"></div></div>
        </div>`;
      }).join('');
    } else if (phase === 'downloading') {
      activeHtml = '<div class="dl-empty">Queue ready, waiting for next slot…</div>';
    } else if (!phase || phase === 'idle') {
      activeHtml = '<div class="dl-empty">Session starting, initializing scrapers…</div>';
    }

    listEl.innerHTML = phaseHtml + hitsHtml + activeHtml;
  } catch (e) { console.error('progress', e); }
}

// Cancel one active download (skip it, keep the session running)
async function cancelSlot(slot, ev) {
  if (ev) { ev.preventDefault(); ev.stopPropagation(); }
  if (slot === undefined || slot === null || slot < 0) return;
  const row = document.querySelector('.dl-active[data-slot="' + slot + '"]');
  const titleEl = row ? row.querySelector('.title') : null;
  const title = titleEl ? titleEl.textContent.trim() : 'this download';

  const ok = await confirmDialog(
    'Skip <b>' + escapeHtml(title.slice(0, 80)) + '</b>? It will be marked as skipped and the queue will move to the next video.',
    {title: 'Skip download?', tone: 'warn', confirmLabel: 'Skip', cancelLabel: 'Keep'}
  );
  if (!ok) return;

  // Optimistic UI, grey out the row immediately
  if (row) {
    row.classList.add('cancelling');
    const btn = row.querySelector('.dl-cancel');
    if (btn) { btn.disabled = true; btn.title = 'Cancelling…'; }
  }
  try {
    const res = await fetch('/api/progress/cancel', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({slot})
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({error: 'failed'}));
      if (row) row.classList.remove('cancelling');
      await confirmDialog('Could not cancel: ' + escapeHtml(err.error || 'unknown error'),
        {title: 'Cancel failed', tone: 'danger', confirmLabel: 'OK', hideCancel: true});
    }
  } catch (e) {
    console.error('cancelSlot', e);
    if (row) row.classList.remove('cancelling');
  }
}

// ── Config ───────────────────────────────────────────────────────────────
async function loadConfig() {
  _config = await api('/api/config');
  const g = (id) => document.getElementById(id);
  g('cfg-output-dir').value = _config.output_dir || '';
  g('cfg-max-videos').value = _config.max_videos_per_site || '';
  g('cfg-max-parallel').value = _config.max_parallel_downloads || '';
  g('cfg-aria2c-conn').value = _config.aria2c_connections || '';
  g('cfg-min-disk').value = _config.min_disk_gb || '';
  g('cfg-min-dur').value = _config.min_duration_seconds || '';
  g('cfg-rate').value = _config.rate_limit || '';
  g('cfg-cookies').value = _config.cookies_file || '';
  g('cfg-imp').value = _config.impersonate_target || '';
  g('cfg-proxy').value = _config.download_proxy || '';
  g('cfg-cs-user').value = _config.camsmut_username || '';
  g('cfg-cs-pass').value = _config.camsmut_password || '';
  // Live recording settings
  const live = _config.live || {};
  g('cfg-live-break-mb').value      = live.break_size_mb ?? '';
  g('cfg-live-break-min').value     = live.break_length_min ?? '';
  g('cfg-live-poll-int').value      = live.poll_interval_s ?? '';
  g('cfg-live-retry-delay').value   = live.retry_delay_s ?? '';
  g('cfg-live-max-errors').value    = live.max_errors ?? '';
  g('cfg-live-min-speed').value     = live.min_speed_kbps ?? '';
  g('cfg-live-autoresume').checked  = !!(live.auto_resume ?? true);
  g('cfg-live-postprocess').checked = !!(live.post_process_mp4 ?? false);
  // Populate the "reset history" performer dropdown in the Danger zone
  const rsel = g('reset-performer-select');
  if (rsel) {
    const cur = rsel.value;
    rsel.innerHTML = '<option value="">Pick a performer…</option>' +
      (_config.performers || []).map(p =>
        `<option value="${escapeHtml(p)}">${escapeHtml(p)}</option>`).join('');
    if (cur) rsel.value = cur;
  }
  renderPerformers();
  renderSites();
}

// ── Live settings modal ────────────────────────────────────────────────
function openLiveSettings() {
  // Re-populate from the latest config (loadConfig has already run at boot)
  const g = (id) => document.getElementById(id);
  const live = (_config && _config.live) || {};
  g('cfg-live-output-dir').value    = live.live_output_dir ?? '';
  g('cfg-live-break-mb').value      = live.break_size_mb ?? '';
  g('cfg-live-break-min').value     = live.break_length_min ?? '';
  g('cfg-live-poll-int').value      = live.poll_interval_s ?? '';
  g('cfg-live-retry-delay').value   = live.retry_delay_s ?? '';
  g('cfg-live-max-errors').value    = live.max_errors ?? '';
  g('cfg-live-min-speed').value     = live.min_speed_kbps ?? '';
  g('cfg-live-autoresume').checked  = !!(live.auto_resume ?? true);
  g('cfg-live-postprocess').checked = !!(live.post_process_mp4 ?? false);
  g('cfg-live-keep-n').value        = live.keep_last_n ?? '';
  document.getElementById('livesettings-modal').classList.add('show');
  setTimeout(() => g('cfg-live-output-dir').focus(), 40);
}
function closeLiveSettings(e) {
  if (e && e.target && e.target.id !== 'livesettings-modal') return;
  document.getElementById('livesettings-modal').classList.remove('show');
}
async function saveLiveSettings() {
  const g = (id) => document.getElementById(id);
  // Deliberately sends ONLY the fields this modal owns. Other live.* keys
  // (notably disabled_sites, written by the per-site toggles) are preserved
  // server-side by /api/config's deep merge. Spreading a cached _config.live
  // here instead would post a stale disabled_sites and silently switch parked
  // sites back on.
  const liveCfg = {
    live_output_dir:  g('cfg-live-output-dir').value.trim(),
    break_size_mb:    parseInt(g('cfg-live-break-mb').value)    || 0,
    break_length_min: parseInt(g('cfg-live-break-min').value)   || 0,
    poll_interval_s:  parseInt(g('cfg-live-poll-int').value)    || 30,
    retry_delay_s:    parseInt(g('cfg-live-retry-delay').value) || 5,
    max_errors:       parseInt(g('cfg-live-max-errors').value)  || 10,
    min_speed_kbps:   parseInt(g('cfg-live-min-speed').value)   || 0,
    auto_resume:      !!g('cfg-live-autoresume').checked,
    post_process_mp4: !!g('cfg-live-postprocess').checked,
    keep_last_n:      parseInt(g('cfg-live-keep-n').value)      || 0,
  };
  const merged = {..._config, live: liveCfg};
  // Use raw fetch + manual status check rather than the api() helper.
  // 2026-05-09: some browser extensions (cookie-extractor, password
  // managers) inject content scripts that wrap fetch and throw
  // `useCache` / "receiving end does not exist" errors mid-promise.
  // The api() helper's `r.json()` call gets caught by that and the
  // success branch never runs, so the modal stays open and no toast
  // appears even though the POST itself succeeded server-side.
  // Detect success via HTTP status alone, then run each UI update in
  // its own try/catch so an extension-induced sync throw can't take
  // out the whole chain.
  let savedOK = false;
  let errMsg = '';
  try {
    const r = await fetch('/api/config', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(merged),
    });
    savedOK = r.ok;
    if (!r.ok) errMsg = `HTTP ${r.status} ${r.statusText}`;
  } catch (e) {
    errMsg = (e && e.message) || String(e);
  }
  if (savedOK) {
    try { _config = merged; } catch(_) {}
    try { toast('Live settings saved', 'success'); } catch(_) {}
    try { closeLiveSettings(); } catch(_) {}
  } else {
    try { toast('Error: ' + errMsg, 'error'); } catch(_) {}
  }
}

// ── Network settings modal (per-site proxy + Mullvad VPN rotation) ─────
let _netDefaults = null;
let _netSiteLabels = {CB:'Chaturbate',SC:'StripChat',CS:'CamSoda',SM:'Stripcaster',BC:'BongaCams',C4:'Cam4',XLC:'XLoveCam'};

async function openNetSettings() {
  let data = null, err = '';
  try {
    const r = await fetch('/api/live/netconfig');
    if (r.ok) data = await r.json(); else err = 'HTTP ' + r.status;
  } catch (e) { err = (e && e.message) || String(e); }
  if (!data) { try { toast('Could not load network settings: ' + err, 'error'); } catch(_){} return; }
  _netDefaults = data.defaults || {vpn:{}, site_proxies:{}};
  if (data.site_labels && Object.keys(data.site_labels).length) _netSiteLabels = data.site_labels;
  _netFill(data.site_proxies || {}, data.vpn || {});
  const cs = document.getElementById('net-vpn-clistatus');
  if (cs) {
    cs.textContent = data.vpn_configured
      ? ('Mullvad detected, ' + (data.vpn_status || 'ready'))
      : 'Mullvad CLI not detected or no locations set, rotation is off (no-op). See VPN_SETUP.md.';
  }
  document.getElementById('netsettings-modal').classList.add('show');
}
function closeNetSettings(e) {
  if (e && e.target && e.target.id !== 'netsettings-modal') return;
  document.getElementById('netsettings-modal').classList.remove('show');
}
function _netFill(proxies, vpn) {
  const wrap = document.getElementById('net-proxy-rows');
  wrap.innerHTML = '';
  const entries = Object.entries(proxies || {});
  if (!entries.length) addProxyRow();
  else entries.forEach(([slug, url]) => addProxyRow(slug, url));
  const g = (id) => document.getElementById(id);
  g('net-vpn-enabled').checked = !!(vpn.enabled ?? true);
  const locs = vpn.rotate_locations;
  g('net-vpn-locations').value = Array.isArray(locs) ? locs.join(', ') : (locs || '');
  g('net-vpn-restart-thr').value = vpn.restart_threshold ?? '';
  g('net-vpn-rotate-thr').value  = vpn.rotate_threshold ?? '';
  g('net-vpn-window').value      = vpn.ratelimit_window_sec ?? '';
  g('net-vpn-restart-cd').value  = vpn.restart_cooldown_sec ?? '';
  g('net-vpn-rotate-cd').value   = vpn.rotate_cooldown_sec ?? '';
}
function addProxyRow(slug, url) {
  const wrap = document.getElementById('net-proxy-rows');
  const row = document.createElement('div');
  row.className = 'net-proxy-row';
  row.style.cssText = 'display:flex; gap:6px; margin-bottom:6px; align-items:center;';
  let opts = '';
  Object.entries(_netSiteLabels).forEach(([k, label]) => {
    opts += '<option value="' + k + '"' + (k === slug ? ' selected' : '') + '>' + escapeHtml(label) + ' (' + k + ')</option>';
  });
  row.innerHTML =
    '<select class="net-proxy-site" style="flex:0 0 160px;">' + opts + '</select>'
    + '<input class="net-proxy-url" type="text" placeholder="http://user:pass@host:port" value="' + escapeHtml(url || '') + '" style="flex:1;"/>'
    + '<button class="ghost xs" onclick="this.parentNode.remove()" aria-label="Remove proxy" title="Remove"><svg class="ic" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg></button>';
  wrap.appendChild(row);
}
function _netCollect() {
  const proxies = {};
  document.querySelectorAll('#net-proxy-rows .net-proxy-row').forEach(row => {
    const slug = row.querySelector('.net-proxy-site').value;
    const url = row.querySelector('.net-proxy-url').value.trim();
    if (slug && url) proxies[slug] = url;
  });
  const g = (id) => document.getElementById(id);
  return {
    site_proxies: proxies,
    vpn: {
      enabled: !!g('net-vpn-enabled').checked,
      rotate_locations: g('net-vpn-locations').value,
      restart_threshold:   parseInt(g('net-vpn-restart-thr').value) || 10,
      rotate_threshold:    parseInt(g('net-vpn-rotate-thr').value)  || 25,
      ratelimit_window_sec:parseInt(g('net-vpn-window').value)      || 120,
      restart_cooldown_sec:parseInt(g('net-vpn-restart-cd').value)  || 60,
      rotate_cooldown_sec: parseInt(g('net-vpn-rotate-cd').value)   || 300,
    },
  };
}
async function saveNetSettings() {
  const payload = _netCollect();
  let ok = false, err = '';
  try {
    const r = await fetch('/api/live/netconfig', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
    });
    ok = r.ok;
    if (!r.ok) err = 'HTTP ' + r.status + ' ' + r.statusText;
  } catch (e) { err = (e && e.message) || String(e); }
  if (ok) {
    try { toast('Network settings saved, VPN applied live, proxy on next (re)start', 'success'); } catch(_){}
    try { closeNetSettings(); } catch(_){}
  } else {
    try { toast('Error: ' + err, 'error'); } catch(_){}
  }
}
function resetNetSettings() {
  const d = _netDefaults || {vpn:{}, site_proxies:{}};
  _netFill(d.site_proxies || {}, d.vpn || {});
  try { toast('Reset to defaults, click Save to apply', 'info'); } catch(_){}
}
async function rotateNow() {
  let proceed = true;
  try { proceed = await confirmDialog('Rotate the Mullvad exit now? Active recordings ride through the ~10s gap (same file, no split).'); } catch(_) { proceed = true; }
  if (!proceed) return;
  let ok = false, err = '', resp = null;
  try {
    const r = await fetch('/api/live/netconfig/rotate', {method: 'POST'});
    ok = r.ok;
    try { resp = await r.json(); } catch(_){}
    if (!r.ok) err = (resp && resp.error) || ('HTTP ' + r.status);
  } catch (e) { err = (e && e.message) || String(e); }
  if (ok) { try { toast('Rotating Mullvad exit… (~10 to 30s, recordings ride through)', 'info'); } catch(_){} }
  else    { try { toast('Rotate failed: ' + err, 'error'); } catch(_){} }
}

// ── History reset (danger zone) ───────────────────────────────────────
async function resetHistoryOne() {
  const sel = document.getElementById('reset-performer-select');
  const name = (sel && sel.value || '').trim();
  if (!name) { toast('Pick a performer first', 'error'); return; }
  const ok = await confirmDialog(
    `Clear download + failure history for <b>${escapeHtml(name)}</b>?<br><br>` +
    `Files on disk stay, but ` + BRAND + ` will treat every video as "never seen", ` +
    `next run will re-probe every site and re-download anything new. ` +
    `Useful if you deleted files from disk or you're testing scraper changes.`,
    {title: 'Reset history for one performer', tone: 'warn',
     confirmLabel: 'Reset', cancelLabel: 'Keep'});
  if (!ok) return;
  try {
    const r = await api('/api/history/reset', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({performer: name, include_failed: true})
    });
    toast(`Cleared ${r.removed_history} history + ${r.removed_failed} failed`, 'success');
  } catch(e) { toast('Error: '+e.message, 'error'); }
}

async function resetHistoryAll() {
  const cnt = (_config.performers || []).length;
  const ok = await confirmDialog(
    `Clear history for <b>ALL ${cnt}</b> performers?<br><br>` +
    `This wipes history.json AND failed.json completely. Next full run ` +
    `will re-probe every site for every performer and re-download anything ` +
    `not already on disk. <b>This cannot be undone</b>.`,
    {title: 'Reset ALL history', tone: 'danger',
     confirmLabel: 'Reset everything', cancelLabel: 'Cancel'});
  if (!ok) return;
  try {
    const r = await api('/api/history/reset', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({all: true, include_failed: true})
    });
    toast(`Cleared ${r.removed_history} history + ${r.removed_failed} failed`, 'success');
  } catch(e) { toast('Error: '+e.message, 'error'); }
}

async function resetHistoryFor(name) {
  // Called from per-performer row button
  const ok = await confirmDialog(
    `Clear <b>${escapeHtml(name)}</b>'s history so the next run re-downloads everything new?`,
    {title: 'Reset performer history', tone: 'warn',
     confirmLabel: 'Reset', cancelLabel: 'Keep'});
  if (!ok) return;
  try {
    const r = await api('/api/history/reset', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({performer: name, include_failed: true})
    });
    toast(`Cleared ${r.removed_history} history + ${r.removed_failed} failed`, 'success');
  } catch(e) { toast('Error: '+e.message, 'error'); }
}

// ── Performers ───────────────────────────────────────────────────────────
function renderPerformers() {
  const list = document.getElementById('perf-list');
  const perfs = _config.performers || [];
  if (!perfs.length) {
    list.innerHTML = '<div class="muted" style="padding:16px; text-align:center;">No performers. Add a username above.</div>';
  } else {
    list.innerHTML = perfs.map(p => {
      const hist_count = Object.keys(_history[p.toLowerCase()] || {}).length;
      const isSel = (p === _selectedPerformer);
      return `<div class="perf-row ${isSel ? 'selected' : ''}" onclick="togglePerf('${escapeHtml(p)}')">
        <span class="name">${escapeHtml(p)}</span>
        <span class="count">${hist_count} videos</span>
        <button class="xs" onclick="runSingleByName('${escapeHtml(p)}'); event.stopPropagation()" data-tip="Run just this one" aria-label="Run"><svg class="ic" viewBox="0 0 24 24" width="12" height="12" fill="currentColor" aria-hidden="true"><path d="M7 4.5v15l12-7.5z"/></svg></button>
        <button class="xs" onclick="resetHistoryFor('${escapeHtml(p)}'); event.stopPropagation()"
                data-tip="Reset history so next run re-downloads everything" aria-label="Reset history">
          <svg viewBox="0 0 24 24" width="11" height="11" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
        </button>
        <button class="xs danger" onclick="removePerformer('${escapeHtml(p)}'); event.stopPropagation()" aria-label="Remove"><svg class="ic" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg></button>
      </div>`;
    }).join('');
  }
  document.getElementById('stat-perf').textContent = perfs.length;
}
function togglePerf(name) {
  _selectedPerformer = (_selectedPerformer === name) ? null : name;
  renderPerformers();
}
async function addPerformer() {
  const name = document.getElementById('new-perf').value.trim();
  if (!name) return;
  try {
    await api('/api/config/performer/add', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({name})
    });
    document.getElementById('new-perf').value = '';
    toast('Added ' + name, 'success');
    loadConfig();
  } catch(e) { toast('Error: ' + e.message, 'error'); }
}
async function removePerformer(name) {
  if (!await confirmDialog(
        `Remove <code>${escapeHtml(name)}</code> from the performer list?`,
        {title: 'Remove performer', tone: 'warn',
         confirmLabel: 'Remove', cancelLabel: 'Keep'})) return;
  try {
    await api('/api/config/performer/remove', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({name})
    });
    toast('Removed ' + name);
    loadConfig();
  } catch(e) { toast('Error: ' + e.message, 'error'); }
}

// ── Sites ────────────────────────────────────────────────────────────────
async function loadSites() {
  const d = await api('/api/sites/detailed');
  _sites = d.sites || [];
}
function setSiteCat(cat) {
  _siteCat = cat;
  document.querySelectorAll('#site-tabs .tab').forEach(t => {
    t.classList.toggle('active', t.dataset.cat === cat);
  });
  renderSites();
}
function _visibleSites() {
  if (_siteCat === 'all') return _sites;
  return _sites.filter(s => s.category === _siteCat);
}
function renderSites() {
  const el = document.getElementById('sites-list');
  const enabled = new Set(_config.enabled_sites || []);
  const isEmpty = enabled.size === 0;
  const visible = _visibleSites();
  document.getElementById('sites-count').textContent =
    visible.length + ' sites, ' + (isEmpty ? 'all enabled' : `${enabled.size} selected`);
  if (!visible.length) {
    el.innerHTML = '<div class="muted" style="padding:20px; text-align:center;">No sites in this category.</div>';
    return;
  }
  const authReport = _auth.sites || {};
  el.innerHTML = visible.map(s => {
    const isOn = isEmpty || enabled.has(s.name);
    let authHtml = '';
    if (s.needs_auth) {
      const rep = authReport[s.name];
      const st = rep ? rep.status : 'none';
      const tip = s.auth_info ? s.auth_info.why.replace(/"/g, '&quot;')
                               : 'Some features require cookie auth';
      authHtml = `<span class="auth-icon" data-status="${st}" data-tip="${tip}">
        <svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor"><path d="M12 17a2 2 0 0 1-2-2V11a2 2 0 1 1 4 0v4a2 2 0 0 1-2 2zm6-6V8a6 6 0 0 0-12 0v3H4v10h16V11h-2zm-10-3a4 4 0 0 1 8 0v3H8V8z"/></svg>
      </span>`;
    }
    const badge = s.backend === 'custom' ? `<span class="site-badge" data-tip="Custom scraper">custom</span>`
                                         : `<span class="site-badge" data-tip="yt-dlp extractor">yt-dlp</span>`;
    return `<div class="site-row" onclick="toggleSite('${s.name}', this)">
      <input type="checkbox" ${isOn ? 'checked' : ''} onclick="event.stopPropagation()" onchange="toggleSite('${s.name}', this)"/>
      <span class="site-name">${escapeHtml(s.name)}</span>
      ${authHtml}
      ${badge}
    </div>`;
  }).join('');
}
function toggleSite(name, target) {
  const enabled = new Set(_config.enabled_sites || []);
  const isEmpty = enabled.size === 0;
  if (isEmpty) _sites.forEach(s => enabled.add(s.name));
  // Toggle based on the checkbox if passed target, else flip
  let cb;
  if (target && target.tagName === 'INPUT') cb = target;
  else cb = target && target.querySelector ? target.querySelector('input[type="checkbox"]') : null;
  if (cb && !(target && target.tagName === 'INPUT')) cb.checked = !cb.checked;
  if (cb ? cb.checked : !enabled.has(name)) enabled.add(name);
  else enabled.delete(name);
  const arr = (enabled.size === _sites.length) ? [] : Array.from(enabled);
  _config.enabled_sites = arr;
  clearTimeout(window._sitesSaveT);
  window._sitesSaveT = setTimeout(saveSettings, 500);
  renderSites();
}
function setSitesAll(on) {
  const enabled = new Set(_config.enabled_sites || []);
  const wasEmpty = enabled.size === 0;
  if (wasEmpty) _sites.forEach(s => enabled.add(s.name));
  const visible = _visibleSites();
  visible.forEach(s => { if (on) enabled.add(s.name); else enabled.delete(s.name); });
  const arr = (enabled.size === _sites.length) ? [] : Array.from(enabled);
  _config.enabled_sites = arr;
  saveSettings();
  renderSites();
}

// ── Settings save ────────────────────────────────────────────────────────
async function saveSettings() {
  const g = (id) => document.getElementById(id);
  const cfg = {..._config,
    output_dir: g('cfg-output-dir').value,
    max_videos_per_site: parseInt(g('cfg-max-videos').value) || 10,
    max_parallel_downloads: parseInt(g('cfg-max-parallel').value) || 3,
    aria2c_connections: parseInt(g('cfg-aria2c-conn').value) || 16,
    min_disk_gb: parseFloat(g('cfg-min-disk').value) || 5.0,
    min_duration_seconds: parseFloat(g('cfg-min-dur').value) || 30.0,
    rate_limit: g('cfg-rate').value,
    cookies_file: g('cfg-cookies').value,
    impersonate_target: g('cfg-imp').value,
    download_proxy: g('cfg-proxy').value,
    camsmut_username: g('cfg-cs-user').value,
    camsmut_password: g('cfg-cs-pass').value,
    // Live settings: preserved as-is (edited via the Live tab's gear modal,
    // not from this Archive-side Settings panel).
    live: _config.live || {},
  };
  try {
    await api('/api/config', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(cfg)
    });
    _config = cfg;
    toast('Settings saved', 'success');
    // Re-check auth status after cookie file change
    loadAuth();
  } catch(e) { toast('Error: ' + e.message, 'error'); }
}

// ── Auth panel ───────────────────────────────────────────────────────────
async function loadAuth() {
  _auth = await api('/api/auth');
  renderAuth();
  renderSites();  // re-render to update auth indicators
}
function renderAuth() {
  const el = document.getElementById('auth-list');
  const summary = document.getElementById('auth-summary');
  const sites = _auth.sites || {};
  const total = Object.keys(sites).length;
  const ok = Object.values(sites).filter(s => s.status === 'ok').length;
  summary.textContent = `${ok} of ${total} auth sites configured, cookies: ${_auth.cookies_file_exists ? 'loaded' : 'none'}`;

  // Ordered list of site keys with their info
  const siteMeta = {
    recume:        {label:'Recu.me / Recurbate',
                    why:'Cloudflare-blocked without cookies. Free account = ~5 plays/day; premium = unlimited + official downloads.',
                    signup:'https://recu.me/account/signup',
                    paid:'https://recu.me/account/subscribe',
                    howto:`<ol>
  <li>Sign up at <a href="https://recu.me/account/signup" target="_blank" rel="noopener noreferrer">recu.me/account/signup</a> (free, email only).</li>
  <li><b>For unlimited access</b>, buy a premium plan at <a href="https://recu.me/account/subscribe" target="_blank" rel="noopener noreferrer">recu.me/account/subscribe</a> ($10-$20/month).</li>
  <li>Log into recu.me in Chrome/Firefox.</li>
  <li>Install the "Get cookies.txt LOCALLY" extension, click it, then Export.</li>
  <li>Save the file somewhere (e.g. <code>C:\\Users\\&lt;you&gt;\\harvestr\\cookies.txt</code>).</li>
  <li>In Settings above, paste the path into <b>Cookies file</b>, then save.</li>
</ol>
<p class="muted">The <code>cf_clearance</code> cookie expires in 30-60 min. If scraping stops working, just re-export from your browser.</p>`},
    xcom:          {label:'X.com / Twitter',
                    why:'Premium X = 10× daily quota + long videos + full timeline history. Without auth you get ~1k posts/day, capped at 3200 lifetime per user (X-wide limit).',
                    signup:'https://x.com/i/flow/signup',
                    paid:'https://x.com/i/premium_sign_up',
                    howto:`<ol>
  <li>Log in at <a href="https://x.com" target="_blank" rel="noopener noreferrer">x.com</a> with your <b>premium</b> account (free works too but with much stricter limits).</li>
  <li>Export cookies using "Get cookies.txt LOCALLY" extension.</li>
  <li>Append the exported file to your existing cookies.txt (or use a separate one).</li>
  <li>In Settings, point <b>Cookies file</b> at the path.</li>
</ol>
<p class="muted">Required cookies: <code>auth_token</code>, <code>ct0</code>. Optional but helpful: <code>guest_id</code>, <code>personalization_id</code>.</p>`},
    camwhores_tv:  {label:'camwhores.tv (private videos)',
                    why:'Public videos work without auth. Private/friend-locked uploads require you to be a "friend" of the uploader.',
                    signup:'https://www.camwhores.tv/signup/',
                    howto:`<ol>
  <li>Create account at <a href="https://www.camwhores.tv/signup/" target="_blank" rel="noopener noreferrer">camwhores.tv</a>.</li>
  <li>Upload at least 1 video yourself to become a "member" (required to request friends).</li>
  <li>Add the uploader as a friend (they must accept).</li>
  <li>Log in, export cookies, add to <b>Cookies file</b>.</li>
</ol>`},
    camvault:      {label:'camvault.to',
                    why:'Premium members get full downloads; free accounts see 10-second previews only.',
                    paid:'https://camvault.to/premium'},
    archivebate:   {label:'archivebate.com',
                    why:'HD stream access sometimes requires a logged-in session.'},
    camshowarchives: {label:'camshowarchives.com',
                    why:'No account needed. Recordings sit on free-tier file hosts (fileboom / tezfiles / upstore) and are queued in downloads/deferred.json. Cookies only matter when Cloudflare shows a Turnstile check.',
                    howto:`<ol>
  <li>Open <a href="https://www.camshowarchives.com/" target="_blank" rel="noopener noreferrer">camshowarchives.com</a> and pass the check if one appears.</li>
  <li>Export cookies with "Get cookies.txt LOCALLY" and append them to your cookies.txt.</li>
  <li>In Settings, point <b>Cookies file</b> at the path.</li>
</ol>
<p class="muted"><code>cf_clearance</code> is tied to the browser's user agent and IP and expires; re-export when pages stop loading.</p>`},
    camsmut:       {label:'camsmut.com',
                    why:'Video pages return 404 without a logged-in session. Free account works (no premium tier needed). '+BRAND+' logs in automatically for you when you supply username + password in Settings above.',
                    signup:'https://camsmut.com/register',
                    howto:`<ol>
  <li>Create a free account at <a href="https://camsmut.com/register" target="_blank" rel="noopener noreferrer">camsmut.com/register</a>.</li>
  <li>Come back here, open <b>Settings</b> (above), then fill <b>CamSmut user</b> and <b>CamSmut password</b>.</li>
  <li>Click <b>Save settings</b>. ${BRAND} will auto-login on the next scrape.</li>
</ol>
<p class="muted">No cookies.txt required, credentials are stored in <code>config.json</code>. Delete them anytime by clearing those fields and saving.</p>`},
  };

  // Build cards in our preferred order
  const order = ['recume','xcom','camsmut','camwhores_tv','camvault','archivebate','camshowarchives'];
  el.innerHTML = order.map(key => {
    if (!sites[key]) return '';
    const rep = sites[key];
    const meta = siteMeta[key] || {};
    const statusLabel = {ok:'Cookies OK', partial:'Partial cookies', none:'No cookies'}[rep.status];
    return `<div class="auth-site">
      <div class="header">
        <span class="title">${escapeHtml(meta.label || rep.label)}</span>
        ${meta.paid ? `<a href="${meta.paid}" target="_blank" rel="noopener noreferrer" class="pill info">Buy premium ${ico('external', 10)}</a>` : ''}
        ${meta.signup ? `<a href="${meta.signup}" target="_blank" rel="noopener noreferrer" class="pill">Free signup ${ico('external', 10)}</a>` : ''}
        <span class="status ${rep.status}">${statusLabel}</span>
      </div>
      <div class="why">${escapeHtml(meta.why || '')}</div>
      <div class="cookies">
        <b>Required:</b>
        ${(rep.cookies_required||[]).map(c => {
          const found = (rep.cookies_found||[]).map(x => x.toLowerCase()).includes(c.toLowerCase());
          return `<code style="color:${found?'var(--good)':'var(--bad)'}">${escapeHtml(c)} ${found?CHK_SVG:X_SVG}</code>`;
        }).join(', ')}
      </div>
      ${meta.howto ? `<details>
        <summary>Show cookie-export instructions</summary>
        <div style="padding: 6px 0; color: var(--text-2); font-size: 12.5px;">${meta.howto}</div>
      </details>` : ''}
    </div>`;
  }).join('');
}

// ── History ──────────────────────────────────────────────────────────────
async function loadHistory() {
  _history = await api('/api/history');
  _failed = await api('/api/failed');
  _populateHistSites();
  renderHistory();
  renderFailed();
  // Performer counts depend on history, re-render so each row shows
  // its real video count instead of 0.
  renderPerformers();
}
function _populateHistSites() {
  const sel = document.getElementById('hist-site');
  const existing = new Set(Array.from(sel.options).map(o => o.value));
  const sites = new Set();
  for (const entries of Object.values(_history)) {
    for (const info of Object.values(entries)) {
      if (info.site) sites.add(info.site);
    }
  }
  Array.from(sites).sort().forEach(s => {
    if (!existing.has(s)) {
      const o = document.createElement('option'); o.value = s; o.textContent = s;
      sel.appendChild(o);
    }
  });
}
function renderHistory() {
  const filter = document.getElementById('hist-filter').value.toLowerCase();
  const siteFilter = document.getElementById('hist-site').value;
  const sort = document.getElementById('hist-sort').value;
  const tbody = document.getElementById('hist-body');
  let rows = [];
  let totalSize = 0;
  for (const [perf, entries] of Object.entries(_history)) {
    for (const [gid, info] of Object.entries(entries)) {
      if (filter && !perf.toLowerCase().includes(filter) &&
          !(info.title || '').toLowerCase().includes(filter)) continue;
      if (siteFilter && info.site !== siteFilter) continue;
      rows.push({perf, ...info, gid});
      totalSize += info.filesize || 0;
    }
  }
  const sorts = {
    'date-desc': (a,b) => (b.date || '').localeCompare(a.date || ''),
    'date-asc':  (a,b) => (a.date || '').localeCompare(b.date || ''),
    'size-desc': (a,b) => (b.filesize||0) - (a.filesize||0),
    'size-asc':  (a,b) => (a.filesize||0) - (b.filesize||0),
    'perf':      (a,b) => a.perf.localeCompare(b.perf),
  };
  rows.sort(sorts[sort] || sorts['date-desc']);
  const totalCount = Object.values(_history).reduce((a, v) => a + Object.keys(v).length, 0);
  document.getElementById('stat-hist').textContent = totalCount;
  document.getElementById('hist-count').textContent = rows.length;
  document.getElementById('stat-disk').textContent = bytesHuman(totalSize);

  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="muted" style="text-align:center;padding:20px;">
      No downloads yet, start one above.</td></tr>`;
    return;
  }
  tbody.innerHTML = rows.slice(0, 500).map(r => `
    <tr>
      <td><b>${escapeHtml(r.perf)}</b></td>
      <td><span class="pill">${escapeHtml(r.site || '')}</span></td>
      <td title="${escapeHtml(r.title||'')}">${escapeHtml((r.title||'').slice(0,100))}</td>
      <td style="text-align:right;" class="mono">${bytesHuman(r.filesize||0)}</td>
      <td class="mono">${escapeHtml((r.date||'').slice(0,16).replace('T',' '))}</td>
      <td>
        <button class="xs" onclick="playVideo(${JSON.stringify(r.output || '').replace(/"/g, '&quot;')}, ${JSON.stringify(r.title || '').replace(/"/g, '&quot;')})" data-tip="Play in-browser" aria-label="Play"><svg class="ic" viewBox="0 0 24 24" width="12" height="12" fill="currentColor" aria-hidden="true"><path d="M7 4.5v15l12-7.5z"/></svg></button>
      </td>
    </tr>
  `).join('');
  if (rows.length > 500) {
    tbody.innerHTML += `<tr><td colspan="6" class="muted" style="text-align:center;">
      ...+${rows.length - 500} more (filter to narrow)</td></tr>`;
  }
}

function renderFailed() {
  const tbody = document.getElementById('fail-body');
  const filter = document.getElementById('fail-filter').value.toLowerCase();
  const permF = document.getElementById('fail-perm-filter').value;
  let rows = Object.entries(_failed).map(([gid, info]) => ({gid, ...info}));
  if (permF === 'perm') rows = rows.filter(r => r.permanent);
  else if (permF === 'retry') rows = rows.filter(r => !r.permanent);
  if (filter) rows = rows.filter(r =>
    (r.gid || '').toLowerCase().includes(filter) ||
    (r.reason || '').toLowerCase().includes(filter) ||
    (r.site || '').toLowerCase().includes(filter));
  const permCount = Object.values(_failed).filter(r => r.permanent).length;
  document.getElementById('stat-fail').textContent = permCount;
  document.getElementById('fail-count').textContent = rows.length;
  rows.sort((a,b) => (b.date || '').localeCompare(a.date || ''));
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="5" class="muted" style="text-align:center;padding:20px;">
      Nothing failed. Nice.</td></tr>`;
    return;
  }
  tbody.innerHTML = rows.slice(0, 500).map(r => `
    <tr>
      <td class="mono">${escapeHtml(r.gid)}</td>
      <td><span class="pill">${escapeHtml(r.site || '')}</span></td>
      <td>${escapeHtml((r.reason||'').slice(0,80))}</td>
      <td class="mono">${r.fail_count || 0}</td>
      <td>${r.permanent ? '<span class="pill fail">permanent</span>' : '<span class="pill">retry</span>'}</td>
    </tr>
  `).join('');
}

// ── Library (local recordings) ─────────────────────────────────────────────
let _library = [];                         // full recording list from /api/library
let _libPlayers = [];                      // detected players (allow-list)
let _libPlayer = 'default';                // chosen player id
let _libDur = {};                          // rel -> duration seconds (or null)
let _libSort = {key: 'mtime', dir: 'desc'}; // current sort
let _libLoaded = false;
let _libDurQueue = [];                     // rels pending a duration probe
let _libDurBusy = false;

async function loadLibrary(ev, force) {
  const btn = ev && ev.currentTarget;
  if (btn) { btn.disabled = true; }
  const tbody = document.getElementById('lib-body');
  if (!_libLoaded || force) {
    tbody.innerHTML = `<tr><td colspan="7" class="muted" style="text-align:center;padding:20px;">Scanning local storage…</td></tr>`;
  }
  try {
    const d = await api('/api/library');
    _library = d.recordings || [];
    _libPlayers = d.players || [];
    _libPlayer = d.player || 'default';
    _libLoaded = true;
    // Root path + player picker
    const rootEl = document.getElementById('lib-root');
    rootEl.textContent = d.root || '';
    rootEl.setAttribute('data-tip', (d.root_exists ? '' : '(not found) ') + (d.root || ''));
    _libBuildPlayerSelect();
    _libBuildSiteFilter();
    renderLibrary();
    // Lazily probe durations for everything we loaded.
    _libDur = {};
    _libDurQueue = _library.map(r => r.rel);
    _libPumpDurations();
  } catch(e) {
    tbody.innerHTML = `<tr><td colspan="7" class="muted" style="text-align:center;padding:20px;color:var(--bad);">Could not load library: ${escapeHtml(e.message)}</td></tr>`;
  } finally {
    if (btn) { btn.disabled = false; }
  }
}

function _libBuildPlayerSelect() {
  const sel = document.getElementById('lib-player');
  if (!sel) return;
  sel.innerHTML = '';
  _libPlayers.forEach(p => {
    const o = document.createElement('option');
    o.value = p.id;
    o.textContent = p.available ? p.name : (p.name + ' (not installed)');
    o.disabled = !p.available;
    sel.appendChild(o);
  });
  // Pick the saved player if it's still available, else fall back to default.
  const avail = new Set(_libPlayers.filter(p => p.available).map(p => p.id));
  if (!avail.has(_libPlayer)) _libPlayer = 'default';
  sel.value = _libPlayer;
}

function _libBuildSiteFilter() {
  const sel = document.getElementById('lib-site');
  if (!sel) return;
  const cur = sel.value;
  const sites = Array.from(new Set(_library.map(r => r.site).filter(Boolean))).sort();
  sel.innerHTML = '<option value="">All sites</option>' +
    sites.map(s => `<option value="${escapeHtml(s)}">${escapeHtml(s)}</option>`).join('');
  if (sites.includes(cur)) sel.value = cur;
}

async function libSetPlayer() {
  const sel = document.getElementById('lib-player');
  const pid = sel.value;
  _libPlayer = pid;
  try {
    await apiPostOk('/api/library/player', {player: pid});
  } catch(e) { /* non-fatal; the play call still passes the id explicitly */ }
}

function libClearFilters() {
  document.getElementById('lib-search').value = '';
  document.getElementById('lib-site').value = '';
  document.getElementById('lib-date-from').value = '';
  document.getElementById('lib-date-to').value = '';
  renderLibrary();
}

function setLibSort(key) {
  if (_libSort.key === key) {
    _libSort.dir = _libSort.dir === 'asc' ? 'desc' : 'asc';
  } else {
    _libSort.key = key;
    // Text columns default A->Z; numeric/date columns default high->low.
    _libSort.dir = (key === 'size' || key === 'mtime' || key === 'duration') ? 'desc' : 'asc';
  }
  renderLibrary();
}

function _libFiltered() {
  const q = document.getElementById('lib-search').value.trim().toLowerCase();
  const site = document.getElementById('lib-site').value;
  const from = document.getElementById('lib-date-from').value; // yyyy-mm-dd or ''
  const to = document.getElementById('lib-date-to').value;
  const fromTs = from ? Date.parse(from + 'T00:00:00') / 1000 : null;
  const toTs = to ? Date.parse(to + 'T23:59:59') / 1000 : null;
  return _library.filter(r => {
    if (site && r.site !== site) return false;
    if (fromTs !== null && r.mtime < fromTs) return false;
    if (toTs !== null && r.mtime > toTs) return false;
    if (q) {
      const hay = (r.username + ' ' + r.site + ' ' + r.slug + ' ' + r.file).toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

function renderLibrary() {
  if (!_libLoaded) return;
  const tbody = document.getElementById('lib-body');
  const rows = _libFiltered();
  const {key, dir} = _libSort;
  const mul = dir === 'asc' ? 1 : -1;
  rows.sort((a, b) => {
    let av, bv;
    if (key === 'size' || key === 'mtime') { av = a[key] || 0; bv = b[key] || 0; return (av - bv) * mul; }
    if (key === 'duration') {
      av = _libDur[a.rel]; bv = _libDur[b.rel];
      // Unknown durations sort to the end regardless of direction.
      if (av == null && bv == null) return 0;
      if (av == null) return 1;
      if (bv == null) return -1;
      return (av - bv) * mul;
    }
    av = (a[key] || '').toString().toLowerCase();
    bv = (b[key] || '').toString().toLowerCase();
    return av.localeCompare(bv) * mul;
  });

  document.getElementById('lib-count').textContent = rows.length;
  const badge = document.getElementById('tab-library-badge');
  if (_library.length) { badge.textContent = _library.length; badge.hidden = false; }
  else { badge.hidden = true; }

  // Sort-caret indicators on headers
  document.querySelectorAll('#lib-table th.sortable').forEach(th => {
    const isSorted = th.dataset.sort === key;
    th.classList.toggle('sorted', isSorted);
    th.setAttribute('aria-sort', isSorted ? (dir === 'asc' ? 'ascending' : 'descending') : 'none');
    const caret = th.querySelector('.sort-caret');
    if (caret) caret.textContent = isSorted ? (dir === 'asc' ? '↑' : '↓') : '';
  });

  if (!rows.length) {
    const msg = _library.length
      ? 'No recordings match these filters.'
      : 'No finished recordings on disk yet. Completed captures show up here.';
    tbody.innerHTML = `<tr><td colspan="7" class="muted" style="text-align:center;padding:20px;">${msg}</td></tr>`;
    return;
  }

  tbody.innerHTML = rows.map(r => {
    const d = _libDur[r.rel];
    const durHtml = (d === undefined)
      ? '<span class="lib-dur pending">…</span>'
      : (d === null ? '<span class="lib-dur pending">n/a</span>'
                    : `<span class="lib-dur">${secsHuman(Math.round(d))}</span>`);
    const date = (r.mtime_iso || '').replace('T', ' ').slice(0, 16);
    // Encode rel as a JS-string arg safe inside a double-quoted HTML attribute
    // (same pattern as playVideo in the archive table).
    const relArg = JSON.stringify(r.rel).replace(/"/g, '&quot;');
    return `
    <tr>
      <td><span class="lib-user">${escapeHtml(r.username)}</span></td>
      <td><span class="lib-site-chip" title="${escapeHtml(r.slug)}">${escapeHtml(r.site || r.slug || '?')}</span></td>
      <td class="mono">${escapeHtml(date)}</td>
      <td style="text-align:right;" class="mono">${bytesHuman(r.size || 0)}</td>
      <td style="text-align:right;">${durHtml}</td>
      <td class="lib-col-file"><span class="lib-file" title="${escapeHtml(r.rel)}">${escapeHtml(r.file)}</span></td>
      <td style="text-align:right;white-space:nowrap;">
        <button class="xs primary lib-play-btn" onclick="libPlay(this, ${relArg})" data-tip="Open in the selected player" aria-label="Play ${escapeHtml(r.file)}">
          <svg class="ic" viewBox="0 0 24 24" width="12" height="12" fill="currentColor" aria-hidden="true"><path d="M7 4.5v15l12-7.5z"/></svg>
          Play
        </button>
        <button class="xs ghost" onclick="libReveal(${relArg})" data-tip="Show in folder" aria-label="Show in folder">
          <svg class="ic" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>
        </button>
        <button class="xs ghost" onclick="libCopyPath(${relArg})" data-tip="Copy full path" aria-label="Copy full path">
          <svg class="ic" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
        </button>
        <button class="xs ghost" onclick="libExport(this, ${relArg})" data-tip="Export a copy to the _exports folder" aria-label="Export a copy">
          <svg class="ic" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
        </button>
      </td>
    </tr>`;
  }).join('');
}

function _libRootPath() {
  return (document.getElementById('lib-root').textContent || '').replace(/\\/g, '/').replace(/\/$/, '');
}

async function libOpenRoot() {
  const root = _libRootPath();
  if (!root) return;
  try {
    const r = await apiPostOk('/api/open-folder', {path: root});
    if (!r.ok) toast('Could not open folder: ' + (r.error || ('HTTP ' + r.status)), 'error');
  } catch (e) { toast('Could not open folder', 'error'); }
}

async function libCopyPath(rel) {
  const root = _libRootPath();
  const full = (root ? root + '/' : '') + rel;
  try {
    await navigator.clipboard.writeText(full.replace(/\//g, '\\'));
    toast('Path copied', 'success');
  } catch (e) {
    toast('Copy failed, path: ' + full, 'info');
  }
}

async function libExport(btn, rel) {
  if (btn) btn.disabled = true;
  try {
    const r = await apiPostOk('/api/library/export', {rel: rel});
    if (r.ok) {
      toast(r.already ? 'Already exported to _exports' : 'Exported a copy to _exports', 'success');
    } else {
      toast('Export failed: ' + (r.error || ('HTTP ' + r.status)), 'error');
    }
  } catch (e) {
    toast('Export failed: ' + e.message, 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function libPlay(btn, rel) {
  if (btn) btn.disabled = true;
  try {
    const r = await apiPostOk('/api/library/play', {rel: rel, player: _libPlayer});
    if (r.ok) toast('Opening in ' + (_libPlayerName(_libPlayer)) + '…', 'success');
    else toast('Play failed: ' + (r.error || ('HTTP ' + r.status)), 'error');
  } catch(e) {
    toast('Play failed: ' + e.message, 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

function _libPlayerName(pid) {
  const p = _libPlayers.find(x => x.id === pid);
  return p ? p.name : 'player';
}

async function libReveal(rel) {
  // Reuse the existing confined open-folder endpoint. Build an absolute path
  // from the recordings root; Path() on the server accepts forward slashes on
  // Windows, and open-folder confines the result to the live recordings root.
  try {
    const root = (document.getElementById('lib-root').textContent || '').replace(/\\/g, '/').replace(/\/$/, '');
    if (!root) return;
    const r = await apiPostOk('/api/open-folder', {path: root + '/' + rel});
    if (!r.ok) toast('Could not open folder: ' + (r.error || ('HTTP ' + r.status)), 'error');
  } catch(e) { toast('Could not open folder', 'error'); }
}

// Probe durations a few at a time so a big library doesn't fire hundreds of
// requests at once; each result patches just its row's duration cell.
async function _libPumpDurations() {
  if (_libDurBusy) return;
  _libDurBusy = true;
  try {
    while (_libDurQueue.length) {
      if (_currentPage !== 'library') break;   // stop probing when the user leaves
      const batch = _libDurQueue.splice(0, 4);
      await Promise.all(batch.map(async rel => {
        try {
          const d = await api('/api/library/duration?rel=' + encodeURIComponent(rel));
          _libDur[rel] = (d && 'duration' in d) ? d.duration : null;
        } catch(e) { _libDur[rel] = null; }
      }));
      // Re-render so new durations appear (and duration-sort updates).
      if (_currentPage === 'library') renderLibrary();
    }
  } finally {
    _libDurBusy = false;
  }
}

// ── Library sub-tabs: recordings vs accounts ───────────────────────────────
let _libSub = 'recordings';
function libSub(sub) {
  _libSub = sub;
  document.getElementById('lib-sub-recordings').hidden = sub !== 'recordings';
  document.getElementById('lib-sub-accounts').hidden = sub !== 'accounts';
  document.querySelectorAll('.lib-seg').forEach(b => {
    const on = b.dataset.sub === sub;
    b.classList.toggle('active', on);
    b.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  if (sub === 'accounts') loadAccounts();
}

// ── Accounts (tracked models) ──────────────────────────────────────────────
let _accounts = [];
let _acctLoaded = false;
let _acctSort = {key: 'username', dir: 'asc'};

async function loadAccounts(force) {
  const tbody = document.getElementById('acct-body');
  if (!_acctLoaded || force) {
    tbody.innerHTML = `<tr><td colspan="4" class="muted" style="text-align:center;padding:20px;">Loading tracked models…</td></tr>`;
  }
  try {
    const d = await api('/api/library/accounts');
    _accounts = d.accounts || [];
    _acctLoaded = true;
    document.getElementById('acct-path').textContent = d.path || '';
    document.getElementById('acct-running-pill').textContent = (d.running || 0) + ' running';
    _acctBuildSiteFilter();
    renderAccounts();
    if (d.error) toast('Accounts: ' + d.error, 'error');
  } catch(e) {
    tbody.innerHTML = `<tr><td colspan="4" class="muted" style="text-align:center;padding:20px;color:var(--bad);">Could not load your tracked models: ${escapeHtml(e.message)}</td></tr>`;
  }
}

function _acctBuildSiteFilter() {
  const sel = document.getElementById('acct-site');
  if (!sel) return;
  const cur = sel.value;
  const sites = Array.from(new Set(_accounts.map(a => a.site).filter(Boolean))).sort();
  sel.innerHTML = '<option value="">All sites</option>' +
    sites.map(s => `<option value="${escapeHtml(s)}">${escapeHtml(s)}</option>`).join('');
  if (sites.includes(cur)) sel.value = cur;
}

function acctClearFilters() {
  document.getElementById('acct-search').value = '';
  document.getElementById('acct-site').value = '';
  document.getElementById('acct-running').value = '';
  renderAccounts();
}

function setAcctSort(key) {
  if (_acctSort.key === key) _acctSort.dir = _acctSort.dir === 'asc' ? 'desc' : 'asc';
  else { _acctSort.key = key; _acctSort.dir = 'asc'; }
  renderAccounts();
}

function renderAccounts() {
  if (!_acctLoaded) return;
  const tbody = document.getElementById('acct-body');
  const q = document.getElementById('acct-search').value.trim().toLowerCase();
  const site = document.getElementById('acct-site').value;
  const run = document.getElementById('acct-running').value;
  let rows = _accounts.filter(a => {
    if (site && a.site !== site) return false;
    if (run === 'running' && !a.running) return false;
    if (run === 'paused' && a.running) return false;
    if (q && !a.username.toLowerCase().includes(q)) return false;
    return true;
  });
  const {key, dir} = _acctSort;
  const mul = dir === 'asc' ? 1 : -1;
  rows.sort((a, b) => {
    if (key === 'running') return ((a.running ? 1 : 0) - (b.running ? 1 : 0)) * mul;
    return (a[key] || '').toString().toLowerCase()
      .localeCompare((b[key] || '').toString().toLowerCase()) * mul;
  });

  document.getElementById('acct-count').textContent = rows.length;
  document.querySelectorAll('#acct-table th.sortable').forEach(th => {
    const isSorted = th.dataset.sort === key;
    th.classList.toggle('sorted', isSorted);
    th.setAttribute('aria-sort', isSorted ? (dir === 'asc' ? 'ascending' : 'descending') : 'none');
    const caret = th.querySelector('.sort-caret');
    if (caret) caret.textContent = isSorted ? (dir === 'asc' ? '↑' : '↓') : '';
  });

  if (!rows.length) {
    const msg = _accounts.length ? 'No tracked models match these filters.'
      : 'No tracked models found. Add models from the Live tab to see them here.';
    tbody.innerHTML = `<tr><td colspan="4" class="muted" style="text-align:center;padding:20px;">${msg}</td></tr>`;
    return;
  }
  tbody.innerHTML = rows.map(a => `
    <tr>
      <td><span class="lib-user">${escapeHtml(a.username)}</span></td>
      <td><span class="lib-site-chip">${escapeHtml(a.site || '?')}</span></td>
      <td><span class="acct-run ${a.running ? 'on' : ''}"><span class="dot"></span>${a.running ? 'Running' : 'Paused'}</span></td>
      <td class="lib-col-file"><span class="lib-file">${escapeHtml(a.room_id || '')}</span></td>
    </tr>`).join('');
}

// ── Video preview modal ──────────────────────────────────────────────────
function playVideo(path, title) {
  if (!path) { toast('No file path', 'error'); return; }
  const modal = document.getElementById('preview-modal');
  const vid = document.getElementById('preview-video');
  document.getElementById('preview-title').textContent = title || 'Preview';
  vid.src = '/file?path=' + encodeURIComponent(path);
  modal.classList.add('show');
  vid.play().catch(()=>{});
}
function closePreview(e) {
  if (e && e.target && e.target.id !== 'preview-modal') return;
  document.getElementById('preview-modal').classList.remove('show');
  document.getElementById('preview-video').pause();
  document.getElementById('preview-video').src = '';
}

// ── Run / stop ───────────────────────────────────────────────────────────
async function startDownload() {
  const perfs = _config.performers || [];
  if (!perfs.length) { toast('No performers configured', 'error'); return; }
  if (!await confirmDialog(
        `This will probe every enabled site for <b>${perfs.length}</b> performers and download any new videos found.`,
        {title: 'Start all downloads', tone: 'info',
         confirmLabel: 'Start', cancelLabel: 'Cancel'})) return;
  try {
    await api('/api/run', {method: 'POST'});
    toast('Started', 'success');
    setTimeout(refreshStatus, 600);
    setTimeout(refreshProgress, 600);
  } catch(e) { toast('Error: ' + e.message, 'error'); }
}
async function runSinglePerformer() {
  if (!_selectedPerformer) { toast('Click a performer to select first', 'error'); return; }
  runSingleByName(_selectedPerformer);
}
async function runSingleByName(name) {
  try {
    await api('/api/run', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({performer: name})});
    toast('Started ' + name, 'success');
    setTimeout(refreshStatus, 600);
    setTimeout(refreshProgress, 600);
  } catch(e) { toast('Error: ' + e.message, 'error'); }
}
async function stopDownload() {
  if (!await confirmDialog(
        'Kill the current download subprocess? Partial files in progress will be deleted.',
        {title: 'Stop download', tone: 'danger',
         confirmLabel: 'Stop now', cancelLabel: 'Keep running'})) return;
  try {
    await api('/api/stop', {method:'POST'});
    toast('Stopped');
    setTimeout(refreshStatus, 800);
  } catch(e) { toast('Error: ' + e.message, 'error'); }
}
async function enableTor() {
  toast('Starting Tor... this takes 20-60s on first run', 'info');
  try {
    const r = await api('/api/tor', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({action:'start'})});
    if (r.proxy) {
      document.getElementById('cfg-proxy').value = r.proxy;
      _config.download_proxy = r.proxy;
      toast('Tor running: ' + r.proxy, 'success');
      loadConfig();
    } else {
      toast('Tor start failed: ' + (r.error || 'unknown'), 'error');
    }
  } catch(e) { toast('Error: ' + e.message, 'error'); }
}

async function runDedup() {
  if (!await confirmDialog(
        'Scan every performer folder for duplicate video files (using byte-level fingerprints) and <b>delete</b> the extras. Keeps the most descriptive filename.',
        {title: 'Run dedup', tone: 'warn',
         confirmLabel: 'Run dedup', cancelLabel: 'Cancel'})) return;
  try {
    const r = await api('/api/dedup', {method:'POST'});
    toast(r.message || 'Dedup complete', 'success');
    loadHistory();
  } catch(e) { toast('Error: ' + e.message, 'error'); }
}
async function refreshAll() {
  await Promise.all([loadSites(), loadAuth(), loadConfig(), loadHistory(),
                     refreshStatus(), refreshProgress(), loadDisk(true)]);
  toast('Refreshed');
}

// ── Tab switching ────────────────────────────────────────────────────────
let _currentPage = 'archive';
let _liveSort = 'status';

function switchTab(page) {
  _currentPage = page;
  document.querySelectorAll('.tab-btn').forEach(btn => {
    const active = btn.dataset.page === page;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-selected', active ? 'true' : 'false');
  });
  document.getElementById('page-archive').hidden = page !== 'archive';
  document.getElementById('page-live').hidden = page !== 'live';
  document.getElementById('page-library').hidden = page !== 'library';
  document.getElementById('archive-controls').style.display = page === 'archive' ? 'flex' : 'none';
  document.getElementById('live-controls').style.display = page === 'live' ? 'flex' : 'none';
  document.getElementById('library-controls').style.display = page === 'library' ? 'flex' : 'none';
  if (page === 'live') {
    liveLoadSites();
    liveRefresh();
    // Resume progress banner if a repair job is already running
    _checkExistingRepair();
  }
  if (page === 'library') {
    loadLibrary();
  }
  // Update URL hash so it's shareable / refresh-friendly
  if (history.replaceState) history.replaceState(null, '', '#' + page);
}

// ── Live recording ───────────────────────────────────────────────────────
let _liveSnapshot = {available: false, models: [], summary: {}};
let _liveSites = [];

async function liveLoadSites() {
  console.debug('[live] liveLoadSites');
  if (_liveSites.length) return;
  try {
    const d = await api('/api/live/sites');
    _liveSites = d.sites || [];
    console.debug('[live] sites loaded:', _liveSites.length);
    const sel = document.getElementById('live-new-site');
    const fsel = document.getElementById('live-site-filter');
    if (!sel) { console.error('[live] live-new-site element missing'); return; }
    if (!fsel) { console.error('[live] live-site-filter element missing'); return; }
    _liveSites.forEach(s => {
      const o1 = document.createElement('option');
      o1.value = s.name; o1.textContent = `${s.name} (${s.slug})`;
      if (s.needs_room_id) o1.dataset.needsRoomId = '1';
      sel.appendChild(o1);
      const o2 = document.createElement('option');
      o2.value = s.name; o2.textContent = s.name;
      fsel.appendChild(o2);
    });
    sel.onchange = () => {
      const opt = sel.options[sel.selectedIndex];
      const needsRoomId = opt && opt.dataset.needsRoomId === '1';
      document.getElementById('live-site-hint').textContent = needsRoomId
        ? "We'll auto-resolve the room ID from the username, no extra input needed."
        : '';
    };
  } catch(e) {
    console.error('liveLoadSites', e);
  }
}

// Poll the recordings-drive status and surface the "drive unavailable" banner.
// The recorder holds recording while the drive is away and resumes on its own
// when it returns, so this is purely a status reflection, it starts nothing.
async function checkDriveStatus() {
  const el = document.getElementById('drive-banner');
  if (!el) return;
  try {
    const r = await fetch('/api/live/drive', { cache: 'no-store' });
    const d = await r.json();
    if (d && d.available === false) {
      const detail = document.getElementById('drive-banner-detail');
      if (detail) {
        detail.textContent = 'The drive at ' + (d.drive || 'its path') +
          ' is not mounted, so recording is paused. It resumes automatically when the drive is reconnected.';
      }
      el.hidden = false;
    } else {
      el.hidden = true;
    }
  } catch (_) { /* best-effort: leave the banner as-is */ }
}

async function liveRefresh() {
  checkDriveStatus();
  // 2026-05-10: bypass api() helper which calls r.json(), browser
  // extensions (cookie-extractors, password managers) wrap fetch and
  // sometimes throw mid-parse on the larger Live response (660 KB).
  // When that happens the catch returns early, so renderLiveModels()
  // never runs and the table stays empty even though the request
  // succeeded server-side. Fall back to manual JSON.parse on r.text()
  // to bypass whatever the extension monkey-patched onto Response.
  try {
    const r = await fetch('/api/live/status');
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    let data;
    try {
      data = await r.json();
    } catch (parseErr) {
      // Extension-induced parse failure, try the raw text path
      try {
        const txt = await r.text();
        data = JSON.parse(txt);
      } catch (rawErr) {
        console.error('liveRefresh: both r.json() and JSON.parse(r.text()) failed',
                      parseErr, rawErr);
        // Don't return, keep the previous _liveSnapshot so the UI
        // doesn't blank out on a single transient extension hiccup.
        renderLiveModels();
        return;
      }
    }
    _liveSnapshot = data;
  } catch(e) {
    console.error('liveRefresh failed', e);
    renderLiveModels();
    return;
  }
  console.debug('[live] status: total=' + (_liveSnapshot.summary?.total ?? 0)
                + ' running=' + (_liveSnapshot.summary?.running ?? 0)
                + ' recording=' + (_liveSnapshot.summary?.recording ?? 0));
  // Three states, not two: ready / still starting / genuinely broken.
  const booting = !!_liveSnapshot.booting;
  const avail = !!_liveSnapshot.available && !booting;
  document.getElementById('live-available').style.display = avail ? '' : 'none';
  document.getElementById('live-booting').style.display = booting ? '' : 'none';
  document.getElementById('live-unavailable').style.display =
    (!avail && !booting) ? '' : 'none';
  if (booting) {
    const el = document.getElementById('live-boot-elapsed');
    const secs = _liveSnapshot.boot_elapsed_s || 0;
    if (el) el.textContent = secs ? `Starting for ${durHuman(secs)}…` : '';
    return;
  }
  if (!avail) {
    document.getElementById('live-error').textContent =
      (_liveSnapshot.boot_error || _liveSnapshot.import_error)
        ? 'Error: ' + (_liveSnapshot.boot_error || _liveSnapshot.import_error) : '';
    return;
  }
  _liveApplyStats(_liveSnapshot.summary || {});
  renderLiveModels();
}

// Apply header stats + disk gauge + tab badge from a summary object. Shared by
// the full liveRefresh and the lightweight liveSummaryRefresh.
function _liveApplyStats(s) {
  s = s || {};
  document.getElementById('live-stat-total').textContent = s.total ?? 0;
  document.getElementById('live-stat-running').textContent = s.running ?? 0;
  document.getElementById('live-stat-recording').textContent = s.recording ?? 0;
  document.getElementById('live-stat-size').textContent = bytesHuman(s.total_bytes || 0);
  { const sp = document.getElementById('live-stat-speed');
    const nb = (s.network_bps != null ? s.network_bps : s.download_bps);  // true off-the-wire rate; fall back to write speed
    if (sp) sp.textContent = (nb && nb > 0) ? (bytesHuman(nb) + '/s') : '0 B/s'; }
  { const a = document.getElementById('live-stat-avgspeed');
    const na = (s.network_bps_avg != null ? s.network_bps_avg : s.download_bps_avg);
    if (a) a.textContent = (na && na > 0) ? (bytesHuman(na) + '/s') : '0 B/s'; }
  // Free disk on the recordings drive, color-coded by how full it is.
  try {
    const box = document.getElementById('live-stat-disk-box');
    const val = document.getElementById('live-stat-disk');
    const free = s.disk_free_bytes, usedPct = s.disk_used_pct;
    if (val) val.textContent = (free != null) ? bytesHuman(free) : '…';
    if (box) {
      box.classList.remove('good', 'warn', 'bad');
      const lowGb = (free != null) && free < 10 * 1024 * 1024 * 1024;
      if (usedPct != null) {
        if (usedPct >= 92 || lowGb) box.classList.add('bad');
        else if (usedPct >= 80) box.classList.add('warn');
        else box.classList.add('good');
      }
      // Warn once when the recordings drive is critically full.
      const crit = (usedPct != null && usedPct >= 92) || lowGb;
      if (crit && !window._lowDiskWarned) {
        window._lowDiskWarned = true;
        try { toast('Recording drive almost full: captures may fail soon', 'error'); } catch (_) {}
      } else if (!crit) {
        window._lowDiskWarned = false;
      }
    }
  } catch (_) {}
  // RAG health pill + uptime
  try {
    const h = s.health || { level: 'healthy', reasons: [] };
    const pill = document.getElementById('live-health');
    const txt = document.getElementById('live-health-text');
    if (pill && txt) {
      const map = { healthy: ['green', 'System healthy'], degraded: ['amber', 'Degraded'], problem: ['red', 'Problem'] };
      const m = map[h.level] || map.healthy;
      pill.className = 'health-pill ' + m[0];
      txt.textContent = (h.reasons && h.reasons.length) ? (m[1] + ', ' + h.reasons.join('; ')) : m[1];
    }
    const up = document.getElementById('live-uptime');
    if (up && s.uptime_s != null) up.textContent = 'up ' + durHuman(s.uptime_s);
  } catch (_) {}
  // Disk-fill ETA -> disk box tooltip + label hint
  try {
    const box = document.getElementById('live-stat-disk-box');
    const lbl = document.getElementById('live-stat-disk-label');
    const eta = s.disk_full_eta_s;
    if (box) box.setAttribute('data-tip', (eta != null) ? ('~' + durHuman(eta) + ' until full at current net write rate') : 'Not filling, merger/cleanup keeping pace');
    if (lbl) lbl.textContent = (eta != null && eta < 24 * 3600) ? ('Free, full in ~' + durHuman(eta)) : 'Free on disk';
  } catch (_) {}
  // Top bar "Live" tab badge (only show count when > 0)
  const badge = document.getElementById('tab-live-badge');
  if (badge) {
    if ((s.recording || 0) > 0) { badge.textContent = s.recording; badge.hidden = false; }
    else { badge.hidden = true; }
  }
  try { _liveApplyMonitor(s); } catch (_) {}
  try { _kpiPush(s); } catch (_) {}
}

// Compact duration formatter (uptime, disk-full ETA)
function durHuman(sec) {
  sec = Math.max(0, Math.round(sec || 0));
  if (sec < 90) return sec + 's';
  const m = Math.round(sec / 60);
  if (m < 90) return m + 'm';
  const h = sec / 3600;
  if (h < 48) return (h < 10 ? h.toFixed(1) : Math.round(h)) + 'h';
  return Math.round(h / 24) + 'd';
}

// ── KPI tile sparklines ────────────────────────────────────────────────
// Each stat tile carries a small trend line. The backend only ships history
// for throughput, so we accumulate every tile's value client-side as summaries
// arrive (speed is seeded once from server history so it isn't blank on load).
const _KPI_KEYS = ['total', 'running', 'recording', 'speed', 'avgspeed', 'size', 'disk'];
window._kpiHist = window._kpiHist || {};
function _drawSpark(id, arr) {
  const el = document.getElementById(id);
  if (!el) return;
  const line = el.querySelector('polyline');
  if (!line) return;
  const a = (arr && arr.length >= 2) ? arr : (arr && arr.length ? [arr[0], arr[0]] : [0, 0]);
  const max = Math.max(1, ...a), n = a.length;
  // 0-based scale keeps the trend honest (a near-flat line reads as "stable").
  line.setAttribute('points', a.map((v, i) =>
    ((i / (n - 1)) * 100).toFixed(1) + ',' + (21 - (Math.max(0, v) / max) * 20).toFixed(1)).join(' '));
}
function _kpiPush(s) {
  const nb = (s.network_bps != null ? s.network_bps : s.download_bps) || 0;
  const na = (s.network_bps_avg != null ? s.network_bps_avg : s.download_bps_avg) || 0;
  const v = {
    total: s.total || 0, running: s.running || 0, recording: s.recording || 0,
    speed: nb, avgspeed: na, size: s.total_bytes || 0, disk: s.disk_free_bytes || 0,
  };
  const H = window._kpiHist;
  if (!H._seeded) {
    H._seeded = true;
    const nh = (s.network_hist && s.network_hist.length) ? s.network_hist : (s.speed_hist || []);
    if (nh.length) H.speed = nh.slice(-60);
  }
  _KPI_KEYS.forEach(k => {
    const a = H[k] || (H[k] = []);
    a.push(v[k]);
    if (a.length > 60) a.splice(0, a.length - 60);
    _drawSpark('kspark-' + k, a);
  });
}

// ── Monitor widgets: sparkline / continuity / per-site / alerts / top / RED alert
let _lastHealthLevel = 'healthy';
// ── Alerts feed ────────────────────────────────────────────────────────
// Events are {ts (epoch s), level, msg}. We group identical messages, let the
// user filter by severity and dismiss individually or clear all. Dismissals
// are keyed by signature+timestamp so a genuinely NEW recurrence reappears.
let _alertFilter = 'all';
let _alertDismissed = {};   // signature -> newest ts dismissed
let _alertClearedBefore = 0;
window._lastAlerts = [];

function _alertSig(ev) { return (ev.level || '') + '|' + (ev.msg || ''); }

function setAlertFilter(f) {
  _alertFilter = f;
  document.querySelectorAll('.alert-seg[data-alert-filter]').forEach(b =>
    b.classList.toggle('active', b.dataset.alertFilter === f));
  renderAlerts();
}
function clearAlerts() {
  const now = Date.now() / 1000;
  _alertClearedBefore = Math.max(_alertClearedBefore, now);
  renderAlerts();
  try { toast('Events cleared', 'info'); } catch (_) {}
}
function dismissAlert(idx) {
  // Hide every current instance of this message; a later recurrence returns.
  const g = (window._alertRows || [])[idx];
  if (!g) return;
  _alertDismissed[g.sig] = Math.max(_alertDismissed[g.sig] || 0, g.ts);
  renderAlerts();
}
function renderAlerts() {
  const el = document.getElementById('mon-alerts');
  if (!el) return;
  const raw = window._lastAlerts || [];
  // Filter: severity + cleared-before + per-signature dismissals.
  const visible = raw.filter(ev => {
    if (ev.ts <= _alertClearedBefore) return false;
    const d = _alertDismissed[_alertSig(ev)];
    if (d && ev.ts <= d) return false;
    if (_alertFilter === 'WARNING') return ev.level === 'WARNING';
    if (_alertFilter === 'ERROR') return ev.level === 'ERROR';
    return true;
  });
  // Group identical messages, keep newest ts, count occurrences.
  const groups = new Map();
  visible.forEach(ev => {
    const sig = _alertSig(ev);
    const g = groups.get(sig);
    if (g) { g.count++; if (ev.ts > g.ts) g.ts = ev.ts; }
    else groups.set(sig, { level: ev.level, msg: ev.msg, ts: ev.ts, count: 1, sig });
  });
  const rows = [...groups.values()].sort((a, b) => b.ts - a.ts);
  window._alertRows = rows;
  // Count badge = number of ERROR/WARNING groups currently shown.
  const badge = document.getElementById('alert-count');
  if (badge) {
    const n = rows.length;
    badge.textContent = n > 99 ? '99+' : n;
    badge.hidden = n === 0;
    badge.style.background = rows.some(r => r.level === 'ERROR') ? 'var(--bad)' : 'var(--warn)';
  }
  if (!rows.length) {
    el.innerHTML = '<span class="muted">' +
      (raw.length ? 'no events match this filter' : 'no recent warnings, all clear') + '</span>';
    return;
  }
  el.innerHTML = rows.map((g, i) => {
    const t = relTime(new Date(g.ts * 1000).toISOString());
    return `<div class="ev ${g.level}">` +
      `<span class="lv"></span>` +
      `<span class="t">${t}</span>` +
      `<span class="m" data-tip="${escapeHtml(g.msg)}">${escapeHtml(g.msg)}</span>` +
      (g.count > 1 ? `<span class="n">×${g.count}</span>` : '') +
      `<button class="x" title="Dismiss" aria-label="Dismiss event" onclick="dismissAlert(${i})">×</button>` +
      `</div>`;
  }).join('');
}

function _liveApplyMonitor(s) {
  // Throughput chart: network (off-the-wire) + write (disk) as two series on a
  // shared scale, distinct colors. network_hist is used when the backend sends
  // it; otherwise we accumulate the polled network rate client-side.
  try {
    const nb = (s.network_bps != null ? s.network_bps : s.download_bps) || 0;
    const wb = s.download_bps || 0;
    const nc = document.getElementById('mon-net-cur');
    const wc = document.getElementById('mon-wr-cur');
    if (nc) nc.textContent = (nb > 0 ? bytesHuman(nb) + '/s' : '0 B/s');
    if (wc) wc.textContent = (wb > 0 ? bytesHuman(wb) + '/s' : '0 B/s');
    let net = (s.network_hist && s.network_hist.length) ? s.network_hist.slice() : [];
    if (!net.length) {
      const acc = window._netAccum || (window._netAccum = []);
      acc.push(Math.max(0, nb));
      if (acc.length > 64) acc.splice(0, acc.length - 64);
      net = acc;
    }
    const wr = s.speed_hist || [];
    const max = Math.max(1, ...net, ...wr);  // shared scale so the two are comparable
    const setLine = (id, hist) => {
      const line = document.getElementById(id);
      if (!line) return;
      if (hist.length > 1) {
        const n = hist.length;
        line.setAttribute('points', hist.map((v, i) =>
          ((i / (n - 1)) * 300).toFixed(1) + ',' + (44 - (Math.max(0, v) / max) * 42).toFixed(1)).join(' '));
      } else {
        line.setAttribute('points', '');
      }
    };
    setLine('mon-spark-net', net);
    setLine('mon-spark-line', wr);
  } catch (_) {}
  // Continuity
  try {
    const c = document.getElementById('mon-continuity');
    if (c) c.textContent = 'avg fragment ' + (s.avg_fragment_mb ? Math.round(s.avg_fragment_mb) + ' MB' : '…') +
      ', avg ' + (s.download_bps_avg > 0 ? bytesHuman(s.download_bps_avg) + '/s' : '0 B/s');
  } catch (_) {}
  // Per-site RAG dots
  try {
    const el = document.getElementById('mon-site-dots'), sites = s.sites || [];
    if (el) el.innerHTML = sites.length ? sites.map(x => {
      // enabled may be absent on an older backend, treat that as ON.
      const on = (x.enabled !== false);
      const tip = on
        ? `${x.recording}/${x.public} recording, ${x.error} error, click to STOP recording ${x.site}`
        : `${x.site} recording is OFF, click to resume`;
      return `<span class="site-dot tog ${on ? '' : 'disabled'}" role="button" tabindex="0"`
        + ` data-site="${escapeHtml(x.site)}" data-on="${on ? 1 : 0}" data-tip="${escapeHtml(tip)}">`
        + `<span class="d ${on ? x.level : 'off'}"></span>`
        + `<span class="nm">${escapeHtml(x.site)}</span> `
        + (on ? x.recording : '<span class="off-tag">OFF</span>')
        + `</span>`;
    }).join('') : '<span class="muted">…</span>';
  } catch (_) {}
  // Alerts feed (grouped, filterable, dismissible, see renderAlerts)
  try { window._lastAlerts = s.alerts || []; renderAlerts(); } catch (_) {}
  // Top recorders
  try {
    const el = document.getElementById('mon-top'), t = s.top_recorders || [];
    if (el) el.innerHTML = t.length ? t.map(r =>
      `<div class="toprow"><span class="nm">${escapeHtml(r.username)} <span class="muted">${escapeHtml(r.site)}</span></span><span class="mb">${r.mb} MB</span></div>`).join('')
      : '<span class="muted">…</span>';
  } catch (_) {}
  // RED desktop + sound alert (only on transition INTO problem)
  try {
    const lvl = (s.health && s.health.level) || 'healthy';
    if (lvl === 'problem' && _lastHealthLevel !== 'problem')
      _notifyRed(BRAND + ' problem, ' + (((s.health || {}).reasons || []).join('; ') || 'recorder needs attention'));
    _lastHealthLevel = lvl;
  } catch (_) {}
}
async function pollVpnStatus() {
  try {
    // A failed poll (503 while the fleet boots) mustn't count as fresh, or the
    // panel sits on its "–" placeholder for the full 30s interval.
    const r = await fetch('/api/live/vpnstatus'); if (!r.ok) { window._lastVpnPoll = 0; return; }
    const v = await r.json(), el = document.getElementById('mon-vpn'); if (!el) return;
    if (!v.configured && !v.exit_ip) { el.innerHTML = '<span class="muted">VPN not detected</span>'; return; }
    const flag = v.country ? _countryFlag(v.country) : '';
    const on = v.enabled !== false;
    // "armed" needs BOTH the switch on and a usable CLI+locations; say which
    // is missing rather than a bare "off" the user can't act on.
    const rot = !on ? 'rotation OFF'
              : v.account_expired ? 'rotation paused, Mullvad account expired'
              : v.other_vpn ? ('rotation paused, ' + v.other_vpn + ' is the active VPN')
              : (v.configured ? ('rotation armed, ' + (v.locations || []).join('/'))
                              : 'rotation on, but Mullvad CLI/locations missing');
    const last = (v.last_rotate_ago_s != null) ? ('last rotate ' + durHuman(v.last_rotate_ago_s) + ' ago') : 'no rotations yet';
    el.innerHTML =
      `<div><b>${flag} ${v.country || '?'}</b> <span class="muted">${escapeHtml([v.provider, v.relay].filter(Boolean).join(', '))}</span></div>` +
      `<div>${escapeHtml(v.exit_ip || '…')} <span class="muted">${v.connected ? 'connected' : (v.provider ? 'reconnecting' : 'no VPN')}</span></div>` +
      `<div class="vpn-rot-row">` +
        `<button class="vpn-toggle ${on ? 'on' : 'off'}" id="vpn-rot-toggle"` +
        ` role="switch" aria-checked="${on}"` +
        ` data-tip="${on ? 'Auto-rotate the exit IP when a site rate-limits. Click to disable.'
                         : 'Auto-rotation disabled. Click to enable.'}">` +
          `<span class="knob"></span></button>` +
        `<span class="muted">${rot}</span>` +
      `</div>` +
      `<div class="muted">${last}</div>`;
    const tg = document.getElementById('vpn-rot-toggle');
    if (tg) tg.onclick = () => vpnToggleRotation(!on);
  } catch (_) {}
}
async function vpnToggleRotation(enable) {
  const tg = document.getElementById('vpn-rot-toggle');
  if (tg) tg.disabled = true;            // stop a double-click racing the poll
  try {
    const r = await api('/api/live/vpn/rotation', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({enabled: enable})});
    toast('VPN auto-rotation ' + (enable ? 'enabled' : 'disabled')
          + (r && r.applied_live === false ? ' (saved; restart to apply)' : ''),
          enable ? 'success' : 'info');
  } catch (e) {
    toast('Could not change rotation: ' + (e.message || e), 'error');
  } finally {
    if (tg) tg.disabled = false;
    window._lastVpnPoll = 0;             // force an immediate refresh
    try { await pollVpnStatus(); } catch (_) {}
  }
}
function _countryFlag(cc) { try { return cc.toUpperCase().replace(/./g, c => String.fromCodePoint(127397 + c.charCodeAt(0))); } catch (_) { return ''; } }
function _notifyRed(msg) {
  try { toast(msg, 'error'); } catch (_) {}
  try {
    if ('Notification' in window) {
      if (Notification.permission === 'granted') new Notification(BRAND, { body: msg });
      else if (Notification.permission !== 'denied') Notification.requestPermission();
    }
  } catch (_) {}
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const o = ctx.createOscillator(), g = ctx.createGain();
    o.connect(g); g.connect(ctx.destination); o.frequency.value = 660; g.gain.value = 0.08;
    o.start(); o.frequency.setValueAtTime(440, ctx.currentTime + 0.15); o.stop(ctx.currentTime + 0.3);
  } catch (_) {}
}

// Fast stats-only refresh via /api/live/summary (no model list, no card
// re-render) for snappy header updates between the heavier full refreshes.
let _liveLastSig = '';
async function liveSummaryRefresh() {
  try {
    const r = await fetch('/api/live/summary');
    if (!r.ok) return;
    const data = await r.json();
    if (!data || data.available === false) return;
    const s = data.summary || {};
    // Share the write rate with the header status pill, which polls a
    // different endpoint (/api/status) that has no throughput field.
    window._liveWriteBps = s.download_bps_avg || 0;
    _liveApplyStats(s);
    // VPN exit panel: poll its own endpoint at most every 30s (external IP lookup).
    // Only while the panel is on screen: a poll made from the Archive tab found
    // no panel to fill yet still reset the timer, leaving "–" on switching over.
    const _vpnEl = document.getElementById('mon-vpn');
    if (_vpnEl && _vpnEl.offsetParent !== null
        && Date.now() - (window._lastVpnPoll || 0) > 30000) { window._lastVpnPoll = Date.now(); pollVpnStatus(); }
    // Refresh cards immediately on STRUCTURAL changes (model added/removed or
    // started/stopped polling). Deliberately excludes the recording count,
    // which flickers constantly at scale and would force a full re-render every
    // tick; the ~12s floor handles recording-state card updates.
    const sig = `${s.total}|${s.running}`;
    if (sig !== _liveLastSig) {
      _liveLastSig = sig;
      if (_currentPage === 'live') liveRefresh();
    }
  } catch (_) {}
}

function liveSetSort(mode) {
  _liveSort = mode;
  document.querySelectorAll('.chip[data-sort]').forEach(el => {
    el.classList.toggle('active', el.dataset.sort === mode);
  });
  renderLiveModels();
}

function renderLiveModels() {
  const root = document.getElementById('live-models');
  let models = [...(_liveSnapshot.models || [])];
  const filter = document.getElementById('live-filter').value.toLowerCase();
  const siteF = document.getElementById('live-site-filter').value;
  const statusF = document.getElementById('live-status-filter').value;
  if (filter) models = models.filter(m => m.username.toLowerCase().includes(filter));
  if (siteF) models = models.filter(m => m.site === siteF);
  if (statusF) {
    const ok = new Set(statusF.split(','));
    models = models.filter(m => ok.has(m.status));
  }
  const statusRank = {PUBLIC:0, PRIVATE:1, ONLINE:2, OFFLINE:3, LONG_OFFLINE:4,
                      RATELIMIT:5, CLOUDFLARE:5, RESTRICTED:5, ERROR:6,
                      DELETED:7, NOTEXIST:7, NOTRUNNING:8, UNKNOWN:9};
  const sorts = {
    status: (a,b) => (statusRank[a.status]||9) - (statusRank[b.status]||9) || a.username.localeCompare(b.username),
    name:   (a,b) => a.username.localeCompare(b.username),
    site:   (a,b) => a.site.localeCompare(b.site) || a.username.localeCompare(b.username),
    size:   (a,b) => b.size_bytes - a.size_bytes,
  };
  models.sort(sorts[_liveSort] || sorts.status);

  if (!models.length) {
    root.innerHTML = `<div class="empty-state" style="grid-column: 1 / -1;">
      <svg class="big-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><circle cx="12" cy="12" r="9" opacity=".35"/></svg>
      <div>No models tracked. Add one above.</div>
    </div>`;
    return;
  }

  // 2026-05-10: render each model card inside its own try/catch so a
  // single record with unexpected data shape (null tags, missing
  // status_color, etc.) can't crash the whole list and leave the UI
  // empty. Failed cards become a small placeholder showing the user
  // SOMETHING for that key with a console error for debugging.
  const renderOne = (m) => {
    const dot = `<span class="state-dot ${m.status_color}" aria-hidden="true"></span>`;
    const cls = [];
    if (m.recording) cls.push('recording');
    if (m.status === 'PUBLIC') cls.push('live-now');
    if (m.status === 'ERROR' || m.status === 'NOTEXIST' || m.status === 'DELETED') cls.push('error-state');
    if (!m.running && (m.status === 'OFFLINE' || m.status === 'NOTRUNNING')) cls.push('paused-state');
    const size = m.size_bytes ? bytesHuman(m.size_bytes) : '…';

    // Hero thumbnail
    const hero = m.thumb_url || m.avatar_url;
    const heroHtml = hero
      ? `<div class="hero${m.avatar_url && !m.thumb_url ? ' small' : ''}"
              style="background-image: url('${escapeHtml(hero)}');"></div>`
      : '';

    // Badges: country / age / gender / language / viewers / duration
    const badges = [];
    if (m.country) badges.push(`<span class="badge country" data-tip="Country">${_flagEmoji(m.country)} ${escapeHtml(m.country)}</span>`);
    if (m.gender) badges.push(`<span class="badge" data-tip="Gender">${_genderIcon(m.gender)} ${escapeHtml(m.gender)}</span>`);
    if (m.age) badges.push(`<span class="badge age" data-tip="Age">${m.age}</span>`);
    if (m.language) badges.push(`<span class="badge language">${escapeHtml(m.language)}</span>`);
    if (m.spectators != null && m.status === 'PUBLIC')
      badges.push(`<span class="badge viewers" data-tip="Viewers now">${ico('eye', 11)} ${numHuman(m.spectators)}</span>`);
    if (m.stream_duration_s && m.status === 'PUBLIC')
      badges.push(`<span class="badge duration" data-tip="Streaming for">${secsHuman(m.stream_duration_s)}</span>`);
    const badgesHtml = badges.length
      ? `<div class="badges">${badges.join('')}</div>` : '';

    // Tags (top 5)
    const tags = (m.tags || []).slice(0, 5);
    const tagsHtml = tags.length
      ? `<div class="tags">${tags.map(t =>
          `<span class="tag-chip">#${escapeHtml(t)}</span>`).join('')}</div>`
      : '';

    // Frequency / history
    const lastOn = m.last_online_ts ? relTime(m.last_online_ts) : '…';
    const nextPred = m.next_predicted_ts ? relTime(m.next_predicted_ts) : '…';
    // Coerce stats to numbers before arithmetic, the backend can serialize
    // these as strings for some models, and `"5.2".toFixed` throws, which was
    // the Chaturbate-card "render error" root cause.
    const _hrs = Number(m.online_hours_7d) || 0;
    const hoursW = _hrs ? _hrs.toFixed(1) + 'h' : '…';
    const sessW = Number(m.online_sessions_7d) || 0;
    const _avg = Number(m.avg_session_minutes) || 0;
    const avgMin = _avg ? Math.round(_avg) + 'm' : '…';
    const lastOnClass = m.last_online_ts ? 'good' : '';
    const freqGrid = (m.last_online_ts || m.next_predicted_ts || sessW > 0)
      ? `<div class="freq-grid">
          <span class="k">Last online</span>
          <span class="v ${lastOnClass}" title="${escapeHtml(m.last_online_ts || '')}">${lastOn}</span>
          <span class="k">Next (pred.)</span>
          <span class="v accent" title="${escapeHtml(m.next_predicted_ts || '')}">${nextPred}</span>
          <span class="k">Sessions/7d</span>
          <span class="v">${sessW}</span>
          <span class="k">Hours/7d</span>
          <span class="v">${hoursW}</span>
          <span class="k">Avg session</span>
          <span class="v">${avgMin}</span>
          <span class="k">Total recorded</span>
          <span class="v good">${size}</span>
        </div>`
      : '';

    // Actions: state-appropriate
    // running + recording → Pause (stops recording, keeps polling) + Stop
    // running + not recording (polling) → Pause + Stop
    // not running → Resume (= Start polling)
    const u = escapeHtml(m.username);
    const s = escapeHtml(m.site);
    let actions = '';
    if (m.running) {
      actions = `
        <button class="warn" onclick="livePause('${u}','${s}')"
                data-tip="Pause polling (can resume later)">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><line x1="6" y1="4" x2="6" y2="20"/><line x1="18" y1="4" x2="18" y2="20"/></svg>
          Pause
        </button>
        <button class="danger" onclick="liveStop('${u}','${s}')"
                data-tip="Stop + close any active recording">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="5" width="14" height="14" rx="1"/></svg>
          Stop
        </button>`;
    } else {
      actions = `
        <button class="success" onclick="liveStart('${u}','${s}')"
                data-tip="Resume polling">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polygon points="5 3 19 12 5 21 5 3"/></svg>
          Start
        </button>`;
    }
    // Folder, opens live_dir/<user> [SITE]/ in explorer
    actions += `
      <button class="ghost icon-only" onclick="liveOpenFolder('${u}','${escapeHtml(m.site_slug || m.site)}')"
              data-tip="Open recordings folder on disk" aria-label="Open folder">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>
      </button>`;
    // Repair, checks every recorded file in this model's folder, fixes
    // what it can (remux or re-encode) and flags the hopeless ones.
    actions += `
      <button class="ghost icon-only" onclick="liveRepair('${u}','${s}')"
              data-tip="Check + repair recordings (ffprobe validate, ffmpeg fix)" aria-label="Repair recordings">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/></svg>
      </button>`;
    actions += `
      <button class="ghost icon-only" onclick="liveRemove('${u}','${s}')"
              data-tip="Remove from tracking (X)" aria-label="Remove">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
      </button>`;

    return `<div class="live-card ${cls.join(' ')}">
      ${heroHtml}
      <div class="top">
        <span class="username" title="${escapeHtml(m.username)}">${escapeHtml(m.username)}</span>
        <span class="site-chip" data-tip="Site slug: ${escapeHtml(m.site_slug)}">${escapeHtml(m.site)}</span>
      </div>
      <div class="status-row">
        ${dot}
        <span class="state-label ${m.status_color}">${escapeHtml(m.status_label)}</span>
        <span style="flex:1"></span>
        ${m.followers != null ? `<span class="meta" data-tip="Followers">♥ ${numHuman(m.followers)}</span>` : ''}
      </div>
      ${badgesHtml}
      ${tagsHtml}
      ${freqGrid}
      <div class="actions">${actions}</div>
    </div>`;
  };

  root.innerHTML = models.map(m => {
    try {
      return renderOne(m);
    } catch (err) {
      console.error('renderLiveModels: card failed for', m && m.key, err);
      // Never show a broken "render error" stub. Fall back to a clean,
      // in-design card so the model stays visible and controllable even when
      // an optional field (badges/history/thumbnail) has an odd shape.
      const u = escapeHtml((m && m.username) || '?');
      const s = escapeHtml((m && m.site) || '?');
      const sl = escapeHtml((m && m.status_label) || 'offline');
      const sc = (m && m.status_color) || 'text-3';
      const act = (m && m.running)
        ? `<button class="danger" onclick="liveStop('${u}','${s}')" data-tip="Stop">Stop</button>`
        : `<button class="success" onclick="liveStart('${u}','${s}')" data-tip="Start polling">Start</button>`;
      return `<div class="live-card">
        <div class="top">
          <span class="username" title="${u}">${u}</span>
          <span class="site-chip">${s}</span>
        </div>
        <div class="status-row">
          <span class="state-dot ${sc}" aria-hidden="true"></span>
          <span class="state-label ${sc}">${sl}</span>
        </div>
        <div class="actions">${act}
          <button class="ghost icon-only" onclick="liveRemove('${u}','${s}')" data-tip="Remove" aria-label="Remove">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
          </button>
        </div>
      </div>`;
    }
  }).join('');
}

function _flagEmoji(cc) {
  if (!cc || cc.length !== 2) return '🌐';
  const base = 0x1F1E6;
  const A = 'A'.charCodeAt(0);
  return String.fromCodePoint(base + (cc.toUpperCase().charCodeAt(0) - A))
       + String.fromCodePoint(base + (cc.toUpperCase().charCodeAt(1) - A));
}
function _genderIcon(g) {
  const s = (g || '').toLowerCase();
  return s.startsWith('f') ? '♀'
       : s.startsWith('m') ? '♂'
       : s.startsWith('t') ? '⚧'
       : s.startsWith('c') || s.startsWith('b') ? '⚤'
       : '';
}

function numHuman(n) {
  if (n == null) return '';
  if (n >= 1e6) return (n/1e6).toFixed(1).replace(/\.0$/,'') + 'M';
  if (n >= 1e3) return (n/1e3).toFixed(1).replace(/\.0$/,'') + 'k';
  return '' + Math.round(n);
}

function relTime(iso) {
  if (!iso) return '…';
  const now = Date.now();
  const t = new Date(iso).getTime();
  if (isNaN(t)) return '…';
  const diffSec = Math.floor((t - now) / 1000);
  const future = diffSec > 0;
  const d = Math.abs(diffSec);
  let out;
  if (d < 60) out = 'now';
  else if (d < 3600) out = Math.floor(d/60) + 'm';
  else if (d < 86400) out = Math.floor(d/3600) + 'h';
  else if (d < 7*86400) out = Math.floor(d/86400) + 'd';
  else out = Math.floor(d/86400) + 'd';
  if (out === 'now') return 'now';
  return future ? 'in ' + out : out + ' ago';
}

// Optimistic Live-tab updates: patch the local snapshot for instant feedback,
// then reconcile with the server in the background. Avoids a full re-fetch +
// re-render of every model on each click.
function _liveLocalPatch(username, site, fn) {
  try {
    if (!_liveSnapshot || !Array.isArray(_liveSnapshot.models)) return;
    const key = username + '|' + site;
    const i = _liveSnapshot.models.findIndex(m =>
      m.key === key || (m.username === username && m.site === site));
    if (i < 0) return;
    if (fn(_liveSnapshot.models[i]) === false) _liveSnapshot.models.splice(i, 1);
    renderLiveModels();
  } catch (_) {}
}
function _liveReconcile(ms) { try { setTimeout(liveRefresh, ms || 1200); } catch (_) {} }

async function liveAdd() {
  const username = document.getElementById('live-new-username').value.trim();
  const site = document.getElementById('live-new-site').value;
  if (!username || !site) { toast('Pick a site + enter username', 'error'); return; }
  const btn = document.getElementById('live-add-btn');
  const orig = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span> Resolving…';
  const res = await apiPostOk('/api/live/add', {username, site});
  if (res.ok) {
    try { toast(`Tracking ${username} [${site}]`, 'success'); } catch(_){}
    try { document.getElementById('live-new-username').value = ''; } catch(_){}
    // Optimistic: show the new model card immediately, reconcile shortly after.
    try {
      if (_liveSnapshot && Array.isArray(_liveSnapshot.models)) {
        const key = username + '|' + site;
        if (!_liveSnapshot.models.some(m => m.key === key)) {
          _liveSnapshot.models.unshift({
            key, username, site, site_slug: (res.site_slug || site),
            status: 'NOTRUNNING', status_label: 'starting…', status_color: 'text-3',
            running: true, recording: false, size_bytes: 0, tags: []
          });
          if (_liveSnapshot.summary)
            _liveSnapshot.summary.total = (_liveSnapshot.summary.total || 0) + 1;
          renderLiveModels();
        }
      }
    } catch(_){}
    _liveReconcile(900);
  } else {
    try { toast('Could not add: ' + res.error, 'error'); } catch(_){}
  }
  try { btn.disabled = false; btn.innerHTML = orig; } catch(_){}
}
async function liveRemove(username, site) {
  if (!await confirmDialog(
        `Stop tracking <b>${escapeHtml(username)}</b> on <b>${escapeHtml(site)}</b>? Existing recorded files stay on disk.`,
        {title: 'Remove live model', tone: 'warn',
         confirmLabel: 'Remove', cancelLabel: 'Keep'})) return;
  const res = await apiPostOk('/api/live/remove', {username, site});
  if (res.ok) {
    try { toast(`Removed ${username}`); } catch(_){}
    _liveLocalPatch(username, site, () => false);
    _liveReconcile();
  } else {
    try { toast('Error: ' + res.error, 'error'); } catch(_){}
  }
}
async function liveStart(username, site) {
  const res = await apiPostOk('/api/live/start', {username, site});
  if (res.ok) {
    try { toast(`Started ${username}`, 'success'); } catch(_){}
    _liveLocalPatch(username, site, m => { m.running = true; });
    _liveReconcile();
  } else {
    try { toast('Error: ' + res.error, 'error'); } catch(_){}
  }
}
async function liveStop(username, site) {
  const res = await apiPostOk('/api/live/stop', {username, site});
  if (res.ok) {
    try { toast(`Stopped ${username}`); } catch(_){}
    _liveLocalPatch(username, site, m => { m.running = false; m.recording = false; });
    _liveReconcile();
  } else {
    try { toast('Error: ' + res.error, 'error'); } catch(_){}
  }
}
async function livePause(username, site) {
  // Soft-stop: keep the model in the tracking list but stop polling.
  // Resume via the Start button. Backend just calls stop() without
  // removing, same endpoint, different UX framing.
  const res = await apiPostOk('/api/live/pause', {username, site});
  if (res.ok) {
    try { toast(`Paused ${username}`); } catch(_){}
    _liveLocalPatch(username, site, m => { m.running = false; m.recording = false; });
    _liveReconcile();
  } else {
    try { toast('Error: ' + res.error, 'error'); } catch(_){}
  }
}
async function liveOpenFolder(username, site) {
  // Backend resolves the real recordings folder (on whatever drive
  // live_output_dir points at, e.g. E:\F\Recordings) and opens it.
  try {
    const res = await apiPostOk('/api/live/open', {username, site});
    if (res.ok) toast(`Opened folder for ${username}`);
    else toast('Could not open: ' + (res.error || 'no recordings yet?'), 'error');
  } catch(e) { toast('Could not open folder', 'error'); }
}

// ── Live repair: 3-tier ffmpeg pipeline (check → remux → re-encode → delete)
let _repairPollTimer = null;

function _repairCountsHtml(c) {
  const parts = [];
  if (c.ok)        parts.push(`<span class="repair-chip ok">${c.ok} ok</span>`);
  if (c.remuxed)   parts.push(`<span class="repair-chip remuxed">${c.remuxed} remuxed</span>`);
  if (c.reencoded) parts.push(`<span class="repair-chip reencoded">${c.reencoded} re-encoded</span>`);
  if (c.deleted)   parts.push(`<span class="repair-chip deleted">${c.deleted} deleted</span>`);
  if (c.failed)    parts.push(`<span class="repair-chip failed">${c.failed} still broken</span>`);
  return parts.join('');
}

function _repairSummaryText(s) {
  const c = s.counts || {};
  const parts = [];
  if (c.ok)        parts.push(`${c.ok} already ok`);
  if (c.remuxed)   parts.push(`<b style="color:var(--good)">${c.remuxed} remuxed</b>`);
  if (c.reencoded) parts.push(`<b style="color:var(--accent)">${c.reencoded} re-encoded</b>`);
  if (c.deleted)   parts.push(`<b style="color:var(--bad)">${c.deleted} deleted</b>`);
  if (c.failed)    parts.push(`<b style="color:var(--warn)">${c.failed} still broken</b>`);
  if (!parts.length) parts.push('no files found to repair');
  return `Scanned <b>${s.total || 0}</b> files, ` + parts.join(', ');
}

function _fmtElapsed(startIso, endIso) {
  if (!startIso) return '';
  const start = new Date(startIso).getTime();
  const end = endIso ? new Date(endIso).getTime() : Date.now();
  const sec = Math.max(0, Math.floor((end - start) / 1000));
  if (sec < 60) return sec + 's';
  const m = Math.floor(sec / 60), s = sec % 60;
  return m + 'm ' + (s < 10 ? '0' : '') + s + 's';
}

async function _pollRepair() {
  try {
    const s = await api('/api/live/repair/status');
    const banner = document.getElementById('live-repair-banner');
    // Stage: idle → nothing to show (but keep last-finished snapshot briefly)
    if (!s.active && s.stage !== 'finished' && s.stage !== 'error') {
      banner.hidden = true;
      if (_repairPollTimer) { clearInterval(_repairPollTimer); _repairPollTimer = null; }
      return;
    }
    banner.hidden = false;
    banner.classList.remove('done', 'error');
    const title = document.getElementById('repair-banner-title');
    const pct = document.getElementById('repair-banner-pct');
    const elapsed = document.getElementById('repair-banner-elapsed');
    const fill = document.getElementById('repair-bar-fill');
    const cur = document.getElementById('repair-current');
    const counts = document.getElementById('repair-counts');

    const scopeLabel = s.scope === 'all' ? 'Repairing all recordings'
                     : s.scope.startsWith('model:') ? 'Repairing ' + s.scope.slice(6).split('|')[0]
                     : 'Repair';
    const stageLabel = {
      starting: 'starting…', listing: 'scanning folder…',
      start: 'processing', done: 'processing',
      finished: 'done', error: 'error',
    }[s.stage] || s.stage;

    title.textContent = `${scopeLabel}, ${stageLabel}`;
    const p = s.total > 0 ? Math.min(100, Math.round(100 * s.current / s.total)) : 0;
    pct.textContent = s.total ? `${s.current}/${s.total} (${p}%)` : '';
    elapsed.textContent = _fmtElapsed(s.started_at, s.finished_at);
    fill.style.width = p + '%';
    cur.textContent = s.current_file || (s.stage === 'listing' ? 'listing files…' : '');
    counts.innerHTML = _repairCountsHtml(s.counts || {});

    if (s.stage === 'finished') {
      banner.classList.add('done');
      fill.style.width = '100%';
      // Show a summary toast once
      if (_repairPollTimer) { clearInterval(_repairPollTimer); _repairPollTimer = null; }
      toast('Repair complete', 'success');
      // Auto-hide the banner after 15s (leave it visible so user can read counts)
      setTimeout(() => { if (!_repairPollTimer) banner.hidden = true; }, 15000);
    } else if (s.stage === 'error') {
      banner.classList.add('error');
      if (_repairPollTimer) { clearInterval(_repairPollTimer); _repairPollTimer = null; }
      toast('Repair failed, see log', 'error');
    }
  } catch (e) {
    console.error('repair poll', e);
  }
}
function _startRepairPolling() {
  if (_repairPollTimer) clearInterval(_repairPollTimer);
  _pollRepair();   // immediate first call
  _repairPollTimer = setInterval(_pollRepair, 700);
}

async function liveRepair(username, site) {
  const ok = await confirmDialog(
    `Check every recording for <b>${escapeHtml(username)}</b> on <b>${escapeHtml(site)}</b>?<br><br>` +
    `<b>Tier 1</b> (ffprobe): validate playability.<br>` +
    `<b>Tier 2</b> (ffmpeg remux): fix missing moov atoms, no quality loss.<br>` +
    `<b>Tier 3</b> (ffmpeg re-encode): last-resort full re-encode.<br>` +
    `<br>Progress appears at the top of the Live tab. ` +
    `Files the recorder is currently writing to are skipped.`,
    {title: 'Repair recordings', tone: 'info',
     confirmLabel: 'Repair', cancelLabel: 'Cancel'});
  if (!ok) return;
  try {
    const r = await api('/api/live/repair', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({username, site, delete_if_unfixable: false})});
    if (r.error) { toast('Error: ' + r.error, 'error'); return; }
    _startRepairPolling();
  } catch(e) { toast('Error: '+e.message, 'error'); }
}

async function liveRepairAll() {
  const deleteUnfixable = await confirmDialog(
    `Sweep every model's recording folder and repair every video.<br><br>` +
    `<b>Delete unfixable files?</b><br>` +
    `<b>YES</b>, files that even a full re-encode can't save are deleted (truncated header stubs etc).<br>` +
    `<b>NO</b>, broken files stay on disk, flagged in the counts only.<br><br>` +
    `Files currently being recorded are skipped either way.`,
    {title: 'Repair all recordings', tone: 'warn',
     confirmLabel: 'YES, delete unfixable', cancelLabel: 'Keep broken files'});
  // User chose: confirmLabel → true (delete); cancelLabel → false (keep);
  // backdrop/escape → false (treated as "keep", not a cancel of the whole
  // operation, adjust below if you'd rather treat escape as cancel).
  try {
    const r = await api('/api/live/repair_all', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({delete_if_unfixable: !!deleteUnfixable})});
    if (r.error) { toast('Error: ' + r.error, 'error'); return; }
    _startRepairPolling();
  } catch(e) { toast('Error: '+e.message, 'error'); }
}

// Start polling on page load if a job is already running (e.g. after refresh)
async function _checkExistingRepair() {
  try {
    const s = await api('/api/live/repair/status');
    if (s.active || s.stage === 'finished' || s.stage === 'error') {
      _startRepairPolling();
    }
  } catch(e) { /* no live backend */ }
}
async function openLocalPath(path) {
  // Generic "open this file/folder on disk" helper used across the UI.
  try {
    await api('/api/open-folder', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({path})});
  } catch(e) { toast(e.message || 'Could not open', 'error'); }
}
async function liveToggleAll(on) {
  if (!await confirmDialog(
        on ? 'Start polling every tracked model. Recording will begin automatically when any of them go live.'
           : 'Stop polling all models. Running recordings will be terminated.',
        {title: on ? 'Start all live' : 'Stop all live',
         tone: on ? 'info' : 'danger',
         confirmLabel: on ? 'Start all' : 'Stop all'})) return;
  try {
    const r = await api('/api/live/toggle_all', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({running: on})});
    toast(`${on ? 'Started' : 'Stopped'} ${r.count} models`
      + (r.skipped_disabled_sites ? ` (${r.skipped_disabled_sites} skipped, site off)` : ''), 'success');
    setTimeout(liveRefresh, 500);
  } catch(e) { toast('Error: '+e.message, 'error'); }
}

// ── Per-site recording switch ────────────────────────────────────────────
// Click a dot in the per-site RAG strip to stop/resume recording for that
// whole site. Takes effect immediately, turning a site off kills its
// in-flight ffmpeg captures; no restart of Harvestr involved.
async function liveToggleSite(site, on) {
  if (!on && !await confirmDialog(
        `Stop recording ${site} entirely. Any capture in progress on ${site} `
        + `ends now, and its models stay tracked but idle until you switch it `
        + `back on.`,
        {title: `Turn off ${site}`, tone: 'danger', confirmLabel: 'Turn off'})) return;
  try {
    const r = await api('/api/live/toggle_site', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({site, enabled: on})});
    const stopped = r.stopped_recording
      ? `, ${r.stopped_recording} recording${r.stopped_recording === 1 ? '' : 's'} stopped` : '';
    toast(`${site} ${on ? 'ON' : 'OFF'}, ${r.models} model${r.models === 1 ? '' : 's'}${stopped}`,
          on ? 'success' : 'info');
    setTimeout(liveRefresh, 400);
  } catch(e) { toast('Error: '+e.message, 'error'); }
}

// Delegated: the strip's innerHTML is rebuilt on every stats poll, so binding
// per-dot listeners would be lost (and leak) on each refresh.
document.addEventListener('DOMContentLoaded', () => {
  const strip = document.getElementById('mon-site-dots');
  if (!strip) return;
  const fire = (ev) => {
    const dot = ev.target.closest('.site-dot.tog');
    if (!dot || dot.classList.contains('busy')) return;
    ev.preventDefault();
    // Mark busy so the next poll's re-render can't double-fire the request.
    dot.classList.add('busy');
    liveToggleSite(dot.dataset.site, dot.dataset.on !== '1');
  };
  strip.addEventListener('click', fire);
  strip.addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter' || ev.key === ' ') fire(ev);
  });
});

// ── Disk / Storage ───────────────────────────────────────────────────────
let _diskSnapshot = null;
let _diskSort = 'size';

async function loadDisk(force = false) {
  try {
    _diskSnapshot = await api('/api/disk' + (force ? '?force=1' : ''));
    renderDisk();
  } catch(e) { console.error('loadDisk', e); }
}

function diskSetSort(mode) {
  _diskSort = mode;
  document.querySelectorAll('[data-disk-sort]').forEach(el => {
    el.classList.toggle('active', el.dataset.diskSort === mode);
  });
  renderDisk();
}

function renderDisk() {
  if (!_diskSnapshot) return;
  const d = _diskSnapshot;
  const drv = d.drive || {};
  const total = drv.total_bytes || 1;
  const archivePct = 100 * (drv.archive_bytes || 0) / total;
  const otherPct = 100 * ((drv.used_bytes || 0) - (drv.archive_bytes || 0)) / total;
  const freePct = 100 * (drv.free_bytes || 0) / total;

  document.getElementById('disk-seg-archive').style.width = archivePct + '%';
  document.getElementById('disk-seg-other').style.width = Math.max(0, otherPct) + '%';
  document.getElementById('disk-seg-free').style.width = freePct + '%';

  document.getElementById('disk-lbl-archive').textContent = bytesHuman(drv.archive_bytes || 0);
  document.getElementById('disk-lbl-other').textContent = bytesHuman(Math.max(0, (drv.used_bytes||0) - (drv.archive_bytes||0)));
  document.getElementById('disk-lbl-free').textContent = bytesHuman(drv.free_bytes || 0);

  // Free-space warning
  const warn = document.getElementById('disk-lbl-warn');
  const freeGB = (drv.free_bytes || 0) / (1024**3);
  warn.className = '';
  if (freeGB < 2) {
    warn.textContent = `⚠ only ${freeGB.toFixed(1)} GB free`;
    warn.classList.add('bad');
  } else if (freeGB < 10) {
    warn.textContent = `low space: ${freeGB.toFixed(1)} GB free`;
    warn.classList.add('warn');
  } else {
    warn.textContent = '';
  }

  // Summary top-right
  document.getElementById('disk-summary').textContent =
    `${d.performers.length} performers, ${bytesHuman(drv.archive_bytes || 0)} archived`;

  // Per-performer bars
  const perfs = [...d.performers];
  const sorts = {
    size:   (a,b) => b.bytes - a.bytes,
    count:  (a,b) => b.files - a.files,
    name:   (a,b) => a.name.localeCompare(b.name),
    newest: (a,b) => (b.newest || '').localeCompare(a.newest || ''),
  };
  perfs.sort(sorts[_diskSort] || sorts.size);
  const maxBytes = perfs.length ? perfs[0].bytes || 1 : 1;

  const root = document.getElementById('disk-performers');
  root.innerHTML = perfs.map(p => {
    const pct = Math.min(100, 100 * p.bytes / maxBytes);
    return `<div class="disk-perf-row">
      <span class="pname" title="${escapeHtml(p.name)}">${escapeHtml(p.name)}</span>
      <div class="pmeter"><div class="pmeter-fill" style="width:${pct}%"></div></div>
      <span class="psize">${bytesHuman(p.bytes)}</span>
      <span class="pcount">${p.files} files</span>
      <button class="xs danger" onclick="diskWipe('${escapeHtml(p.name).replace(/'/g,'&#39;')}')"
              data-tip="Delete all videos for this performer" aria-label="Delete ${escapeHtml(p.name)}"><svg class="ic" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/></svg></button>
    </div>`;
  }).join('') || `<div class="empty-state">No downloads yet.</div>`;
}

async function diskWipe(performer) {
  if (!await confirmDialog(
        `Permanently delete every video for <b>${escapeHtml(performer)}</b>?<br><br>` +
        `This also removes matching entries from <code>history.json</code>, ` +
        `so the next run will re-download from scratch. This cannot be undone.`,
        {title: 'Wipe performer', tone: 'danger',
         confirmLabel: 'Delete all', cancelLabel: 'Cancel'})) return;
  try {
    const r = await api('/api/disk/wipe', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({performer, confirm: true})});
    toast(`Removed ${r.removed} files, freed ${bytesHuman(r.bytes_freed)}`, 'success');
    loadDisk(true);
    loadHistory();
  } catch(e) { toast('Error: '+e.message, 'error'); }
}

async function diskPruneOlder() {
  const raw = await promptDialog(
    'Delete videos older than how many days? (We will show a dry-run preview before anything is deleted.)',
    {title: 'Prune by age', tone: 'warn',
     defaultValue: '90', inputType: 'number', placeholder: 'days',
     confirmLabel: 'Preview'});
  if (raw === null || raw === '') return;
  const days = parseInt(raw, 10);
  if (!days || days < 1) { toast('Enter a positive integer', 'error'); return; }
  try {
    const preview = await api('/api/disk/prune_older', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({days})});
    if (preview.file_count === 0) { toast('Nothing older than ' + days + ' days'); return; }
    if (!await confirmDialog(
          `Found <b>${preview.file_count}</b> files older than ${days} days.<br>` +
          `This would free <b>${bytesHuman(preview.would_free_bytes)}</b>.`,
          {title: 'Confirm prune', tone: 'danger',
           confirmLabel: 'Delete them', cancelLabel: 'Cancel'})) return;
    const r = await api('/api/disk/prune_older', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({days, apply: true})});
    toast(`Removed ${r.removed} files, freed ${bytesHuman(r.bytes_freed)}`, 'success');
    loadDisk(true); loadHistory();
  } catch(e) { toast('Error: '+e.message, 'error'); }
}

async function diskPruneToFree() {
  const raw = await promptDialog(
    'Delete oldest videos until how many GB are free on this drive? (Dry-run first.)',
    {title: 'Free up space', tone: 'warn',
     defaultValue: '25', inputType: 'number', placeholder: 'GB',
     confirmLabel: 'Preview'});
  if (raw === null || raw === '') return;
  const gb = parseFloat(raw);
  if (!gb || gb <= 0) { toast('Enter a positive number', 'error'); return; }
  try {
    const preview = await api('/api/disk/prune_to_free', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({target_free_gb: gb})});
    if (preview.nothing_to_do) {
      toast(`Already have ${preview.already_free_gb.toFixed(1)} GB free, no action needed`);
      return;
    }
    const shortfall = preview.still_needed_bytes > 0
      ? `<br><br><span style="color: var(--warn)">Not enough old content, would still be ${bytesHuman(preview.still_needed_bytes)} short of target.</span>` : '';
    if (!await confirmDialog(
          `Would delete <b>${preview.would_delete}</b> files to free <b>${bytesHuman(preview.would_free_bytes)}</b>.${shortfall}`,
          {title: 'Confirm free-up', tone: 'danger',
           confirmLabel: 'Delete oldest', cancelLabel: 'Cancel'})) return;
    const r = await api('/api/disk/prune_to_free', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({target_free_gb: gb, apply: true})});
    toast(`Removed ${r.removed} files, freed ${bytesHuman(r.bytes_freed)}`, 'success');
    loadDisk(true); loadHistory();
  } catch(e) { toast('Error: '+e.message, 'error'); }
}

// ── Professional confirm / prompt modal ─────────────────────────────────
// Replaces native window.confirm / window.prompt with a themed dialog.
// Returns a Promise that resolves to bool (confirm) or string|null (prompt).
const _dialogIcons = {
  danger: `<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>`,
  warn:   `<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>`,
  info:   `<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>`,
};
let _dialogResolver = null;

function showDialog(opts) {
  // opts: {title, message, tone: 'danger'|'warn'|'info', confirmLabel, cancelLabel,
  //        prompt: bool, defaultValue: str}
  const tone = opts.tone || 'info';
  const head = document.getElementById('dialog-head');
  head.className = 'dialog-head ' + tone;
  document.getElementById('dialog-icon').innerHTML = _dialogIcons[tone] || _dialogIcons.info;
  document.getElementById('dialog-title').textContent = opts.title || 'Confirm';
  document.getElementById('dialog-msg').innerHTML = opts.message || '';

  const inputWrap = document.getElementById('dialog-input-wrap');
  const input = document.getElementById('dialog-input');
  if (opts.prompt) {
    inputWrap.hidden = false;
    input.value = opts.defaultValue || '';
    input.placeholder = opts.placeholder || '';
    input.type = opts.inputType || 'text';
  } else {
    inputWrap.hidden = true;
  }

  const ok = document.getElementById('dialog-ok-btn');
  const cancel = document.getElementById('dialog-cancel-btn');
  ok.textContent = opts.confirmLabel || 'OK';
  cancel.textContent = opts.cancelLabel || 'Cancel';
  cancel.style.display = opts.hideCancel ? 'none' : '';
  ok.className = tone === 'danger' ? 'danger'
                : tone === 'warn' ? 'warn' : 'primary';

  document.getElementById('dialog-modal').classList.add('show');
  setTimeout(() => (opts.prompt ? input : ok).focus(), 60);

  return new Promise((resolve) => { _dialogResolver = resolve; });
}

function dialogConfirm() {
  const inputWrap = document.getElementById('dialog-input-wrap');
  const value = inputWrap.hidden ? true : document.getElementById('dialog-input').value;
  // Snapshot + clear resolver FIRST, so closeDialog doesn't see it as a
  // backdrop-cancel and resolve the promise with `false` instead of our value.
  const resolver = _dialogResolver;
  _dialogResolver = null;
  document.getElementById('dialog-modal').classList.remove('show');
  if (resolver) resolver(value);
}
function dialogCancel() {
  const inputWrap = document.getElementById('dialog-input-wrap');
  const value = inputWrap.hidden ? false : null;
  const resolver = _dialogResolver;
  _dialogResolver = null;
  document.getElementById('dialog-modal').classList.remove('show');
  if (resolver) resolver(value);
}
function closeDialog(e) {
  // Called by backdrop click or Escape key. Ignore clicks that landed on
  // the dialog body itself (only the outer #dialog-modal backdrop counts).
  if (e && e.target && e.target.id !== 'dialog-modal') return;
  document.getElementById('dialog-modal').classList.remove('show');
  if (_dialogResolver) {
    // Backdrop/Escape close counts as cancel
    const inputWrap = document.getElementById('dialog-input-wrap');
    const resolver = _dialogResolver;
    _dialogResolver = null;
    resolver(inputWrap.hidden ? false : null);
  }
}

// Convenience shims
async function confirmDialog(message, {title='Confirm', tone='info', confirmLabel='Confirm', cancelLabel='Cancel', hideCancel=false} = {}) {
  return !!(await showDialog({title, message, tone, confirmLabel, cancelLabel, hideCancel}));
}
async function promptDialog(message, {title='Enter value', defaultValue='', tone='info', inputType='text', placeholder='', confirmLabel='OK'} = {}) {
  return showDialog({title, message, tone, prompt:true, defaultValue, inputType, placeholder, confirmLabel});
}

// ── Bulk add / import modal (shared Archive + Live) ─────────────────────
let _bulkaddMode = 'archive';   // 'archive' | 'live'

function openBulkAdd() {
  _bulkaddMode = 'archive';
  document.getElementById('bulkadd-title').textContent = 'Bulk add performers';
  document.getElementById('bulkadd-sub').innerHTML =
    'One username per line.<br>' +
    'Or upload a <code>config.json</code> export, we merge <code>performers</code> + enabled sites.';
  document.getElementById('bulkadd-text').placeholder =
    'alice_example\nbob_example\n# lines starting with # are comments';
  document.getElementById('bulkadd-modal').classList.add('show');
  setTimeout(() => document.getElementById('bulkadd-text').focus(), 30);
}

function openLiveBulkAdd() {
  _bulkaddMode = 'live';
  document.getElementById('bulkadd-title').textContent = 'Bulk add live models';
  document.getElementById('bulkadd-sub').innerHTML =
    'One per line: <code>username Site</code>, room IDs auto-resolved.<br>' +
    'Or upload a JSON array like <code>[{"username":"alice","site":"Chaturbate"}]</code>.';
  document.getElementById('bulkadd-text').placeholder =
    'alice Chaturbate\nbob StripChat\n# username site (one per line)';
  document.getElementById('bulkadd-modal').classList.add('show');
  setTimeout(() => document.getElementById('bulkadd-text').focus(), 30);
}

function closeBulkAdd(e) {
  if (e && e.target && e.target.id !== 'bulkadd-modal') return;
  document.getElementById('bulkadd-modal').classList.remove('show');
  document.getElementById('bulkadd-text').value = '';
}

function bulkaddLoadFile(e) {
  const f = e.target.files[0];
  if (!f) return;
  const reader = new FileReader();
  reader.onload = (ev) => {
    const text = ev.target.result;
    try {
      const parsed = JSON.parse(text);
      // If it's the full config with performers[], pretty-fill
      if (parsed && typeof parsed === 'object') {
        if (_bulkaddMode === 'archive') {
          const perfs = Array.isArray(parsed.performers) ? parsed.performers
                         : Array.isArray(parsed) ? parsed : [];
          document.getElementById('bulkadd-text').value = perfs.join('\n');
          // Stash the full parsed object for submit to use (merge mode)
          window._bulkaddImportedConfig = parsed.performers ? parsed : null;
        } else {
          const entries = Array.isArray(parsed) ? parsed
                         : Array.isArray(parsed.models) ? parsed.models : [];
          // Render as textarea-editable lines
          document.getElementById('bulkadd-text').value =
            entries.map(e => `${e.username||''} ${e.site||''}${e.room_id ? ' '+e.room_id : ''}`).join('\n');
          window._bulkaddImportedEntries = entries;
        }
        toast(`Loaded ${f.name}`, 'success');
      }
    } catch (err) {
      // Not JSON, treat as plaintext
      document.getElementById('bulkadd-text').value = text;
      toast(`Loaded ${f.name} (plaintext)`);
    }
  };
  reader.readAsText(f);
}

async function bulkaddSubmit() {
  const text = document.getElementById('bulkadd-text').value.trim();
  if (!text) { toast('Nothing to add', 'error'); return; }
  try {
    if (_bulkaddMode === 'archive') {
      // If we loaded a full config object, use the /import endpoint for
      // merge semantics. Otherwise just bulk-add the names.
      if (window._bulkaddImportedConfig) {
        const r = await api('/api/config/import', {method:'POST',
          headers:{'Content-Type':'application/json'},
          body: JSON.stringify({config: window._bulkaddImportedConfig})});
        toast(`Imported config: +${r.performers_added} performers, updated ${r.fields_updated.length} fields`, 'success');
        window._bulkaddImportedConfig = null;
      } else {
        const r = await api('/api/config/performer/bulk_add', {method:'POST',
          headers:{'Content-Type':'application/json'},
          body: JSON.stringify({text})});
        toast(`Added ${r.added.length} performers (total ${r.total})`, 'success');
      }
      loadConfig();
    } else {
      // Live: prefer explicit entries if a JSON file was loaded
      const body = (window._bulkaddImportedEntries && window._bulkaddImportedEntries.length)
        ? {entries: window._bulkaddImportedEntries}
        : {text};
      const r = await api('/api/live/bulk_add', {method:'POST',
        headers:{'Content-Type':'application/json'},
        body: JSON.stringify(body)});
      let msg = `Added ${r.added} live models (total ${r.total})`;
      if (r.errors && r.errors.length) msg += `, ${r.errors.length} errors`;
      toast(msg, r.errors && r.errors.length ? 'info' : 'success');
      if (r.errors && r.errors.length) console.warn('bulk-add errors:', r.errors);
      window._bulkaddImportedEntries = null;
      liveRefresh();
    }
    closeBulkAdd();
  } catch (e) { toast('Error: ' + e.message, 'error'); }
}

// ── Command palette (Ctrl+K) ─────────────────────────────────────────────
const _paletteCmds = [
  {label:'Refresh everything',  kbd:'F5',     run:() => refreshAll()},
  {label:'Start all downloads', kbd:'',       run:() => startDownload()},
  {label:'Stop download',       kbd:'',       run:() => stopDownload()},
  {label:'Run dedup',           kbd:'',       run:() => runDedup()},
  {label:'Refresh storage',     kbd:'',       run:() => { switchTab('archive'); loadDisk(true); }},
  {label:'Prune old videos…',   kbd:'',       run:() => { switchTab('archive'); diskPruneOlder(); }},
  {label:'Free up disk space…', kbd:'',       run:() => { switchTab('archive'); diskPruneToFree(); }},
  {label:'Open Archive tab',    kbd:'1',      run:() => switchTab('archive')},
  {label:'Open Live tab',       kbd:'2',      run:() => switchTab('live')},
  {label:'Open Library tab',    kbd:'3',      run:() => switchTab('library')},
  {label:'Rescan local library',kbd:'',       run:() => { switchTab('library'); loadLibrary(null, true); }},
  {label:'Focus add-performer',  kbd:'',      run:() => {switchTab('archive'); document.getElementById('new-perf').focus();}},
  {label:'Bulk add performers…', kbd:'',      run:() => {switchTab('archive'); openBulkAdd();}},
  {label:'Focus add-live-model', kbd:'',      run:() => {switchTab('live'); document.getElementById('live-new-username').focus();}},
  {label:'Bulk add live models…',kbd:'',      run:() => {switchTab('live'); openLiveBulkAdd();}},
  {label:'Import JSON config…',  kbd:'',      run:() => {switchTab('archive'); openBulkAdd();}},
  {label:'Start all live models', kbd:'',     run:() => liveToggleAll(true)},
  {label:'Stop all live models',  kbd:'',     run:() => liveToggleAll(false)},
  {label:'Enable Tor',           kbd:'',      run:() => enableTor()},
  {label:'Toggle light / dark theme', kbd:'', run:() => toggleTheme()},
  {label:'Add from browser (bookmarklet)…', kbd:'', run:() => { switchTab('live'); const el = document.getElementById('bkm-card'); if (el) el.scrollIntoView({behavior:'smooth', block:'center'}); }},
];
let _paletteSelected = 0;

function openPalette() {
  const m = document.getElementById('palette-modal');
  m.classList.add('show');
  const inp = document.getElementById('palette-input');
  inp.value = ''; inp.focus();
  paletteFilter();
}
function closePalette(e) {
  if (e && e.target && e.target.id !== 'palette-modal') return;
  document.getElementById('palette-modal').classList.remove('show');
}
function paletteFilter() {
  const q = document.getElementById('palette-input').value.trim().toLowerCase();
  const matches = _paletteCmds.filter(c =>
    !q || c.label.toLowerCase().includes(q) || (c.kbd && c.kbd.toLowerCase().includes(q)));
  _paletteSelected = 0;
  document.getElementById('palette-list').innerHTML = matches.map((c, i) => `
    <div class="pcmd ${i === 0 ? 'selected' : ''}" data-idx="${i}"
         onclick="paletteRun(${_paletteCmds.indexOf(c)})">
      <span>${escapeHtml(c.label)}</span>
      ${c.kbd ? `<span class="kbd">${escapeHtml(c.kbd)}</span>` : ''}
    </div>`).join('');
  window._paletteMatches = matches;
}
function paletteKey(e) {
  const matches = window._paletteMatches || [];
  if (e.key === 'Escape') { closePalette(); return; }
  if (e.key === 'ArrowDown') {
    e.preventDefault(); _paletteSelected = (_paletteSelected + 1) % matches.length;
  } else if (e.key === 'ArrowUp') {
    e.preventDefault(); _paletteSelected = (_paletteSelected - 1 + matches.length) % matches.length;
  } else if (e.key === 'Enter') {
    e.preventDefault();
    const cmd = matches[_paletteSelected];
    if (cmd) { closePalette(); cmd.run(); }
    return;
  } else return;
  document.querySelectorAll('#palette-list .pcmd').forEach((el, i) => {
    el.classList.toggle('selected', i === _paletteSelected);
  });
}
function paletteRun(idx) {
  const cmd = _paletteCmds[idx];
  if (cmd) { closePalette(); cmd.run(); }
}
document.addEventListener('keydown', (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key === 'k') {
    e.preventDefault(); openPalette();
  } else if (e.key === 'Escape') {
    // Close whichever modal is open (dialog first, it returns a Promise)
    const dlg = document.getElementById('dialog-modal');
    if (dlg && dlg.classList.contains('show')) { dialogCancel(); return; }
    ['palette-modal','bulkadd-modal','preview-modal','upgrade-modal','account-modal','update-modal','schedule-modal'].forEach(id => {
      const m = document.getElementById(id);
      if (m && m.classList.contains('show')) m.classList.remove('show');
    });
  } else if (!e.ctrlKey && !e.metaKey && !e.altKey
             && document.activeElement && document.activeElement.tagName !== 'INPUT'
             && document.activeElement.tagName !== 'TEXTAREA') {
    if (e.key === '1') switchTab('archive');
    else if (e.key === '2') switchTab('live');
    else if (e.key === '3') switchTab('library');
  }
});

// ── Trove account chip ───────────────────────────────────────────────────
// Reads the masked, UI-safe link status from /api/trove/status and reflects it
// in the header chip. Never renders the full account id or recovery phrase.
async function refreshTroveAcct() {
  const el = document.getElementById('trove-acct');
  if (!el) return;
  const tierEl = document.getElementById('trove-acct-tier');
  const idEl = document.getElementById('trove-acct-id');
  let s;
  try {
    const r = await fetch('/api/trove/status', { cache: 'no-store' });
    s = await r.json();
  } catch (_) {
    s = { available: false, connected: false, last_error: 'unreachable' };
  }
  el.classList.remove('is-free', 'is-paid', 'is-error');
  let tier, tip;
  if (!s || s.available === false) {
    tier = 'Offline'; el.classList.add('is-error');
    tip = 'Trove account link unavailable' + (s && s.last_error ? ': ' + s.last_error : '');
  } else if (s.paid) {
    tier = 'Paid'; el.classList.add('is-paid');
    tip = 'Paid account, unlimited recording' + (s.paid_expiry ? '' : '');
  } else if (s.connected) {
    tier = 'Free'; el.classList.add('is-free');
    const rem = (s.free_remaining != null && s.free_limit != null)
      ? s.free_remaining + '/' + s.free_limit + ' sessions left' : 'Free pass';
    tip = rem + ', 1h cap per session';
  } else {
    tier = 'Offline'; el.classList.add('is-error');
    tip = 'Not connected to the Trove account service' + (s.last_error ? ': ' + s.last_error : '');
  }
  if (tierEl) tierEl.textContent = tier;
  if (idEl) idEl.textContent = s && s.account_masked ? s.account_masked : '';
  el.setAttribute('data-tip', tip);
  el.hidden = false;
  _troveStatus = s;
  _troveTrackActivity(s);
  const am = document.getElementById('account-modal');
  if (am && am.classList.contains('show')) renderAccountModal(s);
  renderTroveQuota(s);
  maybeUpgradePrompt(s);
}

// Latest UI-safe status snapshot (from /api/trove/status), shared with the
// account panel so it renders without a second request.
let _troveStatus = null;

// Local, on-device activity log (no server calls, no PII). We only record
// meaningful transitions between polls so the panel shows a real history.
const _TROVE_ACT_KEY = 'trove-activity-v1';
let _amPrev = null;  // previous snapshot; null until the first poll (seeds silently)
function _troveActivityLoad() {
  try { return JSON.parse(localStorage.getItem(_TROVE_ACT_KEY) || '[]'); }
  catch (_) { return []; }
}
function _troveActivityPush(kind, msg) {
  const log = _troveActivityLoad();
  log.unshift({ t: Date.now(), kind: kind, msg: msg });
  try { localStorage.setItem(_TROVE_ACT_KEY, JSON.stringify(log.slice(0, 40))); } catch (_) {}
}
function _troveTrackActivity(s) {
  if (!s) return;
  const prev = _amPrev;
  _amPrev = s;
  if (prev === null) return;  // first observation seeds the baseline, logs nothing
  const online = s.available !== false && s.connected;
  const wasOnline = prev.available !== false && prev.connected;
  if (online && !wasOnline) _troveActivityPush('good', 'Connected to the account service');
  else if (!online && wasOnline) _troveActivityPush('bad', 'Lost the account connection');
  if (!!s.paid && !prev.paid) _troveActivityPush('good', 'Account upgraded to Paid');
  else if (!s.paid && !!prev.paid) _troveActivityPush('warn', 'Reverted to the Free tier');
  if (!!s.recording_session_active && !prev.recording_session_active) _troveActivityPush('good', 'Recording session started');
  else if (!s.recording_session_active && !!prev.recording_session_active) _troveActivityPush('', 'Recording session ended');
  if (s.last_stop_at && s.last_stop_at > (prev.last_stop_at || 0)) _troveActivityPush('warn', 'Session reached the 1 hour cap');
  if (s.last_denied_at && s.last_denied_at > (prev.last_denied_at || 0)) _troveActivityPush('bad', 'Free pass limit reached');
}

// Relative "x ago" for a unix-seconds timestamp.
function _fmtAgo(epochSecs) {
  if (!epochSecs) return null;
  const secs = Math.floor(Date.now() / 1000 - epochSecs);
  if (secs < 0) return 'just now';
  if (secs < 45) return 'just now';
  if (secs < 90) return 'a minute ago';
  const m = Math.round(secs / 60);
  if (m < 60) return m + ' min ago';
  const h = Math.round(m / 60);
  if (h < 24) return h + (h === 1 ? ' hour ago' : ' hours ago');
  const d = Math.round(h / 24);
  if (d < 7) return d + (d === 1 ? ' day ago' : ' days ago');
  try { return new Date(epochSecs * 1000).toLocaleDateString(); } catch (_) { return d + ' days ago'; }
}
function _fmtDate(epochSecs) {
  if (!epochSecs) return null;
  try { return new Date(epochSecs * 1000).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' }); }
  catch (_) { return null; }
}

// Open the local "My account" panel. Called from the header chip (which keeps
// its external href for middle-click / new-tab) and from its own Refresh button.
function openAccountModal(event) {
  if (event && event.preventDefault) event.preventDefault();
  const m = document.getElementById('account-modal');
  if (!m) return;
  m.classList.add('show');
  if (_troveStatus) renderAccountModal(_troveStatus);
  refreshTroveAcct();  // pull a fresh snapshot; re-renders the panel while open
  refreshBridge();
}
function closeAccountModal(event) {
  if (event && event.target && event.target.id !== 'account-modal') return;
  const m = document.getElementById('account-modal');
  if (m) m.classList.remove('show');
  if (_bridgeTimer) { clearInterval(_bridgeTimer); _bridgeTimer = null; }
}

// Unlock an encrypted on-device account (at-rest encryption, opt-in). The
// passphrase is sent to the LOCAL recorder only, used in-process, never stored.
async function unlockAccount() {
  const inp = document.getElementById('am-locked-pass');
  const err = document.getElementById('am-locked-err');
  const btn = document.getElementById('am-locked-btn');
  if (err) err.hidden = true;
  const pass = inp ? inp.value : '';
  if (!pass) { if (err) { err.textContent = 'Enter your passphrase'; err.hidden = false; } return; }
  if (btn) btn.disabled = true;
  try {
    const r = await fetch('/api/trove/unlock', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ passphrase: pass })
    });
    const d = await r.json();
    if (d && d.ok) {
      if (inp) inp.value = '';
      toast('Account unlocked', 'success');
      await refreshTroveAcct();  // re-renders the panel (now unlocked)
    } else {
      if (err) { err.textContent = (d && d.locked) ? 'Wrong passphrase' : ('Could not unlock' + (d && d.reason ? ': ' + d.reason : '')); err.hidden = false; }
    }
  } catch (e) {
    if (err) { err.textContent = 'Unlock failed: ' + e.message; err.hidden = false; }
  } finally { if (btn) btn.disabled = false; }
}

// ── Remote-access (bridge) UI ─────────────────────────────────────────────
// Shows whether a hosted dashboard may control this recorder, and lets the
// operator mint a one-time pairing code (shown here, entered in the dashboard).
let _bridgeTimer = null, _bridgePairExp = 0;
async function refreshBridge() {
  const box = document.getElementById('am-bridge');
  if (!box) return;
  let info;
  try { info = await (await fetch('/api/bridge/info', { cache: 'no-store' })).json(); }
  catch (_) { info = { enabled: false }; }
  if (_bridgeTimer) { clearInterval(_bridgeTimer); _bridgeTimer = null; }
  if (!info.enabled) {
    box.innerHTML = '';
    const p = document.createElement('p');
    p.className = 'ab-off';
    p.textContent = 'Off. A hosted dashboard can control this recorder (track models, start and stop, see status) only after you enable it on this machine with TROVE_BRIDGE=1 and pair. Your recordings never leave this device.';
    box.appendChild(p);
    return;
  }
  renderBridgeIdle(box);
}
function renderBridgeIdle(box) {
  box.innerHTML = '';
  const row = document.createElement('div'); row.className = 'ab-row';
  const pair = document.createElement('button'); pair.className = 'primary xs'; pair.textContent = 'Pair a dashboard';
  pair.onclick = pairBridge;
  const unpair = document.createElement('button'); unpair.className = 'ghost xs'; unpair.textContent = 'Unpair all';
  unpair.onclick = unpairBridge;
  row.appendChild(pair); row.appendChild(unpair);
  box.appendChild(row);
  const note = document.createElement('p'); note.className = 'ab-note';
  note.textContent = 'Control and status only, over a local connection. The dashboard needs a one-time code from this screen; media is never sent.';
  box.appendChild(note);
}
async function pairBridge() {
  const box = document.getElementById('am-bridge');
  try {
    const r = await fetch('/api/bridge/pair/begin', { method: 'POST' });
    const d = await r.json();
    if (!d.code) { toast('Could not start pairing', 'error'); return; }
    _bridgePairExp = Date.now() + (d.expires_in || 300) * 1000;
    box.innerHTML = '';
    const code = document.createElement('div'); code.className = 'ab-code'; code.id = 'ab-code'; code.textContent = d.code;
    const exp = document.createElement('p'); exp.className = 'ab-exp'; exp.id = 'ab-exp';
    const note = document.createElement('p'); note.className = 'ab-note';
    note.textContent = 'Enter this code in your dashboard to pair it with this recorder. It expires shortly and works once.';
    const row = document.createElement('div'); row.className = 'ab-row'; row.style.marginTop = '10px';
    const done = document.createElement('button'); done.className = 'ghost xs'; done.textContent = 'Done'; done.onclick = () => refreshBridge();
    row.appendChild(done);
    box.appendChild(code); box.appendChild(exp); box.appendChild(note); box.appendChild(row);
    const tick = () => {
      const left = Math.max(0, Math.round((_bridgePairExp - Date.now()) / 1000));
      const mm = Math.floor(left / 60), ss = String(left % 60).padStart(2, '0');
      exp.textContent = left > 0 ? ('Expires in ' + mm + ':' + ss) : 'Expired';
      if (left <= 0 && _bridgeTimer) { clearInterval(_bridgeTimer); _bridgeTimer = null; refreshBridge(); }
    };
    tick();
    if (_bridgeTimer) clearInterval(_bridgeTimer);
    _bridgeTimer = setInterval(tick, 1000);
  } catch (e) { toast('Pairing failed: ' + e.message, 'error'); }
}
async function unpairBridge() {
  try {
    await fetch('/api/bridge/unpair', { method: 'POST' });
    toast('All dashboards unpaired', 'info');
    refreshBridge();
  } catch (e) { toast('Could not unpair: ' + e.message, 'error'); }
}

// ── Recording schedules + per-model quality UI ────────────────────────────
const _SCH_DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
function openSchedules() {
  const m = document.getElementById('schedule-modal'); if (!m) return;
  buildSchDayChips();
  m.classList.add('show');
  loadSchedules();
}
function closeSchedules(event) {
  if (event && event.target && event.target.id !== 'schedule-modal') return;
  const m = document.getElementById('schedule-modal'); if (m) m.classList.remove('show');
}
function buildSchDayChips() {
  const box = document.getElementById('sch-days'); if (!box || box.childElementCount) return;
  _SCH_DAYS.forEach((d, i) => {
    const c = document.createElement('span'); c.className = 'sch-day'; c.dataset.day = i; c.textContent = d;
    c.onclick = () => c.classList.toggle('on'); box.appendChild(c);
  });
}
function _schGetDays() { return Array.from(document.querySelectorAll('#sch-days .sch-day.on')).map(c => parseInt(c.dataset.day, 10)); }
function _schSetDays(days) { const set = new Set(days || []); document.querySelectorAll('#sch-days .sch-day').forEach(c => c.classList.toggle('on', set.has(parseInt(c.dataset.day, 10)))); }
async function loadSchedules() {
  let data; try { data = await (await fetch('/api/live/prefs', { cache: 'no-store' })).json(); } catch (_) { data = { models: {}, enforce: false }; }
  const cb = document.getElementById('sch-enforce-cb'); if (cb) cb.checked = !!data.enforce;
  const note = document.getElementById('sch-enforce-note');
  if (note) note.textContent = data.enforce
    ? 'On. Trove starts and stops scheduled models automatically, and never starts recording while the drive is unavailable.'
    : 'Off. Schedules are saved but not acted on. Turn on to have Trove honor them.';
  renderSchList(data.models || {});
}
function renderSchList(models) {
  const box = document.getElementById('sch-list'); if (!box) return;
  box.innerHTML = '';
  const keys = Object.keys(models).filter(k => models[k] && models[k].schedule);
  if (!keys.length) { const e = document.createElement('div'); e.className = 'sch-empty'; e.textContent = 'No schedules yet.'; box.appendChild(e); return; }
  keys.forEach(k => {
    const idx = k.lastIndexOf('|'); const u = k.slice(0, idx), s = k.slice(idx + 1);
    const m = models[k]; const sc = m.schedule || {}; const q = m.quality || '';
    const row = document.createElement('div'); row.className = 'sch-item';
    const kk = document.createElement('span'); kk.className = 'k'; kk.textContent = u;
    const site = document.createElement('span'); site.className = 'w'; site.textContent = s;
    const win = document.createElement('span'); win.className = 'w';
    const dd = (sc.days && sc.days.length) ? sc.days.map(d => _SCH_DAYS[d]).join(' ') : 'every day';
    win.textContent = sc.enabled ? ((sc.start || '--') + ' to ' + (sc.end || '--') + ', ' + dd + (q ? (', ' + q) : '')) : 'disabled';
    const sp = document.createElement('span'); sp.className = 'sp';
    const edit = document.createElement('button'); edit.className = 'ghost xs'; edit.textContent = 'Edit'; edit.onclick = () => editSchedule(u, s, m);
    const del = document.createElement('button'); del.className = 'ghost xs'; del.textContent = 'Remove'; del.onclick = () => removeSchedule(u, s);
    row.appendChild(kk); row.appendChild(site); row.appendChild(win); row.appendChild(sp); row.appendChild(edit); row.appendChild(del);
    box.appendChild(row);
  });
}
function editSchedule(u, s, m) {
  document.getElementById('sch-user').value = u;
  document.getElementById('sch-site').value = s;
  const sc = (m && m.schedule) || {};
  document.getElementById('sch-enabled').checked = !!sc.enabled;
  _schSetDays(sc.days || []);
  if (sc.start) document.getElementById('sch-start').value = sc.start;
  if (sc.end) document.getElementById('sch-end').value = sc.end;
  document.getElementById('sch-quality').value = (m && m.quality) || '';
  document.getElementById('sch-user').scrollIntoView({ behavior: 'smooth', block: 'center' });
}
async function saveSchedule() {
  const username = document.getElementById('sch-user').value.trim();
  const site = document.getElementById('sch-site').value.trim();
  if (!username || !site) { toast('Enter a username and site', 'error'); return; }
  const payload = {
    username, site,
    schedule: {
      enabled: document.getElementById('sch-enabled').checked,
      days: _schGetDays(),
      start: document.getElementById('sch-start').value,
      end: document.getElementById('sch-end').value,
    },
    quality: document.getElementById('sch-quality').value,
  };
  try {
    const r = await fetch('/api/live/prefs', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
    if (r.ok) { toast('Schedule saved', 'success'); loadSchedules(); }
    else { const d = await r.json(); toast('Could not save: ' + (d.error || r.status), 'error'); }
  } catch (e) { toast('Save failed: ' + e.message, 'error'); }
}
async function removeSchedule(u, s) {
  try {
    await fetch('/api/live/prefs', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ username: u, site: s, remove: true }) });
    toast('Schedule removed', 'info'); loadSchedules();
  } catch (e) { toast('Could not remove: ' + e.message, 'error'); }
}
async function toggleEnforce() {
  const cb = document.getElementById('sch-enforce-cb');
  try {
    await fetch('/api/live/schedule/enforce', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enforce: cb.checked }) });
    loadSchedules();
  } catch (e) { toast('Could not update: ' + e.message, 'error'); if (cb) cb.checked = !cb.checked; }
}
function renderAccountModal(s) {
  s = s || { available: false, connected: false };
  const locked = !!s.locked;
  const online = s.available !== false && s.connected;
  const card = document.querySelector('#account-modal .acct-card');
  if (card) card.classList.toggle('locked', locked);
  const badge = document.getElementById('am-badge');
  const badgeLbl = document.getElementById('am-badge-label');
  badge.classList.remove('is-paid', 'is-free', 'is-error');
  if (locked) { badge.classList.add('is-error'); badgeLbl.textContent = 'Locked'; }
  else if (!online) { badge.classList.add('is-error'); badgeLbl.textContent = 'Offline'; }
  else if (s.paid) { badge.classList.add('is-paid'); badgeLbl.textContent = 'Paid'; }
  else { badge.classList.add('is-free'); badgeLbl.textContent = 'Free'; }
  document.getElementById('am-id').textContent = s.account_masked || (locked ? 'encrypted on this device' : 'account unavailable');
  if (locked) return;  // the rest of the panel stays hidden until unlocked

  // Free-tier usage meter (hidden for paid / offline).
  const usage = document.getElementById('am-usage');
  const isFree = online && !s.paid;
  if (isFree) {
    const limit = (s.free_limit != null) ? s.free_limit : 5;
    const remaining = (s.free_remaining != null) ? s.free_remaining : limit;
    const used = Math.max(0, limit - remaining);
    const exhausted = remaining <= 0;
    usage.classList.toggle('is-exhausted', exhausted);
    document.getElementById('am-usage-cnt').textContent = used + ' of ' + limit + ' used';
    document.getElementById('am-usage-fill').style.width = (limit > 0 ? (remaining / limit) * 100 : 0) + '%';
    let sub;
    if (s.window_reset_at) {
      const left = _fmtResetIn(s.window_reset_at - Math.floor(Date.now() / 1000));
      sub = exhausted
        ? (left ? 'A slot frees up in ' + left : 'A slot frees up soon')
        : (left ? 'The rolling 24 hour window resets in ' + left : 'Rolling 24 hour window');
    } else { sub = 'Rolling 24 hour window'; }
    document.getElementById('am-usage-sub').textContent = sub;
    usage.hidden = false;
  } else {
    usage.hidden = true;
  }

  // Detail tiles.
  const capTxt = s.paid ? 'No limit' : (s.max_session_seconds
    ? (s.max_session_seconds >= 3600 ? '1 hour' : Math.round(s.max_session_seconds / 60) + ' min') : '1 hour');
  const tiles = [];
  if (s.paid) {
    tiles.push({ k: 'Plan', v: 'Unlimited recording' });
    const through = _fmtDate(s.paid_expiry);
    if (through) tiles.push({ k: 'Paid through', v: through });
  }
  tiles.push({ k: 'Last connected', v: _fmtAgo(s.last_connect_at) || 'not yet' });
  tiles.push({ k: 'Session cap', v: capTxt });
  tiles.push({ k: 'This device', v: s.fingerprint_masked || 'unknown', mono: true });
  tiles.push({ k: 'Enforcement', v: s.enforce ? 'Enforced' : 'Advisory only' });
  if (!online && s.last_error) tiles.push({ k: 'Status', v: String(s.last_error).slice(0, 80) });
  const grid = document.getElementById('am-grid');
  grid.innerHTML = tiles.map(function (t) {
    return '<div class="acct-tile"><div class="k"></div><div class="v' + (t.mono ? ' mono' : '') + '"></div></div>';
  }).join('');
  // Fill with textContent so no field can inject markup.
  Array.prototype.forEach.call(grid.children, function (cell, i) {
    cell.querySelector('.k').textContent = tiles[i].k;
    cell.querySelector('.v').textContent = tiles[i].v;
  });

  // Activity log.
  const log = _troveActivityLoad();
  const ul = document.getElementById('am-activity');
  if (!log.length) {
    ul.innerHTML = '<li class="muted">No activity yet</li>';
  } else {
    ul.innerHTML = '';
    log.forEach(function (e) {
      const li = document.createElement('li');
      if (e.kind) li.className = 'ev-' + e.kind;
      const dot = document.createElement('span'); dot.className = 'dot';
      const txt = document.createElement('span'); txt.className = 'txt'; txt.textContent = e.msg;
      const when = document.createElement('span'); when.className = 'when';
      when.textContent = _fmtAgo(Math.floor(e.t / 1000)) || 'just now';
      li.appendChild(dot); li.appendChild(txt); li.appendChild(when);
      ul.appendChild(li);
    });
  }
}

// Format a seconds-until duration as "Hh Mm" / "Mm" / "under a minute".
function _fmtResetIn(secs) {
  if (secs == null || secs <= 0) return null;
  const m = Math.round(secs / 60);
  if (m < 1) return 'under a minute';
  const h = Math.floor(m / 60), mm = m % 60;
  if (h > 0) return h + 'h ' + mm + 'm';
  return mm + 'm';
}

// Free-tier quota meter in the Live area. Shown only for connected FREE accounts.
function renderTroveQuota(s) {
  const box = document.getElementById('trove-quota');
  if (!box) return;
  const isFree = s && s.available !== false && s.connected && !s.paid;
  if (!isFree) { box.hidden = true; box.classList.remove('is-exhausted'); return; }
  const limit = (s.free_limit != null) ? s.free_limit : 5;
  const remaining = (s.free_remaining != null) ? s.free_remaining : limit;
  const used = Math.max(0, limit - remaining);
  const exhausted = remaining <= 0;
  box.classList.toggle('is-exhausted', exhausted);

  const countEl = document.getElementById('tq-count');
  if (countEl) countEl.textContent = remaining + ' of ' + limit + ' left';
  const fill = document.getElementById('tq-fill');
  if (fill) fill.style.width = (limit > 0 ? (remaining / limit) * 100 : 0) + '%';

  const resetEl = document.getElementById('tq-reset');
  if (resetEl) {
    if (exhausted && s.window_reset_at) {
      const left = _fmtResetIn(s.window_reset_at - Math.floor(Date.now() / 1000));
      resetEl.textContent = left ? 'A slot frees up in ' + left : 'A slot frees up soon';
    } else if (s.window_reset_at) {
      const left = _fmtResetIn(s.window_reset_at - Math.floor(Date.now() / 1000));
      resetEl.textContent = left ? 'Window resets in ' + left : '';
    } else { resetEl.textContent = ''; }
  }
  const capEl = document.getElementById('tq-cap');
  if (capEl) {
    const capMin = s.max_session_seconds ? Math.round(s.max_session_seconds / 60) : 60;
    capEl.textContent = (capMin >= 60 ? '1h' : capMin + 'm') + ' cap per session';
  }
  box.hidden = false;
}

// Graceful, non-blocking upgrade prompt. Fires once when the free quota is
// exhausted, and again on a fresh server denial or 1h-cap stop event.
let _troveLastDeniedAt = 0, _troveLastStopAt = 0, _troveExhaustedShown = false;
function maybeUpgradePrompt(s) {
  if (!s || s.paid || s.available === false || !s.connected) { _troveExhaustedShown = false; return; }
  if (s.last_stop_at && s.last_stop_at > _troveLastStopAt) {
    _troveLastStopAt = s.last_stop_at;
    openUpgrade('cap');
    return;
  }
  if (s.last_denied_at && s.last_denied_at > _troveLastDeniedAt) {
    _troveLastDeniedAt = s.last_denied_at;
    openUpgrade('exhausted');
    return;
  }
  const remaining = (s.free_remaining != null) ? s.free_remaining : 1;
  if (remaining <= 0) {
    if (!_troveExhaustedShown) { _troveExhaustedShown = true; openUpgrade('exhausted'); }
  } else {
    _troveExhaustedShown = false;
  }
}
function openUpgrade(kind) {
  const m = document.getElementById('upgrade-modal');
  if (!m || m.classList.contains('show')) return;
  const title = document.getElementById('upgrade-title');
  const msg = document.getElementById('upgrade-msg');
  if (kind === 'cap') {
    if (title) title.textContent = 'Session reached the 1 hour cap';
    if (msg) msg.textContent = 'Free pass sessions are capped at one hour each. Recording was handed back to you and keeps running where it can. Upgrade for unlimited, uncapped sessions.';
  } else {
    if (title) title.textContent = 'Free pass limit reached';
    if (msg) msg.textContent = 'You have used all your free recording sessions for this 24 hour window. A slot frees up as the window rolls, or you can upgrade for unlimited recording.';
  }
  m.classList.add('show');
}
function closeUpgrade(event) {
  // Backdrop click closes; clicks inside the card stopPropagation, so they
  // never reach here. Button/link onclicks call closeUpgrade() with no event.
  if (event && event.target && event.target.id !== 'upgrade-modal') return;
  const m = document.getElementById('upgrade-modal');
  if (m) m.classList.remove('show');
}

// Software update: surfaces a chip when a newer version is available, and an
// update panel that is honest about what will happen. Automatic but SAFE:
// staging (download+verify) can happen in the background, but applying never
// interrupts an active recording without an explicit confirm.
let _updateState = null;
function _umChipLabel(s) {
  if (s.status === 'downloading') return 'Updating…';
  if (s.status === 'staged' || s.status === 'staged_unverified') return 'Update ready';
  return 'Update to ' + (s.latest || '');
}
async function checkForUpdate() {
  const el = document.getElementById('trove-update');
  if (!el) return;
  try {
    const r = await fetch('/api/trove/update-check', { cache: 'no-store' });
    const s = await r.json();
    _updateState = s;
    const staged = s.status === 'staged' || s.status === 'staged_unverified';
    const show = s && (s.update_available || s.status === 'downloading' || staged);
    if (show) {
      const lbl = document.getElementById('trove-update-label');
      if (lbl) lbl.textContent = _umChipLabel(s);
      el.setAttribute('data-tip', 'Version ' + (s.latest || '?') + ' available (you have ' + (s.current || '?') + ')');
      el.hidden = false;
    } else {
      el.hidden = true;
    }
    const m = document.getElementById('update-modal');
    if (m && m.classList.contains('show')) renderUpdateModal(s);
  } catch (_) { /* best-effort */ }
}

function openUpdateModal() {
  const m = document.getElementById('update-modal');
  if (!m) return;
  m.classList.add('show');
  if (_updateState) renderUpdateModal(_updateState);
  checkForUpdate();
}
function closeUpdateModal(event) {
  if (event && event.target && event.target.id !== 'update-modal') return;
  const m = document.getElementById('update-modal');
  if (m) m.classList.remove('show');
}
function _umBtn(label, cls, onclick) {
  const b = document.createElement('button');
  b.className = cls; b.textContent = label;
  if (onclick) b.onclick = onclick;
  return b;
}
function renderUpdateModal(s) {
  s = s || _updateState || {};
  const title = document.getElementById('um-title');
  const msg = document.getElementById('um-msg');
  const meta = document.getElementById('um-meta');
  const actions = document.getElementById('um-actions');
  if (!meta || !actions) return;
  const rec = s.recording_active || 0;
  const staged = s.status === 'staged' || s.status === 'staged_unverified';
  const modeTxt = { off: 'disabled', notify: 'notify only', auto: 'automatic' }[s.mode] || (s.mode || '');
  let t = 'Software update', m = '';
  if (!s.update_available && s.status !== 'downloading' && !staged) {
    t = 'You are up to date'; m = 'This recorder is running the latest published version.';
  } else if (s.status === 'downloading') {
    t = 'Downloading update'; m = 'Fetching and verifying the new build in the background. Recording keeps running.';
  } else if (s.status === 'staged') {
    t = 'Update ready to apply'; m = 'Version ' + s.latest + ' is downloaded and checksum verified. It applies only on your go, and never interrupts a recording without your confirmation.';
  } else if (s.status === 'staged_unverified') {
    t = 'Update downloaded'; m = 'Version ' + s.latest + ' downloaded, but the service published no checksum to verify it. Apply only if you trust the source.';
  } else if (s.status === 'error') {
    t = 'Update problem'; m = 'Could not complete the update: ' + (s.error || 'unknown') + '.';
  } else {
    t = 'Update available'; m = 'Version ' + s.latest + ' is available. ' + (s.mode === 'auto' ? 'It will download automatically in the background.' : 'Download it now, then apply when you are ready.');
  }
  title.textContent = t; msg.textContent = m;

  meta.innerHTML = '';
  const addRow = (k, v, cls) => {
    const row = document.createElement('div'); row.className = 'um-row';
    const kk = document.createElement('span'); kk.className = 'k'; kk.textContent = k;
    const vv = document.createElement('span'); vv.className = 'v' + (cls ? (' ' + cls) : ''); vv.textContent = v;
    row.appendChild(kk); row.appendChild(vv); meta.appendChild(row);
  };
  addRow('Installed', s.current || '?');
  if (s.latest) addRow('Latest', s.latest, s.update_available ? 'ok' : '');
  addRow('Auto-update', modeTxt);
  if (rec) addRow('Recording now', rec + ' active', 'warn');

  const note = document.getElementById('um-note'); if (note) note.remove();
  if (staged && rec) {
    const p = document.createElement('p'); p.id = 'um-note'; p.className = 'um-note warn';
    p.textContent = 'Applying will stop ' + rec + ' active recording(s) and restart the recorder. You will be asked to confirm first.';
    actions.parentNode.insertBefore(p, actions);
  }

  actions.innerHTML = '';
  if (s.status === 'downloading') {
    const sp = document.createElement('span');
    sp.innerHTML = '<span class="um-spin"></span>Downloading…';
    sp.style.cssText = 'display:flex;align-items:center;color:var(--text-2);font-size:13px;flex:1 1 auto;';
    actions.appendChild(sp);
    actions.appendChild(_umBtn('Close', 'ghost', closeUpdateModal));
  } else if (s.update_available && !staged) {
    actions.appendChild(_umBtn('Maybe later', 'ghost', closeUpdateModal));
    actions.appendChild(_umBtn('Download update', 'primary', () => stageUpdate()));
  } else if (staged) {
    actions.appendChild(_umBtn('Later', 'ghost', closeUpdateModal));
    actions.appendChild(_umBtn(rec ? 'Apply now (restarts recorder)' : 'Apply now', rec ? 'warn' : 'primary', () => applyUpdate(false)));
  } else {
    actions.appendChild(_umBtn('Close', 'primary', closeUpdateModal));
  }
}
async function stageUpdate() {
  try { await fetch('/api/trove/update/stage', { method: 'POST' }); } catch (_) {}
  await checkForUpdate();
  // Poll while the background download runs, then re-render.
  for (let i = 0; i < 180; i++) {
    if (!_updateState || _updateState.status !== 'downloading') break;
    await new Promise(r => setTimeout(r, 1000));
    await checkForUpdate();
  }
}
async function applyUpdate(force) {
  try {
    const r = await fetch('/api/trove/update/apply', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ force: !!force })
    });
    const d = await r.json();
    if (d.ok === false && d.need_confirm) {
      const ok = await confirmDialog(d.message || 'Apply the update now?',
        { title: 'Apply update', tone: 'warn', confirmLabel: 'Apply and restart', cancelLabel: 'Cancel' });
      if (ok) return applyUpdate(true);
      return;
    }
    if (d.ok && d.applied) toast('Applying update, the recorder will restart', 'info');
    else if (d.ok && d.manual) toast('Update staged on this device', 'success');
    else if (d.ok === false) toast('Could not apply: ' + (d.reason || 'error'), 'error');
    await checkForUpdate();
  } catch (e) { toast('Apply failed: ' + e.message, 'error'); }
}

// ── Initial load + polling ───────────────────────────────────────────────
(async () => {
  buildBookmarklet();
  refreshTroveAcct();
  setInterval(refreshTroveAcct, 30000);
  checkForUpdate();
  setInterval(checkForUpdate, 6 * 60 * 60 * 1000);  // every 6h
  // Mark the default sort chips active so the current sort is always visible.
  try {
    document.querySelectorAll('.chip[data-sort]').forEach(el => el.classList.toggle('active', el.dataset.sort === _liveSort));
    document.querySelectorAll('.chip[data-disk-sort]').forEach(el => el.classList.toggle('active', el.dataset.diskSort === _diskSort));
  } catch (_) {}
  await loadSites();
  await loadAuth();
  await loadConfig();
  await loadHistory();
  await refreshStatus();
  await refreshProgress();
  await loadDisk();
  setInterval(refreshStatus, 2000);
  setInterval(refreshProgress, 700);   // fast cadence for progress bar
  setInterval(loadHistory, 15000);
  setInterval(loadAuth, 30000);
  setInterval(loadDisk, 20000);        // disk snapshot every 20s
  // Live polling, only every 3s and only when Live tab visible
  // Fast cheap stats poll (/api/live/summary) every 3s; the heavy full card
  // refresh (/api/live/status) every ~12s as a floor, plus immediately whenever
  // liveSummaryRefresh detects the counts changed. Stops re-rendering 1000+
  // cards every 3s while keeping the header and new recordings prompt.
  let _liveTick = 0;
  setInterval(() => {
    if (_currentPage !== 'live') return;
    _liveTick++;
    if (_liveTick % 4 === 0) liveRefresh();
    else liveSummaryRefresh();
  }, 3000);
  // Always pull ONCE so the "Live" tab badge can update even from Archive tab
  setInterval(async () => {
    if (_currentPage !== 'live') {
      try {
        const d = await api('/api/live/status');
        const rec = (d.summary||{}).recording || 0;
        const badge = document.getElementById('tab-live-badge');
        if (rec > 0) { badge.textContent = rec; badge.hidden = false; }
        else { badge.hidden = true; }
      } catch(e) { /* silent */ }
    }
  }, 8000);

  // Respect URL hash (#live → open Live tab)
  const initial = (location.hash || '').replace('#', '').toLowerCase();
  if (initial === 'live') switchTab('live');
  else if (initial === 'library') switchTab('library');
})();
</script>
</body>
</html>
"""


# ── Background runner ────────────────────────────────────────────────────────
def _tail_log():
    """Continuously read tail of universal.log into _state['log_tail']."""
    last_size = 0
    while True:
        try:
            if LOG_PATH.exists():
                size = LOG_PATH.stat().st_size
                if size < last_size:
                    last_size = 0  # log rotated
                if size > last_size:
                    with open(LOG_PATH, "rb") as f:
                        f.seek(last_size)
                        new_data = f.read()
                        last_size = size
                    for line in new_data.decode("utf-8", errors="replace").splitlines():
                        with _state_lock:
                            _state["log_tail"].append(line)
                            # Try to extract current performer
                            if "Searching for: " in line or "───" in line:
                                # ─── performer ───
                                m = line.strip().replace("─", "").strip()
                                if m and len(m) < 50:
                                    _state["current_performer"] = m
        except Exception:
            pass
        time.sleep(1.5)


_tail_thread = threading.Thread(target=_tail_log, daemon=True)
_tail_thread.start()


def _monitor_subprocess():
    """Monitor the download subprocess and update _state when done."""
    global _runner_thread
    while True:
        with _state_lock:
            proc = _runner_thread
        if proc is not None:
            proc.wait()
            with _state_lock:
                _state["running"] = False
                _state["pid"] = None
                _runner_thread = None
        time.sleep(0.5)


threading.Thread(target=_monitor_subprocess, daemon=True).start()


# ── API routes ───────────────────────────────────────────────────────────────
# ── Branding ──────────────────────────────────────────────────────────────
# Single source of truth for the product name + tagline. Change these two
# strings to rebrand the entire UI (page titles, header, the /add landing page,
# bookmarklet prompts, notifications). No middle dots in the tagline.
BRAND_NAME = "Trove"
BRAND_TAGLINE = "CATCH EVERYTHING"

# This build's version. The packaged build can override it via TROVE_APP_VERSION
# (the same env the license service reads), so the two share one source of truth.
# The update check compares this against the service's published /version.
TROVE_APP_VERSION = os.environ.get("TROVE_APP_VERSION", "").strip() or "0.1.0-beta"


def _brand_ctx():
    return {"brand": BRAND_NAME, "tagline": BRAND_TAGLINE}


def _version_tuple(v):
    """Best-effort numeric version tuple for comparison; non-numeric parts -> 0.
    '0.2.0' > '0.1.0-beta' -> (0,2,0) > (0,1,0). Never raises."""
    import re as _re
    parts = _re.split(r"[.\-+]", str(v or ""))
    out = []
    for p in parts:
        m = _re.match(r"^(\d+)", p)
        out.append(int(m.group(1)) if m else 0)
    return tuple(out) or (0,)


@app.route("/")
def index():
    """Serve the SPA. Cache-Control headers force the browser to revalidate
    on every load, the inline JS is large and changes frequently, and a
    stale cache from an earlier session causes silent rendering failures
    (UI loads but stays blank because the JS expects a different DOM
    shape or API response than what's now served)."""
    resp = make_response(render_template_string(INDEX_HTML, **_brand_ctx()))
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@app.route("/api/trove/status")
def api_trove_status():
    """Masked, UI-safe snapshot of the recorder's link to the Trove account.

    This is what ties the local recorder to an anonymous account: the chip in
    the header reads from here. Never returns the recovery phrase or the full
    account id (see trove_link.mask_account_id)."""
    try:
        import trove_link, time as _t
        link = trove_link.get_link()
        # Lazily establish the authenticated connection on first read, and refresh
        # a stale view so a tier change (e.g. a crypto purchase) surfaces here
        # without a restart. connect() is a cheap signed GET /account/overview and
        # never consumes a metered session. The UI polls ~30s, so a 45s staleness
        # means roughly every other poll re-syncs tier + quota.
        if link.available:
            age = (_t.time() - link.last_connect_at) if link.last_connect_at else None
            if not link.connected or age is None or age > 45:
                link.connect()
        return jsonify(link.status())
    except Exception as exc:  # noqa: BLE001
        return jsonify({"available": False, "connected": False,
                        "last_error": repr(exc)}), 200


@app.route("/api/trove/connect", methods=["POST"])
def api_trove_connect():
    try:
        import trove_link
        return jsonify(trove_link.get_link().connect())
    except Exception as exc:  # noqa: BLE001
        return jsonify({"available": False, "last_error": repr(exc)}), 200


@app.route("/api/trove/unlock", methods=["POST"])
def api_trove_unlock():
    """Unlock an encrypted on-device account with its passphrase (opt-in,
    at-rest encryption). No-op when the account is not encrypted. The passphrase
    is used in-process to decrypt the local key and is never stored or logged."""
    try:
        import trove_link
        passphrase = (request.get_json(silent=True) or {}).get("passphrase") or ""
        if not passphrase:
            return jsonify({"ok": False, "reason": "missing_passphrase"}), 200
        st = trove_link.get_link().unlock(passphrase)
        return jsonify({"ok": bool(st.get("available") and not st.get("locked")), **st})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "reason": repr(exc)}), 200


@app.route("/api/trove/activate", methods=["POST"])
def api_trove_activate():
    try:
        import trove_link
        voucher = (request.get_json(silent=True) or {}).get("voucher")
        return jsonify(trove_link.get_link().activate(voucher=voucher))
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "reason": repr(exc)}), 200


@app.route("/api/trove/session/start", methods=["POST"])
def api_trove_session_start():
    """Open a server-authoritative metered recording session (free-tier gate).

    Returns the full decision (allowed, reason, remaining, session_id, cap). When
    the link's enforce flag is off a server denial is reported but allowed stays
    True so the operator is never blocked; the UI still surfaces the reason."""
    try:
        import trove_link
        return jsonify(trove_link.get_link().authorize_recording())
    except Exception as exc:  # noqa: BLE001
        return jsonify({"allowed": True, "reason": repr(exc), "enforced": False,
                        "session_id": None}), 200


@app.route("/api/trove/session/end", methods=["POST"])
def api_trove_session_end():
    """Close the active metered session (best effort)."""
    try:
        import trove_link
        trove_link.get_link().end_recording()
        return jsonify({"ok": True})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "reason": repr(exc)}), 200


def _update_base_url():
    import trove_link
    return os.environ.get("TROVE_LICENSE_URL", trove_link.DEFAULT_LICENSE_URL)


def _get_update_manager():
    import trove_update
    return trove_update.get_manager(
        current_version=TROVE_APP_VERSION,
        base_url_fn=_update_base_url,
        staging_root=DATA_DIR / "updates",
    )


def _recording_active_count():
    """How many live recordings are in progress right now (0 if unknown-safe)."""
    try:
        if _live is not None:
            return int(_live.live_summary().get("recording", 0) or 0)
    except Exception:  # noqa: BLE001
        pass
    return 0


@app.route("/api/trove/update-check")
def api_trove_update_check():
    """Version check against the license service's /version, via the update
    manager. Behaviour depends on TROVE_AUTOUPDATE (off|notify|auto): notify (the
    default) detects and surfaces; auto also stages (downloads + verifies) in the
    background. Never installs or restarts here. Backward compatible: still
    returns current/latest/update_available/download_url."""
    try:
        mgr = _get_update_manager()
        snap = mgr.check()
        snap["recording_active"] = _recording_active_count()
        return jsonify(snap)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"current": TROVE_APP_VERSION, "latest": None,
                        "update_available": False, "error": repr(exc)}), 200


@app.route("/api/trove/update/stage", methods=["POST"])
def api_trove_update_stage():
    """Explicitly download + verify the available update into the staging dir.
    Used by the "Download" action in notify mode (auto mode stages on its own)."""
    try:
        mgr = _get_update_manager()
        return jsonify(mgr.stage())
    except Exception as exc:  # noqa: BLE001
        return jsonify({"status": "error", "error": repr(exc)}), 200


@app.route("/api/trove/update/apply", methods=["POST"])
def api_trove_update_apply():
    """Apply a staged update. Guarded: refuses to interrupt an active recording
    unless {"force": true} is sent (the UI confirms first). A source checkout
    only records a marker + returns manual instructions; it never self-restarts."""
    try:
        mgr = _get_update_manager()
        force = bool((request.get_json(silent=True) or {}).get("force"))
        result = mgr.apply(recording_active=_recording_active_count(), force=force)
        return jsonify(result)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "reason": repr(exc)}), 200


# Start the self-update background loop (checks /version periodically; in auto
# mode it also stages). No-ops in "off" mode and makes no network call at import
# (the first check waits ~20s on its own daemon thread). Never restarts anything.
try:
    _get_update_manager().start()
except Exception as _exc:  # noqa: BLE001
    logging.getLogger("webui").debug(f"[trove] update manager start skipped: {_exc!r}")


# ===========================================================================
#  Remote-control bridge (hosted dashboard <-> local agent), spec §ARCHITECTURE.
#  Lets a dashboard the USER controls (e.g. app.trove.com, in their own browser)
#  drive THIS local recorder for CONTROL + STATUS ONLY. Media never leaves the
#  device: the bridge can track/untrack a model, start/stop it, and read status,
#  nothing else -- no file paths, no recordings, no secrets.
#
#  Hardened and OFF by default (enable with TROVE_BRIDGE=1). Layers of defence:
#   * explicit opt-in;
#   * a one-time PAIRING CODE shown only in this LOCAL UI, that the dashboard
#     must echo back (proves the user has local access) to get a token;
#   * an Origin allowlist (TROVE_BRIDGE_ORIGINS, default app.trove.com) enforced
#     on every call + CORS preflight;
#   * a Host check (must be 127.0.0.1/localhost) that defeats DNS-rebinding;
#   * a signed, origin-bound, expiring token on every control call;
#   * pairing-code attempt limiting + expiry; "unpair" rotates the secret.
# ===========================================================================
import hmac as _hmac
import hashlib as _hashlib
import secrets as _secrets
import base64 as _b64

_BRIDGE_SECRET = _secrets.token_bytes(32)  # per-process; a restart forces re-pair
_BRIDGE_LOCK = threading.RLock()
_bridge_pairing = {"code": None, "exp": 0.0, "attempts": 0}


def _bridge_enabled():
    return (os.environ.get("TROVE_BRIDGE", "") or "").strip().lower() in ("1", "true", "yes", "on")


def _bridge_allowed_origins():
    raw = os.environ.get("TROVE_BRIDGE_ORIGINS", "https://app.trove.com")
    return {o.strip().rstrip("/") for o in raw.split(",") if o.strip()}


def _bridge_host_ok():
    host = (request.host or "").split(":")[0].lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _bridge_origin_ok(origin):
    return bool(origin) and origin.rstrip("/") in _bridge_allowed_origins()


def _bridge_is_local(origin):
    """Same-origin as this recorder (the local UI). Used for code generation."""
    return (not origin) or origin.rstrip("/") == request.host_url.rstrip("/")


def _bb64u(b):
    return _b64.urlsafe_b64encode(b).decode().rstrip("=")


def _bb64u_dec(s):
    return _b64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _bridge_make_token(origin, ttl=12 * 3600):
    payload = json.dumps({"o": origin.rstrip("/"), "e": int(time.time() + ttl)},
                         separators=(",", ":")).encode()
    with _BRIDGE_LOCK:
        secret = _BRIDGE_SECRET
    sig = _hmac.new(secret, payload, _hashlib.sha256).digest()
    return _bb64u(payload) + "." + _bb64u(sig)


def _bridge_verify_token(token, origin):
    try:
        p_b64, s_b64 = (token or "").split(".", 1)
        payload = _bb64u_dec(p_b64)
        sig = _bb64u_dec(s_b64)
    except Exception:  # noqa: BLE001
        return False
    with _BRIDGE_LOCK:
        secret = _BRIDGE_SECRET
    if not _hmac.compare_digest(sig, _hmac.new(secret, payload, _hashlib.sha256).digest()):
        return False
    try:
        data = json.loads(payload)
    except Exception:  # noqa: BLE001
        return False
    return int(data.get("e", 0)) >= int(time.time()) and data.get("o") == (origin or "").rstrip("/")


def _bridge_guard(require_token=True):
    """Common gate for cross-origin bridge calls. Returns (origin, err_or_None)."""
    if not _bridge_enabled():
        return None, (jsonify({"error": "bridge_disabled"}), 403)
    if not _bridge_host_ok():
        return None, (jsonify({"error": "bad_host"}), 403)
    origin = request.headers.get("Origin", "")
    if not _bridge_origin_ok(origin):
        return None, (jsonify({"error": "origin_not_allowed"}), 403)
    if require_token and not _bridge_verify_token(request.headers.get("X-Trove-Bridge", ""), origin):
        return origin, (jsonify({"error": "unpaired"}), 401)
    return origin, None


@app.after_request
def _bridge_cors_after(resp):
    """Attach CORS headers to bridge responses for allowed origins only (so the
    preflight passes and the dashboard can read responses). Everything else is
    unaffected -- same-origin like before."""
    try:
        if request.path.startswith("/api/bridge/"):
            origin = request.headers.get("Origin", "")
            if _bridge_enabled() and _bridge_origin_ok(origin):
                resp.headers["Access-Control-Allow-Origin"] = origin
                resp.headers["Vary"] = "Origin"
                resp.headers["Access-Control-Allow-Headers"] = "content-type, x-trove-bridge"
                resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
                resp.headers["Access-Control-Max-Age"] = "600"
    except Exception:  # noqa: BLE001
        pass
    return resp


@app.route("/api/bridge/info")
def api_bridge_info():
    """Local UI: whether the bridge is on, its allowed origins, and any pairing
    in progress. Not a control endpoint; safe to read same-origin."""
    now = time.time()
    with _BRIDGE_LOCK:
        active = bool(_bridge_pairing["code"] and _bridge_pairing["exp"] > now)
        exp = _bridge_pairing["exp"] if active else None
    return jsonify({
        "enabled": _bridge_enabled(),
        "origins": sorted(_bridge_allowed_origins()) if _bridge_enabled() else [],
        "pairing_active": active,
        "pairing_expires_at": exp,
    })


@app.route("/api/bridge/pair/begin", methods=["POST"])
def api_bridge_pair_begin():
    """Local UI only: mint a one-time pairing code to show on THIS machine. A
    remote page cannot call this (its Origin would not match ours)."""
    if not _bridge_enabled():
        return jsonify({"error": "bridge_disabled"}), 403
    if not _bridge_is_local(request.headers.get("Origin")):
        return jsonify({"error": "local_only"}), 403
    code = ("".join(_secrets.choice("0123456789") for _ in range(3)) + "-" +
            "".join(_secrets.choice("0123456789") for _ in range(3)))
    with _BRIDGE_LOCK:
        _bridge_pairing.update(code=code, exp=time.time() + 300, attempts=0)
    return jsonify({"code": code, "expires_at": time.time() + 300, "expires_in": 300})


@app.route("/api/bridge/pair", methods=["POST"])
def api_bridge_pair():
    """Dashboard (cross-origin): submit the code shown locally -> signed token."""
    if not _bridge_enabled():
        return jsonify({"error": "bridge_disabled"}), 403
    if not _bridge_host_ok():
        return jsonify({"error": "bad_host"}), 403
    origin = request.headers.get("Origin", "")
    if not _bridge_origin_ok(origin):
        return jsonify({"error": "origin_not_allowed"}), 403
    code = str((request.get_json(silent=True) or {}).get("code", "")).strip()
    with _BRIDGE_LOCK:
        cur = _bridge_pairing
        if not cur["code"] or cur["exp"] < time.time():
            return jsonify({"error": "no_active_pairing"}), 400
        if cur["attempts"] >= 5:
            cur["code"] = None
            return jsonify({"error": "too_many_attempts"}), 429
        if not _hmac.compare_digest(code, cur["code"]):
            cur["attempts"] += 1
            return jsonify({"error": "bad_code"}), 401
        cur.update(code=None, exp=0.0, attempts=0)  # consume
    return jsonify({"ok": True, "token": _bridge_make_token(origin), "expires_in": 12 * 3600})


@app.route("/api/bridge/unpair", methods=["POST"])
def api_bridge_unpair():
    """Local UI only: rotate the bridge secret so every paired dashboard must
    re-pair (a local 'revoke all')."""
    global _BRIDGE_SECRET
    if not _bridge_enabled():
        return jsonify({"error": "bridge_disabled"}), 403
    if not _bridge_is_local(request.headers.get("Origin")):
        return jsonify({"error": "local_only"}), 403
    with _BRIDGE_LOCK:
        _BRIDGE_SECRET = _secrets.token_bytes(32)
        _bridge_pairing.update(code=None, exp=0.0, attempts=0)
    return jsonify({"ok": True})


@app.route("/api/bridge/status")
def api_bridge_status():
    """Paired dashboard: control-safe status. Model usernames/sites/state only --
    never file paths, media, or the recovery phrase."""
    _origin, err = _bridge_guard()
    if err:
        return err
    summary, models, sites = {}, [], []
    try:
        if _live:
            summary = _live.live_summary()
            snap = _live_snapshot_cached()
            for m in (snap.get("models") or []):
                models.append({
                    "username": m.get("username"), "site": m.get("site"),
                    "status": m.get("status"), "running": m.get("running"),
                })
            try:
                sites = [s.get("name") for s in (_live.list_sites() or []) if s.get("name")]
            except Exception:  # noqa: BLE001
                sites = []
    except Exception:  # noqa: BLE001
        pass
    account = None
    try:
        import trove_link
        st = trove_link.get_link().status()
        account = {"tier": st.get("tier"), "paid": st.get("paid"),
                   "account_masked": st.get("account_masked")}
    except Exception:  # noqa: BLE001
        pass
    return jsonify({"ok": True, "agent": {"version": TROVE_APP_VERSION},
                    "summary": summary, "models": models, "sites": sites, "account": account})


def _bridge_model_action(method_name):
    _origin, err = _bridge_guard()
    if err:
        return err
    if not _live:
        return jsonify({"error": "live_unavailable"}), 503
    body = request.get_json(silent=True) or {}
    username, site = str(body.get("username", "")), str(body.get("site", ""))
    try:
        fn = getattr(_live, method_name)
        if method_name == "add_model":
            r = fn(username, site, room_id=body.get("room_id") or None)
        else:
            r = fn(username, site)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "result": r})


@app.route("/api/bridge/model/add", methods=["POST"])
def api_bridge_model_add():
    return _bridge_model_action("add_model")


@app.route("/api/bridge/model/remove", methods=["POST"])
def api_bridge_model_remove():
    return _bridge_model_action("remove_model")


@app.route("/api/bridge/model/start", methods=["POST"])
def api_bridge_model_start():
    return _bridge_model_action("start_model")


@app.route("/api/bridge/model/stop", methods=["POST"])
def api_bridge_model_stop():
    return _bridge_model_action("stop_model")


@app.route("/unlock", methods=["GET", "POST"])
def ui_unlock():
    """Local unlock screen for the optional dashboard auth (TROVE_UI_AUTH=1)."""
    if not _ui_auth_enabled():
        # Not gated: nothing to unlock, send them to the dashboard.
        resp = make_response("", 303)
        resp.headers["Location"] = "/"
        return resp
    if request.method == "GET":
        return make_response(render_template_string(UNLOCK_HTML, error="", **_brand_ctx()))
    import hmac as _hm
    submitted = (request.form.get("passphrase") or "")
    if _hm.compare_digest(submitted, _ui_auth_passphrase()):
        resp = make_response("", 303)
        resp.headers["Location"] = "/"
        resp.set_cookie(UI_AUTH_COOKIE, _ui_token(), httponly=True,
                        samesite="Lax", max_age=7 * 24 * 3600, path="/")
        return resp
    return make_response(
        render_template_string(UNLOCK_HTML, error="Incorrect passphrase, try again.",
                               **_brand_ctx()), 401)


@app.route("/lock", methods=["POST", "GET"])
def ui_lock():
    """Clear the unlock cookie (re-locks the dashboard)."""
    resp = make_response("", 303)
    resp.headers["Location"] = "/unlock" if _ui_auth_enabled() else "/"
    resp.delete_cookie(UI_AUTH_COOKIE, path="/")
    return resp


@app.route("/add")
def add_landing():
    """One-click "add a model" landing page used by the browser bookmarklet.

    The bookmarklet runs on e.g. stripchat.com and can't POST JSON to this
    origin without tripping CORS, so instead it opens THIS page (served by
    Harvestr itself) with ?u=<user>&site=<Site>&room=<id>. The page then does
    the add with a same-origin fetch, no CORS, and the user gets real visual
    confirmation instead of a silent beacon."""
    resp = make_response(render_template_string(ADD_PAGE_HTML, **_brand_ctx()))
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


@app.route("/api/status")
def api_status():
    """Combined activity signal for the header pill.

    _state["running"] only tracks archive jobs started BY this webui
    process. If the user started the downloader directly from the CLI
    (or before we restarted) we wouldn't see it, so we also check the
    shared _progress.json (written by any downloader process) and the
    live manager for recording models. Any of these means "not idle"."""
    with _state_lock:
        ours_running = bool(_state["running"])
        current_performer = _state["current_performer"]
        started_at = _state["started_at"]
        pid = _state["pid"]
        log_tail = list(_state["log_tail"])[-200:]

    # Is ANY downloader subprocess writing to _progress.json?
    archive_running = False
    archive_perf = ""
    archive_progress = {}
    try:
        pp = DOWNLOADS_DIR / "_progress.json"
        if pp.exists():
            data = json.loads(pp.read_text(encoding="utf-8"))
            sess = data.get("session") or {}
            if sess.get("running"):
                archive_running = True
                archive_perf = sess.get("performer", "") or ""
                total = int(sess.get("total_queued", 0))
                done = int(sess.get("ok", 0)) + int(sess.get("fail", 0)) + int(sess.get("skip", 0))
                archive_progress = {
                    "performer": archive_perf,
                    "phase": sess.get("phase", ""),
                    "done": done, "total": total,
                    "ok": int(sess.get("ok", 0)),
                    "fail": int(sess.get("fail", 0)),
                    "skip": int(sess.get("skip", 0)),
                }
    except Exception:
        pass

    # Any Live recorders running / recording right now?
    live_running = 0
    live_recording = 0
    if _live:
        try:
            # The header polls this on every tab (~1/s). It used to build the
            # full 1650-model snapshot inline just to read two counts, and each
            # build could start a 25 MB live-history rewrite (~6 MB/s to C:).
            # The background builder keeps health / write speed fresh instead.
            _ensure_snap_builder()
            summ = _live.live_summary()  # cheap, cached ~1.5 s
            live_running = int(summ.get("running", 0))
            live_recording = int(summ.get("recording", 0))
        except Exception:
            pass

    any_busy = ours_running or archive_running or live_recording > 0

    return jsonify({
        # Backwards-compat: `running` = "this webui launched a job"
        "running": ours_running,
        "pid": pid,
        "started_at": started_at,
        "current_performer": current_performer or archive_perf,
        # New: broader activity signal the header can render
        "any_busy": any_busy,
        "archive_running": archive_running,
        "archive_progress": archive_progress,
        "live_running": live_running,
        "live_recording": live_recording,
        "log_tail": log_tail,
    })


@app.route("/api/config", methods=["GET", "POST"])
def api_config():
    if request.method == "POST":
        new_cfg = request.get_json(force=True)
        # Merge (don't wipe fields we don't know about)
        cur = load_config()
        # ...and merge one level deeper for `live`. A plain update() would swap
        # the whole sub-dict, so a client that posted a `live` block assembled
        # before the per-site toggles last wrote `disabled_sites` would silently
        # re-enable every parked site. Keys the client DID send still win.
        if isinstance(new_cfg, dict) and isinstance(new_cfg.get("live"), dict):
            merged_live = dict(cur.get("live") or {})
            merged_live.update(new_cfg["live"])
            new_cfg = {**new_cfg, "live": merged_live}
        cur.update(new_cfg)
        save_config(cur)
        return jsonify({"ok": True})
    return jsonify(load_config())


@app.route("/api/live/netconfig", methods=["GET", "POST"])
def api_live_netconfig():
    """Per-site residential proxy + Mullvad VPN rotation config.

    GET  -> current config (proxy passwords masked) + defaults + Mullvad status.
    POST -> {site_proxies:{SLUG:url}, vpn:{...}} -> writes both gitignored files
            and hot-reloads the rotator + proxy pool (VPN applies live; proxy
            applies to newly added / restarted bots)."""
    if request.method == "POST":
        body = request.get_json(force=True) or {}
        # --- per-site proxies ---
        cur_proxies = load_site_proxies()
        out_proxies = {}
        try:
            for slug, url in (body.get("site_proxies") or {}).items():
                slug = str(slug).upper().strip()
                url = (url or "").strip()
                if not slug or not url:
                    continue
                out_proxies[slug] = _unmask_proxy(url, cur_proxies.get(slug, ""))
            save_site_proxies(out_proxies)
        except Exception as e:
            return jsonify({"error": f"bad proxies: {e}"}), 400
        # --- vpn rotation ---
        vpn_in = body.get("vpn") or {}
        cur_vpn = load_vpn_config()
        try:
            locs = vpn_in.get("rotate_locations")
            if isinstance(locs, str):
                locs = [x.strip() for x in locs.split(",") if x.strip()]
            if not isinstance(locs, list):
                locs = cur_vpn.get("rotate_locations", [])
            cur_vpn.update({
                "enabled": bool(vpn_in.get("enabled", cur_vpn.get("enabled", True))),
                "rotate_locations": locs,
                "restart_threshold": int(vpn_in.get("restart_threshold", cur_vpn["restart_threshold"])),
                "rotate_threshold": int(vpn_in.get("rotate_threshold", cur_vpn["rotate_threshold"])),
                "ratelimit_window_sec": int(vpn_in.get("ratelimit_window_sec", cur_vpn["ratelimit_window_sec"])),
                "restart_cooldown_sec": int(vpn_in.get("restart_cooldown_sec", cur_vpn["restart_cooldown_sec"])),
                "rotate_cooldown_sec": int(vpn_in.get("rotate_cooldown_sec", cur_vpn["rotate_cooldown_sec"])),
            })
            if "cli_path" in vpn_in:
                cur_vpn["cli_path"] = vpn_in.get("cli_path") or None
            save_vpn_config(cur_vpn)
        except Exception as e:
            return jsonify({"error": f"bad vpn config: {e}"}), 400
        # --- hot-reload both subsystems ---
        applied = {"vpn_reloaded": False, "proxy_reloaded": False}
        try:
            from streamonitor.utils import vpn_rotator as _vpn
            _vpn.reload(); applied["vpn_reloaded"] = True
        except Exception:
            pass
        try:
            from streamonitor.utils import proxy_pool as _pp
            _pp.reload(); applied["proxy_reloaded"] = True
        except Exception:
            pass
        return jsonify({"ok": True, "applied": applied})

    # GET
    masked = {k: _mask_proxy(v) for k, v in load_site_proxies().items()}
    vpn = load_vpn_config()
    configured, vpn_status = False, ""
    try:
        from streamonitor.utils import vpn_rotator as _vpn
        configured = bool(_vpn.configured())
        if configured:
            st = (_vpn.status_text() or "").splitlines()
            vpn_status = st[0] if st else ""
    except Exception:
        pass
    return jsonify({
        "site_proxies": masked,
        "vpn": vpn,
        "defaults": {"site_proxies": {}, "vpn": _VPN_DEFAULTS},
        "site_labels": NET_SITE_LABELS,
        "vpn_configured": configured,
        "vpn_status": vpn_status,
    })


@app.route("/api/live/vpnstatus")
def api_vpn_status():
    """Current Mullvad exit (country / IP / relay) + rotation state for the UI VPN
    panel. Cached ~30s in the rotator (the IP lookup is an external call)."""
    try:
        from streamonitor.utils import vpn_rotator as _vpn
        return jsonify(_vpn.exit_info())
    except Exception as e:
        return jsonify({"configured": False, "error": str(e)})


@app.route("/api/live/vpn/rotation", methods=["POST"])
def api_live_vpn_rotation():
    """Turn VPN auto-rotation on/off from the dashboard.

    Persists to vpn_config.json and applies immediately -- vpn_rotator.reload()
    drops its cached config, so no restart is needed. Turning rotation OFF does
    not disconnect the VPN; it only stops Harvestr rotating the exit on a
    rate-limit storm.
    """
    # Deliberately NO _live guard: this only reads/writes vpn_config.json and
    # reloads the rotator's cached config. Requiring the live manager made the
    # toggle return 503 during the (multi-minute) fleet restore, which is
    # exactly when someone might want to turn rotation off.
    body = request.get_json(silent=True) or {}
    if "enabled" not in body:
        return jsonify({"error": "enabled required (true/false)"}), 400
    want = bool(body.get("enabled"))
    try:
        cfg = load_vpn_config()
        cfg["enabled"] = want
        save_vpn_config(cfg)
        try:
            from streamonitor.utils import vpn_rotator as _vr
            _vr.reload()
        except Exception as e:
            # Saved, but the running rotator kept its cached copy.
            return jsonify({"ok": True, "enabled": want,
                            "applied_live": False, "reason": str(e)})
        return jsonify({"ok": True, "enabled": want, "applied_live": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/live/netconfig/rotate", methods=["POST"])
def api_live_netconfig_rotate():
    """Manually rotate the Mullvad exit now. Also exercises the ride-through
    grace, so active recordings survive the disconnect/reconnect gap (same file).
    Runs in a background thread (the rotate blocks ~10-40s); returns at once."""
    try:
        from streamonitor.utils import vpn_rotator as _vpn
    except Exception as e:
        return jsonify({"error": f"vpn_rotator unavailable: {e}"}), 500
    if not _vpn.configured():
        return jsonify({"error": "VPN rotation not configured (need Mullvad locations + the CLI)"}), 400
    import threading as _th
    import logging as _lg
    _log = _lg.getLogger("webui")
    def _do():
        try:
            loc = _vpn.rotate(reason="manual (UI)", log=lambda m: _log.warning(m))
            _log.warning(f"[vpn] manual rotation complete -> {loc}")
            if loc and _live:
                # exit IP changed -> restart IP-bound (StripChat) captures so they
                # fetch a fresh token now instead of stalling ~60s.
                try:
                    _live.restart_ip_bound_recordings()
                except Exception:
                    pass
        except Exception as e:
            _log.warning(f"[vpn] manual rotation failed: {e}")
    _th.Thread(target=_do, name="vpn-manual-rotate", daemon=True).start()
    return jsonify({"ok": True, "started": True})


@app.route("/api/config/performer/add", methods=["POST"])
def api_add_performer():
    name = (request.get_json(force=True).get("name") or "").strip()
    if not name:
        return jsonify({"error": "empty name"}), 400
    cfg = load_config()
    perfs = cfg.setdefault("performers", [])
    if name not in perfs:
        perfs.append(name)
        save_config(cfg)
    return jsonify({"ok": True, "performers": perfs})


@app.route("/api/config/performer/remove", methods=["POST"])
def api_remove_performer():
    name = (request.get_json(force=True).get("name") or "").strip()
    cfg = load_config()
    perfs = cfg.get("performers", [])
    cfg["performers"] = [p for p in perfs if p != name]
    save_config(cfg)
    return jsonify({"ok": True, "performers": cfg["performers"]})


@app.route("/api/config/performer/bulk_add", methods=["POST"])
def api_bulk_add_performers():
    """Add many performers at once. Accepts:
       - names: ["alice", "bob", ...]     (explicit list)
       - text: "alice\nbob\ncharlie"      (whitespace/comma separated)
    Duplicates (case-insensitive) are silently skipped."""
    body = request.get_json(force=True) or {}
    names: list[str] = []
    if isinstance(body.get("names"), list):
        names = [str(n).strip() for n in body["names"]]
    if body.get("text"):
        for chunk in str(body["text"]).replace(",", "\n").splitlines():
            names.append(chunk.strip())
    # Clean + dedup
    cfg = load_config()
    existing = {p.lower() for p in (cfg.get("performers") or [])}
    added = []
    for n in names:
        if not n or n.startswith("#"):
            continue
        if n.lower() in existing:
            continue
        existing.add(n.lower())
        cfg.setdefault("performers", []).append(n)
        added.append(n)
    if added:
        save_config(cfg)
    return jsonify({"ok": True, "added": added, "total": len(cfg.get("performers", []))})


@app.route("/api/config/import", methods=["POST"])
def api_config_import():
    """Merge a JSON config blob into the current config.json.

    Accepts the same schema as config.json itself, OR a simpler shape:
      {"performers": ["a", "b"], "enabled_sites": [...], "max_videos_per_site": 100}
    Overrides top-level scalars; unions list fields (performers + enabled_sites).
    """
    body = request.get_json(force=True) or {}
    data = body.get("config") or body
    if not isinstance(data, dict):
        return jsonify({"error": "config must be a JSON object"}), 400
    cfg = load_config()
    merged_changes = {"performers_added": 0, "fields_updated": []}

    # Union-merge list fields
    for field in ("performers", "enabled_sites"):
        if field in data and isinstance(data[field], list):
            current = list(cfg.get(field) or [])
            existing = {p.lower() if isinstance(p, str) else p for p in current}
            for n in data[field]:
                if isinstance(n, str):
                    if n.strip() and n.strip().lower() not in existing:
                        existing.add(n.strip().lower())
                        current.append(n.strip())
                        if field == "performers":
                            merged_changes["performers_added"] += 1
            cfg[field] = current

    # Scalar overrides
    for k, v in data.items():
        if k in ("performers", "enabled_sites"):
            continue
        if k in cfg or isinstance(v, (str, int, float, bool)):
            cfg[k] = v
            merged_changes["fields_updated"].append(k)

    save_config(cfg)
    return jsonify({"ok": True, **merged_changes,
                    "total_performers": len(cfg.get("performers", []))})


@app.route("/api/sites")
def api_sites():
    return jsonify({"sites": load_sites()})


@app.route("/api/sites/detailed")
def api_sites_detailed():
    return jsonify({"sites": load_sites_detailed()})


@app.route("/api/auth")
def api_auth():
    return jsonify(cookies_diagnostics())


@app.route("/api/progress")
def api_progress():
    return jsonify(read_progress())


@app.route("/api/progress/cancel", methods=["POST"])
def api_progress_cancel():
    """Cancel a specific active download by its slot id. Kills the
    underlying aria2c / curl / ffmpeg subprocess; the download loop
    catches the failure and treats the video as skip (not fail),
    then continues to the next queued item.

    Note: the download subprocess runs in a DIFFERENT process than
    the webui (python universal_downloader.py), so we can't call
    tracker.cancel_slot() directly. Instead we write the cancel
    request into the shared progress JSON file, and the downloader
    watches for it on each update cycle.
    """
    body = request.get_json(silent=True) or {}
    try:
        slot = int(body.get("slot", -1))
    except Exception:
        return jsonify({"error": "slot must be an integer"}), 400
    if slot < 0:
        return jsonify({"error": "slot required"}), 400

    # Persist cancel request in _progress.json so the downloader sees it
    progress_path = DOWNLOADS_DIR / "_progress.json"
    try:
        data = json.loads(progress_path.read_text(encoding="utf-8")) if progress_path.exists() else {}
    except Exception:
        data = {}
    cancelled = set(data.get("cancelled_slots") or [])
    cancelled.add(slot)
    data["cancelled_slots"] = sorted(cancelled)
    # Atomic write
    tmp = progress_path.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        import os as _os
        _os.replace(tmp, progress_path)
    except Exception as e:
        return jsonify({"error": f"write: {e}"}), 500
    return jsonify({"ok": True, "slot": slot})


@app.route("/api/history")
def api_history():
    return jsonify(load_json(HISTORY_PATH))


@app.route("/api/failed")
def api_failed():
    return jsonify(load_json(FAILED_PATH))


@app.route("/api/open-folder", methods=["POST"])
def api_open_folder():
    """Open a folder (or the parent of a file) in the native file explorer.

    Body: {"path": "<absolute or relative-to-downloads path>"}

    Security: we refuse to open anything outside DOWNLOADS_DIR or SCRIPT_DIR
    so a malicious request can't navigate your whole filesystem."""
    body = request.get_json(silent=True) or {}
    raw = (body.get("path") or "").strip()
    if not raw:
        return jsonify({"error": "path required"}), 400
    try:
        p = Path(raw)
        if not p.is_absolute():
            # Relative → interpret under downloads/
            p = DOWNLOADS_DIR / raw
        p = p.resolve()
    except Exception as e:
        return jsonify({"error": f"bad path: {e}"}), 400

    # Security: stay within our downloads tree (or script dir), plus the live
    # recordings root, which may live on another drive (e.g. E:\F\Recordings)
    # and would otherwise be wrongly blocked.
    roots = [DOWNLOADS_DIR.resolve(), SCRIPT_DIR.resolve()]
    try:
        if _live and getattr(_live, "live_dir", None):
            roots.append(Path(_live.live_dir).resolve())
    except Exception:
        pass
    if not any(str(p).lower().startswith(str(r).lower()) for r in roots):
        return jsonify({"error": "path outside allowed directories"}), 403

    # If the path doesn't exist but a parent does, open the nearest parent
    target = p if p.exists() else (p.parent if p.parent.exists() else None)
    if target is None:
        return jsonify({"error": f"not found: {p}"}), 404

    # If target is a file, open its parent folder (and highlight it on Windows)
    try:
        if sys.platform == "win32":
            if target.is_file():
                subprocess.Popen(["explorer", "/select,", str(target)])
            else:
                subprocess.Popen(["explorer", str(target)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target if target.is_dir() else target.parent)])
        else:
            subprocess.Popen(["xdg-open", str(target if target.is_dir() else target.parent)])
    except Exception as e:
        return jsonify({"error": f"open: {e}"}), 500
    return jsonify({"ok": True, "opened": str(target)})


@app.route("/api/live/open", methods=["POST"])
def api_live_open():
    """Open a live model's recordings folder in the file explorer.

    Recordings live wherever live_output_dir points (e.g. E:\\F\\Recordings),
    which /api/open-folder refuses because it's outside the project dir. This
    resolves the real folder via the live manager and is confined to the live
    recordings root."""
    if not _live:
        return jsonify({"error": "live recording unavailable"}), 503
    body = request.get_json(silent=True) or {}
    username = (body.get("username") or "").strip()
    site = (body.get("site") or "").strip()
    if not username or not site:
        return jsonify({"error": "username + site required"}), 400
    try:
        folder = Path(_live.model_folder(username, site)).resolve()
        root = Path(_live.live_dir).resolve()
    except Exception as e:
        return jsonify({"error": f"resolve: {e}"}), 400
    # Security: confine to the live recordings root.
    if not str(folder).lower().startswith(str(root).lower()):
        return jsonify({"error": "path outside live recordings dir"}), 403
    # Open the model's folder, or the live root if it doesn't exist yet.
    target = folder if folder.exists() else root
    if not target.exists():
        return jsonify({"error": f"not found: {folder}"}), 404
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", str(target)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])
    except Exception as e:
        return jsonify({"error": f"open: {e}"}), 500
    return jsonify({"ok": True, "opened": str(target)})


@app.route("/api/history/reset", methods=["POST"])
def api_history_reset():
    """Reset the download-history ledger so videos get re-downloaded even
    if files were previously recorded as OK.

    Body:
      {"performer": "<name>"}  → clear only this performer's entries
      {"performer": "<name>", "sites": ["youtube", ...]} → only on these sites
      {"all": true}            → clear every performer (requires explicit flag)
      {"include_failed": true} → also clear failed.json for this performer

    Returns counts of entries removed."""
    body = request.get_json(silent=True) or {}
    performer = (body.get("performer") or "").strip()
    sites_filter = body.get("sites") or []
    clear_all = bool(body.get("all", False))
    include_failed = bool(body.get("include_failed", True))

    if not performer and not clear_all:
        return jsonify({"error": "performer required (or pass {all:true})"}), 400

    # Load
    history = load_json(HISTORY_PATH) or {}
    failed = load_json(FAILED_PATH) or {} if include_failed else {}

    removed_history = 0
    removed_failed = 0

    def _clear_performer(perf_key: str) -> None:
        nonlocal removed_history, removed_failed
        entries = history.get(perf_key) or {}
        if isinstance(entries, dict):
            if sites_filter:
                keep = {}
                for k, v in entries.items():
                    site = (v or {}).get("site") or (k.split("|")[0] if "|" in k else "")
                    if site in sites_filter:
                        removed_history += 1
                    else:
                        keep[k] = v
                history[perf_key] = keep
            else:
                removed_history += len(entries)
                history.pop(perf_key, None)
        if include_failed and isinstance(failed, dict):
            f_entries = failed.get(perf_key) or {}
            if isinstance(f_entries, dict):
                if sites_filter:
                    keep_f = {}
                    for k, v in f_entries.items():
                        site = (v or {}).get("site") or (k.split("|")[0] if "|" in k else "")
                        if site in sites_filter:
                            removed_failed += 1
                        else:
                            keep_f[k] = v
                    failed[perf_key] = keep_f
                else:
                    removed_failed += len(f_entries)
                    failed.pop(perf_key, None)

    if clear_all:
        for perf_key in list(history.keys()):
            _clear_performer(perf_key)
    else:
        # Case-insensitive match across known keys
        target_lower = performer.lower()
        matched = [k for k in history.keys() if k.lower() == target_lower]
        for perf_key in matched:
            _clear_performer(perf_key)
        # Also clear in failed.json even if no history row existed
        if include_failed and not matched:
            for f_key in list(failed.keys()):
                if f_key.lower() == target_lower:
                    _clear_performer(f_key)

    # Persist atomically
    try:
        save_json(HISTORY_PATH, history)
        if include_failed:
            save_json(FAILED_PATH, failed)
    except Exception as e:
        return jsonify({"error": f"write: {e}"}), 500

    return jsonify({
        "ok": True,
        "performer": performer or "(all)",
        "removed_history": removed_history,
        "removed_failed": removed_failed,
        "sites_filter": sites_filter,
    })


@app.route("/api/site-health")
def api_site_health():
    """Per-site success/fail history + drift classification. The UI uses
    this to flag sites that used to work but now fail every download."""
    path = DOWNLOADS_DIR / "_site_health.json"
    if not path.exists():
        return jsonify({"sites": {}, "updated_at": ""})
    try:
        return jsonify(json.loads(path.read_text(encoding="utf-8")))
    except Exception as e:
        return jsonify({"error": f"read: {e}", "sites": {}}), 500


@app.route("/api/run", methods=["POST"])
def api_run():
    """Start the archive download subprocess.

    Mutual exclusion: stops every running Live bot before launching the
    archive subprocess. The two modes can't be active at once, a running
    archive saturates the same network/CPU/disk pipes Live needs to keep
    its open RTMP/HLS streams from dropping segments."""
    global _runner_thread
    with _mode_lock:
        with _state_lock:
            if _state["running"]:
                return jsonify({"error": "already running"}), 400

        # Stop any active Live bots first (mutual exclusion).
        live_stopped = _stop_all_live_bots()

        # Optional: specific performer
        try:
            body = request.get_json(silent=True) or {}
        except Exception:
            body = {}
        performer = body.get("performer")

        cmd = [sys.executable, str(SCRIPT_DIR / "universal_downloader.py")]
        if performer:
            cmd.append(performer)
        else:
            cmd.append("--all")

        try:
            proc = subprocess.Popen(
                cmd, cwd=str(SCRIPT_DIR),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
        except Exception as e:
            return jsonify({"error": str(e)}), 500

        with _state_lock:
            _state["running"] = True
            _state["pid"] = proc.pid
            _state["started_at"] = datetime.now().isoformat()
            _state["current_performer"] = performer or "(all)"
            _runner_thread = proc
    return jsonify({"ok": True, "pid": proc.pid, "live_stopped": live_stopped})


@app.route("/api/stop", methods=["POST"])
def api_stop():
    """Stop the archive subprocess. Always clears _progress.json's running
    flag so the UI updates immediately, otherwise the front-end keeps
    showing 'probing' even after the process is dead, and Start stays
    disabled. Also handles the case where the subprocess was started from
    the CLI (not by us) by reading the PID out of _progress.json."""
    # _kill_archive_subprocess is idempotent, it kills our tracked process
    # AND any external PID found in _progress.json, then clears the flag.
    killed = _kill_archive_subprocess(timeout=10.0)
    if not killed and not _archive_is_running():
        # Nothing was running and nothing was killed, but also nothing's
        # stuck. Still return OK so the UI can re-enable Start cleanly.
        return jsonify({"ok": True, "was_running": False})
    return jsonify({"ok": True, "was_running": True, "killed": killed})


@app.route("/api/disk")
def api_disk():
    """Snapshot: per-performer bytes, per-site totals, free space on drive.
    Cached for 3 s on the backend, safe to poll aggressively."""
    if not _disk:
        return jsonify({"error": "disk manager unavailable"}), 500
    force = request.args.get("force") == "1"
    return jsonify(_disk.snapshot(force=force))


@app.route("/api/disk/wipe", methods=["POST"])
def api_disk_wipe():
    """Delete every video for one performer. Hard op, requires confirm."""
    if not _disk:
        return jsonify({"error": "disk manager unavailable"}), 500
    body = request.get_json(force=True) or {}
    performer = (body.get("performer") or "").strip()
    if not performer:
        return jsonify({"error": "performer required"}), 400
    if not body.get("confirm"):
        return jsonify({"error": "confirm=true required for destructive op"}), 400
    return jsonify(_disk.wipe_performer(performer))


@app.route("/api/disk/delete", methods=["POST"])
def api_disk_delete():
    """Delete a specific list of paths."""
    if not _disk:
        return jsonify({"error": "disk manager unavailable"}), 500
    body = request.get_json(force=True) or {}
    paths = body.get("paths") or []
    if not isinstance(paths, list) or not paths:
        return jsonify({"error": "paths[] required"}), 400
    if not body.get("confirm"):
        return jsonify({"error": "confirm=true required"}), 400
    return jsonify(_disk.delete_files(paths))


@app.route("/api/disk/prune_older", methods=["POST"])
def api_disk_prune_older():
    if not _disk:
        return jsonify({"error": "disk manager unavailable"}), 500
    body = request.get_json(force=True) or {}
    days = int(body.get("days") or 0)
    if days < 1:
        return jsonify({"error": "days must be >= 1"}), 400
    return jsonify(_disk.prune_older_than(days, apply=bool(body.get("apply"))))


@app.route("/api/disk/prune_to_free", methods=["POST"])
def api_disk_prune_to_free():
    if not _disk:
        return jsonify({"error": "disk manager unavailable"}), 500
    body = request.get_json(force=True) or {}
    target = float(body.get("target_free_gb") or 0.0)
    if target <= 0:
        return jsonify({"error": "target_free_gb must be > 0"}), 400
    return jsonify(_disk.prune_to_free(target, apply=bool(body.get("apply"))))


@app.route("/api/disk/enforce_cap", methods=["POST"])
def api_disk_enforce_cap():
    if not _disk:
        return jsonify({"error": "disk manager unavailable"}), 500
    body = request.get_json(force=True) or {}
    performer = (body.get("performer") or "").strip()
    cap = float(body.get("max_gb") or 0.0)
    if not performer or cap <= 0:
        return jsonify({"error": "performer + max_gb required"}), 400
    return jsonify(_disk.enforce_performer_cap(performer, cap,
                                               apply=bool(body.get("apply"))))


@app.route("/api/live/sites")
def api_live_sites():
    """Supported cam sites from StreaMonitor."""
    if not _live:
        return jsonify({**_live_boot_state(), "sites": []})
    return jsonify({"available": _live_available, "sites": _live.list_sites()})


# Short-lived cache for the heavy live snapshot. Rebuilding it iterates 1000+
# bots (+ history + metadata) and pegged CPU under frequent / multi-tab polling;
# a ~1.5 s TTL dedupes bursts with negligible staleness for a dashboard.
_live_snap_cache = {"ts": 0.0, "data": None}
_live_snap_lock = threading.Lock()
_live_last_request = {"ts": 0.0}
_live_snap_builder_started = False


def _live_snapshot_builder_loop():
    """Rebuild the heavy full snapshot OFF the request path. At 1000+ models
    get_snapshot() is GIL-heavy (competing with every bot thread) and a single
    build can exceed an HTTP timeout, so /api/live/status must never build
    inline. This daemon rebuilds on a loop -- only while the dashboard is being
    polled -- and the endpoint returns the most recent pre-built copy instantly
    (stale by at most one build cycle, which is fine for a dashboard)."""
    import time as _t
    last_build = 0.0
    while True:
        now = _t.monotonic()
        # Every ~2 s while the Live tab is polled; otherwise every 30 s, so
        # health, write speed and history stay current on every tab without
        # the header rebuilding the snapshot on each request.
        if now - _live_last_request["ts"] < 30.0 or now - last_build >= 30.0:
            try:
                data = _live.get_snapshot()
                with _live_snap_lock:
                    _live_snap_cache["data"] = data
                    _live_snap_cache["ts"] = _t.monotonic()
            except Exception:
                pass
            last_build = _t.monotonic()
        _t.sleep(2.0)


def _ensure_snap_builder():
    global _live_snap_builder_started
    if _live_snap_builder_started or not _live:
        return
    _live_snap_builder_started = True
    threading.Thread(target=_live_snapshot_builder_loop,
                     name="live-snapshot-builder", daemon=True).start()


def _live_snapshot_cached():
    import time as _t
    _live_last_request["ts"] = _t.monotonic()
    _ensure_snap_builder()
    with _live_snap_lock:
        data = _live_snap_cache["data"]
    if data is not None:
        return data
    # First poll before the builder produced a snapshot: return a placeholder
    # instantly (the builder fills it within a cycle) rather than blocking the
    # request on a full 1000+ model build.
    return {"available": True, "models": [], "summary": {}, "building": True}


@app.route("/api/live/status")
def api_live_status():
    """Snapshot of every live model and its current state (cached ~1.5 s)."""
    if not _live:
        # Distinguish "still starting" from "not installed", during the boot
        # window the fleet is restoring, and reporting available:false made the
        # UI show a hard error for something that fixes itself.
        return jsonify({**_live_boot_state(), "models": [], "summary": {}})
    return jsonify(_live_snapshot_cached())


@app.route("/api/live/summary")
def api_live_summary():
    """Lightweight Live stats only (counts + disk + status histogram), no model
    list and no per-model metadata rebuild. Lets the header poll fast + cheap
    without the full ~660 KB snapshot."""
    if not _live:
        return jsonify({**_live_boot_state(), "summary": {}})
    return jsonify({"available": True, "summary": _live.live_summary()})


def _drive_status_for(path):
    """Pure, testable availability check for the recordings location.

    The key signal is whether the configured drive is mounted: the recorder
    holds recording while it is away and resumes when it returns, so a missing
    drive (its root absent) means "unavailable, recording paused". A merely
    missing subfolder on a present drive is fine (the recorder creates it).
    Never writes anything (safe while the disk is intentionally removed)."""
    p = Path(str(path))
    drive = os.path.splitdrive(str(p))[0]  # "E:" on Windows, "" elsewhere
    if drive:
        drive_root = drive + os.sep
    else:
        drive_root = str(p.anchor) or os.sep
    try:
        drive_present = os.path.exists(drive_root)
    except OSError:
        drive_present = False
    dir_exists = False
    writable = False
    try:
        dir_exists = p.exists()
        writable = bool(dir_exists and os.access(str(p), os.W_OK))
    except OSError:
        dir_exists = False
    return {
        "configured": str(p),
        "drive": drive_root,
        "drive_present": bool(drive_present),
        "dir_exists": bool(dir_exists),
        "writable": writable,
        "available": bool(drive_present),
    }


@app.route("/api/live/drive")
def api_live_drive():
    """Is the configured recordings drive reachable right now? Drives the
    'recordings drive unavailable, recording paused' banner. Read-only."""
    live_dir = getattr(_live, "live_dir", None) if _live else None
    if not live_dir:
        live_dir = os.environ.get("HARVESTR_LIVE_DEFAULT") or str(DOWNLOADS_DIR)
    st = _drive_status_for(live_dir)
    try:
        st["recording"] = int(_live.live_summary().get("recording", 0)) if _live else 0
    except Exception:  # noqa: BLE001
        st["recording"] = 0
    return jsonify(st)


# ── Per-model schedule + quality preferences (spec §6.2) ───────────────────
# Opt-in, non-destructive: a model is only ever auto-started/stopped by the
# scheduler if it has an ENABLED schedule rule AND the operator turned the
# scheduler on (default off). Prefs live in a sidecar JSON managed here, keyed
# by "username|site"; the quality preference is persisted + exposed for the
# capture backend to honor. The recorder's start/stop API does the acting.
_LIVE_PREFS_PATH = DATA_DIR / "live_prefs.json"
_LIVE_PREFS_LOCK = threading.RLock()
_VALID_QUALITY = {"", "source", "best", "1080p", "720p", "480p", "worst"}


def _live_prefs_load():
    with _LIVE_PREFS_LOCK:
        try:
            with open(_LIVE_PREFS_PATH, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                data.setdefault("models", {})
                data.setdefault("enforce", False)
                return data
        except (OSError, ValueError):
            pass
        return {"models": {}, "enforce": False}


def _live_prefs_save(data):
    with _LIVE_PREFS_LOCK:
        tmp = str(_LIVE_PREFS_PATH) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
        os.replace(tmp, str(_LIVE_PREFS_PATH))


def _sched_can_record():
    """Starts are allowed only when the recordings drive is mounted."""
    live_dir = getattr(_live, "live_dir", None) if _live else None
    if not live_dir:
        return False
    try:
        return bool(_drive_status_for(live_dir).get("available"))
    except Exception:  # noqa: BLE001
        return False


@app.route("/api/live/prefs")
def api_live_prefs_get():
    """All per-model schedule/quality prefs + the global enforce flag."""
    return jsonify(_live_prefs_load())


@app.route("/api/live/prefs", methods=["POST"])
def api_live_prefs_set():
    """Set one model's schedule and/or quality preference (merge)."""
    body = request.get_json(silent=True) or {}
    username = str(body.get("username", "")).strip()
    site = str(body.get("site", "")).strip()
    if not username or not site:
        return jsonify({"error": "username and site required"}), 400
    key = f"{username}|{site}"
    data = _live_prefs_load()
    if body.get("remove"):
        data["models"].pop(key, None)
        _live_prefs_save(data)
        return jsonify({"ok": True, "removed": key})
    entry = data["models"].get(key, {})
    if "schedule" in body:
        sched = body.get("schedule") or {}
        if not isinstance(sched, dict):
            return jsonify({"error": "schedule must be an object"}), 400
        entry["schedule"] = {
            "enabled": bool(sched.get("enabled")),
            "days": [int(d) for d in (sched.get("days") or []) if 0 <= int(d) <= 6],
            "start": str(sched.get("start", "")),
            "end": str(sched.get("end", "")),
        }
    if "quality" in body:
        q = str(body.get("quality", "")).strip().lower()
        if q not in _VALID_QUALITY:
            return jsonify({"error": "bad quality"}), 400
        entry["quality"] = q
    data["models"][key] = entry
    _live_prefs_save(data)
    return jsonify({"ok": True, "key": key, "entry": entry})


@app.route("/api/live/schedule/enforce", methods=["POST"])
def api_live_schedule_enforce():
    """Turn the per-model schedule scheduler on/off (default off)."""
    body = request.get_json(silent=True) or {}
    data = _live_prefs_load()
    data["enforce"] = bool(body.get("enforce"))
    _live_prefs_save(data)
    return jsonify({"ok": True, "enforce": data["enforce"]})


@app.route("/api/live/schedule/plan")
def api_live_schedule_plan():
    """Read-only: what the schedules say should start/stop right now. Drives the
    UI and is a safe way to see the scheduler's decision without it acting."""
    import trove_schedule
    from datetime import datetime as _dt
    data = _live_prefs_load()
    models = []
    try:
        if _live:
            for m in (_live_snapshot_cached().get("models") or []):
                models.append({"username": m.get("username"), "site": m.get("site"),
                               "running": m.get("running")})
    except Exception:  # noqa: BLE001
        pass
    can_record = _sched_can_record()
    p = trove_schedule.plan(data["models"], models, _dt.now(), can_record=can_record)
    return jsonify({"enforce": data["enforce"], "can_record": can_record, **p})


def _schedule_loop():
    """Apply per-model schedules via the recorder's own start/stop API. Opt-in
    (data['enforce']); never starts while the drive is unavailable; only touches
    models that have an enabled rule. Stops are always safe."""
    import trove_schedule
    from datetime import datetime as _dt
    while True:
        try:
            if _live is not None:
                data = _live_prefs_load()
                if data.get("enforce"):
                    models = [{"username": m.get("username"), "site": m.get("site"),
                               "running": m.get("running")}
                              for m in (_live_snapshot_cached().get("models") or [])]
                    p = trove_schedule.plan(data["models"], models, _dt.now(),
                                            can_record=_sched_can_record())
                    for s in p.get("stop", []):
                        try:
                            _live.stop_model(s["username"], s["site"])
                        except Exception:  # noqa: BLE001
                            pass
                    for s in p.get("start", []):
                        try:
                            _live.start_model(s["username"], s["site"])
                        except Exception:  # noqa: BLE001
                            pass
        except Exception:  # noqa: BLE001
            pass
        time.sleep(60)


threading.Thread(target=_schedule_loop, name="trove-schedule", daemon=True).start()


@app.route("/api/live/bulk_add", methods=["POST"])
def api_live_bulk_add():
    """Bulk-add live models. Accepts:
      - entries: [{username, site, room_id?}, ...]
      - text: "alice Chaturbate\nbob StripChat 12345\n# comments ok"
             (whitespace-separated: username, site, optional room_id)
    Unknown sites skipped with an error, dupes skipped silently."""
    if not _live:
        return jsonify({"error": "live recording unavailable"}), 503
    body = request.get_json(force=True) or {}
    entries: list[dict] = []
    # A bare JSON array is the obvious thing to POST here (it's what the export
    # format itself looks like), and it used to blow up as an opaque HTTP 500
    # on body.get() before reaching any error handling. Accept it.
    if isinstance(body, list):
        body = {"entries": body}
    if not isinstance(body, dict):
        return jsonify({"error": "expected an object with 'entries'/'text', "
                                 "or a bare list of entries"}), 400
    # Explicit list
    if isinstance(body.get("entries"), list):
        entries.extend(body["entries"])
    # Free-text paste
    if body.get("text"):
        available_sites = {s["name"].lower(): s["name"] for s in (_live.list_sites() or [])}
        for line in str(body["text"]).splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            user = parts[0]
            site_raw = parts[1]
            # Case-insensitive site match
            site = available_sites.get(site_raw.lower(), site_raw)
            room_id = parts[2] if len(parts) >= 3 else None
            entries.append({"username": user, "site": site, "room_id": room_id})
    try:
        return jsonify(_live.bulk_add(entries))
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/live/add", methods=["POST"])
def api_live_add():
    if not _live:
        return jsonify({"error": "live recording unavailable (StreaMonitor not installed)"}), 503
    body = request.get_json(force=True) or {}
    try:
        r = _live.add_model(body.get("username", ""), body.get("site", ""),
                             room_id=body.get("room_id") or None)
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(r)


@app.route("/api/live/remove", methods=["POST"])
def api_live_remove():
    if not _live:
        return jsonify({"error": "live recording unavailable"}), 503
    body = request.get_json(force=True) or {}
    try:
        r = _live.remove_model(body.get("username", ""), body.get("site", ""))
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(r)


@app.route("/api/live/start", methods=["POST"])
def api_live_start():
    """Start one Live bot. Mutual exclusion: kills any running Archive
    subprocess first so the two don't fight for bandwidth/disk."""
    if not _live:
        return jsonify({"error": "live recording unavailable"}), 503
    body = request.get_json(force=True) or {}
    archive_killed = False
    with _mode_lock:
        if _archive_is_running():
            archive_killed = _kill_archive_subprocess(timeout=10.0)
        try:
            r = _live.start_model(body.get("username", ""), body.get("site", ""))
        except Exception as e:
            return jsonify({"error": str(e)}), 400
    if archive_killed and isinstance(r, dict):
        r["archive_killed"] = True
    return jsonify(r)


@app.route("/api/live/stop", methods=["POST"])
def api_live_stop():
    if not _live:
        return jsonify({"error": "live recording unavailable"}), 503
    body = request.get_json(force=True) or {}
    try:
        r = _live.stop_model(body.get("username", ""), body.get("site", ""))
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(r)


@app.route("/api/live/pause", methods=["POST"])
def api_live_pause():
    """Pause is a soft-stop: model stays in the list, thread stops, the UI
    shows a 'PAUSED' chip and a Start button to resume. Internally the
    same as stop_model(), the UI just presents it differently."""
    if not _live:
        return jsonify({"error": "live recording unavailable"}), 503
    body = request.get_json(force=True) or {}
    try:
        r = _live.stop_model(body.get("username", ""), body.get("site", ""))
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(r)


@app.route("/api/live/toggle_all", methods=["POST"])
def api_live_toggle_all():
    """Start/stop all Live bots. When starting, kills any running Archive
    subprocess first (mutual exclusion). Stopping is a no-op for Archive."""
    if not _live:
        return jsonify({"error": "live recording unavailable"}), 503
    body = request.get_json(force=True) or {}
    running = bool(body.get("running", True))
    archive_killed = False
    with _mode_lock:
        if running and _archive_is_running():
            archive_killed = _kill_archive_subprocess(timeout=10.0)
        result = _live.toggle_all(running)
    if archive_killed and isinstance(result, dict):
        result["archive_killed"] = True
    return jsonify(result)


@app.route("/api/live/prepare_shutdown", methods=["POST"])
def api_live_prepare_shutdown():
    """Drain recorders before the process is killed, WITHOUT persisting the
    stopped state -- so the next start comes back recording by itself."""
    if not _live:
        return jsonify({"error": "live recording unavailable"}), 503
    try:
        return jsonify(_live.stop_all_for_shutdown())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/live/toggle_site", methods=["POST"])
def api_live_toggle_site():
    """Enable/disable Live recording for one whole site, without a restart.

    Turning a site OFF stops its in-flight captures immediately (Bot.stop()
    kills the running ffmpeg) and keeps it off across restarts; models stay in
    the list so turning it back ON resumes them."""
    if not _live:
        return jsonify({"error": "live recording unavailable"}), 503
    body = request.get_json(force=True) or {}
    site = (body.get("site") or "").strip()
    if not site:
        return jsonify({"error": "site required"}), 400
    if "enabled" not in body and "running" not in body:
        return jsonify({"error": "enabled required"}), 400
    enabled = bool(body.get("enabled", body.get("running")))
    archive_killed = False
    with _mode_lock:
        # Same mutual exclusion as the other start paths: bringing a site back
        # online must not race the Archive downloader for bandwidth/disk.
        if enabled and _archive_is_running():
            archive_killed = _kill_archive_subprocess(timeout=10.0)
        try:
            result = _live.toggle_site(site, enabled)
        except (ValueError, RuntimeError) as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    if archive_killed and isinstance(result, dict):
        result["archive_killed"] = True
    return jsonify(result)


@app.route("/api/live/repair", methods=["POST"])
def api_live_repair():
    """Kick off a repair job for one model. Returns immediately, the UI
    polls /api/live/repair/status for progress."""
    if not _live:
        return jsonify({"error": "live recording unavailable"}), 503
    body = request.get_json(force=True) or {}
    u = (body.get("username") or "").strip()
    s = (body.get("site") or "").strip()
    if not u or not s:
        return jsonify({"error": "username + site required"}), 400
    delete = bool(body.get("delete_if_unfixable", False))
    try:
        return jsonify(_live.repair_model(u, s, delete_if_unfixable=delete))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/live/repair_all", methods=["POST"])
def api_live_repair_all():
    """Kick off a full-sweep repair. Returns immediately, poll
    /api/live/repair/status for progress (current file, counts so far)."""
    if not _live:
        return jsonify({"error": "live recording unavailable"}), 503
    body = request.get_json(silent=True) or {}
    delete = bool(body.get("delete_if_unfixable", False))
    recent = float(body.get("only_recent_hours", 0))
    try:
        return jsonify(_live.repair_all(
            delete_if_unfixable=delete, only_recent_hours=recent))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/live/repair/status")
def api_live_repair_status():
    """Current repair job progress. The UI polls this while a job is running.

    Response shape:
      {
        active: bool,
        scope: "model:<u>|<site>" | "all" | "",
        stage: "idle" | "listing" | "start" | "done" | "finished" | "error",
        current: int, total: int,
        current_file: str,
        started_at: ISO, finished_at: ISO,
        counts: {ok, remuxed, reencoded, deleted, failed},
        last_result: RepairResult | null,
        results: [RepairResult] | null (populated on finish)
      }"""
    if not _live:
        return jsonify({"error": "live recording unavailable"}), 503
    return jsonify(_live.repair_progress())


@app.route("/api/tor", methods=["POST"])
def api_tor():
    """Start the embedded Tor helper, wait for bootstrap, return the SOCKS
    URL. Called by the UI when user clicks "Use Tor" in the auth panel –
    the returned URL is auto-filled into config.download_proxy.

    Also supports action=stop to kill tor.exe and action=status for a
    cheap ping. Long-running on first --start (20-60 s bootstrap)."""
    body = request.get_json(silent=True) or {}
    action = body.get("action", "start")
    try:
        if action == "stop":
            r = subprocess.run(
                [sys.executable, str(SCRIPT_DIR / "tor_helper.py"), "--stop"],
                capture_output=True, text=True, timeout=10,
            )
            return jsonify({"ok": True, "stopped": True, "stdout": (r.stdout or r.stderr)[-500:]})

        if action == "status":
            r = subprocess.run(
                [sys.executable, str(SCRIPT_DIR / "tor_helper.py"), "--status"],
                capture_output=True, text=True, timeout=5,
            )
            if r.returncode == 0 and r.stdout.strip().startswith("socks5://"):
                return jsonify({"ok": True, "running": True, "proxy": r.stdout.strip()})
            return jsonify({"ok": True, "running": False})

        # action == "start"
        r = subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "tor_helper.py"), "--start"],
            capture_output=True, text=True, timeout=180,
        )
        proxy = r.stdout.strip()
        if r.returncode != 0 or not proxy.startswith("socks5://"):
            return jsonify({
                "error": "Tor failed to start",
                "stderr": (r.stderr or r.stdout)[-800:],
            }), 500

        # Auto-save to config so subsequent runs use it
        cfg = load_config()
        cfg["download_proxy"] = proxy
        save_config(cfg)
        return jsonify({"ok": True, "proxy": proxy,
                        "message": f"Tor running at {proxy}; saved to config.download_proxy"})
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Tor bootstrap timed out after 3 minutes"}), 500
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/dedup", methods=["POST"])
def api_dedup():
    try:
        r = subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "dedupe.py"), "--apply"],
            capture_output=True, text=True, cwd=str(SCRIPT_DIR), timeout=600,
        )
        # Parse last "GRAND TOTAL" line
        out = r.stdout or ""
        message = "Dedup complete."
        for line in out.splitlines():
            if "GRAND TOTAL" in line or "freed" in line:
                message = line.strip()
        return jsonify({"ok": True, "message": message, "stdout": out[-2000:]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Local recordings library ──────────────────────────────────────────────────
# A read-only index of finished recordings already on local disk, plus a tightly
# scoped "open in a locally installed media player" launcher. Everything here is
# local-only: the dashboard binds 127.0.0.1, the launch endpoint confines the
# target inside the recordings root (no path traversal), and it only spawns an
# allow-listed player executable discovered by _detect_players().

# Finished recordings are <root>/<username> [SLUG]/N.<ext>. In-progress captures
# are N.tmp.ts; .part / .filename.lock / dotfiles are skipped too.
_LIBRARY_VIDEO_EXTS = {".ts", ".mkv", ".mp4", ".m4v", ".mov", ".webm", ".flv", ".avi"}

# siteslug -> friendly site name. Mirrors live_recording.SITES (the `siteslug`
# attr); kept as a static copy so the library still names sites when the live
# manager failed to boot. Augmented at runtime from _live.list_sites() if present.
_SITE_SLUG_NAMES = {
    "ATV": "AmateurTV", "BC": "BongaCams", "C4": "Cam4", "CS": "CamSoda",
    "CC": "CamsCom", "CB": "Chaturbate", "CHTV": "Cherry.tv", "DC": "DreamCam",
    "DCVR": "DreamCamVR", "FL": "FanslyLive", "F4F": "Flirt4Free",
    "MV": "ManyVids", "MFC": "MyFreeCams", "SCHU": "SexChatHU",
    "SM": "StreaMate", "SC": "StripChat", "SCVR": "StripChatVR",
    "SW": "SwagLive", "TGO": "Tango", "XLC": "XLoveCam",
}

# ffprobe duration cache, keyed by (abspath, mtime_ns, size) so a re-recorded
# file (same name, new content) re-probes instead of returning a stale value.
_lib_dur_cache: dict = {}
_lib_dur_lock = threading.Lock()


def _library_root() -> Path:
    """Resolve the recordings root the library scans.

    Priority: the TROVE_RECORDINGS_DIR override, the live manager's live_dir
    (what the recorder actually writes to), then config.json live.live_output_dir,
    then downloads/_live. This mirrors live_recording's own resolution so the
    library and the recorder agree on where recordings live."""
    env = (os.environ.get("TROVE_RECORDINGS_DIR") or "").strip()
    if env:
        return Path(env).resolve()
    try:
        if _live is not None and getattr(_live, "live_dir", None):
            return Path(_live.live_dir).resolve()
    except Exception:
        pass
    try:
        cfg = load_json(CONFIG_PATH)
        d = ((cfg.get("live") or {}).get("live_output_dir") or "").strip()
        if d:
            return Path(d).resolve()
    except Exception:
        pass
    return (DOWNLOADS_DIR / "_live").resolve()


def _site_name_for_slug(slug: str) -> str:
    """Friendly site name for a folder slug, preferring the live manager's own
    mapping when available, then the static table, else the slug itself."""
    if not slug:
        return ""
    try:
        if _live is not None:
            for s in _live.list_sites():
                if (s.get("slug") or "").upper() == slug.upper():
                    return s.get("name") or slug
    except Exception:
        pass
    return _SITE_SLUG_NAMES.get(slug.upper(), slug)


def _parse_folder_name(name: str):
    """'<username> [SLUG]' -> (username, slug); ('<name>', '') when no slug."""
    import re as _re
    m = _re.match(r"^(.*?)\s*\[([^\]]+)\]\s*$", name)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return name.strip(), ""


def _is_partial(fname: str) -> bool:
    """Recorder in-progress / housekeeping files that must never be listed."""
    low = fname.lower()
    return (low.endswith(".tmp.ts") or low.endswith(".part")
            or low.endswith(".lock") or low.endswith(".json")
            or low.startswith("."))


def _detect_players() -> list:
    """Discover locally installed media players.

    Returns a list of {id, name, path, available}. 'default' (the OS-registered
    handler) is always available and has no path. The concrete players are
    probed by well-known install paths, PATH, and (on Windows) a couple of
    registry keys. The returned paths are the ONLY executables the play endpoint
    will ever launch, so this list doubles as the launch allow-list."""
    players = [{"id": "default", "name": "System default player",
                "path": "", "available": True}]

    def _first_existing(cands):
        for c in cands:
            try:
                if c and os.path.isfile(c):
                    return c
            except Exception:
                pass
        return ""

    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")

    def _reg_path(hive, key, value):
        if sys.platform != "win32":
            return ""
        try:
            import winreg
            with winreg.OpenKey(hive, key) as k:
                v, _ = winreg.QueryValueEx(k, value)
                return v or ""
        except Exception:
            return ""

    # VLC
    vlc = _first_existing([
        os.path.join(pf, "VideoLAN", "VLC", "vlc.exe"),
        os.path.join(pf86, "VideoLAN", "VLC", "vlc.exe"),
        shutil.which("vlc") or "",
    ])
    if not vlc and sys.platform == "win32":
        import winreg as _wr
        d = _reg_path(_wr.HKEY_LOCAL_MACHINE, r"SOFTWARE\VideoLAN\VLC", "InstallDir")
        if d:
            vlc = _first_existing([os.path.join(d, "vlc.exe")])
    players.append({"id": "vlc", "name": "VLC", "path": vlc, "available": bool(vlc)})

    # MPC-HC / MPC-BE
    mpc = _first_existing([
        os.path.join(pf, "MPC-HC", "mpc-hc64.exe"),
        os.path.join(pf86, "MPC-HC", "mpc-hc.exe"),
        os.path.join(pf, "MPC-HC64", "mpc-hc64.exe"),
        os.path.join(pf, "K-Lite Codec Pack", "MPC-HC64", "mpc-hc64.exe"),
        os.path.join(pf86, "K-Lite Codec Pack", "MPC-HC", "mpc-hc.exe"),
        os.path.join(pf, "MPC-BE x64", "mpc-be64.exe"),
        os.path.join(pf86, "MPC-BE", "mpc-be.exe"),
        shutil.which("mpc-hc64") or "", shutil.which("mpc-hc") or "",
    ])
    players.append({"id": "mpc-hc", "name": "MPC-HC", "path": mpc, "available": bool(mpc)})

    # PotPlayer
    pot = _first_existing([
        os.path.join(pf, "DAUM", "PotPlayer", "PotPlayerMini64.exe"),
        os.path.join(pf, "DAUM", "PotPlayer64", "PotPlayerMini64.exe"),
        os.path.join(pf86, "DAUM", "PotPlayer", "PotPlayerMini.exe"),
    ])
    if not pot and sys.platform == "win32":
        import winreg as _wr
        d = (_reg_path(_wr.HKEY_CURRENT_USER, r"Software\DAUM\PotPlayer64", "ProgramPath")
             or _reg_path(_wr.HKEY_CURRENT_USER, r"Software\DAUM\PotPlayer", "ProgramPath"))
        if d:
            pot = _first_existing([d])
    players.append({"id": "potplayer", "name": "PotPlayer", "path": pot, "available": bool(pot)})

    # mpv
    mpv = _first_existing([
        shutil.which("mpv") or "",
        os.path.join(pf, "mpv", "mpv.exe"),
        os.path.join(pf, "mpv.net", "mpvnet.exe"),
    ])
    players.append({"id": "mpv", "name": "mpv", "path": mpv, "available": bool(mpv)})

    return players


def _saved_player_id() -> str:
    try:
        cfg = load_json(CONFIG_PATH)
        pid = ((cfg.get("ui") or {}).get("library_player") or "").strip()
        return pid or "default"
    except Exception:
        return "default"


def _save_player_id(pid: str) -> None:
    """Persist the preferred player id into config.json without clobbering the
    rest of the file (re-reads first, like the other config writers here)."""
    cfg = load_json(CONFIG_PATH)
    if not isinstance(cfg, dict):
        cfg = {}
    cfg.setdefault("ui", {})["library_player"] = pid
    save_json(CONFIG_PATH, cfg)


def _scan_library(root: Path) -> list:
    """One shallow pass over <root>/<username> [SLUG]/*.<ext>. Returns finished
    recordings only. `rel` is the POSIX-style path under root and is the handle
    the play/duration endpoints use to re-resolve the file (never an absolute
    path from the client)."""
    out = []
    try:
        folders = [d for d in root.iterdir() if d.is_dir()]
    except Exception:
        return out
    for d in folders:
        username, slug = _parse_folder_name(d.name)
        site = _site_name_for_slug(slug)
        try:
            entries = list(os.scandir(d))
        except Exception:
            continue
        for e in entries:
            try:
                if not e.is_file():
                    continue
                fname = e.name
                if _is_partial(fname):
                    continue
                ext = os.path.splitext(fname)[1].lower()
                if ext not in _LIBRARY_VIDEO_EXTS:
                    continue
                st = e.stat()
                rel = f"{d.name}/{fname}"
                out.append({
                    "rel": rel,
                    "file": fname,
                    "folder": d.name,
                    "username": username,
                    "site": site,
                    "slug": slug,
                    "size": st.st_size,
                    "mtime": int(st.st_mtime),
                    "mtime_iso": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                    "ext": ext.lstrip("."),
                })
            except Exception:
                continue
    return out


def _library_resolve(rel: str, root: Path) -> Path:
    """Resolve a client-supplied `rel` to an absolute file INSIDE root, or raise
    ValueError. Rejects absolute inputs, drive letters, and ../ traversal by
    checking the fully resolved path stays within the resolved root."""
    rel = (rel or "").strip().replace("\\", "/")
    if not rel:
        raise ValueError("rel required")
    p = Path(rel)
    if p.is_absolute() or (p.drive or "") or rel.startswith("/") or rel.startswith("~"):
        raise ValueError("rel must be relative to the recordings root")
    root_r = root.resolve()
    target = (root_r / p).resolve()
    # commonpath guards against ../ escapes on both case-sensitive and win fs.
    try:
        if os.path.commonpath([str(target).lower(), str(root_r).lower()]) != str(root_r).lower():
            raise ValueError("path escapes the recordings root")
    except ValueError:
        raise ValueError("path escapes the recordings root")
    return target


@app.route("/api/library")
def api_library():
    """List finished local recordings as JSON (local-only, read-only scan).

    Returns {root, count, players, player, recordings:[...]}. Durations are NOT
    probed here (they'd block the listing); the UI fetches them lazily per row
    from /api/library/duration."""
    root = _library_root()
    recs = _scan_library(root) if root.exists() else []
    players = _detect_players()
    return jsonify({
        "root": str(root),
        "root_exists": root.exists(),
        "count": len(recs),
        "players": players,
        "player": _saved_player_id(),
        "recordings": recs,
    })


def _accounts_path() -> Path:
    """Where the tracked-models list (live_models.json) lives.

    Priority: the TROVE_LIVE_MODELS_PATH override, the live manager's own
    config_path (what the recorder reads/writes), then downloads/live_models.json.
    This is the source of truth for tracked usernames (config.json performers is
    the Archive list, a different thing)."""
    env = (os.environ.get("TROVE_LIVE_MODELS_PATH") or "").strip()
    if env:
        return Path(env).resolve()
    try:
        if _live is not None and getattr(_live, "config_path", None):
            return Path(_live.config_path).resolve()
    except Exception:
        pass
    return (DOWNLOADS_DIR / "live_models.json").resolve()


@app.route("/api/library/accounts")
def api_library_accounts():
    """List tracked models (the user's 'accounts') from live_models.json.

    Read-only. De-duplicated by (username, site). Returns the raw fields the UI
    filters/sorts on; 'running' reflects whether the recorder is set to poll
    that model."""
    path = _accounts_path()
    accounts = []
    err = None
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):  # tolerate {models:[...]} or {key:obj}
                data = data.get("models") or list(data.values())
            seen = set()
            for m in (data or []):
                if not isinstance(m, dict):
                    continue
                user = (m.get("username") or "").strip()
                site = (m.get("site") or "").strip()
                if not user:
                    continue
                key = (user.lower(), site.lower())
                if key in seen:
                    continue
                seen.add(key)
                accounts.append({
                    "username": user,
                    "site": site,
                    "running": bool(m.get("running")),
                    "room_id": str(m.get("room_id") or ""),
                })
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    return jsonify({
        "path": str(path),
        "exists": path.exists(),
        "count": len(accounts),
        "running": sum(1 for a in accounts if a["running"]),
        "accounts": accounts,
        "error": err,
    })


@app.route("/api/library/duration")
def api_library_duration():
    """ffprobe one recording's duration in seconds (cached). Optional feature:
    returns {duration: null} if ffprobe is missing or the probe fails, never an
    error that would break the row."""
    rel = request.args.get("rel", "")
    root = _library_root()
    try:
        target = _library_resolve(rel, root)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if not target.is_file():
        return jsonify({"error": "not found"}), 404
    try:
        st = target.stat()
        key = (str(target).lower(), st.st_mtime_ns, st.st_size)
    except Exception:
        key = (str(target).lower(), 0, 0)
    with _lib_dur_lock:
        if key in _lib_dur_cache:
            return jsonify({"duration": _lib_dur_cache[key]})
    dur = None
    try:
        from video_repair import _ffprobe
        probe = _ffprobe()
        if probe:
            r = subprocess.run(
                [probe, "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(target)],
                capture_output=True, text=True, timeout=20)
            s = (r.stdout or "").strip()
            if s:
                dur = round(float(s), 1)
    except Exception:
        dur = None
    with _lib_dur_lock:
        _lib_dur_cache[key] = dur
    return jsonify({"duration": dur})


@app.route("/api/library/player", methods=["POST"])
def api_library_set_player():
    """Persist the user's preferred player id. Validates against the detected
    allow-list so an arbitrary id/path can't be stored and later launched."""
    body = request.get_json(silent=True) or {}
    pid = (body.get("player") or "").strip()
    valid = {p["id"] for p in _detect_players() if p.get("available")}
    if pid not in valid:
        return jsonify({"error": f"unknown or unavailable player {pid!r}"}), 400
    try:
        _save_player_id(pid)
    except Exception as e:
        return jsonify({"error": f"save: {e}"}), 500
    return jsonify({"ok": True, "player": pid})


@app.route("/api/library/play", methods=["POST"])
def api_library_play():
    """Open a local recording in a locally installed player.

    Body: {"rel": "<username [SLUG]>/<file>", "player": "<id>"?}. Security:
      * `rel` is resolved strictly inside the recordings root (no absolute paths,
        no ../ traversal) via _library_resolve.
      * the file must exist, be a real file, carry a known video extension, and
        not be an in-progress/partial file.
      * the player is chosen from the detected allow-list only; its exact
        executable path is what we spawn. 'default' uses the OS handler."""
    body = request.get_json(silent=True) or {}
    rel = (body.get("rel") or "").strip()
    root = _library_root()
    try:
        target = _library_resolve(rel, root)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if not target.is_file():
        return jsonify({"error": f"not found: {rel}"}), 404
    if _is_partial(target.name) or os.path.splitext(target.name)[1].lower() not in _LIBRARY_VIDEO_EXTS:
        return jsonify({"error": "not a playable recording"}), 400

    players = _detect_players()
    by_id = {p["id"]: p for p in players}
    pid = (body.get("player") or "").strip() or _saved_player_id()
    chosen = by_id.get(pid)
    if chosen is None or not chosen.get("available"):
        # Fall back to the OS default rather than refusing outright.
        pid, chosen = "default", by_id["default"]
    else:
        # Remember a concrete, valid choice so it sticks next time.
        try:
            _save_player_id(pid)
        except Exception:
            pass

    try:
        if pid == "default":
            if sys.platform == "win32":
                os.startfile(str(target))  # noqa: S606 (local, path-confined)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target)])
        else:
            exe = chosen.get("path") or ""
            if not exe or not os.path.isfile(exe):
                return jsonify({"error": "player executable not found"}), 400
            subprocess.Popen([exe, str(target)])
    except Exception as e:
        return jsonify({"error": f"launch: {e}"}), 500
    return jsonify({"ok": True, "player": pid, "played": target.name})


@app.route("/api/library/export", methods=["POST"])
def api_library_export():
    """Export (copy) a recording into an `_exports` folder under the recordings
    root, a predictable place to grab or move it from. Path-confined like play:
    `rel` resolves strictly inside the root, so no traversal or absolute paths."""
    body = request.get_json(silent=True) or {}
    rel = (body.get("rel") or "").strip()
    root = _library_root()
    try:
        target = _library_resolve(rel, root)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if not target.is_file():
        return jsonify({"error": f"not found: {rel}"}), 404
    if _is_partial(target.name):
        return jsonify({"error": "recording is still in progress"}), 400
    try:
        import shutil as _sh
        exports = Path(root) / "_exports"
        exports.mkdir(parents=True, exist_ok=True)
        dest = exports / target.name
        if dest.exists() and dest.stat().st_size == target.stat().st_size:
            return jsonify({"ok": True, "already": True, "exported": target.name,
                            "folder": str(exports)})
        _sh.copy2(str(target), str(dest))
        return jsonify({"ok": True, "exported": target.name, "folder": str(exports)})
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"export: {e}"}), 500


@app.route("/file")
def api_file():
    """Serve a video file from disk (for inline playback)."""
    path = request.args.get("path", "")
    if not path:
        return "path required", 400
    # Safety: only allow files inside downloads/
    p = Path(path).resolve()
    if not str(p).startswith(str(DOWNLOADS_DIR.resolve())):
        return "access denied", 403
    if not p.exists() or not p.is_file():
        return "not found", 404
    return send_file(str(p))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=7860)
    args = ap.parse_args()
    # Force UTF-8 output on Windows cp1252 consoles
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    msg = f"\n==  Harvestr UI running at http://{args.host}:{args.port}  ==\n"
    try:
        print(msg)
    except UnicodeEncodeError:
        print(msg.encode("ascii", "replace").decode("ascii"))
    app.run(host=args.host, port=args.port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
