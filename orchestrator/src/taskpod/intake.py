"""Issue intake (BUILD_SPEC 15.4): an issue labelled `TASKPOD_INTAKE_LABEL` becomes a task.

The GitHub App has no webhook, so the worker polls the allowed repositories every
`intake_poll_seconds` for open issues with the label. For each issue it reads who added the label
last (the `labeled` event): adding a label needs triage access to the repository, so that is the
person who asked for the work. The task runs as the Taskpod user who linked that GitHub login, on
their own Claude token; there is no way to make it run as anyone else.

Each label event is handled once (`intake_items`): removing the label and adding it again asks
for a new task. The labeller vouches for the text they saw, so an issue whose title or body someone
else edited after the label starts nothing until it is labelled again. Taskpod comments on the issue with the task's link, or with why it did not start
one, when the App may write issues.
"""

from __future__ import annotations

import logging
import time
from dataclasses import replace
from datetime import datetime, timezone

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError

from taskpod import service
from taskpod.db.models import IntakeItem, IntakeRecord, User
from taskpod.git.base import INTAKE_MARKER, Feedback, GitHostError, GitHostRateLimited, Issue, LabelEvent
from taskpod.logs import audit
from taskpod.repos import RepoCatalog

log = logging.getLogger("taskpod.intake")

SOURCE = "github_issue"
# Starts Taskpod's Jira comments (ADF has no hidden markers), so they never enter a prompt.
INTAKE_TAG = "[Taskpod]"
MAX_PROMPT = 60_000
MAX_COMMENTS = 30
# What the last poll found, for the admin page. One process runs the worker.
STATUS: dict = {"label": "", "at": None, "repos": 0, "errors": [], "created": 0}


def build_prompt(issue: Issue, actor: str, comments: list[Feedback]) -> str:
    parts = [issue.title.strip(), "", issue.body.strip() or "_The issue has no description._", "", "---",
             f"GitHub issue {issue.repo}#{issue.number} ({issue.url}), handed to Taskpod by @{actor}."]
    if comments:
        parts += ["", "Comments by people with write access to the repository, oldest first:"]
        for c in comments[-MAX_COMMENTS:]:
            parts += ["", f"**@{c.author}** ({c.at:%Y-%m-%d}):", c.body]
    prompt = "\n".join(parts)
    return prompt if len(prompt) <= MAX_PROMPT else prompt[:MAX_PROMPT] + "\n\n[cut: the issue is longer]"


def clean(text: str) -> str:
    """Without what Postgres cannot store: NUL characters and lone surrogates (json.loads lets both in)."""
    return text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def closes_line(task) -> str | None:
    """`Closes #12` for the PR body of a task from an issue of the same repository; the issue's
    link for a Jira issue."""
    if task.source == "jira_issue" and task.source_ref:
        return f"Jira: [{task.source_ref}]({task.source_url})" if task.source_url else f"Jira: {task.source_ref}"
    if task.source != SOURCE or not task.source_ref:
        return None
    repo, _, number = task.source_ref.rpartition("#")
    return f"Closes #{number}" if repo.lower() == task.repo.lower() else f"Closes {task.source_ref}"


def _comment(outcome: str, actor: str, label: str, link: str | None, detail: str = "") -> str:
    if outcome == IntakeItem.CREATED:
        return (f"Taskpod started a task for @{actor}: {link}\n\n"
                "Its pull request will close this issue when it is merged.")
    if outcome == IntakeItem.UNLINKED:
        return (f"@{actor} added the `{label}` label, but no Taskpod user has linked the GitHub account "
                f"`{actor}`. Link it on Taskpod's **My token** page, then remove the label and add it again.")
    if outcome == IntakeItem.NOT_READY:
        return (f"@{actor} added the `{label}` label, but Taskpod cannot start a task for you yet: {detail} "
                "Then remove the label and add it again.")
    return f"@{actor} added the `{label}` label, but Taskpod did not start a task: {detail}"


class Intake:
    def __init__(self, settings, sessions, git, catalog: RepoCatalog | None = None):
        self.settings = settings
        self.sessions = sessions
        self.git = git
        self.catalog = catalog or RepoCatalog(settings, git)
        self._seen: dict[tuple[str, int], datetime] = {}  # issue -> updated_at already looked at
        self._paused_until = 0.0  # monotonic; set when GitHub limits the rate

    async def poll(self) -> int:
        """One pass over the allowed repositories. Returns the number of tasks created."""
        label = self.settings.intake_label
        if not label or time.monotonic() < self._paused_until:
            return 0
        repos = await self.catalog.available()
        errors, created = [], 0
        for repo in repos:
            if time.monotonic() < self._paused_until:
                break
            try:
                issues = await self.git.labeled_issues(repo, label)
            except GitHostRateLimited as exc:  # leave what is left to the tasks
                self._pause(exc, errors)
                break
            except GitHostError as exc:
                errors.append(f"{repo}: {exc}")
                continue
            except Exception as exc:  # one repository's answer must not stop the others
                log.exception("listing labelled issues failed", extra={"repo": repo})
                errors.append(f"{repo}: unexpected error ({type(exc).__name__})")
                continue
            for issue in issues:
                try:
                    created += await self._issue(issue, label)
                except GitHostRateLimited as exc:
                    self._pause(exc, errors)
                    break
                except GitHostError as exc:
                    errors.append(f"{repo}#{issue.number}: {exc}")
                except Exception as exc:  # nor may one issue
                    log.exception("issue intake failed", extra={"ref": f"{repo}#{issue.number}"})
                    errors.append(f"{repo}#{issue.number}: unexpected error ({type(exc).__name__})")
        STATUS.update(label=label, at=datetime.now(timezone.utc), repos=len(repos), errors=errors[:20],
                      created=STATUS.get("created", 0) + created)
        if errors:
            log.warning("issue intake had errors", extra={"errors": errors[:5]})
        return created

    def _pause(self, exc: GitHostRateLimited, errors: list[str]) -> None:
        self._paused_until = time.monotonic() + exc.retry_after
        errors.append(f"GitHub limits the rate, the next check is in {exc.retry_after / 60:.0f} min: {exc}")

    async def _issue(self, issue: Issue, label: str) -> int:
        seen_key = (issue.repo.lower(), issue.number)
        if self._seen.get(seen_key) == issue.updated_at:
            return 0
        event = await self.git.label_event(issue.repo, issue.number, label)
        if event is None or not event.actor:
            self._seen[seen_key] = issue.updated_at
            return 0
        ref = f"{issue.repo}#{issue.number}"
        # The event's ID alone: the repository may be renamed, which must not start its issues again.
        key = f"github:{event.id}"
        if await handled(self.sessions, SOURCE, key, IntakeRecord.key.endswith(f"@{event.id}", autoescape=True)):
            self._seen[seen_key] = issue.updated_at
            return 0

        actor = event.actor
        try:
            outcome, detail, task_id = await self._create(issue, event, ref, key)
            if outcome != IntakeItem.CREATED:
                await record(self.sessions, source=SOURCE, key=key, ref=ref, actor=actor, outcome=outcome)
        except IntegrityError:
            return 0  # handled by another worker meanwhile
        audit(log, "issue_intake", ref=ref, actor=actor, outcome=outcome,
              task_id=str(task_id) if task_id else None)
        link = None
        if task_id:
            base = self.settings.public_url
            link = f"{base}/tasks/{task_id}" if base else f"Taskpod task `{task_id}`"
        body = f"{INTAKE_MARKER} {key} -->\n" + _comment(outcome, actor, label, link, detail)
        try:
            await self.git.comment_on_issue(issue.repo, issue.number, body, f"{INTAKE_MARKER} {key} -->")
        except GitHostError as exc:
            log.warning("could not comment on the issue", extra={"ref": ref, "error": str(exc)})
        self._seen[seen_key] = issue.updated_at
        return 1 if outcome == IntakeItem.CREATED else 0

    async def _create(self, issue: Issue, event: LabelEvent, ref: str, key: str):
        actor = event.actor
        async with self.sessions() as s:
            user = (await s.execute(select(User).where(User.github_login == actor.lower()))).scalar_one_or_none()
        if user is None:
            return IntakeItem.UNLINKED, "", None
        not_ready = readiness(user, "**My token**")
        if not_ready:
            return IntakeItem.NOT_READY, not_ready, None
        text = await self.git.issue_text(issue.repo, issue.number, event.at)
        others = sorted(who for who in text.editors if who.lower() != actor.lower())
        if others:
            names = ", ".join(f"`{who}`" if who else "someone GitHub does not name" for who in others)
            return IntakeItem.REJECTED, (f"the title or description was edited after that, by {names}. "
                                         "Read the issue again, then remove the label and add it again."), None
        issue = replace(issue, title=text.title, body=text.body)
        base = await self.git.default_branch(issue.repo)
        comments = await self.git.issue_comments(issue.repo, issue.number)
        return await create_task(self.sessions, self.settings, user.id, source=SOURCE, key=key, ref=ref, actor=actor,
                                 repo=issue.repo, title=issue.title or f"Issue #{issue.number}",
                                 prompt=build_prompt(issue, actor, comments), base_branch=base, url=issue.url)


# Shared by the GitHub and Jira intake

def readiness(user: User, page: str) -> str | None:
    """Why a linked user cannot get a task yet, or None."""
    if user.disabled_at is not None:
        return "ask a Taskpod admin to enable your account."
    if user.accepted_notice_at is None:
        return "log in to Taskpod once and accept the usage notice."
    if not user.has_token:
        return f"save your Claude token on Taskpod's {page} page."
    return None


async def handled(sessions, source: str, key: str, older) -> bool:
    """Whether the event was handled. `older`: the condition that finds it among the keys of earlier
    versions, which began with the issue's name (`owner/name#12@<event id>`, `SHOP-1@<history id>`)."""
    async with sessions() as s:
        return (await s.execute(select(IntakeRecord.id).where(
            or_(IntakeRecord.key == key, and_(IntakeRecord.source == source, older))).limit(1))).first() is not None


async def record(sessions, *, source: str, key: str, ref: str, actor: str, outcome: str) -> None:
    """Record an event that made no task. Raises IntegrityError if another worker recorded it."""
    async with sessions() as s, s.begin():
        s.add(IntakeRecord(source=source, key=key, ref=ref, actor=actor, outcome=outcome))


async def create_task(sessions, settings, user_id, *, source: str, key: str, ref: str, actor: str, repo: str,
                      title: str, prompt: str, base_branch: str, url: str, ticket_key: str | None = None):
    """(outcome, detail, task id). The task and its intake record share one transaction, so a
    crash cannot leave a task that the next poll would create again."""
    async with sessions() as s:
        try:
            async with s.begin():
                user = await s.get(User, user_id)
                task = await service.create_task(s, settings, user, repo_name=repo, title=clean(title),
                                                 prompt=clean(prompt),
                                                 base_branch=base_branch, ticket_key=ticket_key)
                task.source, task.source_ref, task.source_url = source, ref, url
                s.add(IntakeRecord(source=source, key=key, ref=ref, actor=actor, outcome=IntakeItem.CREATED,
                                   task_id=task.id))
                return IntakeItem.CREATED, "", task.id
        except service.ServiceError as exc:
            return IntakeItem.REJECTED, exc.message, None
