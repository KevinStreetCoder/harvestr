"""Stable, privacy-preserving machine fingerprint.

The license service binds a paid entitlement token to one machine (spec §4, §7)
so a single license cannot fan out across many installs. The fingerprint must:

* be **stable** across reboots and app restarts on the same machine,
* reveal **nothing identifying** on its own -- we ship only a salted hash, never
  the raw MAC / CPU / disk ids, and the service stores only this hash.

We gather a few hardware-ish signals, hash them with a domain-separation salt,
and return a short hex digest. Any single signal being unavailable is fine; the
fingerprint degrades gracefully as long as *some* signals are present.
"""

from __future__ import annotations

import hashlib
import platform
import subprocess
import uuid
from functools import lru_cache
from typing import List

_SALT = b"trove-machine-fingerprint-v1"


def _mac() -> str:
    """Primary interface MAC via ``uuid.getnode`` (stable unless spoofed)."""
    node = uuid.getnode()
    # getnode sets the multicast bit when it had to invent a random address;
    # such a value is not stable, so treat it as "no signal".
    if (node >> 40) & 0x1:
        return ""
    return f"{node:012x}"


def _cpu() -> str:
    return "|".join(
        p for p in (platform.machine(), platform.processor()) if p
    )


def _windows_disk_serial() -> str:
    """Best-effort C: volume serial on Windows; empty elsewhere / on failure."""
    if platform.system() != "Windows":
        return ""
    try:
        # `vol` prints the volume serial of the system drive; parse the last line.
        out = subprocess.run(
            ["cmd", "/c", "vol", "C:"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
        for line in out.splitlines():
            line = line.strip()
            if "-" in line and line.split()[-1].count("-") == 1:
                return line.split()[-1]
    except Exception:
        return ""
    return ""


def _signals() -> List[str]:
    return [
        platform.system(),
        platform.node(),  # hostname; hashed, never stored raw
        _cpu(),
        _mac(),
        _windows_disk_serial(),
    ]


@lru_cache(maxsize=1)
def machine_fingerprint() -> str:
    """Return a stable 32-hex-char (128-bit) salted fingerprint for this host."""
    h = hashlib.sha256()
    h.update(_SALT)
    for signal in _signals():
        h.update(b"\x00")
        h.update(signal.encode("utf-8", "replace"))
    return h.hexdigest()[:32]
