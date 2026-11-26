"""Prometheus metrics (BUILD_SPEC section 17).

Counts by status, queue length, failures by reason and the attempts of the last 30 days come from
Postgres at scrape time, so they are correct after a restart. The histograms and counters are
recorded when a task or an attempt ends, so they cover what this process saw end.
"""

from __future__ import annotations

from datetime import datetime, timezone

from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from sqlalchemy import func, select

from taskpod.db.models import Task, TaskAttempt, TaskStatus

REGISTRY = CollectorRegistry(auto_describe=True)

TASKS = Gauge("taskpod_tasks", "Tasks by status", ["status"], registry=REGISTRY)
QUEUE = Gauge("taskpod_queue_length", "Tasks waiting for a free slot (status queued)", registry=REGISTRY)
FAILURES = Gauge("taskpod_task_failures", "Failed tasks by failure reason", ["reason"], registry=REGISTRY)
DURATION = Histogram(
    "taskpod_task_duration_seconds", "Time from start to the end of a task", ["pipeline", "status"],
    buckets=(30, 60, 120, 300, 600, 900, 1800, 3600, 7200, float("inf")), registry=REGISTRY,
)
# Per attempt (taskpod.usage): to tune TASKPOD_MAX_TURNS and the pipeline timeouts from data.
ATTEMPT_DURATION = Histogram(
    "taskpod_attempt_duration_seconds", "Run time of an attempt, from its pod start to its end",
    ["pipeline", "end_reason"],
    buckets=(60, 300, 600, 1200, 1800, 3600, 7200, 10800, 14400, 21600, 28800, float("inf")), registry=REGISTRY,
)
ATTEMPT_TURNS = Histogram(
    "taskpod_attempt_turns", "Claude Code turns of an attempt (all its sessions)", ["pipeline", "end_reason"],
    buckets=(5, 10, 25, 50, 100, 150, 200, 300, 400, 600, 800, 1200, float("inf")), registry=REGISTRY,
)
ATTEMPT_COST = Counter(
    "taskpod_attempt_api_equivalent_cost_usd", "Claude Code's API-equivalent cost estimate of ended attempts "
    "(not a bill on a subscription)", ["pipeline"], registry=REGISTRY,
)
ATTEMPT_TOKENS = Counter(
    "taskpod_attempt_tokens", "Tokens of ended attempts", ["pipeline", "kind"], registry=REGISTRY,
)
ATTEMPTS_30D = Gauge(
    "taskpod_attempts_last_30d", "Attempts that ran and ended in the last 30 days, by why they ended",
    ["pipeline", "end_reason"], registry=REGISTRY,
)

ALL_STATUSES = (TaskStatus.WAITING, TaskStatus.QUEUED, TaskStatus.STARTING, TaskStatus.RUNNING, TaskStatus.PUSHING,
                TaskStatus.NEEDS_INPUT, TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED)
TOKEN_KINDS = ("input", "output", "cache_read", "cache_creation")


def observe_finished(task: Task) -> None:
    if task.started_at and task.finished_at:
        DURATION.labels(task.pipeline, task.status).observe((task.finished_at - task.started_at).total_seconds())


def _reason_label(reason: str | None) -> str:
    from taskpod.usage import END_REASONS
    return reason if reason in END_REASONS else "other"


def observe_attempt(pipeline: str, row: TaskAttempt) -> None:
    """An attempt ended (taskpod.usage.end_attempt). Attempts that never got a slot are skipped."""
    from taskpod.usage import run_seconds
    if row.started_at is None:
        return
    reason = _reason_label(row.end_reason)
    seconds = run_seconds(row)
    if seconds is not None:
        ATTEMPT_DURATION.labels(pipeline, reason).observe(seconds)
    if row.turns is not None:
        ATTEMPT_TURNS.labels(pipeline, reason).observe(row.turns)
    if row.cost_usd:
        ATTEMPT_COST.labels(pipeline).inc(row.cost_usd)
    for kind in TOKEN_KINDS:
        value = getattr(row, f"{kind}_tokens")
        if value:
            ATTEMPT_TOKENS.labels(pipeline, kind).inc(value)


async def render(sessionmaker) -> tuple[bytes, str]:
    from taskpod.usage import WINDOW
    since = datetime.now(timezone.utc) - WINDOW
    async with sessionmaker() as s:
        by_status = dict((await s.execute(select(Task.status, func.count()).group_by(Task.status))).all())
        failures = dict((await s.execute(
            select(Task.failure_reason, func.count())
            .where(Task.status == TaskStatus.FAILED).group_by(Task.failure_reason))).all())
        attempts = (await s.execute(
            select(Task.pipeline, TaskAttempt.end_reason, func.count())
            .join(Task, Task.id == TaskAttempt.task_id)
            .where(TaskAttempt.ended_at >= since, TaskAttempt.started_at.is_not(None))
            .group_by(Task.pipeline, TaskAttempt.end_reason))).all()
    for status in ALL_STATUSES:
        TASKS.labels(status).set(by_status.get(status, 0))
    QUEUE.set(by_status.get(TaskStatus.QUEUED, 0))
    FAILURES.clear()
    for reason, count in failures.items():
        FAILURES.labels(reason or "unknown").set(count)
    counts: dict[tuple[str, str], int] = {}
    for pipeline, reason, count in attempts:
        key = (pipeline, _reason_label(reason))
        counts[key] = counts.get(key, 0) + count
    ATTEMPTS_30D.clear()
    for (pipeline, reason), count in counts.items():
        ATTEMPTS_30D.labels(pipeline, reason).set(count)
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST
