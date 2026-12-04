# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller spec for Trove — self-contained Windows build.

Run via packaging/build.ps1 (which fetches ffmpeg/aria2c into packaging/bin
first), or directly:

    pyinstaller packaging/trove.spec --noconfirm \
        --distpath packaging/dist --workpath packaging/build

Design notes
------------
* One-folder (onedir) build: dist/Trove/Trove.exe + dist/Trove/_internal/.
  Faster start and far fewer AV false-positives than a one-file build, and the
  bundled ffmpeg/aria2c sit on disk as normal binaries.

* The live backend (live_backend/, i.e. the vendored StreaMonitor fork) is
  shipped as a DATA TREE, not frozen as modules. The recorder imports it at
  runtime by inserting its folder onto sys.path (live_recording.py), and its
  config.py reads files by relative path. Freezing it would put a FrozenImporter
  copy ahead of the on-disk one and break those assumptions, so we deliberately
  keep it on disk and instead collect the third-party packages that only the
  backend imports (bs4, m3u8, websocket, curl_cffi, patchright, ...).

* User runtime files (config.json, cookies, keys, recordings, logs) are NEVER
  bundled — they live under %APPDATA%\\Trove at runtime (see packaging/trove_app.py).
"""
import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules

# ``SPECPATH`` is injected by PyInstaller; fall back to CWD when linting.
_HERE = Path(globals().get("SPECPATH", os.getcwd())).resolve()
REPO = _HERE.parent

binaries = []
datas = []
hiddenimports = []


def _add(pkg, *, data=True, bins=True, submods=True):
    """Best-effort collect a package; tolerate optional ones being absent."""
    try:
        d, b, h = collect_all(pkg)
        if data:
            datas.extend(d)
        if bins:
            binaries.extend(b)
        if submods:
            hiddenimports.extend(h)
        return True
    except Exception as exc:  # optional dep not installed in this build env
        print(f"[trove.spec] skip optional package {pkg!r}: {exc}")
        return False


# ── Third-party packages the recorder and the vendored backend import ─────────
# collect_all pulls code + data + dynamically-imported submodules. yt_dlp and
# cloudscraper in particular load extractors/handlers lazily, so a plain import
# scan misses them.
for pkg in ("yt_dlp", "cloudscraper", "curl_cffi", "certifi", "charset_normalizer",
            "m3u8", "bs4", "soupsieve", "websocket", "flask", "werkzeug", "jinja2",
            "click", "rich", "psutil", "cryptography", "nacl", "colorama",
            "termcolor", "terminaltables", "filelock", "requests", "urllib3"):
    _add(pkg)

# Optional packages — bundled when present, degraded gracefully when not.
#   patchright / playwright : the Cloudflare-browser fleet (browser binaries are
#                             fetched into %APPDATA%\\Trove\\browsers at runtime).
#   zmq                     : StreaMonitor's optional ZMQ control channel.
#   browser_cookie3         : optional "import cookies from browser" helper.
for pkg in ("patchright", "playwright", "zmq", "browser_cookie3"):
    _add(pkg)

# First-party modules that are imported lazily (inside functions) and so might
# be missed by the static analysis of the entrypoint.
hiddenimports += [
    "webui", "live_recording", "live_history", "universal_downloader",
    "custom_scrapers", "embed_extractors", "progress_tracker", "site_health",
    "disk_manager", "secret_store", "video_repair", "dedupe", "tor_helper",
    "trove_license", "_patchright_setup",
]

# ── Bundled data ──────────────────────────────────────────────────────────────
# Vendored live backend (StreaMonitor fork) — on-disk tree, see notes above.
datas += [(str(REPO / "live_backend"), "live_backend")]
# trove_license ships a BIP39 wordlist + the license service PUBLIC key
# (verify-only; NOT a secret). mnemonic.py/tokens.py read them via __file__.
datas += [(str(REPO / "trove_license" / "data"), "trove_license/data")]
# Read-only app resources loaded from SCRIPT_DIR.
for name in ("sites.json", "config.example.json", "site_proxies.example.json",
             "vpn_config.example.json"):
    p = REPO / name
    if p.exists():
        datas.append((str(p), "."))

# ffmpeg / aria2c — fetched by build.ps1 into packaging/bin before the build.
_bindir = _HERE / "bin"
if _bindir.exists():
    for exe in _bindir.glob("*.exe"):
        binaries.append((str(exe), "bin"))
else:
    print("[trove.spec] WARNING: packaging/bin not found — ffmpeg/aria2c will be "
          "MISSING from the build. Run build.ps1 (it fetches them) or populate "
          "packaging/bin manually.")

block_cipher = None

a = Analysis(
    [str(_HERE / "trove_app.py")],
    pathex=[str(REPO)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # license_service/ is the SERVER — never ship it in the client app.
    excludes=["license_service", "tkinter", "pytest", "alembic", "sqlalchemy",
              "fastapi", "pydantic", "psycopg", "uvicorn"],
    noarchive=False,
    cipher=block_cipher,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Trove",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,            # keep a console in early unsigned builds for diagnostics
    disable_windowed_traceback=False,
    icon=str(_HERE / "trove.ico") if (_HERE / "trove.ico").exists() else None,
    version=str(_HERE / "version_info.txt") if (_HERE / "version_info.txt").exists() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Trove",
)
