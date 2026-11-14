"""Database access. All state lives here and in Kubernetes, none in memory."""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from taskpod.db.models import Task, TaskEvent, TaskStatus, User
from taskpod.redact import Redactor


def now() -> datetime:
    return datetime.now(timezone.utc)


def make_engine(database_url: str) -> AsyncEngine:
    return create_async_engine(database_url, pool_pre_ping=True)


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


_REF_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def work_branch_for(task_id: uuid.UUID, ticket_key: str | None) -> str:
    """`claude/<ticket_key>-<short id>`, or `claude/task-<short id>`. Unique per task."""
    short = task_id.hex[:8]
    key = _REF_UNSAFE.sub("-", ticket_key or "").strip("-.")
    return f"claude/{key}-{short}" if key else f"claude/task-{short}"


async def create_task(
    session: AsyncSession,
    *,
    user: User,
    repo: str,
    title: str,
    prompt: str,
    pipeline: str,
    ticket_key: str | None = None,
    base_branch: str = "main",
) -> Task:
    task_id = uuid.uuid4()
    task = Task(
        id=task_id,
        user_id=user.id,
        ticket_key=ticket_key or None,
        title=title,
        prompt=prompt,
        repo=repo,
        base_branch=base_branch or "main",
        work_branch=work_branch_for(task_id, ticket_key),
        pipeline=pipeline,
        status=TaskStatus.QUEUED,
        attempt=1,
    )
    session.add(task)
    await session.flush()
    return task


async def get_user_by_subject(session: AsyncSession, subject: str) -> User | None:
    return (await session.execute(select(User).where(User.subject == subject))).scalar_one_or_none()


async def add_event(
    session: AsyncSession, task_id: uuid.UUID, stage: str, line: str, redactor: Redactor,
    at: datetime | None = None,
) -> None:
    session.add(TaskEvent(task_id=task_id, stage=stage, line=redactor(line), at=at or now()))


async def last_event_time(session: AsyncSession, task_id: uuid.UUID, stage: str) -> datetime | None:
    return (
        await session.execute(
            select(func.max(TaskEvent.at)).where(TaskEvent.task_id == task_id, TaskEvent.stage == stage)
        )
    ).scalar_one()


async def users_with_queued_tasks(session: AsyncSession) -> list[uuid.UUID]:
    rows = await session.execute(
        select(Task.user_id).where(Task.status == TaskStatus.QUEUED).distinct()
    )
    return list(rows.scalars())


async def active_counts(session: AsyncSession, user_id: uuid.UUID) -> tuple[int, int]:
    """(all active tasks, active wavework tasks) for one user."""
    rows = await session.execute(
        select(Task.pipeline, func.count())
        .where(Task.user_id == user_id, Task.status.in_(TaskStatus.ACTIVE))
        .group_by(Task.pipeline)
    )
    counts = dict(rows.all())
    return sum(counts.values()), counts.get("wavework", 0)


async def lock_queued_for_user(session: AsyncSession, user_id: uuid.UUID) -> list[Task]:
    """Oldest queued tasks of one user, locked so a second replica would skip them."""
    rows = await session.execute(
        select(Task)
        .where(Task.user_id == user_id, Task.status == TaskStatus.QUEUED)
        .order_by(Task.created_at)
        .with_for_update(skip_locked=True)
    )
    return list(rows.scalars())


async def tasks_in(session: AsyncSession, statuses: tuple[str, ...]) -> list[Task]:
    rows = await session.execute(select(Task).where(Task.status.in_(statuses)).order_by(Task.created_at))
    return list(rows.scalars())
