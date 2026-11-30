import base64

import pytest

from libreglance.crypto import DecryptionError, decrypt, encrypt, load_key

KEY = bytes(range(32))


def test_round_trip_and_random_nonce():
    sealed = encrypt("llu-token", KEY, context="acc")
    assert sealed.startswith("v1:")
    assert "llu-token" not in sealed
    assert decrypt(sealed, KEY, context="acc") == "llu-token"
    assert encrypt("llu-token", KEY, context="acc") != sealed  # a new nonce every time


def test_a_value_cannot_be_moved_to_another_account():
    sealed = encrypt("llu-token", KEY, context="account-1")
    with pytest.raises(DecryptionError):
        decrypt(sealed, KEY, context="account-2")


def test_wrong_key_or_tampering_is_detected():
    sealed = encrypt("llu-token", KEY, context="acc")
    with pytest.raises(DecryptionError):
        decrypt(sealed, bytes(32), context="acc")
    raw = bytearray(base64.b64decode(sealed.removeprefix("v1:")))
    raw[-1] ^= 1
    tampered = "v1:" + base64.b64encode(bytes(raw)).decode()
    with pytest.raises(DecryptionError):
        decrypt(tampered, KEY, context="acc")


def test_unknown_version_is_refused():
    with pytest.raises(DecryptionError, match="version"):
        decrypt("v9:abc", KEY, context="acc")


def test_the_key_must_be_32_bytes():
    assert load_key(base64.b64encode(KEY).decode()) == KEY
    with pytest.raises(ValueError, match="32 bytes"):
        load_key(base64.b64encode(b"short").decode())
