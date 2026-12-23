"""JSON API (BUILD_SPEC section 8). Session cookie auth; the task page uses the same service layer."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Path, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from taskpod import attachments, branches, notifications, releases, service, usage, vault, wavework
from taskpod.auth import local, mfa, sessions
from taskpod.db import repo
from taskpod.db.models import Task, TaskEvent, TaskStatus, User
from taskpod.service import ServiceError

router = APIRouter()
# How often an open log stream checks that its reader is still logged in and may read the task.
STREAM_CHECK_SECONDS = 5
# Integers the database can hold.
BigInt = Annotated[int, Query(ge=-2**63, le=2**63 - 1)]
SlotPath = Annotated[int, Path(ge=-2**31, le=2**31 - 1)]
IdPath = Annotated[int, Path(ge=-2**63, le=2**63 - 1)]


def screenshot_response(a) -> Response:
    """A stored screenshot. Its type was sniffed on upload; it is never shown inline as a page."""
    return Response(a.data, media_type=a.mime, headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Content-Disposition": "inline",
    })


class Strict(BaseModel):
    # Unknown fields are rejected, so e.g. a forged `user_id` can never be smuggled in.
    model_config = ConfigDict(extra="forbid")

    @field_validator("*")
    @classmethod
    def _no_nul(cls, value):
        for v in value if isinstance(value, list) else (value,):
            if isinstance(v, str) and "\0" in v:  # Postgres cannot store it
                raise ValueError("contains a NUL character")
        return value


class TokenBody(Strict):
    token: str = Field(max_length=4096)


class AccountBody(Strict):
    token: str = Field(max_length=4096)
    label: str = Field(default="", max_length=100)


class GitHubLoginBody(Strict):
    login: str = Field(default="", max_length=100)


class ApiTokenBody(Strict):
    name: str = Field(max_length=100)
    days: int = 90


class AutomationBody(Strict):
    auto_revise: bool | None = None
    auto_fix_ci: bool | None = None


class JiraAccountBody(Strict):
    account: str = Field(default="", max_length=300)


class WebhookBody(Strict):
    url: str = Field(max_length=4096)


class TaskBody(Strict):
    repo: str = Field(max_length=200)
    title: str = Field(max_length=300)
    prompt: str = Field(max_length=100_000)
    ticket_key: str | None = Field(default=None, max_length=100)
    base_branch: str | None = Field(default=None, max_length=200)
    hold: bool = False
    start_after: str | None = Field(default=None, max_length=64)  # task id; the new task waits for it
    start_when: Literal["done", "merged"] = "done"


class BatchBody(Strict):
    repos: list[Annotated[str, Field(max_length=200)]] = Field(min_length=1, max_length=20)
    title: str = Field(max_length=300)
    prompt: str = Field(max_length=100_000)
    ticket_key: str | None = Field(default=None, max_length=100)
    base_branch: str | None = Field(default=None, max_length=200)
    hold: bool = False


class TemplateBody(Strict):
    name: str = Field(max_length=100)
    title: str = Field(max_length=300)
    prompt: str = Field(max_length=100_000)
    repo: str | None = Field(default=None, max_length=200)
    base_branch: str | None = Field(default=None, max_length=200)
    shared: bool = False


class DependsBody(Strict):
    task_id: str | None = Field(default=None, max_length=64)  # null: stop waiting
    when: Literal["done", "merged"] = "done"


class AnswerItem(Strict):
    id: str = Field(max_length=40)
    choice: str | None = Field(default=None, max_length=300)
    note: str = Field(default="", max_length=5000)


class AnswerBody(Strict):
    # Plain text, or one item per question of `question_items` (BUILD_SPEC 10.5).
    answers: Annotated[str, Field(max_length=50_000)] | Annotated[list[AnswerItem], Field(max_length=20)]


class ReviseBody(Strict):
    instructions: str = Field(default="", max_length=20_000)


class MergeBody(Strict):
    # The PR head the caller reviewed: 409 `head_moved` when it is another one by now.
    head_sha: str | None = Field(default=None, max_length=64)


class ScreenshotBody(Strict):
    name: str = Field(default="", max_length=200)
    data: str = Field(max_length=(attachments.MAX_BYTES + 2) // 3 * 4)  # base64


class ScopeBody(Strict):
    repo: str = Field(max_length=200)
    message: str = Field(max_length=10_000)
    base_branch: str | None = Field(default=None, max_length=200)
    screenshots: list[ScreenshotBody] = Field(default=[], max_length=attachments.MAX_PER_MESSAGE)


class MessageBody(Strict):
    message: str = Field(max_length=10_000)
    screenshots: list[ScreenshotBody] = Field(default=[], max_length=attachments.MAX_PER_MESSAGE)


def _decoded(shots: list[ScreenshotBody]) -> list[tuple[str, bytes]]:
    try:
        return [(x.name, attachments.decode_base64(x.data)) for x in shots]
    except attachments.AttachmentError as exc:
        raise ServiceError(422, "invalid_screenshot", str(exc)) from None


async def _scope_out(s, sc) -> dict:
    return service.scope_json(sc, await service.scope_messages(s, sc), await service.scope_screenshots(s, sc))


class ScopeTaskBody(Strict):
    title: str | None = Field(default=None, max_length=300)
    prompt: str | None = Field(default=None, max_length=100_000)
    hold: bool = False
    start_after: str | None = Field(default=None, max_length=64)
    start_when: Literal["done", "merged"] = "done"
    base_branch: str | None = Field(default=None, max_length=200)  # replaces the chat's base branch


class ReleaseBody(Strict):
    repo: str = Field(max_length=200)
    sha: str = Field(max_length=64)  # the head of the source branch the caller saw (GET /api/releases)
    tag: str | None = Field(default=None, max_length=100)  # for releases of type tag


class LoginBody(Strict):
    username: str = Field(max_length=100)
    password: str = Field(max_length=1000)
    # The code from the authenticator app, or a recovery code, for accounts with two-factor on.
    totp: str | None = Field(default=None, max_length=40)


class UserBody(Strict):
    username: str = Field(max_length=100)
    password: str = Field(max_length=1000)
    display_name: str = Field(default="", max_length=200)
    email: str = Field(default="", max_length=320)
    is_admin: bool = False


def error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"code": code, "message": message}, status_code=status)


async def _user(request: Request, s, *, notice: bool = True, admin: bool = False) -> User:
    user = await sessions.current_user(request, s)
    if user is None:
        raise ServiceError(401, "not_logged_in", "Log in first.")
    if not await sessions.csrf_ok(request):
        raise ServiceError(403, "csrf", "Missing or wrong CSRF token.")
    if notice and user.accepted_notice_at is None:
        raise ServiceError(403, "notice_not_accepted", "Accept the usage notice first.")
    if admin and not user.is_admin:
        raise ServiceError(403, "admin_only", "Only admins can do that.")
    return user


async def _admin_session(request: Request, s) -> User:
    """An admin in a browser session, for changes to accounts: a leaked API token must not become
    an account of its own or weaken someone's login."""
    user = await _user(request, s, admin=True)
    if sessions.token_auth(request):
        raise ServiceError(403, "session_required", "Manage users from Taskpod's admin page.")
    return user


def _db(request: Request):
    return request.app.state.sessions()


def target_args(request: Request) -> tuple:
    """What service.task_target and the like need to ask the Git host."""
    return request.app.state.settings, request.app.state.repos, request.app.state.git


# Auth

@router.post("/auth/local/login")
async def local_login(request: Request, response: Response, body: LoginBody):
    if request.app.state.settings.auth_mode != "local":
        return error(404, "not_found", "Local login is disabled.")
    async with _db(request) as s, s.begin():
        user = await local.authenticate(s, body.username, body.password, device=sessions.device(request),
                                        address=sessions.client_address(request))
        if user is None:
            return error(401, "bad_credentials", "Wrong user name or password.")
        if mfa.enabled(user):
            if not body.totp:
                return error(401, "mfa_required", "This account has two-factor authentication on: send `totp`.")
            await mfa.lock(s, user)
            try:
                mfa.verify(vault.load_master_key(request.app.state.settings.master_key), user, body.totp)
            except mfa.MfaLocked as exc:
                return error(429, "mfa_locked", str(exc))  # returned, not raised: the counter is committed
            except mfa.MfaError as exc:
                return error(401, "bad_mfa_code", str(exc))
        sessions.login(request, user)
        sessions.remember_device(request, response, user)
        return {"user": service.me(user, request.app.state.settings), "csrf_token": sessions.csrf_token(request)}


@router.post("/auth/logout")
async def logout(request: Request):
    if not await sessions.csrf_ok(request):
        return error(403, "csrf", "Missing or wrong CSRF token.")
    async with _db(request) as s, s.begin():
        await sessions.logout(request, s)
    return {"ok": True}


# Me

@router.get("/api/me")
async def get_me(request: Request):
    async with _db(request) as s:
        user = await _user(request, s, notice=False)
        return {**service.me(user, request.app.state.settings), "csrf_token": sessions.csrf_token(request)}


@router.post("/api/me/accept-notice")
async def accept_notice(request: Request):
    async with _db(request) as s, s.begin():
        user = await _user(request, s, notice=False)
        await service.accept_notice(s, user)
        return service.me(user, request.app.state.settings)


@router.put("/api/me/token")
async def put_token(request: Request, body: TokenBody):
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        await service.save_token(s, request.app.state.cluster, request.app.state.settings, user, body.token)
        return service.me(user, request.app.state.settings)  # never the token


@router.delete("/api/me/token")
async def delete_token(request: Request):
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        await service.delete_token(s, request.app.state.cluster, user)
        return service.me(user, request.app.state.settings)


@router.get("/api/me/accounts")
async def get_accounts(request: Request):
    """The user's Claude accounts in the order runs use them, with their plan limit state."""
    async with _db(request) as s:
        user = await _user(request, s)
        return {"accounts": await service.list_accounts(s, user)}


@router.post("/api/me/accounts", status_code=201)
async def post_account(request: Request, body: AccountBody):
    """Saves an extra Claude account, used when the plan limit of the ones before it is reached."""
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        await service.add_account(s, request.app.state.cluster, request.app.state.settings, user,
                                  body.token, body.label)
        return {"accounts": await service.list_accounts(s, user)}


@router.delete("/api/me/accounts/{slot}")
async def delete_account(request: Request, slot: SlotPath):
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        await service.delete_account(s, request.app.state.cluster, user, slot)
        return {"accounts": await service.list_accounts(s, user)}


@router.put("/api/me/github")
async def put_github_login(request: Request, body: GitHubLoginBody):
    """Link the GitHub account for issue intake (BUILD_SPEC 15.4); an empty login unlinks it."""
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        await service.set_github_login(s, user, body.login)
        return service.me(user, request.app.state.settings)


@router.get("/api/me/tokens")
async def get_api_tokens(request: Request):
    async with _db(request) as s:
        user = await _user(request, s)
        return {"tokens": [service.api_token_json(t) for t in await service.list_api_tokens(s, user)]}


@router.post("/api/me/tokens", status_code=201)
async def post_api_token(request: Request, body: ApiTokenBody):
    """A new API token, returned once. Only from a browser session: a token cannot make tokens."""
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        if sessions.token_auth(request):
            raise ServiceError(403, "session_required", "Create API tokens from Taskpod's My token page.")
        row, plain = await service.create_api_token(s, user, body.name, body.days)
        return {**service.api_token_json(row), "token": plain}


@router.delete("/api/me/tokens/{token_id}", status_code=204)
async def delete_api_token(request: Request, token_id: str):
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        await service.delete_api_token(s, user, token_id)
    return Response(status_code=204)


@router.put("/api/me/automation")
async def put_automation(request: Request, body: AutomationBody):
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        service.set_automation(user, auto_revise=body.auto_revise, auto_fix_ci=body.auto_fix_ci)
        return service.me(user, request.app.state.settings)


@router.put("/api/me/jira")
async def put_jira_account(request: Request, body: JiraAccountBody):
    """Link the Jira account for Jira intake (BUILD_SPEC 15.4); an empty value unlinks it."""
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        await service.set_jira_account(s, user, body.account)
        return service.me(user, request.app.state.settings)


# Notifications (BUILD_SPEC 15.3)

@router.get("/api/me/notifications")
async def get_notifications(request: Request, after: BigInt | None = None):
    """Without `after`: the 50 newest, newest first. With it: newer ones, oldest first (polling)."""
    async with _db(request) as s:
        user = await _user(request, s, notice=False)
        rows = await notifications.for_user(s, user, after=after)
        return {"items": [notifications.notification_json(n, t) for n, t in rows]}


@router.put("/api/me/webhook")
async def put_webhook(request: Request, body: WebhookBody):
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        await service.save_webhook(request.app.state.settings, user, body.url)
        return service.me(user, request.app.state.settings)  # never the URL


@router.delete("/api/me/webhook")
async def delete_webhook(request: Request):
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        notifications.delete_webhook(user)
        return service.me(user, request.app.state.settings)


@router.post("/api/me/webhook/test")
async def test_webhook(request: Request):
    async with _db(request) as s:
        user = await _user(request, s)
    await service.test_webhook(request.app.state.settings, user, request.app.state.notify_transport)
    return {"ok": True}


# Tasks

@router.post("/api/tasks", status_code=201)
async def create_task(request: Request, body: TaskBody):
    async with _db(request) as s:
        user = await _user(request, s)
    repo_name = await service.task_target(*target_args(request), user, body.repo, body.base_branch)
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        task = await service.create_task(
            s, request.app.state.settings, user, repo_name=repo_name, title=body.title, prompt=body.prompt,
            ticket_key=body.ticket_key, base_branch=body.base_branch, hold=body.hold,
            start_after=body.start_after, start_when=body.start_when)
        return await _with_overlaps(s, user, task)


@router.post("/api/tasks/batch", status_code=201)
async def create_batch(request: Request, body: BatchBody):
    """The same task for several repositories (BUILD_SPEC 9, "Batch"), all or none."""
    async with _db(request) as s:
        user = await _user(request, s)
    targets = await service.batch_targets(*target_args(request), user, body.repos, body.base_branch)
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        tasks = await service.create_batch(
            s, request.app.state.settings, user, targets=targets, title=body.title, prompt=body.prompt,
            ticket_key=body.ticket_key, hold=body.hold)
        return {"batch_id": str(tasks[0].batch_id), "tasks": [service.task_json(t) for t in tasks]}


@router.get("/api/dashboard")
async def get_dashboard(request: Request, days: int = 30):
    """Team figures for the last `days` (7, 30 or 90): BUILD_SPEC 15, "Dashboard"."""
    from taskpod import dashboard
    async with _db(request) as s:
        user = await _user(request, s)
        return await dashboard.build(s, user, repo.now(), days)


@router.get("/api/templates")
async def get_templates(request: Request):
    async with _db(request) as s:
        user = await _user(request, s)
        return {"templates": [service.template_json(t, user) for t in await service.list_templates(s, user)]}


@router.post("/api/templates", status_code=201)
async def post_template(request: Request, body: TemplateBody):
    """Create a template, or replace the user's template of the same name."""
    async with _db(request) as s:
        await _user(request, s)
    repo_name = await request.app.state.repos.canonical(body.repo.strip()) if body.repo else None
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        t = await service.create_template(s, request.app.state.settings, user, name=body.name, title=body.title,
                                          prompt=body.prompt, repo_name=repo_name, base_branch=body.base_branch,
                                          shared=body.shared)
        return service.template_json(t, user)


@router.delete("/api/templates/{template_id}", status_code=204)
async def remove_template(request: Request, template_id: str):
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        await service.delete_template(s, user, template_id)
    return Response(status_code=204)


async def _with_overlaps(s, user: User, task: Task) -> dict:
    """The new task, plus the submitter's other unfinished tasks on the same repo and base branch."""
    others = await service.overlapping_tasks(s, user, task.repo, task.base_branch, exclude=task.id)
    return {**service.task_json(task), "overlaps": [service.overlap_json(t) for t in others]}


@router.get("/api/repos")
async def list_repos(request: Request):
    """The repositories tasks can be submitted for (the task form's list)."""
    async with _db(request) as s:
        await _user(request, s)
    return {"repos": await request.app.state.repos.available()}


@router.get("/api/repos/{owner}/{name}/branches")
async def repo_branches(request: Request, owner: str, name: str):
    """Branch names of an allowed repository, for the base branch field. Briefly cached. An
    empty list with `available: false` when the Git host cannot be reached."""
    async with _db(request) as s:
        await _user(request, s)
    repo_name = f"{owner}/{name}"
    if not request.app.state.settings.repo_allowed(repo_name):
        raise ServiceError(403, "repo_not_allowed", f"{repo_name} is not an allowed repository.")
    names = await branches.list_branches(request.app.state.git, repo_name)
    return {"repo": repo_name, "branches": names or [], "available": names is not None}


@router.get("/api/tasks")
async def list_tasks(request: Request, all: int = 0, status: str | None = None, id_prefix: str | None = None,
                     limit: int | None = None, offset: int = 0):
    """Newest first. With `limit` (at most 200) or `offset`: that page, and the `total`. Without: the newest 200 and
    every older task that is not over yet. `status` and `id_prefix` choose among all tasks."""
    if status is not None and status not in TaskStatus.ALL:
        raise ServiceError(422, "invalid_request", f"There is no task status `{status[:50]}`.")
    async with _db(request) as s:
        user = await _user(request, s)
        chosen = {"all_users": bool(all), "status": status, "id_prefix": id_prefix}
        paged = limit is not None or offset > 0
        size = service.LIST_LIMIT if limit is None else min(max(limit, 1), service.LIST_LIMIT)
        tasks = await service.visible_tasks(s, user, limit=size, offset=min(max(offset, 0), 2**31),
                                            keep_unsettled=not paged, **chosen)
        total = {"total": await service.count_visible_tasks(s, user, **chosen)} if paged else {}
        figures = await usage.list_figures(s, [t.id for t in tasks])
        # The list carries the totals only (null before a run); GET /api/tasks/{id} has every attempt.
        return {"tasks": [service.task_json(t, with_prompt=False, usage_data={"totals": figures.get(t.id)})
                          for t in tasks], **total}


@router.get("/api/tasks/{task_id}")
async def get_task(request: Request, task_id: str):
    async with _db(request) as s:
        user = await _user(request, s)
        task = await service.get_task(s, user, task_id)
        return service.task_json(task, usage_data=await usage.task_usage(s, task, repo.now()))


@router.post("/api/tasks/{task_id}/cancel")
async def cancel_task(request: Request, task_id: str):
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        return service.task_json(await service.cancel_task(s, user, task_id))


@router.post("/api/tasks/{task_id}/dismiss")
async def dismiss_task(request: Request, task_id: str):
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        return service.task_json(await service.dismiss_task(s, user, task_id))


@router.post("/api/tasks/{task_id}/restore")
async def restore_task(request: Request, task_id: str):
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        return service.task_json(await service.restore_task(s, user, task_id))


@router.post("/api/tasks/{task_id}/start")
async def start_task(request: Request, task_id: str):
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        return service.task_json(await service.start_task(s, request.app.state.settings, user, task_id))


@router.post("/api/tasks/{task_id}/start-after")
async def start_after(request: Request, task_id: str, body: DependsBody):
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        return service.task_json(await service.set_dependency(
            s, request.app.state.settings, user, task_id, body.task_id, body.when))


@router.post("/api/tasks/{task_id}/rerun")
async def rerun_task(request: Request, task_id: str, fresh: bool = False):
    """Continues on the task's partial work when there is some; `?fresh=1` starts over."""
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        return service.task_json(await service.rerun_task(s, request.app.state.settings, user, task_id,
                                                          fresh=fresh))


@router.post("/api/tasks/{task_id}/revise")
async def revise_task(request: Request, task_id: str, body: ReviseBody | None = None):
    async with _db(request) as s:
        user = await _user(request, s)
    return service.task_json(await service.request_revision(
        request.app.state.sessions, request.app.state.settings, request.app.state.git, user, task_id,
        body.instructions if body else ""))


@router.post("/api/tasks/{task_id}/merge")
async def merge_task(request: Request, task_id: str, body: MergeBody | None = None):
    """Admins: merge the task's pull request once mergeable (BUILD_SPEC 9, "Merge")."""
    async with _db(request) as s:
        user = await _user(request, s)
    return service.task_json(await service.request_merge(
        request.app.state.sessions, request.app.state.settings, request.app.state.git, user, task_id,
        body.head_sha if body else None))


@router.delete("/api/tasks/{task_id}/merge")
async def stop_merge(request: Request, task_id: str):
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        return service.task_json(await service.stop_merge(s, user, task_id))


@router.post("/api/tasks/{task_id}/answer")
async def answer_task(request: Request, task_id: str, body: AnswerBody):
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        answers = body.answers if isinstance(body.answers, str) else [a.model_dump() for a in body.answers]
        return service.task_json(await service.answer_task(s, user, task_id, answers))


# Scoping chats (BUILD_SPEC 15.1)

@router.get("/api/scopes")
async def list_scopes(request: Request):
    async with _db(request) as s:
        user = await _user(request, s)
        return {"scopes": [service.scope_json(sc, []) for sc in await service.list_scopes(s, user)]}


@router.post("/api/scopes", status_code=201)
async def create_scope(request: Request, body: ScopeBody):
    async with _db(request) as s:
        user = await _user(request, s)
    repo_name = await service.scope_target(*target_args(request), user, body.repo, body.base_branch)
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        sc = await service.create_scope(s, request.app.state.settings, user, repo_name=repo_name,
                                        message=body.message, base_branch=body.base_branch,
                                        screenshots=_decoded(body.screenshots))
        return await _scope_out(s, sc)


@router.get("/api/scopes/{scope_id}")
async def get_scope(request: Request, scope_id: str):
    async with _db(request) as s:
        user = await _user(request, s)
        sc = await service.get_scope(s, user, scope_id)
        return await _scope_out(s, sc)


@router.get("/api/scopes/{scope_id}/screenshots/{attachment_id}")
async def get_screenshot(request: Request, scope_id: str, attachment_id: IdPath):
    async with _db(request) as s:
        user = await _user(request, s)
        return screenshot_response(await service.get_screenshot(s, user, scope_id, attachment_id))


@router.post("/api/scopes/{scope_id}/messages")
async def scope_message(request: Request, scope_id: str, body: MessageBody):
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        sc = await service.add_scope_message(s, request.app.state.settings, user, scope_id, body.message,
                                             _decoded(body.screenshots))
        return await _scope_out(s, sc)


@router.post("/api/scopes/{scope_id}/task", status_code=201)
async def scope_task(request: Request, scope_id: str, body: ScopeTaskBody):
    async with _db(request) as s:
        user = await _user(request, s)
    repo_name = await service.scope_task_target(request.app.state.sessions, *target_args(request), user, scope_id,
                                                body.base_branch)
    async with _db(request) as s, s.begin():
        user = await _user(request, s)
        task = await service.task_from_scope(s, request.app.state.settings, user, scope_id,
                                             title=body.title, prompt=body.prompt, hold=body.hold,
                                             start_after=body.start_after, start_when=body.start_when,
                                             base_branch=body.base_branch, repo_name=repo_name)
        return await _with_overlaps(s, user, task)


@router.get("/api/tasks/{task_id}/events")
async def task_events(request: Request, task_id: str, after: int = 0):
    """Server-sent events: `line` per log line, `status` on each status change (the first one after
    all lines stored so far), `end` when done."""
    async with _db(request) as s:
        user = await _user(request, s)
        task = await service.get_task(s, user, task_id)
    tid: uuid.UUID = task.id
    header = request.headers.get("last-event-id", "")
    # isascii: "²".isdigit() is True but int() rejects it; the length bound keeps int() cheap.
    last_id = int(header) if header.isascii() and header.isdigit() and len(header) <= 18 \
        else min(max(after, 0), 2**63 - 1)
    return StreamingResponse(_event_stream(request, tid, last_id), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


EVENT_PAGE = 500  # log lines read at a time


async def _event_stream(request: Request, task_id: uuid.UUID, last_id: int):
    last_status = None
    idle = 0
    checked = time.monotonic()
    # On shutdown an open log must not keep the server from stopping; the browser reconnects.
    while not request.app.state.stopping() and not await request.is_disconnected():
        async with _db(request) as s:
            if time.monotonic() - checked >= STREAM_CHECK_SECONDS:
                checked = time.monotonic()
                user = await sessions.current_user(request, s)
                task = await s.get(Task, task_id)
                if user is None or not (task.user_id == user.id or user.is_admin):
                    return
            rows = (await s.execute(
                select(TaskEvent).where(TaskEvent.task_id == task_id, TaskEvent.id > last_id)
                .order_by(TaskEvent.id).limit(EVENT_PAGE))).scalars().all()
            task = await s.get(Task, task_id)
            waves = None
            if task.pipeline == "wavework" and (task.status != last_status
                                                or any(wavework.is_progress_event(e.stage, e.line) for e in rows)):
                waves = wavework.render(await wavework.load(s, task))
        for e in rows:
            last_id = e.id
            data = json.dumps({"id": e.id, "at": e.at.isoformat(), "stage": e.stage, "line": e.line})
            yield f"id: {e.id}\nevent: line\ndata: {data}\n\n"
        if waves is not None:  # after the lines, so the page knows the log rows it links to
            yield f"event: waves\ndata: {json.dumps({'html': waves})}\n\n"
        if len(rows) == EVENT_PAGE:
            continue  # more lines are stored: send them before the status
        if task.status != last_status:
            last_status = task.status
            yield f"event: status\ndata: {json.dumps(service.task_json(task, with_prompt=False))}\n\n"
        finished = task.status in TaskStatus.TERMINAL or task.status == TaskStatus.NEEDS_INPUT
        if finished and not rows:
            yield "event: end\ndata: {}\n\n"
            return
        idle = 0 if rows else idle + 1
        if idle and idle % 15 == 0:
            yield ": keep-alive\n\n"
        await asyncio.sleep(1)


# Releases (BUILD_SPEC 9, "Releases")

@router.get("/api/releases")
async def list_releases(request: Request):
    async with _db(request) as s:
        await _user(request, s, admin=True)
    overviews = await releases.overviews(request.app.state.settings, request.app.state.git)
    async with _db(request) as s:
        return {"repos": [ov.json() for ov in overviews],
                "history": [releases.release_json(r) for r in await releases.history(s)]}


@router.post("/api/releases", status_code=201)
async def create_release(request: Request, body: ReleaseBody):
    async with _db(request) as s, s.begin():
        user = await _user(request, s, admin=True)
        release = await releases.create(s, request.app.state.settings, request.app.state.git, user, body.repo,
                                        sha=body.sha, tag=body.tag)
        return releases.release_json(release)


# Admin

@router.get("/api/admin/users")
async def admin_users(request: Request):
    async with _db(request) as s:
        await _user(request, s, admin=True)
        settings = request.app.state.settings
        return {"users": [service.me(u, settings) for u in await service.list_users(s)]}


@router.post("/api/admin/users", status_code=201)
async def admin_create_user(request: Request, body: UserBody):
    async with _db(request) as s, s.begin():
        await _admin_session(request, s)
        if request.app.state.settings.auth_mode != "local":
            return error(409, "oidc_mode", "With OIDC, users are created on their first login.")
        try:
            user = await local.create_account(s, username=body.username, password=body.password,
                                              display_name=body.display_name, email=body.email,
                                              is_admin=body.is_admin)
        except local.AccountError as exc:
            return error(422, "invalid_user", str(exc))
        return service.me(user, request.app.state.settings)


@router.get("/api/admin/preflight")
async def admin_preflight(request: Request):
    async with _db(request) as s:
        await _user(request, s, admin=True)
    report = await request.app.state.preflight_report()
    if report is None:
        return error(404, "no_report", "No preflight report yet.")
    return report


@router.post("/api/admin/preflight")
async def admin_run_preflight(request: Request):
    async with _db(request) as s:
        await _user(request, s, admin=True)
    return await request.app.state.run_preflight()
