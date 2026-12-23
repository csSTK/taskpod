"""Who may log in and what ends their access (BUILD_SPEC 14): parallel codes, wrong passwords,
disabled users, admin actions, OIDC errors, the page after login, open logs, shutdown."""

import asyncio
import dataclasses
import json
import logging
import time
import uuid
from datetime import datetime, timezone

import httpx
import pytest
import uvicorn
from authlib.integrations.starlette_client import OAuthError
from joserfc.errors import BadSignatureError
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError

import test_web
from conftest import CLAUDE_TOKEN, MASTER_KEY, make_settings
from taskpod import accounts, cli, vault
from taskpod.api import routes as api_routes
from taskpod.auth import local, mfa, sessions
from taskpod.db.models import ApiToken, ScopeSession, Task, User
from taskpod.git.base import pr_number
from taskpod.intake import Intake
from taskpod.logs import JsonFormatter
from taskpod.redact import redact
from taskpod.worker import Worker
from test_mfa import _csrf_of, _turn_on
from test_revise import done_task
from test_web import PASSWORD, TASK, app_for, csrf, login, make_user, oidc_app

web = test_web.web  # the shared app fixture
KEY = vault.load_master_key(MASTER_KEY)
SECOND = "sk-ant-oat01-" + "Y" * 60


@pytest.fixture(autouse=True)
def no_earlier_attempts():
    local._attempts.clear()


async def get_user(app, name) -> User:
    async with app.state.sessions() as s:
        return (await s.execute(select(User).where(User.subject == name))).scalar_one()


async def api_token(c) -> dict:
    r = await c.post("/api/me/tokens", json={"name": "cli", "days": 30}, headers=csrf(c))
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def post_login(c, name, password=PASSWORD, **extra):
    return c.post("/auth/local/login", json={"username": name, "password": password, **extra})


# Two-factor codes under parallel requests

async def test_a_recovery_code_works_once_in_parallel(web):
    client, app, _ = web
    c = await client("ann")
    _, codes = await _turn_on(c)
    others = [await client() for _ in range(6)]
    rs = await asyncio.gather(*(post_login(o, "ann", totp=codes[0]) for o in others))
    assert sorted(r.status_code for r in rs) == [200, 401, 401, 401, 401, 429]
    assert mfa.recovery_left(await get_user(app, "ann")) == mfa.RECOVERY_COUNT - 1


async def test_parallel_wrong_codes_lock_after_the_limit(web):
    client, app, _ = web
    c = await client("ann")
    await _turn_on(c)
    others = [await client() for _ in range(8)]
    rs = await asyncio.gather(*(post_login(o, "ann", totp="aaaaa-aaaaa") for o in others))
    codes = [r.json()["code"] for r in rs]
    assert codes.count("bad_mfa_code") == mfa.MAX_FAILURES - 1 and codes.count("mfa_locked") == 4


async def test_codes_and_csrf_values_that_are_not_ascii(web):
    client, *_ = web
    c = await client("ann")
    await _turn_on(c)
    b = await client()
    r = await post_login(b, "ann", totp="\u0661\u0662\u0663\u0664\u0665\u0666")
    assert r.status_code == 401 and r.json()["code"] == "bad_mfa_code"
    await b.get("/login")
    r = await b.post("/login", data={"username": "ann", "password": PASSWORD, "csrf_token": "é"})
    assert r.status_code == 403


def test_other_digits_are_read_as_digits():
    user = User(id=uuid.uuid4(), subject="ann", mfa_failures=0)
    secret = mfa.start_setup(KEY, user)
    code = mfa.code_at(secret, 1_000_000 // 30)
    mfa.confirm_setup(KEY, user, "".join(chr(0x0660 + int(d)) for d in code), now=1_000_000.0)
    assert mfa.enabled(user)


# Wrong passwords

async def test_wrong_passwords_are_slowed_down_but_not_in_a_known_browser(web, monkeypatch, caplog):
    client, app, _ = web
    known = await client("ann")  # logged in here before
    attacker = await client()
    with caplog.at_level(logging.INFO, logger="taskpod.auth"):
        for _ in range(local.FREE_ATTEMPTS):
            assert (await post_login(attacker, "ann", "wrong password!")).status_code == 401
    failed = [r for r in caplog.records if r.message == "login_failed"]
    assert len(failed) == local.FREE_ATTEMPTS and failed[0].reason == "wrong_password"
    r = await post_login(attacker, "ann")  # even the right password has to wait
    assert r.status_code == 429 and r.json()["code"] == "too_many_attempts"
    token = _csrf_of((await attacker.get("/login")).text)
    r = await attacker.post("/login", data={"username": "ann", "password": PASSWORD, "csrf_token": token})
    assert r.status_code == 429 and "Too many wrong passwords" in r.text and "<form" in r.text

    await login(known, "ann")
    assert (await post_login(attacker, "ann")).status_code == 429  # that did not clear the attacker's count
    real = time.monotonic
    monkeypatch.setattr(local.time, "monotonic", lambda: real() + local.PAUSE_SECONDS + 1)
    assert (await post_login(attacker, "ann")).status_code == 200


async def test_parallel_wrong_passwords_count_too(web, monkeypatch):
    client, app, _ = web
    await make_user(app.state.sessions, "ann")
    monkeypatch.setattr(local, "HASH_QUEUE", 100)
    c = await client()
    rs = await asyncio.gather(*(post_login(c, "ann", "wrong password!") for _ in range(20)))
    assert [r.status_code for r in rs].count(401) == local.FREE_ATTEMPTS


async def test_a_device_cookie_counts_only_for_its_user(web):
    client, app, _ = web
    c = await client("mallory")
    await make_user(app.state.sessions, "ann")
    for _ in range(local.FREE_ATTEMPTS):
        await post_login(await client(), "ann", "wrong password!")
    assert (await post_login(c, "ann")).status_code == 429
    c.cookies.set(sessions.DEVICE_COOKIE, f"forged.{(await get_user(app, 'ann')).id}")
    assert (await post_login(c, "ann")).status_code == 429


async def test_known_browsers_get_in_while_the_login_queue_is_full(web, monkeypatch):
    client, app, _ = web
    known, other = await client("ann"), await client()
    monkeypatch.setattr(local, "HASH_QUEUE", 1)
    slot = local._slots[asyncio.get_running_loop()]
    for _ in range(local.HASH_THREADS):
        await slot[0].acquire()
    waiting = asyncio.create_task(post_login(other, "nobody", "x"))
    while slot[1] < 1:
        await asyncio.sleep(0.01)
    assert (await post_login(other, "ann")).status_code == 503
    assert "name:ann" not in local._attempts  # the password was not checked, so it does not count
    mine = asyncio.create_task(post_login(known, "ann"))
    while slot[1] < 2:
        await asyncio.sleep(0.01)
    for _ in range(local.HASH_THREADS):
        slot[0].release()
    assert (await mine).status_code == 200 and (await waiting).status_code == 401


def test_tracked_names_are_bounded(monkeypatch):
    monkeypatch.setattr(local, "MAX_TRACKED", 5)
    for i in range(20):
        local._count_attempt(f"name:{i}")
    assert list(local._attempts) == [f"name:{i}" for i in range(15, 20)]


# Disabled users

async def test_disabling_ends_all_access_and_enabling_restores_the_login(web):
    client, app, _ = web
    admin, c = await client("root", admin=True), await client("ann", token=True)
    bearer = await api_token(c)
    ann = await get_user(app, "ann")
    script = await client()
    assert (await script.get("/api/me", headers=bearer)).status_code == 200
    assert (await c.post(f"/admin/users/{ann.id}/disable", headers=csrf(c))).status_code == 403

    assert (await admin.post(f"/admin/users/{ann.id}/disable", headers=csrf(admin))).status_code == 303
    assert (await c.get("/api/me")).status_code == 401
    assert (await script.get("/api/me", headers=bearer)).status_code == 401
    assert (await post_login(await client(), "ann")).status_code == 401
    assert f"/admin/users/{ann.id}/enable" in (await admin.get("/admin")).text

    assert (await admin.post(f"/admin/users/{ann.id}/enable", headers=csrf(admin))).status_code == 303
    assert (await c.get("/api/me")).status_code == 401  # the old session stays ended
    assert (await script.get("/api/me", headers=bearer)).status_code == 401
    await login(c, "ann")


async def test_an_api_token_of_a_disabled_user_is_refused_even_if_it_still_exists(web):
    client, app, _ = web
    c = await client("ann")
    bearer = await api_token(c)
    async with app.state.sessions() as s, s.begin():
        await s.execute(update(User).where(User.subject == "ann").values(disabled_at=datetime.now(timezone.utc)))
    assert (await (await client()).get("/api/me", headers=bearer)).status_code == 401
    assert (await c.get("/api/me")).status_code == 401


async def test_admins_cannot_disable_themselves_or_each_other_at_once(web):
    client, app, _ = web
    a, b = await client("root", admin=True), await client("boss", admin=True)
    ids = {n: (await get_user(app, n)).id for n in ("root", "boss")}
    assert (await a.post(f"/admin/users/{ids['root']}/disable", headers=csrf(a))).status_code == 409
    rs = await asyncio.gather(a.post(f"/admin/users/{ids['boss']}/disable", headers=csrf(a)),
                              b.post(f"/admin/users/{ids['root']}/disable", headers=csrf(b)))
    # The other one is refused, or logged out already when the first was quicker.
    outcomes = [r.headers.get("location") or r.status_code for r in rs]
    assert sorted(outcomes, key=str) in (["/admin", "/login"], ["/admin", 403]), outcomes
    left = [n for n in ids if (await get_user(app, n)).disabled_at is None]
    assert len(left) == 1


async def test_tasks_of_a_disabled_user_do_not_start(web, cluster, git):
    client, app, settings = web
    admin, c = await client("root", admin=True), await client("ann", token=True)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    chat = (await c.post("/api/scopes", json={"repo": "acme/shop", "message": "hi"}, headers=csrf(c))).json()
    ann = await get_user(app, "ann")
    await admin.post(f"/admin/users/{ann.id}/disable", headers=csrf(admin))
    worker = Worker(settings, app.state.sessions, cluster, git)
    await worker.tick()
    assert cluster.jobs == {}
    async with app.state.sessions() as s:
        assert (await s.get(Task, uuid.UUID(task["id"]))).status == "queued"
        assert (await s.get(ScopeSession, uuid.UUID(chat["scope_id"]))).status == "queued"
    await admin.post(f"/admin/users/{ann.id}/enable", headers=csrf(admin))
    await worker.tick()
    assert len(cluster.jobs) == 2


async def test_a_labelled_issue_starts_nothing_for_a_disabled_user(sessions, user, git):
    async with sessions() as s, s.begin():
        u = await s.get(User, user.id)
        u.github_login, u.accepted_notice_at = "alice-gh", datetime.now(timezone.utc)
        u.disabled_at = datetime.now(timezone.utc)
    git.add_issue("acme/shop", 12, actor="alice-gh")
    settings = make_settings(allowed_repos=("acme/shop",), intake_label="taskpod")
    assert await Intake(settings, sessions, git).poll() == 0
    assert "ask a Taskpod admin" in git.issue_comments_made[0][2]


async def test_a_merge_that_needs_a_fix_run_of_a_disabled_user_fails(web, cluster, git):
    client, app, settings = web
    admin, c = await client("root", admin=True), await client("ann", token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    task = await done_task(c, worker, cluster)
    await admin.post(f"/admin/users/{(await get_user(app, 'ann')).id}/disable", headers=csrf(admin))
    assert (await admin.post(f"/api/tasks/{task['id']}/merge", headers=csrf(admin))).status_code == 200
    git.mergeable[pr_number(task["pr_url"])] = "dirty"
    await worker.advance_merges(poll=True)
    after = (await admin.get(f"/api/tasks/{task['id']}")).json()
    assert (after["status"], after["merge_state"]) == ("done", "failed") and "disabled" in after["merge_detail"]


# What admins can do to accounts, and API tokens cannot

async def test_api_tokens_cannot_manage_users(web):
    client, app, _ = web
    admin = await client("root", admin=True)
    await client("ann")
    bearer, ann, root = await api_token(admin), await get_user(app, "ann"), await get_user(app, "root")
    script = await client()
    assert (await script.get("/api/admin/users", headers=bearer)).status_code == 200  # reading is fine
    r = await script.post("/api/admin/users", headers=bearer,
                          json={"username": "evil", "password": PASSWORD, "is_admin": True})
    assert r.status_code == 403 and r.json()["code"] == "session_required"
    form = {"username": "evil", "password": PASSWORD, "is_admin": "on"}
    for path in ("/admin/users", f"/admin/users/{root.id}/mfa/reset", f"/admin/users/{ann.id}/mfa/reset",
                 f"/admin/users/{ann.id}/disable", f"/admin/users/{ann.id}/password",
                 f"/admin/users/{ann.id}/links/github/clear", "/admin/github-app"):
        assert (await script.post(path, headers=bearer, data=form)).status_code == 403, path
    assert {u["subject"] for u in (await admin.get("/api/admin/users")).json()["users"]} == {"root", "ann"}


async def test_an_admin_cannot_reset_their_own_mfa(web):
    client, app, _ = web
    admin = await client("root", admin=True)
    await _turn_on(admin)
    root = await get_user(app, "root")
    r = await admin.post(f"/admin/users/{root.id}/mfa/reset", data={"own_password": PASSWORD}, headers=csrf(admin))
    assert r.status_code == 409
    assert mfa.enabled(await get_user(app, "root"))
    assert "/mfa/reset" not in (await admin.get("/admin")).text


async def test_admin_sets_a_new_password(web):
    client, app, _ = web
    admin, c = await client("root", admin=True), await client("ann")
    bearer, ann = await api_token(c), await get_user(app, "ann")
    url = f"/admin/users/{ann.id}/password"
    new = {"password": "a new long password", "own_password": PASSWORD}
    for wrong in ("", "wrong password!", "a new long password"):
        r = await admin.post(url, data={**new, "own_password": wrong}, headers=csrf(admin))
        assert r.status_code == 422 and "Your own password is wrong" in r.text
    r = await admin.post(url, data={**new, "password": "short"}, headers=csrf(admin))
    assert r.status_code == 422 and "at least 12" in r.text
    assert (await c.get("/api/me")).status_code == 200
    assert (await admin.post(url, data=new, headers=csrf(admin))).status_code == 303
    assert (await c.get("/api/me")).status_code == 401
    assert (await (await client()).get("/api/me", headers=bearer)).status_code == 401
    assert (await post_login(c, "ann")).status_code == 401
    await login(c, "ann", "a new long password")


async def test_wrong_own_passwords_of_an_admin_are_slowed_down(web):
    client, app, _ = web
    admin = await client("root", admin=True)
    await client("ann")
    url = f"/admin/users/{(await get_user(app, 'ann')).id}/password"
    data = {"password": "a new long password", "own_password": "wrong password!"}
    for _ in range(local.FREE_ATTEMPTS):
        assert (await admin.post(url, data=data, headers=csrf(admin))).status_code == 422
    r = await admin.post(url, data={**data, "own_password": PASSWORD}, headers=csrf(admin))
    assert r.status_code == 429 and "Too many wrong passwords" in r.text and 'id="users"' in r.text
    assert (await post_login(await client(), "ann")).status_code == 200  # unchanged


async def test_oidc_admins_have_no_own_password_to_type(sessions, cluster, git):
    app, _ = app_for(sessions, cluster, git)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
        await make_user(sessions, "root", admin=True)
        await make_user(sessions, "ann")
        await login(c, "root")
        await c.post("/api/me/accept-notice", headers=csrf(c))
        app.state.settings = dataclasses.replace(app.state.settings, auth_mode="oidc")
        ann = await get_user(app, "ann")
        assert (await c.post(f"/admin/users/{ann.id}/mfa/reset", headers=csrf(c))).status_code == 303
        assert 'id="password"' not in (await c.get("/token")).text
        r = await c.post("/token/password", data={"current_password": PASSWORD, "new_password": NEW}, headers=csrf(c))
        assert r.status_code == 404


# Changing one's own password

NEW = "another long password"


def change(c, current=PASSWORD, new=NEW, **extra):
    return c.post("/token/password", data={"current_password": current, "new_password": new, **extra}, headers=csrf(c))


async def test_a_user_changes_their_own_password(web, caplog):
    client, app, _ = web
    c, other = await client("ann"), await client()
    await login(other, "ann")
    bearer = await api_token(c)
    page = (await c.get("/token")).text
    assert 'action="/token/password"' in page and "deletes all your API tokens" in page
    for r, text in ((await change(c, current="wrong password!"), "current password is wrong"),
                    (await change(c, new="short"), "at least 12")):
        assert r.status_code == 422 and text in r.text
    assert (await other.get("/api/me")).status_code == 200
    script = await client()
    r = await script.post("/token/password", data={"current_password": PASSWORD, "new_password": NEW}, headers=bearer)
    assert r.status_code == 403
    assert (await script.get("/api/me", headers=bearer)).status_code == 200

    with caplog.at_level(logging.INFO, logger="taskpod.auth"):
        r = await change(c)
    assert r.status_code == 200 and 'id="password-changed"' in r.text
    assert [x.api_tokens_deleted for x in caplog.records if x.message == "password_changed"] == [1]
    c.csrf = _csrf_of(r.text)
    assert (await c.get("/api/me")).status_code == 200  # this session goes on, with a CSRF token that works
    assert (await c.put("/api/me/token", json={"token": CLAUDE_TOKEN}, headers=csrf(c))).status_code == 200
    assert (await other.get("/api/me")).status_code == 401
    assert (await script.get("/api/me", headers=bearer)).status_code == 401
    assert (await post_login(other, "ann")).status_code == 401
    await login(other, "ann", NEW)


async def test_changing_the_password_needs_a_code_with_two_factor_on(web):
    client, app, _ = web
    c = await client("ann")
    _, codes = await _turn_on(c)
    assert 'name="code"' in (await c.get("/token")).text.split('action="/token/password"')[1].split("</form>")[0]
    for code in ("", "aaaaa-aaaaa"):
        r = await change(c, code=code)
        assert r.status_code == 422 and "code is not right" in r.text
    assert (await get_user(app, "ann")).mfa_failures == 2
    assert (await change(c, new="short", code=codes[0])).status_code == 422
    assert mfa.recovery_left(await get_user(app, "ann")) == mfa.RECOVERY_COUNT  # not used up
    assert (await change(c, code=codes[0])).status_code == 200
    assert (await post_login(await client(), "ann", NEW, totp=codes[1])).status_code == 200


async def test_wrong_current_passwords_are_slowed_down(web):
    client, *_ = web
    c = await client("ann")
    for _ in range(local.FREE_ATTEMPTS):
        assert (await change(c, current="wrong password!")).status_code == 422
    r = await change(c)
    assert r.status_code == 429 and "Too many wrong passwords" in r.text and 'action="/token/password"' in r.text


async def test_the_password_of_admin_only_comes_from_the_secret(web):
    client, *_ = web
    c = await client("admin", admin=True)
    page = (await c.get("/token")).text
    assert 'action="/token/password"' not in page and "comes from the Secret" in page
    r = await change(c)
    assert r.status_code == 422 and "comes from the Secret" in r.text
    assert (await post_login(await client(), "admin")).status_code == 200


async def test_a_password_set_by_an_admin_wins_over_a_change_under_way(web, monkeypatch):
    client, app, _ = web
    admin, c = await client("root", admin=True), await client("ann")
    url = f"/admin/users/{(await get_user(app, 'ann')).id}/password"
    lock = mfa.lock

    async def late(s, user):  # the admin is faster, after the old password was checked
        r = await admin.post(url, data={"password": "set by the admin", "own_password": PASSWORD}, headers=csrf(admin))
        assert r.status_code == 303
        await lock(s, user)
    monkeypatch.setattr(mfa, "lock", late)
    r = await change(c)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    monkeypatch.setattr(mfa, "lock", lock)
    assert (await post_login(await client(), "ann", NEW)).status_code == 401
    assert (await post_login(await client(), "ann", "set by the admin")).status_code == 200


async def test_admin_clears_a_wrong_link(web, caplog):
    client, app, _ = web
    admin, mallory, bob = await client("root", admin=True), await client("mallory"), await client("bob")
    await mallory.put("/api/me/github", json={"login": "bob-gh"}, headers=csrf(mallory))
    await mallory.put("/api/me/jira", json={"account": "bob@example.com"}, headers=csrf(mallory))
    assert (await bob.put("/api/me/github", json={"login": "bob-gh"}, headers=csrf(bob))).status_code == 409
    page = (await admin.get("/admin")).text
    assert "bob-gh" in page and "bob@example.com" in page
    m = await get_user(app, "mallory")
    for kind in ("github", "jira"):
        assert f"/admin/users/{m.id}/links/{kind}/clear" in page
        with caplog.at_level(logging.INFO, logger="taskpod.service"):
            r = await admin.post(f"/admin/users/{m.id}/links/{kind}/clear", headers=csrf(admin))
        assert r.status_code == 303 and caplog.records[-1].message == "link_cleared"
    m = await get_user(app, "mallory")
    assert m.github_login is None and m.jira_account is None
    assert (await bob.put("/api/me/github", json={"login": "bob-gh"}, headers=csrf(bob))).status_code == 200


async def test_someone_elses_login_email_cannot_be_linked(web):
    client, app, _ = web
    mallory, bob = await client("mallory"), await client("bob")
    async with app.state.sessions() as s, s.begin():
        await s.execute(update(User).where(User.subject == "bob").values(email="Bob@Example.com"))
    r = await mallory.put("/api/me/jira", json={"account": "bob@example.com"}, headers=csrf(mallory))
    assert r.status_code == 409 and r.json()["code"] == "account_taken"
    assert (await bob.put("/api/me/jira", json={"account": "bob@example.com"}, headers=csrf(bob))).status_code == 200


async def test_a_new_generated_admin_password_ends_old_access(sessions, cluster, git):
    app, _ = app_for(sessions, cluster, git)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
        async with sessions() as s, s.begin():
            assert await local.ensure_initial_admin(s, "first-generated-pass")
        await login(c, "admin", "first-generated-pass")
        await c.post("/api/me/accept-notice", headers=csrf(c))
        await api_token(c)
        async with sessions() as s, s.begin():
            assert not await local.ensure_initial_admin(s, "first-generated-pass")  # unchanged: nothing ends
        assert (await c.get("/api/me")).status_code == 200
        async with sessions() as s, s.begin():
            assert await local.ensure_initial_admin(s, "second-generated-pass")
        assert (await c.get("/api/me")).status_code == 401
        async with sessions() as s:
            assert (await s.execute(select(ApiToken))).first() is None


# OIDC

def oidc_client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver")


async def test_oidc_login_after_local_accounts_does_not_become_admin(sessions, cluster, git):
    """Who logs in first after the switch is chance; the install and its data exist already."""
    await make_user(sessions, "admin", admin=True)
    for sub, expected in (("first", False), ("second", False)):
        app = await oidc_app(sessions, cluster, git, {"sub": sub, "email": f"{sub}@example.com"})
        async with oidc_client(app) as c:
            await c.get("/auth/callback")
            assert (await c.get("/api/me")).json()["is_admin"] is expected


async def test_later_oidc_users_do_not_become_admin_by_themselves(sessions, cluster, git, user, monkeypatch,
                                                                  database_url, capsys):
    """An install that switched before and has only ordinary OIDC users: `taskpod set-admin` decides."""
    await make_user(sessions, "admin", admin=True)
    app = await oidc_app(sessions, cluster, git, {"sub": "Late|1", "email": "late@example.com"})
    async with oidc_client(app) as c:
        await c.get("/auth/callback")
        assert (await c.get("/api/me")).json()["is_admin"] is False
        monkeypatch.setattr(cli, "_settings", make_settings)
        with pytest.raises(SystemExit) as exc:
            await asyncio.to_thread(cli.main, ["set-admin", "late@example.com"])
        assert "Late|1" in str(exc.value)
        await asyncio.to_thread(cli.main, ["set-admin", "Late|1"])
        assert (await c.get("/api/me")).json()["is_admin"] is True


class FailingIdP:
    def __init__(self, exc):
        self.exc = exc

    async def authorize_redirect(self, request, redirect_uri):
        raise self.exc

    async def authorize_access_token(self, request):
        raise self.exc


@pytest.mark.parametrize("exc,status", [(OAuthError("access_denied"), 401), (BadSignatureError(), 401),
                                        (httpx.ConnectError("no route"), 502)])
async def test_oidc_errors_show_the_login_page(sessions, cluster, git, exc, status):
    app = await oidc_app(sessions, cluster, git, {}, public_url="https://taskpod.example.com")
    app.state.oauth = FailingIdP(exc)
    async with oidc_client(app) as c:
        r = await c.get("/auth/callback")
        assert r.status_code == status and 'href="/auth/login"' in r.text and 'class="error"' in r.text
        if status == 502:
            assert (await c.get("/auth/login")).status_code == 502


async def test_a_disabled_oidc_user_cannot_log_in(sessions, cluster, git, user):
    async with sessions() as s, s.begin():
        await s.execute(update(User).values(disabled_at=datetime.now(timezone.utc)))
    app = await oidc_app(sessions, cluster, git, {"sub": "alice", "email": "a@example.com"})
    async with oidc_client(app) as c:
        r = await c.get("/auth/callback")
        assert r.status_code == 403 and "disabled" in r.text
        assert (await c.get("/api/me")).status_code == 401


# The page after login

async def form_login(c, name):
    token = _csrf_of((await c.get("/login")).text)
    return await c.post("/login", data={"username": name, "password": PASSWORD, "csrf_token": token})


async def test_login_returns_to_the_page_asked_for(web):
    client, app, _ = web
    await client("ann")
    c = await client()
    assert (await c.get("/tasks?status=failed")).headers["location"] == "/login"
    # What an open page loads by itself does not change that.
    await c.get("/tasks", headers={"HX-Request": "true"})
    await c.get("/scope", headers={"Sec-Fetch-Mode": "no-cors"})
    assert (await form_login(c, "ann")).headers["location"] == "/tasks?status=failed"
    await c.post("/logout", data={"csrf_token": _csrf_of((await c.get("/")).text)})
    assert (await form_login(c, "ann")).headers["location"] == "/"  # used once
    b = await client()
    await b.get("/tasks")
    await b.get("/")  # the last page asked for counts
    assert (await form_login(b, "ann")).headers["location"] == "/"


async def test_the_page_survives_the_code_and_the_notice(web):
    client, app, _ = web
    c = await client("ann")
    _, codes = await _turn_on(c)
    async with app.state.sessions() as s, s.begin():
        await s.execute(update(User).values(accepted_notice_at=None))
    b = await client()
    await b.get("/dashboard?days=7")
    assert (await form_login(b, "ann")).headers["location"] == "/login/mfa"
    token = _csrf_of((await b.get("/login/mfa")).text)
    r = await b.post("/login/mfa", data={"code": codes[0], "csrf_token": token})
    assert r.headers["location"] == "/dashboard?days=7"
    assert (await b.get("/dashboard?days=7")).headers["location"] == "/notice"
    token = _csrf_of((await b.get("/notice")).text)
    assert (await b.post("/notice", data={"csrf_token": token})).headers["location"] == "/dashboard?days=7"


async def test_oidc_login_returns_to_the_page_too(sessions, cluster, git):
    app = await oidc_app(sessions, cluster, git, {"sub": "u1"})
    async with oidc_client(app) as c:
        await c.get("/tasks")
        assert (await c.get("/auth/callback")).headers["location"] == "/tasks"


@pytest.mark.parametrize("target", [None, "", "https://evil.example", "//evil.example", "/\\evil.example",
                                    "evil", "/a\nb", "/\t/evil.example", "/" + "x" * sessions.MAX_TARGET])
def test_only_paths_on_this_site_are_targets(target):
    assert sessions.safe_target(target) == "/"
    assert sessions.safe_target("/tasks/1?a=b") == "/tasks/1?a=b"


# The clock

async def test_a_small_step_back_of_the_clock_keeps_the_session(web, monkeypatch):
    client, *_ = web
    c = await client("ann")
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() - 5)
    assert (await c.get("/api/me")).status_code == 200
    monkeypatch.setattr(time, "time", lambda: real() - sessions.CLOCK_STEP_SECONDS - 60)
    assert (await c.get("/api/me")).status_code == 401


# Open logs

async def _stream_until_closed(c, task_id, act):
    """Opens the task's log, runs `act` after the first status, and waits for the end of the stream."""
    async with asyncio.timeout(10):
        # ASGITransport collects the whole response, so this returns once the stream ends.
        request = asyncio.create_task(c.get(f"/api/tasks/{task_id}/events"))
        await asyncio.sleep(0.5)
        assert not request.done()
        await act()
        return (await request).text


async def test_an_open_log_ends_with_the_session_or_token(web, monkeypatch):
    client, app, _ = web
    monkeypatch.setattr(api_routes, "STREAM_CHECK_SECONDS", 0)
    c = await client("ann", token=True)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    other = await client()
    await login(other, "ann")
    text = await _stream_until_closed(other, task["id"], lambda: c.post("/auth/logout", headers=csrf(c)))
    assert "event: status" in text and "event: end" not in text

    await login(c, "ann")
    script = await client()
    script.headers.update(await api_token(c))
    [t] = (await c.get("/api/me/tokens")).json()["tokens"]
    await _stream_until_closed(script, task["id"], lambda: c.delete(f"/api/me/tokens/{t['id']}", headers=csrf(c)))


async def test_shutdown_ends_open_logs(web):
    client, app, _ = web
    c = await client("ann", token=True)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()

    async def stop():
        app.state.stopping = lambda: True
    assert "event: status" in await _stream_until_closed(c, task["id"], stop)


def test_serve_bounds_the_shutdown_and_tells_open_logs(monkeypatch):
    from types import SimpleNamespace

    from taskpod import main
    from taskpod.git import app_setup
    from taskpod.k8s import cluster as cluster_mod
    seen = {}

    def run(self):
        seen["timeout"], seen["before"] = self.config.timeout_graceful_shutdown, app.state.stopping()
        self.started = self.should_exit = True
        seen["after"] = app.state.stopping()

    app = SimpleNamespace(state=SimpleNamespace())
    monkeypatch.setattr(uvicorn.Server, "run", run)
    monkeypatch.setattr(main, "create_app", lambda *a: app)
    monkeypatch.setattr(cli, "_settings", lambda: make_settings(
        session_secret="s" * 48, database_url="postgresql+asyncpg://x@127.0.0.1/x"))
    monkeypatch.setattr(cli.logs, "setup", lambda: None)
    monkeypatch.setattr(cluster_mod, "load_config", lambda: None)
    monkeypatch.setattr(cluster_mod, "Cluster", lambda *a: None)
    monkeypatch.setattr(app_setup, "AppProvider", lambda *a: None)
    cli.main(["serve"])
    assert seen == {"timeout": main.DRAIN_SECONDS, "before": False, "after": True}
    assert main.DRAIN_SECONDS + main.WORKER_STOP_SECONDS < 30  # the pod's termination grace period


async def test_the_worker_finishes_its_step_before_the_app_stops(sessions, cluster, git, monkeypatch):
    from taskpod.main import create_app
    started, steps = asyncio.Event(), []

    async def tick(self):
        async def step(name):
            started.set()
            await asyncio.sleep(0.3)
            steps.append(name)
        await self._guard("first", step)
        await self._guard("second", step)

    monkeypatch.setattr(Worker, "tick", tick)
    app = create_app(make_settings(session_secret="s" * 48), sessions, cluster, git, start_worker=True)
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(started.wait(), 5)
    assert steps == ["first"]


# Values the database cannot store, and what its errors log

async def test_nul_characters_and_huge_numbers_are_422(web):
    client, *_ = web
    c = await client("ann", token=True)
    for body in ({**TASK, "title": "a\0b"}, {**TASK, "prompt": "a\0b"}):
        r = await c.post("/api/tasks", json=body, headers=csrf(c))
        assert r.status_code == 422 and r.json()["code"] == "invalid_request"
    r = await c.post("/api/tasks/batch", json={"repos": ["a\0/b"], "title": "t", "prompt": "p"}, headers=csrf(c))
    assert r.status_code == 422
    r = await c.post("/tasks", data={**TASK, "prompt": "a\0b", "csrf_token": c.csrf})
    assert r.status_code == 422 and "NUL" in r.text
    big = 10**20
    for method, path in (("GET", f"/api/me/notifications?after={big}"), ("DELETE", "/api/me/accounts/99999999999"),
                         ("GET", f"/api/scopes/{uuid.uuid4()}/screenshots/{big}"),
                         ("GET", f"/scope/{uuid.uuid4()}/screenshots/{big}"),
                         ("POST", "/token/accounts/99999999999/delete")):
        assert (await c.request(method, path, headers=csrf(c))).status_code == 422, path
    assert (await c.get("/api/me/notifications?after=0")).status_code == 200
    assert (await c.delete("/api/me/accounts/7", headers=csrf(c))).status_code == 404


async def test_database_errors_do_not_log_values(sessions):
    with pytest.raises(DBAPIError) as exc:
        async with sessions() as s, s.begin():
            s.add(User(id=uuid.uuid4(), subject="x", email="a\0b", password_hash="$argon2id$secret-hash"))
    record = logging.LogRecord("t", logging.ERROR, "f", 1, "failed", None,
                               (type(exc.value), exc.value, exc.value.__traceback__))
    line = JsonFormatter().format(record)
    assert "INSERT INTO users" in json.loads(line)["exc"] and "secret-hash" not in line


@pytest.mark.parametrize("token", ["ghs_" + "a1B2" * 9, "ghs_1234567_eyJhbGciOi.eyJpc3MiOi_x.c2ln-bmF0dXJl"])
def test_both_formats_of_installation_tokens_are_masked(token):
    assert redact(f"token {token} end") == "token [REDACTED] end"


# Claude accounts

async def test_no_run_uses_the_extra_accounts_without_the_main_token(web, cluster, git):
    client, app, settings = web
    c = await client("ann", token=True)
    await c.post("/api/me/accounts", json={"token": SECOND, "label": "Second"}, headers=csrf(c))
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    await c.delete("/api/me/token", headers=csrf(c))
    page = (await c.get("/token")).text
    assert "Second" in page and "no task runs on the accounts" in page  # still listed, so it can be deleted
    worker = Worker(settings, app.state.sessions, cluster, git)
    await worker.tick()
    await worker.tick()
    after = (await c.get(f"/api/tasks/{task['id']}")).json()
    assert (after["status"], after["failure_reason"]) == ("failed", "no_token") and cluster.jobs == {}
    await c.put("/api/me/token", json={"token": CLAUDE_TOKEN}, headers=csrf(c))
    async with app.state.sessions() as s:
        assert [a.slot for a in await accounts.pool(s, (await get_user(app, "ann")).id)] == [1, 2]


async def test_two_accounts_added_at_once_keep_their_own_token(web, cluster, monkeypatch):
    client, app, _ = web
    c = await client("ann", token=True)
    write = cluster.write_user_secret

    async def slow(name, stored):
        await asyncio.sleep(0.1)
        await write(name, stored)
    monkeypatch.setattr(cluster, "write_user_secret", slow)
    tokens = {"one": SECOND, "two": "sk-ant-oat01-" + "X" * 60}
    rs = await asyncio.gather(*(c.post("/api/me/accounts", json={"token": t, "label": n}, headers=csrf(c))
                                for n, t in tokens.items()))
    assert [r.status_code for r in rs] == [201, 201]
    ann = await get_user(app, "ann")
    async with app.state.sessions() as s:
        extra = [a for a in await accounts.pool(s, ann.id) if a.slot != 1]
    assert {a.label for a in extra} == {"one", "two"}
    for a in extra:
        stored = cluster.user_secrets[accounts.secret_name(ann.id, a.slot)]
        assert vault.decrypt(KEY, ann.id, stored, accounts.purpose(a.slot)) == tokens[a.label]


async def test_a_failed_write_of_the_secret_saves_no_account(sessions, cluster, user, monkeypatch):
    async def fail(name, stored):
        raise RuntimeError("no cluster")
    monkeypatch.setattr(cluster, "write_user_secret", fail)
    with pytest.raises(RuntimeError):
        async with sessions() as s, s.begin():
            await accounts.add(s, cluster, KEY, await s.get(User, user.id), SECOND, "x",
                               at=datetime.now(timezone.utc), expires=True)
    async with sessions() as s:
        assert [a.slot for a in await accounts.saved(s, user.id)] == [1]


async def test_wrong_password_when_turning_off_mfa_is_slowed_down_too(web):
    client, *_ = web
    c = await client("ann")
    await _turn_on(c)
    form = {"password": "wrong password!", "code": "000000"}
    for _ in range(local.FREE_ATTEMPTS):
        assert (await c.post("/token/mfa/disable", data=form, headers=csrf(c))).status_code == 422
    assert (await c.post("/token/mfa/disable", data=form, headers=csrf(c))).status_code == 429


