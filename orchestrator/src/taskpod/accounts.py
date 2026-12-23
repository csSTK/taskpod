"""Several Claude accounts per user, used one after another as their plan limits are reached.

Slot 1 is the user's token (`users.has_token`, Secret `taskpod-user-<user id>`), as before.
Slots 2 and up are extra accounts (`claude_accounts`, Secret `taskpod-user-<user id>-<slot>`,
vault purpose `claude-account-<slot>` so a stored token cannot be moved to another slot).

A run starts on the first account whose limit is not reached. When it hits the plan limit, that
account is marked as limited until its reset; the task continues on the next free account at once,
or waits for the earliest reset when none is free.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from taskpod import vault
from taskpod.logs import audit
from taskpod.db.models import ClaudeAccount, User

log = logging.getLogger(__name__)

MAX_SLOTS = 4  # the token plus three extra accounts
LABEL_MAX = 40
TOKEN_LIFETIME = timedelta(days=365)
_LABEL = re.compile(r"^[^\x00-\x1f<>]{1,40}$")


@dataclass(frozen=True)
class Account:
    slot: int
    label: str
    limited_until: datetime | None
    saved_at: datetime | None = None
    expires_at: datetime | None = None

    def free(self, at: datetime) -> bool:
        return self.limited_until is None or self.limited_until <= at


def secret_name(user_id: uuid.UUID, slot: int) -> str:
    base = vault.user_secret_name(user_id)
    return base if slot == 1 else f"{base}-{slot}"


def purpose(slot: int) -> str:
    return "" if slot == 1 else f"claude-account-{slot}"


def default_label(slot: int) -> str:
    return f"Account {slot}"


async def pool(s: AsyncSession, user_id: uuid.UUID) -> list[Account]:
    """The accounts runs may use, in that order. None without the main token: the user who deletes
    it wants no more runs, and the extra accounts wait until a main token is saved again."""
    accounts = await saved(s, user_id)
    return accounts if accounts and accounts[0].slot == 1 else []


async def saved(s: AsyncSession, user_id: uuid.UUID) -> list[Account]:
    """Every account the user saved: the token first, then the extra ones."""
    user = await s.get(User, user_id)
    accounts = []
    if user is not None and user.has_token:
        accounts.append(Account(1, default_label(1), user.token_limited_until, user.token_saved_at,
                                user.token_expires_at))
    rows = await s.execute(select(ClaudeAccount).where(ClaudeAccount.user_id == user_id)
                           .order_by(ClaudeAccount.slot))
    accounts += [Account(a.slot, a.label, a.limited_until, a.saved_at, a.expires_at) for a in rows.scalars()]
    return accounts


def pick(accounts: list[Account], at: datetime) -> Account | None:
    """The first account whose limit is not reached, else the one that resets first."""
    if not accounts:
        return None
    return next((a for a in accounts if a.free(at)), None) or min(accounts, key=lambda a: a.limited_until)


def label_of(accounts: list[Account], slot: int | None) -> str:
    return next((a.label for a in accounts if a.slot == slot), default_label(slot or 1))


async def read_token(s: AsyncSession, cluster, master_key: bytes, user_id: uuid.UUID,
                     at: datetime) -> tuple[Account, str] | None:
    """The account a new run uses and its token; None when the user has no account saved.
    Raises vault.VaultError when the stored token cannot be decrypted."""
    account = pick(await pool(s, user_id), at)
    if account is None:
        return None
    stored = await cluster.read_user_secret(secret_name(user_id, account.slot))
    if stored is None:
        return None
    return account, vault.decrypt(master_key, user_id, stored, purpose(account.slot))


async def mark_limited(s: AsyncSession, user_id: uuid.UUID, slot: int | None, until: datetime) -> None:
    if slot is None or slot == 1:
        await s.execute(update(User).where(User.id == user_id).values(token_limited_until=until))
    else:
        await s.execute(update(ClaudeAccount).where(ClaudeAccount.user_id == user_id, ClaudeAccount.slot == slot)
                        .values(limited_until=until))


async def clear_limits(s: AsyncSession, user_id: uuid.UUID) -> None:
    """The user says the limit is over (Start now on a paused task): try every account again."""
    await s.execute(update(User).where(User.id == user_id).values(token_limited_until=None))
    await s.execute(update(ClaudeAccount).where(ClaudeAccount.user_id == user_id).values(limited_until=None))


def clean_label(label: str | None, slot: int) -> str:
    label = " ".join((label or "").split())
    if not label:
        return default_label(slot)
    if not _LABEL.match(label):
        raise ValueError(f"Use at most {LABEL_MAX} characters for the name, without < or >.")
    return label


async def add(s: AsyncSession, cluster, master_key: bytes, user: User, token: str, label: str | None,
              *, at: datetime, expires: bool) -> ClaudeAccount:
    """Saves an extra account in the first free slot. The token's shape is checked by the caller.
    Raises ValueError when all slots are used or the label is not acceptable."""
    # Locked, and the row before the Secret: two requests at once must not take the same slot.
    await s.execute(select(User.id).where(User.id == user.id).with_for_update(key_share=True))
    used = set((await s.execute(select(ClaudeAccount.slot).where(ClaudeAccount.user_id == user.id))).scalars())
    slot = next((n for n in range(2, MAX_SLOTS + 1) if n not in used), None)
    if slot is None:
        raise ValueError(f"You can save at most {MAX_SLOTS - 1} extra accounts. Delete one first.")
    label = clean_label(label, slot)
    account = ClaudeAccount(user_id=user.id, slot=slot, label=label, saved_at=at,
                            expires_at=at + TOKEN_LIFETIME if expires else None)
    s.add(account)
    await s.flush()
    stored = vault.encrypt(master_key, user.id, token, purpose(slot))
    await cluster.write_user_secret(secret_name(user.id, slot), stored)
    audit(log, "claude_account_saved", user_id=str(user.id), slot=slot)
    return account


async def remove(s: AsyncSession, cluster, user: User, slot: int) -> bool:
    """Deletes an extra account; False when the user has none in that slot."""
    if slot < 2:
        return False
    result = await s.execute(delete(ClaudeAccount).where(ClaudeAccount.user_id == user.id,
                                                         ClaudeAccount.slot == slot))
    if not result.rowcount:
        return False
    await cluster.delete_user_secret(secret_name(user.id, slot))
    audit(log, "claude_account_deleted", user_id=str(user.id), slot=slot)
    return True


def as_json(a: Account, at: datetime) -> dict:
    return {
        "slot": a.slot,
        "label": a.label,
        "saved_at": a.saved_at.isoformat() if a.saved_at else None,
        "expires_at": a.expires_at.isoformat() if a.expires_at else None,
        "limited_until": a.limited_until.isoformat() if a.limited_until and not a.free(at) else None,
    }
