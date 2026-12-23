"""Local accounts (BUILD_SPEC section 14): argon2 password hashes."""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
import weakref
from collections import OrderedDict

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from taskpod.auth import sessions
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
# Wrong passwords: after FREE_ATTEMPTS in a row, one more attempt per PAUSE_SECONDS. Counted per user
# name, but separately for each browser the user logged in with before (device cookie): someone
# guessing passwords elsewhere slows down only new browsers, not the user's own. Not per client
# address: behind an ingress all clients may share one. In memory: there is one replica.
FREE_ATTEMPTS = 10
PAUSE_SECONDS = 30
FORGET_SECONDS = 15 * 60
MAX_TRACKED = 10_000
_attempts: OrderedDict[str, tuple[int, float]] = OrderedDict()  # key -> (attempts in a row, time of the last)
_slots: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # event loop -> [semaphore, waiting]


class AccountError(Exception):
    pass


def hash_password(password: str) -> str:
    return _hasher.hash(password)


async def _off_loop(fn, *args, queue: int | None = None):
    """Run an argon2 call in a thread, at most HASH_THREADS at once (per event loop)."""
    queue = HASH_QUEUE if queue is None else queue
    loop = asyncio.get_running_loop()
    slot = _slots.get(loop)
    if slot is None:
        slot = _slots[loop] = [asyncio.Semaphore(HASH_THREADS), 0]
    if slot[0].locked() and slot[1] >= queue:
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


async def _verify(stored: str, password: str, *, queue: int | None = None) -> bool:
    def check() -> bool:
        try:
            return _hasher.verify(stored, password)
        except (VerificationError, InvalidHashError):
            return False
    return await _off_loop(check, queue=queue)


async def hash_password_async(password: str) -> str:
    return await _off_loop(_hasher.hash, password)


def _count_attempt(key: str) -> None:
    """Count an attempt before its password is checked, so parallel ones count too; a right password
    clears the count. 429 while the key has to wait."""
    at = time.monotonic()
    count, last = _attempts.get(key, (0, at))
    if at - last > FORGET_SECONDS:
        count = 0
    if count >= FREE_ATTEMPTS and at - last < PAUSE_SECONDS:
        raise ServiceError(429, "too_many_attempts",
                           f"Too many wrong passwords. Try again in {PAUSE_SECONDS} seconds.")
    _attempts[key] = (count + 1, at)
    _attempts.move_to_end(key)
    while len(_attempts) > MAX_TRACKED:
        _attempts.popitem(last=False)


async def authenticate(s: AsyncSession, username: str, password: str, *, device: str | None = None,
                       address: str | None = None) -> User | None:
    """The user if the password is right and the account may log in, else None. `device`: the
    browser's device cookie (sessions.device); `address`: the client, for the audit log."""
    username = username.strip().lower()
    user = (await s.execute(select(User).where(User.subject == username))).scalar_one_or_none()
    known = user is not None and device is not None and device.endswith(f".{user.id}")
    key = f"device:{device}" if known else f"name:{username[:100]}"
    before = _attempts.get(key)
    _count_attempt(key)
    stored = user.password_hash if user is not None and user.password_hash else _DUMMY_HASH
    try:
        # A flood of logins fills the queue of unknown browsers only; known ones have room of their own.
        right = await _verify(stored, password, queue=2 * HASH_QUEUE if known else HASH_QUEUE)
    except ServiceError:  # turned away, the password was not checked
        if before is None:
            _attempts.pop(key, None)
        else:
            _attempts[key] = before
        raise
    reason = None
    if user is None:
        reason = "unknown_user"  # the name is not logged: it may be a password typed in the wrong field
    elif not right or not user.password_hash:
        reason = "wrong_password"
    elif user.disabled_at is not None:
        reason = "disabled"
    if reason:
        audit(log, "login_failed", reason=reason, user_id=str(user.id) if user else None, address=address,
              attempts=_attempts.get(key, (0,))[0])
        return None
    _attempts.pop(key, None)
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
    the CLI). The generated Secret is the only source of the admin password: if the stored hash no
    longer matches it, e.g. after `helm uninstall` and a reinstall on the kept Postgres volume, the
    hash is reset to it. The password may have changed because it leaked, so that also ends the
    account's sessions and deletes its API tokens.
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
    admin.disabled_at = None
    tokens = await sessions.revoke_access(s, admin)
    audit(log, "admin_password_reset", user_id=str(admin.id), reason="generated password changed",
          api_tokens_deleted=tokens)
    return True


async def reset_password(s: AsyncSession, admin: User, user: User, password: str) -> None:
    """An admin sets a new password for another local account; its sessions and API tokens end."""
    if user.id == admin.id:
        raise AccountError("You cannot reset your own password here.")
    if not user.password_hash:
        raise AccountError(f"{user.subject} has no password.")
    check_new_password(user, password)
    user.password_hash = await hash_password_async(password)
    tokens = await sessions.revoke_access(s, user)
    audit(log, "password_reset", user_id=str(user.id), by=str(admin.id), api_tokens_deleted=tokens)


def check_new_password(user: User, password: str) -> None:
    """Whether `password` may become the user's password: AccountError if not."""
    if user.subject == "admin":
        raise AccountError("The password of admin comes from the Secret Taskpod was installed with.")
    if len(password) < MIN_PASSWORD:
        raise AccountError(f"Passwords need at least {MIN_PASSWORD} characters.")


async def change_password(s: AsyncSession, user: User, password: str) -> None:
    """A user sets their own new password; the caller has checked the old one (and the code). All
    their sessions and API tokens end, `user` is read again for a new session."""
    check_new_password(user, password)
    user.password_hash = await hash_password_async(password)
    tokens = await sessions.revoke_access(s, user)
    await s.refresh(user)
    audit(log, "password_changed", user_id=str(user.id), api_tokens_deleted=tokens)
