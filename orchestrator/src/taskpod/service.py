"""What users can do, shared by the JSON API and the task page (BUILD_SPEC sections 8 and 15).

Every operation takes the acting user from the session. There is no parameter to act for
someone else.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from taskpod import questions, revise, scope, vault
from taskpod.config import Settings
from taskpod.db import repo
from taskpod.db.models import ScopeMessage, ScopeSession, ScopeStatus, Task, TaskStatus, User
from taskpod.git.base import GitHostError, pr_number
from taskpod.logs import audit
from taskpod.redact import Redactor

log = logging.getLogger("taskpod.service")

TOKEN_LIFETIME = timedelta(days=365)
EXPIRY_WARNING = timedelta(days=30)
CANCELLABLE = (TaskStatus.WAITING, TaskStatus.QUEUED, TaskStatus.STARTING, TaskStatus.RUNNING, TaskStatus.NEEDS_INPUT)

_TOKEN_SHAPES = {
    # `claude setup-token` output, and Anthropic API keys
    "token": re.compile(r"^sk-ant-oat\d\d-[A-Za-z0-9_-]{20,}$"),
    "api_key": re.compile(r"^sk-ant-api\d\d-[A-Za-z0-9_-]{20,}$"),
}
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BRANCH = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}$")  # no leading '-', '.' or '/'


class ServiceError(Exception):
    """A rejected request. `code` is machine-readable, `status` the HTTP status."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def me(user: User, settings: Settings) -> dict:
    expiring = bool(user.token_expires_at and user.token_expires_at - repo.now() < EXPIRY_WARNING)
    return {
        "id": str(user.id),
        "subject": user.subject,
        "email": user.email,
        "display_name": user.display_name,
        "is_admin": user.is_admin,
        "has_token": user.has_token,
        "credential_kind": settings.credential_kind,
        "token_saved_at": user.token_saved_at.isoformat() if user.token_saved_at else None,
        "token_expires_at": user.token_expires_at.isoformat() if user.token_expires_at else None,
        "token_expiring": expiring,
        "accepted_notice": user.accepted_notice_at is not None,
    }


def task_json(task: Task, *, with_prompt: bool = True) -> dict:
    data = {
        "id": str(task.id),
        "user_id": str(task.user_id),
        "ticket_key": task.ticket_key,
        "title": task.title,
        "repo": task.repo,
        "base_branch": task.base_branch,
        "work_branch": task.work_branch,
        "pipeline": task.pipeline,
        "status": task.status,
        "failure_reason": task.failure_reason,
        "failure_detail": task.failure_detail,
        "isolation": task.isolation,
        "attempt": task.attempt,
        "questions": task.questions,
        # The same questions, normalized: what POST .../answer expects one answer for each.
        "question_items": [
            {"id": q.id, "question": q.question, "context": q.context,
             "options": [{"label": o.label, "detail": o.detail, "recommended": o.recommended}
                         for o in q.options]}
            for q in questions.parse_questions(task.questions)
        ],
        "summary": task.summary,
        "pr_url": task.pr_url,
        "commit_sha": task.commit_sha,
        "continue_branch": task.continue_branch,
        "revised_at": task.revised_at.isoformat() if task.revised_at else None,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "started_at": task.started_at.isoformat() if task.started_at else None,
        "finished_at": task.finished_at.isoformat() if task.finished_at else None,
    }
    if with_prompt:
        data["prompt"] = task.prompt
    return data


async def accept_notice(s: AsyncSession, user: User) -> None:
    if user.accepted_notice_at is None:
        user.accepted_notice_at = repo.now()
        audit(log, "notice_accepted", user_id=str(user.id))


async def save_token(s: AsyncSession, cluster, settings: Settings, user: User, token: str) -> None:
    token = (token or "").strip()
    kind = settings.credential_kind
    if not _TOKEN_SHAPES[kind].match(token):
        expected = "an Anthropic API key (sk-ant-api…)" if kind == "api_key" else \
            "a token from `claude setup-token` (sk-ant-oat…)"
        raise ServiceError(422, "invalid_token", f"That doesn't look like {expected}.")
    stored = vault.encrypt(vault.load_master_key(settings.master_key), user.id, token)
    await cluster.write_user_secret(vault.user_secret_name(user.id), stored)
    saved = repo.now()
    user.has_token = True
    user.token_saved_at = saved
    # Setup tokens are valid for a year; API keys have no fixed expiry.
    user.token_expires_at = saved + TOKEN_LIFETIME if kind == "token" else None
    audit(log, "token_saved", user_id=str(user.id), kind=kind)


async def delete_token(s: AsyncSession, cluster, user: User) -> None:
    await cluster.delete_user_secret(vault.user_secret_name(user.id))
    user.has_token = False
    user.token_saved_at = None
    user.token_expires_at = None
    audit(log, "token_deleted", user_id=str(user.id))


async def create_task(s: AsyncSession, settings: Settings, user: User, *, repo_name: str, title: str,
                      prompt: str, ticket_key: str | None = None, base_branch: str | None = None,
                      hold: bool = False) -> Task:
    if user.accepted_notice_at is None:
        raise ServiceError(403, "notice_not_accepted", "Accept the usage notice first.")
    if not user.has_token:
        raise ServiceError(409, "no_token", "Save your Claude token before you submit a task.")
    repo_name = (repo_name or "").strip()
    if not _REPO.match(repo_name) or not settings.repo_allowed(repo_name):
        raise ServiceError(403, "repo_not_allowed", f"{repo_name or 'This repository'} is not an allowed repository.")
    title, prompt = (title or "").strip(), (prompt or "").strip()
    if not title or not prompt:
        raise ServiceError(422, "invalid_task", "Title and prompt are required.")
    base_branch = (base_branch or "main").strip()
    if not _BRANCH.match(base_branch) or ".." in base_branch:
        raise ServiceError(422, "invalid_task", "That is not a valid branch name.")
    task = await repo.create_task(
        s, user=user, repo=repo_name, title=title[:300], prompt=prompt, pipeline=settings.pipeline_for(repo_name),
        ticket_key=(ticket_key or "").strip()[:100] or None, base_branch=base_branch, hold=hold,
    )
    audit(log, "task_submitted", user_id=str(user.id), task_id=str(task.id), repo=repo_name, pipeline=task.pipeline)
    return task


async def visible_tasks(s: AsyncSession, user: User, *, all_users: bool = False, limit: int = 200) -> list[Task]:
    query = select(Task).order_by(Task.created_at.desc()).limit(limit)
    if not (all_users and user.is_admin):
        query = query.where(Task.user_id == user.id)
    return list((await s.execute(query)).scalars())


async def get_task(s: AsyncSession, user: User, task_id: str, *, lock: bool = False) -> Task:
    """The task, if this user may see it (its submitter, or an admin). 404 otherwise."""
    try:
        tid = uuid.UUID(str(task_id))
    except ValueError:
        raise ServiceError(404, "not_found", "No such task.") from None
    task = await s.get(Task, tid, with_for_update=lock)
    if task is None or (task.user_id != user.id and not user.is_admin):
        raise ServiceError(404, "not_found", "No such task.")
    return task


async def cancel_task(s: AsyncSession, user: User, task_id: str) -> Task:
    task = await get_task(s, user, task_id, lock=True)
    if task.status not in CANCELLABLE:
        raise ServiceError(409, "not_cancellable", f"A task that is {task.status} cannot be cancelled.")
    task.status = TaskStatus.CANCELLED
    task.finished_at = repo.now()
    who = "its submitter" if task.user_id == user.id else f"admin {user.subject}"
    await repo.add_event(s, task.id, "orchestrator", f"cancelled by {who}", Redactor())
    audit(log, "task_cancelled", user_id=str(user.id), task_id=str(task.id))
    # The reconcile loop deletes the Job and Secret on its next tick (sweep).
    return task


def can_rerun(task: Task) -> bool:
    return task.status in (TaskStatus.FAILED, TaskStatus.CANCELLED) and not task.pr_url


async def _own_task_to_run(s: AsyncSession, settings: Settings, user: User, task_id: str) -> Task:
    """The locked task, checked like a new submission: it will run on this user's Claude seat."""
    task = await get_task(s, user, task_id, lock=True)
    if task.user_id != user.id:
        raise ServiceError(403, "not_submitter", "Only the submitter can start a task.")
    if not user.has_token:
        raise ServiceError(409, "no_token", "Save your Claude token before you start a task.")
    if not settings.repo_allowed(task.repo):
        raise ServiceError(403, "repo_not_allowed", f"{task.repo} is not an allowed repository.")
    return task


async def start_task(s: AsyncSession, settings: Settings, user: User, task_id: str) -> Task:
    """Queues a `waiting` task."""
    task = await _own_task_to_run(s, settings, user, task_id)
    if task.status != TaskStatus.WAITING:
        raise ServiceError(409, "not_waiting", f"A task that is {task.status} cannot be started.")
    task.status = TaskStatus.QUEUED
    await repo.add_event(s, task.id, "orchestrator", "started by its submitter", Redactor())
    audit(log, "task_started", user_id=str(user.id), task_id=str(task.id))
    return task


async def rerun_task(s: AsyncSession, settings: Settings, user: User, task_id: str) -> Task:
    """Queues a failed or cancelled task again, from scratch, with its earlier answers."""
    task = await _own_task_to_run(s, settings, user, task_id)
    if not can_rerun(task):
        raise ServiceError(409, "not_rerunnable", "Only a failed or cancelled task without a pull request can run again.")
    await repo.rerun_task(s, task)
    audit(log, "task_rerun", user_id=str(user.id), task_id=str(task.id), attempt=task.attempt)
    return task


def can_revise(task: Task) -> bool:
    """Finished with a PR: done, or an earlier revision that failed or was cancelled."""
    return task.status in TaskStatus.TERMINAL and pr_number(task.pr_url) is not None


async def revise_task(s: AsyncSession, settings: Settings, git, user: User, task_id: str,
                      instructions: str = "") -> Task:
    """Queues a done task again on its PR branch, with the PR's new review feedback (BUILD_SPEC 9)."""
    task = await _own_task_to_run(s, settings, user, task_id)
    if not can_revise(task):
        raise ServiceError(409, "not_revisable", "Only a finished task with a pull request can be revised.")
    number = pr_number(task.pr_url)
    try:
        pr = await git.pull_request(task.repo, number)
        if pr.state != "open":
            raise ServiceError(409, f"pr_{pr.state}", f"Pull request #{number} is {pr.state}; it cannot be revised.")
        if pr.head != task.work_branch:
            raise ServiceError(409, "pr_branch_changed",
                               f"Pull request #{number} no longer uses the branch {task.work_branch}.")
        feedback = await git.pull_request_feedback(task.repo, number, task.revised_at)
    except GitHostError as exc:
        raise ServiceError(502, "git_host_error", f"Could not read the pull request: {exc}") from None
    instructions = (instructions or "").strip()
    if len(instructions) > revise.MAX_INSTRUCTIONS_CHARS:
        raise ServiceError(422, "invalid_revision", "The instructions are too long.")
    if not feedback and not instructions:
        raise ServiceError(422, "nothing_to_revise",
                           "There is no new review feedback on the pull request. Add instructions for the revision.")
    section = revise.revision_section(task, feedback, instructions, first=task.revised_at is None)
    await repo.revise_task(s, task, section, revise.STAGE)
    audit(log, "task_revised", user_id=str(user.id), task_id=str(task.id), attempt=task.attempt,
          feedback=len(feedback))
    return task


async def answer_task(s: AsyncSession, user: User, task_id: str, answers: str | list[dict]) -> Task:
    """Answers a `needs_input` task: plain text, or one `{id, choice, note}` per question."""
    task = await get_task(s, user, task_id, lock=True)
    if task.user_id != user.id:
        raise ServiceError(403, "not_submitter", "Only the submitter can answer a task's questions.")
    if task.status != TaskStatus.NEEDS_INPUT:
        raise ServiceError(409, "not_needs_input", f"task is {task.status}, not needs_input")
    if isinstance(answers, list):
        try:
            text = questions.encode_answers(questions.parse_questions(task.questions), answers)
        except questions.InvalidAnswers as exc:
            raise ServiceError(422, "invalid_answers", str(exc)) from None
    else:
        text = (answers or "").strip()
        if not text:
            raise ServiceError(422, "invalid_answers", "Answers are required.")
    try:
        await repo.answer_task(s, task, text, Redactor())
    except repo.NotWaitingForInput as exc:
        raise ServiceError(409, "not_needs_input", str(exc)) from None
    audit(log, "task_answered", user_id=str(user.id), task_id=str(task.id))
    return task


async def list_users(s: AsyncSession) -> list[User]:
    return list((await s.execute(select(User).order_by(User.created_at))).scalars())


# Scoping chats (BUILD_SPEC 15.1)

def _check_repo_and_branch(settings: Settings, user: User, repo_name: str, base_branch: str | None) -> tuple[str, str]:
    if user.accepted_notice_at is None:
        raise ServiceError(403, "notice_not_accepted", "Accept the usage notice first.")
    if not user.has_token:
        raise ServiceError(409, "no_token", "Save your Claude token before you start a scoping chat.")
    repo_name = (repo_name or "").strip()
    if not _REPO.match(repo_name) or not settings.repo_allowed(repo_name):
        raise ServiceError(403, "repo_not_allowed", f"{repo_name or 'This repository'} is not an allowed repository.")
    base_branch = (base_branch or "main").strip()
    if not _BRANCH.match(base_branch) or ".." in base_branch:
        raise ServiceError(422, "invalid_scope", "That is not a valid branch name.")
    return repo_name, base_branch


def _message_text(text: str) -> str:
    text = (text or "").strip()
    if not text:
        raise ServiceError(422, "invalid_message", "Write a message first.")
    if len(text) > scope.MAX_MESSAGE:
        raise ServiceError(422, "invalid_message", f"Messages are limited to {scope.MAX_MESSAGE} characters.")
    return text


async def create_scope(s: AsyncSession, settings: Settings, user: User, *, repo_name: str, message: str,
                       base_branch: str | None = None) -> ScopeSession:
    repo_name, base_branch = _check_repo_and_branch(settings, user, repo_name, base_branch)
    text = _message_text(message)
    sc = ScopeSession(id=uuid.uuid4(), user_id=user.id, repo=repo_name, base_branch=base_branch,
                      status=ScopeStatus.QUEUED, turn=0)
    s.add(sc)
    await s.flush()
    s.add(ScopeMessage(session_id=sc.id, role="user", text=text))
    audit(log, "scope_created", user_id=str(user.id), scope_id=str(sc.id), repo=repo_name)
    return sc


async def get_scope(s: AsyncSession, user: User, scope_id: str, *, lock: bool = False) -> ScopeSession:
    """The scoping chat, if it is this user's. Chats are private: admins don't see others' chats."""
    try:
        sid = uuid.UUID(str(scope_id))
    except ValueError:
        raise ServiceError(404, "not_found", "No such scoping chat.") from None
    sc = await s.get(ScopeSession, sid, with_for_update=lock)
    if sc is None or sc.user_id != user.id:
        raise ServiceError(404, "not_found", "No such scoping chat.")
    return sc


async def scope_messages(s: AsyncSession, sc: ScopeSession) -> list[ScopeMessage]:
    rows = await s.execute(select(ScopeMessage).where(ScopeMessage.session_id == sc.id).order_by(ScopeMessage.id))
    return list(rows.scalars())


async def list_scopes(s: AsyncSession, user: User) -> list[ScopeSession]:
    rows = await s.execute(select(ScopeSession).where(ScopeSession.user_id == user.id)
                           .order_by(ScopeSession.updated_at.desc()).limit(100))
    return list(rows.scalars())


async def add_scope_message(s: AsyncSession, user: User, scope_id: str, message: str) -> ScopeSession:
    sc = await get_scope(s, user, scope_id, lock=True)
    text = _message_text(message)
    if sc.status in ScopeStatus.BUSY:
        raise ServiceError(409, "scope_busy", "The agent is still answering. Wait for its reply.")
    if sc.status == ScopeStatus.CLOSED:
        raise ServiceError(409, "scope_closed", "This scoping chat is closed.")
    if not user.has_token:
        raise ServiceError(409, "no_token", "Save your Claude token before you continue.")
    s.add(ScopeMessage(session_id=sc.id, role="user", text=text))
    sc.status = ScopeStatus.QUEUED
    sc.updated_at = repo.now()
    return sc


async def close_scope(s: AsyncSession, user: User, scope_id: str) -> ScopeSession:
    sc = await get_scope(s, user, scope_id, lock=True)
    if sc.status in ScopeStatus.BUSY:
        raise ServiceError(409, "scope_busy", "The agent is still answering. Wait for its reply.")
    sc.status = ScopeStatus.CLOSED
    sc.updated_at = repo.now()
    return sc


def scope_json(sc: ScopeSession, messages: list[ScopeMessage]) -> dict:
    draft = scope.load_draft(sc.draft)
    return {
        "scope_id": str(sc.id), "repo": sc.repo, "base_branch": sc.base_branch, "status": sc.status,
        "turn": sc.turn, "task_id": str(sc.task_id) if sc.task_id else None,
        "draft": draft, "readiness": scope.readiness(draft),
        "messages": [{"id": m.id, "at": m.at.isoformat() if m.at else None, "role": m.role, "text": m.text,
                      "options": json.loads(m.options) if m.options else [],
                      "tools": json.loads(m.tools) if m.tools else []} for m in messages],
        "created_at": sc.created_at.isoformat() if sc.created_at else None,
        "updated_at": sc.updated_at.isoformat() if sc.updated_at else None,
    }


async def task_from_scope(s: AsyncSession, settings: Settings, user: User, scope_id: str, *,
                          title: str | None = None, prompt: str | None = None,
                          hold: bool = False) -> Task:
    """Creates the task from the chat's draft (or the edited title and text) and links the two."""
    sc = await get_scope(s, user, scope_id, lock=True)
    if sc.task_id:
        raise ServiceError(409, "scope_used", "A task was already created from this chat.")
    draft = scope.load_draft(sc.draft)
    task = await create_task(s, settings, user, repo_name=sc.repo, base_branch=sc.base_branch,
                             title=title if title is not None else draft["title"],
                             prompt=prompt if prompt is not None else draft["task_text"], hold=hold)
    sc.task_id = task.id
    sc.status = ScopeStatus.CLOSED
    sc.updated_at = repo.now()
    return task
