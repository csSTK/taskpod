"""App factory: API, task page, health endpoints, and the reconcile loop in the same process."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from starlette.exceptions import HTTPException

from taskpod import attachments, preflight
from taskpod.api.routes import router as api_router
from taskpod.auth import local, sessions
from taskpod.config import Settings
from taskpod.k8s.runtime import RuntimeClassMissing, select_isolation
from taskpod.repos import RepoCatalog
from taskpod.service import ServiceError
from taskpod.ui import routes as ui

log = logging.getLogger("taskpod.app")
ISOLATION_REFRESH_SECONDS = 600
# The startup preflight, and again when its probe pod did not report (e.g. a slow first image pull).
PREFLIGHT_DELAYS = (10, 300, 900)
# Shutdown has to fit in the pod's termination grace period (30 seconds): first open responses get
# DRAIN_SECONDS (cli.cmd_serve), then the worker this long to finish its step.
DRAIN_SECONDS = 5
WORKER_STOP_SECONDS = 20
NO_APP_WARNING = ("Taskpod has no GitHub App yet, so tasks cannot run. An admin can create it on the "
                  "admin page.")
# The largest request a client may send. The largest real one is a chat message with
# MAX_PER_MESSAGE screenshots, base64 in JSON (~2.4 MB), next to a 10,000-character message;
# 100,000-character prompts take at most ~600 KB even fully escaped.
MAX_BODY = attachments.MAX_PER_MESSAGE * ((attachments.MAX_BYTES + 2) // 3 * 4) + 1024 * 1024


class BodyTooLarge(HTTPException):
    def __init__(self):
        super().__init__(413, "Request body too large.")


class BodyLimit:
    """Rejects request bodies over `limit` bytes with 413, before anything parses them: by the
    Content-Length header up front, and by counting for chunked bodies or a lying header."""

    def __init__(self, app, limit: int):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        for name, value in scope["headers"]:
            if name == b"content-length":
                if not value.isdigit():
                    return await _plain(send, 400, b"Invalid Content-Length.")
                if int(value) > self.limit:
                    return await _plain(send, 413, b"Request body too large.")
        received, started = 0, False

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.limit:
                    raise BodyTooLarge()  # an HTTPException: FastAPI and Starlette answer 413
            return message

        async def tracked_send(message):
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except BodyTooLarge:
            if started:
                raise
            await _plain(send, 413, b"Request body too large.")


async def _plain(send, status: int, body: bytes) -> None:
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"text/plain; charset=utf-8"),
                            (b"content-length", str(len(body)).encode()), (b"connection", b"close")]})
    await send({"type": "http.response.body", "body": body})


def create_app(settings: Settings, sessionmaker, cluster, git, *, start_worker: bool | None = None) -> FastAPI:
    settings.require_web()
    run_worker = settings.run_worker if start_worker is None else start_worker
    state: dict = {"isolation": None, "preflight": None, "worker": None}

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        async with sessionmaker() as s, s.begin():
            if settings.auth_mode == "local" and await local.ensure_initial_admin(s, settings.local_admin_password):
                log.info("admin account created or its password set from the generated Secret")
            await _sync_token_flags(s)
        background = [asyncio.create_task(_refresh_isolation())]
        worker = worker_task = None
        if run_worker and hasattr(cluster, "run_preflight"):
            background.append(asyncio.create_task(_startup_preflight()))
        if run_worker:
            from taskpod.worker import Worker
            worker = state["worker"] = Worker(settings, sessionmaker, cluster, git)
            worker_task = asyncio.create_task(worker.run_forever())
            background.append(worker_task)
        try:
            yield
        finally:
            if worker_task is not None:
                # Let the step under way finish: stopped between a merge on GitHub and the commit
                # that records it, it would be done twice or lost.
                worker.stopping.set()
                await asyncio.wait([worker_task], timeout=WORKER_STOP_SECONDS)
            for t in background:
                t.cancel()

    async def _sync_token_flags(s):
        """`has_token` must match the vault: after a reinstall the token Secrets are gone."""
        lister = getattr(cluster, "user_secret_names", None)
        if lister is None:
            return
        try:
            present = await lister()
        except Exception:
            log.exception("listing token Secrets failed")
            return
        from sqlalchemy import select

        from taskpod import vault
        from taskpod.db.models import User
        for user in (await s.execute(select(User).where(User.has_token.is_(True)))).scalars():
            if vault.user_secret_name(user.id) not in present:
                user.has_token, user.token_saved_at, user.token_expires_at = False, None, None
                log.warning("token Secret missing; marked as not saved", extra={"user_id": str(user.id)})
        from taskpod import accounts
        from taskpod.db.models import ClaudeAccount
        for account in (await s.execute(select(ClaudeAccount))).scalars():
            if accounts.secret_name(account.user_id, account.slot) not in present:
                await s.delete(account)
                log.warning("Claude account Secret missing; account removed",
                            extra={"user_id": str(account.user_id), "slot": account.slot})

    async def _refresh_isolation():
        # BUILD_SPEC 12: at startup and every 10 minutes.
        while True:
            try:
                state["isolation"] = select_isolation(settings.runtime_class, await cluster.runtime_classes()).mode
            except RuntimeClassMissing:
                state["isolation"] = "missing"
            except Exception:
                log.exception("listing RuntimeClasses failed")
            await asyncio.sleep(ISOLATION_REFRESH_SECONDS)

    async def _startup_preflight():
        # The full preflight (sandbox access, NetworkPolicy, egress proxy) needs the installed
        # chart, so it runs once the orchestrator is up, and again on demand from the admin page.
        for delay in PREFLIGHT_DELAYS:
            await asyncio.sleep(delay)
            try:
                state["preflight"] = await cluster.run_preflight(git=git, settings=settings)
                log.info("preflight finished", extra={"ok": state["preflight"]["ok"]})
            except Exception:
                log.exception("preflight failed to run")
                continue
            if preflight.networkpolicy_status(state["preflight"]) != preflight.UNKNOWN:
                return

    app = FastAPI(title="Taskpod", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.sessions = sessionmaker
    app.state.cluster = cluster
    app.state.git = git
    app.state.repos = RepoCatalog(settings, git)
    app.state.stopping = lambda: False  # True once the server shuts down (cli.cmd_serve): open logs end
    app.state.notify_transport = None  # httpx transport for webhook tests; tests replace it
    app.state.isolation_mode = lambda: state["isolation"]
    app.state.egress_warning = lambda: " ".join(w for w in (
        None if getattr(git, "configured", True) else NO_APP_WARNING,
        _egress_warning(state["preflight"]), preflight.branch_rules_warning(state["preflight"])) if w) or None

    async def preflight_report():
        reader = getattr(cluster, "read_preflight_report", None)
        state["preflight"] = await reader() if reader else None
        return state["preflight"]

    async def run_preflight():
        state["preflight"] = await cluster.run_preflight(git=git, settings=settings)
        return state["preflight"]

    app.state.preflight_report = preflight_report
    app.state.run_preflight = run_preflight

    app.add_middleware(
        sessions.SessionMiddleware, secret_key=settings.session_secret, session_cookie="taskpod_session",
        max_age=sessions.SESSION_SECONDS, same_site="lax", https_only=settings.cookie_secure,
    )
    app.add_middleware(BodyLimit, limit=MAX_BODY)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
        return response

    @app.exception_handler(ServiceError)
    async def service_error(request: Request, exc: ServiceError):
        if request.url.path in ("/auth/login", "/auth/callback"):  # OIDC: these are opened in the browser
            return ui.render(request, "login.html", None, status=exc.status, oidc=True, error=exc.message)
        if request.url.path.startswith(("/api/", "/auth/")):
            return JSONResponse({**exc.details, "code": exc.code, "message": exc.message}, status_code=exc.status)
        if exc.status == 401:
            return _redirect(request, "/login")
        page = re.match(r"/(?:tasks|scope)/[0-9a-f-]{36}(?=/)", request.url.path)
        return ui.render(request, "error.html", None, status=exc.status, message=exc.message,
                         back_to=page.group() if page and exc.status != 404 else None)

    @app.exception_handler(ui.Redirect)
    async def redirect(request: Request, exc: ui.Redirect):
        return _redirect(request, exc.url)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        fields = sorted({".".join(str(p) for p in e.get("loc", ())[1:]) or "body" for e in exc.errors()})
        return JSONResponse({"code": "invalid_request", "message": f"Invalid fields: {', '.join(fields)}"},
                            status_code=422)

    public_host = urlsplit(settings.public_url).hostname

    def from_outside(request: Request) -> bool:
        """Whether the request came through the Ingress (or another proxy): it names the public
        host, or a proxy added the client's address."""
        host = re.sub(r":\d*$", "", request.headers.get("host", "")).rstrip(".").lower()
        return "x-forwarded-for" in request.headers or (bool(public_host) and host == public_host)

    @app.get("/metrics")
    async def prometheus_metrics(request: Request):
        # In the cluster (the Service) without login, for Prometheus; from outside only for users.
        from taskpod import metrics
        if from_outside(request):
            async with sessionmaker() as s:
                if await sessions.current_user(request, s) is None:
                    return JSONResponse({"code": "not_logged_in", "message": "Log in, or send an API token."},
                                        status_code=401)
        body, content_type = await metrics.render(sessionmaker)
        return Response(body, media_type=content_type)

    @app.get("/healthz")
    async def healthz():
        # Only a stuck reconcile loop: a restart helps there, but not when Postgres or GitHub is down.
        if state["worker"] is not None and state["worker"].stalled:
            log.error("the reconcile loop is stuck")
            return JSONResponse({"ok": False, "message": "the reconcile loop is stuck"}, status_code=503)
        return {"ok": True}

    @app.get("/readyz")
    async def readyz():
        try:
            async with sessionmaker() as s:
                await s.execute(text("SELECT 1"))
        except Exception:
            return JSONResponse({"ok": False}, status_code=503)
        return {"ok": True}

    if settings.auth_mode == "oidc":
        from taskpod.auth import oidc
        oidc.configure(app)
        app.include_router(oidc.router)
    app.include_router(api_router)
    app.include_router(ui.router)
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "ui" / "static")), name="static")
    return app


def _redirect(request: Request, url: str) -> Response:
    """To another page. A page that refreshes a part of itself (htmx) has to go there as a whole:
    htmx would follow a 303 and put the other page, or nothing, in that part's place."""
    if request.headers.get("hx-request") == "true":
        return Response(status_code=204, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


def _egress_warning(report: dict | None) -> str | None:
    status = preflight.networkpolicy_status(report)
    if status == preflight.UNKNOWN:
        return ("The preflight could not check whether this cluster enforces NetworkPolicy: its probe pod did not "
                "report. An admin can see why and run it again on the admin page.")
    if status not in (None, preflight.PASS):
        return ("This cluster does not enforce NetworkPolicy. Sandboxes use the egress proxy, "
                "but a pod could bypass it.")
    return None
