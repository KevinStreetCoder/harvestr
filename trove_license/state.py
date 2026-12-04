"""Where the local account + cached entitlement state lives on disk.

Deliberately kept **out of the recorder's ``config.json``** (spec §4, §9.1):
``config.json`` is edited and read back through the web UI, so anything in it is
one screenshot or bug-report paste away from leaking. This state file holds the
account's root entropy -- i.e. full control of the account -- so it gets its own
file in a per-user app-data directory with owner-only permissions.

Resolution order for the directory:

1. ``$TROVE_STATE_DIR`` if set (tests and packaged builds use this).
2. ``%APPDATA%\\Trove`` on Windows.
3. ``$XDG_CONFIG_HOME/trove`` or ``~/.config/trove`` elsewhere.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any, Dict

STATE_FILENAME = "account.json"


def state_dir() -> Path:
    """Return (creating if needed) the directory holding Trove account state."""
    override = os.environ.get("TROVE_STATE_DIR")
    if override:
        base = Path(override)
    elif os.name == "nt":
        appdata = os.environ.get("APPDATA") or str(Path.home())
        base = Path(appdata) / "Trove"
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        base = (Path(xdg) if xdg else Path.home() / ".config") / "trove"
    base.mkdir(parents=True, exist_ok=True)
    return base


def state_path() -> Path:
    """Full path to the account state file."""
    return state_dir() / STATE_FILENAME


def load_state() -> Dict[str, Any]:
    """Load the state dict, or ``{}`` if no state file exists yet."""
    path = state_path()
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(data: Dict[str, Any]) -> None:
    """Atomically write ``data`` as JSON with owner-only (0600) permissions."""
    path = state_path()
    directory = path.parent
    fd, tmp_name = tempfile.mkstemp(dir=str(directory), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
        try:
            os.chmod(tmp_name, stat.S_IRUSR | stat.S_IWUSR)  # 0600 (best effort on Windows)
        except OSError:
            pass
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.remove(tmp_name)
