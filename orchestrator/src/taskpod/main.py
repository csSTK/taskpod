"""App factory: API, task page, health endpoints, and the reconcile loop in the same process."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from starlette.middleware.sessions import SessionMiddleware

from taskpod.api.routes import router as api_router
from taskpod.auth import local, sessions
from taskpod.config import Settings
from taskpod.k8s.runtime import RuntimeClassMissing, select_isolation
from taskpod.service import ServiceError
from taskpod.ui import routes as ui

log = logging.getLogger("taskpod.app")
ISOLATION_REFRESH_SECONDS = 600


def create_app(settings: Settings, sessionmaker, cluster, git, *, start_worker: bool | None = None) -> FastAPI:
    settings.require_web()
    run_worker = settings.run_worker if start_worker is None else start_worker
    state: dict = {"isolation": None, "preflight": None}

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        async with sessionmaker() as s, s.begin():
            if settings.auth_mode == "local" and await local.ensure_initial_admin(s, settings.local_admin_password):
                log.info("admin account created or its password set from the generated Secret")
            await _sync_token_flags(s)
        background = [asyncio.create_task(_refresh_isolation())]
        if run_worker and hasattr(cluster, "run_preflight"):
            background.append(asyncio.create_task(_startup_preflight()))
        if run_worker:
            from taskpod.worker import Worker
            background.append(asyncio.create_task(Worker(settings, sessionmaker, cluster, git).run_forever()))
        try:
            yield
        finally:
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
        await asyncio.sleep(10)
        try:
            state["preflight"] = await cluster.run_preflight()
            log.info("preflight finished", extra={"ok": state["preflight"]["ok"]})
        except Exception:
            log.exception("preflight failed to run")

    app = FastAPI(title="Taskpod", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.sessions = sessionmaker
    app.state.cluster = cluster
    app.state.git = git
    app.state.isolation_mode = lambda: state["isolation"]
    app.state.egress_warning = lambda: _egress_warning(state["preflight"])

    async def preflight_report():
        reader = getattr(cluster, "read_preflight_report", None)
        state["preflight"] = await reader() if reader else None
        return state["preflight"]

    async def run_preflight():
        state["preflight"] = await cluster.run_preflight()
        return state["preflight"]

    app.state.preflight_report = preflight_report
    app.state.run_preflight = run_preflight

    app.add_middleware(
        SessionMiddleware, secret_key=settings.session_secret, session_cookie="taskpod_session",
        max_age=sessions.SESSION_SECONDS, same_site="lax", https_only=settings.cookie_secure,
    )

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
        if request.url.path.startswith(("/api/", "/auth/")):
            return JSONResponse({**exc.details, "code": exc.code, "message": exc.message}, status_code=exc.status)
        if exc.status == 401:
            return RedirectResponse("/login", status_code=303)
        return ui.render(request, "error.html", None, status=exc.status, message=exc.message)

    @app.exception_handler(ui.Redirect)
    async def redirect(request: Request, exc: ui.Redirect):
        return RedirectResponse(exc.url, status_code=303)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        fields = sorted({".".join(str(p) for p in e.get("loc", ())[1:]) or "body" for e in exc.errors()})
        return JSONResponse({"code": "invalid_request", "message": f"Invalid fields: {', '.join(fields)}"},
                            status_code=422)

    @app.get("/metrics")
    async def prometheus_metrics():
        from fastapi import Response

        from taskpod import metrics
        body, content_type = await metrics.render(sessionmaker)
        return Response(body, media_type=content_type)

    @app.get("/healthz")
    async def healthz():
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


def _egress_warning(report: dict | None) -> str | None:
    if not report:
        return None
    for check in report.get("checks", []):
        if check.get("name") == "networkpolicy_enforced" and check.get("status") != "pass":
            return ("This cluster does not enforce NetworkPolicy. Sandboxes use the egress proxy, "
                    "but a pod could bypass it.")
    return None
