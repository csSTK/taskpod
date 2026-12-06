"""Jira intake (BUILD_SPEC 15.4) against a mocked Jira Cloud REST API v3."""

import json
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import select, update

import test_web
from conftest import make_settings
from taskpod import jira
from taskpod.config import ConfigError, Settings
from taskpod.db.models import IntakeRecord, Task, User
from taskpod.jira import JiraClient, JiraIntake
from taskpod.worker import pr_body
from test_web import csrf

web = test_web.web
BASE = "https://acme.atlassian.net"
REPO = "acme/shop"


def adf(text):
    return {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}]}


class FakeJira:
    """Serves search, changelog and comments; records requests and posted comments."""

    def __init__(self):
        self.issues = {}  # key -> fields
        self.changelogs = {}  # key -> values
        self.comments = {}  # key -> comments
        self.posted = []  # (key, ADF body)
        self.requests = []
        self.search_status = 200

    def add(self, key, *, summary="Fix invoice date", description="The date is wrong.", updated="2026-12-06T10:00:00.000+0000",
            labeller="acc-alice", email=None, event_id="100", reporter="acc-rep"):
        self.issues[key] = {"summary": summary, "description": adf(description), "project": {"key": key.split("-")[0]},
                            "updated": updated, "reporter": {"accountId": reporter}}
        self.changelogs[key] = [] if labeller is None else [
            {"id": "1", "author": {"accountId": "x"}, "items": [{"field": "status", "fromString": "A", "toString": "B"}]},
            {"id": event_id, "author": {"accountId": labeller, "emailAddress": email, "displayName": "Alice"},
             "items": [{"field": "labels", "fromString": "backend", "toString": "backend taskpod"}]}]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        assert request.headers["authorization"].startswith("Basic ")
        if path == "/rest/api/3/search/jql":
            if self.search_status != 200:
                return httpx.Response(self.search_status, json={"errorMessages": ["The value 'X' does not exist."]})
            return httpx.Response(200, json={"isLast": True, "issues": [
                {"key": k, "fields": f} for k, f in self.issues.items()]})
        if path.endswith("/changelog"):
            key = path.split("/")[5]
            return httpx.Response(200, json={"isLast": True, "startAt": 0, "values": self.changelogs[key]})
        if path.endswith("/comment") and request.method == "GET":
            key = path.split("/")[5]
            return httpx.Response(200, json={"comments": self.comments.get(key, [])})
        if path.endswith("/comment") and request.method == "POST":
            self.posted.append((path.split("/")[5], json.loads(request.content)["body"]))
            return httpx.Response(201, json={})
        raise AssertionError(path)

    def client(self):
        return JiraClient(BASE, "bot@acme.test", "secret-token", transport=httpx.MockTransport(self))


def settings(**kw):
    base = dict(allowed_repos=(REPO,), jira_url=BASE, jira_email="bot@acme.test", jira_api_token="secret-token",
                jira_projects={"SHOP": REPO}, public_url="https://taskpod.example")
    return make_settings(**{**base, **kw})


async def ready(sessions, user, account="acc-alice", email=""):
    async with sessions() as s, s.begin():
        await s.execute(update(User).where(User.id == user.id).values(
            jira_account=account, email=email, accepted_notice_at=datetime.now(timezone.utc)))


async def tasks(sessions):
    async with sessions() as s:
        return list((await s.execute(select(Task))).scalars())


def text_of(body):
    return jira.adf_text(body)


async def test_labelled_jira_issue_becomes_a_task(sessions, user, git):
    await ready(sessions, user)
    fj = FakeJira()
    fj.add("SHOP-142")
    fj.comments["SHOP-142"] = [
        {"author": {"displayName": "Bob"}, "body": adf("Also the PDF."), "created": "2026-12-05T09:00:00.000+0000"},
        {"author": {"displayName": "Taskpod bot"}, "body": adf("[Taskpod] Taskpod started a task: x"), "created": "2026-12-05"}]
    git.default_branches[REPO] = "dev"
    it = JiraIntake(settings(), sessions, git, fj.client())

    assert await it.poll() == 1
    [task] = await tasks(sessions)
    assert (task.user_id, task.repo, task.base_branch, task.ticket_key) == (user.id, REPO, "dev", "SHOP-142")
    assert task.title == "Fix invoice date"
    assert (task.source, task.source_ref, task.source_url) == ("jira_issue", "SHOP-142", f"{BASE}/browse/SHOP-142")
    assert "The date is wrong." in task.prompt and "**Bob**" in task.prompt and "Also the PDF." in task.prompt
    assert "[Taskpod]" not in task.prompt
    assert f"Jira: [SHOP-142]({BASE}/browse/SHOP-142)" in pr_body(task, user)
    [(key, body)] = fj.posted
    assert key == "SHOP-142" and f"https://taskpod.example/tasks/{task.id}" in text_of(body)

    # The search is bounded by the mapped projects, as the API requires.
    search = next(r for r in fj.requests if r.url.path == "/rest/api/3/search/jql")
    assert search.url.params["jql"].startswith('project in ("SHOP") AND labels = "taskpod"')
    # Polling again: nothing new, and an unchanged issue's changelog is not read again.
    n = len(fj.requests)
    assert await it.poll() == 0
    assert [r.url.path for r in fj.requests[n:]] == ["/rest/api/3/search/jql"]
    assert len(await tasks(sessions)) == 1


async def test_label_from_creation_uses_the_reporter(sessions, user, git):
    await ready(sessions, user, account="acc-rep")
    fj = FakeJira()
    fj.add("SHOP-1", labeller=None, reporter="acc-rep")
    assert await JiraIntake(settings(), sessions, git, fj.client()).poll() == 1
    async with sessions() as s:
        [r] = (await s.execute(select(IntakeRecord))).scalars().all()
    assert r.key == "SHOP-1@created"


async def test_email_match_and_unlinked(sessions, user, git):
    fj = FakeJira()
    fj.add("SHOP-2", labeller="acc-unknown", email="Alice@Acme.test")
    await ready(sessions, user, account=None, email="alice@acme.test")
    assert await JiraIntake(settings(), sessions, git, fj.client()).poll() == 1  # login email, nothing linked

    fj2 = FakeJira()
    fj2.add("SHOP-3", labeller="acc-stranger")
    assert await JiraIntake(settings(), sessions, git, fj2.client()).poll() == 0
    assert "no Taskpod user has linked that Jira account" in text_of(fj2.posted[0][1])


async def test_unmapped_project_and_errors(sessions, user, git):
    await ready(sessions, user)
    fj = FakeJira()
    fj.add("OTHER-1")
    assert await JiraIntake(settings(), sessions, git, fj.client()).poll() == 0
    fj.search_status = 400
    assert await JiraIntake(settings(), sessions, git, fj.client()).poll() == 0
    assert "HTTP 400" in jira.STATUS["errors"][0] and "does not exist" in jira.STATUS["errors"][0]
    assert "secret-token" not in json.dumps(jira.STATUS["errors"])


def test_adf_text():
    doc = {"type": "doc", "content": [
        {"type": "heading", "attrs": {"level": 2}, "content": [{"type": "text", "text": "Steps"}]},
        {"type": "orderedList", "content": [
            {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Open"}]}]},
            {"type": "listItem", "content": [{"type": "paragraph", "content": [
                {"type": "text", "text": "Ask "}, {"type": "mention", "attrs": {"text": "@Bob"}}]}]}]},
        {"type": "codeBlock", "attrs": {"language": "sql"}, "content": [{"type": "text", "text": "select 1"}]},
        {"type": "paragraph", "content": [{"type": "text", "text": "a"}, {"type": "hardBreak"}, {"type": "text", "text": "b"}]}]}
    assert jira.adf_text(doc) == "## Steps\n\n1. Open\n2. Ask @Bob\n\n```sql\nselect 1\n```\n\na\nb\n\n"


def test_parse_account():
    assert jira.parse_account("") is None
    assert jira.parse_account("https://acme.atlassian.net/jira/people/712020:abc-def-123") == "712020:abc-def-123"
    assert jira.parse_account(" Alice@Acme.test ") == "alice@acme.test"
    assert jira.parse_account("5b10ac8d82e05b22cc7d4ef5") == "5b10ac8d82e05b22cc7d4ef5"
    with pytest.raises(ValueError):
        jira.parse_account("not an id!")


def test_config():
    env = {"TASKPOD_DATABASE_URL": "x", "TASKPOD_MASTER_KEY": "x", "TASKPOD_ALLOWED_REPOS": "acme/*",
           "TASKPOD_RUNNER_IMAGE": "r"}
    s = Settings.from_env({**env, "TASKPOD_JIRA_URL": "https://acme.atlassian.net/", "TASKPOD_JIRA_EMAIL": "a@b.c",
                           "TASKPOD_JIRA_API_TOKEN": "t", "TASKPOD_JIRA_PROJECTS": '{"SHOP": "acme/shop"}'})
    assert s.jira_enabled and s.jira_url == "https://acme.atlassian.net" and s.jira_label == "taskpod"
    assert not Settings.from_env(env).jira_enabled
    with pytest.raises(ConfigError):
        Settings.from_env({**env, "TASKPOD_JIRA_URL": "http://acme.atlassian.net"})
    with pytest.raises(ConfigError):
        Settings.from_env({**env, "TASKPOD_JIRA_PROJECTS": '{"shop": "acme/shop"}'})


async def test_link_jira_account(web):
    client, _, _ = web
    a = await client("ann")
    b = await client("ben")
    r = await a.put("/api/me/jira", json={"account": "https://x.atlassian.net/jira/people/712020:aaa-bbb"}, headers=csrf(a))
    assert r.status_code == 200 and r.json()["jira_account"] == "712020:aaa-bbb"
    r = await b.put("/api/me/jira", json={"account": "712020:aaa-bbb"}, headers=csrf(b))
    assert r.status_code == 409
    r = await b.put("/api/me/jira", json={"account": "??"}, headers=csrf(b))
    assert r.status_code == 422 and r.json()["code"] == "invalid_jira_account"


async def test_pages_with_jira_on(sessions, cluster, git):
    app, _ = test_web.app_for(sessions, cluster, git, allowed_repos=(REPO,), jira_url=BASE, jira_email="b@acme.test",
                              jira_api_token="t", jira_projects={"SHOP": REPO})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
        await test_web.make_user(sessions, "root", admin=True)
        await test_web.login(c, "root")
        await c.post("/api/me/accept-notice", headers=csrf(c))
        admin = await c.get("/admin")
        assert admin.status_code == 200 and "<code>SHOP</code> → acme/shop" in admin.text
        token = await c.get("/token")
        assert "Jira account" in token.text and "GitHub account" not in token.text
        r = await c.post("/token/jira", data={"account": "712020:zz-yy", "csrf_token": c.csrf})
        assert r.status_code == 303 and "712020:zz-yy" in (await c.get("/token")).text
