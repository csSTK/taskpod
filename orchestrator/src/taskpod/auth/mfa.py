"""Two-factor authentication with TOTP (RFC 6238) for local accounts (BUILD_SPEC section 14).

A user turns it on from My token: Taskpod makes a secret, shows it as a QR code and as text for an
authenticator app, and turns two-factor on once the user types a code from the app. The user then
gets RECOVERY_COUNT one-time recovery codes, shown once. From then on, logging in asks for a code
from the app (or a recovery code) after the password.

- The secret is stored encrypted under the master key (vault, purpose "totp").
- Codes: 6 digits, 30-second steps, one step of clock drift either way. A code is accepted once:
  the step of the last accepted code is stored and older or equal steps are refused.
- MAX_FAILURES wrong codes in a row lock the second step for LOCK_MINUTES. The counter is in the
  database, not the cookie, so starting the login again does not reset it.
- Recovery codes are stored as SHA-256; each one works once.
- OIDC users are not asked: their identity provider does the second factor.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import struct
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

import segno
from sqlalchemy.ext.asyncio import AsyncSession

from taskpod import vault
from taskpod.db.models import User
from taskpod.logs import audit

log = logging.getLogger("taskpod.auth")

ISSUER = "Taskpod"
STEP_SECONDS = 30
DIGITS = 6
DRIFT_STEPS = 1
MAX_FAILURES = 5
LOCK_MINUTES = 15
RECOVERY_COUNT = 10
# How long the second login step may take after the password was right.
PENDING_SECONDS = 5 * 60
_PURPOSE = "totp"
_RECOVERY_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i
_DIGITS_RE = re.compile(r"^[0-9]{6}$")


class MfaError(Exception):
    """A user-facing reason the code was not accepted."""


class MfaLocked(MfaError):
    pass


def enabled(user: User) -> bool:
    return user.mfa_enabled_at is not None


# TOTP

def new_secret() -> str:
    return base64.b32encode(os.urandom(20)).decode()


def _key(secret: str) -> bytes:
    return base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)


def code_at(secret: str, step: int) -> str:
    digest = hmac.new(_key(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10 ** DIGITS).zfill(DIGITS)


def current_step(now: float | None = None) -> int:
    return int((time.time() if now is None else now) // STEP_SECONDS)


def _match(secret: str, code: str, last_step: int | None, now: float | None) -> int | None:
    """The time step `code` belongs to, if it is valid now and newer than `last_step`."""
    found = None
    base = current_step(now)
    for step in range(base - DRIFT_STEPS, base + DRIFT_STEPS + 1):
        # Compare every step, so the time taken does not tell which one matched.
        if hmac.compare_digest(code_at(secret, step), code) and (last_step is None or step > last_step):
            found = step
    return found


def provisioning_uri(secret: str, account: str) -> str:
    params = urlencode({"secret": secret, "issuer": ISSUER, "algorithm": "SHA1", "digits": DIGITS,
                        "period": STEP_SECONDS})
    return f"otpauth://totp/{quote(ISSUER)}:{quote(account)}?{params}"


def qr_svg(uri: str) -> str:
    """An inline SVG of the QR code for `uri`."""
    return segno.make(uri, error="m").svg_inline(scale=5, border=2, dark="#000", light="#fff")


def format_secret(secret: str) -> str:
    """The secret in groups of four, easier to type into an app."""
    return " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))


# Recovery codes

def _normalize(code: str) -> str:
    """Without spaces and dashes, lower-case, and with plain digits: some phone keyboards type others."""
    return re.sub(r"\d", lambda m: str(int(m[0])), re.sub(r"[\s-]", "", code).lower())


def _hash_recovery(code: str) -> str:
    return hashlib.sha256(_normalize(code).encode()).hexdigest()


def _new_recovery_codes(user: User) -> list[str]:
    codes = ["".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(10)) for _ in range(RECOVERY_COUNT)]
    codes = [f"{c[:5]}-{c[5:]}" for c in codes]
    user.mfa_recovery = json.dumps([_hash_recovery(c) for c in codes])
    return codes


def recovery_left(user: User) -> int:
    return len(json.loads(user.mfa_recovery)) if user.mfa_recovery else 0


# Setup

def _secret(master_key: bytes, user: User) -> str:
    return vault.decrypt(master_key, user.id, user.mfa_secret, _PURPOSE)


def start_setup(master_key: bytes, user: User) -> str:
    """A new secret for the user to add to their app; two-factor stays off until confirmed."""
    if enabled(user):
        raise MfaError("Two-factor authentication is already on.")
    secret = new_secret()
    user.mfa_secret = vault.encrypt(master_key, user.id, secret, _PURPOSE)
    return secret


def pending_secret(master_key: bytes, user: User) -> str | None:
    """The secret of a setup the user started but did not confirm yet."""
    if enabled(user) or not user.mfa_secret:
        return None
    return _secret(master_key, user)


def confirm_setup(master_key: bytes, user: User, code: str, *, now: float | None = None) -> list[str]:
    """Turn two-factor on if `code` is right for the pending secret; returns the recovery codes."""
    secret = pending_secret(master_key, user)
    if secret is None:
        raise MfaError("Start the setup first.")
    code = _normalize(code)
    step = _match(secret, code, None, now) if _DIGITS_RE.match(code) else None
    if step is None:
        raise MfaError("That code is not right. Check the time on your phone and type the newest code.")
    user.mfa_enabled_at = datetime.fromtimestamp(time.time() if now is None else now, timezone.utc)
    user.mfa_last_step = step
    user.mfa_failures = 0
    user.mfa_locked_until = None
    codes = _new_recovery_codes(user)
    audit(log, "mfa_enabled", user_id=str(user.id))
    return codes


def disable(user: User, *, by: User | None = None) -> None:
    user.mfa_secret = user.mfa_enabled_at = user.mfa_last_step = user.mfa_recovery = None
    user.mfa_locked_until = None
    user.mfa_failures = 0
    audit(log, "mfa_disabled", user_id=str(user.id), by=str(by.id) if by else str(user.id))


def regenerate_recovery(user: User) -> list[str]:
    codes = _new_recovery_codes(user)
    audit(log, "mfa_recovery_regenerated", user_id=str(user.id))
    return codes


# Checking a code

async def lock(s: AsyncSession, user: User) -> None:
    """Lock the user's row and read it again. Every caller of verify() and confirm_setup() needs
    this first: otherwise parallel requests check their codes against the same old counters.
    `key_share`: does not block inserts that refer to the user."""
    await s.refresh(user, with_for_update={"key_share": True})


def verify(master_key: bytes, user: User, code: str, *, now: float | None = None) -> None:
    """Accept a code from the app or a recovery code, or raise MfaError. Updates the user's
    counters either way: the caller must lock() the user first and commit even when this raises."""
    at = datetime.fromtimestamp(time.time() if now is None else now, timezone.utc)
    if not enabled(user):
        raise MfaError("Two-factor authentication is off for this account.")
    if user.mfa_locked_until is not None and user.mfa_locked_until > at:
        raise MfaLocked("Too many wrong codes. Try again in a few minutes.")
    code = _normalize(code)
    ok = False
    if _DIGITS_RE.match(code):
        step = _match(_secret(master_key, user), code, user.mfa_last_step, now)
        if step is not None:
            user.mfa_last_step = step
            ok = True
    elif code:
        hashes = json.loads(user.mfa_recovery or "[]")
        wanted = _hash_recovery(code)
        match = next((h for h in hashes if hmac.compare_digest(h, wanted)), None)
        if match is not None:
            hashes.remove(match)
            user.mfa_recovery = json.dumps(hashes)
            ok = True
            audit(log, "mfa_recovery_used", user_id=str(user.id), left=len(hashes))
    if ok:
        user.mfa_failures = 0
        user.mfa_locked_until = None
        return
    user.mfa_failures = (user.mfa_failures or 0) + 1
    if user.mfa_failures >= MAX_FAILURES:
        user.mfa_failures = 0
        user.mfa_locked_until = at + timedelta(minutes=LOCK_MINUTES)
        audit(log, "mfa_locked", user_id=str(user.id))
        raise MfaLocked("Too many wrong codes. Try again in a few minutes.")
    raise MfaError("That code is not right.")
