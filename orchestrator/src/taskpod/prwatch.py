"""Watching the pull requests of done tasks (BUILD_SPEC 9, "Automatic revisions").

GitHub does not notify Taskpod (no webhook), so the intake loop also polls the open pull
requests of done tasks whose submitter turned automation on, and revises a task by itself when a
reviewer with write access asks for it:

- a review with **Request changes**, or
- a comment starting with `/taskpod revise`, optionally followed by instructions.

A revision runs on the submitter's Claude token, so only the submitter can turn this on (My token
page), and only feedback written after that counts. At most MAX_AUTO_REVISIONS per task.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select

from taskpod import service
from taskpod.db import repo
from taskpod.db.models import MergeState, Task, TaskStatus, User
from taskpod.git.base import Feedback, GitHostError, pr_number
from taskpod.logs import audit
from taskpod.redact import Redactor

log = logging.getLogger("taskpod.prwatch")

COMMAND = "/taskpod revise"
MAX_AUTO_REVISIONS = 3
WINDOW = timedelta(days=14)  # done tasks older than this are no longer watched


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


def _since(task: Task, user: User) -> datetime:
    return max(t for t in (task.revised_at, user.auto_revise_since) if t is not None)


class PRWatch:
    def __init__(self, settings, sessions, git):
        self.settings = settings
        self.sessions = sessions
        self.git = git

    async def candidates(self, at: datetime) -> list[tuple[Task, User]]:
        async with self.sessions() as s:
            rows = await s.execute(
                select(Task, User).join(User, User.id == Task.user_id).where(
                    User.auto_revise_since.is_not(None),
                    Task.status == TaskStatus.DONE,
                    Task.pr_url.is_not(None),
                    or_(Task.merge_state.is_(None), Task.merge_state == MergeState.FAILED),
                    or_(Task.pr_state.is_(None), Task.pr_state == "open"),
                    Task.auto_revisions < MAX_AUTO_REVISIONS,
                    Task.finished_at > at - WINDOW,
                ))
            return list(rows.all())

    async def poll(self) -> int:
        at = datetime.now(timezone.utc)
        started = 0
        for task, user in await self.candidates(at):
            try:
                started += await self._check(task, user)
            except GitHostError as exc:
                log.warning("watching a pull request failed", extra={"task_id": str(task.id), "error": str(exc)})
        return started

    async def _check(self, task: Task, user: User) -> int:
        number = pr_number(task.pr_url)
        pr = await self.git.pull_request(task.repo, number)
        if pr.state != "open":
            async with self.sessions() as s, s.begin():
                t = await s.get(Task, task.id)
                t.pr_state = pr.state  # merged or closed: never watched again
            return 0
        feedback = await self.git.pull_request_feedback(task.repo, number, _since(task, user))
        why, instructions = trigger(feedback)
        if why is None:
            return 0
        async with self.sessions() as s:
            try:
                async with s.begin():
                    t = await s.get(Task, task.id, with_for_update=True)
                    if t.status != TaskStatus.DONE or t.revised_at != task.revised_at:
                        return 0  # the submitter revised it meanwhile
                    owner = await s.get(User, user.id)
                    await service.revise_task(s, self.settings, self.git, owner, str(task.id), instructions)
                    t.auto_revisions += 1
                    await repo.add_event(s, t.id, "orchestrator",
                                         f"automatic revision {t.auto_revisions} of {MAX_AUTO_REVISIONS}: {why}",
                                         Redactor())
            except service.ServiceError as exc:
                log.warning("automatic revision refused", extra={"task_id": str(task.id), "code": exc.code})
                return 0
        audit(log, "task_auto_revised", task_id=str(task.id), user_id=str(user.id), why=why)
        return 1
