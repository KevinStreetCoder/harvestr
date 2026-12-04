"""
Trove — packaged launcher (PyInstaller entrypoint).

This is a *thin* shim around the existing recorder (``webui.py``). It does not
change how the recorder records; it only wires up the environment so the
frozen, self-contained build finds its bundled binaries and keeps the user's
runtime files (config, recordings, logs, keys) OUT of the read-only app
bundle. It then starts the local dashboard on 127.0.0.1 and opens the browser,
exactly like ``start-harvestr.bat`` does in a source checkout.

Everything below is driven through environment variables that the recorder
*already* honours, so no recorder code had to change:

  * ``TROVE_HOME``            -> writable per-user data dir (webui.py)
  * ``HARVESTR_STREAMONITOR`` -> vendored live backend location (live_recording.py)
  * ``STRMNTR_CONFIG_PATH``   -> writable live-model list (streamonitor/config.py)
  * ``STRMNTR_FFMPEG_PATH``   -> bundled ffmpeg for the live recorder (parameters.py)
  * ``HARVESTR_LIVE_DEFAULT`` -> default recordings dir (live_recording.py)
  * ``PATH``                  -> bundled ffmpeg/aria2c first (universal_downloader.py)
"""
from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path


def _resource_base() -> Path:
    """Directory that holds bundled, read-only resources (live_backend, bin, ...)."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    # Running from source (python packaging/trove_app.py): resources are the repo root.
    return Path(__file__).resolve().parent.parent


def _trove_home() -> Path:
    override = os.environ.get("TROVE_HOME")
    if override:
        return Path(override)
    appdata = os.environ.get("APPDATA") or str(Path.home())
    return Path(appdata) / "Trove"


def _setup_environment() -> Path:
    base = _resource_base()
    home = _trove_home()
    home.mkdir(parents=True, exist_ok=True)

    # Writable data dir for webui.py (config.json, downloads/, logs, vpn config...).
    os.environ.setdefault("TROVE_HOME", str(home))

    # Vendored StreaMonitor backend ships inside the bundle (read-only). Point the
    # recorder straight at it so it never falls back to scanning C:\F\StreaMonitor.
    live_backend = base / "live_backend"
    if live_backend.exists():
        os.environ.setdefault("HARVESTR_STREAMONITOR", str(live_backend))

    # StreaMonitor's own config.json (the tracked-model list) must be writable, so
    # it lives under Trove home, NOT inside the read-only bundle. Setting it here
    # wins over live_recording.py's fallback (which would try to write into the
    # bundle). Kept distinct from webui's config.json: different schema (a list).
    os.environ.setdefault("STRMNTR_CONFIG_PATH", str(home / "live_models.json"))

    # Default recordings location — the user can still override in the dashboard.
    os.environ.setdefault("HARVESTR_LIVE_DEFAULT", str(home / "Recordings"))

    # Keep rotated logs out of the bundle too.
    os.environ.setdefault("HARVESTR_LOG_DIR", str(home / "logs"))

    # Bundled ffmpeg / aria2c. Prepend the bundle's bin dir to PATH so the
    # shutil.which() lookups in universal_downloader.py resolve to our copies,
    # and point the live recorder's ffmpeg explicitly.
    bindir = base / "bin"
    if bindir.exists():
        os.environ["PATH"] = str(bindir) + os.pathsep + os.environ.get("PATH", "")
        ffmpeg = bindir / "ffmpeg.exe"
        if ffmpeg.exists():
            os.environ.setdefault("STRMNTR_FFMPEG_PATH", str(ffmpeg))

    # Persist the Cloudflare-browser (patchright/playwright) download under Trove
    # home so it survives app upgrades and isn't written into the bundle.
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(home / "browsers"))
    os.environ.setdefault("PATCHRIGHT_BROWSERS_PATH", str(home / "browsers"))

    return home


def _port_is_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host if host != "0.0.0.0" else "127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _open_browser_when_ready(host: str, port: int) -> None:
    url_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    url = f"http://{url_host}:{port}"
    for _ in range(120):  # up to ~60s for Flask to bind
        if _port_is_open(url_host, port):
            break
        time.sleep(0.5)
    try:
        webbrowser.open(url)
    except Exception:
        pass


def main() -> int:
    ap = argparse.ArgumentParser(prog="Trove", description="Trove self-hosted recorder")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=7860)
    ap.add_argument("--no-browser", action="store_true",
                    help="do not open the dashboard in a browser on start")
    args = ap.parse_args()

    _setup_environment()

    # Single-instance guard (mirrors start-harvestr.bat): two copies would both
    # restore the tracked fleet and corrupt shared state. If the port is already
    # serving, just surface the running dashboard and exit cleanly.
    if _port_is_open(args.host, args.port):
        if not args.no_browser:
            _open_browser_when_ready(args.host, args.port)
        print(f"Trove is already running at http://127.0.0.1:{args.port}")
        return 0

    if not args.no_browser:
        threading.Thread(target=_open_browser_when_ready,
                         args=(args.host, args.port), daemon=True).start()

    # Import AFTER the environment is wired up: webui.py reads these paths at
    # import time. Hand our parsed host/port to webui.main() via argv.
    sys.argv = [sys.argv[0], "--host", args.host, "--port", str(args.port)]
    import webui  # noqa: E402  (deliberate late import)
    webui.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
