"""Screenshots on scoping chat messages (BUILD_SPEC 15.2).

The user attaches screenshots to messages of a scoping chat. Every agent turn of the chat, and
every run of the task created from it, gets them as files under /task/attachments, mounted from
the per-task Secret like the prompt; the prompt names their paths, and the agent looks at them
with the Read tool. They live only in Postgres and in that Secret, never in the repository.

They are deleted (`data` NULL, `deleted_at` set; the row stays so the chat can say so):
- when the task created from the chat is `done`, i.e. its pull request was opened or updated;
- when the chat is closed without a task;
- by housekeeping: for `failed`/`cancelled` tasks (kept for "Run again" until then) after
  `branch_retention_days`, for chats without a task untouched for `needs_input_days`.
"""

from __future__ import annotations

import base64
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from taskpod.db.models import ScopeAttachment, ScopeSession, ScopeStatus, Task, TaskStatus

DIR = "/task/attachments"
MAX_PER_MESSAGE = 4
MAX_PER_CHAT = 8
MAX_BYTES = 450_000  # per image; the page shrinks screenshots to fit before it uploads them
MAX_TOTAL = 600_000  # per chat. Base64 in the Secret: ~800 KB of the 1 MiB a Secret may hold
SECRET_BUDGET = 1_000_000  # prompt, tokens and base64 images together, below the 1 MiB limit
MAX_NAME = 100

# Image types Claude can read, by their first bytes.
_TYPES = (
    (b"\x89PNG\r\n\x1a\n", "image/png", "png"),
    (b"\xff\xd8\xff", "image/jpeg", "jpg"),
    (b"GIF87a", "image/gif", "gif"),
    (b"GIF89a", "image/gif", "gif"),
)
EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}


class AttachmentError(ValueError):
    pass


def sniff(data: bytes) -> str | None:
    """The image's MIME type from its content, never from the name or the browser's claim."""
    for magic, mime, _ext in _TYPES:
        if data.startswith(magic):
            return mime
    if len(data) > 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def clean_name(name: str | None, index: int) -> str:
    name = "".join(c for c in (name or "") if c.isprintable() and c not in "/\\\"<>").strip()
    return name[:MAX_NAME] or f"screenshot-{index}"


@dataclass(frozen=True)
class Upload:
    name: str
    mime: str
    data: bytes


def validate(files: list[tuple[str | None, bytes]], *, chat_count: int, chat_bytes: int) -> list[Upload]:
    """Checks new screenshots against the limits, counting what the chat already holds."""
    files = [(n, d) for n, d in files if d]
    if not files:
        return []
    if len(files) > MAX_PER_MESSAGE:
        raise AttachmentError(f"Attach at most {MAX_PER_MESSAGE} screenshots to one message.")
    if chat_count + len(files) > MAX_PER_CHAT:
        raise AttachmentError(f"A scoping chat holds at most {MAX_PER_CHAT} screenshots.")
    uploads = []
    for i, (name, data) in enumerate(files, start=chat_count + 1):
        mime = sniff(data)
        if mime is None:
            raise AttachmentError("Screenshots must be PNG, JPEG, GIF or WebP images.")
        if len(data) > MAX_BYTES:
            raise AttachmentError(f"{clean_name(name, i)} is larger than {MAX_BYTES // 1000} KB. "
                                  "Crop it or make it smaller.")
        uploads.append(Upload(clean_name(name, i), mime, data))
    if chat_bytes + sum(len(u.data) for u in uploads) > MAX_TOTAL:
        raise AttachmentError(f"The screenshots of one chat may hold {MAX_TOTAL // 1000} KB together. "
                              "Crop them or make them smaller.")
    return uploads


def decode_base64(data: str) -> bytes:
    try:
        return base64.b64decode(data, validate=True)
    except ValueError:
        raise AttachmentError("A screenshot is not valid base64.") from None


@dataclass(frozen=True)
class Mounted:
    """A screenshot as the sandbox sees it: Secret key, file name and path under /task."""
    number: int  # 1-based, in the order of the chat
    message_id: int
    name: str
    mime: str
    data: bytes

    @property
    def filename(self) -> str:
        return f"{self.number}.{EXTENSIONS.get(self.mime, 'img')}"

    @property
    def key(self) -> str:
        return f"attachment-{self.filename}"

    @property
    def path(self) -> str:
        return f"{DIR}/{self.filename}"


async def live_for_session(s: AsyncSession, session_id: uuid.UUID) -> list[Mounted]:
    rows = (await s.execute(select(ScopeAttachment).where(ScopeAttachment.session_id == session_id)
                            .order_by(ScopeAttachment.id))).scalars().all()
    return [Mounted(i, a.message_id, a.name, a.mime, a.data) for i, a in enumerate(rows, start=1)
            if a.data is not None]


async def live_for_task(s: AsyncSession, task_id: uuid.UUID) -> list[Mounted]:
    sid = (await s.execute(select(ScopeSession.id).where(ScopeSession.task_id == task_id))).scalar()
    return await live_for_session(s, sid) if sid else []


async def chat_usage(s: AsyncSession, session_id: uuid.UUID) -> tuple[int, int]:
    """(count, bytes) of the chat's screenshots, deleted ones included in the count only."""
    rows = (await s.execute(select(ScopeAttachment.size, ScopeAttachment.data.is_(None))
                            .where(ScopeAttachment.session_id == session_id))).all()
    return len(rows), sum(size for size, deleted in rows if not deleted)


def fit(mounted: list[Mounted], prompt: str) -> tuple[list[Mounted], int]:
    """The screenshots that fit into the Secret next to the prompt, newest kept first, and the
    number left out. A long chat can grow its prompt past what the images leave free."""
    budget = SECRET_BUDGET - 20_000 - len(prompt.encode())  # 20 KB for tokens and the rest
    kept: list[Mounted] = []
    for m in reversed(mounted):
        size = (len(m.data) + 2) // 3 * 4
        if size <= budget:
            kept.append(m)
            budget -= size
    kept.reverse()
    return kept, len(mounted) - len(kept)


def task_section(mounted: list[Mounted], texts: dict[int, str], omitted: int = 0) -> str:
    """The prompt section of a task run that names the screenshots."""
    if not mounted and not omitted:
        return ""
    lines = ["", "", "## Screenshots", "",
             "The user attached these screenshots while scoping this task. Look at each one with the "
             "Read tool before you start. They are not part of the repository: do not copy them into it.", ""]
    for m in mounted:
        said = " ".join((texts.get(m.message_id) or "").split())
        said = said if len(said) <= 120 else said[:117] + "…"
        lines.append(f"- `{m.path}` ({m.name}), with the message: \"{said}\"")
    if omitted:
        lines.append(f"- {omitted} more screenshot{'s' if omitted != 1 else ''} did not fit into the sandbox.")
    return "\n".join(lines)


def scope_line(paths: list[str]) -> str:
    """The line under a user message in a scoping turn's prompt."""
    return "Screenshots with this message (look at them with the Read tool): " + ", ".join(f"`{p}`" for p in paths)


async def _delete(s: AsyncSession, condition, at: datetime) -> int:
    result = await s.execute(update(ScopeAttachment).where(ScopeAttachment.data.is_not(None), condition)
                             .values(data=None, deleted_at=at).execution_options(synchronize_session=False))
    return result.rowcount or 0


async def delete_for_task(s: AsyncSession, task_id: uuid.UUID, at: datetime) -> int:
    sessions = select(ScopeSession.id).where(ScopeSession.task_id == task_id)
    return await _delete(s, ScopeAttachment.session_id.in_(sessions), at)


async def delete_for_session(s: AsyncSession, session_id: uuid.UUID, at: datetime) -> int:
    return await _delete(s, ScopeAttachment.session_id == session_id, at)


async def delete_stale(s: AsyncSession, at: datetime, *, failed_days: int, idle_days: int) -> int:
    """Housekeeping: screenshots whose task or chat is over (see the module docstring)."""
    over = select(ScopeSession.id).outerjoin(Task, Task.id == ScopeSession.task_id).where(or_(
        Task.status == TaskStatus.DONE,
        and_(Task.status.in_((TaskStatus.FAILED, TaskStatus.CANCELLED)),
             Task.finished_at < at - timedelta(days=failed_days)),
        and_(ScopeSession.task_id.is_(None), ScopeSession.status == ScopeStatus.CLOSED),
        and_(ScopeSession.task_id.is_(None), ScopeSession.status == ScopeStatus.IDLE,
             ScopeSession.updated_at < at - timedelta(days=idle_days)),
    ))
    return await _delete(s, ScopeAttachment.session_id.in_(over), at)
