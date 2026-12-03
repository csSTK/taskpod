"""Sessions and CSRF (BUILD_SPEC section 14).

The session is a signed cookie (Starlette SessionMiddleware: HttpOnly, SameSite=Lax, Secure
unless TASKPOD_COOKIE_SECURE=false, 12 hours). It holds the user id, the login time, the
user's session epoch and a CSRF token. State-changing requests must echo that token in the
`X-CSRF-Token` header or a `csrf_token` form field.

The cookie lives in the browser, so logging out alone could not revoke a copied cookie. Logout
therefore bumps `User.session_epoch`, and a session counts only while its epoch matches: logging
out ends all of that user's sessions.
"""

from __future__ import annotations

import hmac
import secrets
import time
import uuid

from sqlalchemy import update
from starlette.datastructures import FormData
from starlette.requests import Request

from taskpod import attachments
from taskpod.db.models import User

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
    """The logged-in user, or None: no session, expired, unknown user or logged out since."""
    uid = session_user_id(request)
    user = await s.get(User, uid) if uid else None
    if user is None or request.session.get("ep", 0) != (user.session_epoch or 0):
        return None
    return user


async def csrf_ok(request: Request) -> bool:
    if request.method in SAFE_METHODS:
        return True
    expected = request.session.get("csrf")
    if not expected:
        return False
    sent = request.headers.get("x-csrf-token")
    if sent is None and request.headers.get("content-type", "").startswith(
            ("application/x-www-form-urlencoded", "multipart/form-data")):
        sent = (await read_form(request)).get("csrf_token")
    return isinstance(sent, str) and hmac.compare_digest(sent, expected)
