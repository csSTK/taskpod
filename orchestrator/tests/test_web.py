"""M2: auth, usage notice, token vault, API and pages, against Postgres and the fake cluster.

M2 acceptance tests 1 to 5 and 7 are covered here; test 6 (pod gone within 30 s after cancel)
and the live log against a real pod run on kind in tests/e2e/test_m2.py.
"""

import json
import time
import uuid
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from conftest import CLAUDE_TOKEN, MASTER_KEY, make_settings
from taskpod import vault
from taskpod.auth import local, sessions
from taskpod.db import repo
from taskpod.db.models import Task, User
from taskpod.main import create_app
from taskpod.worker import Worker

PASSWORD = "correct horse battery"
SECRET = "s" * 48


def app_for(sessions_, cluster, git, **overrides):
    settings = make_settings(session_secret=SECRET, **overrides)
    return create_app(settings, sessions_, cluster, git, start_worker=False), settings


async def make_user(sessions_, name, *, admin=False) -> User:
    async with sessions_() as s, s.begin():
        return await local.create_account(s, username=name, password=PASSWORD, is_admin=admin)


@pytest.fixture
async def web(sessions, cluster, git):
    app, settings = app_for(sessions, cluster, git)
    clients = []

    async def client(name=None, *, admin=False, notice=True, token=False):
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver")
        clients.append(c)
        if name:
            await make_user(sessions, name, admin=admin)
            await login(c, name)
            if notice:
                await c.post("/api/me/accept-notice", headers=csrf(c))
            if token:
                r = await c.put("/api/me/token", json={"token": CLAUDE_TOKEN}, headers=csrf(c))
                assert r.status_code == 200, r.text
        return c

    yield client, app, settings
    for c in clients:
        await c.aclose()


async def login(c, name, password=PASSWORD):
    r = await c.post("/auth/local/login", json={"username": name, "password": password})
    assert r.status_code == 200, r.text
    c.csrf = r.json()["csrf_token"]
    return r


def csrf(c):
    return {"X-CSRF-Token": c.csrf}


TASK = {"repo": "acme/shop", "title": "Fix date format", "prompt": "Use ISO dates in the invoice PDF.",
        "ticket_key": "SHOP-142", "base_branch": "main"}


# Login and sessions

async def test_login_and_wrong_password(web):
    client, app, _ = web
    c = await client()
    await make_user(app.state.sessions, "ann")
    r = await c.post("/auth/local/login", json={"username": "ann", "password": "wrong password!"})
    assert r.status_code == 401 and r.json()["code"] == "bad_credentials"
    assert (await c.get("/api/me")).status_code == 401
    await login(c, "ann")
    me = (await c.get("/api/me")).json()
    assert me["subject"] == "ann" and me["has_token"] is False


async def test_session_cookie_flags(web):
    client, app, _ = web
    c = await client()
    await make_user(app.state.sessions, "ann")
    r = await c.post("/auth/local/login", json={"username": "ann", "password": PASSWORD})
    header = r.headers["set-cookie"].lower()
    assert "httponly" in header and "secure" in header and "samesite=lax" in header
    assert f"max-age={12 * 3600}" in header


async def test_session_expires_after_12_hours(web, monkeypatch):
    client, *_ = web
    c = await client("ann")
    real = time.time
    monkeypatch.setattr(sessions.time, "time", lambda: real() + 12 * 3600 + 5)
    assert (await c.get("/api/me")).status_code == 401


async def test_state_changing_requests_need_csrf(web):
    client, *_ = web
    c = await client("ann")
    r = await c.put("/api/me/token", json={"token": CLAUDE_TOKEN})
    assert r.status_code == 403 and r.json()["code"] == "csrf"
    r = await c.post("/api/tasks", json=TASK, headers={"X-CSRF-Token": "forged"})
    assert r.status_code == 403 and r.json()["code"] == "csrf"


# M2 test 1: the usage notice comes first

async def test_notice_must_be_accepted_first(web):
    client, *_ = web
    c = await client("ann", notice=False)
    for path in ("/", "/token", "/tasks/" + str(uuid.uuid4())):
        r = await c.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/notice", path
    assert (await c.get("/api/tasks")).json()["code"] == "notice_not_accepted"
    r = await c.post("/api/tasks", json=TASK, headers=csrf(c))
    assert r.status_code == 403 and r.json()["code"] == "notice_not_accepted"
    r = await c.put("/api/me/token", json={"token": CLAUDE_TOKEN}, headers=csrf(c))
    assert r.status_code == 403

    page = await c.get("/notice")
    assert "Sharing one token between people is not allowed." in page.text
    assert (await c.get("/api/me")).json()["accepted_notice"] is False
    r = await c.post("/api/me/accept-notice", headers=csrf(c))
    assert r.json()["accepted_notice"] is True
    assert (await c.get("/")).status_code == 200
    assert (await c.get("/notice")).status_code == 303  # only once


async def test_notice_page_form_flow(web):
    client, app, _ = web
    c = await client()
    await make_user(app.state.sessions, "bob")
    page = await c.get("/login")
    token = page.text.split('name="csrf_token" value="')[1].split('"')[0]
    r = await c.post("/login", data={"username": "bob", "password": PASSWORD, "csrf_token": token})
    assert r.status_code == 303 and r.headers["location"] == "/"
    notice = await c.get("/notice")
    token = notice.text.split('name="csrf_token" value="')[1].split('"')[0]
    assert (await c.post("/notice", data={"csrf_token": token})).status_code == 303
    async with app.state.sessions() as s:
        user = (await s.execute(select(User).where(User.subject == "bob"))).scalar_one()
        assert user.accepted_notice_at is not None


# M2 test 2: no token

async def test_task_without_token_is_409_and_explained(web):
    client, *_ = web
    c = await client("ann")
    r = await c.post("/api/tasks", json=TASK, headers=csrf(c))
    assert r.status_code == 409 and r.json()["code"] == "no_token"
    page = await c.get("/tasks/new")
    assert 'id="no-token"' in page.text and "Save it" in page.text


# M2 test 3: the vault

async def test_saved_token_is_encrypted_and_never_returned(web, cluster):
    client, app, _ = web
    c = await client("ann", token=True)
    me = (await c.get("/api/me")).json()
    assert me["has_token"] is True and me["token_expires_at"]
    async with app.state.sessions() as s:
        user = (await s.execute(select(User).where(User.subject == "ann"))).scalar_one()
    stored = cluster.user_secrets[vault.user_secret_name(user.id)]
    assert CLAUDE_TOKEN not in stored
    assert vault.decrypt(vault.load_master_key(MASTER_KEY), user.id, stored) == CLAUDE_TOKEN

    created = await c.post("/api/tasks", json=TASK, headers=csrf(c))
    responses = [created, await c.get("/api/me"), await c.get("/api/tasks"),
                 await c.get(f"/api/tasks/{created.json()['id']}"), await c.get("/token"), await c.get("/")]
    for r in responses:
        assert CLAUDE_TOKEN not in r.text and CLAUDE_TOKEN[13:] not in r.text

    r = await c.delete("/api/me/token", headers=csrf(c))
    assert r.json()["has_token"] is False
    assert vault.user_secret_name(user.id) not in cluster.user_secrets


async def test_token_shape_is_checked(web):
    client, *_ = web
    c = await client("ann")
    r = await c.put("/api/me/token", json={"token": "hello"}, headers=csrf(c))
    assert r.status_code == 422 and r.json()["code"] == "invalid_token"
    r = await c.put("/api/me/token", json={"token": "sk-ant-api03-" + "x" * 40}, headers=csrf(c))
    assert r.status_code == 422  # an API key in subscription mode


async def test_api_key_mode(sessions, cluster, git):
    app, _ = app_for(sessions, cluster, git, model_auth="api_key")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
        await make_user(sessions, "ann")
        await login(c, "ann")
        await c.post("/api/me/accept-notice", headers=csrf(c))
        r = await c.put("/api/me/token", json={"token": CLAUDE_TOKEN}, headers=csrf(c))
        assert r.status_code == 422
        r = await c.put("/api/me/token", json={"token": "sk-ant-api03-" + "k" * 40}, headers=csrf(c))
        assert r.status_code == 200
        me = r.json()
        assert me["credential_kind"] == "api_key" and me["token_expires_at"] is None
        assert "My API key" in (await c.get("/token")).text


async def test_expiry_warning_within_30_days(web):
    client, app, _ = web
    c = await client("ann", token=True)
    assert 'id="expiry-banner"' not in (await c.get("/")).text
    async with app.state.sessions() as s, s.begin():
        user = (await s.execute(select(User).where(User.subject == "ann"))).scalar_one()
        user.token_expires_at = repo.now() + timedelta(days=20)
    assert (await c.get("/api/me")).json()["token_expiring"] is True
    assert 'id="expiry-banner"' in (await c.get("/")).text


# M2 test 4: users only see and change their own tasks

async def test_users_are_isolated(web):
    client, *_ = web
    a = await client("ann", token=True)
    b = await client("bob", token=True)
    task = (await a.post("/api/tasks", json=TASK, headers=csrf(a))).json()

    assert (await b.get(f"/api/tasks/{task['id']}")).status_code == 404
    assert (await b.get(f"/tasks/{task['id']}")).status_code == 404
    assert (await b.post(f"/api/tasks/{task['id']}/cancel", headers=csrf(b))).status_code == 404
    assert (await b.get("/api/tasks")).json()["tasks"] == []
    assert (await b.get("/api/tasks?all=1")).json()["tasks"] == []  # not an admin
    assert (await a.get(f"/api/tasks/{task['id']}")).json()["status"] == "queued"


async def test_forged_user_id_is_rejected(web):
    client, app, _ = web
    a = await client("ann", token=True)
    b = await client("bob", token=True)
    me_b = (await b.get("/api/me")).json()
    r = await a.post("/api/tasks", json={**TASK, "user_id": me_b["id"]}, headers=csrf(a))
    assert r.status_code == 422 and "user_id" in r.json()["message"]
    async with app.state.sessions() as s:
        assert (await s.execute(select(Task))).scalars().all() == []


async def test_admin_sees_and_cancels_all(web):
    client, *_ = web
    a = await client("ann", token=True)
    admin = await client("root", admin=True)
    task = (await a.post("/api/tasks", json=TASK, headers=csrf(a))).json()
    assert [t["id"] for t in (await admin.get("/api/tasks?all=1")).json()["tasks"]] == [task["id"]]
    assert (await admin.get("/api/tasks")).json()["tasks"] == []
    r = await admin.post(f"/api/tasks/{task['id']}/cancel", headers=csrf(admin))
    assert r.json()["status"] == "cancelled"
    assert (await a.get("/api/admin/users")).status_code == 403
    assert (await admin.get("/admin")).status_code == 200


async def test_repo_not_allowed(web):
    client, *_ = web
    c = await client("ann", token=True)
    r = await c.post("/api/tasks", json={**TASK, "repo": "evil/repo"}, headers=csrf(c))
    assert r.status_code == 403 and r.json()["code"] == "repo_not_allowed"


async def test_task_via_form(web):
    client, *_ = web
    c = await client("ann", token=True)
    r = await c.post("/tasks", data={"csrf_token": c.csrf, "repo": "acme/shop", "title": "From the form",
                                     "prompt": "Do it.", "base_branch": "main"})
    assert r.status_code == 303 and r.headers["location"].startswith("/tasks/")
    page = await c.get(r.headers["location"])
    assert "From the form" in page.text and 'id="cancel"' in page.text


# M2 test 5: the third task waits

async def test_third_task_waits_for_a_free_slot(web, cluster, git):
    client, app, settings = web
    c = await client("ann", token=True)
    ids = [(await c.post("/api/tasks", json={**TASK, "title": f"T{i}"}, headers=csrf(c))).json()["id"]
           for i in range(3)]
    worker = Worker(settings, app.state.sessions, cluster, git)
    await worker.tick()
    statuses = [(await c.get(f"/api/tasks/{i}")).json()["status"] for i in ids]
    assert statuses == ["starting", "starting", "queued"]

    job = f"taskpod-task-{uuid.UUID(ids[0]).hex[:8]}-1"
    cluster.start_pod(job)
    cluster.terminate(job, json.dumps({"result": "no_changes"}), exit_code=1)
    await worker.tick()  # the first task ends, freeing a slot
    await worker.tick()
    assert (await c.get(f"/api/tasks/{ids[0]}")).json()["status"] == "failed"
    assert (await c.get(f"/api/tasks/{ids[2]}")).json()["status"] == "starting"


# Cancel

async def test_cancel_running_task_removes_job(web, cluster, git):
    client, app, settings = web
    c = await client("ann", token=True)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    worker = Worker(settings, app.state.sessions, cluster, git)
    await worker.tick()
    job = f"taskpod-task-{uuid.UUID(task['id']).hex[:8]}-1"
    cluster.start_pod(job)
    await worker.tick()
    assert (await c.get(f"/api/tasks/{task['id']}")).json()["status"] == "running"

    r = await c.post(f"/api/tasks/{task['id']}/cancel", headers=csrf(c))
    assert r.json()["status"] == "cancelled"
    await worker.tick()
    assert job not in cluster.jobs and job not in cluster.secrets
    assert (await c.get(f"/api/tasks/{task['id']}")).json()["status"] == "cancelled"
    r = await c.post(f"/api/tasks/{task['id']}/cancel", headers=csrf(c))
    assert r.status_code == 409


# Answers through the API

async def test_answer_via_api(web, cluster, git):
    client, app, settings = web
    c = await client("ann", token=True)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    r = await c.post(f"/api/tasks/{task['id']}/answer", json={"answers": "x"}, headers=csrf(c))
    assert r.status_code == 409 and r.json()["code"] == "not_needs_input"
    async with app.state.sessions() as s, s.begin():
        t = await s.get(Task, uuid.UUID(task["id"]))
        t.status, t.questions = "needs_input", '["Which PDF?"]'
    page = await c.get(f"/tasks/{task['id']}")
    assert "Which PDF?" in page.text and "Answer and run again" in page.text
    r = await c.post(f"/api/tasks/{task['id']}/answer", json={"answers": "The invoice."}, headers=csrf(c))
    assert r.json()["status"] == "queued" and r.json()["attempt"] == 2


QUESTIONS = [{"id": "fmt", "question": "Which date format?", "context": "The PDF shows dates.",
              "options": [{"label": "ISO 8601", "detail": "2026-11-23", "recommended": True},
                          {"label": "German", "detail": "23.11.2026"}]},
             {"id": "where", "question": "Where else?", "options": []}]


async def _needs_input(app, task_id):
    async with app.state.sessions() as s, s.begin():
        t = await s.get(Task, uuid.UUID(task_id))
        t.status, t.questions = "needs_input", json.dumps(QUESTIONS)


async def test_structured_questions_on_the_page_and_via_api(web, cluster, git):
    client, app, settings = web
    c = await client("ann", token=True)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    await _needs_input(app, task["id"])

    page = (await c.get(f"/tasks/{task['id']}")).text
    assert 'name="choice-fmt" value="0" required data-recommended' in page
    assert "Recommended" in page and "23.11.2026" in page and "Something else" in page
    assert 'name="note-where" rows="3" maxlength="5000" required' in page  # free-text question
    assert "Use all recommended" in page

    items = (await c.get(f"/api/tasks/{task['id']}")).json()["question_items"]
    assert [q["id"] for q in items] == ["fmt", "where"] and items[0]["options"][0]["recommended"] is True

    r = await c.post(f"/api/tasks/{task['id']}/answer", headers=csrf(c),
                     json={"answers": [{"id": "fmt", "choice": "Klingon"}, {"id": "where", "note": "x"}]})
    assert r.status_code == 422 and r.json()["code"] == "invalid_answers"
    r = await c.post(f"/api/tasks/{task['id']}/answer", headers=csrf(c),
                     json={"answers": [{"id": "fmt", "choice": "ISO 8601"}, {"id": "where", "note": "The mail too."}]})
    assert r.json()["status"] == "queued"
    async with app.state.sessions() as s:
        stored = json.loads((await s.get(Task, uuid.UUID(task["id"]))).answers)
    assert stored == [{"id": "fmt", "choice": "ISO 8601", "note": ""},
                      {"id": "where", "choice": None, "note": "The mail too."}]


async def test_structured_answers_from_the_form(web, cluster, git):
    client, app, settings = web
    c = await client("ann", token=True)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    await _needs_input(app, task["id"])
    form = {"csrf_token": c.csrf, "choice-fmt": "other", "note-fmt": "US style", "note-where": "Nowhere."}
    r = await c.post(f"/tasks/{task['id']}/answer", data=form)
    assert r.status_code == 303
    async with app.state.sessions() as s:
        t = await s.get(Task, uuid.UUID(task["id"]))
    assert t.status == "queued"
    assert json.loads(t.answers)[0] == {"id": "fmt", "choice": None, "note": "US style"}


async def test_form_rejects_other_without_own_answer(web, cluster, git):
    client, app, settings = web
    c = await client("ann", token=True)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    await _needs_input(app, task["id"])
    r = await c.post(f"/tasks/{task['id']}/answer",
                     data={"csrf_token": c.csrf, "choice-fmt": "other", "note-fmt": "", "note-where": "x"})
    assert r.status_code == 422 and "needs an option or your own answer" in r.text
    async with app.state.sessions() as s:
        assert (await s.get(Task, uuid.UUID(task["id"]))).status == "needs_input"


# M2 test 7 (stream): live log lines arrive over SSE

async def test_task_list_filters(web, cluster, git):
    client, app, settings = web
    c = await client("ann", token=True)
    first = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    await c.post("/api/tasks", json={**TASK, "title": "Second task"}, headers=csrf(c))
    async with app.state.sessions() as s, s.begin():
        (await s.get(Task, uuid.UUID(first["id"]))).status = "failed"
    page = (await c.get("/tasks")).text
    assert "All <span class=\"count\">2</span>" in page and "Failed or cancelled <span class=\"count\">1</span>" in page
    failed = (await c.get("/tasks?status=failed")).text
    assert 'hx-get="/tasks?status=failed"' in failed  # the list keeps its filter while it refreshes
    failed = failed.split('id="task-list"', 1)[1]
    assert "Fix date format" in failed and "Second task" not in failed
    queued = (await c.get("/tasks?status=active")).text.split('id="task-list"', 1)[1]
    assert "Second task" in queued and "Fix date format" not in queued
    assert "Second task" in (await c.get("/tasks?status=nonsense")).text  # unknown filter shows all
    r = await c.get("/?status=failed")  # links from before the inbox
    assert r.status_code == 303 and r.headers["location"] == "/tasks?status=failed"


async def test_task_page_steps_and_raw_log(web, cluster, git):
    client, app, settings = web
    c = await client("ann", token=True)
    task = (await c.post("/api/tasks", json={**TASK, "repo": "acme/shop"}, headers=csrf(c))).json()
    page = (await c.get(f"/tasks/{task['id']}")).text
    assert 'id="step-list"' in page and '"id": "claude"' in page and '"title": "Open pull request"' in page
    assert '<template id="icon-running">' in page
    worker = Worker(settings, app.state.sessions, cluster, git)
    await worker.tick()
    job = f"taskpod-task-{uuid.UUID(task['id']).hex[:8]}-1"
    cluster.start_pod(job)
    cluster.log(job, "TASKPOD_STEP clone Clone acme/shop (main)")
    await worker.tick()
    r = await c.get(f"/tasks/{task['id']}/log.txt")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert "[orchestrator] starting attempt 1" in r.text and "[runner] TASKPOD_STEP clone Clone acme/shop" in r.text
    other = await client("bob", token=True)
    assert (await other.get(f"/tasks/{task['id']}/log.txt")).status_code == 404


async def test_live_log_stream(web, cluster, git):
    client, app, settings = web
    c = await client("ann", token=True)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    worker = Worker(settings, app.state.sessions, cluster, git)
    await worker.tick()
    job = f"taskpod-task-{uuid.UUID(task['id']).hex[:8]}-1"
    cluster.start_pod(job)
    cluster.log(job, "[taskpod] cloning acme/shop (main)")
    cluster.terminate(job, json.dumps({"result": "no_changes"}), exit_code=1)
    await worker.tick()

    events = []
    async with c.stream("GET", f"/api/tasks/{task['id']}/events") as r:
        assert r.headers["content-type"].startswith("text/event-stream")
        kind = None
        async for line in r.aiter_lines():
            if line.startswith("event: "):
                kind = line[7:]
            elif line.startswith("data: ") and kind == "line":
                events.append(json.loads(line[6:])["line"])
            elif kind == "end":
                break
    assert "[taskpod] cloning acme/shop (main)" in events
    assert "failed: no_changes" in events


async def test_health(web):
    client, *_ = web
    c = await client()
    assert (await c.get("/healthz")).json() == {"ok": True}
    assert (await c.get("/readyz")).json() == {"ok": True}


async def test_initial_admin_and_admin_creates_users(sessions, cluster, git):
    await make_user(sessions, "seeded")  # other users don't stop the admin from being created
    app, _ = app_for(sessions, cluster, git, local_admin_password="initial-admin-pass")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
            await login(c, "admin", "initial-admin-pass")
            await c.post("/api/me/accept-notice", headers=csrf(c))
            r = await c.post("/api/admin/users", json={"username": "carol", "password": "short"}, headers=csrf(c))
            assert r.status_code == 422
            r = await c.post("/api/admin/users", json={"username": "carol", "password": PASSWORD,
                                                       "display_name": "Carol"}, headers=csrf(c))
            assert r.status_code == 201 and r.json()["is_admin"] is False
            users = (await c.get("/api/admin/users")).json()["users"]
            assert {u["subject"] for u in users} == {"seeded", "admin", "carol"}


async def test_token_flag_follows_the_vault_at_startup(sessions, cluster, git):
    app, _ = app_for(sessions, cluster, git)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
        await make_user(sessions, "ann")
        await login(c, "ann")
        await c.post("/api/me/accept-notice", headers=csrf(c))
        await c.put("/api/me/token", json={"token": CLAUDE_TOKEN}, headers=csrf(c))
    cluster.user_secrets.clear()  # e.g. after uninstall and reinstall
    async with app.router.lifespan_context(app):
        async with app.state.sessions() as s:
            user = (await s.execute(select(User).where(User.subject == "ann"))).scalar_one()
            assert user.has_token is False


async def test_admin_password_follows_the_generated_secret(sessions, cluster, git):
    """After uninstall and reinstall on the kept volume, the generated password is new."""
    first, _ = app_for(sessions, cluster, git, local_admin_password="first-generated-pass")
    async with first.router.lifespan_context(first):
        pass
    second, _ = app_for(sessions, cluster, git, local_admin_password="second-generated-pass")
    async with second.router.lifespan_context(second):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=second), base_url="https://testserver") as c:
            r = await c.post("/auth/local/login", json={"username": "admin", "password": "first-generated-pass"})
            assert r.status_code == 401
            await login(c, "admin", "second-generated-pass")


async def test_bad_branch_names_are_rejected(web):
    client, *_ = web
    c = await client("ann", token=True)
    for branch in ("--upload-pack=x", "../main", ".hidden", "a b"):
        r = await c.post("/api/tasks", json={**TASK, "base_branch": branch}, headers=csrf(c))
        assert r.status_code == 422, branch


async def test_garbage_last_event_id_is_ignored(web, cluster, git):
    client, app, settings = web
    c = await client("ann", token=True)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    async with app.state.sessions() as s, s.begin():
        t = await s.get(Task, uuid.UUID(task["id"]))
        t.status = "failed"
    async with c.stream("GET", f"/api/tasks/{task['id']}/events", headers={"Last-Event-ID": "x"}) as r:
        assert r.status_code == 200


class StubIdP:
    """Stands in for Authlib's client: returns fixed claims from the 'token exchange'."""

    def __init__(self, claims):
        self.claims = claims

    async def authorize_access_token(self, request):
        return {"userinfo": self.claims}


async def oidc_app(sessions, cluster, git, claims, **overrides):
    app, _ = app_for(sessions, cluster, git, auth_mode="oidc", oidc_issuer="https://idp.example.com",
                     oidc_client_id="taskpod", oidc_client_secret="secret", **overrides)
    app.state.oauth = StubIdP(claims)
    return app


async def test_oidc_first_user_becomes_admin_and_is_created_once(sessions, cluster, git):
    app = await oidc_app(sessions, cluster, git, {"sub": "abc123", "email": "Ann@Example.com", "name": "Ann"})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
        for _ in range(2):
            r = await c.get("/auth/callback")
            assert r.status_code == 303
        me = (await c.get("/api/me")).json()
    assert me["subject"] == "abc123" and me["email"] == "ann@example.com" and me["is_admin"] is True
    async with sessions() as s:
        assert len((await s.execute(select(User))).scalars().all()) == 1


async def test_oidc_cannot_take_over_a_local_account(sessions, cluster, git):
    await make_user(sessions, "admin", admin=True)
    app = await oidc_app(sessions, cluster, git, {"sub": "admin", "email": "x@example.com"})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
        r = await c.get("/auth/callback")
        assert r.status_code == 403
        assert (await c.get("/api/me")).status_code == 401


async def test_oidc_email_domain_restriction(sessions, cluster, git):
    app = await oidc_app(sessions, cluster, git, {"sub": "u1", "email": "eve@evil.com"},
                         allowed_email_domains=("example.com",))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
        assert (await c.get("/auth/callback")).status_code == 403
    app = await oidc_app(sessions, cluster, git, {"sub": "u2", "email": "bob@example.com", "email_verified": False},
                         allowed_email_domains=("example.com",))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
        assert (await c.get("/auth/callback")).status_code == 403


# Save for later and run again

async def test_held_task_waits_until_started(web, cluster, git):
    client, app, settings = web
    c, other = await client("hold-a", token=True), await client("hold-b", token=True, admin=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    task = (await c.post("/api/tasks", json={**TASK, "hold": True}, headers=csrf(c))).json()
    assert task["status"] == "waiting"
    await worker.tick()
    assert (await c.get(f"/api/tasks/{task['id']}")).json()["status"] == "waiting" and cluster.jobs == {}
    assert "Start now" in (await c.get(f"/tasks/{task['id']}")).text
    assert (await other.post(f"/api/tasks/{task['id']}/start", headers=csrf(other))).status_code == 403
    assert (await c.post(f"/api/tasks/{task['id']}/start", headers=csrf(c))).json()["status"] == "queued"
    assert (await c.post(f"/api/tasks/{task['id']}/start", headers=csrf(c))).status_code == 409
    await worker.tick()
    assert (await c.get(f"/api/tasks/{task['id']}")).json()["status"] == "starting"


async def test_save_for_later_form(web):
    client, _, _ = web
    c = await client("hold-form", token=True)
    r = await c.post("/tasks", data={**TASK, "hold": "1", "csrf_token": c.csrf})
    assert r.status_code == 303
    assert (await c.get("/api/tasks")).json()["tasks"][0]["status"] == "waiting"


async def test_run_again(web, cluster, git):
    client, app, settings = web
    c, admin = await client("rerun-a", token=True), await client("rerun-b", token=True, admin=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    url = f"/api/tasks/{task['id']}"
    assert (await c.post(f"{url}/rerun", headers=csrf(c))).status_code == 409
    await worker.tick()
    name = next(iter(cluster.jobs))
    cluster.start_pod(name)
    cluster.terminate(name, json.dumps({"result": "max_turns", "summary": "out of turns"}), exit_code=1)
    await worker.tick()
    assert (await c.get(url)).json()["status"] == "failed"
    assert "Run again" in (await c.get(f"/tasks/{task['id']}")).text
    assert (await admin.post(f"{url}/rerun", headers=csrf(admin))).status_code == 403
    again = (await c.post(f"{url}/rerun", headers=csrf(c))).json()
    assert (again["status"], again["attempt"], again["failure_reason"], again["summary"]) == ("queued", 2, None, None)
    assert again["work_branch"] == task["work_branch"] + "-r2" and again["prompt"] == task["prompt"]
    await worker.tick()
    assert list(cluster.jobs) == [f"taskpod-task-{task['id'][:8]}-2"]


async def test_run_again_needs_no_pull_request(web):
    client, app, _ = web
    c = await client("rerun-pr", token=True)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    async with app.state.sessions() as s, s.begin():
        t = await s.get(Task, uuid.UUID(task["id"]))
        t.status, t.pr_url = "cancelled", "https://github.com/acme/shop/pull/1"
    assert (await c.post(f"/api/tasks/{task['id']}/rerun", headers=csrf(c))).status_code == 409


async def test_admin_all_tasks_paginated(web):
    client, *_ = web
    a = await client("ann", token=True)
    admin = await client("root", admin=True)
    for i in range(23):
        r = await a.post("/api/tasks", json={**TASK, "title": f"Paged task {i:02d}"}, headers=csrf(a))
        assert r.status_code in (200, 201), r.text

    def titles(text):
        return sorted(t for t in (f"Paged task {i:02d}" for i in range(23)) if t in text)

    first = (await admin.get("/admin")).text
    assert 'details class="all-tasks" open' in first
    assert len(titles(first)) == 10 and "1–10 of 23" in first and "page 1 of 3" in first
    assert "tasks_page=2" in first
    last = (await admin.get("/admin?tasks_page=3")).text
    assert len(titles(last)) == 3 and "21–23 of 23" in last
    seen = titles(first) + titles((await admin.get("/admin?tasks_page=2")).text) + titles(last)
    assert sorted(seen) == [f"Paged task {i:02d}" for i in range(23)]
    assert "page 3 of 3" in (await admin.get("/admin?tasks_page=99")).text
    assert "page 1 of 3" in (await admin.get("/admin?tasks_page=x")).text
