"""Sessions and CSRF (BUILD_SPEC section 14).

The session is a signed cookie (Starlette SessionMiddleware: HttpOnly, SameSite=Lax, Secure
unless TASKPOD_COOKIE_SECURE=false, 12 hours). It holds the user id, the login time and a
CSRF token. State-changing requests must echo that token in the `X-CSRF-Token` header or a
`csrf_token` form field.
"""

from __future__ import annotations

import hmac
import secrets
import time
import uuid

from starlette.requests import Request

SESSION_SECONDS = 12 * 60 * 60
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


def login(request: Request, user_id: uuid.UUID) -> None:
    request.session.clear()  # a new session id and CSRF token on every login
    request.session.update({"uid": str(user_id), "at": int(time.time()), "csrf": secrets.token_urlsafe(32)})


def logout(request: Request) -> None:
    request.session.clear()


def session_user_id(request: Request) -> uuid.UUID | None:
    uid, at = request.session.get("uid"), request.session.get("at")
    if not uid or not isinstance(at, int) or time.time() - at > SESSION_SECONDS:
        return None
    try:
        return uuid.UUID(uid)
    except ValueError:
        return None


async def csrf_ok(request: Request) -> bool:
    if request.method in SAFE_METHODS:
        return True
    expected = request.session.get("csrf")
    if not expected:
        return False
    sent = request.headers.get("x-csrf-token")
    if sent is None and request.headers.get("content-type", "").startswith(
            ("application/x-www-form-urlencoded", "multipart/form-data")):
        sent = (await request.form()).get("csrf_token")
    return isinstance(sent, str) and hmac.compare_digest(sent, expected)
