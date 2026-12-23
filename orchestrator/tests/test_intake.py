"""Issue intake (BUILD_SPEC 15.4): labelled issues become tasks of the labeller's linked user."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

import test_web
from conftest import make_settings
from taskpod import intake as intake_mod
from taskpod.db.models import IntakeRecord, Task, User
from taskpod.git.base import Feedback
from taskpod.intake import Intake
from taskpod.worker import pr_body
from test_web import csrf

web = test_web.web  # the shared app fixture
REPO = "acme/shop"


def settings(**kw):
    base = dict(allowed_repos=(REPO,), intake_label="taskpod", public_url="https://taskpod.example")
    return make_settings(**{**base, **kw})


async def link(sessions, user, login="alice-gh", *, notice=True):
    async with sessions() as s, s.begin():
        u = await s.get(User, user.id)
        u.github_login = login
        if notice:
            u.accepted_notice_at = datetime.now(timezone.utc)


async def tasks(sessions) -> list[Task]:
    async with sessions() as s:
        return list((await s.execute(select(Task).order_by(Task.created_at))).scalars())


async def records(sessions) -> list[IntakeRecord]:
    async with sessions() as s:
        return list((await s.execute(select(IntakeRecord).order_by(IntakeRecord.id))).scalars())


async def test_labelled_issue_becomes_a_task_of_the_labeller(sessions, user, git):
    await link(sessions, user)
    git.add_issue(REPO, 12, title="Footer shows 2025", body="Should show the current year.", actor="Alice-GH")
    git.default_branches[REPO] = "dev"
    git.issue_comment_list[(REPO, 12)] = [
        Feedback(kind="comment", author="bob", body="Also on the invoice page.", at=datetime(2026, 12, 1, tzinfo=timezone.utc))]
    it = Intake(settings(), sessions, git)

    assert await it.poll() == 1
    [task] = await tasks(sessions)
    assert task.user_id == user.id
    assert (task.title, task.repo, task.base_branch) == ("Footer shows 2025", REPO, "dev")
    assert (task.source, task.source_ref, task.source_url) == ("github_issue", f"{REPO}#12",
                                                                f"https://github.com/{REPO}/issues/12")
    assert "Should show the current year." in task.prompt
    assert "@bob" in task.prompt and "Also on the invoice page." in task.prompt
    assert "handed to Taskpod by @Alice-GH" in task.prompt
    [(_, n, body)] = git.issue_comments_made
    assert n == 12 and f"https://taskpod.example/tasks/{task.id}" in body
    assert "Closes #12" in pr_body(task, user)

    # The next poll changes nothing: same label event, and an unchanged issue is not even re-read.
    lookups = git.label_lookups
    assert await it.poll() == 0
    assert git.label_lookups == lookups
    assert len(await tasks(sessions)) == 1
    # A restarted worker (no cache) still finds the recorded label event.
    assert await Intake(settings(), sessions, git).poll() == 0
    assert len(await tasks(sessions)) == 1


async def test_labelling_again_starts_a_new_task(sessions, user, git):
    await link(sessions, user)
    git.add_issue(REPO, 3, event_id=1)
    it = Intake(settings(), sessions, git)
    await it.poll()
    git.add_issue(REPO, 3, event_id=2, updated_at=datetime.now(timezone.utc) + timedelta(seconds=5))
    assert await it.poll() == 1
    assert len(await tasks(sessions)) == 2


async def test_unlinked_labeller_gets_a_comment_and_no_task(sessions, user, git):
    git.add_issue(REPO, 5, actor="stranger")
    assert await Intake(settings(), sessions, git).poll() == 0
    assert await tasks(sessions) == []
    [r] = await records(sessions)
    assert (r.outcome, r.actor, r.task_id) == ("unlinked", "stranger", None)
    [(_, _, body)] = git.issue_comments_made
    assert "no Taskpod user has linked the GitHub account `stranger`" in body


async def test_user_without_token_or_notice(sessions, user, git):
    await link(sessions, user, notice=False)
    git.add_issue(REPO, 6)
    await Intake(settings(), sessions, git).poll()
    assert "accept the usage notice" in git.issue_comments_made[0][2]

    async with sessions() as s, s.begin():
        await s.execute(update(User).where(User.id == user.id).values(
            accepted_notice_at=datetime.now(timezone.utc), has_token=False))
    git.add_issue(REPO, 7)
    await Intake(settings(), sessions, git).poll()
    assert "save your Claude token" in git.issue_comments_made[1][2]
    assert await tasks(sessions) == []
    assert [r.outcome for r in await records(sessions)] == ["not_ready", "not_ready"]


async def test_read_only_issues_permission_still_creates_tasks(sessions, user, git):
    await link(sessions, user)
    git.issues_write = False
    git.add_issue(REPO, 8)
    assert await Intake(settings(), sessions, git).poll() == 1


async def test_errors_and_disallowed_repos(sessions, user, git):
    await link(sessions, user)
    git.issues_forbidden.add(REPO)
    assert await Intake(settings(), sessions, git).poll() == 0
    assert "acme/shop" in intake_mod.STATUS["errors"][0]
    # Off without a label.
    git.issues_forbidden.clear()
    git.add_issue(REPO, 9)
    assert await Intake(settings(intake_label=""), sessions, git).poll() == 0
    assert git.issue_lists == 0  # forbidden before, off now: never listed


async def test_issue_without_label_event_is_skipped(sessions, user, git):
    await link(sessions, user)
    git.add_issue(REPO, 10, actor=None)
    assert await Intake(settings(), sessions, git).poll() == 0
    assert await records(sessions) == []


async def test_link_github_login(web, sessions):
    client, app, _ = web
    a = await client("ann")
    b = await client("ben")
    r = await a.put("/api/me/github", json={"login": "@Ann-Dev"}, headers=csrf(a))
    assert r.status_code == 200 and r.json()["github_login"] == "ann-dev"
    r = await b.put("/api/me/github", json={"login": "ANN-DEV"}, headers=csrf(b))
    assert r.status_code == 409 and r.json()["code"] == "login_taken"
    r = await b.put("/api/me/github", json={"login": "not a login"}, headers=csrf(b))
    assert r.status_code == 422
    r = await a.put("/api/me/github", json={"login": ""}, headers=csrf(a))
    assert r.json()["github_login"] is None
    r = await b.put("/api/me/github", json={"login": "ann-dev"}, headers=csrf(b))
    assert r.status_code == 200


async def test_token_page_shows_github_form_only_with_intake(sessions, cluster, git):
    app, _ = test_web.app_for(sessions, cluster, git, intake_label="taskpod")
    import httpx
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
        await test_web.make_user(sessions, "cy")
        await test_web.login(c, "cy")
        await c.post("/api/me/accept-notice", headers=csrf(c))
        page = await c.get("/token")
        assert "GitHub account" in page.text and "<code>taskpod</code>" in page.text
        r = await c.post("/token/github", data={"login": "cy-gh", "csrf_token": c.csrf})
        assert r.status_code == 303
        assert "Linked: <strong>cy-gh</strong>" in (await c.get("/token")).text


# The GitHub client's issue calls, against a mocked API

async def test_github_issue_calls():
    import httpx
    from test_sec_github import mock_app

    calls: list = []

    def handler(request):
        path = request.url.path
        if path == f"/repos/{REPO}/issues":
            assert request.url.params["labels"] == "taskpod" and request.url.params["state"] == "open"
            return httpx.Response(200, json=[
                {"number": 1, "title": "Bug", "body": None, "html_url": "u1", "updated_at": "2026-12-06T10:00:00Z"},
                {"number": 2, "title": "A PR", "html_url": "u2", "updated_at": "2026-12-06T10:00:00Z",
                 "pull_request": {"url": "x"}}])
        if path == f"/repos/{REPO}/issues/1/events":
            return httpx.Response(200, json=[
                {"id": 10, "event": "labeled", "label": {"name": "TaskPod"}, "actor": {"login": "first"}},
                {"id": 11, "event": "unlabeled", "label": {"name": "taskpod"}, "actor": {"login": "x"}},
                {"id": 12, "event": "labeled", "label": {"name": "bug"}, "actor": {"login": "y"}},
                {"id": 13, "event": "labeled", "label": {"name": "taskpod"}, "actor": {"login": "second"}}])
        if path == f"/repos/{REPO}/issues/1/comments" and request.method == "GET":
            return httpx.Response(200, json=[
                {"body": "trusted", "author_association": "MEMBER", "user": {"login": "m"}, "created_at": "2026-12-06T10:00:00Z"},
                {"body": "outsider", "author_association": "NONE", "user": {"login": "o"}, "created_at": "2026-12-06T10:01:00Z"},
                {"body": "<!-- taskpod-intake k -->\nTaskpod started", "author_association": "MEMBER",
                 "user": {"login": "bot"}, "created_at": "2026-12-06T10:02:00Z"}])
        if path == f"/repos/{REPO}/issues/1/comments" and request.method == "POST":
            return httpx.Response(403, json={"message": "Resource not accessible by integration"})
        if path == f"/repos/{REPO}/collaborators/m/permission":
            return httpx.Response(200, json={"permission": "write"})
        if path == f"/repos/{REPO}/collaborators/o/permission":
            return httpx.Response(200, json={"permission": "read"})
        if path == f"/repos/{REPO}":
            return httpx.Response(200, json={"default_branch": "dev"})
        raise AssertionError(path)

    gh = mock_app(handler, calls)
    issues = await gh.labeled_issues(REPO, "taskpod")
    assert [(i.number, i.body) for i in issues] == [(1, "")]
    ev = await gh.label_event(REPO, 1, "taskpod")
    assert (ev.id, ev.actor) == (13, "second")
    assert [c.body for c in await gh.issue_comments(REPO, 1)] == ["trusted"]
    assert await gh.comment_on_issue(REPO, 1, "hi", "<!-- other") is False
    assert await gh.default_branch(REPO) == "dev"


async def test_admin_page_shows_intake(sessions, cluster, git, user):
    import httpx
    await link(sessions, user)
    git.add_issue(REPO, 21)
    app, st = test_web.app_for(sessions, cluster, git, intake_label="taskpod", allowed_repos=(REPO,))
    await Intake(st, sessions, git).poll()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
        await test_web.make_user(sessions, "root", admin=True)
        await test_web.login(c, "root")
        await c.post("/api/me/accept-notice", headers=csrf(c))
        page = await c.get("/admin")
        assert page.status_code == 200
        assert "Issue intake" in page.text and f"{REPO}#21" in page.text and "alice-gh" in page.text


async def test_renamed_repository_does_not_start_its_issues_again(sessions, user, git):
    await link(sessions, user)
    git.add_issue(REPO, 12, event_id=77)
    git.add_issue(REPO, 13, event_id=7)
    async with sessions() as s, s.begin():  # one handled by an earlier version, under the old name
        s.add(IntakeRecord(source="github_issue", key=f"{REPO}#13@7", ref=f"{REPO}#13", actor="a", outcome="created"))
    assert await Intake(settings(), sessions, git).poll() == 1
    new = "acme/store"
    git.issues.clear()
    git.add_issue(new, 12, event_id=77)
    git.add_issue(new, 13, event_id=7)
    assert await Intake(settings(allowed_repos=(new,)), sessions, git).poll() == 0
    assert len(await tasks(sessions)) == 1


async def test_one_broken_issue_does_not_stop_the_others(sessions, user, git, monkeypatch):
    await link(sessions, user)
    git.add_issue(REPO, 1, body="ok")
    git.add_issue(REPO, 2, title="Null \x00", body="lone \ud800 surrogate")
    real = git.label_event

    async def label_event(repo, number, label):
        if number == 1:
            raise KeyError("id")
        return await real(repo, number, label)

    monkeypatch.setattr(git, "label_event", label_event)
    assert await Intake(settings(), sessions, git).poll() == 1
    assert intake_mod.STATUS["errors"] == [f"{REPO}#1: unexpected error (KeyError)"]
    [task] = await tasks(sessions)
    assert task.title == "Null" and "lone ? surrogate" in task.prompt
