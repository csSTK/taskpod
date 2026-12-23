"""Task page (BUILD_SPEC section 15): server-rendered Jinja2, small HTMX and SSE touches."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.datastructures import UploadFile

from sqlalchemy import select

from taskpod import (accounts, attachments, dashboard, inbox, intake, jira, notifications, partial, releases,
                     revise, usage, wavework)
from taskpod import repos as repos_mod
from taskpod import scope as scope_mod
from taskpod import service, vault
from taskpod.api.routes import IdPath, SlotPath, screenshot_response, target_args
from taskpod.auth import local, mfa, sessions
from taskpod.db import repo
from taskpod.db.models import IntakeRecord, MergeState, ScopeSession, ScopeStatus, Task, TaskStatus, User
from taskpod.git import app_setup
from taskpod.git.base import GitHostError, pr_number
from taskpod.logs import audit
from taskpod.notice import USAGE_NOTICE
from taskpod.questions import answers_from_form, parse_questions
from taskpod.service import ServiceError

log = logging.getLogger("taskpod.ui")
router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.filters["draft"] = scope_mod.load_draft


def _resume_time(at: datetime | str) -> str:
    """`HH:MM UTC`, with the date when it is not within the next day."""
    at = (datetime.fromisoformat(at) if isinstance(at, str) else at).astimezone(timezone.utc)
    return at.strftime("%H:%M UTC" if at - repo.now() < timedelta(hours=20) else "%Y-%m-%d %H:%M UTC")


templates.env.filters["resume_time"] = _resume_time
templates.env.filters["duration"] = usage.format_duration
templates.env.filters["tokens"] = usage.format_tokens
templates.env.filters["cost"] = usage.format_cost
templates.env.globals["form_key"] = lambda: str(uuid.uuid4())  # one submit of a form, see service.once
templates.env.globals["TRIGGERS"] = usage.TRIGGERS
templates.env.globals["limits"] = attachments  # screenshot limits for _shots_input.html
templates.env.globals["END_REASONS"] = usage.END_REASONS
templates.env.filters["display_status"] = service.display_status
templates.env.tests["holding_work"] = partial.has_partial_work
templates.env.filters["wave_duration"] = wavework.duration
templates.env.filters["wave_headline"] = wavework.headline
PLAIN_BANNER = ("Sandboxes on this cluster share the node kernel. "
                "Install gVisor or Kata Containers for stronger isolation.")


class Redirect(Exception):
    def __init__(self, url: str):
        self.url = url


def _db(request: Request):
    return request.app.state.sessions()


def render(request: Request, name: str, user: User | None = None, status: int = 200, **ctx) -> HTMLResponse:
    settings = request.app.state.settings
    ctx.update(
        user=user,
        me=service.me(user, settings) if user else None,
        csrf_token=sessions.csrf_token(request),
        settings=settings,
        auth_mode=settings.auth_mode,
        credential_kind=settings.credential_kind,
        isolation_mode=request.app.state.isolation_mode(),
        plain_banner=PLAIN_BANNER,
        egress_warning=request.app.state.egress_warning(),
    )
    return templates.TemplateResponse(request, name, ctx, status_code=status)


async def page_user(request: Request, s, *, notice: bool = True, admin: bool = False) -> User:
    user = await sessions.current_user(request, s)
    if user is None:
        sessions.remember_target(request)
        raise Redirect("/login")
    if not await sessions.csrf_ok(request):
        raise ServiceError(403, "csrf", "Your session expired. Reload the page and try again.")
    if notice and user.accepted_notice_at is None:
        sessions.remember_target(request)
        raise Redirect("/notice")
    if admin and not user.is_admin:
        raise ServiceError(403, "admin_only", "Only admins can open this page.")
    return user


async def _admin_session(request: Request, s) -> User:
    """An admin in a browser session, for changes to accounts and to the GitHub App: a leaked API
    token must not become an account of its own or weaken someone's login."""
    user = await page_user(request, s, admin=True)
    if sessions.token_auth(request):
        raise ServiceError(403, "session_required", "Do this from a browser session.")
    return user


async def _form(request: Request):
    """A POST's form, read only once the session is known to be valid. Uploads are parsed (and
    file parts spooled to disk) only for logged-in users; page_user then checks the rest."""
    async with _db(request) as s:
        if await sessions.current_user(request, s) is None:
            raise Redirect("/login")
    return await sessions.read_form(request)


def back(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


# Login and notice

@router.get("/login")
async def login_page(request: Request):
    if request.app.state.settings.auth_mode == "oidc":
        return render(request, "login.html", oidc=True)
    return render(request, "login.html")


@router.post("/login")
async def login_submit(request: Request):
    if request.app.state.settings.auth_mode != "local":
        return back("/login")
    form = await sessions.read_form(request, max_files=0)  # before anyone is known: no uploads
    if not await sessions.csrf_ok(request):
        return render(request, "login.html", error="Your session expired. Try again.", status=403)
    async with _db(request) as s, s.begin():
        try:
            user = await local.authenticate(s, str(form.get("username", "")), str(form.get("password", "")),
                                            device=sessions.device(request), address=sessions.client_address(request))
        except ServiceError as exc:  # too many attempts
            return render(request, "login.html", error=exc.message, status=exc.status)
        if user is None:
            return render(request, "login.html", error="Wrong user name or password.", status=401)
        if mfa.enabled(user):
            sessions.start_mfa(request, user)
            return back("/login/mfa")
        response = back(sessions.login(request, user))
        sessions.remember_device(request, response, user)
    return response


@router.get("/login/mfa")
async def login_mfa_page(request: Request):
    async with _db(request) as s:
        if await sessions.mfa_pending_user(request, s) is None:
            return back("/login")
    return render(request, "login_mfa.html")


@router.post("/login/mfa")
async def login_mfa_submit(request: Request):
    form = await sessions.read_form(request, max_files=0)
    if not await sessions.csrf_ok(request):
        return render(request, "login.html", error="Your session expired. Log in again.", status=403)
    async with _db(request) as s, s.begin():
        user = await sessions.mfa_pending_user(request, s)
        if user is None:
            request.session.clear()
            return render(request, "login.html", error="That took too long. Log in again.", status=401)
        await mfa.lock(s, user)
        try:
            mfa.verify(_master_key(request), user, str(form.get("code", "")))
        except mfa.MfaError as exc:
            # Returned, not raised: the failure counter must be committed.
            return render(request, "login_mfa.html", error=str(exc), status=401)
        response = back(sessions.login(request, user))
        sessions.remember_device(request, response, user)
    return response


@router.post("/logout")
async def logout(request: Request):
    if sessions.session_user_id(request) and await sessions.csrf_ok(request):
        async with _db(request) as s, s.begin():
            await sessions.logout(request, s)
    return back("/login")


@router.get("/notice")
async def notice_page(request: Request):
    async with _db(request) as s:
        user = await page_user(request, s, notice=False)
        if user.accepted_notice_at is not None:
            return back("/")
        return render(request, "notice.html", user, notice=USAGE_NOTICE)


@router.post("/notice")
async def notice_accept(request: Request):
    async with _db(request) as s, s.begin():
        user = await page_user(request, s, notice=False)
        await service.accept_notice(s, user)
    return back(sessions.take_target(request))


# Tasks

# Task list filters: key, label, statuses as shown (service.display_status).
FILTERS = (
    ("all", "All", None),
    ("waiting", "Waiting", (TaskStatus.WAITING,)),
    ("active", "Active", (TaskStatus.QUEUED, TaskStatus.STARTING, TaskStatus.RUNNING, TaskStatus.PUSHING)),
    ("needs_input", "Needs you", (TaskStatus.NEEDS_INPUT,)),
    ("done", "Done", (TaskStatus.DONE,)),
    ("failed", "Failed", (TaskStatus.FAILED, "stopped")),
    ("dropped", "Cancelled or dismissed", (TaskStatus.CANCELLED, "dismissed")),
)

# The steps each pipeline goes through, as the task page shows them before they start. The runner
# and the worker announce each one with a `TASKPOD_STEP <id> <title>` line (BUILD_SPEC 10.6).
PIPELINE_STEPS = {
    "plain": [("clone", "Clone repository"), ("claude", "Run Claude Code"), ("push", "Commit and push"),
              ("pr", "Open pull request")],
    "wavework": [("clone", "Clone repository"), ("beads", "Bootstrap beads"), ("plan", "Plan with text-to-task"),
                 ("implement", "Implement with next-task"), ("push", "Push work branch"), ("pr", "Open pull request")],
    # An attempt that merges the base branch into the PR branch (BUILD_SPEC 9, "Merge").
    "merge": [("clone", "Clone repository"), ("merge", "Merge base branch"), ("claude", "Resolve conflicts"),
              ("push", "Commit and push"), ("pr", "Update pull request")],
}


def pipeline_steps(settings, pipeline: str) -> list[tuple[str, str]]:
    """The planned steps of a pipeline. A factory's come from its manifest when the values carry it
    inline; otherwise the page shows them as the runner announces them."""
    if pipeline in PIPELINE_STEPS:
        return PIPELINE_STEPS[pipeline]
    factory = settings.factories.get(pipeline)
    if factory is None:
        return []
    push = "Push work branch" if (factory.manifest or {}).get("git") == "local-origin" else "Commit and push"
    return [("clone", "Clone repository"), *factory.steps, ("push", push), ("pr", "Open pull request")]


TASKS_PER_PAGE = 100  # below sessions.FORM_MAX_FIELDS: all of a page's tasks can be dismissed at once


def _page_of(value: str | None, total: int, size: int) -> dict:
    """The page a query parameter asks for, kept within the pages there are."""
    pages = max(1, -(-total // size))
    try:
        page = min(max(1, int(value or 1)), pages)
    except ValueError:
        page = 1
    first = (page - 1) * size
    return {"page": page, "pages": pages, "total": total, "first": first + 1, "last": min(first + size, total)}


@router.get("/")
async def inbox_page(request: Request, status: str | None = None):
    """Home: the person's tasks sorted by what they have to do next (BUILD_SPEC 15, "Inbox")."""
    if status is not None:  # links from before the inbox: the task list with that filter
        return back(f"/tasks?status={quote(status, safe='')}")
    async with _db(request) as s:
        user = await page_user(request, s)
        at = repo.now()
        lanes = inbox.build(await inbox.load(s, user, at), at)
        task_count = await service.count_visible_tasks(s, user)
        await s.commit()  # gives the connection back while GitHub may be asked
        repos = await request.app.state.repos.available()
        return render(request, "inbox.html", user, lanes=lanes, headline=inbox.headline(lanes),
                      explain=inbox.explain,
                      retention_days=request.app.state.settings.branch_retention_days, task_count=task_count,
                      getting_started=_getting_started(request, user, repos, task_count))


@router.get("/tasks")
async def tasks_page(request: Request, status: str = "all"):
    """Every task of the person, with status filters."""
    async with _db(request) as s:
        user = await page_user(request, s)
        by_status = await service.count_by_shown_status(s, user)
        filters = [{"key": k, "label": label, "count": sum(n for st, n in by_status.items() if of is None or st in of)}
                   for k, label, of in FILTERS]
        current = next((f for f in filters if f["key"] == status), filters[0])
        pager = _page_of(request.query_params.get("page"), current["count"], TASKS_PER_PAGE)
        tasks = await service.visible_tasks(s, user, shown=dict((k, of) for k, _, of in FILTERS)[current["key"]],
                                            limit=TASKS_PER_PAGE, offset=pager["first"] - 1)
        return render(request, "tasks.html", user, tasks=tasks, filters=filters, current_filter=current["key"],
                      pager=pager,
                      task_usage=await usage.list_figures(s, [t.id for t in tasks]),
                      pickable={t.id for t in tasks if status == "failed" and service.can_dismiss(t)})


async def _render_new_task(request: Request, s, user: User, *, form: dict | None = None, status: int = 200,
                           **extra) -> HTMLResponse:
    await s.commit()  # gives the connection back while GitHub may be asked
    return render(request, "new_task.html", user, form=form, status=status,
                  repos=await request.app.state.repos.available(),
                  candidates=await service.dependency_candidates(s, user),
                  templates=await service.list_templates(s, user), **extra)


@router.get("/tasks/new")
async def new_task_page(request: Request, prompt: str = ""):
    """The task form. The header's "Ask Claude to…" field opens it with the request filled in."""
    async with _db(request) as s:
        user = await page_user(request, s)
        return await _render_new_task(request, s, user, form={"prompt": prompt} if prompt else None)


def _getting_started(request: Request, user: User, repos: list[str], task_count: int) -> list[dict] | None:
    """The first-run checklist on the Inbox (BUILD_SPEC 15): None once every step is done."""
    app_ready = getattr(request.app.state.git, "configured", True)
    steps = [
        {"done": app_ready, "text": "Create the GitHub App" if user.is_admin else "An admin creates the GitHub App",
         "href": "/admin#github-app" if user.is_admin else None},
        {"done": bool(repos), "text": "Install the App on a repository and allow it in git.allowedRepos"
         if user.is_admin else "An admin adds a repository", "href": "/admin#repositories" if user.is_admin else None},
        {"done": user.has_token, "text": "Save your Claude token (claude setup-token)", "href": "/token"},
        {"done": task_count > 0, "text": "Submit your first task", "href": "/tasks/new"},
    ]
    return None if all(s["done"] for s in steps) else steps


@router.post("/tasks")
async def tasks_submit(request: Request):
    form = await _form(request)
    async with _db(request) as s:
        user = await page_user(request, s)
    async with _db(request) as s:
        try:
            also = [str(r) for r in form.getlist("also_repos") if str(r) != str(form.get("repo", ""))]
            if also:  # a batch: the same task in every picked repository (BUILD_SPEC 9, "Batch")
                if _start_after(form)["start_after"]:
                    raise ServiceError(422, "invalid_task", "Start after works for one repository at a time.")
                targets = await service.batch_targets(*target_args(request), user, [str(form.get("repo", ""))] + also,
                                                      _base_branch(form))
            else:
                repo_name = await service.task_target(*target_args(request), user, str(form.get("repo", "")),
                                                      _base_branch(form))
            async with s.begin():
                user = await page_user(request, s)
                made = await service.once(s, user, str(form.get("form_key", "")))
                if made and (sent := await s.get(Task, made)):
                    if await _sent_before(s, sent, form):
                        return back(f"/tasks/{sent.id}")
                    made = None  # the same page, sent again with another task
                if also:
                    tasks = await service.create_batch(
                        s, request.app.state.settings, user, targets=targets,
                        title=_title(form), prompt=str(form.get("prompt", "")),
                        ticket_key=str(form.get("ticket_key", "")), hold="hold" in form, task_id=made)
                    return back(f"/tasks/{tasks[0].id}")
                task = await service.create_task(
                    s, request.app.state.settings, user, repo_name=repo_name,
                    title=_title(form), prompt=str(form.get("prompt", "")),
                    ticket_key=str(form.get("ticket_key", "")), base_branch=_base_branch(form),
                    hold="hold" in form, task_id=made, **_start_after(form))
            return back(f"/tasks/{task.id}")
        except ServiceError as exc:
            if exc.code in ("csrf", "notice_not_accepted"):
                raise
            async with _db(request) as s2:
                return await _render_new_task(request, s2, await page_user(request, s2), form=_form_after_error(form),
                                              error=exc.message, suggestion=exc.details.get("suggestion"),
                                              status=exc.status)


async def _sent_before(s, task: Task, form) -> bool:
    """`task` is what this form asks for: a second click, not a page that was changed and sent again."""
    # In lower case: the task has the name as GitHub writes it.
    repos = {str(r).strip().lower() for r in [form.get("repo", ""), *form.getlist("also_repos")]}
    made_for = {t.repo.lower() for t in await service.batch_of(s, task)} or {task.repo.lower()}
    return (task.title == _title(form).strip()[:300] and task.prompt == str(form.get("prompt", "")).strip()
            and made_for == repos)


# Dashboard (BUILD_SPEC 15, "Dashboard")

@router.get("/dashboard")
async def dashboard_page(request: Request, days: int = 30):
    async with _db(request) as s:
        user = await page_user(request, s)
        data = await dashboard.build(s, user, repo.now(), days)
        return render(request, "dashboard.html", user, d=data, periods=dashboard.PERIODS)


# Settings: one page that leads to the person's own settings and, for admins, the admin pages.

@router.get("/settings")
async def settings_page(request: Request):
    async with _db(request) as s:
        user = await page_user(request, s)
        return render(request, "settings.html", user)


# Templates (BUILD_SPEC 15, "Templates")

@router.get("/templates")
async def templates_page(request: Request):
    async with _db(request) as s:
        user = await page_user(request, s)
        return render(request, "templates.html", user, templates=await service.list_templates(s, user))


@router.post("/templates")
async def template_save(request: Request):
    """Save the task form as a template (the form's own fields, plus `template_name`)."""
    form = await _form(request)
    async with _db(request) as s:
        await page_user(request, s)
    repo_name = str(form.get("repo", "")).strip()
    repo_name = await request.app.state.repos.canonical(repo_name) if repo_name else None
    async with _db(request) as s:
        try:
            async with s.begin():
                user = await page_user(request, s)
                await service.create_template(
                    s, request.app.state.settings, user, name=str(form.get("template_name", "")),
                    title=str(form.get("title", "")), prompt=str(form.get("prompt", "")),
                    repo_name=repo_name, base_branch=str(form.get("base_branch", "")) or None,
                    shared=form.get("template_shared") == "on")
        except ServiceError as exc:
            if exc.code == "csrf":
                raise
            async with _db(request) as s2:  # the task form it was sent from, with everything typed there
                return await _render_new_task(request, s2, await page_user(request, s2), form=_form_after_error(form),
                                              template_error=exc.message, status=exc.status)
    return back("/templates?saved=1")


@router.post("/templates/{template_id}/delete")
async def template_delete(request: Request, template_id: str):
    async with _db(request) as s, s.begin():
        user = await page_user(request, s)
        await service.delete_template(s, user, template_id)
    return back("/templates")


def _title(form) -> str:
    """The task's title: the field, or else the first line of the task text (the header's ask field
    fills only the text)."""
    title = str(form.get("title", "")).strip()
    if title:
        return title
    first = next((line.strip() for line in str(form.get("prompt", "")).splitlines() if line.strip()), "")
    return first if len(first) <= 80 else first[:79].rstrip() + "…"


def _base_branch(form) -> str:
    """The base branch from a form: the one-click "Use `dev`" fix wins over the text field."""
    return str(form.get("base_branch_fix") or form.get("base_branch") or "main")


def _form_after_error(form) -> dict:
    data = dict(form)
    data["base_branch"] = _base_branch(form)
    data["also_repos"] = [str(r) for r in form.getlist("also_repos")]
    return data


def _no_form_for(exc: ServiceError) -> bool:
    """Errors that no form can be shown again for: the session, the notice, not this user's page."""
    return exc.code in ("csrf", "notice_not_accepted", "not_found", "not_submitter")


def _start_after(form) -> dict:
    """"Start after" from a task form: the one-click overlap button wins over the select."""
    return {"start_after": str(form.get("start_after_click") or form.get("start_after") or "") or None,
            "start_when": str(form.get("start_when") or "done")}


@router.get("/tasks/{task_id}")
async def task_page(request: Request, task_id: str):
    async with _db(request) as s:
        return await _render_task(request, s, await page_user(request, s), task_id)


async def _render_task(request: Request, s, user: User, task_id: str, *, status: int = 200, **extra) -> HTMLResponse:
    """The task page; `extra`: a refused form's `form_error` and what was typed (`revise_text`, `answers`),
    or `merge_error` and `merge_head` when the PR's head is not the commit the admin asked to merge."""
    task = await service.get_task(s, user, task_id)
    questions = None
    if task.status == TaskStatus.NEEDS_INPUT:
        questions = parse_questions(task.questions)
    dependents = await service.dependents_of(s, task)
    overlaps = []
    if task.user_id == user.id and task.status in (TaskStatus.WAITING, TaskStatus.QUEUED) \
            and not task.depends_pending:
        waiting_for_this = {t.id for t in dependents}
        overlaps = [t for t in await service.overlapping_tasks(s, user, task.repo, task.base_branch, exclude=task.id)
                    if t.id not in waiting_for_this]
    shots, scope_id = [], None
    if task.user_id == user.id:  # screenshots, like chats, are only the submitter's
        scope_id, shots = await service.task_screenshots(s, task)
    figures = await usage.task_usage(s, task, repo.now())
    pr_closed = task.pr_state == "closed" and not task.pr_merged and pr_number(task.pr_url) is not None \
        and task.status in TaskStatus.TERMINAL
    return render(request, "task.html", user, status=status, task=task, questions=questions,
                  screenshots=shots, scope_id=scope_id,
                  dependency=await service.dependency_of(s, task), dependents=dependents, overlaps=overlaps,
                  batch=await service.batch_of(s, task),
                  start_when=service.START_WHEN,
                  cancellable=task.status in service.CANCELLABLE,
                  dismissable=service.can_dismiss(task),
                  retention_days=request.app.state.settings.branch_retention_days,
                  startable=task.user_id == user.id and task.status == TaskStatus.WAITING,
                  rerunnable=task.user_id == user.id and service.can_rerun(task),
                  pr_closed=pr_closed,
                  revisable=task.user_id == user.id and service.can_revise(task)
                  and task.merge_state not in MergeState.OPEN and not task.pr_merged and not pr_closed,
                  mergeable=user.is_admin and service.can_merge(task) and not pr_closed,
                  merge_open=task.merge_state in MergeState.OPEN,
                  merge_withdrawable=user.is_admin and task.merge_state in MergeState.POLLED,
                  revision=await repo.latest_event(s, task.id, revise.STAGE) if task.continue_branch else None,
                  pr_retry=partial.can_retry_pull_request(task),
                  partial_work=partial.links(task, request.app.state.settings.git_host),
                  usage=figures,
                  ended={a["attempt"]: {"reason": a["end_reason"], "at": a["ended_at"]}
                         for a in figures["attempts"] if a["ended_at"]},
                  steps=[{"id": i, "title": t} for i, t in pipeline_steps(
                      request.app.state.settings,
                      "merge" if task.merge_state == MergeState.FIXING else task.pipeline)],
                  waves=await wavework.load(s, task),
                  live=task.status not in TaskStatus.TERMINAL and task.status != TaskStatus.NEEDS_INPUT, **extra)


@router.get("/tasks/{task_id}/log.txt")
async def task_log(request: Request, task_id: str):
    """The whole log as plain text: for download, and for browsers without JavaScript."""
    async with _db(request) as s:
        user = await page_user(request, s)
        task = await service.get_task(s, user, task_id)
        lines = [f"{at.strftime('%Y-%m-%d %H:%M:%S')} [{stage}] {line}"
                 for at, stage, line in await repo.event_lines(s, task.id)]
    return PlainTextResponse("\n".join(lines) + "\n", headers={
        "Content-Disposition": f'inline; filename="taskpod-{task.id}.log"', "Cache-Control": "no-store"})


@router.post("/tasks/{task_id}/cancel")
async def task_cancel(request: Request, task_id: str):
    async with _db(request) as s, s.begin():
        user = await page_user(request, s)
        await service.cancel_task(s, user, task_id)
    return back(f"/tasks/{task_id}")


@router.post("/tasks/dismiss")
async def tasks_dismiss(request: Request):
    """The tasks picked in the list of failed tasks."""
    form = await _form(request)
    async with _db(request) as s, s.begin():
        user = await page_user(request, s)
        await service.dismiss_tasks(s, user, [str(t) for t in form.getlist("task_id")][:200])
    return back("/tasks?status=failed")


@router.post("/tasks/{task_id}/dismiss")
async def task_dismiss(request: Request, task_id: str):
    form = await _form(request)
    async with _db(request) as s, s.begin():
        user = await page_user(request, s)
        await service.dismiss_task(s, user, task_id)
    return back("/" if form.get("from") == "inbox" else f"/tasks/{task_id}")


@router.post("/tasks/{task_id}/restore")
async def task_restore(request: Request, task_id: str):
    async with _db(request) as s, s.begin():
        user = await page_user(request, s)
        await service.restore_task(s, user, task_id)
    return back(f"/tasks/{task_id}")


@router.post("/tasks/{task_id}/start")
async def task_start(request: Request, task_id: str):
    async with _db(request) as s, s.begin():
        user = await page_user(request, s)
        await service.start_task(s, request.app.state.settings, user, task_id)
    return back(f"/tasks/{task_id}")


@router.post("/tasks/{task_id}/start-after")
async def task_start_after(request: Request, task_id: str):
    form = await _form(request)
    async with _db(request) as s, s.begin():
        user = await page_user(request, s)
        await service.set_dependency(s, request.app.state.settings, user, task_id,
                                     str(form.get("task_id") or "") or None, str(form.get("start_when") or "done"))
    return back(f"/tasks/{task_id}")


@router.post("/tasks/{task_id}/rerun")
async def task_rerun(request: Request, task_id: str):
    async with _db(request) as s, s.begin():
        user = await page_user(request, s)
        fresh = (await sessions.read_form(request)).get("fresh") == "1"
        await service.rerun_task(s, request.app.state.settings, user, task_id, fresh=fresh)
    return back(f"/tasks/{task_id}")


@router.post("/tasks/{task_id}/revise")
async def task_revise(request: Request, task_id: str):
    form = await _form(request)
    text = str(form.get("instructions", ""))
    async with _db(request) as s:
        user = await page_user(request, s)
    try:
        await service.request_revision(request.app.state.sessions, request.app.state.settings, request.app.state.git,
                                       user, task_id, text)
    except ServiceError as exc:
        if _no_form_for(exc):
            raise
        async with _db(request) as s:
            return await _render_task(request, s, await page_user(request, s), task_id, status=exc.status,
                                      form_error=exc.message, revise_text=text)
    return back(f"/tasks/{task_id}")


@router.post("/tasks/{task_id}/check-pr")
async def task_check_pr(request: Request, task_id: str):
    """Look again at a pull request that was closed: it may have been reopened."""
    async with _db(request) as s:
        user = await page_user(request, s)
    await service.check_reopened(request.app.state.sessions, request.app.state.git, user, task_id)
    return back(f"/tasks/{task_id}")


@router.post("/tasks/{task_id}/merge")
async def task_merge(request: Request, task_id: str):
    async with _db(request) as s:
        user = await page_user(request, s)
    form = await sessions.read_form(request)
    # The commit the page showed. A page from before it had the field sends none.
    head = str(form["head_sha"]) if "head_sha" in form else None
    try:
        await service.request_merge(request.app.state.sessions, request.app.state.settings, request.app.state.git,
                                    user, task_id, head)
    except ServiceError as exc:
        if exc.code != "head_moved":
            raise
        async with _db(request) as s:
            return await _render_task(request, s, await page_user(request, s), task_id, status=exc.status,
                                      merge_error=exc.message, merge_head=exc.details["head_sha"])
    return back(f"/tasks/{task_id}")


@router.post("/tasks/{task_id}/merge/stop")
async def task_merge_stop(request: Request, task_id: str):
    async with _db(request) as s, s.begin():
        user = await page_user(request, s)
        await service.stop_merge(s, user, task_id)
    return back(f"/tasks/{task_id}")


@router.post("/tasks/{task_id}/answer")
async def task_answer(request: Request, task_id: str):
    form = await _form(request)
    async with _db(request) as s:
        try:
            async with s.begin():
                user = await page_user(request, s)
                if "answers" in form:  # one free-text box (older pages)
                    answers = str(form.get("answers", ""))
                else:
                    task = await service.get_task(s, user, task_id)
                    answers = answers_from_form(parse_questions(task.questions), form)
                await service.answer_task(s, user, task_id, answers)
        except ServiceError as exc:
            if _no_form_for(exc):
                raise
            async with _db(request) as s2:
                return await _render_task(request, s2, await page_user(request, s2), task_id, status=exc.status,
                                          form_error=exc.message, answers=dict(form))
    return back(f"/tasks/{task_id}")


# Scoping chats (BUILD_SPEC 15.1)

async def _form_screenshots(form) -> list[tuple[str, bytes]]:
    """The screenshots of a chat form (BUILD_SPEC 15.2); a file input left empty sends none."""
    shots = []
    for f in form.getlist("screenshots"):
        if isinstance(f, UploadFile) and f.filename:
            shots.append((f.filename, await f.read(attachments.MAX_BYTES + 1)))
    return shots


@router.get("/scope")
async def scopes_page(request: Request):
    async with _db(request) as s:
        user = await page_user(request, s)
        scopes = await service.list_scopes(s, user)
        await s.commit()  # gives the connection back while GitHub may be asked
        return render(request, "scopes.html", user, scopes=scopes,
                      repos=await request.app.state.repos.available())


@router.post("/scope")
async def scope_create(request: Request):
    form = await _form(request)
    async with _db(request) as s:
        user = await page_user(request, s)
    async with _db(request) as s:
        try:
            repo_name = await service.scope_target(*target_args(request), user, str(form.get("repo", "")),
                                                   _base_branch(form))
            async with s.begin():
                user = await page_user(request, s)
                made = await service.once(s, user, str(form.get("form_key", "")))
                if made and (sent := await s.get(ScopeSession, made)):
                    first = (await service.scope_messages(s, sent))[0]
                    if sent.repo.lower() == str(form.get("repo", "")).strip().lower() and first.text == str(form.get("message", "")).strip():
                        return back(f"/scope/{sent.id}")  # a second click
                    made = None
                sc = await service.create_scope(s, request.app.state.settings, user,
                                                repo_name=repo_name, message=str(form.get("message", "")),
                                                base_branch=_base_branch(form),
                                                screenshots=await _form_screenshots(form), scope_id=made)
            return back(f"/scope/{sc.id}")
        except ServiceError as exc:
            if exc.code in ("csrf", "notice_not_accepted"):
                raise
            async with _db(request) as s2:
                user = await page_user(request, s2)
                scopes = await service.list_scopes(s2, user)
                await s2.commit()
                return render(request, "scopes.html", user, scopes=scopes,
                              repos=await request.app.state.repos.available(), error=exc.message,
                              form=_form_after_error(form), suggestion=exc.details.get("suggestion"),
                              status=exc.status)


@router.get("/scope/{scope_id}")
async def scope_page(request: Request, scope_id: str):
    async with _db(request) as s:
        user = await page_user(request, s)
        return await _render_scope(request, s, user, scope_id)


async def _render_scope(request: Request, s, user: User, scope_id: str, *, status: int = 200, **extra) -> HTMLResponse:
    """The chat page; `extra`: a failed Create task's `task_error`, `suggestion` and `task_form`."""
    sc = await service.get_scope(s, user, scope_id)
    messages = await service.scope_messages(s, sc)
    draft = scope_mod.load_draft(sc.draft)
    last_agent = max((m.id for m in messages if m.role == "agent"), default=None)
    overlaps, candidates = [], []
    if not sc.task_id:
        overlaps = await service.overlapping_tasks(s, user, sc.repo, sc.base_branch)
        candidates = [t for t in await service.dependency_candidates(s, user) if t.repo.lower() == sc.repo.lower()]
    return render(request, "scope.html", user, scope=sc, messages=messages, draft=draft,
                  screenshots=await service.scope_screenshots(s, sc),
                  overlaps=overlaps, candidates=candidates,
                  readiness=scope_mod.readiness(draft), last_agent=last_agent,
                  busy=sc.status in ScopeStatus.BUSY, loads=json.loads, status=status, **extra)


@router.post("/scope/{scope_id}/messages")
async def scope_message(request: Request, scope_id: str):
    form = await _form(request)
    async with _db(request) as s:
        try:
            async with s.begin():
                user = await page_user(request, s)
                await service.add_scope_message(s, request.app.state.settings, user, scope_id,
                                                str(form.get("message", "")), await _form_screenshots(form))
        except ServiceError as exc:
            if _no_form_for(exc):
                raise
            async with _db(request) as s2:  # keep what the user wrote
                user = await page_user(request, s2)
                if exc.code == "scope_busy":
                    said = await service.scope_messages(s2, await service.get_scope(s2, user, scope_id))
                    if said and said[-1].role == "user" and said[-1].text == str(form.get("message", "")).strip():
                        return back(f"/scope/{scope_id}")  # a second click
                return await _render_scope(request, s2, user, scope_id, status=exc.status,
                                           message_error=exc.message, message_text=str(form.get("message", "")))
    return back(f"/scope/{scope_id}")


@router.get("/scope/{scope_id}/screenshots/{attachment_id}")
async def scope_screenshot(request: Request, scope_id: str, attachment_id: IdPath):
    async with _db(request) as s:
        user = await page_user(request, s)
        return screenshot_response(await service.get_screenshot(s, user, scope_id, attachment_id))


@router.post("/scope/{scope_id}/close")
async def scope_close(request: Request, scope_id: str):
    async with _db(request) as s, s.begin():
        user = await page_user(request, s)
        await service.close_scope(s, user, scope_id)
    return back("/scope")


@router.post("/scope/{scope_id}/task")
async def scope_task(request: Request, scope_id: str):
    form = await _form(request)
    async with _db(request) as s:
        user = await page_user(request, s)
    async with _db(request) as s:
        try:
            repo_name = await service.scope_task_target(
                request.app.state.sessions, *target_args(request), user, scope_id,
                str(form.get("base_branch_fix") or "") or None)
            async with s.begin():
                user = await page_user(request, s)
                task = await service.task_from_scope(
                    s, request.app.state.settings, user, scope_id,
                    title=str(form["title"]) if "title" in form else None,
                    prompt=str(form["prompt"]) if "prompt" in form else None, hold="hold" in form,
                    base_branch=str(form.get("base_branch_fix") or "") or None, repo_name=repo_name,
                    **_start_after(form))
            return back(f"/tasks/{task.id}")
        except ServiceError as exc:
            if _no_form_for(exc):
                raise
            async with _db(request) as s2:
                user = await page_user(request, s2)
                if exc.code == "scope_used":  # a second click: the task is there
                    return back(f"/tasks/{(await service.get_scope(s2, user, scope_id)).task_id}")
                return await _render_scope(request, s2, user, scope_id, status=exc.status, task_error=exc.message,
                                           suggestion=exc.details.get("suggestion"), task_form=dict(form))


# Token
# Token

def _master_key(request: Request) -> bytes:
    return vault.load_master_key(request.app.state.settings.master_key)


def _mfa_context(request: Request, user: User) -> dict:
    """Two-factor section of My token; local accounts only (OIDC: the identity provider's job)."""
    if request.app.state.settings.auth_mode != "local" or not user.password_hash:
        return {"mfa": None}
    ctx = {"enabled": mfa.enabled(user), "recovery_left": mfa.recovery_left(user)}
    secret = mfa.pending_secret(_master_key(request), user)
    if secret:
        uri = mfa.provisioning_uri(secret, user.subject)
        ctx.update(secret=mfa.format_secret(secret), qr=mfa.qr_svg(uri), uri=uri)
    return {"mfa": ctx}


async def _render_token(request: Request, s, user: User, *, status: int = 200, **extra) -> HTMLResponse:
    resp = render(request, "token.html", user, status=status, accounts=await service.list_accounts(s, user),
                  max_accounts=accounts.MAX_SLOTS, api_tokens=await service.list_api_tokens(s, user),
                  **_mfa_context(request, user), **extra)
    if resp.context.get("mfa") and (resp.context["mfa"].get("secret") or extra.get("recovery_codes")):
        resp.headers["Cache-Control"] = "no-store"  # a secret or recovery codes on the page
    return resp


@router.get("/token")
async def token_page(request: Request):
    async with _db(request) as s:
        user = await page_user(request, s)
        return await _render_token(request, s, user)


@router.post("/token")
async def token_save(request: Request):
    form = await _form(request)
    async with _db(request) as s:
        try:
            async with s.begin():
                user = await page_user(request, s)
                await service.save_token(s, request.app.state.cluster, request.app.state.settings, user,
                                         str(form.get("token", "")))
        except ServiceError as exc:
            if exc.code == "csrf":
                raise
            async with _db(request) as s2:
                return await _render_token(request, s2, await page_user(request, s2), error=exc.message,
                                           status=exc.status)
    return back("/token?saved=1")


# Notifications (BUILD_SPEC 15.3)

async def _render_notifications(request: Request, s, user: User, *, status: int = 200, **extra) -> HTMLResponse:
    rows = await notifications.for_user(s, user, limit=20)
    return render(request, "notifications.html", user, status=status, items=rows, **extra)


@router.get("/notifications")
async def notifications_page(request: Request, msg: str = ""):
    async with _db(request) as s:
        user = await page_user(request, s)
        info = {"saved": "Webhook saved.", "deleted": "Webhook deleted.",
                "tested": "Test notification sent."}.get(msg)
        return await _render_notifications(request, s, user, info=info)


async def _webhook_action(request: Request, action) -> HTMLResponse | RedirectResponse:
    form = await _form(request)
    async with _db(request) as s:
        try:
            async with s.begin():
                user = await page_user(request, s)
                msg = await action(s, user, form)
        except ServiceError as exc:
            if exc.code == "csrf":
                raise
            async with _db(request) as s2:
                return await _render_notifications(request, s2, await page_user(request, s2), error=exc.message,
                                                   status=exc.status)
    return back(f"/notifications?msg={msg}")


@router.post("/notifications/webhook")
async def webhook_save(request: Request):
    async def action(s, user, form):
        await service.save_webhook(request.app.state.settings, user, str(form.get("url", "")))
        return "saved"
    return await _webhook_action(request, action)


@router.post("/notifications/webhook/delete")
async def webhook_delete(request: Request):
    async def action(s, user, form):
        notifications.delete_webhook(user)
        return "deleted"
    return await _webhook_action(request, action)


@router.post("/notifications/webhook/test")
async def webhook_test(request: Request):
    async def action(s, user, form):
        await service.test_webhook(request.app.state.settings, user, request.app.state.notify_transport)
        return "tested"
    return await _webhook_action(request, action)


@router.post("/token/github")
async def token_github(request: Request):
    form = await _form(request)
    async with _db(request) as s:
        try:
            async with s.begin():
                user = await page_user(request, s)
                await service.set_github_login(s, user, str(form.get("login", "")))
        except ServiceError as exc:
            if exc.code == "csrf":
                raise
            async with _db(request) as s2:
                return await _render_token(request, s2, await page_user(request, s2), error=exc.message,
                                           status=exc.status)
    return back("/token")


@router.post("/token/api-tokens")
async def api_token_create(request: Request):
    form = await _form(request)
    async with _db(request) as s:
        try:
            async with s.begin():
                user = await page_user(request, s)
                if sessions.token_auth(request):
                    raise ServiceError(403, "session_required", "Create API tokens from a browser session.")
                try:
                    days = int(str(form.get("days", "90")))
                except ValueError:
                    days = 0
                row, plain = await service.create_api_token(s, user, str(form.get("name", "")), days)
        except ServiceError as exc:
            if exc.code == "csrf":
                raise
            async with _db(request) as s2:
                u = await page_user(request, s2)
                return await _render_token(request, s2, u, error=exc.message, status=exc.status)
    async with _db(request) as s:
        user = await page_user(request, s)
        # Shown once, in this response only, which is not cached.
        resp = await _render_token(request, s, user, new_api_token=plain, new_api_token_name=row.name)
        resp.headers["Cache-Control"] = "no-store"
        return resp


# Two-factor authentication (auth/mfa.py)

async def _mfa_user(request: Request, s) -> User:
    user = await page_user(request, s)
    if sessions.token_auth(request):
        raise ServiceError(403, "session_required", "Change two-factor authentication from a browser session.")
    if request.app.state.settings.auth_mode != "local" or not user.password_hash:
        raise ServiceError(404, "not_found", "Two-factor authentication is for local accounts.")
    return user


async def _password_right(request: Request, s, user: User, password) -> bool:
    """Ask a logged-in user for their own password again; wrong ones count and wait as at login."""
    return await local.authenticate(s, user.subject, str(password or ""), device=sessions.device(request),
                                    address=sessions.client_address(request)) is not None


async def _mfa_error(request: Request, message: str, status: int = 422) -> HTMLResponse:
    async with _db(request) as s:
        user = await page_user(request, s)
        return await _render_token(request, s, user, mfa_error=message, status=status)


@router.post("/token/mfa/setup")
async def mfa_setup(request: Request):
    async with _db(request) as s:
        try:
            async with s.begin():
                mfa.start_setup(_master_key(request), await _mfa_user(request, s))
        except mfa.MfaError as exc:
            return await _mfa_error(request, str(exc))
    return back("/token#mfa")


@router.post("/token/mfa/cancel")
async def mfa_cancel(request: Request):
    async with _db(request) as s, s.begin():
        user = await _mfa_user(request, s)
        if not mfa.enabled(user):
            user.mfa_secret = None
    return back("/token#mfa")


@router.post("/token/mfa/enable")
async def mfa_enable(request: Request):
    form = await _form(request)
    async with _db(request) as s:
        try:
            async with s.begin():
                user = await _mfa_user(request, s)
                await mfa.lock(s, user)
                codes = mfa.confirm_setup(_master_key(request), user, str(form.get("code", "")))
                # Sessions that logged in without the second factor end; this one goes on.
                user.session_epoch = (user.session_epoch or 0) + 1
                sessions.login(request, user)
        except mfa.MfaError as exc:
            return await _mfa_error(request, str(exc))
    async with _db(request) as s:
        # Not page_user: the renewed session has a new CSRF token, which this request can't carry.
        user = await sessions.current_user(request, s)
        return await _render_token(request, s, user, recovery_codes=codes)


@router.post("/token/mfa/recovery")
async def mfa_recovery(request: Request):
    form = await _form(request)
    error, codes = None, None
    async with _db(request) as s:
        async with s.begin():
            user = await _mfa_user(request, s)
            await mfa.lock(s, user)
            try:
                mfa.verify(_master_key(request), user, str(form.get("code", "")))
                codes = mfa.regenerate_recovery(user)
            except mfa.MfaError as exc:
                error = str(exc)  # commit the failure counter
    if error:
        return await _mfa_error(request, error)
    async with _db(request) as s:
        user = await page_user(request, s)
        return await _render_token(request, s, user, recovery_codes=codes)


@router.post("/token/mfa/disable")
async def mfa_disable(request: Request):
    form = await _form(request)
    error = None
    async with _db(request) as s:
        async with s.begin():
            user = await _mfa_user(request, s)
            if not await _password_right(request, s, user, form.get("password")):
                error = "Wrong password."
            else:
                await mfa.lock(s, user)
                try:
                    mfa.verify(_master_key(request), user, str(form.get("code", "")))
                    mfa.disable(user)
                except mfa.MfaError as exc:
                    error = str(exc)
    if error:
        return await _mfa_error(request, error)
    return back("/token#mfa")


# Own password (auth/local.py)

@router.post("/token/password")
async def password_change(request: Request):
    form = await _form(request)
    new, error, status = str(form.get("new_password", "")), None, 422
    async with _db(request) as s:
        try:
            async with s.begin():
                user = await page_user(request, s)
                if sessions.token_auth(request):
                    raise ServiceError(403, "session_required", "Change your password from a browser session.")
                if request.app.state.settings.auth_mode != "local" or not user.password_hash:
                    raise ServiceError(404, "not_found", "Only local accounts have a password.")
                local.check_new_password(user, new)  # first: a refused one must not use up a code
                epoch = user.session_epoch
                if not await _password_right(request, s, user, form.get("current_password")):
                    error = "Your current password is wrong."
                else:
                    await mfa.lock(s, user)
                    if user.session_epoch != epoch:  # an admin set another password or disabled the user meanwhile
                        raise Redirect("/login")
                    try:
                        if mfa.enabled(user):
                            mfa.verify(_master_key(request), user, str(form.get("code", "")))
                    except mfa.MfaError as exc:
                        error = str(exc)  # commit the failure counter
                    else:
                        await local.change_password(s, user, new)
                        sessions.login(request, user)  # this session goes on, all others ended
        except local.AccountError as exc:
            error = str(exc)
        except ServiceError as exc:
            if exc.code not in ("too_many_attempts", "busy"):
                raise
            error, status = exc.message, exc.status
    async with _db(request) as s:
        if error:
            return await _render_token(request, s, await page_user(request, s), password_error=error, status=status)
        # Not page_user: the renewed session has a new CSRF token, which this request can't carry.
        return await _render_token(request, s, await sessions.current_user(request, s), password_changed=True)


@router.post("/token/api-tokens/{token_id}/delete")
async def api_token_delete(request: Request, token_id: str):
    async with _db(request) as s, s.begin():
        user = await page_user(request, s)
        await service.delete_api_token(s, user, token_id)
    return back("/token#api-tokens")


@router.post("/token/automation")
async def token_automation(request: Request):
    form = await _form(request)
    async with _db(request) as s, s.begin():
        user = await page_user(request, s)
        service.set_automation(user, auto_revise=form.get("auto_revise") == "on",
                               auto_fix_ci=form.get("auto_fix_ci") == "on")
    return back("/token")


@router.post("/token/jira")
async def token_jira(request: Request):
    form = await _form(request)
    async with _db(request) as s:
        try:
            async with s.begin():
                user = await page_user(request, s)
                await service.set_jira_account(s, user, str(form.get("account", "")))
        except ServiceError as exc:
            if exc.code == "csrf":
                raise
            async with _db(request) as s2:
                return await _render_token(request, s2, await page_user(request, s2), error=exc.message,
                                           status=exc.status)
    return back("/token")


@router.post("/token/delete")
async def token_delete(request: Request):
    async with _db(request) as s, s.begin():
        user = await page_user(request, s)
        await service.delete_token(s, request.app.state.cluster, user)
    return back("/token")


@router.post("/token/accounts")
async def token_account_add(request: Request):
    form = await _form(request)
    async with _db(request) as s:
        try:
            async with s.begin():
                user = await page_user(request, s)
                await service.add_account(s, request.app.state.cluster, request.app.state.settings, user,
                                          str(form.get("token", "")), str(form.get("label", "")))
        except ServiceError as exc:
            if exc.code == "csrf":
                raise
            async with _db(request) as s2:
                return await _render_token(request, s2, await page_user(request, s2), error=exc.message,
                                           status=exc.status)
    return back("/token#accounts")


@router.post("/token/accounts/{slot}/delete")
async def token_account_delete(request: Request, slot: SlotPath):
    async with _db(request) as s, s.begin():
        user = await page_user(request, s)
        try:
            await service.delete_account(s, request.app.state.cluster, user, slot)
        except ServiceError:
            pass  # already deleted, e.g. in another tab
    return back("/token#accounts")


# Releases (BUILD_SPEC 9, "Releases"): admins only

async def _render_releases(request: Request, s, user: User, *, status: int = 200, **extra) -> HTMLResponse:
    settings = request.app.state.settings
    await s.commit()  # gives the connection back while GitHub is asked
    return render(request, "releases.html", user, status=status,
                  overviews=await releases.overviews(settings, request.app.state.git),
                  history=await releases.history(s), **extra)


@router.get("/releases")
async def releases_page(request: Request):
    async with _db(request) as s:
        user = await page_user(request, s, admin=True)
        return await _render_releases(request, s, user, created=request.query_params.get("created"))


@router.post("/releases")
async def releases_create(request: Request):
    form = await _form(request)
    repo_name = str(form.get("repo", ""))
    async with _db(request) as s:
        try:
            async with s.begin():
                user = await page_user(request, s, admin=True)
                release = await releases.create(s, request.app.state.settings, request.app.state.git, user,
                                                repo_name, sha=str(form.get("sha", "")), tag=str(form.get("tag", "")))
            return back(f"/releases?created={release.id}")
        except ServiceError as exc:
            if exc.code in ("csrf", "notice_not_accepted", "admin_only"):
                raise
            async with _db(request) as s2:
                user = await page_user(request, s2, admin=True)
                return await _render_releases(request, s2, user, status=exc.status, error=exc.message,
                                              error_repo=repo_name)


# Admin

ADMIN_TASKS_PER_PAGE = 10


async def _render_admin(request: Request, s, user: User, *, refresh: bool = False, status: int = 200,
                        **extra) -> HTMLResponse:
    task_pages = _page_of(request.query_params.get("tasks_page"),
                          await service.count_visible_tasks(s, user, all_users=True), ADMIN_TASKS_PER_PAGE)
    tasks = await service.visible_tasks(s, user, all_users=True, limit=ADMIN_TASKS_PER_PAGE,
                                        offset=task_pages["first"] - 1)
    await s.commit()  # gives the connection back while the cluster and GitHub are asked
    report = await request.app.state.preflight_report()
    repositories = await request.app.state.repos.overview(report, refresh=refresh)
    return render(request, "admin.html", user, users=await service.list_users(s), tasks=tasks,
                  task_pages=task_pages, intake_status=intake.STATUS, intake_recent=await _intake_recent(s), jira_status=jira.STATUS,
                  task_usage=await usage.list_figures(s, [t.id for t in tasks]),
                  usage_summary=await usage.summary(s, repo.now(), request.app.state.settings),
                  preflight=report, repositories=repositories,
                  git_host=request.app.state.settings.git_host, github_app=_github_app(request),
                  status=status, **extra)


def _github_app(request: Request) -> dict:
    git = request.app.state.git
    configured = getattr(git, "configured", True)
    merge = getattr(git, "merge_app", None)
    return {"configured": configured, "stored": getattr(git, "stored", None),
            "default_name": app_setup.default_name(_base_url(request)),
            "merge": merge and {"configured": merge.configured, "stored": merge.stored,
                                "default_name": app_setup.default_name(_base_url(request), merge=True)}}


def _setup_of(request: Request):
    """What a setup request is about, by its path: whether it is the merge App, its provider, and
    how the admin page calls it."""
    git = request.app.state.git
    if not request.url.path.startswith("/admin/merge-app"):
        return False, git, "GitHub App", "github-app"
    if getattr(git, "merge_app", None) is None:
        raise ServiceError(404, "not_found", "This Git host has no merge App.")
    return True, git.merge_app, "merge App", "merge-app"


def _base_url(request: Request) -> str:
    """Where GitHub sends the admin's browser back to: TASKPOD_PUBLIC_URL, else this request's URL."""
    return request.app.state.settings.public_url or str(request.base_url).rstrip("/")


async def _intake_recent(s) -> list:
    return list((await s.execute(select(IntakeRecord).order_by(IntakeRecord.id.desc()).limit(10))).scalars())


@router.get("/admin")
async def admin_page(request: Request, refresh: bool = False):
    async with _db(request) as s:
        user = await page_user(request, s, admin=True)
        return await _render_admin(request, s, user, refresh=refresh)


@router.post("/admin/users")
async def admin_create_user(request: Request):
    form = await _form(request)
    async with _db(request) as s:
        try:
            async with s.begin():
                user = await _admin_session(request, s)
                await local.create_account(
                    s, username=str(form.get("username", "")), password=str(form.get("password", "")),
                    display_name=str(form.get("display_name", "")), email=str(form.get("email", "")),
                    is_admin=form.get("is_admin") == "on")
        except local.AccountError as exc:
            async with _db(request) as s2:
                user = await page_user(request, s2, admin=True)
                return await _render_admin(request, s2, user, error=str(exc), status=422)
    return back("/admin")


async def _change_login(request: Request, change) -> HTMLResponse | RedirectResponse:
    """Run `change(s, admin, form)`, which weakens or replaces another user's login. A local admin types
    their own password for it, so an unattended browser is not enough; OIDC admins have none here."""
    form = await _form(request)
    error, status = None, 422
    async with _db(request) as s:
        try:
            async with s.begin():
                admin = await _admin_session(request, s)
                if request.app.state.settings.auth_mode == "local" and admin.password_hash \
                        and not await _password_right(request, s, admin, form.get("own_password")):
                    error = "Your own password is wrong. Nothing was changed."
                else:
                    await change(s, admin, form)
        except local.AccountError as exc:
            error = str(exc)
        except ServiceError as exc:
            if exc.code not in ("too_many_attempts", "busy"):
                raise
            error, status = exc.message, exc.status
    if error:
        async with _db(request) as s:
            user = await page_user(request, s, admin=True)
            return await _render_admin(request, s, user, error=error, status=status)
    return back("/admin")


@router.post("/admin/users/{user_id}/mfa/reset")
async def admin_reset_mfa(request: Request, user_id: str):
    async def change(s, admin: User, form) -> None:
        target = await service.get_user(s, user_id)
        if target.id == admin.id:  # that needs the password and a code
            raise ServiceError(409, "own_account", "Turn off your own two-factor authentication under My token.")
        mfa.disable(target, by=admin)
    return await _change_login(request, change)


@router.post("/admin/users/{user_id}/password")
async def admin_reset_password(request: Request, user_id: str):
    async def change(s, admin: User, form) -> None:
        await local.reset_password(s, admin, await service.get_user(s, user_id), str(form.get("password", "")))
    return await _change_login(request, change)


@router.post("/admin/users/{user_id}/{action}")
async def admin_user_action(request: Request, user_id: str, action: Literal["disable", "enable"]):
    async with _db(request) as s, s.begin():
        admin = await _admin_session(request, s)
        await service.set_disabled(s, admin, user_id, action == "disable")
    return back("/admin")


@router.post("/admin/users/{user_id}/links/{kind}/clear")
async def admin_clear_link(request: Request, user_id: str, kind: str):
    async with _db(request) as s, s.begin():
        admin = await _admin_session(request, s)
        await service.clear_link(s, admin, user_id, kind)
    return back("/admin")


# GitHub App setup (git/app_setup.py): the admin page posts here, this page posts the manifest to
# GitHub, and GitHub sends the browser back to the callback with a one-time code. The merge App has
# the same three steps under /admin/merge-app.

@router.post("/admin/github-app")
@router.post("/admin/merge-app")
async def admin_github_app_start(request: Request):
    form = await _form(request)
    async with _db(request) as s:
        user = await _admin_session(request, s)
        merge, git, what, section = _setup_of(request)
        if getattr(git, "configured", True) or merge and await git.load(force=True):
            raise ServiceError(409, "app_exists", f"Taskpod already has a {what}.")
        base = _base_url(request)
        try:
            url = app_setup.create_url(request.app.state.settings.git_host, str(form.get("owner", "")),
                                       app_setup.new_state(request.session, _state_key(merge)))
        except app_setup.SetupError as exc:
            return await _render_admin(request, s, user, status=422,
                                       **{"merge_app_error" if merge else "app_error": str(exc)})
        manifest = app_setup.manifest(base, str(form.get("name", "")), workflows=form.get("workflows") == "on",
                                      merge=merge)
        return render(request, "github_app.html", user, create_url=url, manifest=manifest,
                      manifest_json=app_setup.manifest_json(manifest), owner=str(form.get("owner", "")).strip(),
                      what=what, section=section)


def _state_key(merge: bool) -> str:
    return app_setup.MERGE_STATE_KEY if merge else app_setup.STATE_KEY


@router.get("/admin/github-app/callback")
@router.get("/admin/merge-app/callback")
async def admin_github_app_callback(request: Request, code: str = "", state: str = ""):
    async with _db(request) as s:
        user = await page_user(request, s, admin=True)
    merge, git, what, section = _setup_of(request)
    if not app_setup.take_state(request.session, state, _state_key(merge)):
        raise ServiceError(400, "bad_state", "This link does not belong to a GitHub App you started "
                                             "creating here. Start again from the admin page.")
    if getattr(git, "configured", True):
        raise ServiceError(409, "app_exists", f"Taskpod already has a {what}.")
    try:
        created = await app_setup.convert(request.app.state.settings.git_host, code,
                                          getattr(request.app.state, "github_http", None),
                                          api_host=request.app.state.settings.git_api_host)
    except app_setup.SetupError as exc:
        raise ServiceError(502, "app_setup_failed", str(exc)) from None
    async with _db(request) as s:
        async with s.begin():
            await git.save(s, app_id=created["app_id"], slug=created["slug"], html_url=created["html_url"],
                           owner=created["owner"], pem=created["pem"], user_id=user.id)
        audit(log, "merge_app_created" if merge else "github_app_created", user_id=str(user.id), app_id=created["app_id"], slug=created["slug"])
    request.app.state.repos.reset()
    return back(f"/admin?{'merge_app' if merge else 'app'}_created=1#{section}")


@router.post("/admin/github-app/forget")
@router.post("/admin/merge-app/forget")
async def admin_github_app_forget(request: Request):
    """Drops the App created on this page, so another one can be created."""
    form = await _form(request)
    async with _db(request) as s:
        user = await page_user(request, s, admin=True)
        merge, git, what, section = _setup_of(request)
        stored = getattr(git, "stored", None)
        if stored is None or stored.source != "database":
            raise ServiceError(409, "no_stored_app", f"There is no {what} created on this page to forget. One from the "
                                                     f"Helm values is changed there (git.{'mergeApp' if merge else 'githubApp'}).")
        if form.get("confirm") != "on":
            error = f"Tick the box to confirm that Taskpod should forget the {what}."
            return await _render_admin(request, s, user, status=422,
                                       **{"merge_app_error" if merge else "app_error": error})
    await git.forget()
    request.app.state.repos.reset()
    audit(log, "merge_app_forgotten" if merge else "github_app_forgotten", user_id=str(user.id),
          app_id=stored.app_id, slug=stored.slug)
    return back(f"/admin#{section}")


@router.get("/admin/repositories/{owner}/{name}/{ruleset}.json")
async def admin_ruleset(request: Request, owner: str, name: str, ruleset: str):
    """A ruleset to import on GitHub (Settings > Rules > Rulesets > New ruleset > Import a ruleset)."""
    async with _db(request) as s:
        await page_user(request, s, admin=True)
    repo_name = f"{owner}/{name}"
    settings = request.app.state.settings
    app = await request.app.state.repos.app_info()
    if not settings.repo_allowed(repo_name) or app is None:
        raise ServiceError(404, "not_found", "No such repository, or the GitHub App could not be read.")
    # Only a merge App that is installed there may take the App's place: merging would stop otherwise.
    git, merge_app = request.app.state.git, None
    try:
        if await git.merge_app_on(repo_name):
            merge_app = await request.app.state.repos.merge.app_info()
            if merge_app is None:
                raise GitHostError("the merge App could not be read")
    except GitHostError as exc:
        raise ServiceError(502, "git_host_error", f"Could not look up the merge App: {exc}. Try again.") from None
    found = repos_mod.rulesets(settings, repo_name, app.id, merge_app.id if merge_app else "").get(ruleset)
    if found is None:
        raise ServiceError(404, "not_found", "No such ruleset for this repository.")
    return JSONResponse(found, headers={
        "Content-Disposition": f'attachment; filename="{owner}-{name}-{ruleset}.json"'})


@router.post("/admin/preflight")
async def admin_run_preflight(request: Request):
    async with _db(request) as s:
        await page_user(request, s, admin=True)
    await request.app.state.run_preflight()
    return back("/admin")
