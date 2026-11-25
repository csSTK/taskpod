"""Prometheus metrics (BUILD_SPEC section 17).

Counts by status, queue length and failures by reason come from Postgres at scrape time, so they
are correct after a restart. The duration histogram is recorded by the reconcile loop when a task
ends, so it covers the tasks this process finished.
"""

from __future__ import annotations

from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Gauge, Histogram, generate_latest
from sqlalchemy import func, select

from taskpod.db.models import Task, TaskStatus

REGISTRY = CollectorRegistry(auto_describe=True)

TASKS = Gauge("taskpod_tasks", "Tasks by status", ["status"], registry=REGISTRY)
QUEUE = Gauge("taskpod_queue_length", "Tasks waiting for a free slot (status queued)", registry=REGISTRY)
FAILURES = Gauge("taskpod_task_failures", "Failed tasks by failure reason", ["reason"], registry=REGISTRY)
DURATION = Histogram(
    "taskpod_task_duration_seconds", "Time from start to the end of a task", ["pipeline", "status"],
    buckets=(30, 60, 120, 300, 600, 900, 1800, 3600, 7200, float("inf")), registry=REGISTRY,
)

ALL_STATUSES = (TaskStatus.WAITING, TaskStatus.QUEUED, TaskStatus.STARTING, TaskStatus.RUNNING, TaskStatus.PUSHING,
                TaskStatus.NEEDS_INPUT, TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED)


def observe_finished(task: Task) -> None:
    if task.started_at and task.finished_at:
        DURATION.labels(task.pipeline, task.status).observe((task.finished_at - task.started_at).total_seconds())


async def render(sessionmaker) -> tuple[bytes, str]:
    async with sessionmaker() as s:
        by_status = dict((await s.execute(select(Task.status, func.count()).group_by(Task.status))).all())
        failures = dict((await s.execute(
            select(Task.failure_reason, func.count())
            .where(Task.status == TaskStatus.FAILED).group_by(Task.failure_reason))).all())
    for status in ALL_STATUSES:
        TASKS.labels(status).set(by_status.get(status, 0))
    QUEUE.set(by_status.get(TaskStatus.QUEUED, 0))
    FAILURES.clear()
    for reason, count in failures.items():
        FAILURES.labels(reason or "unknown").set(count)
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST
