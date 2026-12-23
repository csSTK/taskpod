"""Jira intake (BUILD_SPEC 15.4) against a mocked Jira Cloud REST API v3."""

import json
import re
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
LABELLED = "2026-12-06T10:00:00.000+0000"


def adf(text):
    return {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}]}


class FakeJira:
    """Serves search, changelog and comments; records requests and posted comments."""

    def __init__(self):
        self.issues = {}  # key -> fields
        self.ids = {}  # key -> numeric issue id
        self.changelogs = {}  # key -> values
        self.comments = {}  # key -> comments
        self.posted = []  # (key, ADF body)
        self.requests = []
        self.search_status = 200
        self.texts = {}  # key -> the issue's fields where they differ from the search's
        self.page = 100  # most changelog entries per answer
        self.on_text = None  # called when an issue's text was read
        self.changelog_cut = False

    def add(self, key, *, summary="Fix invoice date", description="The date is wrong.", updated="2026-12-06T10:00:00.000+0000",
            labeller="acc-alice", email=None, event_id=None, creator="acc-creator"):
        event_id = event_id or "100" + key.split("-")[1]
        self.texts.pop(key, None)
        self.issues[key] = {"summary": summary, "description": adf(description), "project": {"key": key.split("-")[0]},
                            "updated": updated, "creator": {"accountId": creator}, "reporter": {"accountId": "acc-rep"}}
        self.ids.setdefault(key, str(10_000 + len(self.ids)))
        self.changelogs[key] = [] if labeller is None else [
            {"id": "1", "created": LABELLED, "author": {"accountId": "x"}, "items": [{"field": "status", "fromString": "A", "toString": "B"}]},
            {"id": event_id, "created": LABELLED, "author": {"accountId": labeller, "emailAddress": email, "displayName": "Alice"},
             "items": [{"field": "labels", "fromString": "backend", "toString": "backend taskpod"}]}]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        assert request.headers["authorization"].startswith("Basic ")
        if path == "/rest/api/3/search/jql":
            if self.search_status != 200:
                return httpx.Response(self.search_status, json={"errorMessages": ["The value 'X' does not exist."]})
            return httpx.Response(200, content=json.dumps({"isLast": True, "issues": [
                {"id": self.ids[k], "key": k, "fields": f} for k, f in self.issues.items()]}))
        if path.endswith("/changelog"):
            key = path.split("/")[5]
            start, values = int(request.url.params["startAt"]), self.changelogs[key]
            page = [] if self.changelog_cut else values[start:start + self.page]
            return httpx.Response(200, json={"isLast": not self.changelog_cut and start + len(page) >= len(values),
                                             "startAt": start, "total": len(values), "values": page})
        if path.count("/") == 5:
            key = path.split("/")[5]
            answer = httpx.Response(200, content=json.dumps(
                {"key": key, "fields": self.texts.get(key) or self.issues[key]}))
            if self.on_text:
                self.on_text()
            return answer
        if path.endswith("/comment") and request.method == "GET":
            key = path.split("/")[5]
            found = sorted(self.comments.get(key, []), key=lambda c: c["created"],
                           reverse=request.url.params["orderBy"].startswith("-"))
            start = int(request.url.params["startAt"])
            return httpx.Response(200, json={"startAt": start, "total": len(found), "comments":
                                             found[start:start + int(request.url.params["maxResults"])]})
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
        {"author": {"displayName": "Alice", "accountId": "acc-alice"}, "body": adf("Also the PDF."), "created": "2026-12-05T09:00:00.000+0000"},
        {"author": {"displayName": "Taskpod bot"}, "body": adf("[Taskpod] Taskpod started a task: x"), "created": "2026-12-05"}]
    git.default_branches[REPO] = "dev"
    it = JiraIntake(settings(), sessions, git, fj.client())

    assert await it.poll() == 1
    [task] = await tasks(sessions)
    assert (task.user_id, task.repo, task.base_branch, task.ticket_key) == (user.id, REPO, "dev", "SHOP-142")
    assert task.title == "Fix invoice date"
    assert (task.source, task.source_ref, task.source_url) == ("jira_issue", "SHOP-142", f"{BASE}/browse/SHOP-142")
    assert "The date is wrong." in task.prompt and "**Alice**" in task.prompt and "Also the PDF." in task.prompt
    assert "[Taskpod]" not in task.prompt and "left out" not in task.prompt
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


async def test_label_from_creation_uses_the_creator(sessions, user, git):
    await ready(sessions, user, account="acc-creator")
    fj = FakeJira()
    fj.add("SHOP-1", labeller=None)
    assert await JiraIntake(settings(), sessions, git, fj.client()).poll() == 1
    search = next(r for r in fj.requests if r.url.path == "/rest/api/3/search/jql")
    assert "creator" in search.url.params["fields"].split(",")
    async with sessions() as s:
        [r] = (await s.execute(select(IntakeRecord))).scalars().all()
    assert r.key == "jira:10000@created"


async def test_label_from_creation_never_uses_the_reporter(sessions, user, git):
    await ready(sessions, user, account="acc-rep")
    fj = FakeJira()
    fj.add("SHOP-1", labeller=None)
    assert await JiraIntake(settings(), sessions, git, fj.client()).poll() == 0
    assert await tasks(sessions) == [] and "no Taskpod user has linked" in text_of(fj.posted[0][1])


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


# Whose label it was, and once per label event

def history(id_, field, before, after, *, author="acc-alice", created="2026-12-06T10:00:00.000+0000"):
    return {"id": id_, "created": created, "author": {"accountId": author},
            "items": [{"field": field, "fromString": before, "toString": after}]}


@pytest.mark.parametrize("log, expected", [
    ([history("5", "labels", "backend", "backend TaskPod")], "acc-alice"),  # JQL finds it in any case
    ([history("5", "labels", "taskpod", "taskpod backend")], "acc-creator"),  # created with it, changed later
    ([history("5", "labels", "", "backend")], None),  # the label is there, but nothing says since when
])
async def test_label_actor(log, expected):
    fj = FakeJira()
    fj.add("SHOP-1", labeller=None)
    fj.changelogs["SHOP-1"] = log
    client = fj.client()
    [issue] = await client.search(["SHOP"], "taskpod")
    actor = await client.label_actor(issue, "taskpod")
    assert (actor and actor.account_id) == expected


async def add_record(sessions, key, at=None):
    async with sessions() as s, s.begin():
        s.add(IntakeRecord(source="jira_issue", key=key, ref=key.split("@")[0], actor="a", outcome="created",
                           at=at or datetime.now(timezone.utc)))


async def test_moved_issue_is_not_started_again(sessions, user, git):
    await ready(sessions, user)
    fj = FakeJira()
    fj.add("SHOP-1", event_id="77")
    assert await JiraIntake(settings(), sessions, git, fj.client()).poll() == 1
    moved = FakeJira()
    moved.ids = {"WEB-9": fj.ids["SHOP-1"]}
    moved.add("WEB-9", event_id="77")
    st = settings(jira_projects={"WEB": REPO})
    assert await JiraIntake(st, sessions, git, moved.client()).poll() == 0
    assert len(await tasks(sessions)) == 1


async def test_records_of_earlier_versions_count(sessions, user, git):
    await ready(sessions, user)
    fj = FakeJira()
    fj.add("WEB-1", event_id="77")
    await add_record(sessions, "SHOP-1@77")  # handled before it moved
    fj.add("WEB-2", labeller=None, creator="acc-alice")
    fj.changelogs["WEB-2"] = [history("80", "Key", "SHOP-2", "WEB-2")]
    await add_record(sessions, "SHOP-2@created")
    fj.add("WEB-3")  # its label in another case was recorded as `created`
    fj.changelogs["WEB-3"] = [history("90", "labels", "", "Taskpod")]
    await add_record(sessions, "WEB-3@created")
    it = JiraIntake(settings(jira_projects={"WEB": REPO}), sessions, git, fj.client())
    assert await it.poll() == 0 and await tasks(sessions) == []
    # Labelled again since: a new request.
    fj.changelogs["WEB-3"].append(history("91", "labels", "", "taskpod", created="2099-01-01T10:00:00.000+0000"))
    fj.issues["WEB-3"]["updated"] = "2099-01-01T10:00:00.000+0000"
    assert await it.poll() == 1


async def test_long_threads_keep_the_newest_comments(sessions, user, git):
    await ready(sessions, user)
    fj = FakeJira()
    fj.add("SHOP-5")
    fj.comments["SHOP-5"] = [{"author": {"displayName": "Alice", "accountId": "acc-alice"}, "body": adf(f"comment-{i:03d}"),
                              "created": f"2026-12-01T{i // 60:02d}:{i % 60:02d}:00.000+0000"} for i in range(140)]
    assert await JiraIntake(settings(), sessions, git, fj.client()).poll() == 1
    [task] = await tasks(sessions)
    assert "comment-109" not in task.prompt
    assert task.prompt.index("comment-110") < task.prompt.index("comment-139")


async def test_only_comments_of_the_labeller_and_taskpod_users(sessions, user, git):
    await ready(sessions, user)
    for name, values in {"linked": {"jira_account": "acc-linked"}, "mail": {"email": "Mail@acme.test"},
                         "gone": {"jira_account": "acc-gone", "disabled_at": datetime.now(timezone.utc)}}.items():
        await test_web.make_user(sessions, name)
        async with sessions() as s, s.begin():
            await s.execute(update(User).where(User.subject.like(f"%{name}")).values(**values))
    fj = FakeJira()
    fj.add("SHOP-6")
    authors = [{"accountId": "acc-alice"}, {"accountId": "acc-linked"},
               {"accountId": "acc-mail", "emailAddress": "mail@acme.test"}, {"accountId": "acc-gone"}, {}]
    authors += [{"accountId": f"customer-{i}", "displayName": "Alice"} for i in range(120)]  # more than a page
    fj.comments["SHOP-6"] = [{"author": a, "body": adf(f"text-{i:03d}"),
                              "created": f"2026-12-01T{i // 60:02d}:{i % 60:02d}:00.000+0000"}
                             for i, a in enumerate(authors)]
    assert await JiraIntake(settings(), sessions, git, fj.client()).poll() == 1
    [task] = await tasks(sessions)
    assert re.findall(r"text-\d+", task.prompt) == ["text-000", "text-001", "text-002"]
    assert "122 comments on the issue left out" in task.prompt


async def test_one_broken_issue_does_not_stop_the_others(sessions, user, git):
    await ready(sessions, user)
    fj = FakeJira()
    fj.add("SHOP-1")
    fj.changelogs["SHOP-1"] = ["not an object"]
    fj.add("SHOP-2", summary="Null \x00 and \ud800")
    assert await JiraIntake(settings(), sessions, git, fj.client()).poll() == 1
    assert jira.STATUS["errors"] == ["SHOP-1: unexpected error (AttributeError)"]
    assert (await tasks(sessions))[0].title == "Null  and ?"


# Text edited after the label

def edit(author, created, field="description"):
    return history("900", field, "a", "b", author=author, created=created)


BEFORE, AFTER = "2026-12-06T09:59:59.999+0000", "2026-12-06T10:00:01.000+0000"


@pytest.mark.parametrize("entry, starts", [
    (edit("acc-mallory", BEFORE), True),
    (edit("acc-alice", AFTER), True),
    (edit("acc-mallory", AFTER, "assignee"), True),
    (edit("acc-mallory", AFTER), False),
    (edit("acc-mallory", LABELLED, "summary"), False),
    (edit(None, AFTER), False),
    ({**edit("acc-mallory", AFTER), "created": None}, False),
])
async def test_edits_after_the_label(sessions, user, git, entry, starts):
    await ready(sessions, user)
    fj = FakeJira()
    fj.add("SHOP-1")
    fj.changelogs["SHOP-1"].append(entry)
    fj.page = 1  # every entry on a page of its own
    assert await JiraIntake(settings(), sessions, git, fj.client()).poll() == int(starts)
    assert len(await tasks(sessions)) == int(starts)
    assert ("was edited after the label was added" in text_of(fj.posted[0][1])) is not starts


async def test_labelling_an_edited_issue_again_starts_it(sessions, user, git):
    await ready(sessions, user)
    fj = FakeJira()
    fj.add("SHOP-1")
    fj.changelogs["SHOP-1"].append(edit("acc-mallory", AFTER))
    it = JiraIntake(settings(), sessions, git, fj.client())
    assert await it.poll() == 0
    fj.changelogs["SHOP-1"].append(history("901", "labels", "", "taskpod", created="2026-12-06T11:00:00.000+0000"))
    fj.issues["SHOP-1"]["updated"] = "2026-12-06T11:00:00.000+0000"
    assert await it.poll() == 1


@pytest.mark.parametrize("author, starts", [("acc-creator", True), ("acc-mallory", False)])
async def test_edits_of_an_issue_created_with_the_label(sessions, user, git, author, starts):
    await ready(sessions, user, account="acc-creator")
    fj = FakeJira()
    fj.add("SHOP-1", labeller=None)
    fj.changelogs["SHOP-1"] = [edit(author, BEFORE)]
    assert await JiraIntake(settings(), sessions, git, fj.client()).poll() == int(starts)
    assert ("was edited after the issue was created" in text_of(fj.posted[0][1])) is not starts


async def test_an_edit_while_the_text_is_read_is_found(sessions, user, git):
    await ready(sessions, user)
    fj = FakeJira()
    fj.add("SHOP-1")
    fj.on_text = lambda: fj.changelogs["SHOP-1"].append(edit("acc-mallory", AFTER))
    assert await JiraIntake(settings(), sessions, git, fj.client()).poll() == 0
    assert await tasks(sessions) == []


async def test_the_prompt_has_the_issues_text_not_the_search_index(sessions, user, git):
    await ready(sessions, user)
    fj = FakeJira()
    fj.add("SHOP-1", description="Old text.")
    fj.texts["SHOP-1"] = {"summary": "New title", "description": adf("New text.")}
    assert await JiraIntake(settings(), sessions, git, fj.client()).poll() == 1
    [task] = await tasks(sessions)
    assert task.title == "New title" and "New text." in task.prompt and "Old text." not in task.prompt


async def test_an_incomplete_history_is_tried_again(sessions, user, git):
    await ready(sessions, user)
    fj = FakeJira()
    fj.add("SHOP-1")
    fj.on_text = lambda: setattr(fj, "changelog_cut", True)
    it = JiraIntake(settings(), sessions, git, fj.client())
    assert await it.poll() == 0 and fj.posted == []
    assert "whole history" in jira.STATUS["errors"][0]
    fj.on_text, fj.changelog_cut = None, False
    assert await it.poll() == 1
