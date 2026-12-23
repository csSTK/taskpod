"""Postgres schema (BUILD_SPEC section 7). All timestamps are UTC."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (BigInteger, Boolean, DateTime, Float, ForeignKey, Integer, LargeBinary, Text,
                        UniqueConstraint, func)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class TaskStatus:
    WAITING = "waiting"  # held until its submitter starts it, or paused until `resume_at` (plan limit)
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
    ALL = (WAITING, QUEUED, STARTING, RUNNING, PUSHING, NEEDS_INPUT, DONE, FAILED, CANCELLED)


class FailureReason:
    NO_TOKEN = "no_token"
    TOKEN_REJECTED = "token_rejected"
    PLAN_LIMIT = "plan_limit"
    CLONE_FAILED = "clone_failed"
    NO_CHANGES = "no_changes"
    TIMEOUT = "timeout"
    DISK_LIMIT = "disk_limit"
    MAX_TURNS = "max_turns"
    PUSH_FAILED = "push_failed"
    PR_FAILED = "pr_failed"
    POD_ERROR = "pod_error"
    PIPELINE_NOT_INSTALLED = "pipeline_not_installed"
    MERGE_CONFLICTS = "merge_conflicts"
    STOPPED = "stopped"  # the agent ended the run on purpose and handed over; work is saved
    INTERNAL = "internal"

    # Not an error of the run: the task page shows these as a warning (yellow), not a failure.
    SOFT = (STOPPED,)


class MergeState:
    """Merging a task's pull request (BUILD_SPEC 9, "Merge"). Set by an admin's request."""
    REQUESTED = "requested"  # waiting for checks; a conflict or an outdated branch gets one fix attempt
    FIXING = "fixing"  # an attempt merges the base branch into the PR branch and resolves conflicts
    FIXED = "fixed"  # after the fix: waiting for checks again, no second fix
    MERGED = "merged"
    FAILED = "failed"  # see merge_detail

    OPEN = (REQUESTED, FIXING, FIXED)
    POLLED = (REQUESTED, FIXED)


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
    # Until when the plan limit of this token (account 1, see taskpod.accounts) is reached; NULL: free.
    token_limited_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accepted_notice_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Bumped to revoke every session of the user (log out everywhere); sessions carry the epoch.
    session_epoch: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Notifications (BUILD_SPEC 15.3): the user's webhook URL, encrypted (vault, purpose "webhook"),
    # and its host for display. The URL itself is never shown again: it is often a secret.
    notify_webhook: Mapped[str | None] = mapped_column(Text)
    notify_webhook_host: Mapped[str | None] = mapped_column(Text)
    # Issue intake (BUILD_SPEC 15.4): the GitHub login whose labelling starts tasks as this user,
    # stored lower-case. Unique: one Taskpod user per login.
    github_login: Mapped[str | None] = mapped_column(Text, unique=True)
    # Jira intake: the Jira account ID (or lower-case email) whose labels start tasks as this user.
    jira_account: Mapped[str | None] = mapped_column(Text, unique=True)
    # Automatic revisions (BUILD_SPEC 9): since when the user lets reviewers' change requests revise
    # their tasks on their token; NULL: off. Only feedback after this time counts.
    auto_revise_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Fixing failing checks: since when the user lets failed checks on their tasks' PRs start a fix.
    auto_fix_ci_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Two-factor authentication (BUILD_SPEC 14, auth/mfa.py), local accounts only. The TOTP
    # secret, encrypted (vault, purpose "totp"); set but not enabled while the user sets it up.
    mfa_secret: Mapped[str | None] = mapped_column(Text)
    mfa_enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The time step of the last accepted code: a code is accepted once.
    mfa_last_step: Mapped[int | None] = mapped_column(BigInteger)
    # JSON list of the SHA-256 of the unused recovery codes.
    mfa_recovery: Mapped[str | None] = mapped_column(Text)
    # Wrong codes in a row, and until when codes are refused after too many.
    mfa_failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    mfa_locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set by an admin: the user cannot log in, their sessions and API tokens end, and nothing new runs.
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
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
    # "Start after": the task this one waits for, and while it still waits, for what (`done`: its PR
    # is opened, `merged`: its PR is merged). `depends_pending` is cleared when the task is released
    # or started by hand; `depends_on` stays as a record.
    depends_on: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tasks.id", ondelete="SET NULL"), index=True)
    depends_pending: Mapped[str | None] = mapped_column(Text)
    # Plan limit (BUILD_SPEC 9): a `waiting` task with `resume_at` is queued again at that time.
    resume_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    plan_limit_resumes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # The submitter's Claude account (taskpod.accounts slot) the current attempt runs on.
    claude_slot: Mapped[int | None] = mapped_column(Integer)
    # Branch the next attempt starts from instead of base_branch (a revision continues its PR branch).
    continue_branch: Mapped[str | None] = mapped_column(Text)
    # When the submitter last asked for a revision: review feedback older than this was already sent.
    revised_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    merge_state: Mapped[str | None] = mapped_column(Text, index=True)
    merge_detail: Mapped[str | None] = mapped_column(Text)
    merge_requested_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    merge_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The PR head the merge was requested for (or Taskpod's own fix commit after it): only this
    # commit is merged. A head pushed by anyone else stops the merge.
    merge_head_sha: Mapped[str | None] = mapped_column(Text)
    # GitHub's own merge of the base branch and that head, noted when a fix attempt starts: the base
    # commit and the resulting tree. A fix with the same parents and tree changed nothing else.
    merge_test_base: Mapped[str | None] = mapped_column(Text)
    merge_test_tree: Mapped[str | None] = mapped_column(Text)
    # With merge_state `failed`: the head an admin has to look at before it is merged.
    merge_review_sha: Mapped[str | None] = mapped_column(Text)
    merged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The last state the submitter was notified of (taskpod.notifications.state_key). NULL: a task
    # from before notifications, which takes its current state without a notification.
    notified_state: Mapped[str | None] = mapped_column(Text, default="")
    # Where the task came from when not typed in: `github_issue` with `source_ref` "owner/name#12",
    # and the issue's page.
    source: Mapped[str | None] = mapped_column(Text)
    # Watching the PR (taskpod.prwatch): revisions started by reviewers, and the PR's state once it
    # is no longer open (merged or closed: no longer watched).
    auto_revisions: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    pr_state: Mapped[str | None] = mapped_column(Text)
    # Fixes of failing checks started by Taskpod, and the PR head the last one was for: one per head.
    ci_fixes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # The pull request was opened although the agent stopped at its final checks (a draft, BUILD_SPEC
    # 9). Cleared by a revision that finishes.
    gate_failed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # When Taskpod opened the pull request (the dashboard's "PRs opened" and time to PR).
    pr_opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ci_fixed_sha: Mapped[str | None] = mapped_column(Text)
    # Tasks submitted together for several repositories share this id (BUILD_SPEC 9, "Batch").
    batch_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    source_ref: Mapped[str | None] = mapped_column(Text)
    source_url: Mapped[str | None] = mapped_column(Text)
    # When the submitter (or an admin) dismissed the failed task. Only means something while the
    # task is `failed`, see `dismissed`; a new attempt clears it.
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def short_id(self) -> str:
        return self.id.hex[:8]

    @property
    def dismissed(self) -> bool:
        return self.status == TaskStatus.FAILED and self.dismissed_at is not None

    @property
    def pr_merged(self) -> bool:
        """Its pull request is merged, by Taskpod or on GitHub."""
        return self.pr_state == "merged" or self.merge_state == MergeState.MERGED or self.merged_at is not None


class TaskEvent(Base):
    __tablename__ = "task_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"), index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    stage: Mapped[str] = mapped_column(Text)
    line: Mapped[str] = mapped_column(Text)


class TaskAttempt(Base):
    """One run of a task (BUILD_SPEC 7): when it waited, ran and ended, and what it used.

    The usage figures come from the runner's termination message; they are null when the pod
    ended without one, and `usage_partial` when the runner had to estimate them.
    """
    __tablename__ = "task_attempts"
    __table_args__ = (UniqueConstraint("task_id", "attempt"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    attempt: Mapped[int] = mapped_column(Integer)
    trigger: Mapped[str] = mapped_column(Text)  # see taskpod.usage.TRIGGERS
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # got a slot, Job created
    pod_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    end_reason: Mapped[str | None] = mapped_column(Text)  # runner result code, or what ended it
    max_turns: Mapped[int | None] = mapped_column(Integer)
    sessions: Mapped[int | None] = mapped_column(Integer)
    turns: Mapped[int | None] = mapped_column(Integer)
    peak_turns: Mapped[int | None] = mapped_column(Integer)  # most turns of one session
    input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger)
    cache_read_tokens: Mapped[int | None] = mapped_column(BigInteger)
    cache_creation_tokens: Mapped[int | None] = mapped_column(BigInteger)
    cost_usd: Mapped[float | None] = mapped_column(Float)  # API-equivalent estimate, not a bill
    models: Mapped[str | None] = mapped_column(Text)  # comma-separated
    usage_partial: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")


class WebhookState:
    NONE = "none"  # the user had no webhook when the notification was made
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"  # gave up after the retries; see webhook_error


class Notification(Base):
    """Something the submitter of a task should hear about (BUILD_SPEC 15.3). The browser polls
    these; the worker sends each to the user's webhook."""
    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    kind: Mapped[str] = mapped_column(Text)  # see taskpod.notifications.KINDS
    text: Mapped[str] = mapped_column(Text)
    webhook_state: Mapped[str] = mapped_column(Text, default=WebhookState.NONE, index=True)
    webhook_attempts: Mapped[int] = mapped_column(Integer, default=0)
    webhook_next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    webhook_error: Mapped[str | None] = mapped_column(Text)


class IntakeItem:
    """Outcomes of intake (BUILD_SPEC 15.4)."""
    CREATED = "created"
    UNLINKED = "unlinked"  # nobody in Taskpod linked the labeller's login
    NOT_READY = "not_ready"  # the user has no token or has not accepted the notice
    REJECTED = "rejected"  # create_task refused it, e.g. a repository outside git.allowedRepos


class IntakeRecord(Base):
    """One label event that was handled: at most one task per time a label was added."""
    __tablename__ = "intake_items"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(Text)  # github_issue, jira_issue
    key: Mapped[str] = mapped_column(Text, unique=True)  # github:<event id>, jira:<issue id>@<history id>
    ref: Mapped[str] = mapped_column(Text)  # owner/name#12
    actor: Mapped[str] = mapped_column(Text)
    outcome: Mapped[str] = mapped_column(Text)
    task_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tasks.id", ondelete="SET NULL"))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ScopeStatus:
    """A scoping chat (BUILD_SPEC 15.1). `queued`/`running`: an agent turn is pending or in a pod."""
    QUEUED = "queued"
    RUNNING = "running"
    IDLE = "idle"
    CLOSED = "closed"

    BUSY = (QUEUED, RUNNING)


class ScopeSession(Base):
    __tablename__ = "scope_sessions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    repo: Mapped[str] = mapped_column(Text)
    base_branch: Mapped[str] = mapped_column(Text, default="main")
    status: Mapped[str] = mapped_column(Text, default=ScopeStatus.QUEUED, index=True)
    turn: Mapped[int] = mapped_column(Integer, default=0)
    job_name: Mapped[str | None] = mapped_column(Text)
    isolation: Mapped[str | None] = mapped_column(Text)
    draft: Mapped[str | None] = mapped_column(Text)
    claude_slot: Mapped[int | None] = mapped_column(Integer)  # the account the current turn runs on
    task_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tasks.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    @property
    def short_id(self) -> str:
        return self.id.hex[:8]


class ScopeMessage(Base):
    __tablename__ = "scope_messages"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scope_sessions.id", ondelete="CASCADE"), index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    role: Mapped[str] = mapped_column(Text)  # user, agent, error, restart (early sandbox death)
    text: Mapped[str] = mapped_column(Text)
    options: Mapped[str | None] = mapped_column(Text)  # JSON list of {label, recommended}
    tools: Mapped[str | None] = mapped_column(Text)  # JSON list of the agent's tool lines this turn


class ScopeAttachment(Base):
    """A screenshot on a user message of a scoping chat (BUILD_SPEC 15.2). `data` is NULL once
    deleted; the row stays so the chat can show that it was there."""
    __tablename__ = "scope_attachments"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scope_sessions.id", ondelete="CASCADE"), index=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("scope_messages.id", ondelete="CASCADE"))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    name: Mapped[str] = mapped_column(Text)
    mime: Mapped[str] = mapped_column(Text)
    size: Mapped[int] = mapped_column(Integer)
    data: Mapped[bytes | None] = mapped_column(LargeBinary)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ApiToken(Base):
    """A personal API token (BUILD_SPEC 14, "API tokens"): `Authorization: Bearer tp_...`. Only
    its SHA-256 is stored; the token is shown once."""
    __tablename__ = "api_tokens"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(Text)
    prefix: Mapped[str] = mapped_column(Text)  # "tp_" and the first characters, to recognise it
    token_hash: Mapped[str] = mapped_column(Text, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TaskTemplate(Base):
    """A saved task form (BUILD_SPEC 15, "Templates"): the user's own, or shared by an admin."""
    __tablename__ = "task_templates"
    __table_args__ = (UniqueConstraint("user_id", "name"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    prompt: Mapped[str] = mapped_column(Text)
    repo: Mapped[str | None] = mapped_column(Text)
    base_branch: Mapped[str | None] = mapped_column(Text)
    shared: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Release(Base):
    """A release an admin made (BUILD_SPEC 9, "Releases"): a branch moved forward or a tag created."""
    __tablename__ = "releases"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    repo: Mapped[str] = mapped_column(Text, index=True)
    kind: Mapped[str] = mapped_column(Text)  # promote or tag
    ref: Mapped[str] = mapped_column(Text)  # the branch moved, or the tag created
    sha: Mapped[str] = mapped_column(Text)
    previous_sha: Mapped[str | None] = mapped_column(Text)
    commits: Mapped[int] = mapped_column(Integer, default=0)
    url: Mapped[str | None] = mapped_column(Text)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class _AppColumns:
    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    app_id: Mapped[str] = mapped_column(Text)
    slug: Mapped[str] = mapped_column(Text)
    html_url: Mapped[str] = mapped_column(Text)
    owner: Mapped[str] = mapped_column(Text)
    private_key: Mapped[str] = mapped_column(Text)  # encrypted, see taskpod.git.app_setup
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class GitHubAppRow(_AppColumns, Base):
    """The GitHub App created on the admin page (manifest flow). One row at most; Helm values win."""
    __tablename__ = "github_app"


class MergeAppRow(_AppColumns, Base):
    """The optional merge App created on the admin page, like GitHubAppRow."""
    __tablename__ = "github_merge_app"


class ClaudeAccount(Base):
    """A user's extra Claude account (slot 2 and up; slot 1 is the token on `users`). The token
    itself is in the vault, Secret `taskpod-user-<user id>-<slot>` (taskpod.accounts)."""
    __tablename__ = "claude_accounts"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    slot: Mapped[int] = mapped_column(Integer, primary_key=True)
    label: Mapped[str] = mapped_column(Text)
    saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    limited_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
