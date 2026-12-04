"""Security fixes in the web layer: body limits, forms after auth, argon2 off the event loop,
Last-Event-ID, OIDC email_verified and redirect URI, trusted proxies, logout revoking sessions."""

import asyncio
import threading
import uuid

import httpx
import pytest
from fastapi.responses import RedirectResponse

from conftest import CLAUDE_TOKEN
from taskpod import cli, main
from taskpod.auth import local, sessions
from taskpod.db.models import Task
from taskpod.service import ServiceError
import test_web
from test_web import TASK, csrf, login, oidc_app

web = test_web.web  # the shared app fixture

BIG = main.MAX_BODY + 1


# Finding 1: request bodies and forms

async def test_oversized_content_length_is_rejected_before_parsing(web):
    client, *_ = web
    c = await client()
    r = await c.post("/api/tasks", content=b"x" * BIG, headers={"Content-Type": "application/json"})
    assert r.status_code == 413
    r = await c.post("/login", content=b"x" * BIG, headers={"Content-Type": "multipart/form-data; boundary=b"})
    assert r.status_code == 413


async def test_chunked_body_over_the_limit_is_rejected(web):
    client, *_ = web
    c = await client("ann")

    async def chunks():  # no Content-Length: the limit is counted while reading
        for _ in range(BIG // 65536 + 2):
            yield b" " * 65536

    r = await c.post("/api/tasks", content=chunks(), headers={**csrf(c), "Content-Type": "application/json"})
    assert r.status_code == 413

    async def upload():  # a file part: Starlette bounds only text fields by size
        yield b'--b\r\nContent-Disposition: form-data; name="screenshots"; filename="a.png"\r\n\r\n'
        async for chunk in chunks():
            yield chunk

    r = await c.post("/scope", content=upload(), headers={"Content-Type": "multipart/form-data; boundary=b"})
    assert r.status_code == 413


async def test_body_limit_fits_the_largest_real_request(web):
    client, *_ = web
    c = await client("ann", token=True)
    shot = {"name": "a.png", "data": "A" * ((main.attachments.MAX_BYTES + 2) // 3 * 4)}
    body = {"repo": "acme/shop", "message": "m" * 10_000, "screenshots": [shot] * main.attachments.MAX_PER_MESSAGE}
    r = await c.post("/api/scope", json=body, headers=csrf(c))
    assert r.status_code != 413  # the fake image is refused later, as invalid


async def test_anonymous_forms_are_not_parsed(web, monkeypatch):
    client, *_ = web
    c = await client()
    parsed = []
    real = sessions.read_form

    async def spy(request, **kw):
        parsed.append(request.url.path)
        return await real(request, **kw)

    monkeypatch.setattr(sessions, "read_form", spy)
    files = {"screenshots": ("a.png", b"x" * 1000, "image/png")}
    for path in ("/tasks", "/scope", f"/scope/{uuid.uuid4()}/messages", f"/tasks/{uuid.uuid4()}/revise",
                 "/token", "/releases", "/admin/users", "/logout"):
        r = await c.post(path, data={"csrf_token": "x"}, files=files)
        assert r.status_code == 303 and r.headers["location"] == "/login", path
    assert parsed == []


async def test_login_form_takes_no_files(web):
    client, *_ = web
    c = await client()
    await c.get("/login")
    r = await c.post("/login", data={"username": "a", "password": "b"}, files={"f": ("f", b"x", "text/plain")})
    assert r.status_code == 400


async def test_form_limits_apply_to_logged_in_users(web):
    client, *_ = web
    c = await client("ann", token=True)
    files = [("screenshots", (f"{i}.png", b"x", "image/png")) for i in range(sessions.FORM_MAX_FILES + 1)]
    r = await c.post("/scope", data={"csrf_token": c.csrf, "repo": "acme/shop", "message": "hi"}, files=files)
    assert r.status_code == 400
    r = await c.post("/tasks", data={**TASK, "csrf_token": c.csrf})
    assert r.status_code == 303  # an ordinary form still works


# Finding 2: argon2 runs in a thread, a few at a time

async def test_argon2_runs_off_the_event_loop():
    loop_thread = threading.get_ident()
    seen = []
    await local._off_loop(lambda: seen.append(threading.get_ident()))
    assert seen and seen[0] != loop_thread
    h = await local.hash_password_async("x" * 12)
    assert await local._verify(h, "x" * 12) and not await local._verify(h, "y" * 12)
    assert not await local._verify("not-a-hash", "x")


async def test_argon2_concurrency_and_queue_are_bounded(monkeypatch):
    monkeypatch.setattr(local, "HASH_QUEUE", 1)
    release = threading.Event()
    running = []

    def slow():
        running.append(1)
        release.wait(5)

    first = [asyncio.create_task(local._off_loop(slow)) for _ in range(local.HASH_THREADS)]
    waiting = asyncio.create_task(local._off_loop(lambda: None))
    for _ in range(100):
        if len(running) == local.HASH_THREADS:
            break
        await asyncio.sleep(0.01)
    assert len(running) == local.HASH_THREADS  # the waiting one is queued
    with pytest.raises(ServiceError) as exc:
        await local._off_loop(lambda: None)
    assert exc.value.status == 503
    release.set()
    await asyncio.gather(*first, waiting)
    assert local._slots[asyncio.get_running_loop()][1] == 0


# Finding 3: Last-Event-ID

async def test_odd_last_event_ids_do_not_break_the_stream(web):
    client, app, _ = web
    c = await client("ann", token=True)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    async with app.state.sessions() as s, s.begin():
        (await s.get(Task, uuid.UUID(task["id"]))).status = "failed"
    # Headers arrive latin-1 decoded: b"\xb2" is "²", which isdigit() but int() refuses.
    for header in ("²".encode("latin-1"), "1²".encode("latin-1"), b"9" * 40, b"-1"):
        async with c.stream("GET", f"/api/tasks/{task['id']}/events", headers={"Last-Event-ID": header}) as r:
            assert r.status_code == 200, header
    async with c.stream("GET", f"/api/tasks/{task['id']}/events?after={10**30}") as r:
        assert r.status_code in (200, 422)


# Finding 4: email_verified must be present with an email domain allowlist

@pytest.mark.parametrize("verified,status", [(None, 403), ("false", 403), (1, 403), (True, 303), ("true", 303)])
async def test_oidc_domain_allowlist_needs_a_verified_email(sessions, cluster, git, verified, status):
    claims = {"sub": "u1", "email": "bob@example.com"}
    if verified is not None:
        claims["email_verified"] = verified
    app = await oidc_app(sessions, cluster, git, claims, allowed_email_domains=("example.com",))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
        assert (await c.get("/auth/callback")).status_code == status


# Finding 5: trusted proxies and the OIDC redirect URI

def test_forwarded_headers_are_trusted_only_from_configured_peers():
    assert cli.forwarded_allow_ips({}) == "127.0.0.1"
    assert cli.forwarded_allow_ips({"TASKPOD_FORWARDED_ALLOW_IPS": " "}) == "127.0.0.1"
    assert cli.forwarded_allow_ips({"TASKPOD_FORWARDED_ALLOW_IPS": "10.42.0.0/16"}) == "10.42.0.0/16"


class RecordingIdP:
    def __init__(self):
        self.redirects = []

    async def authorize_redirect(self, request, redirect_uri):
        self.redirects.append(redirect_uri)
        return RedirectResponse("https://idp.example.com/authorize", status_code=302)


async def test_oidc_redirect_uri_comes_only_from_public_url(sessions, cluster, git):
    app = await oidc_app(sessions, cluster, git, {})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
        r = await c.get("/auth/login", headers={"Host": "evil.example", "X-Forwarded-Host": "evil.example"})
        assert r.status_code == 503 and r.json()["code"] == "oidc_not_configured"

    app = await oidc_app(sessions, cluster, git, {}, public_url="https://taskpod.example.com")
    idp = app.state.oauth = RecordingIdP()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
        r = await c.get("/auth/login", headers={"Host": "evil.example"})
        assert r.status_code == 302
    assert idp.redirects == ["https://taskpod.example.com/auth/callback"]


# Finding 6: logout revokes every session of the user

async def test_logout_revokes_copied_and_other_sessions(web):
    client, *_ = web
    c = await client("ann", token=True)
    other = await client()
    await login(other, "ann")
    stolen = dict(c.cookies)
    assert (await other.get("/api/me")).status_code == 200

    assert (await c.post("/auth/logout", headers=csrf(c))).status_code == 200
    assert (await other.get("/api/me")).status_code == 401
    assert (await other.get("/")).headers["location"] == "/login"
    replay = await client()
    replay.cookies.update(stolen)
    assert (await replay.get("/api/me")).status_code == 401

    await login(c, "ann")  # a new login works again
    assert (await c.get("/api/me")).status_code == 200


async def test_page_logout_revokes_sessions(web):
    client, *_ = web
    c = await client("ann", token=True)
    other = await client()
    await login(other, "ann")
    stolen = dict(c.cookies)
    r = await c.post("/logout", data={"csrf_token": c.csrf})
    assert r.status_code == 303
    assert (await other.get("/api/me")).status_code == 401
    replay = await client()
    replay.cookies.update(stolen)
    assert (await replay.get("/api/me")).status_code == 401
    assert (await replay.post("/auth/logout", headers={"X-CSRF-Token": c.csrf})).status_code == 200
    await login(c, "ann")
    assert (await c.get("/api/me")).status_code == 200


async def test_put_token_still_works(web):
    client, *_ = web
    c = await client("bob")
    r = await c.put("/api/me/token", json={"token": CLAUDE_TOKEN}, headers=csrf(c))
    assert r.status_code == 200
