"""The GitHub App created on the admin page (manifest flow), and running without one until then."""

import json
import re

import httpx
import pytest
from sqlalchemy import select

from conftest import CLAUDE_TOKEN, make_settings
from fakes import FakeGit
from taskpod import preflight
from taskpod.config import ConfigError, Settings
from taskpod.db.models import GitHubAppRow
from taskpod.git import app_setup
from taskpod.git.base import GitHostError
from taskpod.main import create_app
from test_web import SECRET, TASK, csrf, login, make_user

PEM = "-----BEGIN PRIVATE KEY-----\nnot-a-real-key\n-----END PRIVATE KEY-----\n"


def fake_factory(created: list):
    def factory(app_id, key, host, *, api_host):
        git = FakeGit()
        created.append((app_id, key, host, git))
        return git
    return factory


# Settings and the manifest

def test_app_settings_are_optional_but_go_together():
    env = {"TASKPOD_DATABASE_URL": "postgresql+asyncpg://x", "TASKPOD_MASTER_KEY": "k",
           "TASKPOD_ALLOWED_REPOS": "a/*", "TASKPOD_RUNNER_IMAGE": "r"}
    s = Settings.from_env(env)
    assert s.github_app_id == "" and s.github_app_private_key == ""
    with pytest.raises(ConfigError, match="go together"):
        Settings.from_env({**env, "TASKPOD_GITHUB_APP_ID": "5"})


def test_manifest_has_no_webhook_and_workflows_only_on_request():
    m = app_setup.manifest("https://taskpod.example.com/", "", workflows=False)
    assert m["name"] == "Taskpod taskpod.example.com" and m["public"] is False
    assert m["hook_attributes"]["active"] is False and m["default_events"] == []
    assert m["redirect_url"] == "https://taskpod.example.com/admin/github-app/callback"
    assert m["default_permissions"] == {"contents": "write", "pull_requests": "write", "checks": "read",
                                        "statuses": "read", "issues": "write", "actions": "read", "metadata": "read"}
    assert app_setup.manifest("https://x", "Mine", workflows=True)["default_permissions"]["workflows"] == "write"
    assert len(app_setup.manifest("https://x", "n" * 50, workflows=False)["name"]) == 34


def test_create_url_for_user_and_organization():
    assert app_setup.create_url("github.com", "", "st") == "https://github.com/settings/apps/new?state=st"
    assert app_setup.create_url("github.com", "acme-inc", "st") == \
        "https://github.com/organizations/acme-inc/settings/apps/new?state=st"
    with pytest.raises(app_setup.SetupError):
        app_setup.create_url("github.com", "../evil", "st")


def test_state_is_single_use():
    session: dict = {}
    state = app_setup.new_state(session)
    assert not app_setup.take_state(dict(session), "other")
    assert app_setup.take_state(session, state) and not app_setup.take_state(session, state)


async def test_convert_exchanges_the_code():
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/app-manifests/good/conversions":
            return httpx.Response(201, json={"id": 77, "slug": "my-taskpod", "pem": PEM, "owner": {"login": "acme"},
                                             "html_url": "https://github.com/apps/my-taskpod"})
        return httpx.Response(404, json={"message": "Not Found"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    got = await app_setup.convert("github.com", "good", client)
    assert got == {"app_id": "77", "slug": "my-taskpod", "html_url": "https://github.com/apps/my-taskpod",
                   "owner": "acme", "pem": PEM}
    assert calls[0].method == "POST" and "authorization" not in calls[0].headers
    with pytest.raises(app_setup.SetupError, match="HTTP 404"):
        await app_setup.convert("github.com", "used", client)
    with pytest.raises(app_setup.SetupError, match="no valid code"):
        await app_setup.convert("github.com", "../x", client)


# The provider

async def test_values_win_and_no_app_raises_a_clear_error(sessions):
    created = []
    from_values = app_setup.AppProvider(make_settings(), sessions, factory=fake_factory(created))
    assert from_values.configured and from_values.from_values and created[0][0] == "1"

    none = app_setup.AppProvider(make_settings(github_app_id="", github_app_private_key=""), sessions,
                                 factory=fake_factory(created))
    assert not none.configured
    with pytest.raises(GitHostError, match="not set up yet"):
        await none.sandbox_token("acme/shop")


async def test_saved_app_is_encrypted_and_picked_up_by_other_processes(sessions):
    settings = make_settings(github_app_id="", github_app_private_key="")
    created = []
    web = app_setup.AppProvider(settings, sessions, factory=fake_factory(created))
    worker = app_setup.AppProvider(settings, sessions, factory=fake_factory(created))
    assert not await worker.load(force=True)
    async with sessions() as s, s.begin():
        await web.save(s, app_id="77", slug="my-taskpod", html_url="https://github.com/apps/my-taskpod",
                       owner="acme", pem=PEM, user_id=None)
    assert web.configured and web.stored.slug == "my-taskpod" and created[-1][:2] == ("77", PEM)
    async with sessions() as s:
        row = (await s.execute(select(GitHubAppRow))).scalar_one()
    assert PEM not in row.private_key and "not-a-real-key" not in row.private_key

    assert await worker.load(force=True) and created[-1][:2] == ("77", PEM)
    assert (await worker.sandbox_token("acme/shop")).startswith("ghs_")


async def test_preflight_names_the_missing_app(monkeypatch, sessions):
    monkeypatch.setattr(preflight, "run", lambda phase, env=None: {"ok": True, "phase": phase, "checks": []})
    settings = make_settings(github_app_id="", github_app_private_key="")
    git = app_setup.AppProvider(settings, sessions, factory=fake_factory([]))
    report = await preflight.run_async("full", git=git, settings=settings)
    assert [(c["name"], c["status"]) for c in report["checks"]] == [("github_app", "warn")]


# Pages

@pytest.fixture
async def setup_web(sessions, cluster):
    settings = make_settings(session_secret=SECRET, github_app_id="", github_app_private_key="",
                             public_url="https://taskpod.example.com")
    created = []
    git = app_setup.AppProvider(settings, sessions, factory=fake_factory(created))
    app = create_app(settings, sessions, cluster, git, start_worker=False)
    conversions = []

    def github(request):
        conversions.append(request)
        return httpx.Response(201, json={"id": 77, "slug": "my-taskpod", "pem": PEM, "owner": {"login": "acme"},
                                         "html_url": "https://github.com/apps/my-taskpod"})
    app.state.github_http = httpx.AsyncClient(transport=httpx.MockTransport(github))
    clients = []

    async def client(name, *, admin=False):
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver")
        clients.append(c)
        await make_user(sessions, name, admin=admin)
        await login(c, name)
        await c.post("/api/me/accept-notice", headers=csrf(c))
        return c

    yield client, app, git, created, conversions
    for c in clients:
        await c.aclose()
    await app.state.github_http.aclose()


async def test_create_the_app_from_the_admin_page(setup_web):
    client, app, git, created, conversions = setup_web
    admin = await client("root", admin=True)
    page = (await admin.get("/admin")).text
    assert "Create GitHub App" in page and "no GitHub App yet" in page

    r = await admin.post("/admin/github-app", data={"csrf_token": admin.csrf, "owner": "acme", "name": ""})
    assert r.status_code == 200
    action = re.search(r'<form method="post" action="([^"]+)">', r.text).group(1).replace("&amp;", "&")
    assert action.startswith("https://github.com/organizations/acme/settings/apps/new?state=")
    state = action.split("state=", 1)[1]
    manifest = json.loads(re.search(r'name="manifest" value="([^"]+)"', r.text).group(1).replace("&#34;", '"')
                          .replace("&quot;", '"'))
    assert manifest["redirect_url"] == "https://taskpod.example.com/admin/github-app/callback"
    assert "workflows" not in manifest["default_permissions"]

    bad = await admin.get("/admin/github-app/callback", params={"code": "abc", "state": "forged"})
    assert bad.status_code == 400 and not conversions
    # The state was used up by the failed attempt: start again.
    r = await admin.post("/admin/github-app", data={"csrf_token": admin.csrf})
    state = re.search(r"state=([A-Za-z0-9_-]+)", r.text).group(1)
    ok = await admin.get("/admin/github-app/callback", params={"code": "abc", "state": state})
    assert ok.status_code == 303 and ok.headers["location"] == "/admin?app_created=1#github-app"
    assert conversions[0].url.path == "/app-manifests/abc/conversions"
    assert git.configured and created[-1][:2] == ("77", PEM)

    page = (await admin.get("/admin?app_created=1")).text
    assert "my-taskpod" in page and "The GitHub App was created" in page and "Create GitHub App" not in page
    assert "no GitHub App yet" not in page
    again = await admin.post("/admin/github-app", data={"csrf_token": admin.csrf})
    assert again.status_code == 409


async def test_only_admins_and_never_twice(setup_web):
    client, *_ = setup_web
    ann = await client("ann")
    assert (await ann.post("/admin/github-app", data={"csrf_token": ann.csrf})).status_code == 403
    assert (await ann.get("/admin/github-app/callback", params={"code": "a", "state": "b"})).status_code == 403
    assert "no GitHub App yet" in (await ann.get("/")).text
    assert (await ann.put("/api/me/token", json={"token": CLAUDE_TOKEN}, headers=csrf(ann))).status_code == 200
    r = await ann.post("/api/tasks", json=TASK, headers=csrf(ann))
    assert r.status_code == 409 and r.json()["code"] == "no_github_app"
    r = await ann.post("/api/scopes", json={"repo": "acme/shop", "message": "Plan it"}, headers=csrf(ann))
    assert r.status_code == 409 and r.json()["code"] == "no_github_app"
