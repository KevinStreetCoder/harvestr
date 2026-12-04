"""Anonymous, on-device user preferences (spec §4 — "maintain user preferences").

Preferences let the account feel personal (theme, default quality, notifications,
tracked-list view options, ...) **without ever telling the server who the user
is**. They live in the same local state file as the account (:mod:`state`),
never leave the machine, and are never sent to the license service — so they add
no PII to the zero-PII store.

They are keyed under the account id, so one device can hold more than one
anonymous account's preferences, and switching/recovering an account keeps them
separate. They are NOT derivable from the recovery phrase: recovering an account
on a fresh device starts from defaults (and can be re-set there).

Clean API::

    prefs = Preferences.load(account)      # or Preferences.load_for(account_id)
    prefs.get("theme")                     # -> "system"
    prefs.set("theme", "dark")             # persisted immediately
    prefs.update({"default_quality": "source", "notify_on_finish": True})
    prefs.all()                            # defaults merged with overrides
    prefs.reset()                          # back to defaults
"""

from __future__ import annotations

import copy
from typing import Any, Dict, Optional

from . import state

# Product defaults. Keep these UI/recorder-oriented and non-identifying.
DEFAULTS: Dict[str, Any] = {
    "theme": "system",            # system | light | dark
    "default_quality": "source",  # source | high | medium | low
    "notify_on_finish": True,     # local notification when a capture completes
    "auto_record_on_live": True,  # start recording a tracked model when it goes live
    "library_sort": "date_desc",  # default sort for the library/my-models views
    "library_view": "table",      # table | grid
    "concurrency_hint": 3,        # user's preferred parallel captures (advisory)
}

_STATE_KEY = "preferences"  # maps account_id -> {overrides}


def _valid_key(key: str) -> None:
    if key not in DEFAULTS:
        raise KeyError(f"unknown preference {key!r}; known: {sorted(DEFAULTS)}")


class Preferences:
    """Per-account preference overrides, merged over :data:`DEFAULTS`."""

    def __init__(self, account_id: str, overrides: Optional[Dict[str, Any]] = None) -> None:
        self.account_id = account_id
        self._overrides: Dict[str, Any] = dict(overrides or {})

    # --- construction ------------------------------------------------------

    @classmethod
    def load_for(cls, account_id: str) -> "Preferences":
        data = state.load_state()
        store = data.get(_STATE_KEY, {})
        return cls(account_id, store.get(account_id, {}))

    @classmethod
    def load(cls, account) -> "Preferences":
        """Convenience: load for a :class:`trove_license.account.Account`."""
        return cls.load_for(account.account_id)

    # --- access ------------------------------------------------------------

    def all(self) -> Dict[str, Any]:
        """Effective preferences: defaults with this account's overrides applied."""
        merged = copy.deepcopy(DEFAULTS)
        merged.update(self._overrides)
        return merged

    def get(self, key: str, default: Any = None) -> Any:
        _valid_key(key)
        return self._overrides.get(key, DEFAULTS[key] if default is None else default)

    # --- mutation (persists immediately) ----------------------------------

    def set(self, key: str, value: Any) -> None:
        _valid_key(key)
        self._overrides[key] = value
        self._save()

    def update(self, values: Dict[str, Any]) -> None:
        for k in values:
            _valid_key(k)
        self._overrides.update(values)
        self._save()

    def reset(self, key: Optional[str] = None) -> None:
        """Reset one key (or all, if ``key`` is None) back to the default."""
        if key is None:
            self._overrides.clear()
        else:
            _valid_key(key)
            self._overrides.pop(key, None)
        self._save()

    def _save(self) -> None:
        data = state.load_state()
        store = data.get(_STATE_KEY, {})
        if self._overrides:
            store[self.account_id] = self._overrides
        else:
            store.pop(self.account_id, None)
        data[_STATE_KEY] = store
        state.save_state(data)
