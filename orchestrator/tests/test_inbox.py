"""The inbox on the home page (BUILD_SPEC 15, "Inbox")."""

import uuid
from datetime import datetime, timedelta, timezone

import test_web
from taskpod import inbox
from taskpod.db.models import Task
from test_web import TASK, csrf

web = test_web.web
NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


def task(**kw) -> Task:
    data = {"status": "queued", "created_at": NOW - timedelta(hours=1), "finished_at": None, "pr_url": None,
            "pr_state": None, "merge_state": None, "merged_at": None, "resume_at": None, "depends_pending": None,
            "failure_reason": None}
    return Task(**{**data, **kw})


def test_lanes():
    old = NOW - timedelta(days=8)
    pr = "https://github.com/acme/shop/pull/7"
    assert inbox.lane(task(status="needs_input"), NOW) == "needs_you"
    assert inbox.lane(task(status="waiting"), NOW) == "needs_you"  # saved for later
    assert inbox.lane(task(status="waiting", resume_at=NOW), NOW) == "working"  # plan limit
    assert inbox.lane(task(status="waiting", depends_pending="done"), NOW) == "working"
    assert inbox.lane(task(status="running"), NOW) == "working"
    assert inbox.lane(task(status="failed", finished_at=NOW), NOW) == "needs_you"
    assert inbox.lane(task(status="failed", finished_at=old), NOW) is None  # only under All tasks
    assert inbox.lane(task(status="done", pr_url=pr, pr_state="open"), NOW) == "review"
    assert inbox.lane(task(status="done", pr_url=pr, pr_state="merged", finished_at=NOW), NOW) == "done"
    assert inbox.lane(task(status="done", pr_url=pr, merge_state="merged", finished_at=NOW), NOW) == "done"
    assert inbox.lane(task(status="done", pr_url=pr, pr_state="closed", finished_at=old), NOW) is None
    assert inbox.lane(task(status="cancelled", finished_at=NOW), NOW) == "done"


def test_failures_are_explained_with_a_fix():
    assert inbox.explain(task(failure_reason="token_rejected"))["action"] == "token"
    assert inbox.explain(task(failure_reason="disk_limit")) == {"text": "The sandbox ran out of disk space.",
                                                               "action": "rerun"}
    assert inbox.explain(task(failure_reason="stopped"))["action"] == "open"
    assert inbox.explain(task(failure_reason=None))["action"] == "rerun"  # unknown: try again
    assert inbox.headline([{"tasks": [1]}]) == "1 task needs you"
    assert inbox.headline([{"tasks": [1, 2]}]) == "2 tasks need you"
    assert inbox.headline([{"tasks": []}]) == "Nothing needs you"


async def test_inbox_page(web, cluster, git):
    client, app, _ = web
    c = await client("ann", token=True)
    failed = (await c.post("/api/tasks", json={**TASK, "title": "Broken one"}, headers=csrf(c))).json()
    review = (await c.post("/api/tasks", json={**TASK, "title": "Ready one"}, headers=csrf(c))).json()
    await c.post("/api/tasks", json={**TASK, "title": "Queued one"}, headers=csrf(c))
    async with app.state.sessions() as s, s.begin():
        t = await s.get(Task, uuid.UUID(failed["id"]))
        t.status, t.failure_reason, t.finished_at = "failed", "disk_limit", datetime.now(timezone.utc)
        t = await s.get(Task, uuid.UUID(review["id"]))
        t.status, t.pr_url = "done", "https://github.com/acme/shop/pull/12"

    page = (await c.get("/")).text
    assert "<h1>1 task needs you</h1>" in page
    needs, rest = page.split('id="lane-working"', 1)
    assert "Broken one" in needs and "The sandbox ran out of disk space." in needs
    assert f'action="/tasks/{failed["id"]}/rerun"' in needs and "<code>disk_limit</code>" in needs
    working, rest = rest.split('id="lane-review"', 1)
    assert "Queued one" in working and "Broken one" not in working
    assert "Ready one" in rest and "Review PR #12" in rest and f'/tasks/{review["id"]}#revise' in rest
    assert 'name="prompt" placeholder="Ask Claude to…"' in page  # the header's ask field


async def test_ask_field_fills_the_form_and_the_title_defaults_to_the_first_line(web, cluster, git):
    client, app, _ = web
    c = await client("ann", token=True)
    form = (await c.get("/tasks/new", params={"prompt": "Add a dark mode toggle"})).text
    assert ">Add a dark mode toggle</textarea>" in form and 'id="task-form"' in form
    r = await c.post("/tasks", data={"csrf_token": c.csrf, "repo": "acme/shop", "base_branch": "main", "title": "",
                                     "prompt": "\n  Add a dark mode toggle  \nto the settings page"})
    assert r.status_code == 303
    created = (await c.get("/api/tasks")).json()["tasks"][0]
    assert created["title"] == "Add a dark mode toggle"


async def test_settings_page(web):
    client, *_ = web
    c = await client("ann")
    page = (await c.get("/settings")).text
    assert 'href="/token"' in page and 'href="/notifications"' in page and 'href="/templates"' in page
    assert 'href="/admin"' not in page.split("<main>", 1)[1]
    admin = await client("root", admin=True)
    assert 'class="card settings-link" href="/admin"' in (await admin.get("/settings")).text
