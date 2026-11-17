"""Local accounts (BUILD_SPEC section 14): argon2 password hashes."""

from __future__ import annotations

import logging
import re
import uuid

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from taskpod.db.models import User
from taskpod.logs import audit

log = logging.getLogger("taskpod.auth")
_hasher = PasswordHasher()
# Verified against when the user does not exist, so both cases take the same time.
_DUMMY_HASH = _hasher.hash("taskpod-dummy-password")
USERNAME = re.compile(r"^[a-z0-9][a-z0-9._-]{1,62}$")
MIN_PASSWORD = 12


class AccountError(Exception):
    pass


def hash_password(password: str) -> str:
    return _hasher.hash(password)


async def authenticate(s: AsyncSession, username: str, password: str) -> User | None:
    user = (await s.execute(select(User).where(User.subject == username.strip().lower()))).scalar_one_or_none()
    stored = user.password_hash if user is not None and user.password_hash else _DUMMY_HASH
    try:
        _hasher.verify(stored, password)
    except (VerificationError, InvalidHashError):
        return None
    if user is None or not user.password_hash:
        return None
    if _hasher.check_needs_rehash(user.password_hash):
        user.password_hash = _hasher.hash(password)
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
                email=email.strip(), is_admin=is_admin, password_hash=hash_password(password))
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
    try:
        if admin.password_hash and _hasher.verify(admin.password_hash, password):
            return False
    except (VerificationError, InvalidHashError):
        pass
    admin.password_hash = hash_password(password)
    admin.is_admin = True
    audit(log, "admin_password_reset", user_id=str(admin.id), reason="generated password changed")
    return True
