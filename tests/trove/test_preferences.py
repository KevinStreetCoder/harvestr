"""Anonymous on-device user preferences."""

from __future__ import annotations

import json

import pytest

from trove_license import state
from trove_license.account import Account
from trove_license.preferences import DEFAULTS, Preferences


def test_defaults_when_unset(state_dir):
    acct = Account.load_or_create()
    p = Preferences.load(acct)
    assert p.all() == DEFAULTS
    assert p.get("theme") == "system"


def test_set_persists_across_reload(state_dir):
    acct = Account.load_or_create()
    Preferences.load(acct).set("theme", "dark")
    assert Preferences.load(acct).get("theme") == "dark"
    # other keys still default
    assert Preferences.load(acct).get("default_quality") == DEFAULTS["default_quality"]


def test_update_and_reset(state_dir):
    acct = Account.load_or_create()
    p = Preferences.load(acct)
    p.update({"default_quality": "medium", "notify_on_finish": False})
    reloaded = Preferences.load(acct)
    assert reloaded.get("default_quality") == "medium"
    assert reloaded.get("notify_on_finish") is False
    reloaded.reset("default_quality")
    assert Preferences.load(acct).get("default_quality") == DEFAULTS["default_quality"]
    Preferences.load(acct).reset()  # clear all
    assert Preferences.load(acct).all() == DEFAULTS


def test_unknown_key_rejected(state_dir):
    acct = Account.load_or_create()
    p = Preferences.load(acct)
    with pytest.raises(KeyError):
        p.set("not_a_pref", 1)
    with pytest.raises(KeyError):
        p.get("not_a_pref")


def test_per_account_isolation(state_dir):
    a = Account.generate(); a.save()
    b = Account.generate(); b.save()
    Preferences.load(a).set("theme", "light")
    assert Preferences.load(a).get("theme") == "light"
    assert Preferences.load(b).get("theme") == "system"  # untouched


def test_preferences_stay_local_in_state_file(state_dir):
    acct = Account.load_or_create()
    Preferences.load(acct).set("theme", "dark")
    # Lives in the local account state file only (never sent to the server).
    data = json.loads(state.state_path().read_text(encoding="utf-8"))
    assert "preferences" in data
    assert data["preferences"][acct.account_id]["theme"] == "dark"
