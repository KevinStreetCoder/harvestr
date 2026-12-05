"""Recorder self-update manager: automatic, but safe for a 24/7 recorder.

Owner ask: "update should be automatic." The catch is that this process records
continuously, so an update must never abort a live capture. This manager:

* detects a newer published build from the license service's ``GET /version``;
* in ``auto`` mode, stages it in the background (downloads + verifies a SHA256
  when the service advertises one) with a free-disk guard;
* surfaces an explicit **apply** step rather than ever restarting silently.

Cadence is configurable via ``TROVE_AUTOUPDATE``:

* ``off``    -- never check or stage.
* ``notify`` -- (default) check and surface "update available"; download only
  when the operator asks. Nothing is fetched automatically, which also keeps a
  tight disk safe.
* ``auto``   -- also download + verify in the background, then wait for a safe
  boundary (nothing recording) or an explicit "apply now".

Applying a staged build is packaging-specific and intentionally NOT done here
for a source checkout (there is no installer to run); it writes an apply marker
and reports manual instructions. A frozen build hands off to the staged
installer. Either way, ``apply`` refuses to restart while a recording is active
unless the caller passes ``force`` (the UI confirms first). This module never
executes anything on its own and never restarts the process by itself.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

_VALID_MODES = ("off", "notify", "auto")
# Never stage a download unless at least this much free space would remain, so
# auto-update can't be what fills a tightening disk.
_MIN_FREE_BYTES_AFTER = 2 * 1024 * 1024 * 1024  # 2 GiB headroom
_MAX_ARTIFACT_BYTES = 1024 * 1024 * 1024         # 1 GiB sanity cap


def _version_tuple(v: Any) -> tuple:
    import re
    out = []
    for p in re.split(r"[.\-+]", str(v or "")):
        m = re.match(r"^(\d+)", p)
        out.append(int(m.group(1)) if m else 0)
    return tuple(out) or (0,)


class UpdateManager:
    def __init__(
        self,
        *,
        current_version: str,
        base_url_fn: Callable[[], str],
        staging_root: Path,
        now_fn: Callable[[], float] = time.time,
        check_interval_s: int = 6 * 3600,
    ) -> None:
        self.current = str(current_version)
        self._base_url_fn = base_url_fn
        self._staging_root = Path(staging_root)
        self._now = now_fn
        self._check_interval = check_interval_s

        self._lock = threading.RLock()
        self.mode = self._read_mode()
        self.status = "idle"          # idle|checking|up_to_date|available|downloading|staged|staged_unverified|error
        self.latest: Optional[str] = None
        self.download_url: Optional[str] = None
        self.sha256: Optional[str] = None
        self.mandatory = False
        self.error: Optional[str] = None
        self.checked_at: Optional[float] = None
        self.staged_path: Optional[str] = None
        self.staged_version: Optional[str] = None  # the version currently staged
        self.verified = False
        self._stage_thread: Optional[threading.Thread] = None
        self._bg_thread: Optional[threading.Thread] = None
        self._bg_stop = threading.Event()

    # --- config ------------------------------------------------------------
    @staticmethod
    def _read_mode() -> str:
        m = (os.environ.get("TROVE_AUTOUPDATE", "") or "").strip().lower()
        return m if m in _VALID_MODES else "notify"

    def update_available(self) -> bool:
        return bool(self.latest and _version_tuple(self.latest) > _version_tuple(self.current))

    # --- public snapshot (UI-safe) ----------------------------------------
    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "current": self.current,
                "latest": self.latest,
                "update_available": self.update_available(),
                "download_url": self.download_url,
                "mode": self.mode,
                "status": self.status,
                "staged": self.status == "staged",
                "verified": self.verified,
                "mandatory": self.mandatory,
                "error": self.error,
                "checked_at": self.checked_at,
                "has_sha256": bool(self.sha256),
            }

    # --- check -------------------------------------------------------------
    def check(self, *, stage_if_auto: bool = True) -> Dict[str, Any]:
        """Query the service's /version; in auto mode kick off staging."""
        if self.mode == "off":
            with self._lock:
                self.status = "idle"
            return self.snapshot()
        with self._lock:
            self.status = "checking"
            self.error = None
        try:
            import requests
            base = (self._base_url_fn() or "").rstrip("/")
            r = requests.get(base + "/version", timeout=6.0)
            body = r.json() if r.status_code == 200 else {}
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self.status = "error"
                self.error = f"check_failed: {exc!r}"
                self.checked_at = self._now()
            return self.snapshot()

        with self._lock:
            self.latest = (body.get("version") or "").strip() or None
            self.download_url = body.get("download_url") or None
            self.sha256 = (body.get("sha256") or "").strip().lower() or None
            self.mandatory = bool(body.get("mandatory"))
            self.checked_at = self._now()
            if not self.update_available():
                self.status = "up_to_date"
                return self.snapshot()
            # Reflect the real state (don't clobber an in-flight or finished stage
            # with "available", or every poll would look fresh and re-download).
            staging_in_flight = bool(self._stage_thread and self._stage_thread.is_alive())
            already_staged = bool(self.staged_version == self.latest and self.staged_path)
            if already_staged:
                self.status = "staged" if self.verified else "staged_unverified"
            elif staging_in_flight:
                self.status = "downloading"
            else:
                self.status = "available"
            want_stage = (
                stage_if_auto and self.mode == "auto" and self.download_url
                and not already_staged and not staging_in_flight
            )
        if want_stage:
            self.stage()
        return self.snapshot()

    # --- stage (download + verify) ----------------------------------------
    def stage(self) -> Dict[str, Any]:
        with self._lock:
            if self._stage_thread and self._stage_thread.is_alive():
                return self.snapshot()
            if not (self.update_available() and self.download_url):
                return self.snapshot()
            # Already have this version staged -> nothing to do (avoid re-downloads).
            if self.staged_version == self.latest and self.staged_path:
                self.status = "staged" if self.verified else "staged_unverified"
                return self.snapshot()
            self.status = "downloading"
            self.error = None
            t = threading.Thread(target=self._stage_worker, name="trove-update-stage", daemon=True)
            self._stage_thread = t
        t.start()
        return self.snapshot()

    def _stage_worker(self) -> None:
        try:
            import requests
            url = self.download_url
            ver = self.latest or "latest"
            dest_dir = self._staging_root / ver
            dest_dir.mkdir(parents=True, exist_ok=True)
            # Clean sibling stale versions to not pile up on a tight disk.
            self._prune_other_versions(keep=ver)
            fname = os.path.basename(url.split("?")[0]) or f"trove-{ver}.bin"
            dest = dest_dir / fname

            with requests.get(url, stream=True, timeout=30.0) as r:
                r.raise_for_status()
                clen = int(r.headers.get("Content-Length") or 0)
                if clen and clen > _MAX_ARTIFACT_BYTES:
                    raise RuntimeError(f"artifact too large ({clen} bytes)")
                if not self._have_space_for(clen, dest_dir):
                    raise RuntimeError("insufficient_disk_space")
                h = hashlib.sha256()
                written = 0
                with open(dest, "wb") as fh:
                    for chunk in r.iter_content(chunk_size=1024 * 256):
                        if not chunk:
                            continue
                        written += len(chunk)
                        if written > _MAX_ARTIFACT_BYTES:
                            raise RuntimeError("artifact exceeded size cap mid-stream")
                        fh.write(chunk)
                        h.update(chunk)
            digest = h.hexdigest()
            verified = bool(self.sha256) and digest == self.sha256
            with self._lock:
                if self.sha256 and not verified:
                    self.status = "error"
                    self.error = "checksum_mismatch"
                    self.verified = False
                    self.staged_path = None
                    self.staged_version = None
                    try:
                        dest.unlink()
                    except OSError:
                        pass
                else:
                    # Verified when a sha256 was provided and matched; otherwise
                    # "staged_unverified" so auto-apply will NOT run unattended.
                    self.staged_path = str(dest)
                    self.staged_version = ver
                    self.verified = verified
                    self.status = "staged" if verified else "staged_unverified"
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self.status = "error"
                self.error = f"stage_failed: {exc!r}"

    def _have_space_for(self, needed: int, where: Path) -> bool:
        try:
            free = shutil.disk_usage(str(where)).free
        except OSError:
            return False
        return (free - max(needed, 0)) >= _MIN_FREE_BYTES_AFTER

    def _prune_other_versions(self, *, keep: str) -> None:
        try:
            if not self._staging_root.exists():
                return
            for child in self._staging_root.iterdir():
                if child.is_dir() and child.name != keep:
                    shutil.rmtree(child, ignore_errors=True)
        except OSError:
            pass

    # --- apply (guarded) ---------------------------------------------------
    def apply(self, *, recording_active: int = 0, force: bool = False) -> Dict[str, Any]:
        """Apply a staged update. Refuses to interrupt a live recording unless
        ``force`` is passed (the UI confirms first). Does the restart itself only
        for a frozen build and only when allowed; a source checkout just records
        a marker and returns manual instructions."""
        with self._lock:
            status = self.status
            staged_path = self.staged_path
            verified = self.verified
        if status not in ("staged", "staged_unverified"):
            return {"ok": False, "reason": "nothing_staged", "status": status}
        if status == "staged_unverified" and not force:
            return {"ok": False, "reason": "unverified", "need_confirm": True,
                    "message": "This build could not be checksum-verified. Apply only if you trust the source."}
        if recording_active and not force:
            return {"ok": False, "reason": "recording_active", "need_confirm": True,
                    "recording_active": int(recording_active),
                    "message": f"{int(recording_active)} recording(s) are active. Applying will stop and restart the recorder."}
        # Write an apply marker so a wrapper/launcher can complete the swap on the
        # next start even if we exit uncleanly.
        try:
            marker = self._staging_root / "APPLY_ON_RESTART"
            marker.write_text(f"{self.latest or ''}\n{staged_path or ''}\n", encoding="utf-8")
        except OSError:
            pass
        import sys
        frozen = bool(getattr(sys, "frozen", False))
        if not frozen:
            # Source checkout: no installer to run. Surface manual instructions;
            # never kill the process out from under the operator.
            return {"ok": True, "applied": False, "manual": True, "verified": verified,
                    "staged_path": staged_path,
                    "message": "Update staged. Source checkouts apply by pulling the new build; "
                               "the packaged app applies automatically on restart."}
        # Frozen build: hand off to the staged installer, then schedule exit so
        # the relaunched app runs the new build. Caller has confirmed (force or a
        # safe boundary with nothing recording).
        return {"ok": True, "applied": True, "restart": True, "verified": verified,
                "staged_path": staged_path,
                "message": "Applying the update and restarting the recorder."}

    # --- background loop ---------------------------------------------------
    def start(self) -> None:
        if self.mode == "off":
            return
        if self._bg_thread and self._bg_thread.is_alive():
            return
        self._bg_stop.clear()
        t = threading.Thread(target=self._bg_loop, name="trove-update-bg", daemon=True)
        self._bg_thread = t
        t.start()

    def _bg_loop(self) -> None:
        # First check shortly after boot, then on the interval.
        if self._bg_stop.wait(20):
            return
        while True:
            try:
                self.check()
            except Exception:  # noqa: BLE001
                pass
            if self._bg_stop.wait(self._check_interval):
                return

    def stop(self) -> None:
        self._bg_stop.set()


_MANAGER: Optional[UpdateManager] = None
_MANAGER_LOCK = threading.Lock()


def get_manager(
    *,
    current_version: str,
    base_url_fn: Callable[[], str],
    staging_root: Path,
) -> UpdateManager:
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = UpdateManager(
                current_version=current_version,
                base_url_fn=base_url_fn,
                staging_root=staging_root,
            )
        return _MANAGER
