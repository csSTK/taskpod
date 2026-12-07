"""Sessions and CSRF (BUILD_SPEC section 14).

The session is a signed cookie (Starlette SessionMiddleware: HttpOnly, SameSite=Lax, Secure
unless TASKPOD_COOKIE_SECURE=false, 12 hours). It holds the user id, the login time, the
user's session epoch and a CSRF token. State-changing requests must echo that token in the
`X-CSRF-Token` header or a `csrf_token` form field.

The cookie lives in the browser, so logging out alone could not revoke a copied cookie. Logout
therefore bumps `User.session_epoch`, and a session counts only while its epoch matches: logging
out ends all of that user's sessions.

Scripts and the CLI use personal API tokens instead (`Authorization: Bearer tp_...`, table
`api_tokens`, only their SHA-256 stored). A request with such a header is authenticated by the
token alone, never by a cookie it may also carry, and needs no CSRF token: a browser never adds
that header by itself.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
import uuid

from datetime import datetime, timezone

from sqlalchemy import select, update
from starlette.datastructures import FormData
from starlette.requests import Request

from taskpod import attachments
from taskpod.auth import mfa
from taskpod.db.models import ApiToken, User

TOKEN_PREFIX = "tp_"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def bearer(request: Request) -> str | None:
    """The API token of an `Authorization: Bearer` header; "" for any other Authorization."""
    header = request.headers.get("authorization")
    if header is None:
        return None
    scheme, _, value = header.partition(" ")
    value = value.strip()
    return value if scheme.lower() == "bearer" and value.startswith(TOKEN_PREFIX) else ""


def token_auth(request: Request) -> bool:
    return bool(getattr(request.state, "token_auth", False))

SESSION_SECONDS = 12 * 60 * 60
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
# Form limits. File parts are counted against the request body limit in main.py; these bound
# the number of parts and the size of each text field. A few files more than a message may hold,
# so the page can still say what is wrong.
FORM_MAX_FILES = 2 * attachments.MAX_PER_MESSAGE
FORM_MAX_FIELDS = 200
FORM_MAX_PART = 1024 * 1024


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


async def read_form(request: Request, *, max_files: int = FORM_MAX_FILES) -> FormData:
    """The request's form, parsed with limits. Starlette keeps the first parse, so every read of
    a form goes through here; the first caller's limits apply."""
    return await request.form(max_files=max_files, max_fields=FORM_MAX_FIELDS, max_part_size=FORM_MAX_PART)


def login(request: Request, user: User) -> None:
    request.session.clear()  # a new session id and CSRF token on every login
    request.session.update({"uid": str(user.id), "at": int(time.time()), "ep": user.session_epoch or 0,
                            "csrf": secrets.token_urlsafe(32)})


def start_mfa(request: Request, user: User) -> None:
    """The password was right, a second factor is still due (auth/mfa.py). The session holds no
    `uid` until then, so it counts as logged out everywhere else."""
    request.session.clear()
    request.session.update({"mfa_uid": str(user.id), "mfa_at": int(time.time()), "ep": user.session_epoch or 0,
                            "csrf": secrets.token_urlsafe(32)})


async def mfa_pending_user(request: Request, s) -> User | None:
    """The user whose password was right and who still owes a code, or None (none, or too late)."""
    uid, at = request.session.get("mfa_uid"), request.session.get("mfa_at")
    if not uid or not isinstance(at, int) or time.time() - at > mfa.PENDING_SECONDS:
        return None
    try:
        user = await s.get(User, uuid.UUID(uid))
    except ValueError:
        return None
    if user is None or not mfa.enabled(user) or request.session.get("ep", 0) != (user.session_epoch or 0):
        return None
    return user


async def logout(request: Request, s) -> None:
    """End this session and every other session of its user (bumps the session epoch)."""
    user = await current_user(request, s)
    if user is not None:
        await s.execute(update(User).where(User.id == user.id)
                        .values(session_epoch=User.session_epoch + 1))
    request.session.clear()


def session_user_id(request: Request) -> uuid.UUID | None:
    uid, at = request.session.get("uid"), request.session.get("at")
    if not uid or not isinstance(at, int) or time.time() - at > SESSION_SECONDS:
        return None
    try:
        return uuid.UUID(uid)
    except ValueError:
        return None


async def current_user(request: Request, s) -> User | None:
    """The logged-in user, or None: no session, expired, unknown user or logged out since. With an
    Authorization header: the owner of that unexpired API token, or None."""
    token = bearer(request)
    if token is not None:
        if not token:
            return None
        row = (await s.execute(select(ApiToken).where(ApiToken.token_hash == hash_token(token)))).scalar_one_or_none()
        if row is None or row.expires_at <= datetime.now(timezone.utc):
            return None
        request.state.token_auth = True
        return await s.get(User, row.user_id)
    uid = session_user_id(request)
    user = await s.get(User, uid) if uid else None
    if user is None or request.session.get("ep", 0) != (user.session_epoch or 0):
        return None
    return user


async def csrf_ok(request: Request) -> bool:
    if request.method in SAFE_METHODS or token_auth(request):
        return True
    expected = request.session.get("csrf")
    if not expected:
        return False
    sent = request.headers.get("x-csrf-token")
    if sent is None and request.headers.get("content-type", "").startswith(
            ("application/x-www-form-urlencoded", "multipart/form-data")):
        sent = (await read_form(request)).get("csrf_token")
    return isinstance(sent, str) and hmac.compare_digest(sent, expected)
