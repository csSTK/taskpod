"""Watching the pull requests of done tasks (BUILD_SPEC 9, "Automatic revisions").

GitHub does not notify Taskpod (no webhook), so the intake loop also polls the open pull
requests of done tasks whose submitter turned automation on, and revises a task by itself when a
reviewer with write access asks for it:

- a review with **Request changes**, or
- a comment starting with `/taskpod revise`, optionally followed by instructions.

A revision runs on the submitter's Claude token, so only the submitter can turn this on (My token
page), and only feedback written after that counts. At most MAX_AUTO_REVISIONS per task.

With its own opt-in, it also fixes failing checks (BUILD_SPEC 9, "Fixing failing checks"): when
the checks of the PR's head have all finished, some failed, and the head is still the task's own
commit, it starts one revision per head with the failures' output, annotations and log tails, at
most MAX_CI_FIXES per task.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select

from taskpod import service
from taskpod.db import repo
from taskpod.db.models import MergeState, Task, TaskStatus, User
from taskpod.git.base import CheckFailure, Feedback, GitHostError, pr_number
from taskpod.logs import audit
from taskpod.redact import Redactor

log = logging.getLogger("taskpod.prwatch")

COMMAND = "/taskpod revise"
MAX_AUTO_REVISIONS = 3
MAX_CI_FIXES = 2
MAX_CI_CHARS = 18_000  # the revision's instructions may hold 20,000
WINDOW = timedelta(days=14)  # done tasks older than this are no longer watched
STATE_WINDOW = timedelta(days=60)  # PRs whose merge or close the dashboard still waits for
STATE_INTERVAL = timedelta(minutes=15)
STATE_BATCH = 40  # PR reads per poll, at most


def trigger(feedback: list[Feedback]) -> tuple[str | None, str]:
    """(why, instructions): why the feedback asks for a revision (None: it does not), and the
    instructions given after `/taskpod revise` commands, in order."""
    why, instructions = None, []
    for f in feedback:
        body = (f.body or "").strip()
        if f.kind == "review" and f.state == "changes_requested":
            why = why or f"@{f.author} requested changes"
        if f.kind in ("comment", "review", "review_comment") and body.lower().startswith(COMMAND):
            why = why or f"@{f.author} commented {COMMAND}"
            rest = body[len(COMMAND):].strip()
            if rest:
                instructions.append(rest)
    return why, "\n\n".join(instructions)


def ci_instructions(sha: str, failures: list[CheckFailure]) -> str:
    """The revision instructions for failing checks, cut to MAX_CI_CHARS."""
    head = [f"The checks of this pull request's head commit `{sha[:12]}` failed. Find the cause of each "
            "failure below, fix it in the code (or the tests, if a test is wrong), and run the failing "
            "check's command locally if you can. Do not disable, skip or weaken checks to make them pass."]
    blocks = []
    for f in failures:
        lines = [f"### {f.name} ({f.conclusion})" + (f" {f.url}" if f.url else "")]
        if f.output:
            lines += ["", f.output]
        if f.annotations:
            lines += ["", "Annotations:"] + [f"- {a}" for a in f.annotations[:30]]
        if f.log_tail:
            lines += ["", "End of the job log:", "```", f.log_tail, "```"]
        blocks.append("\n".join(lines))
    text = "\n\n".join(head + blocks)
    return text if len(text) <= MAX_CI_CHARS else text[:MAX_CI_CHARS] + "\n\n[cut: more output than fits]"


def _since(task: Task, user: User) -> datetime:
    return max(t for t in (task.revised_at, user.auto_revise_since) if t is not None)


class PRWatch:
    def __init__(self, settings, sessions, git):
        self.settings = settings
        self.sessions = sessions
        self.git = git
        self._checked: dict = {}  # task id -> when its PR was last read

    async def candidates(self, at: datetime) -> list[tuple[Task, User]]:
        async with self.sessions() as s:
            rows = await s.execute(
                select(Task, User).join(User, User.id == Task.user_id).where(
                    or_(User.auto_revise_since.is_not(None), User.auto_fix_ci_since.is_not(None)),
                    User.disabled_at.is_(None),
                    Task.status == TaskStatus.DONE,
                    Task.pr_url.is_not(None),
                    or_(Task.merge_state.is_(None), Task.merge_state == MergeState.FAILED),
                    or_(Task.pr_state.is_(None), Task.pr_state == "open"),
                    Task.finished_at > at - WINDOW,
                ))
            return list(rows.all())

    async def poll(self) -> int:
        at = datetime.now(timezone.utc)
        started = 0
        for task, user in await self.candidates(at):
            self._checked[task.id] = at
            try:
                started += await self._check(task, user)
            except GitHostError as exc:
                log.warning("watching a pull request failed", extra={"task_id": str(task.id), "error": str(exc)})
        await self.refresh_states(at)
        return started

    async def refresh_states(self, at: datetime) -> int:
        """Record which PRs of recent finished tasks (also ones whose later revision or merge fix
        failed: the PR can be merged on GitHub all the same) were merged or closed, and when (the dashboard's
        merge rate and time to merge), for every user, every STATE_INTERVAL per PR."""
        async with self.sessions() as s:
            rows = (await s.execute(
                select(Task).where(
                    Task.status.in_(TaskStatus.TERMINAL), Task.pr_url.is_not(None),
                    or_(Task.pr_state.is_(None), Task.pr_state == "open"),
                    or_(Task.merge_state.is_(None), Task.merge_state == MergeState.FAILED),
                    Task.finished_at > at - STATE_WINDOW,
                ).order_by(Task.finished_at.desc()))).scalars().all()
        due = [t for t in rows if at - self._checked.get(t.id, at - STATE_INTERVAL) >= STATE_INTERVAL][:STATE_BATCH]
        changed = 0
        for task in due:
            self._checked[task.id] = at
            try:
                pr = await self.git.pull_request(task.repo, pr_number(task.pr_url))
            except GitHostError as exc:
                log.warning("reading a pull request failed", extra={"task_id": str(task.id), "error": str(exc)})
                continue
            if pr.state == "open":
                continue
            async with self.sessions() as s, s.begin():
                t = await s.get(Task, task.id)
                t.pr_state = pr.state
                if pr.state == "merged" and t.merged_at is None:
                    t.merged_at = pr.merged_at or at
            changed += 1
        return changed

    async def _check(self, task: Task, user: User) -> int:
        number = pr_number(task.pr_url)
        pr = await self.git.pull_request(task.repo, number)
        if pr.state != "open":
            async with self.sessions() as s, s.begin():
                t = await s.get(Task, task.id)
                t.pr_state = pr.state  # merged or closed: never watched again
                if pr.state == "merged" and t.merged_at is None:
                    t.merged_at = pr.merged_at or datetime.now(timezone.utc)
            return 0
        if user.auto_revise_since is not None and task.auto_revisions < MAX_AUTO_REVISIONS:
            feedback = await self.git.pull_request_feedback(task.repo, number, _since(task, user))
            why, instructions = trigger(feedback)
            if why is not None:
                return await self._revise(task, user, instructions, why, "auto_revisions", MAX_AUTO_REVISIONS)
        if user.auto_fix_ci_since is not None and task.ci_fixes < MAX_CI_FIXES:
            return await self._ci(task, user, pr.head_sha)
        return 0

    async def _ci(self, task: Task, user: User, head: str) -> int:
        if not head or head == task.ci_fixed_sha or task.finished_at < user.auto_fix_ci_since:
            return 0
        if task.commit_sha and not (head.startswith(task.commit_sha) or task.commit_sha.startswith(head)):
            return 0  # someone else pushed to the PR: their commit, their checks
        status = await self.git.check_status(task.repo, head)
        if status.pending or not status.failed:
            return 0
        failures = await self.git.failed_checks(task.repo, head)
        if not failures:
            return 0
        names = ", ".join(sorted({f.name for f in failures}))
        return await self._revise(task, user, ci_instructions(head, failures), f"failing checks: {names}",
                                  "ci_fixes", MAX_CI_FIXES, head=head)

    async def _revise(self, task: Task, user: User, instructions: str, why: str, counter: str, cap: int,
                      head: str | None = None) -> int:
        async with self.sessions() as s:
            try:
                async with s.begin():
                    t = await s.get(Task, task.id, with_for_update=True)
                    if t.status != TaskStatus.DONE or t.revised_at != task.revised_at:
                        return 0  # the submitter revised it meanwhile
                    owner = await s.get(User, user.id)
                    await service.revise_task(s, self.settings, self.git, owner, str(task.id), instructions)
                    setattr(t, counter, getattr(t, counter) + 1)
                    if head:
                        t.ci_fixed_sha = head
                    kind = "fix of failing checks" if head else "automatic revision"
                    await repo.add_event(s, t.id, "orchestrator", f"{kind} {getattr(t, counter)} of {cap}: {why}",
                                         Redactor())
            except service.ServiceError as exc:
                log.warning("automatic revision refused", extra={"task_id": str(task.id), "code": exc.code})
                return 0
        audit(log, "task_auto_revised", task_id=str(task.id), user_id=str(user.id), why=why)
        return 1
