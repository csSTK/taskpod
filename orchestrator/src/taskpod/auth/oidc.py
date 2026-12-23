"""OIDC login (BUILD_SPEC section 14): authorization code flow with PKCE.

The user record is created on the first login from `sub`, `email` and `name`. The first user to
log in becomes an admin when there is no admin yet, or when only local accounts exist (they cannot
log in here): an install that switched from local accounts needs a new admin.
"""

from __future__ import annotations

import logging
import uuid

import httpx
from authlib.common.errors import AuthlibBaseError
from authlib.integrations.starlette_client import OAuth
from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from joserfc.errors import JoseError
from sqlalchemy import select

from taskpod.auth import sessions
from taskpod.db.models import User
from taskpod.logs import audit
from taskpod.service import ServiceError

log = logging.getLogger("taskpod.auth")
router = APIRouter()


def configure(app) -> None:
    settings = app.state.settings
    oauth = OAuth()
    oauth.register(
        "taskpod",
        server_metadata_url=f"{settings.oidc_issuer}/.well-known/openid-configuration",
        client_id=settings.oidc_client_id,
        client_secret=settings.oidc_client_secret,
        client_kwargs={"scope": "openid email profile", "code_challenge_method": "S256"},
    )
    app.state.oauth = oauth.create_client("taskpod")
    if not settings.public_url:
        log.error("OIDC login is disabled: set TASKPOD_PUBLIC_URL (the chart sets it from ingress.host)")


def _unreachable(exc: Exception) -> ServiceError:
    log.warning("identity provider not reachable", extra={"error": f"{type(exc).__name__}: {exc}"[:300]})
    return ServiceError(502, "oidc_unreachable", "The identity provider did not answer. Try again in a moment.")


def _callback_url(request: Request) -> str:
    """Always from TASKPOD_PUBLIC_URL, never from the request: the Host and X-Forwarded-* headers
    are the client's to choose."""
    public = request.app.state.settings.public_url
    if not public:
        raise ServiceError(503, "oidc_not_configured",
                           "OIDC login needs TASKPOD_PUBLIC_URL. Ask your Taskpod admin to set it.")
    return f"{public}/auth/callback"


@router.get("/auth/login")
async def oidc_login(request: Request):
    if request.app.state.settings.auth_mode != "oidc":
        return RedirectResponse("/login", status_code=303)
    callback = _callback_url(request)
    try:
        return await request.app.state.oauth.authorize_redirect(request, callback)
    except httpx.HTTPError as exc:
        raise _unreachable(exc) from None


@router.get("/auth/callback", name="oidc_callback")
async def oidc_callback(request: Request):
    settings = request.app.state.settings
    if settings.auth_mode != "oidc":
        return RedirectResponse("/login", status_code=303)
    try:
        token = await request.app.state.oauth.authorize_access_token(request)
    except httpx.HTTPError as exc:
        raise _unreachable(exc) from None
    except (AuthlibBaseError, JoseError, ValueError) as exc:  # refused, or an ID token that is not valid
        log.warning("oidc login failed", extra={"error": getattr(exc, "error", None) or type(exc).__name__})
        raise ServiceError(401, "oidc_failed", "Login failed. Try again.") from None
    claims = token.get("userinfo") or {}
    subject, email = str(claims.get("sub") or ""), str(claims.get("email") or "").lower()
    if not subject:
        raise ServiceError(401, "oidc_failed", "The identity provider sent no user id.")
    if settings.allowed_email_domains:
        domain = email.rsplit("@", 1)[-1] if "@" in email else ""
        # A missing email_verified counts as unverified: the domain proves nothing without it.
        # Some providers (e.g. Amazon Cognito) send the string "true".
        verified = claims.get("email_verified")
        if domain not in settings.allowed_email_domains or not (verified is True or verified == "true"):
            audit(log, "login_rejected", subject=subject, reason="email_domain")
            raise ServiceError(403, "email_domain", "Your account is not allowed to use this Taskpod.")

    async with request.app.state.sessions() as s, s.begin():
        user = (await s.execute(select(User).where(User.subject == subject))).scalar_one_or_none()
        if user is None:
            admin = (await s.execute(select(User.id).where(User.is_admin.is_(True)).limit(1))).first()
            oidc_user = (await s.execute(select(User.id).where(User.password_hash.is_(None)).limit(1))).first()
            first_admin = admin is None or oidc_user is None
            user = User(id=uuid.uuid4(), subject=subject, email=email,
                        display_name=str(claims.get("name") or email or subject), is_admin=first_admin)
            s.add(user)
            await s.flush()
            audit(log, "user_created", user_id=str(user.id), subject=subject, is_admin=first_admin, via="oidc")
        elif user.password_hash:
            # A local account with the same subject (e.g. `admin` from local mode). An identity
            # provider must never be able to take it over.
            audit(log, "login_rejected", subject=subject, reason="local_account")
            raise ServiceError(403, "local_account", "This account can only log in with a password.")
        elif user.disabled_at is not None:
            audit(log, "login_rejected", subject=subject, reason="disabled")
            raise ServiceError(403, "account_disabled", "Your account is disabled. Ask a Taskpod admin.")
        else:
            user.email = email or user.email
            user.display_name = str(claims.get("name") or user.display_name)
        target = sessions.login(request, user)
    return RedirectResponse(target, status_code=303)
