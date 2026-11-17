"""Postgres schema (BUILD_SPEC section 7). All timestamps are UTC."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class TaskStatus:
    QUEUED = "queued"
    STARTING = "starting"
    RUNNING = "running"
    PUSHING = "pushing"
    NEEDS_INPUT = "needs_input"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"

    ACTIVE = (STARTING, RUNNING, PUSHING)
    WITH_POD = (STARTING, RUNNING)
    TERMINAL = (DONE, FAILED, CANCELLED)


class FailureReason:
    NO_TOKEN = "no_token"
    TOKEN_REJECTED = "token_rejected"
    PLAN_LIMIT = "plan_limit"
    CLONE_FAILED = "clone_failed"
    NO_CHANGES = "no_changes"
    TIMEOUT = "timeout"
    MAX_TURNS = "max_turns"
    PUSH_FAILED = "push_failed"
    PR_FAILED = "pr_failed"
    POD_ERROR = "pod_error"
    PIPELINE_NOT_INSTALLED = "pipeline_not_installed"
    INTERNAL = "internal"


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    subject: Mapped[str] = mapped_column(Text, unique=True)
    email: Mapped[str] = mapped_column(Text, default="")
    display_name: Mapped[str] = mapped_column(Text, default="")
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    password_hash: Mapped[str | None] = mapped_column(Text)
    has_token: Mapped[bool] = mapped_column(Boolean, default=False)
    token_saved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accepted_notice_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    ticket_key: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    prompt: Mapped[str] = mapped_column(Text)
    repo: Mapped[str] = mapped_column(Text)
    base_branch: Mapped[str] = mapped_column(Text, default="main")
    work_branch: Mapped[str] = mapped_column(Text, unique=True)
    pipeline: Mapped[str] = mapped_column(Text, default="plain")
    questions: Mapped[str | None] = mapped_column(Text)
    answers: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, default=TaskStatus.QUEUED, index=True)
    failure_reason: Mapped[str | None] = mapped_column(Text)
    failure_detail: Mapped[str | None] = mapped_column(Text)
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    job_name: Mapped[str | None] = mapped_column(Text)
    isolation: Mapped[str | None] = mapped_column(Text)
    pr_url: Mapped[str | None] = mapped_column(Text)
    commit_sha: Mapped[str | None] = mapped_column(Text)
    summary: Mapped[str | None] = mapped_column(Text)
    branch_deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def short_id(self) -> str:
        return self.id.hex[:8]


class TaskEvent(Base):
    __tablename__ = "task_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"), index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    stage: Mapped[str] = mapped_column(Text)
    line: Mapped[str] = mapped_column(Text)
