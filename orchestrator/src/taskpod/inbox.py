"""The inbox on the home page (BUILD_SPEC 15, "Inbox"): a person's tasks sorted by what they have to
do next, and failures explained in plain words with the action that fixes them."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, or_, select

from taskpod import partial, service
from taskpod.db.models import FailureReason, Task, TaskStatus, User

# How long finished, failed and cancelled tasks stay in the inbox. Older ones are under All tasks. A
# failed task with saved work stays until its submitter goes on with it or dismisses it.
RECENT = timedelta(days=7)

# Lane key, heading. In this order on the page.
LANES = (
    ("needs_you", "Needs you"),
    ("working", "Working"),
    ("review", "Ready to review"),
    ("done", "Done this week"),
)

# Why a task did not finish, in plain words, and what fixes it: `rerun` runs it again (on its saved
# work, if any), `token` saves a new Claude token, `open` opens the task page to read more. A task
# with a pull request cannot run again: there `rerun` becomes `revise`.
FAILURES = {
    FailureReason.NO_TOKEN: ("You had no Claude token saved when it started.", "token"),
    FailureReason.TOKEN_REJECTED: ("Claude rejected your saved token. It may have expired.", "token"),
    FailureReason.PLAN_LIMIT: ("Your Claude plan's usage limit was reached.", "rerun"),
    FailureReason.CLONE_FAILED: ("The repository could not be cloned. Check that the base branch exists.", "rerun"),
    FailureReason.NO_CHANGES: ("Claude finished without changing any files.", "open"),
    FailureReason.TIMEOUT: ("It ran longer than the time limit.", "rerun"),
    FailureReason.DISK_LIMIT: ("The sandbox ran out of disk space.", "rerun"),
    FailureReason.MAX_TURNS: ("Claude used up its turn limit before it finished.", "rerun"),
    FailureReason.PUSH_FAILED: ("The branch could not be pushed to GitHub.", "rerun"),
    FailureReason.PR_FAILED: ("The work was pushed, but the pull request could not be opened.", "rerun"),
    FailureReason.POD_ERROR: ("The sandbox stopped without a result.", "rerun"),
    FailureReason.PIPELINE_NOT_INSTALLED: ("This repository has no wavework pipeline. An admin has to add it.",
                                           "open"),
    FailureReason.MERGE_CONFLICTS: ("Merging left conflicts that Claude could not resolve.", "open"),
    FailureReason.STOPPED: ("Claude stopped on purpose and handed over. Its work is saved.", "open"),
}
UNKNOWN_FAILURE = ("Something went wrong inside Taskpod.", "rerun")


def explain(task: Task) -> dict:
    """What went wrong with a failed task, and the action that fixes it."""
    text, action = FAILURES.get(task.failure_reason or "", UNKNOWN_FAILURE)
    if action == "rerun" and task.pr_url:
        action = "revise"
    return {"text": text, "action": action}


def _recent(task: Task, now: datetime) -> bool:
    return (task.finished_at or task.created_at) >= now - RECENT


def lane(task: Task, now: datetime) -> str | None:
    """The inbox lane of a task, or None when it is dismissed or old enough to leave the inbox."""
    status = task.status
    if status == TaskStatus.NEEDS_INPUT:
        return "needs_you"
    if status == TaskStatus.WAITING:
        # Saved for later waits for its submitter; a plan limit or "start after" waits by itself.
        return "working" if task.resume_at or task.depends_pending else "needs_you"
    if status in (TaskStatus.QUEUED, *TaskStatus.ACTIVE):
        return "working"
    if status == TaskStatus.FAILED:
        if task.dismissed:
            return None
        if not task.pr_merged and task.pr_state != "closed":  # else settled, like a done task
            return "needs_you" if _recent(task, now) or partial.has_partial_work(task) else None
    if status == TaskStatus.DONE and task.pr_url and not task.pr_merged and task.pr_state in (None, "open"):
        return "review"
    return "done" if _recent(task, now) else None


async def load(s, user: User, now: datetime) -> list[Task]:
    """The user's tasks that `lane` may put on the page, newest first: all that are not over yet, and
    those of the last days."""
    rows = await s.execute(select(Task).where(
        Task.user_id == user.id,
        or_(service.unsettled_sql(), func.coalesce(Task.finished_at, Task.created_at) >= now - RECENT),
    ).order_by(Task.created_at.desc(), Task.id))
    return list(rows.scalars())


def build(tasks: list[Task], now: datetime) -> list[dict]:
    """The lanes with their tasks, newest first within each lane."""
    by_lane: dict[str, list[Task]] = {key: [] for key, _ in LANES}
    for t in tasks:
        key = lane(t, now)
        if key is not None:
            by_lane[key].append(t)
    return [{"key": key, "label": label, "tasks": by_lane[key]} for key, label in LANES]


def headline(lanes: list[dict]) -> str:
    """The inbox's heading: how many tasks wait for the person."""
    n = len(lanes[0]["tasks"])
    if n == 0:
        return "Nothing needs you"
    return f"{n} task{'s' if n != 1 else ''} need{'s' if n == 1 else ''} you"
