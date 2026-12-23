"""Database access. All state lives here and in Kubernetes, none in memory."""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from taskpod import usage
from taskpod.db.models import Task, TaskEvent, TaskStatus, User
from taskpod.questions import format_round
from taskpod.redact import Redactor, clean_text


def now() -> datetime:
    return datetime.now(timezone.utc)


def make_engine(database_url: str) -> AsyncEngine:
    # Up to 30 connections; Postgres allows 100 by default. Requests give theirs back before they
    # wait for the Git host: the reconcile loop, /readyz and every page share this pool.
    # hide_parameters: database errors are logged, and the values may be prompts or password hashes.
    return create_async_engine(database_url, pool_pre_ping=True, pool_size=10, max_overflow=20, hide_parameters=True)


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


_REF_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
_DOTS = re.compile(r"\.{2,}")
_SEPARATORS = re.compile(r"[-.]*-[-.]*")  # a dash with dots around it
MAX_KEY = 60


def work_branch_for(task_id: uuid.UUID, ticket_key: str | None) -> str:
    """`claude/<ticket_key>-<short id>`, or `claude/task-<short id>`. Unique per task.

    Always a valid Git ref name (`git check-ref-format`): the key keeps only letters, digits, `.`,
    `_` and `-`, runs of dots become one, and it neither starts nor ends with a dot or dash. The
    short id always follows it, so it can never end in `.lock`.
    """
    short = task_id.hex[:8]
    key = _REF_UNSAFE.sub("-", ticket_key or "")
    key = _SEPARATORS.sub("-", _DOTS.sub(".", key)).strip("-.")[:MAX_KEY].strip("-.")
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
    hold: bool = False,
    task_id: uuid.UUID | None = None,
) -> Task:
    task_id = task_id or uuid.uuid4()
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
        status=TaskStatus.WAITING if hold else TaskStatus.QUEUED,
        attempt=1,
    )
    session.add(task)
    await session.flush()
    await usage.open_attempt(session, task, "submitted", now())
    return task


async def get_user_by_subject(session: AsyncSession, subject: str) -> User | None:
    return (await session.execute(select(User).where(User.subject == subject))).scalar_one_or_none()


async def add_event(
    session: AsyncSession, task_id: uuid.UUID, stage: str, line: str, redactor: Redactor,
    at: datetime | None = None,
) -> None:
    session.add(TaskEvent(task_id=task_id, stage=stage, line=redactor(clean_text(line)), at=at or now()))


async def last_event_time(session: AsyncSession, task_id: uuid.UUID, stage: str,
                          after_id: int = 0) -> tuple[datetime | None, int]:
    """The time of the newest event of this stage after event `after_id`, and how many have it."""
    row = (await session.execute(
        select(TaskEvent.at, func.count()).where(TaskEvent.task_id == task_id, TaskEvent.stage == stage,
                                                 TaskEvent.id > after_id)
        .group_by(TaskEvent.at).order_by(TaskEvent.at.desc()).limit(1))).first()
    return (row[0], row[1]) if row else (None, 0)


async def job_created_event(session: AsyncSession, task: Task) -> int | None:
    """The id of the event that recorded the task's current Job, None before there was one."""
    return await session.scalar(select(func.max(TaskEvent.id)).where(
        TaskEvent.task_id == task.id, TaskEvent.stage == "orchestrator",
        TaskEvent.line.startswith(f"job {task.job_name} created", autoescape=True)))


async def users_with_queued_tasks(session: AsyncSession) -> list[uuid.UUID]:
    """Users whose queued tasks may start; a disabled user's stay queued."""
    rows = await session.execute(
        select(Task.user_id).join(User, User.id == Task.user_id)
        .where(Task.status == TaskStatus.QUEUED, User.disabled_at.is_(None)).distinct()
    )
    return list(rows.scalars())


async def active_by_pipeline(session: AsyncSession, user_id: uuid.UUID) -> dict[str, int]:
    """Active tasks of one user, per pipeline."""
    rows = await session.execute(
        select(Task.pipeline, func.count())
        .where(Task.user_id == user_id, Task.status.in_(TaskStatus.ACTIVE))
        .group_by(Task.pipeline)
    )
    return dict(rows.all())


async def active_counts(session: AsyncSession, user_id: uuid.UUID) -> tuple[int, int]:
    """(all active tasks, active wavework tasks) for one user."""
    counts = await active_by_pipeline(session, user_id)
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


class NotWaitingForInput(Exception):
    pass


async def answer_task(session: AsyncSession, task: Task, answers: str, redactor: Redactor) -> None:
    """Store one round of answers and requeue the task as its next attempt (BUILD_SPEC 9)."""
    if task.status != TaskStatus.NEEDS_INPUT:
        raise NotWaitingForInput(f"task is {task.status}, not needs_input")
    task.answers = answers
    task.attempt += 1
    task.status = TaskStatus.QUEUED
    for field in ("job_name", "failure_reason", "failure_detail", "started_at", "resume_at"):
        setattr(task, field, None)
    task.plan_limit_resumes = 0
    await usage.open_attempt(session, task, "answers", now())
    await add_event(session, task.id, "answers", answers, redactor)


async def rerun_task(session: AsyncSession, task: Task, *, keep_branch: bool = False) -> None:
    """Requeue a failed or cancelled task as its next attempt (BUILD_SPEC 9).

    From scratch it gets a new work branch: an earlier attempt may have pushed the old one, and the
    runner never force-pushes. `keep_branch` continues on the work branch with the partial work an
    earlier run pushed there (`continue_branch`, set by the worker).
    """
    task.attempt += 1
    if not keep_branch:
        task.work_branch = f"{work_branch_for(task.id, task.ticket_key)}-r{task.attempt}"
        task.continue_branch = None
    task.status = TaskStatus.QUEUED
    for field in ("job_name", "failure_reason", "failure_detail", "summary", "commit_sha", "branch_deleted_at", "dismissed_at",
                  "started_at", "finished_at", "resume_at"):
        setattr(task, field, None)
    task.plan_limit_resumes = 0
    await usage.open_attempt(session, task, "continue" if keep_branch else "run_again", now())
    how = f", continuing on the partial work on {task.work_branch}" if keep_branch else ""
    await add_event(session, task.id, "orchestrator", f"queued again as attempt {task.attempt}{how}", Redactor())


async def retry_pull_request(session: AsyncSession, task: Task) -> None:
    """Back to `pushing` after `pr_failed`: same attempt, the finished work is on the work branch."""
    task.status = TaskStatus.PUSHING
    for field in ("failure_reason", "failure_detail", "dismissed_at", "finished_at", "depends_pending"):
        setattr(task, field, None)
    await add_event(session, task.id, "orchestrator", "opening the pull request again", Redactor())


async def resume_task(session: AsyncSession, task: Task, why: str, trigger: str = "plan_limit_resume") -> None:
    """Queue a task stopped by the plan limit or the time limit again, as its next attempt (BUILD_SPEC 9).

    Same work branch. If the run pushed partial work there, the worker set `continue_branch` to it,
    so this attempt continues on it.
    """
    task.attempt += 1
    task.status = TaskStatus.QUEUED
    task.resume_at = None
    task.job_name = None
    task.started_at = None
    await usage.open_attempt(session, task, trigger, now())
    await add_event(session, task.id, "orchestrator", f"{why}, queued as attempt {task.attempt}", Redactor())


async def lock_due_resumes(session: AsyncSession, at: datetime) -> list[Task]:
    """`waiting` tasks paused by the plan limit whose `resume_at` has passed. One that was set to
    start after another task meanwhile waits for that first (Worker.release_dependents)."""
    rows = await session.execute(
        select(Task)
        .where(Task.status == TaskStatus.WAITING, Task.resume_at.is_not(None), Task.resume_at <= at,
               Task.depends_pending.is_(None))
        .order_by(Task.resume_at)
        .with_for_update(skip_locked=True)
    )
    return list(rows.scalars())


async def revise_task(session: AsyncSession, task: Task, section: str, stage: str, at: datetime | None = None) -> None:
    """Requeue a task with a PR as its next attempt, continuing the PR branch (BUILD_SPEC 9).

    `section` is the revision part of the prompt; it is stored as an event of `stage`. `at`: when
    the review feedback was read; later feedback is for the next revision. `commit_sha` stays: it
    is the PR's head until the attempt pushes.
    """
    task.attempt += 1
    task.continue_branch = task.work_branch
    task.revised_at = at or now()
    task.status = TaskStatus.QUEUED
    # A merge that failed is over: from here on the revision is what the submitter hears about.
    for field in ("job_name", "failure_reason", "failure_detail", "summary", "started_at",
                  "finished_at", "resume_at", "dismissed_at", "merge_state", "merge_detail", "merge_head_sha",
                  "merge_test_base", "merge_test_tree", "merge_review_sha"):
        setattr(task, field, None)
    task.plan_limit_resumes = 0
    await usage.open_attempt(session, task, "revise", now())
    await add_event(session, task.id, stage, section, Redactor())
    await add_event(session, task.id, "orchestrator", f"revision queued as attempt {task.attempt}", Redactor())


async def queue_merge_fix(session: AsyncSession, task: Task, reason: str) -> None:
    """Requeue a task with a PR as its next attempt, which merges the base branch into the PR
    branch and resolves conflicts (BUILD_SPEC 9, "Merge"). Same branch, like a revision."""
    task.attempt += 1
    task.continue_branch = task.work_branch
    task.status = TaskStatus.QUEUED
    for field in ("job_name", "failure_reason", "failure_detail", "summary", "started_at",
                  "finished_at", "resume_at", "dismissed_at"):
        setattr(task, field, None)
    task.plan_limit_resumes = 0
    await usage.open_attempt(session, task, "merge_fix", now())
    await add_event(session, task.id, "orchestrator",
                    f"{reason}: merging {task.base_branch} into {task.work_branch} as attempt {task.attempt}",
                    Redactor())


async def latest_event(session: AsyncSession, task_id: uuid.UUID, stage: str) -> str | None:
    return (await session.execute(
        select(TaskEvent.line).where(TaskEvent.task_id == task_id, TaskEvent.stage == stage)
        .order_by(TaskEvent.id.desc()).limit(1))).scalar_one_or_none()


async def event_lines(session: AsyncSession, task_id: uuid.UUID) -> list[tuple[datetime, str, str]]:
    """Every log line of a task, oldest first: (time, stage, line)."""
    rows = await session.execute(
        select(TaskEvent.at, TaskEvent.stage, TaskEvent.line).where(TaskEvent.task_id == task_id).order_by(TaskEvent.id))
    return [tuple(r) for r in rows.all()]


async def question_rounds(session: AsyncSession, task_id: uuid.UUID) -> list[tuple[str, str]]:
    """All earlier (questions, answers) rounds of a task, oldest first."""
    rows = await session.execute(
        select(TaskEvent.stage, TaskEvent.line)
        .where(TaskEvent.task_id == task_id, TaskEvent.stage.in_(("questions", "answers")))
        .order_by(TaskEvent.id)
    )
    rounds, pending = [], None
    for stage, line in rows.all():
        if stage == "questions":
            pending = line
        elif pending is not None:
            rounds.append((pending, line))
            pending = None
    return rounds


def compose_prompt(prompt: str, rounds: list[tuple[str, str]]) -> str:
    """The task prompt, followed by every earlier round of questions and answers."""
    if not rounds:
        return prompt
    parts = [prompt.rstrip(), "", "## Clarifications", "",
             "Earlier planning runs asked these questions. The submitter's answers follow each round."]
    for number, (questions, answers) in enumerate(rounds, 1):
        parts += ["", f"### Round {number}", "", *format_round(questions, answers)]
    return "\n".join(parts) + "\n"


async def tasks_in(session: AsyncSession, statuses: tuple[str, ...]) -> list[Task]:
    rows = await session.execute(select(Task).where(Task.status.in_(statuses)).order_by(Task.created_at))
    return list(rows.scalars())
