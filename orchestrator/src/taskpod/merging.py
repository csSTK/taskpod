"""Merging a task's pull request (BUILD_SPEC 9, "Merge").

An admin asks for the merge on the task page or through the API. The reconcile loop then polls
the pull request: it merges with a merge commit once GitHub reports it mergeable and its checks
passed. When the PR has conflicts with its base branch, or is behind a base branch that must be
up to date, one more attempt of the task merges the base branch into the PR branch (the runner
does `git merge`; Claude Code resolves conflicts, if any) and pushes. The PR branch is never
rebased: Taskpod never force-pushes.

The head that attempt pushed is read from GitHub. It is merged without another request only when it
is provably what the admin approved plus the base branch (`unapproved`): one merge commit of the
approved head and a base commit with the same tree as GitHub's own test merge of those two. In any
other case (conflicts were resolved, someone pushed, the base moved in between) the merge stops
until an admin has looked at the new head and asks for the merge at that commit.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from taskpod.db.models import MergeState, Task
from taskpod.git.base import CheckStatus, Commit, PullRequestState

STAGE = "merge"  # task_events stage of merge progress lines
# After a merge request, and after the fix attempt pushed, wait this long before merging: GitHub
# needs a moment to compute mergeability and to register the check runs of a new head. Until a
# check run is registered it is neither pending nor failed, so it would count as passed.
SETTLE_SECONDS = 120
HEAD_MOVED = ("The pull request's head moved since the merge was requested; review it and request the "
              "merge again.")
# States that need the base branch merged in; GitHub runs no PR checks while there are conflicts.
NEEDS_FIX = ("dirty", "behind")
MERGEABLE = ("clean", "unstable", "has_hooks")


@dataclass(frozen=True)
class Decision:
    action: str  # wait, fix, merge, merged, fail
    detail: str = ""


def decide(task: Task, pr: PullRequestState, checks: CheckStatus | None, checks_error: str | None = None) -> Decision:
    """What to do with a pull request whose merge was requested. `checks` is None when the PR
    needs its base branch merged in first, or when they could not be read (`checks_error`, e.g.
    the GitHub App lacks Checks: read). Then GitHub's own state decides: `clean` means every
    check passed, `unstable` that some are pending or failed."""
    if pr.state == "merged":
        return Decision("merged", "The pull request was merged on GitHub.")
    if pr.state != "open":
        return Decision("fail", f"Pull request #{pr.number} was closed.")
    if pr.head != task.work_branch:
        return Decision("fail", f"Pull request #{pr.number} no longer uses the branch {task.work_branch}.")
    if pr.base and pr.base != task.base_branch:  # "" when the Git host does not report it
        return Decision("fail", f"Pull request #{pr.number} now targets {pr.base}, not {task.base_branch}.")
    if not task.merge_head_sha or pr.head_sha != task.merge_head_sha:
        return Decision("fail", HEAD_MOVED)
    if pr.draft or pr.mergeable_state == "draft":
        return Decision("fail", f"Pull request #{pr.number} is a draft. Mark it as ready for review on GitHub first.")
    if pr.mergeable_state in NEEDS_FIX:
        what = "has conflicts with" if pr.mergeable_state == "dirty" else "is behind"
        if task.merge_state == MergeState.REQUESTED:
            return Decision("fix", f"The pull request {what} {task.base_branch}")
        return Decision("fail", f"The pull request still {what} {task.base_branch} after merging it in.")
    if pr.mergeable_state == "unknown":
        return Decision("wait", "GitHub is still checking whether the pull request can be merged.")
    if checks is None:
        if pr.mergeable_state in ("clean", "has_hooks"):
            return Decision("merge")
        why = f" Taskpod cannot read the checks ({checks_error}); give the GitHub App Checks: read and " \
              "Commit statuses: read to see which." if checks_error else ""
        return Decision("wait", f"GitHub reports the pull request as {pr.mergeable_state}: checks are pending "
                                f"or failed.{why}")
    if checks.failed:
        return Decision("fail", "Checks failed: " + ", ".join(checks.failed) +
                        ". Fix them (for example with Revise) and request the merge again.")
    if checks.pending:
        return Decision("wait", "Waiting for checks: " + ", ".join(checks.pending))
    if checks.cancelled and pr.mergeable_state not in ("clean", "has_hooks", "blocked"):
        # Nobody replaced the cancelled run: only GitHub knows whether it matters.
        return Decision("fail", "Checks were cancelled: " + ", ".join(checks.cancelled) +
                        ". Run them again on GitHub and request the merge again.")
    if pr.mergeable_state == "blocked":
        return Decision("fail", "GitHub blocks the merge (required reviews or branch rules). "
                                "Merge it on GitHub instead.")
    if pr.mergeable_state in MERGEABLE:
        return Decision("merge")
    return Decision("wait", f"GitHub reports the pull request as {pr.mergeable_state}.")


def note_test_merge(task: Task, pr: PullRequestState, commit: Commit) -> bool:
    """Keeps GitHub's test merge of the approved head into the base branch, to compare a fix with."""
    if pr.base != task.base_branch or len(commit.parents) != 2 or commit.parents[1] != task.merge_head_sha:
        return False  # not computed yet for this head
    task.merge_test_base, task.merge_test_tree = commit.parents[0], commit.tree
    return True


def unapproved(task: Task, head: Commit) -> str | None:
    """Why `head`, the pull request's head after a fix, needs an admin's look before it is merged;
    None when it is the approved head with the base branch merged in and nothing else. Nothing here
    comes from the sandbox: commits are named by their content, and GitHub made the test merge."""
    if len(head.parents) != 2 or head.parents[0] != task.merge_head_sha:
        return f"it is not a single merge of {task.base_branch} into the commit you approved"
    if not task.merge_test_tree or head.parents[1] != task.merge_test_base:
        return (f"{task.base_branch} had conflicts with the pull request or moved meanwhile, so Taskpod cannot "
                "tell that the merge changed nothing else")
    if head.tree != task.merge_test_tree:
        return f"its content differs from GitHub's own merge of {task.base_branch}"
    return None


def settling(task: Task, now: datetime) -> bool:
    """Right after the fix attempt pushed, GitHub may not have registered the new checks yet."""
    return (task.merge_state == MergeState.FIXED and task.finished_at is not None
            and now < task.finished_at + timedelta(seconds=SETTLE_SECONDS))


def too_soon(task: Task, now: datetime) -> bool:
    """Whether a merge must still wait: within SETTLE_SECONDS of the request or of the last push
    Taskpod knows of (the end of the task's last attempt), CI may not have registered its checks."""
    last = max((at for at in (task.merge_requested_at, task.finished_at) if at is not None), default=None)
    return last is not None and now < last + timedelta(seconds=SETTLE_SECONDS)


def gave_up(task: Task, now: datetime, wait_seconds: int) -> bool:
    return task.merge_requested_at is not None and now > task.merge_requested_at + timedelta(seconds=wait_seconds)


def fix_prompt(task: Task, prompt: str, reason: str) -> str:
    """The prompt of the fix attempt. The runner has already run `git merge`; this is only read
    by Claude Code when that left conflicts."""
    return "\n".join([
        f"## Merge `{task.base_branch}` into this pull request",
        "",
        f"{reason}. The pull request is {task.pr_url}, on the branch `{task.work_branch}`.",
        f"`git merge origin/{task.base_branch}` has been run in the repository and stopped with conflicts.",
        "Your job is only to finish that merge:",
        "",
        "- Resolve every conflict (`git diff --name-only --diff-filter=U` lists the files). Keep the intent "
        f"of both sides: the changes of this pull request and what changed on `{task.base_branch}` since.",
        "- Fix what the merge broke elsewhere, for example code that calls something the other side renamed.",
        "- Run the tests that cover the files involved and make them pass.",
        "- Then `git add` the files and `git commit --no-edit` to conclude the merge. Do not rebase, do "
        "not reset, and make no unrelated changes.",
        "- In your final summary, list each conflict and how you resolved it.",
        "",
        "For context, this is the original task of the pull request (it is already done; do not redo it):",
        "",
        "<original-task>",
        prompt.strip(),
        "</original-task>",
    ]) + "\n"
