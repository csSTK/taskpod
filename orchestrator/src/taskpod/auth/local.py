"""Local accounts (BUILD_SPEC section 14): argon2 password hashes."""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
import weakref

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from taskpod.db.models import User
from taskpod.logs import audit
from taskpod.service import ServiceError

log = logging.getLogger("taskpod.auth")
_hasher = PasswordHasher()
# Verified against when the user does not exist, so both cases take the same time.
_DUMMY_HASH = _hasher.hash("taskpod-dummy-password")
USERNAME = re.compile(r"^[a-z0-9][a-z0-9._-]{1,62}$")
MIN_PASSWORD = 12
# argon2 takes ~64 MiB and tens of milliseconds per call. It runs in a thread, at most
# HASH_THREADS at once, so a login flood cannot stall the event loop (pages, SSE, the reconcile
# loop). Past HASH_QUEUE waiting logins, more are turned away: each waiting login holds a
# database connection.
HASH_THREADS = 2
HASH_QUEUE = 8
_slots: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # event loop -> [semaphore, waiting]


class AccountError(Exception):
    pass


def hash_password(password: str) -> str:
    return _hasher.hash(password)


async def _off_loop(fn, *args):
    """Run an argon2 call in a thread, at most HASH_THREADS at once (per event loop)."""
    loop = asyncio.get_running_loop()
    slot = _slots.get(loop)
    if slot is None:
        slot = _slots[loop] = [asyncio.Semaphore(HASH_THREADS), 0]
    if slot[0].locked() and slot[1] >= HASH_QUEUE:
        raise ServiceError(503, "busy", "Too many logins at once. Try again in a moment.")
    slot[1] += 1
    try:
        await slot[0].acquire()
    finally:
        slot[1] -= 1  # also when cancelled while waiting
    try:
        return await asyncio.to_thread(fn, *args)
    finally:
        slot[0].release()


async def _verify(stored: str, password: str) -> bool:
    def check() -> bool:
        try:
            return _hasher.verify(stored, password)
        except (VerificationError, InvalidHashError):
            return False
    return await _off_loop(check)


async def hash_password_async(password: str) -> str:
    return await _off_loop(_hasher.hash, password)


async def authenticate(s: AsyncSession, username: str, password: str) -> User | None:
    user = (await s.execute(select(User).where(User.subject == username.strip().lower()))).scalar_one_or_none()
    stored = user.password_hash if user is not None and user.password_hash else _DUMMY_HASH
    if not await _verify(stored, password):
        return None
    if user is None or not user.password_hash:
        return None
    if _hasher.check_needs_rehash(user.password_hash):
        user.password_hash = await hash_password_async(password)
    return user


async def create_account(s: AsyncSession, *, username: str, password: str, display_name: str = "",
                         email: str = "", is_admin: bool = False) -> User:
    username = username.strip().lower()
    if not USERNAME.match(username):
        raise AccountError("User names are 2 to 63 characters: lower-case letters, digits, '.', '_' or '-'.")
    if len(password) < MIN_PASSWORD:
        raise AccountError(f"Passwords need at least {MIN_PASSWORD} characters.")
    if (await s.execute(select(User.id).where(User.subject == username))).first() is not None:
        raise AccountError(f"A user named {username} already exists.")
    user = User(id=uuid.uuid4(), subject=username, display_name=display_name.strip() or username,
                email=email.strip(), is_admin=is_admin, password_hash=await hash_password_async(password))
    s.add(user)
    await s.flush()
    audit(log, "user_created", user_id=str(user.id), subject=username, is_admin=is_admin)
    return user


async def ensure_initial_admin(s: AsyncSession, password: str) -> bool:
    """Keep the `admin` account in line with the chart-generated password.

    Creates `admin` if it does not exist. Other users don't count (OIDC users, users seeded with
    the CLI). There is no way to change a password in v1, so the generated Secret is the only
    source of the admin password: if the stored hash no longer matches it, e.g. after
    `helm uninstall` and a reinstall on the kept Postgres volume, the hash is reset to it.
    Returns True when the account was created or its password reset.
    """
    if not password:
        return False
    admin = (await s.execute(select(User).where(User.subject == "admin"))).scalar_one_or_none()
    if admin is None:
        await create_account(s, username="admin", password=password, display_name="Administrator", is_admin=True)
        return True
    if admin.password_hash and await _verify(admin.password_hash, password):
        return False
    admin.password_hash = await hash_password_async(password)
    admin.is_admin = True
    audit(log, "admin_password_reset", user_id=str(admin.id), reason="generated password changed")
    return True
