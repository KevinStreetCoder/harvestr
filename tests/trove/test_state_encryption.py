"""Opt-in encryption-at-rest for the on-device account (spec §6.2).

Pure crypto + filesystem (no Postgres, no network), so these RUN locally. They
prove: the default stays plaintext; opt-in sealing removes the plaintext key;
a locked state raises StateLocked and never auto-creates over the encrypted
account; passphrase (arg or env) unlocks; wrong passphrase fails closed; and the
recovery phrase remains the ultimate recovery path.
"""
from __future__ import annotations

import pytest

from trove_license import vault
from trove_license.account import Account, StateLocked
from trove_license import state as state_mod

PW = "correct horse battery staple"


def _read_raw():
    return state_mod.load_state().get("account") or {}


def test_vault_roundtrip_and_wrong_passphrase():
    blob = vault.seal(b"super secret entropy bytes", PW)
    assert blob["kdf"] == "scrypt" and blob.get("ct") and blob.get("salt")
    assert vault.open_blob(blob, PW) == b"super secret entropy bytes"
    with pytest.raises(vault.BadPassphrase):
        vault.open_blob(blob, "wrong passphrase")


def test_vault_detects_tampering():
    blob = vault.seal(b"xyz", PW)
    blob["ct"] = blob["ct"][:-2] + ("AA" if not blob["ct"].endswith("AA") else "BB")
    with pytest.raises(vault.BadPassphrase):
        vault.open_blob(blob, PW)


def test_default_is_plaintext(state_dir):
    acct = Account.load_or_create()
    assert not Account.is_encrypted()
    raw = _read_raw()
    assert raw.get("entropy") and not raw.get("entropy_enc")
    # load with no passphrase works and matches
    again = Account.load()
    assert again is not None and again.account_id == acct.account_id


def test_encrypt_at_rest_removes_plaintext(state_dir):
    acct = Account.load_or_create()
    aid, ent = acct.account_id, acct.entropy
    acct.encrypt_at_rest(PW)
    assert Account.is_encrypted()
    raw = _read_raw()
    assert raw.get("entropy_enc") and not raw.get("entropy")  # no plaintext key at rest
    # unlock with the passphrase reproduces the exact same account
    opened = Account.load(PW)
    assert opened.account_id == aid and opened.entropy == ent and opened.passphrase == PW


def test_locked_raises_and_never_creates(state_dir):
    Account.load_or_create()
    Account.load().encrypt_at_rest(PW)
    before = _read_raw()
    with pytest.raises(StateLocked):
        Account.load()                 # no passphrase -> locked
    with pytest.raises(StateLocked):
        Account.load_or_create()       # must NOT create a new account
    assert _read_raw() == before       # state untouched (encrypted account intact)


def test_env_passphrase_unlocks(state_dir, monkeypatch):
    Account.load_or_create().encrypt_at_rest(PW)
    monkeypatch.setenv("TROVE_STATE_PASSPHRASE", PW)
    acct = Account.load()              # headless unlock via env
    assert acct is not None and acct.passphrase == PW


def test_wrong_passphrase_fails_closed(state_dir):
    Account.load_or_create().encrypt_at_rest(PW)
    with pytest.raises(vault.BadPassphrase):
        Account.load("nope")


def test_decrypt_at_rest_restores_plaintext(state_dir):
    acct = Account.load_or_create()
    aid = acct.account_id
    acct.encrypt_at_rest(PW)
    opened = Account.load(PW)
    opened.decrypt_at_rest()
    assert not Account.is_encrypted()
    again = Account.load()             # no passphrase needed again
    assert again is not None and again.account_id == aid


def test_recovery_phrase_still_recovers_when_encrypted(state_dir):
    acct = Account.load_or_create()
    phrase = acct.recovery_phrase
    acct.encrypt_at_rest(PW)
    # The 24 words rebuild the account regardless of the at-rest passphrase.
    recovered = Account.from_recovery_phrase(phrase)
    assert recovered.account_id == acct.account_id
    # and it can be re-sealed under a new passphrase
    recovered.encrypt_at_rest("a different passphrase")
    assert Account.load("a different passphrase").account_id == acct.account_id
