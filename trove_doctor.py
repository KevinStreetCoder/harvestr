"""Trove local setup "doctor": detect, auto-install, auto-connect.

One command to get a machine from "fresh checkout" to "recorder authenticated
against its anonymous Trove account", and to confirm an existing setup still
works. Safe to re-run (idempotent): it never changes an account that already
exists, and only installs Python packages that are actually missing.

What it does, fast and automatically:

1. DETECT    Python version, the Python packages trove_license + the license
             service need, the external binaries the recorder uses (ffmpeg,
             aria2c), whether the license service (:8900) and recorder (:7860)
             are reachable, and whether this device already holds an account.
2. INSTALL   pip-installs any missing Python package into the current
             interpreter (printing exactly what it runs). Non-pip binaries
             (ffmpeg / aria2c) are reported with how to get them, never
             silently skipped.
3. CONNECT   Loads or creates the anonymous on-device account and runs the
             signed ``GET /account/overview`` handshake via
             ``trove_link.get_link().connect()``, then confirms the link is
             authenticated and tier + quota came back.

Output is masked: never the full account id, never the recovery phrase.

Exit code is ``0`` only when every required check passed; otherwise non-zero,
after printing a compact summary of what is wrong and how to fix it.

Usage::

    python -m trove_doctor            # or: python trove_doctor.py
    trove-setup.bat                   # Windows convenience wrapper

Environment (all optional, same as trove_link):
    TROVE_LICENSE_URL   license service base URL (default http://127.0.0.1:8900)
    TROVE_RECORDER_URL  recorder base URL        (default http://127.0.0.1:7860)
    TROVE_STATE_DIR     where the on-device account lives
    TROVE_NO_INSTALL=1  detect only, never pip-install (dry run)
"""

from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import sys
import urllib.request
from typing import List, Optional, Tuple

DEFAULT_LICENSE_URL = os.environ.get("TROVE_LICENSE_URL", "http://127.0.0.1:8900").rstrip("/")
DEFAULT_RECORDER_URL = os.environ.get("TROVE_RECORDER_URL", "http://127.0.0.1:7860").rstrip("/")

MIN_PYTHON = (3, 9)

# import name -> pip requirement. These are what trove_license, the license
# service, and the recorder link actually need to authenticate end to end.
REQUIRED_PACKAGES = {
    "requests": "requests",
    "cryptography": "cryptography",
    "sqlalchemy": "SQLAlchemy",
    "fastapi": "fastapi",
    "pydantic": "pydantic",
    "uvicorn": "uvicorn",
}

# External binaries the recorder relies on. Missing ones are a warning, not a
# hard failure: the account link authenticates without them, but recording and
# downloads need them, so we always say how to get them.
EXTERNAL_BINARIES = {
    "ffmpeg": "https://www.gyan.dev/ffmpeg/builds/ (add bin/ to PATH)",
    "aria2c": "https://github.com/aria2/aria2/releases (add to PATH)",
}


# ── tiny ANSI + result helpers (no third-party deps) ─────────────────────────

_USE_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _USE_COLOR else text


def _ok(msg: str) -> None:
    print(f"  {_c('32', 'OK')}    {msg}")


def _warn(msg: str) -> None:
    print(f"  {_c('33', 'WARN')}  {msg}")


def _fail(msg: str) -> None:
    print(f"  {_c('31', 'FAIL')}  {msg}")


def _info(msg: str) -> None:
    print(f"  {_c('90', '..')}    {msg}")


def _head(msg: str) -> None:
    print("\n" + _c("1", msg))


class Report:
    """Collects failures and warnings so we can summarise + set the exit code."""

    def __init__(self) -> None:
        self.failures: List[str] = []
        self.warnings: List[str] = []

    def fail(self, msg: str, fix: str = "") -> None:
        _fail(msg + (f"  -> {fix}" if fix else ""))
        self.failures.append(msg)

    def warn(self, msg: str, fix: str = "") -> None:
        _warn(msg + (f"  -> {fix}" if fix else ""))
        self.warnings.append(msg)


# ── checks ───────────────────────────────────────────────────────────────────

def check_python(rep: Report) -> None:
    _head("1. Python runtime")
    v = sys.version_info
    where = sys.executable
    if (v.major, v.minor) >= MIN_PYTHON:
        _ok(f"Python {v.major}.{v.minor}.{v.micro} ({where})")
    else:
        rep.fail(
            f"Python {v.major}.{v.minor} is too old (need {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+)",
            "install a newer Python and re-run",
        )


def _import_ok(mod: str) -> bool:
    try:
        importlib.import_module(mod)
        return True
    except Exception:
        return False


def check_and_install_packages(rep: Report) -> None:
    _head("2. Python packages")
    missing: List[Tuple[str, str]] = []
    for mod, pip_name in REQUIRED_PACKAGES.items():
        if _import_ok(mod):
            _ok(f"{mod}")
        else:
            _info(f"{mod} not found")
            missing.append((mod, pip_name))

    if not missing:
        return

    if os.environ.get("TROVE_NO_INSTALL") in ("1", "true", "yes", "on"):
        for mod, pip_name in missing:
            rep.fail(f"{mod} missing (install disabled)", f"pip install {pip_name}")
        return

    pip_names = [p for _, p in missing]
    cmd = [sys.executable, "-m", "pip", "install", *pip_names]
    print("  " + _c("36", "running: " + " ".join(cmd)))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    except Exception as exc:  # noqa: BLE001
        rep.fail(f"pip could not run: {exc!r}", "install the packages manually")
        return
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-4:]
        for line in tail:
            _info(line)
        rep.fail("pip install failed", "check the output above and install manually")
        return

    # Re-verify after install so the summary is honest.
    importlib.invalidate_caches()
    for mod, pip_name in missing:
        if _import_ok(mod):
            _ok(f"{mod} installed")
        else:
            rep.fail(f"{mod} still not importable after install", f"pip install {pip_name}")


def check_binaries(rep: Report) -> None:
    _head("3. External tools (recorder)")
    for name, how in EXTERNAL_BINARIES.items():
        path = shutil.which(name)
        if path:
            _ok(f"{name} ({path})")
        else:
            rep.warn(f"{name} not on PATH", how)


def _http_reachable(url: str, timeout: float = 5.0) -> Tuple[bool, str]:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (local only)
            return True, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:  # reachable, just not 200
        return True, f"HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001
        return False, repr(exc)


def check_services(rep: Report) -> None:
    _head("4. Local services")
    ok8900, detail8900 = _http_reachable(DEFAULT_LICENSE_URL + "/")
    if ok8900:
        _ok(f"license service reachable at {DEFAULT_LICENSE_URL} ({detail8900})")
    else:
        rep.fail(
            f"license service not reachable at {DEFAULT_LICENSE_URL}",
            "start it (uvicorn license_service.app:create_app --factory --port 8900)",
        )

    ok7860, detail7860 = _http_reachable(DEFAULT_RECORDER_URL + "/api/trove/status")
    if ok7860:
        _ok(f"recorder reachable at {DEFAULT_RECORDER_URL} ({detail7860})")
    else:
        rep.warn(
            f"recorder not reachable at {DEFAULT_RECORDER_URL}",
            "start it (start-harvestr.bat) if you want the recorder running too",
        )


def check_account_and_connect(rep: Report) -> None:
    _head("5. Anonymous account + authenticated link")
    try:
        import trove_link  # noqa: WPS433 (lazy so step 2 can install deps first)
        from trove_license.account import Account
    except Exception as exc:  # noqa: BLE001
        rep.fail(f"cannot import the Trove link layer: {exc!r}",
                 "ensure step 2 installed the packages, then re-run")
        return

    existing = None
    try:
        existing = Account.load()
    except Exception as exc:  # noqa: BLE001
        _info(f"could not read existing account state: {exc!r}")
    if existing is not None:
        _ok(f"on-device account present: {trove_link.mask_account_id(existing.account_id)}")
    else:
        _info("no account on this device yet, one will be created on connect")

    link = trove_link.get_link()
    if not link.available:
        rep.fail(f"account link unavailable: {link.last_error}",
                 "see the error above")
        return

    status = link.connect()  # creates-or-loads the account, signs /account/overview
    masked = status.get("account_masked")
    if masked:
        _ok(f"account id (masked): {masked}")

    if status.get("connected"):
        tier = status.get("tier") or "unknown"
        paid = status.get("paid")
        _ok(f"authenticated handshake succeeded, tier={tier} paid={bool(paid)}")
        if paid:
            _ok("paid account: unlimited recording")
        else:
            rem = status.get("free_remaining")
            lim = status.get("free_limit")
            if rem is not None and lim is not None:
                _ok(f"free quota: {rem}/{lim} sessions left in the rolling window")
            else:
                _info("free tier, quota snapshot not returned (non-fatal)")
    else:
        rep.fail(
            f"authenticated handshake did not connect: {status.get('last_error')}",
            "confirm the license service on :8900 is up and re-run",
        )


# ── entrypoint ───────────────────────────────────────────────────────────────

def main(argv: Optional[List[str]] = None) -> int:
    # The masked id uses a real ellipsis; make sure a Windows console renders it
    # instead of mojibake. Best effort, never fatal.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass

    print(_c("1", "Trove setup doctor"))
    print(_c("90", f"  license: {DEFAULT_LICENSE_URL}   recorder: {DEFAULT_RECORDER_URL}"))

    rep = Report()
    check_python(rep)
    check_and_install_packages(rep)
    check_binaries(rep)
    check_services(rep)
    check_account_and_connect(rep)

    _head("Summary")
    if not rep.failures and not rep.warnings:
        print("  " + _c("32", "All checks passed. Trove is set up and authenticated."))
        return 0
    if not rep.failures:
        print("  " + _c("32", "Ready.") + f" {len(rep.warnings)} warning(s), nothing blocking.")
        for w in rep.warnings:
            _warn(w)
        return 0
    print("  " + _c("31", f"{len(rep.failures)} problem(s) must be fixed")
          + (f", {len(rep.warnings)} warning(s)" if rep.warnings else "") + ":")
    for f in rep.failures:
        _fail(f)
    for w in rep.warnings:
        _warn(w)
    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\naborted")
        raise SystemExit(130)
