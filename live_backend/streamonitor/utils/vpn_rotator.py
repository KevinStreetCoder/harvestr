# streamonitor/utils/vpn_rotator.py
# Optional Mullvad VPN auto-rotation on rate-limit.
#
# When a site (e.g. Chaturbate) rate-limits the current exit IP -- HTTP 429 /
# Cloudflare "Just a moment" 403 / repeated RATELIMIT status -- this rotates the
# Mullvad exit to the NEXT configured location and wakes the affected bots so
# they retry on a fresh IP. It pairs with the per-site residential proxy
# (proxy_pool / site_proxies.json): the proxy gives a stable clean IP, and VPN
# rotation is the fallback for when an exit (proxy OR Mullvad) gets rate-limited.
#
# NOTHING here is hard-coded to one machine. All configuration is optional:
#   * the `mullvad` CLI is AUTO-DETECTED (PATH, then common install dirs);
#     override with the MULLVAD_CLI env var or vpn_config.json "cli_path".
#   * rotation is DISABLED until you give it a list of locations, via either
#     vpn_config.json (gitignored -- copy vpn_config.example.json) or the
#     STRMNTR_VPN_ROTATE env var (comma-separated mullvad location codes, e.g.
#     "nl,se,de,gb,us-nyc").
#   * thresholds / cooldown are configurable with sane defaults.
# When unconfigured or the CLI is missing, EVERY function is a safe no-op, so the
# whole feature carries no regression risk for users who don't set it up.

import os
import json
import time
import shutil
import subprocess
import threading
from pathlib import Path
from collections import deque
from typing import Optional, List, Dict, Callable

_lock = threading.Lock()
_cfg: Optional[dict] = None
_cli: Optional[str] = None          # "" = looked, not found; None = not looked
_rotate_idx = 0
_last_rotate = 0.0
_last_restart: Dict[str, float] = {}
_grace_until = 0.0          # monotonic deadline; downloaders ride through the gap while now < this
_events: Dict[str, deque] = {}

_DEFAULTS = {
    "enabled": True,
    "cli_path": None,                # auto-detect when null
    "rotate_locations": [],          # e.g. ["nl", "se", "de", "gb"] -- empty = disabled
    # TIERED escalation -- don't rotate the whole VPN on every blip:
    "restart_threshold": 10,         # RATELIMIT events in window -> RESTART (wake) the bots on the SAME IP first
    "rotate_threshold": 25,          # RATELIMIT events in window -> the restart didn't help, ROTATE the exit IP
    "ratelimit_window_sec": 120,
    "restart_cooldown_sec": 60,      # min seconds between bot-restarts per site
    "rotate_cooldown_sec": 300,      # min seconds between rotations
    "connect_wait_sec": 40,          # wait for "Connected" after a rotation
}


def _project_root() -> Path:
    # vpn_rotator.py -> utils -> streamonitor -> live_backend -> <project root>
    return Path(__file__).resolve().parents[3]


def _load_cfg() -> dict:
    global _cfg
    if _cfg is not None:
        return _cfg
    with _lock:
        if _cfg is not None:
            return _cfg
        cfg = dict(_DEFAULTS)
        try:
            f = _project_root() / "vpn_config.json"
            if f.exists():
                data = json.loads(f.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    cfg.update(data)
        except Exception:
            pass
        # env overrides (take precedence over the file)
        env = os.environ.get("STRMNTR_VPN_ROTATE", "")
        if env.strip():
            cfg["rotate_locations"] = [x.strip() for x in env.split(",") if x.strip()]
        for key, var in (("ratelimit_threshold", "STRMNTR_VPN_RL_THRESHOLD"),
                         ("rotate_cooldown_sec", "STRMNTR_VPN_COOLDOWN")):
            v = os.environ.get(var)
            if v:
                try:
                    cfg[key] = int(v)
                except Exception:
                    pass
        if not isinstance(cfg.get("rotate_locations"), list):
            cfg["rotate_locations"] = []
        _cfg = cfg
        return cfg


def reload() -> None:
    """Drop the cached config + CLI path so the next call re-reads
    vpn_config.json / env. Lets the webui apply rotation-setting changes live,
    no restart needed."""
    global _cfg, _cli
    with _lock:
        _cfg = None
        _cli = None
        _probe_cache.clear()
    # Also drop the exit-info cache. It carries `enabled` and lives 30s, so
    # without this a settings change (e.g. the dashboard rotation toggle) is
    # applied but the UI keeps reporting the OLD value for up to half a minute
    # -- the switch appears to snap back and look broken.
    # (_exit_cache is defined further down; module globals resolve at CALL
    # time, and reload() is only ever called after import, so this is fine.)
    _exit_cache["ts"] = 0.0
    _exit_cache["data"] = None


def _find_cli() -> Optional[str]:
    global _cli
    if _cli is not None:
        return _cli or None
    cfg = _load_cfg()
    cands: List[str] = []
    if cfg.get("cli_path"):
        cands.append(str(cfg["cli_path"]))
    if os.environ.get("MULLVAD_CLI"):
        cands.append(os.environ["MULLVAD_CLI"])
    w = shutil.which("mullvad")
    if w:
        cands.append(w)
    cands += [
        r"C:\Program Files\Mullvad VPN\resources\mullvad.exe",
        "/usr/bin/mullvad", "/usr/local/bin/mullvad", "/opt/homebrew/bin/mullvad",
    ]
    for c in cands:
        try:
            if c and os.path.exists(c):
                _cli = c
                return c
        except Exception:
            pass
    _cli = ""  # cache the "not found" result
    return None


def configured() -> bool:
    """Rotation is set up AND safe to run: enabled, has locations, the CLI is
    present, the Mullvad account is still paid, and no other VPN owns the
    tunnel. The last two matter because `mullvad connect` on an expired
    account parks the daemon in its blocked error state (no traffic at all),
    and connecting over another VPN (IVPN) stacks two tunnels."""
    cfg = _load_cfg()
    if not (cfg.get("enabled") and cfg.get("rotate_locations") and _find_cli()):
        return False
    return not _mullvad_expired() and _other_vpn() is None


# ── safety probes (cached: configured() runs on every RATELIMIT report) ────
_probe_cache: Dict[str, tuple] = {}


def _cached(key: str, ttl: float, fn):
    now = time.monotonic()
    hit = _probe_cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    try:
        val = fn()
    except Exception:
        val = None
    _probe_cache[key] = (now, val)
    return val


def _mullvad_expired() -> bool:
    """True when `mullvad account get` shows an expiry in the past."""
    def probe():
        import re as _re
        from datetime import datetime, timezone
        r = _run(["account", "get"], timeout=15)
        m = _re.search(r"Expires at:\s*(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\s*([+-]\d\d:\d\d)?",
                       (r.stdout or "") if r else "")
        if not m:
            return False                      # unknown -> don't block rotation
        ts = datetime.fromisoformat(m.group(1) + (m.group(2) or "+00:00"))
        return ts < datetime.now(timezone.utc)
    return bool(_cached("mullvad_expired", 600, probe))


def _ivpn_cli() -> Optional[str]:
    for c in (os.environ.get("IVPN_CLI"), shutil.which("ivpn"),
              r"C:\Program Files\IVPN Client\cli\ivpn.exe",
              "/usr/bin/ivpn", "/usr/local/bin/ivpn",
              "/Applications/IVPN.app/Contents/MacOS/cli/ivpn"):
        if c and os.path.exists(c):
            return c
    return None


def _ivpn_status() -> Optional[dict]:
    """{"connected", "relay", "country"} from `ivpn status`, or None."""
    def probe():
        import re as _re
        cli = _ivpn_cli()
        if not cli:
            return None
        out = subprocess.run([cli, "status"], capture_output=True, text=True,
                             timeout=15,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).stdout or ""
        st = _re.search(r"^VPN\s*:\s*(\w+)", out, _re.M)
        if not st:
            return None
        relay = _re.search(r"\[([\w.-]+)\]", out)
        cc = _re.search(r"\(([A-Z]{2})\)", out)
        return {"connected": st.group(1).upper() == "CONNECTED",
                "state": st.group(1).upper(),
                "relay": relay.group(1) if relay else None,
                "country": cc.group(1) if cc else None}
    return _cached("ivpn_status", 20, probe)


def _other_vpn() -> Optional[str]:
    """Name of a non-Mullvad VPN that is up (so Mullvad must stay out)."""
    iv = _ivpn_status()
    if iv and iv.get("state") in ("CONNECTED", "CONNECTING"):
        return "IVPN"
    return None


def _run(args: List[str], timeout: int = 30):
    cli = _find_cli()
    if not cli:
        return None
    try:
        return subprocess.run([cli, *args], capture_output=True, text=True, timeout=timeout,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except Exception:
        return None


def status_text() -> str:
    r = _run(["status"])
    return (r.stdout or "").strip() if r else ""


_exit_cache = {"ts": 0.0, "data": None}


def exit_info() -> dict:
    """Current Mullvad exit for the UI VPN panel (cached ~30s -- the IP lookup is
    an external call). Country is derived from the relay code (se-mma-wg-103 -> SE)."""
    import time as _t, re as _re
    now = _t.time()
    c = _exit_cache
    if c["data"] is not None and now - c["ts"] < 30:
        return c["data"]
    cfg = _load_cfg()
    connected, relay = False, None
    st = status_text()
    if st:
        connected = "Connected" in st
        m = _re.search(r"([a-z]{2}-[a-z]+-(?:wg|ovpn)-\d+)", st)
        if m:
            relay = m.group(1)
    ip = None
    try:
        import requests as _rq
        ip = _rq.get("https://api.ipify.org", timeout=6).text.strip()
    except Exception:
        pass
    locs = cfg.get("rotate_locations") or []
    provider = "Mullvad" if connected else None
    country = relay.split("-")[0].upper() if relay else None
    if not connected:
        # Not on Mullvad: report the VPN that IS up, so the panel doesn't show
        # a healthy IVPN tunnel as "reconnecting".
        iv = _ivpn_status()
        if iv and iv.get("state") in ("CONNECTED", "CONNECTING"):
            provider, connected = "IVPN", bool(iv.get("connected"))
            relay, country = iv.get("relay"), iv.get("country")
    data = {
        "configured": configured(),
        "enabled": bool(cfg.get("enabled")),
        "provider": provider,
        "other_vpn": _other_vpn(),
        "account_expired": bool(_find_cli()) and _mullvad_expired(),
        "connected": connected,
        "relay": relay,
        "country": country,
        "exit_ip": ip,
        "locations": locs,
        "next_location": (locs[_rotate_idx % len(locs)] if locs else None),
        "last_rotate_ago_s": ((_t.monotonic() - _last_rotate) if _last_rotate else None),
        "rotations": _rotate_idx,
    }
    c["ts"], c["data"] = now, data
    return data


def in_grace() -> bool:
    """True while a rotation is dropping / re-establishing the Mullvad tunnel
    (plus a short settle). EVERY Mullvad-routed recording sees a network gap
    then. Downloaders check this to RIDE THROUGH the gap -- they skip their
    stall / no-data aborts so ffmpeg's own -reconnect + seg_max_retry resume the
    SAME file on the new IP, instead of the Python watchdog killing ffmpeg and
    the bot loop starting a brand-new file. Cheap (one monotonic compare) and a
    safe no-op when no rotation is happening."""
    return time.monotonic() < _grace_until


def _arm_grace(seconds: float) -> None:
    """Extend the ride-through window to at least `seconds` from now."""
    global _grace_until
    g = time.monotonic() + float(seconds)
    if g > _grace_until:
        _grace_until = g


def report_ratelimit(site: str) -> None:
    """A bot calls this when its status poll is rate-limited (RATELIMIT/429/403).
    Cheap no-op unless rotation is configured."""
    if not configured():
        return
    now = time.monotonic()
    win = _load_cfg()["ratelimit_window_sec"]
    with _lock:
        dq = _events.setdefault(site, deque())
        dq.append(now)
        while dq and now - dq[0] > win:
            dq.popleft()


def _count(site: str, now: float) -> int:
    dq = _events.get(site)
    if not dq:
        return 0
    win = _load_cfg()["ratelimit_window_sec"]
    while dq and now - dq[0] > win:
        dq.popleft()
    return len(dq)


def should_restart(site: str) -> bool:
    """TIER 1: enough rate-limits to RESTART (wake) the bots on the SAME exit IP
    -- cheap, no VPN disruption, often the rate-limit was transient. Returns
    False once it's time to rotate (tier 2 takes precedence)."""
    if not configured():
        return False
    cfg = _load_cfg()
    now = time.monotonic()
    with _lock:
        if now - _last_restart.get(site, 0.0) < cfg["restart_cooldown_sec"]:
            return False
        n = _count(site, now)
        # if we're already at the rotate threshold (and off cooldown), defer
        if n >= cfg["rotate_threshold"] and now - _last_rotate >= cfg["rotate_cooldown_sec"]:
            return False
        return n >= cfg["restart_threshold"]


def mark_restart(site: str) -> None:
    """Record a tier-1 restart. Events are deliberately NOT cleared, so if the
    restart doesn't help they keep accumulating toward the rotate threshold."""
    with _lock:
        _last_restart[site] = time.monotonic()


def should_rotate(site: str) -> bool:
    """TIER 2: the same-IP restart didn't help (events kept climbing) -- ROTATE
    the Mullvad exit IP."""
    if not configured():
        return False
    cfg = _load_cfg()
    now = time.monotonic()
    with _lock:
        if now - _last_rotate < cfg["rotate_cooldown_sec"]:
            return False
        return _count(site, now) >= cfg["rotate_threshold"]


def rotate(reason: str = "", log: Optional[Callable[[str], None]] = None) -> Optional[str]:
    """Switch to the NEXT configured Mullvad location and reconnect. Returns the
    new location code, or None if unavailable/failed."""
    global _rotate_idx, _last_rotate
    if not configured():
        return None
    cfg = _load_cfg()
    locs = cfg["rotate_locations"]
    # Arm the ride-through grace BEFORE we drop the tunnel, so every in-flight
    # recording tolerates the whole disconnect->reconnect gap (cover the connect
    # wait + a settle buffer). Without this, the per-downloader stall watchdogs
    # kill ffmpeg mid-gap and the bot starts a new file.
    _arm_grace(int(cfg.get("connect_wait_sec", 40)) + 30)
    with _lock:
        loc = locs[_rotate_idx % len(locs)]
        _rotate_idx += 1
        _last_rotate = time.monotonic()
        _events.clear()
    # location may be "nl" or "nl ams" (country [city [host]])
    parts = str(loc).split()
    _run(["relay", "set", "location", *parts], timeout=30)
    _run(["connect"], timeout=15)
    deadline = time.time() + int(cfg.get("connect_wait_sec", 40))
    new_ok = False
    while time.time() < deadline:
        if "Connected" in status_text():
            new_ok = True
            break
        time.sleep(2)
    # Extend the grace a little past "Connected" so routing/DNS settle and
    # ffmpeg has reconnected before the stall detectors re-arm.
    _arm_grace(25)
    if log:
        try:
            log(f"[vpn] rotated Mullvad exit -> '{loc}' "
                f"({'connected' if new_ok else 'reconnecting'}){' :: ' + reason if reason else ''}")
        except Exception:
            pass
    return loc
