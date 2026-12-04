"""Recovery phrase + anonymous account derivation."""

from __future__ import annotations

import os

import pytest

from trove_license import mnemonic
from trove_license.account import Account, _derive_account_id


def test_phrase_roundtrip_all_sizes():
    for nbytes in (16, 20, 24, 28, 32):
        entropy = os.urandom(nbytes)
        phrase = mnemonic.entropy_to_phrase(entropy)
        assert mnemonic.phrase_to_entropy(phrase) == entropy


def test_default_phrase_is_24_words():
    phrase = mnemonic.entropy_to_phrase(os.urandom(32))
    assert len(phrase.split()) == 24


def test_checksum_detects_typo():
    phrase = mnemonic.entropy_to_phrase(os.urandom(32)).split()
    # Swap the first word for a different valid word -> checksum must fail.
    phrase[0] = "zoo" if phrase[0] != "zoo" else "abandon"
    with pytest.raises(ValueError):
        mnemonic.phrase_to_entropy(" ".join(phrase))


def test_unknown_word_rejected():
    with pytest.raises(ValueError):
        mnemonic.phrase_to_entropy("notaword " * 24)


def test_account_is_deterministic_from_phrase():
    acct = Account.generate()
    recovered = Account.from_recovery_phrase(acct.recovery_phrase)
    assert recovered.account_id == acct.account_id
    assert recovered.private_seed == acct.private_seed
    assert recovered.public_key == acct.public_key


def test_account_id_derives_from_public_key():
    acct = Account.generate()
    assert acct.account_id == _derive_account_id(acct.public_key)
    assert len(acct.account_id) == 32  # 128-bit opaque handle


def test_load_or_create_persists_and_reloads(state_dir):
    first = Account.load_or_create()
    second = Account.load_or_create()
    assert first.account_id == second.account_id
    assert first.private_seed == second.private_seed


def test_state_file_not_in_recorder_config(state_dir):
    Account.load_or_create()
    from trove_license import state

    assert state.state_path().name == "account.json"
    assert state.state_path().exists()
    # Never a config.json (the recorder's UI-editable file).
    assert "config.json" not in str(state.state_path())


def test_different_accounts_have_different_ids():
    a, b = Account.generate(), Account.generate()
    assert a.account_id != b.account_id
