"""Team dashboard (BUILD_SPEC 15, "Dashboard") and the PR state refresh it relies on."""

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

import test_web
from conftest import make_settings
from taskpod import dashboard
from taskpod.db import repo
from taskpod.db.models import Task, TaskAttempt, TaskStatus, User
from taskpod.prwatch import PRWatch
from test_notifications import finish
from test_web import csrf
from test_worker import submit
from taskpod.worker import Worker

web = test_web.web


async def add_task(sessions, user_id, *, repo_name="acme/a", status=TaskStatus.DONE, pr=True, merged_after=None,
                   pr_state=None, failure=None, cost=None, source=None, hours_to_pr=1.0, age_days=1, now=None):
    created = (now or repo.now()) - timedelta(days=age_days)
    tid = uuid.uuid4()
    async with sessions() as s, s.begin():
        s.add(Task(id=tid, user_id=user_id, title="t", prompt="p", repo=repo_name, work_branch=f"claude/x-{tid.hex}",
                   status=status, failure_reason=failure, created_at=created, source=source,
                   pr_url=f"https://github.com/{repo_name}/pull/{tid.int % 1000}" if pr else None, pr_state=pr_state,
                   pr_opened_at=created + timedelta(hours=hours_to_pr) if pr else None,
                   merged_at=created + timedelta(hours=merged_after) if merged_after else None))
        await s.flush()
        s.add(TaskAttempt(task_id=tid, attempt=1, trigger="submitted", started_at=created,
                          ended_at=created + timedelta(hours=hours_to_pr), end_reason="ok" if pr else (failure or "error"),
                          cost_usd=cost))
    return tid


async def user_id(sessions, name):
    async with sessions() as s:
        return (await s.execute(select(User.id).where(User.subject == name))).scalar_one()


async def test_dashboard_figures_and_visibility(web, sessions):
    client, _, _ = web
    admin = await client("root", admin=True)
    ann = await client("ann")
    a = await user_id(sessions, "ann")
    await add_task(sessions, a, merged_after=5, cost=1.5, hours_to_pr=1)
    await add_task(sessions, a, merged_after=9, cost=0.5, hours_to_pr=3, source="github_issue")
    await add_task(sessions, a, pr_state="closed", cost=2.0)
    await add_task(sessions, a, repo_name="acme/b")  # PR still open
    await add_task(sessions, a, status=TaskStatus.FAILED, pr=False, failure="timeout", repo_name="acme/b")
    await add_task(sessions, a, age_days=40, merged_after=1)  # outside 30 days

    d = (await ann.get("/api/dashboard?days=30")).json()
    t = d["totals"]
    assert (t["tasks"], t["done"], t["failed"], t["prs"], t["merged"], t["closed"], t["open_prs"]) == (5, 4, 1, 4, 2, 1, 1)
    assert t["merge_rate"] == round(2 / 3, 3)
    assert t["median_hours_to_merge"] == 5.0 and t["median_hours_to_pr"] == 1.0  # nearest-rank median
    assert t["cost_usd"] == 4.0
    assert [(r["repo"], r["tasks"]) for r in d["repos"]] == [("acme/a", 3), ("acme/b", 2)]
    assert d["failures"] == [{"reason": "Hit time limit", "code": "timeout", "tasks": 1}]
    assert {x["source"]: x["tasks"] for x in d["sources"]} == {"Task form or API": 4, "GitHub issues": 1}
    assert d["users"] is None  # not an admin
    assert (await ann.get("/api/dashboard?days=90")).json()["totals"]["tasks"] == 6

    d = (await admin.get("/api/dashboard")).json()
    assert d["users"][0]["user"] == "ann" and d["users"][0]["tasks"] == 5
    page = await admin.get("/dashboard?days=7")
    assert page.status_code == 200 and 'id="by-user"' in page.text and "acme/a" in page.text
    page = await ann.get("/dashboard")
    assert page.status_code == 200 and 'id="by-user"' not in page.text and "67%" in page.text


async def test_refresh_records_merges_for_everyone(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    async with sessions() as s, s.begin():
        await s.execute(update(User).values(accepted_notice_at=repo.now()))  # no automation opt-in
    await finish(worker, cluster, sessions, task_id)
    watch = PRWatch(make_settings(), sessions, git)
    assert await watch.refresh_states(repo.now()) == 0  # still open
    git.pr_states[1] = "merged"
    assert await watch.refresh_states(repo.now()) == 0  # read less than 15 minutes ago
    assert await watch.refresh_states(repo.now() + timedelta(minutes=16)) == 1
    async with sessions() as s:
        t = await s.get(Task, task_id)
    assert t.pr_state == "merged" and t.merged_at is not None
    assert await watch.refresh_states(repo.now() + timedelta(hours=1)) == 0  # never read again


async def test_dashboard_page_requires_login(web):
    client, _, _ = web
    c = await client()
    r = await c.get("/dashboard")
    assert r.status_code in (302, 303, 307)
    r = await c.get("/api/dashboard", headers={"X-CSRF-Token": "x"})
    assert r.status_code == 401
    assert csrf  # imported for the shared fixture helpers


async def test_weeks_cover_the_whole_period(sessions, user):
    monday = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    for age in (0, 10, 29.5, 89.5):
        await add_task(sessions, user.id, age_days=age, hours_to_pr=0, now=monday)
    async with sessions() as s:
        for days, count in ((30, 3), (90, 4), (7, 1)):
            d = await dashboard.build(s, user, monday, days)
            assert d["totals"]["tasks"] == sum(w["tasks"] for w in d["weeks"]) == count
            assert d["totals"]["prs"] == sum(w["prs"] for w in d["weeks"]) == count
            assert d["weeks"][-1]["week"] == "2026-12-07"


async def test_only_opened_pull_requests_count_and_merged_tasks_are_done(sessions, user):
    draft = await add_task(sessions, user.id, hours_to_pr=2)
    failed = await add_task(sessions, user.id, status=TaskStatus.FAILED, failure="pr_failed", pr=False)
    await add_task(sessions, user.id, status=TaskStatus.FAILED, failure="max_turns", pr_state="merged", merged_after=3,
                   hours_to_pr=2)
    async with sessions() as s, s.begin():
        await s.execute(update(TaskAttempt).where(TaskAttempt.task_id == draft).values(end_reason="stopped"))
        await s.execute(update(TaskAttempt).where(TaskAttempt.task_id == failed).values(end_reason="ok"))
    async with sessions() as s:
        d = await dashboard.build(s, user, repo.now(), 30)
    t = d["totals"]
    assert (t["prs"], sum(w["prs"] for w in d["weeks"]), t["median_hours_to_pr"]) == (2, 2, 2.0)
    assert (t["done"], t["failed"], t["merged"]) == (2, 1, 1)
    assert [f["code"] for f in d["failures"]] == ["pr_failed"]


async def test_opening_the_pull_request_records_when(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await finish(worker, cluster, sessions, task_id)
    async with sessions() as s:
        assert (await s.get(Task, task_id)).pr_opened_at is not None
