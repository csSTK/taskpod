"""What users can do, shared by the JSON API and the task page (BUILD_SPEC sections 8 and 15).

Every operation takes the acting user from the session. There is no parameter to act for
someone else.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import String, and_, case, cast, func, or_, select
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from taskpod import accounts, attachments, branches, notifications, partial, questions, revise, scope, usage, vault
from taskpod.config import Settings
from taskpod.db import repo
from taskpod.db.models import (ApiToken, FailureReason, MergeState, ScopeAttachment, ScopeMessage, ScopeSession,
                               ScopeStatus, Task, TaskStatus, TaskTemplate, User)
from taskpod.git.base import Feedback, GitHostError, PullRequestState, pr_number, valid_ref_name
from taskpod.logs import audit
from taskpod.redact import Redactor

log = logging.getLogger("taskpod.service")

TOKEN_LIFETIME = timedelta(days=365)
EXPIRY_WARNING = timedelta(days=30)
CANCELLABLE = (TaskStatus.WAITING, TaskStatus.QUEUED, TaskStatus.STARTING, TaskStatus.RUNNING, TaskStatus.NEEDS_INPUT)
# Tasks that are not finished yet: a new task on the same repository and base branch overlaps them.
OVERLAPPING = (TaskStatus.WAITING, TaskStatus.QUEUED, TaskStatus.STARTING, TaskStatus.RUNNING, TaskStatus.PUSHING,
               TaskStatus.NEEDS_INPUT)
# "Start after": when the task it waits for counts as finished.
START_WHEN = {"done": "its pull request is opened", "merged": "its pull request is merged"}

_TOKEN_SHAPES = {
    # `claude setup-token` output, and Anthropic API keys
    "token": re.compile(r"^sk-ant-oat\d\d-[A-Za-z0-9_-]{20,}$"),
    "api_key": re.compile(r"^sk-ant-api\d\d-[A-Za-z0-9_-]{20,}$"),
}
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BRANCH = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}$")  # no leading '-', '.' or '/'
# Ticket keys become part of the work branch name: plain characters, no leading '.' or '-'.
_TICKET = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,99}$")


def _valid_repo(name: str) -> bool:
    """`owner/name`, neither part `.` or `..`."""
    return bool(_REPO.match(name)) and all(part not in (".", "..") for part in name.split("/"))


def _ticket_key(value: str | None) -> str | None:
    """The stripped ticket key, None when empty; 422 when it would not fit in a Git ref."""
    key = (value or "").strip()
    if not key:
        return None
    if not _TICKET.match(key) or ".." in key or key.endswith((".", ".lock")):
        raise ServiceError(422, "invalid_task", "That is not a valid ticket key: use letters, digits, "
                                                "`-`, `_` and `.`, up to 100 characters.")
    return key


class ServiceError(Exception):
    """A rejected request. `code` is machine-readable, `status` the HTTP status."""

    def __init__(self, status: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}  # extra fields of the JSON error, e.g. `suggestion`


async def check_base_branch(git, repo_name: str, base_branch: str) -> None:
    """422 `unknown_branch` when the Git host says the base branch does not exist, with a
    `suggestion` when a branch of the same name in another case does. An unreachable Git host
    does not block (BUILD_SPEC 8)."""
    if git is None:
        return
    # Without a GitHub App nothing could run: say so now instead of failing the task later.
    if hasattr(type(git), "configured") and not (git.configured or await git.load()):
        from taskpod.git.app_setup import NOT_SET_UP
        raise ServiceError(409, "no_github_app", NOT_SET_UP)
    missing = await branches.check(git, repo_name, base_branch)
    if missing is None:
        return
    hint = f" Did you mean `{missing.suggestion}`?" if missing.suggestion else ""
    raise ServiceError(422, "unknown_branch", f"{repo_name} has no branch `{base_branch}`.{hint}",
                       {"branch": base_branch, "suggestion": missing.suggestion})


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
        "webhook_host": user.notify_webhook_host,  # never the URL
        "github_login": user.github_login,
        "jira_account": user.jira_account,
        "auto_revise": user.auto_revise_since is not None,
        "auto_fix_ci": user.auto_fix_ci_since is not None,
        "mfa": user.mfa_enabled_at is not None,
        "disabled": user.disabled_at is not None,
    }


def display_status(task: Task) -> str:
    """The status the UI shows: a failed task that ended for a soft reason (the agent stopped on
    purpose and handed over) shows as `stopped`, a warning instead of a failure. A failed task whose
    pull request is merged all the same (only a later revision or merge fix failed) shows as `done`,
    and one its submitter dismissed as `dismissed`."""
    if task.status == TaskStatus.FAILED and task.pr_merged:
        return "done"
    if task.dismissed:
        return "dismissed"
    if task.status == TaskStatus.FAILED and task.failure_reason in FailureReason.SOFT:
        return "stopped"
    return task.status


def task_json(task: Task, *, with_prompt: bool = True, usage_data: dict | None = None) -> dict:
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
        "display_status": display_status(task),
        "failure_reason": task.failure_reason,
        "failure_detail": task.failure_detail,
        "isolation": task.isolation,
        "attempt": task.attempt,
        "resume_at": task.resume_at.isoformat() if task.resume_at else None,
        "plan_limit_resumes": task.plan_limit_resumes,
        "questions": task.questions,
        # The same questions, normalized: what POST .../answer expects one answer for each.
        "question_items": [
            {"id": q.id, "question": q.question, "context": q.context,
             "options": [{"label": o.label, "detail": o.detail, "recommended": o.recommended}
                         for o in q.options]}
            for q in questions.parse_questions(task.questions)
        ],
        "summary": task.summary,
        "depends_on": str(task.depends_on) if task.depends_on else None,
        "depends_pending": task.depends_pending,
        "pr_url": task.pr_url,
        "gate_failed": task.gate_failed,
        "auto_revisions": task.auto_revisions,
        "batch_id": str(task.batch_id) if task.batch_id else None,
        "ci_fixes": task.ci_fixes,
        "source": {"kind": task.source, "ref": task.source_ref, "url": task.source_url} if task.source else None,
        "commit_sha": task.commit_sha,
        "continue_branch": task.continue_branch,
        "revised_at": task.revised_at.isoformat() if task.revised_at else None,
        "merge_state": task.merge_state,
        "merge_detail": task.merge_detail,
        "merge_review_sha": task.merge_review_sha,
        "merged_at": task.merged_at.isoformat() if task.merged_at else None,
        # The work branch holds a failed run's partial work; "Run again" continues on it by default.
        "partial_branch": task.work_branch if partial.has_partial_work(task) else None,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "started_at": task.started_at.isoformat() if task.started_at else None,
        "finished_at": task.finished_at.isoformat() if task.finished_at else None,
        "dismissed_at": task.dismissed_at.isoformat() if task.dismissed and task.dismissed_at else None,
    }
    if with_prompt:
        data["prompt"] = task.prompt
    if usage_data is not None:  # time, turns, tokens and API-equivalent cost (taskpod.usage)
        data["usage"] = usage_data
    return data


async def accept_notice(s: AsyncSession, user: User) -> None:
    if user.accepted_notice_at is None:
        user.accepted_notice_at = repo.now()
        audit(log, "notice_accepted", user_id=str(user.id))


def _checked_token(settings: Settings, token: str | None) -> str:
    token = (token or "").strip()
    kind = settings.credential_kind
    if not _TOKEN_SHAPES[kind].match(token):
        expected = "an Anthropic API key (sk-ant-api…)" if kind == "api_key" else \
            "a token from `claude setup-token` (sk-ant-oat…)"
        raise ServiceError(422, "invalid_token", f"That doesn't look like {expected}.")
    return token


async def save_token(s: AsyncSession, cluster, settings: Settings, user: User, token: str) -> None:
    token = _checked_token(settings, token)
    kind = settings.credential_kind
    stored = vault.encrypt(vault.load_master_key(settings.master_key), user.id, token)
    await cluster.write_user_secret(vault.user_secret_name(user.id), stored)
    saved = repo.now()
    user.has_token = True
    user.token_saved_at = saved
    # Setup tokens are valid for a year; API keys have no fixed expiry.
    user.token_expires_at = saved + TOKEN_LIFETIME if kind == "token" else None
    user.token_limited_until = None  # possibly another account
    audit(log, "token_saved", user_id=str(user.id), kind=kind)


async def delete_token(s: AsyncSession, cluster, user: User) -> None:
    await cluster.delete_user_secret(vault.user_secret_name(user.id))
    user.has_token = False
    user.token_saved_at = None
    user.token_expires_at = None
    user.token_limited_until = None
    audit(log, "token_deleted", user_id=str(user.id))


async def list_accounts(s: AsyncSession, user: User) -> list[dict]:
    """The user's Claude accounts in the order runs use them (taskpod.accounts); never a token."""
    at = repo.now()
    return [accounts.as_json(a, at) for a in await accounts.saved(s, user.id)]


async def add_account(s: AsyncSession, cluster, settings: Settings, user: User, token: str,
                      label: str | None) -> None:
    """Saves an extra Claude account, used when the plan limit of the ones before it is reached."""
    if settings.credential_kind != "token":
        raise ServiceError(409, "not_plan_tokens", "Extra accounts are for Claude plan tokens, not API keys.")
    if not user.has_token:
        raise ServiceError(409, "no_token", "Save your main token first.")
    token = _checked_token(settings, token)
    try:
        await accounts.add(s, cluster, vault.load_master_key(settings.master_key), user, token, label,
                           at=repo.now(), expires=True)
    except ValueError as exc:
        raise ServiceError(422, "invalid_account", str(exc)) from exc


async def delete_account(s: AsyncSession, cluster, user: User, slot: int) -> None:
    if not await accounts.remove(s, cluster, user, slot):
        raise ServiceError(404, "not_found", "No such extra account.")


_GITHUB_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")


async def set_github_login(s: AsyncSession, user: User, login: str | None) -> None:
    """Link (or with an empty value unlink) the GitHub account whose issue labels start tasks as
    this user (BUILD_SPEC 15.4). 409 `login_taken` when another user linked it."""
    login = (login or "").strip().lstrip("@").lower()
    if not login:
        user.github_login = None
        audit(log, "github_login_unlinked", user_id=str(user.id))
        return
    if not _GITHUB_LOGIN.match(login):
        raise ServiceError(422, "invalid_github_login", "That is not a GitHub username.")
    other = (await s.execute(select(User.id).where(User.github_login == login, User.id != user.id))).first()
    if other:
        raise ServiceError(409, "login_taken", f"Another Taskpod user linked {login}. Ask an admin if that is wrong.")
    user.github_login = login
    audit(log, "github_login_linked", user_id=str(user.id), login=login)


async def set_jira_account(s: AsyncSession, user: User, value: str | None) -> None:
    """Link (or with an empty value unlink) the Jira account whose labels start tasks as this user."""
    from taskpod import jira
    try:
        account = jira.parse_account(value or "")
    except ValueError as exc:
        raise ServiceError(422, "invalid_jira_account", str(exc)) from None
    if account:
        # Someone's login email counts as theirs too: an explicit link would win over it.
        other = (await s.execute(select(User.id).where(
            or_(User.jira_account == account, func.lower(User.email) == account), User.id != user.id))).first()
        if other:
            raise ServiceError(409, "account_taken", "This Jira account belongs to another Taskpod user. Ask an admin if that is wrong.")
    user.jira_account = account
    audit(log, "jira_account_linked" if account else "jira_account_unlinked", user_id=str(user.id))


def set_automation(user: User, *, auto_revise: bool | None = None, auto_fix_ci: bool | None = None) -> None:
    """What may start revisions of this user's tasks on their token (BUILD_SPEC 9): reviewers'
    change requests, failing checks. None leaves a setting as it is."""
    for attr, on in (("auto_revise_since", auto_revise), ("auto_fix_ci_since", auto_fix_ci)):
        if on and getattr(user, attr) is None:
            setattr(user, attr, repo.now())
        elif on is False:
            setattr(user, attr, None)
    audit(log, "automation_set", user_id=str(user.id), auto_revise=auto_revise, auto_fix_ci=auto_fix_ci)


async def save_webhook(settings: Settings, user: User, url: str) -> None:
    try:
        await notifications.save_webhook(user, url, vault.load_master_key(settings.master_key),
                                         allow_private=settings.notify_allow_private_hosts)
    except notifications.WebhookError as exc:
        raise ServiceError(422, "invalid_webhook", str(exc)) from None


async def test_webhook(settings: Settings, user: User, transport=None) -> None:
    try:
        await notifications.send_test(user, vault.load_master_key(settings.master_key), transport,
                                      allow_private=settings.notify_allow_private_hosts)
    except notifications.WebhookError as exc:
        raise ServiceError(422, "webhook_failed", str(exc)) from None


async def once(s: AsyncSession, user: User, key: str | None) -> uuid.UUID | None:
    """The id for what one rendering of a form creates, from the form's one-time `key`: the same for a
    second submit of it. Holds a lock on that id until the transaction ends, so the second submit
    waits for the first and then finds what it created. None without a usable key."""
    try:
        made = uuid.uuid5(user.id, str(uuid.UUID(key or "")))
    except ValueError:
        return None
    await s.execute(sql_text("SELECT pg_advisory_xact_lock(:k)"),
                    {"k": int.from_bytes(made.bytes[:8], "big", signed=True)})
    return made


def _check_can_submit(user: User) -> None:
    if user.disabled_at is not None:
        raise ServiceError(403, "account_disabled", "This Taskpod account is disabled.")
    if user.accepted_notice_at is None:
        raise ServiceError(403, "notice_not_accepted", "Accept the usage notice first.")
    if not user.has_token:
        raise ServiceError(409, "no_token", "Save your Claude token before you submit a task.")


def _check_repo(settings: Settings, repo_name: str | None) -> str:
    repo_name = (repo_name or "").strip()
    if not _valid_repo(repo_name) or not settings.repo_allowed(repo_name):
        raise ServiceError(403, "repo_not_allowed", f"{repo_name or 'This repository'} is not an allowed repository.")
    return repo_name


# The Git host can take 30 seconds to answer. What a request needs from it is therefore read by the
# functions below, which take no database session: callers run them between two short transactions,
# never inside one, so a slow Git host cannot use up the connection pool. The `user` (or task) they
# take was loaded before; the transaction that follows checks it again.

async def task_target(settings: Settings, catalog, git, user: User, repo_name: str, base_branch: str | None) -> str:
    """The checks of a new task that ask the Git host. Returns the repository's name as GitHub
    writes it, for `create_task`."""
    _check_can_submit(user)
    repo_name = _check_repo(settings, repo_name)
    base_branch = (base_branch or "main").strip()
    if not _BRANCH.match(base_branch) or not valid_ref_name(base_branch):
        raise ServiceError(422, "invalid_task", "That is not a valid branch name.")
    repo_name = await catalog.canonical(repo_name)
    await check_base_branch(git, repo_name, base_branch)
    return repo_name


async def scope_target(settings: Settings, catalog, git, user: User, repo_name: str, base_branch: str | None) -> str:
    """The same for `create_scope`."""
    repo_name, base_branch = _check_repo_and_branch(settings, user, repo_name, base_branch)
    repo_name = await catalog.canonical(repo_name)
    await check_base_branch(git, repo_name, base_branch)
    return repo_name


async def create_task(s: AsyncSession, settings: Settings, user: User, *, repo_name: str, title: str,
                      prompt: str, ticket_key: str | None = None, base_branch: str | None = None,
                      hold: bool = False, start_after: str | None = None, start_when: str | None = None,
                      task_id: uuid.UUID | None = None) -> Task:
    """`repo_name` as `task_target` returned it; that also checked the base branch. `task_id`: from `once`."""
    _check_can_submit(user)
    repo_name = _check_repo(settings, repo_name)
    title, prompt = (title or "").strip(), (prompt or "").strip()
    if not title or not prompt:
        raise ServiceError(422, "invalid_task", "Title and prompt are required.")
    base_branch = (base_branch or "main").strip()
    if not _BRANCH.match(base_branch) or not valid_ref_name(base_branch):
        raise ServiceError(422, "invalid_task", "That is not a valid branch name.")
    ticket_key = _ticket_key(ticket_key)
    dependency = None
    if (start_after or "").strip():
        dependency = await _dependency(s, user, repo_name, start_after)
        when = _start_when(start_when)
    task = await repo.create_task(
        s, user=user, repo=repo_name, title=title[:300], prompt=prompt, pipeline=settings.pipeline_for(repo_name),
        ticket_key=ticket_key, base_branch=base_branch, hold=hold or bool(dependency), task_id=task_id,
    )
    if dependency:
        await _wait_for(s, task, dependency, when)
    audit(log, "task_submitted", user_id=str(user.id), task_id=str(task.id), repo=repo_name, pipeline=task.pipeline)
    return task


# Batch: one task per repository (BUILD_SPEC 9, "Batch")

MAX_BATCH = 20


async def batch_targets(settings: Settings, catalog, git, user: User, repos: list[str],
                        base_branch: str | None) -> dict[str, str]:
    """`task_target` for `create_batch`: the base branch of each repository. That is `base_branch`
    if the repository has that branch, else its default branch (the Git host is asked; when it
    cannot answer, as given)."""
    _check_can_submit(user)
    names = list(dict.fromkeys((r or "").strip() for r in repos if (r or "").strip()))
    if not names:
        raise ServiceError(422, "invalid_task", "Pick at least one repository.")
    if len(names) > MAX_BATCH:
        raise ServiceError(422, "invalid_task", f"A batch can have at most {MAX_BATCH} repositories.")
    for name in names:
        _check_repo(settings, name)
    wanted = (base_branch or "").strip()
    bases = {}
    for name in names:
        name = await catalog.canonical(name)
        if name in bases:
            continue
        bases[name] = wanted or "main"
        try:
            if not wanted or not await git.branch_exists(name, wanted):
                bases[name] = await git.default_branch(name)
        except GitHostError as exc:
            log.warning("batch: could not check the base branch", extra={"repo": name, "error": str(exc)})
    return bases


async def create_batch(s: AsyncSession, settings: Settings, user: User, *, targets: dict[str, str], title: str,
                       prompt: str, ticket_key: str | None = None, hold: bool = False,
                       task_id: uuid.UUID | None = None) -> list[Task]:
    """The same task for several repositories (`batch_targets`), all or none; `task_id` is the first one's."""
    batch_id = uuid.uuid4()
    tasks = []
    for name, base in targets.items():
        task = await create_task(s, settings, user, repo_name=name, title=title, prompt=prompt, ticket_key=ticket_key,
                                 base_branch=base, hold=hold, task_id=None if tasks else task_id)
        task.batch_id = batch_id
        tasks.append(task)
    audit(log, "batch_submitted", user_id=str(user.id), batch_id=str(batch_id), repos=len(tasks))
    return tasks


async def batch_of(s: AsyncSession, task: Task) -> list[Task]:
    if task.batch_id is None:
        return []
    rows = await s.execute(select(Task).where(Task.batch_id == task.batch_id).order_by(Task.repo))
    return list(rows.scalars())


# API tokens (BUILD_SPEC 14, "API tokens")

MAX_API_TOKENS = 20
TOKEN_DAYS = (30, 90, 365)


async def list_api_tokens(s: AsyncSession, user: User) -> list[ApiToken]:
    rows = await s.execute(select(ApiToken).where(ApiToken.user_id == user.id).order_by(ApiToken.created_at.desc()))
    return list(rows.scalars())


async def create_api_token(s: AsyncSession, user: User, name: str, days: int) -> tuple[ApiToken, str]:
    """A new token for the user; the plain token is returned once and never stored."""
    import secrets as _secrets

    from taskpod.auth import sessions as _sessions
    name = (name or "").strip()[:100]
    if not name:
        raise ServiceError(422, "invalid_token_name", "Give the token a name, e.g. the machine it is for.")
    if days not in TOKEN_DAYS:
        raise ServiceError(422, "invalid_token_days", "A token is valid for 30, 90 or 365 days.")
    if len(await list_api_tokens(s, user)) >= MAX_API_TOKENS:
        raise ServiceError(422, "too_many_tokens", f"You have {MAX_API_TOKENS} API tokens; revoke one first.")
    plain = _sessions.TOKEN_PREFIX + _secrets.token_urlsafe(32)
    row = ApiToken(user_id=user.id, name=name, prefix=plain[:10], token_hash=_sessions.hash_token(plain),
                   expires_at=repo.now() + timedelta(days=days))
    s.add(row)
    await s.flush()
    audit(log, "api_token_created", user_id=str(user.id), token_id=str(row.id), days=days)
    return row, plain


async def delete_api_token(s: AsyncSession, user: User, token_id: str) -> None:
    try:
        tid = uuid.UUID(str(token_id))
    except ValueError:
        raise ServiceError(404, "not_found", "No such token.") from None
    row = await s.get(ApiToken, tid)
    if row is None or row.user_id != user.id:
        raise ServiceError(404, "not_found", "No such token.")
    await s.delete(row)
    audit(log, "api_token_revoked", user_id=str(user.id), token_id=str(row.id))


def api_token_json(row: ApiToken) -> dict:
    return {"id": str(row.id), "name": row.name, "prefix": row.prefix, "created_at": row.created_at.isoformat()
            if row.created_at else None, "expires_at": row.expires_at.isoformat()}


# Templates (BUILD_SPEC 15, "Templates")

MAX_TEMPLATES = 100


async def list_templates(s: AsyncSession, user: User) -> list[TaskTemplate]:
    """The user's own templates and those an admin shared, by name."""
    rows = await s.execute(select(TaskTemplate).where(
        (TaskTemplate.user_id == user.id) | TaskTemplate.shared).order_by(TaskTemplate.name, TaskTemplate.created_at))
    return list(rows.scalars())


async def create_template(s: AsyncSession, settings: Settings, user: User, *, name: str, title: str, prompt: str,
                          repo_name: str | None = None, base_branch: str | None = None,
                          shared: bool = False) -> TaskTemplate:
    name, title, prompt = (name or "").strip()[:100], (title or "").strip()[:300], (prompt or "").strip()
    if not name or not title or not prompt:
        raise ServiceError(422, "invalid_template", "A template needs a name, a title and a task text.")
    if len(prompt) > scope.MAX_TASK_TEXT:
        raise ServiceError(422, "invalid_template", "The task text is too long for a template.")
    repo_name = (repo_name or "").strip() or None
    if repo_name and (not _valid_repo(repo_name) or not settings.repo_allowed(repo_name)):
        raise ServiceError(403, "repo_not_allowed", f"{repo_name} is not an allowed repository.")
    base_branch = (base_branch or "").strip() or None
    if base_branch and (not _BRANCH.match(base_branch) or not valid_ref_name(base_branch)):
        raise ServiceError(422, "invalid_template", "That is not a valid branch name.")
    if shared and not user.is_admin:
        raise ServiceError(403, "admin_only", "Only admins can share templates with everyone.")
    count = (await s.execute(select(func.count()).select_from(TaskTemplate)
                             .where(TaskTemplate.user_id == user.id))).scalar_one()
    if count >= MAX_TEMPLATES:
        raise ServiceError(422, "too_many_templates", f"You have {MAX_TEMPLATES} templates already; delete some first.")
    existing = (await s.execute(select(TaskTemplate).where(TaskTemplate.user_id == user.id,
                                                           TaskTemplate.name == name))).scalar_one_or_none()
    t = existing or TaskTemplate(user_id=user.id, name=name)
    t.title, t.prompt, t.repo, t.base_branch, t.shared = title, prompt, repo_name, base_branch, shared
    if existing is None:
        s.add(t)
    await s.flush()
    return t


async def delete_template(s: AsyncSession, user: User, template_id: str) -> None:
    try:
        tid = uuid.UUID(str(template_id))
    except ValueError:
        raise ServiceError(404, "not_found", "No such template.") from None
    t = await s.get(TaskTemplate, tid)
    if t is None or not (t.user_id == user.id or (t.shared and user.is_admin)):
        raise ServiceError(404, "not_found", "No such template.")
    await s.delete(t)


def template_json(t: TaskTemplate, user: User) -> dict:
    return {"id": str(t.id), "name": t.name, "title": t.title, "prompt": t.prompt, "repo": t.repo,
            "base_branch": t.base_branch, "shared": t.shared, "mine": t.user_id == user.id}


# Start after (dependencies) and overlap warnings

def _start_when(value: str | None) -> str:
    value = (value or "done").strip()
    if value not in START_WHEN:
        raise ServiceError(422, "invalid_dependency", "Start after must wait for `done` or `merged`.")
    return value


async def _dependency(s: AsyncSession, user: User, repo_name: str, dep_id: str, *,
                      for_task: Task | None = None) -> Task:
    """The task to start after: one of this user's own tasks on the same repository, not in a cycle."""
    try:
        did = uuid.UUID(str(dep_id).strip())
    except ValueError:
        raise ServiceError(422, "invalid_dependency", "Start after: no such task.") from None
    dep = await s.get(Task, did)
    if dep is None or dep.user_id != user.id:
        raise ServiceError(422, "invalid_dependency", "Start after: pick one of your own tasks.")
    if dep.repo.lower() != repo_name.lower():
        raise ServiceError(422, "invalid_dependency", f"Start after: pick a task on {repo_name}.")
    if for_task is not None:
        seen, cur = set(), dep
        while cur is not None and cur.id not in seen:
            if cur.id == for_task.id:
                raise ServiceError(422, "dependency_cycle",
                                   "Start after: that task already waits for this one.")
            seen.add(cur.id)
            cur = await s.get(Task, cur.depends_on) if cur.depends_on else None
    return dep


async def _wait_for(s: AsyncSession, task: Task, dep: Task, when: str) -> None:
    task.depends_on = dep.id
    task.depends_pending = when
    task.status = TaskStatus.WAITING
    await repo.add_event(s, task.id, "orchestrator",
                         f"waits for task {dep.short_id} ({dep.title}) until {START_WHEN[when]}", Redactor())


async def set_dependency(s: AsyncSession, settings: Settings, user: User, task_id: str,
                         dep_id: str | None, when: str | None = None) -> Task:
    """Makes a `waiting` or `queued` task wait for another task, or (`dep_id` None) stop waiting.

    A task that stops waiting stays `waiting` until its submitter starts it.
    """
    task = await _own_task_to_run(s, settings, user, task_id)
    if task.status not in (TaskStatus.WAITING, TaskStatus.QUEUED):
        raise ServiceError(409, "not_waiting", f"A task that is {task.status} cannot wait for another task.")
    if dep_id:
        when = _start_when(when)
        dep = await _dependency(s, user, task.repo, dep_id, for_task=task)
        await _wait_for(s, task, dep, when)
    elif task.depends_pending:
        task.depends_pending = None
        task.status = TaskStatus.WAITING
        await repo.add_event(s, task.id, "orchestrator", "no longer waits for another task", Redactor())
    audit(log, "task_dependency", user_id=str(user.id), task_id=str(task.id),
          depends_on=str(task.depends_on) if task.depends_pending else None)
    return task


async def overlapping_tasks(s: AsyncSession, user: User, repo_name: str, base_branch: str, *,
                            exclude: uuid.UUID | None = None) -> list[Task]:
    """This user's unfinished tasks on the same repository and base branch, oldest first."""
    query = (select(Task).where(Task.user_id == user.id, func.lower(Task.repo) == repo_name.lower(),
                                Task.base_branch == base_branch,
                                Task.status.in_(OVERLAPPING)).order_by(Task.created_at).limit(20))
    if exclude is not None:
        query = query.where(Task.id != exclude)
    return list((await s.execute(query)).scalars())


async def dependency_candidates(s: AsyncSession, user: User) -> list[Task]:
    """Tasks the form offers for "Start after": unfinished ones and recent ones with a PR."""
    rows = await s.execute(
        select(Task).where(Task.user_id == user.id, Task.status.in_((*OVERLAPPING, TaskStatus.DONE)))
        .order_by(Task.created_at.desc()).limit(50))
    return list(rows.scalars())


async def dependency_of(s: AsyncSession, task: Task) -> Task | None:
    return await s.get(Task, task.depends_on) if task.depends_on else None


def dependency_lost(dep: Task) -> bool:
    """Whether tasks that wait for `dep` would wait in vain (Worker.cancel_orphaned_dependents). Once
    it has a pull request, a failed or cancelled later attempt does not matter: that can be merged."""
    if dep.status not in (TaskStatus.FAILED, TaskStatus.CANCELLED):
        return False
    if dep.pr_url:
        return dep.pr_state == "closed"
    return dep.status == TaskStatus.CANCELLED or dep.dismissed or dep.failure_reason not in FailureReason.SOFT


async def dependents_of(s: AsyncSession, task: Task) -> list[Task]:
    """Tasks that still wait for this one."""
    rows = await s.execute(select(Task).where(Task.depends_on == task.id, Task.depends_pending.is_not(None),
                                              Task.status == TaskStatus.WAITING).order_by(Task.created_at))
    return list(rows.scalars())


def overlap_json(task: Task) -> dict:
    return {"id": str(task.id), "title": task.title, "status": task.status, "base_branch": task.base_branch}


LIST_LIMIT = 200  # tasks in one answer of the list


def _pr_merged_sql():
    """Task.pr_merged as SQL; NULL, which counts as false, when nothing says so."""
    return or_(Task.pr_state == "merged", Task.merge_state == MergeState.MERGED, Task.merged_at.is_not(None))


def _shown_status_sql():
    """display_status as SQL."""
    failed = Task.status == TaskStatus.FAILED
    return case((and_(failed, _pr_merged_sql()), "done"),
                (and_(failed, Task.dismissed_at.is_not(None)), "dismissed"),
                (and_(failed, Task.failure_reason.in_(FailureReason.SOFT)), "stopped"),
                else_=Task.status)


def unsettled_sql():
    """Tasks that are not over for their submitter, however old: unfinished, with an open pull request,
    or failed with saved work. Every task that inbox.lane keeps regardless of its age is among them."""
    return or_(
        Task.status.not_in(TaskStatus.TERMINAL),
        and_(Task.status == TaskStatus.DONE, Task.pr_url.is_not(None), Task.merged_at.is_(None),
             func.coalesce(Task.merge_state, "") != MergeState.MERGED,
             func.coalesce(Task.pr_state, "open") == "open"),
        and_(Task.status == TaskStatus.FAILED, Task.dismissed_at.is_(None), Task.pr_url.is_(None),
             Task.continue_branch.is_not(None), Task.branch_deleted_at.is_(None)))


def _visible(query, user: User, all_users: bool):
    return query if all_users and user.is_admin else query.where(Task.user_id == user.id)


def _filtered(query, status: str | None, shown: tuple[str, ...] | None, id_prefix: str | None):
    if status is not None:
        query = query.where(Task.status == status)
    if shown is not None:
        query = query.where(_shown_status_sql().in_(shown))
    if id_prefix is not None:
        query = query.where(func.replace(cast(Task.id, String), "-", "").startswith(
            id_prefix.lower().replace("-", ""), autoescape=True))
    return query


async def visible_tasks(s: AsyncSession, user: User, *, all_users: bool = False, limit: int = LIST_LIMIT,
                        offset: int = 0, status: str | None = None, shown: tuple[str, ...] | None = None,
                        id_prefix: str | None = None, keep_unsettled: bool = False) -> list[Task]:
    """The user's tasks (an admin's `all_users`: everyone's), newest first. `status` is the stored
    status, `shown` a choice of display statuses. `keep_unsettled` adds the older tasks that are not
    over yet, so that a list without pages never hides one."""
    query = _filtered(_visible(select(Task), user, all_users), status, shown, id_prefix)
    order = (Task.created_at.desc(), Task.id)
    if keep_unsettled:
        newest = query.with_only_columns(Task.id).order_by(*order).limit(limit)
        query = query.where(or_(Task.id.in_(newest), unsettled_sql())).order_by(*order)
    else:
        query = query.order_by(*order).limit(limit).offset(offset)
    return list((await s.execute(query)).scalars())


async def count_visible_tasks(s: AsyncSession, user: User, *, all_users: bool = False, status: str | None = None,
                              id_prefix: str | None = None) -> int:
    query = _filtered(_visible(select(func.count()).select_from(Task), user, all_users), status, None, id_prefix)
    return (await s.execute(query)).scalar_one()


async def count_by_shown_status(s: AsyncSession, user: User) -> dict[str, int]:
    """How many of the user's tasks have each display status."""
    shown = _visible(select(_shown_status_sql().label("shown")), user, False).subquery()
    rows = await s.execute(select(shown.c.shown, func.count()).group_by(shown.c.shown))
    return {status: n for status, n in rows.all()}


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
    await usage.end_attempt(s, task, "cancelled", task.finished_at)
    who = "its submitter" if task.user_id == user.id else f"admin {user.subject}"
    await repo.add_event(s, task.id, "orchestrator", f"cancelled by {who}", Redactor())
    audit(log, "task_cancelled", user_id=str(user.id), task_id=str(task.id))
    # The reconcile loop deletes the Job and Secret on its next tick (sweep).
    return task


def can_dismiss(task: Task) -> bool:
    """Failed, not dismissed yet, and not settled by its merged pull request."""
    return task.status == TaskStatus.FAILED and task.dismissed_at is None and not task.pr_merged


async def _dismiss(s: AsyncSession, user: User, task: Task) -> None:
    task.dismissed_at = repo.now()
    who = "its submitter" if task.user_id == user.id else f"admin {user.subject}"
    await repo.add_event(s, task.id, "orchestrator", f"dismissed by {who}", Redactor())
    audit(log, "task_dismissed", user_id=str(user.id), task_id=str(task.id))


async def dismiss_task(s: AsyncSession, user: User, task_id: str) -> Task:
    """Takes a failed task the user won't go on with out of the inbox (BUILD_SPEC 9, "Dismiss").
    Its saved work is deleted after the branch retention days; until then it can be restored."""
    task = await get_task(s, user, task_id, lock=True)
    if not can_dismiss(task):
        raise ServiceError(409, "not_dismissable", "Only a failed task can be dismissed, and only once.")
    await _dismiss(s, user, task)
    return task


async def dismiss_tasks(s: AsyncSession, user: User, task_ids: list[str]) -> int:
    """Dismisses the picked tasks. One that is no longer failed (run again in another tab) is left
    alone. Locked in ID order, so two requests cannot deadlock."""
    done = 0
    for task_id in sorted(set(task_ids)):
        task = await get_task(s, user, task_id, lock=True)
        if can_dismiss(task):
            await _dismiss(s, user, task)
            done += 1
    return done


async def restore_task(s: AsyncSession, user: User, task_id: str) -> Task:
    """Undoes a dismissal: the task is an open failure again."""
    task = await get_task(s, user, task_id, lock=True)
    if not task.dismissed:
        raise ServiceError(409, "not_dismissed", "Only a dismissed task can be restored.")
    task.dismissed_at = None
    await repo.add_event(s, task.id, "orchestrator", "restored after being dismissed", Redactor())
    audit(log, "task_restored", user_id=str(user.id), task_id=str(task.id))
    return task


def can_rerun(task: Task) -> bool:
    return task.status in (TaskStatus.FAILED, TaskStatus.CANCELLED) and not task.pr_url


async def _own_task_to_run(s: AsyncSession, settings: Settings, user: User, task_id: str, *,
                           lock: bool = True) -> Task:
    """The locked task, checked like a new submission: it will run on this user's Claude seat."""
    task = await get_task(s, user, task_id, lock=lock)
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
    note = " without waiting for the task before it" if task.depends_pending else ""
    task.depends_pending = None
    if task.resume_at is not None:  # paused by the plan limit: start before it resets
        await accounts.clear_limits(s, user.id)  # the user says the limit is over
        await repo.resume_task(s, task, "started by its submitter")
    else:
        task.status = TaskStatus.QUEUED
        await usage.mark_queued(s, task, repo.now())
        await repo.add_event(s, task.id, "orchestrator", f"started by its submitter{note}", Redactor())
    audit(log, "task_started", user_id=str(user.id), task_id=str(task.id))
    return task


async def rerun_task(s: AsyncSession, settings: Settings, user: User, task_id: str, *, fresh: bool = False) -> Task:
    """Queues a failed or cancelled task again, with its earlier answers. It continues on the partial
    work an earlier run left on its work branch, unless there is none or `fresh` asks to start over.
    When only the pull request is missing, no run is needed: the loop opens it."""
    task = await _own_task_to_run(s, settings, user, task_id)
    if not can_rerun(task):
        raise ServiceError(409, "not_rerunnable", "Only a failed or cancelled task without a pull request can run again.")
    if partial.can_retry_pull_request(task) and not fresh:
        await repo.retry_pull_request(s, task)
        audit(log, "pull_request_retried", user_id=str(user.id), task_id=str(task.id))
        return task
    # Cancelled because the task before it failed: wait for that one again, unless it is still failed.
    dep = await dependency_of(s, task) if task.depends_pending else None
    if dep is not None and dependency_lost(dep):
        dep = None
    keep = partial.can_continue(task) and not fresh
    await repo.rerun_task(s, task, keep_branch=keep)
    if dep is not None:
        await _wait_for(s, task, dep, task.depends_pending)
    else:
        task.depends_pending = None
    audit(log, "task_rerun", user_id=str(user.id), task_id=str(task.id), attempt=task.attempt, continued=keep)
    return task


def can_revise(task: Task) -> bool:
    """Finished with a PR: done, or an earlier revision that failed or was cancelled."""
    return task.status in TaskStatus.TERMINAL and pr_number(task.pr_url) is not None


async def task_to_revise(s: AsyncSession, settings: Settings, user: User, task_id: str, *,
                         lock: bool = False) -> Task:
    """The task, if this user may have it revised now."""
    task = await _own_task_to_run(s, settings, user, task_id, lock=lock)
    if task.merge_state in MergeState.OPEN:
        raise ServiceError(409, "merge_requested", "A merge of this pull request is under way; withdraw it first.")
    if not can_revise(task):
        raise ServiceError(409, "not_revisable", "Only a finished task with a pull request can be revised.")
    return task


@dataclass(frozen=True)
class Review:
    """A task's pull request, read for a revision (no database session: see `task_target`)."""
    attempt: int  # the task's attempt at that time
    at: datetime  # feedback written later is for the next revision
    pr: PullRequestState
    feedback: list[Feedback]


async def read_review(git, task: Task) -> Review:
    number, at = pr_number(task.pr_url), repo.now()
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
    return Review(attempt=task.attempt, at=at, pr=pr, feedback=feedback)


def _same_attempt(task: Task, attempt: int) -> None:
    if task.attempt != attempt:
        raise ServiceError(409, "task_changed", "The task changed meanwhile. Reload the page and try again.")


async def revise_task(s: AsyncSession, settings: Settings, user: User, task_id: str, review: Review,
                      instructions: str = "", *, checks: str = "") -> Task:
    """Queues a done task again on its PR branch, with the PR's new review feedback (BUILD_SPEC 9).
    `instructions` are the submitter's; `checks` describes failing checks (prwatch.ci_section)."""
    task = await task_to_revise(s, settings, user, task_id, lock=True)
    _same_attempt(task, review.attempt)
    task.pr_state = None  # it is open, also when it was closed for a while
    instructions = (instructions or "").strip()
    if len(instructions) > revise.MAX_INSTRUCTIONS_CHARS:
        raise ServiceError(422, "invalid_revision", "The instructions are too long.")
    if not review.feedback and not instructions and not checks:
        raise ServiceError(422, "nothing_to_revise",
                           "There is no new review feedback on the pull request. Add instructions for the revision.")
    section = revise.revision_section(task, review.feedback, instructions, first=task.revised_at is None, checks=checks)
    if not is_own_head(task, review.pr.head_sha):
        await repo.add_event(s, task.id, "orchestrator", _foreign_head(task, review.pr), Redactor())
    await repo.revise_task(s, task, section, revise.STAGE, review.at)
    audit(log, "task_revised", user_id=str(user.id), task_id=str(task.id), attempt=task.attempt,
          feedback=len(review.feedback))
    return task


async def request_revision(sessions, settings: Settings, git, user: User, task_id: str, instructions: str = "") -> Task:
    """The Revise button: `revise_task` in transactions of its own, none open while GitHub is asked."""
    async with sessions() as s:
        task = await task_to_revise(s, settings, user, task_id)
    review = await read_review(git, task)
    async with sessions() as s, s.begin():
        return await revise_task(s, settings, await s.get(User, user.id), task_id, review, instructions)


def _same_sha(a: str, b: str) -> bool:
    """Whether two commit SHAs name the same commit; either may be abbreviated (7 characters or more)."""
    a, b = a.lower(), b.lower()
    return len(a) >= 7 and len(b) >= 7 and (a.startswith(b) or b.startswith(a))


def is_own_head(task: Task, head_sha: str) -> bool:
    """Whether the pull request's head is the commit this task pushed last. True when either is
    unknown. Not every head is: reviewers push fixes to a task's branch."""
    return not task.commit_sha or not head_sha or _same_sha(task.commit_sha, head_sha)


def _foreign_head(task: Task, pr: PullRequestState) -> str:
    return (f"note: the head of pull request #{pr.number} is {pr.head_sha[:12]}, not the commit this task pushed "
            f"({task.commit_sha[:12]}): someone else pushed to {task.work_branch}")


def can_merge(task: Task) -> bool:
    """Finished with a PR whose merge is not already under way."""
    return (task.status in TaskStatus.TERMINAL and pr_number(task.pr_url) is not None
            and task.merge_state not in MergeState.OPEN and not task.pr_merged)


def _require_admin(user: User, what: str) -> None:
    if not user.is_admin:
        raise ServiceError(403, "admin_only", f"Only admins can {what}.")


async def _task_to_merge(s: AsyncSession, settings: Settings, user: User, task_id: str, *, lock: bool) -> Task:
    _require_admin(user, "merge pull requests")
    task = await get_task(s, user, task_id, lock=lock)
    if task.merge_state in MergeState.OPEN:
        raise ServiceError(409, "merge_requested", "A merge of this pull request is already under way.")
    if not can_merge(task):
        raise ServiceError(409, "not_mergeable", "Only a finished task with an open pull request can be merged.")
    if not settings.repo_allowed(task.repo):
        raise ServiceError(403, "repo_not_allowed", f"{task.repo} is not an allowed repository.")
    return task


async def request_merge(sessions, settings: Settings, git, user: User, task_id: str,
                        head_sha: str | None = None) -> Task:
    """Asks the reconcile loop to merge the task's PR (BUILD_SPEC 9, "Merge"). Admins only.

    `head_sha` is the commit the admin decided on; 409 `head_moved` when the PR's head is another
    one ("": none was known, so the head must be confirmed). None (API clients that send none)
    takes the head as it is now. No transaction is open while GitHub is asked."""
    async with sessions() as s:
        task = await _task_to_merge(s, settings, user, task_id, lock=False)
    number, attempt = pr_number(task.pr_url), task.attempt
    try:
        pr = await git.pull_request(task.repo, number)
    except GitHostError as exc:
        raise ServiceError(502, "git_host_error", f"Could not read the pull request: {exc}") from None
    async with sessions() as s, s.begin():
        user = await s.get(User, user.id)
        task = await _task_to_merge(s, settings, user, task_id, lock=True)
        _same_attempt(task, attempt)
        await _record_merge_request(s, task, user, pr, head_sha)
    return task


async def _record_merge_request(s: AsyncSession, task: Task, user: User, pr: PullRequestState,
                                head_sha: str | None) -> None:
    number = pr.number
    if pr.state == "merged":
        task.merge_state, task.merged_at = MergeState.MERGED, repo.now()
        task.merge_detail = "The pull request was merged on GitHub."
        return
    if pr.state != "open":
        raise ServiceError(409, f"pr_{pr.state}", f"Pull request #{number} is {pr.state}; it cannot be merged.")
    if pr.head != task.work_branch:
        raise ServiceError(409, "pr_branch_changed", f"Pull request #{number} no longer uses the branch {task.work_branch}.")
    if pr.base and pr.base != task.base_branch:
        raise ServiceError(409, "pr_base_changed",
                           f"Pull request #{number} now targets {pr.base}, not {task.base_branch}.")
    if not pr.head_sha:
        raise ServiceError(502, "git_host_error", f"Could not read the head commit of pull request #{number}.")
    if head_sha is not None and not _same_sha(head_sha, pr.head_sha):
        seen = f"not {head_sha[:12]}" if head_sha else "and Taskpod does not know the commit this task pushed last"
        raise ServiceError(409, "head_moved", (
            f"The head of pull request #{number} is {pr.head_sha[:12]}, {seen}. Nothing was merged. Review that "
            "commit on GitHub, then ask for the merge again."), {"head_sha": pr.head_sha})
    task.pr_state = None  # it is open, also when it was closed for a while
    task.merge_state = MergeState.REQUESTED
    task.merge_detail = None
    task.merge_requested_by = user.id
    task.merge_requested_at = repo.now()
    task.merge_head_sha = pr.head_sha  # only this commit is merged (merging.decide)
    task.merge_review_sha = task.merge_test_base = task.merge_test_tree = None
    who = "its submitter" if task.user_id == user.id else f"admin {user.subject}"
    own = is_own_head(task, pr.head_sha)
    if not own:
        await repo.add_event(s, task.id, "orchestrator", _foreign_head(task, pr), Redactor())
    await repo.add_event(s, task.id, "orchestrator",
                         f"merge of pull request #{number} at {pr.head_sha[:12]} requested by {who}", Redactor())
    audit(log, "merge_requested", user_id=str(user.id), task_id=str(task.id), pr=number, head=pr.head_sha,
          own_head=own)


async def check_reopened(sessions, git, user: User, task_id: str) -> Task:
    """Reads a closed pull request again: open pull requests can be revised and merged. Closed ones
    are not watched (taskpod.prwatch), so the person says when to look. No transaction is open
    while GitHub is asked."""
    async with sessions() as s:
        task = await get_task(s, user, task_id)
    number = pr_number(task.pr_url)
    if number is None or task.pr_state != "closed":
        return task
    try:
        pr = await git.pull_request(task.repo, number)
    except GitHostError as exc:
        raise ServiceError(502, "git_host_error", f"Could not read the pull request: {exc}") from None
    async with sessions() as s, s.begin():
        task = await get_task(s, user, task_id, lock=True)
        if task.pr_state != "closed" or pr_number(task.pr_url) != number:
            return task
        if pr.state == "open":
            task.pr_state = None
        elif pr.state == "merged":
            task.pr_state, task.merged_at = "merged", task.merged_at or pr.merged_at or repo.now()
    return task


async def stop_merge(s: AsyncSession, user: User, task_id: str) -> Task:
    """Withdraws a merge request that is waiting for checks. A running fix attempt is cancelled
    with Cancel task instead."""
    _require_admin(user, "merge pull requests")
    task = await get_task(s, user, task_id, lock=True)
    if task.merge_state not in MergeState.POLLED:
        raise ServiceError(409, "no_merge", "No merge of this pull request is waiting.")
    task.merge_state = None
    task.merge_detail = None
    task.merge_head_sha = None
    task.merge_review_sha = task.merge_test_base = task.merge_test_tree = None
    await repo.add_event(s, task.id, "orchestrator", f"merge request withdrawn by {user.subject}", Redactor())
    audit(log, "merge_stopped", user_id=str(user.id), task_id=str(task.id))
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


async def get_user(s: AsyncSession, user_id: str) -> User:
    try:
        user = await s.get(User, uuid.UUID(str(user_id)))
    except ValueError:
        user = None
    if user is None:
        raise ServiceError(404, "not_found", "No such user.")
    return user


async def set_disabled(s: AsyncSession, admin: User, user_id: str, disabled: bool) -> None:
    """Disable a user (they left, or their account is abused) or enable them again. Disabling ends
    their sessions, deletes their API tokens and keeps their queued tasks from starting; a run under
    way goes on. Nobody can disable themselves, so one admin always remains."""
    from taskpod.auth import sessions as _sessions
    user = await get_user(s, user_id)
    if user.id == admin.id:
        raise ServiceError(409, "own_account", "You cannot disable your own account. Ask another admin.")
    # Locked in one order and read again: two admins must not disable each other at the same time.
    await s.execute(select(User).where(User.id.in_((admin.id, user.id))).order_by(User.id)
                    .with_for_update(key_share=True).execution_options(populate_existing=True))
    if admin.disabled_at is not None or not admin.is_admin:
        raise ServiceError(403, "admin_only", "Only admins can do that.")
    if disabled == (user.disabled_at is not None):
        return
    user.disabled_at = repo.now() if disabled else None
    tokens = await _sessions.revoke_access(s, user) if disabled else 0
    audit(log, "user_disabled" if disabled else "user_enabled", user_id=str(user.id), by=str(admin.id),
          api_tokens_deleted=tokens)


async def clear_link(s: AsyncSession, admin: User, user_id: str, kind: str) -> None:
    """Remove the GitHub or Jira account a user linked, e.g. when it is someone else's."""
    user = await get_user(s, user_id)
    if kind not in ("github", "jira"):
        raise ServiceError(404, "not_found", "No such link.")
    attr = "github_login" if kind == "github" else "jira_account"
    audit(log, "link_cleared", user_id=str(user.id), by=str(admin.id), kind=kind, account=getattr(user, attr))
    setattr(user, attr, None)


# Scoping chats (BUILD_SPEC 15.1)

def _check_repo_and_branch(settings: Settings, user: User, repo_name: str, base_branch: str | None) -> tuple[str, str]:
    if user.accepted_notice_at is None:
        raise ServiceError(403, "notice_not_accepted", "Accept the usage notice first.")
    if not user.has_token:
        raise ServiceError(409, "no_token", "Save your Claude token before you start a scoping chat.")
    repo_name = (repo_name or "").strip()
    if not _valid_repo(repo_name) or not settings.repo_allowed(repo_name):
        raise ServiceError(403, "repo_not_allowed", f"{repo_name or 'This repository'} is not an allowed repository.")
    base_branch = (base_branch or "main").strip()
    if not _BRANCH.match(base_branch) or not valid_ref_name(base_branch):
        raise ServiceError(422, "invalid_scope", "That is not a valid branch name.")
    return repo_name, base_branch


def _message_text(text: str) -> str:
    text = (text or "").strip()
    if not text:
        raise ServiceError(422, "invalid_message", "Write a message first.")
    if len(text) > scope.MAX_MESSAGE:
        raise ServiceError(422, "invalid_message", f"Messages are limited to {scope.MAX_MESSAGE} characters.")
    return text


def _screenshots(files, *, chat_count: int = 0, chat_bytes: int = 0) -> list[attachments.Upload]:
    try:
        return attachments.validate(list(files or []), chat_count=chat_count, chat_bytes=chat_bytes)
    except attachments.AttachmentError as exc:
        raise ServiceError(422, "invalid_screenshot", str(exc)) from None


async def _add_user_message(s: AsyncSession, sc: ScopeSession, text: str, uploads: list[attachments.Upload]) -> None:
    msg = ScopeMessage(session_id=sc.id, role="user", text=text)
    s.add(msg)
    if uploads:
        await s.flush()
        for u in uploads:
            s.add(ScopeAttachment(session_id=sc.id, message_id=msg.id, name=u.name, mime=u.mime,
                                  size=len(u.data), data=u.data))


async def create_scope(s: AsyncSession, settings: Settings, user: User, *, repo_name: str, message: str,
                       base_branch: str | None = None,
                       screenshots: list[tuple[str | None, bytes]] | None = None,
                       scope_id: uuid.UUID | None = None) -> ScopeSession:
    """`repo_name` as `scope_target` returned it. `screenshots`: (file name, bytes) of images attached
    to the first message (BUILD_SPEC 15.2). `scope_id`: from `once`."""
    repo_name, base_branch = _check_repo_and_branch(settings, user, repo_name, base_branch)
    text = _message_text(message)
    uploads = _screenshots(screenshots)
    sc = ScopeSession(id=scope_id or uuid.uuid4(), user_id=user.id, repo=repo_name, base_branch=base_branch,
                      status=ScopeStatus.QUEUED, turn=0)
    s.add(sc)
    await s.flush()
    await _add_user_message(s, sc, text, uploads)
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


async def add_scope_message(s: AsyncSession, settings: Settings, user: User, scope_id: str, message: str,
                            screenshots: list[tuple[str | None, bytes]] | None = None) -> ScopeSession:
    sc = await get_scope(s, user, scope_id, lock=True)
    text = _message_text(message)
    if sc.status in ScopeStatus.BUSY:
        raise ServiceError(409, "scope_busy", "The agent is still answering. Wait for its reply.")
    if sc.status == ScopeStatus.CLOSED:
        raise ServiceError(409, "scope_closed", "This scoping chat is closed.")
    if not user.has_token:
        raise ServiceError(409, "no_token", "Save your Claude token before you continue.")
    if not settings.repo_allowed(sc.repo):
        raise ServiceError(403, "repo_not_allowed", f"{sc.repo} is no longer an allowed repository.")
    count, size = await attachments.chat_usage(s, sc.id)
    await _add_user_message(s, sc, text, _screenshots(screenshots, chat_count=count, chat_bytes=size))
    sc.status = ScopeStatus.QUEUED
    sc.updated_at = repo.now()
    return sc


async def close_scope(s: AsyncSession, user: User, scope_id: str) -> ScopeSession:
    """Also while the agent answers: the worker's next tick deletes the turn's Job and Secret
    (Worker.sweep), and its answer is dropped."""
    sc = await get_scope(s, user, scope_id, lock=True)
    sc.status = ScopeStatus.CLOSED
    sc.updated_at = repo.now()
    if not sc.task_id:  # no task will need them
        await attachments.delete_for_session(s, sc.id, repo.now())
    return sc


async def scope_screenshots(s: AsyncSession, sc: ScopeSession) -> dict[int, list[ScopeAttachment]]:
    """The chat's screenshots by message id, without their bytes."""
    rows = (await s.execute(select(ScopeAttachment).options(defer(ScopeAttachment.data))
                            .where(ScopeAttachment.session_id == sc.id).order_by(ScopeAttachment.id))).scalars()
    by_message: dict[int, list[ScopeAttachment]] = {}
    for a in rows:
        by_message.setdefault(a.message_id, []).append(a)
    return by_message


async def task_screenshots(s: AsyncSession, task: Task) -> tuple[uuid.UUID | None, list[ScopeAttachment]]:
    """The chat a task was created from and its screenshots, without their bytes."""
    sc = (await s.execute(select(ScopeSession).where(ScopeSession.task_id == task.id))).scalar()
    if sc is None:
        return None, []
    return sc.id, [a for shots in (await scope_screenshots(s, sc)).values() for a in shots]


async def get_screenshot(s: AsyncSession, user: User, scope_id: str, attachment_id: int) -> ScopeAttachment:
    """One screenshot of the user's own chat; 404 once deleted."""
    sc = await get_scope(s, user, scope_id)
    a = await s.get(ScopeAttachment, attachment_id)
    if a is None or a.session_id != sc.id or a.data is None:
        raise ServiceError(404, "not_found", "No such screenshot. Screenshots are deleted when the task is done.")
    return a


def screenshot_json(a: ScopeAttachment) -> dict:
    return {"id": a.id, "name": a.name, "mime": a.mime, "size": a.size,
            "deleted_at": a.deleted_at.isoformat() if a.deleted_at else None}


def scope_json(sc: ScopeSession, messages: list[ScopeMessage],
               screenshots: dict[int, list[ScopeAttachment]] | None = None) -> dict:
    draft = scope.load_draft(sc.draft)
    return {
        "scope_id": str(sc.id), "repo": sc.repo, "base_branch": sc.base_branch, "status": sc.status,
        "turn": sc.turn, "task_id": str(sc.task_id) if sc.task_id else None,
        "draft": draft, "readiness": scope.readiness(draft),
        "messages": [{"id": m.id, "at": m.at.isoformat() if m.at else None, "role": m.role, "text": m.text,
                      "options": json.loads(m.options) if m.options else [],
                      "tools": json.loads(m.tools) if m.tools else [],
                      "screenshots": [screenshot_json(a) for a in (screenshots or {}).get(m.id, [])]}
                     for m in messages],
        "created_at": sc.created_at.isoformat() if sc.created_at else None,
        "updated_at": sc.updated_at.isoformat() if sc.updated_at else None,
    }


async def scope_task_target(sessions, settings: Settings, catalog, git, user: User, scope_id: str,
                            base_branch: str | None) -> str:
    """`task_target` for `task_from_scope`."""
    async with sessions() as s:
        sc = await get_scope(s, user, scope_id)
    if sc.task_id:
        raise ServiceError(409, "scope_used", "A task was already created from this chat.")
    return await task_target(settings, catalog, git, user, sc.repo, base_branch or sc.base_branch)


async def task_from_scope(s: AsyncSession, settings: Settings, user: User, scope_id: str, *,
                          title: str | None = None, prompt: str | None = None,
                          hold: bool = False, start_after: str | None = None,
                          start_when: str | None = None, base_branch: str | None = None,
                          repo_name: str | None = None) -> Task:
    """Creates the task from the chat's draft (or the edited title and text) and links the two.

    `repo_name` is what `scope_task_target` returned. `base_branch` replaces the chat's base branch,
    e.g. the suggested fix of a wrong case."""
    sc = await get_scope(s, user, scope_id, lock=True)
    if sc.task_id:
        raise ServiceError(409, "scope_used", "A task was already created from this chat.")
    draft = scope.load_draft(sc.draft)
    task = await create_task(s, settings, user, repo_name=repo_name or sc.repo,
                             base_branch=base_branch or sc.base_branch,
                             title=title if title is not None else draft["title"],
                             prompt=prompt if prompt is not None else draft["task_text"], hold=hold,
                             start_after=start_after, start_when=start_when)
    sc.base_branch = task.base_branch
    sc.task_id = task.id
    sc.status = ScopeStatus.CLOSED
    sc.updated_at = repo.now()
    return task
