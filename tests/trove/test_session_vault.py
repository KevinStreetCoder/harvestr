"""Tests for the Phase 2.1 local session vault (trove_sessions).

Pure-crypto / local-filesystem only -- no Postgres, no network. Reuses the
``state_dir`` + ``account`` fixtures from conftest.py (which point
TROVE_STATE_DIR at a tmp dir), so the vault lands next to a throwaway account.
"""

from __future__ import annotations

import json
import os

import pytest

from trove_sessions import Session, Vault, VaultError, importers
from trove_sessions.vault import derive_vault_key


# --- key derivation --------------------------------------------------------


def test_vault_key_is_deterministic_and_domain_separated():
    entropy = b"\x01" * 16
    k1 = derive_vault_key(entropy)
    k2 = derive_vault_key(entropy)
    assert k1 == k2 and len(k1) == 32
    # Different entropy -> different key.
    assert derive_vault_key(b"\x02" * 16) != k1


def test_vault_key_differs_from_signing_seed():
    """The vault key must never equal the Ed25519 signing seed for the same root."""
    from trove_license.account import _derive_signing_seed

    entropy = os.urandom(16)
    assert derive_vault_key(entropy) != _derive_signing_seed(entropy)


def test_empty_entropy_rejected():
    with pytest.raises(ValueError):
        derive_vault_key(b"")


# --- round-trip ------------------------------------------------------------


def _vault(tmp_path, key=b"K" * 32):
    return Vault(key, path=tmp_path / "vault.enc")


def test_put_get_roundtrip(tmp_path):
    v = _vault(tmp_path)
    s = Session(site="Chaturbate", cookies={"sessionid": "abc123"},
                user_agent="UA/1.0")
    v.put(s)
    got = v.get("Chaturbate")
    assert got is not None
    assert got.cookies == {"sessionid": "abc123"}
    assert got.user_agent == "UA/1.0"


def test_get_is_case_insensitive_and_missing_is_none(tmp_path):
    v = _vault(tmp_path)
    v.put(Session(site="StripChat", cookies={"a": "b"}))
    assert v.get("stripchat") is not None
    assert v.get("CamSoda") is None


def test_put_replaces_same_site_regardless_of_case(tmp_path):
    v = _vault(tmp_path)
    v.put(Session(site="StripChat", cookies={"a": "1"}))
    v.put(Session(site="stripchat", cookies={"a": "2"}))
    assert v.list_sites() == ["StripChat"]  # original key kept, value replaced
    assert v.get("StripChat").cookies == {"a": "2"}


def test_remove(tmp_path):
    v = _vault(tmp_path)
    v.put(Session(site="X", cookies={"auth_token": "t"}))
    assert v.remove("x") is True
    assert v.remove("x") is False
    assert v.get("X") is None


def test_list_and_sessions(tmp_path):
    v = _vault(tmp_path)
    v.put(Session(site="A", cookies={"c": "1"}))
    v.put(Session(site="B", cookies={"c": "2"}))
    assert v.list_sites() == ["A", "B"]
    assert {s.site for s in v.sessions()} == {"A", "B"}


def test_missing_vault_reads_as_empty(tmp_path):
    v = _vault(tmp_path)
    assert v.list_sites() == []
    assert v.get("anything") is None


# --- encryption / security properties --------------------------------------


def test_file_is_encrypted_not_plaintext(tmp_path):
    v = _vault(tmp_path)
    v.put(Session(site="Chaturbate", cookies={"sessionid": "SUPERSECRETVALUE"}))
    raw = (tmp_path / "vault.enc").read_text(encoding="utf-8")
    assert "SUPERSECRETVALUE" not in raw
    # Envelope is plaintext JSON but carries no secret.
    env = json.loads(raw)
    assert env["alg"] in ("AESGCM", "SecretBox")
    assert "ct" in env and "nonce" in env


def test_wrong_key_fails_to_decrypt(tmp_path):
    path = tmp_path / "vault.enc"
    Vault(b"K" * 32, path=path).put(Session(site="S", cookies={"a": "b"}))
    with pytest.raises(VaultError):
        Vault(b"X" * 32, path=path).get("S")


def test_tampered_ciphertext_is_rejected(tmp_path):
    path = tmp_path / "vault.enc"
    Vault(b"K" * 32, path=path).put(Session(site="S", cookies={"a": "b"}))
    env = json.loads(path.read_text(encoding="utf-8"))
    # Flip the ciphertext; AEAD must reject it rather than return garbage.
    env["ct"] = ("A" if env["ct"][0] != "A" else "B") + env["ct"][1:]
    path.write_text(json.dumps(env), encoding="utf-8")
    with pytest.raises(VaultError):
        Vault(b"K" * 32, path=path).get("S")


def test_file_permissions_best_effort(tmp_path):
    path = tmp_path / "vault.enc"
    Vault(b"K" * 32, path=path).put(Session(site="S", cookies={"a": "b"}))
    if os.name != "nt":
        mode = path.stat().st_mode & 0o777
        assert mode == 0o600


def test_for_account_derives_key(tmp_path, account):
    v = Vault.for_account(account, path=tmp_path / "vault.enc")
    v.put(Session(site="Chaturbate", cookies={"sessionid": "x"}))
    # A second handle derived from the same account reads it back.
    assert Vault.for_account(account, path=tmp_path / "vault.enc").get("Chaturbate")


# --- masking / no-leak -----------------------------------------------------


def test_masked_status_hides_values(tmp_path):
    v = _vault(tmp_path)
    v.put(Session(site="Chaturbate", cookies={"sessionid": "LEAKME"},
                  extra_headers={"authorization": "Bearer LEAKME2"}))
    status = v.status()
    blob = json.dumps(status)
    assert "LEAKME" not in blob
    assert status[0]["cookie_names"] == ["sessionid"]
    assert status[0]["cookie_count"] == 1
    assert status[0]["extra_header_names"] == ["authorization"]


def test_repr_hides_values():
    s = Session(site="Chaturbate", cookies={"sessionid": "LEAKME"})
    assert "LEAKME" not in repr(s)


# --- Session validation ----------------------------------------------------


def test_session_rejects_bad_scope_and_status():
    with pytest.raises(ValueError):
        Session(site="S", cookies={"a": "b"}, scope="whatever")
    with pytest.raises(ValueError):
        Session(site="S", cookies={"a": "b"}, status="bogus")


def test_session_requires_site():
    with pytest.raises(ValueError):
        Session(site="  ", cookies={"a": "b"})


def test_session_coerces_values_to_str():
    s = Session(site="S", cookies={"n": 123})
    assert s.cookies["n"] == "123"


# --- importers -------------------------------------------------------------


_NETSCAPE = (
    "# Netscape HTTP Cookie File\n"
    ".chaturbate.com\tTRUE\t/\tTRUE\t0\tsessionid\tsess_value_123\n"
    ".other.com\tTRUE\t/\tTRUE\t0\tirrelevant\tnope\n"
)


def test_from_netscape_cookies_with_domain_filter(tmp_path):
    p = tmp_path / "cookies.txt"
    p.write_text(_NETSCAPE, encoding="utf-8")
    s = importers.from_netscape_cookies("Chaturbate", str(p),
                                        domain="chaturbate.com", user_agent="UA")
    assert s.cookies == {"sessionid": "sess_value_123"}
    assert s.user_agent == "UA"


def test_from_netscape_adds_missing_magic_header(tmp_path):
    p = tmp_path / "cookies.txt"
    # No magic header line -- importer should tolerate it.
    p.write_text(".chaturbate.com\tTRUE\t/\tTRUE\t0\tsessionid\tv\n", encoding="utf-8")
    s = importers.from_netscape_cookies("Chaturbate", str(p), domain="chaturbate.com")
    assert s.cookies == {"sessionid": "v"}


def test_from_netscape_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        importers.from_netscape_cookies("S", str(tmp_path / "nope.txt"))


def test_from_cookie_header():
    s = importers.from_cookie_header("CB", "sessionid=abc; csrftoken=xyz")
    assert s.cookies == {"sessionid": "abc", "csrftoken": "xyz"}


def test_from_pairs_requires_cookies():
    with pytest.raises(ValueError):
        importers.from_pairs("S", {})


def test_imported_session_stores_and_reads(tmp_path):
    p = tmp_path / "cookies.txt"
    p.write_text(_NETSCAPE, encoding="utf-8")
    s = importers.from_netscape_cookies("Chaturbate", str(p), domain="chaturbate.com")
    v = _vault(tmp_path)
    v.put(s)
    assert v.get("Chaturbate").cookies == {"sessionid": "sess_value_123"}


# --- migration -------------------------------------------------------------


def test_migrate_from_secret_store(tmp_path, monkeypatch):
    import secret_store

    monkeypatch.setenv("HARVESTR_X_AUTH_TOKEN", "tok")
    monkeypatch.setenv("HARVESTR_X_CT0", "csrf")
    secret_store.reload()
    try:
        v = _vault(tmp_path)
        migrated = v.migrate_from_secret_store(["x"])
        assert migrated == ["x"]
        sess = v.get("x")
        assert sess is not None
        assert sess.cookies.get("auth_token") == "tok"
        assert sess.cookies.get("ct0") == "csrf"
        # Idempotent: a second run skips the existing entry.
        assert v.migrate_from_secret_store(["x"]) == []
    finally:
        secret_store.reload()
