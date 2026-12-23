"""Partial work of a failed run (BUILD_SPEC sections 9 and 10.3).

When a run stops early (plan limit, time limit, turn limit, a killed pod), the runner commits what
the agent wrote as a `WIP (taskpod): …` commit and pushes it to the task's work branch, without a
pull request. The task then records its own work branch as `continue_branch`, the same field a
revision uses: the next attempt (the plan limit resume, or "Run again" unless the user starts
fresh) starts from that branch instead of the base, and its prompt tells the agent about the
earlier work.
"""

from __future__ import annotations

from taskpod.db.models import FailureReason, Task, TaskStatus

# Statuses in which the task page shows the partial work: failed or cancelled ("Run again"), or
# paused by the plan limit (the resume continues on it).
SHOWN_IN = (TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.WAITING)


def has_partial_work(task: Task) -> bool:
    """The task's own work branch holds partial work of an earlier run, and still exists.

    A task with a pull request is excluded: there `continue_branch` means a revision.
    """
    return (bool(task.continue_branch) and task.continue_branch == task.work_branch and not task.pr_url
            and task.branch_deleted_at is None)


def can_continue(task: Task) -> bool:
    """A failed or cancelled task whose next run can continue on its partial work."""
    return task.status in (TaskStatus.FAILED, TaskStatus.CANCELLED) and has_partial_work(task)


def can_retry_pull_request(task: Task) -> bool:
    """Finished, but its pull request could not be opened: only that is left to do."""
    return can_continue(task) and task.failure_reason == FailureReason.PR_FAILED and bool(task.commit_sha)


def accept_partial_branch(task: Task, reported: str | None) -> bool:
    """Records a branch the runner reported. Only the task's own work branch is ever accepted."""
    if not reported or reported != task.work_branch or task.pr_url:
        return False
    task.continue_branch = reported
    return True


def links(task: Task, git_host: str) -> dict[str, str] | None:
    """Branch and compare URLs for the task page, while the task's partial work is shown."""
    if task.status not in SHOWN_IN or not has_partial_work(task):
        return None
    repo_url = f"https://{git_host}/{task.repo}"
    return {"branch": task.work_branch, "tree": f"{repo_url}/tree/{task.work_branch}",
            "compare": f"{repo_url}/compare/{task.base_branch}...{task.work_branch}"}


def continue_note(task: Task) -> str:
    """Added to the prompt of a run that continues on earlier partial work."""
    return (
        "\n\n## Earlier partial work\n\n"
        "An earlier run of this task stopped before it finished (for example at a usage limit, the time "
        f"limit or the turn limit). Its partial work is already committed on the branch you are on, "
        f"`{task.work_branch}`, ending in a commit titled `WIP (taskpod): …`. That work is unfinished and "
        "may not build or pass tests. Start by reviewing it, for example with "
        f"`git log --stat {task.base_branch}..HEAD` and `git diff {task.base_branch}...HEAD`. Keep what is "
        "good and continue the task from there; do not start over or revert it without a reason.\n"
    )
