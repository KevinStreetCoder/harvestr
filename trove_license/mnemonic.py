"""BIP39-style recovery phrase <-> entropy codec.

A Trove account is recoverable from nothing but a human-readable phrase, so the
phrase has to encode the account's root entropy losslessly and detect typos.
We use the standard BIP39 scheme (English wordlist, SHA-256 checksum) because
it is well understood and the wordlist is a fixed, audited artifact:

* 256 bits of entropy  -> 24-word phrase (8-bit checksum).
* 128 bits of entropy  -> 12-word phrase (4-bit checksum).

The phrase is *not* fed straight to Ed25519. ``account`` derives the signing
key from this entropy via a domain-separated hash, so the same phrase always
rebuilds the same account id + keypair.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import List

_WORDLIST_PATH = Path(__file__).with_name("data") / "bip39_english.txt"

# Loaded once at import; the file ships inside the package.
_WORDS: List[str] = _WORDLIST_PATH.read_text(encoding="utf-8").split()
if len(_WORDS) != 2048:
    raise RuntimeError(
        f"BIP39 wordlist must have 2048 words, found {len(_WORDS)}"
    )
_INDEX = {w: i for i, w in enumerate(_WORDS)}

# Entropy sizes we accept, in bytes.
_VALID_ENTROPY_BYTES = {16, 20, 24, 28, 32}
DEFAULT_ENTROPY_BYTES = 32  # 24 words


def _bits(data: bytes) -> str:
    return "".join(f"{byte:08b}" for byte in data)


def entropy_to_phrase(entropy: bytes) -> str:
    """Encode raw ``entropy`` bytes as a space-separated BIP39 phrase."""
    if len(entropy) not in _VALID_ENTROPY_BYTES:
        raise ValueError(
            f"entropy must be one of {sorted(_VALID_ENTROPY_BYTES)} bytes, "
            f"got {len(entropy)}"
        )
    checksum_bits = len(entropy) * 8 // 32
    checksum = hashlib.sha256(entropy).digest()
    bit_string = _bits(entropy) + _bits(checksum)[:checksum_bits]
    words = [
        _WORDS[int(bit_string[i : i + 11], 2)]
        for i in range(0, len(bit_string), 11)
    ]
    return " ".join(words)


def phrase_to_entropy(phrase: str) -> bytes:
    """Decode a BIP39 phrase back to raw entropy, validating the checksum.

    Raises ``ValueError`` on an unknown word, a bad length, or a checksum
    mismatch (i.e. a typo'd phrase).
    """
    words = phrase.strip().lower().split()
    if len(words) not in (12, 15, 18, 21, 24):
        raise ValueError(f"phrase must be 12/15/18/21/24 words, got {len(words)}")

    bit_string = ""
    for w in words:
        if w not in _INDEX:
            raise ValueError(f"unknown recovery word: {w!r}")
        bit_string += f"{_INDEX[w]:011b}"

    checksum_bits = len(bit_string) // 33
    entropy_bits = len(bit_string) - checksum_bits
    entropy = int(bit_string[:entropy_bits], 2).to_bytes(entropy_bits // 8, "big")

    expected = _bits(hashlib.sha256(entropy).digest())[:checksum_bits]
    if bit_string[entropy_bits:] != expected:
        raise ValueError("recovery phrase checksum failed (typo or wrong phrase)")
    return entropy


def normalize(phrase: str) -> str:
    """Round-trip a phrase to canonical (lowercased, single-spaced) form.

    Also validates it, so this doubles as a cheap "is this phrase valid?" check.
    """
    return entropy_to_phrase(phrase_to_entropy(phrase))
