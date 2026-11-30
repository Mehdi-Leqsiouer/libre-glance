"""Encryption of the LibreLinkUp session tokens stored in Firestore (AES-256-GCM)."""

import base64
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# Ciphertext layout: "v1:" + base64(nonce || ciphertext). The prefix leaves room to rotate the key.
_PREFIX = "v1:"
_NONCE_BYTES = 12


class DecryptionError(Exception):
    pass


def load_key(encoded: str) -> bytes:
    key = base64.b64decode(encoded)
    if len(key) != 32:
        raise ValueError("the token key must be 32 bytes (base64 encoded)")
    return key


def encrypt(plaintext: str, key: bytes, *, context: str) -> str:
    """`context` (the account id) is authenticated: a value cannot be moved to another account."""
    nonce = os.urandom(_NONCE_BYTES)
    sealed = AESGCM(key).encrypt(nonce, plaintext.encode(), context.encode())
    return _PREFIX + base64.b64encode(nonce + sealed).decode()


def decrypt(token: str, key: bytes, *, context: str) -> str:
    if not token.startswith(_PREFIX):
        raise DecryptionError("unknown ciphertext version")
    raw = base64.b64decode(token.removeprefix(_PREFIX))
    try:
        return (
            AESGCM(key).decrypt(raw[:_NONCE_BYTES], raw[_NONCE_BYTES:], context.encode()).decode()
        )
    except InvalidTag as exc:
        raise DecryptionError("wrong key or tampered value") from exc
