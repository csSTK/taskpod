"""Token vault (BUILD_SPEC section 11).

Each user's Claude token is encrypted with AES-256-GCM under TASKPOD_MASTER_KEY, with the
user id as associated data, and stored as Secret `taskpod-user-<user id>` in the system
namespace. The plaintext only exists in memory while a Job is being created.
"""

from __future__ import annotations

import base64
import os
import uuid

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

NONCE_BYTES = 12


class VaultError(Exception):
    pass


def load_master_key(encoded: str) -> bytes:
    try:
        key = base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise VaultError("TASKPOD_MASTER_KEY must be base64") from exc
    if len(key) != 32:
        raise VaultError("TASKPOD_MASTER_KEY must decode to 32 bytes")
    return key


def _aad(user_id: uuid.UUID, purpose: str) -> bytes:
    """The user id, plus what the value is for when it is not the Claude token: a stored value
    cannot be passed off as another kind of value of the same user."""
    return user_id.bytes + (b":" + purpose.encode() if purpose else b"")


def encrypt(master_key: bytes, user_id: uuid.UUID, token: str, purpose: str = "") -> str:
    nonce = os.urandom(NONCE_BYTES)
    sealed = AESGCM(master_key).encrypt(nonce, token.encode(), _aad(user_id, purpose))
    return base64.b64encode(nonce + sealed).decode()


def decrypt(master_key: bytes, user_id: uuid.UUID, stored: str, purpose: str = "") -> str:
    raw = base64.b64decode(stored)
    try:
        return AESGCM(master_key).decrypt(raw[:NONCE_BYTES], raw[NONCE_BYTES:], _aad(user_id, purpose)).decode()
    except Exception as exc:  # InvalidTag; never include the value in the message
        raise VaultError("stored token could not be decrypted") from exc


def user_secret_name(user_id: uuid.UUID) -> str:
    return f"taskpod-user-{user_id}"
