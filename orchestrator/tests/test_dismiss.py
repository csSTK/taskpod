"""Dismissing failed tasks, failed tasks whose PR is merged, and keeping unmerged work (BUILD_SPEC 9)."""

import uuid
from datetime import timedelta

import test_web
from conftest import make_settings
from taskpod import inbox, service
from taskpod.db import repo
from taskpod.db.models import Task
from taskpod.git.base import Comparison, GitHostError, PullRequestSpec
from taskpod.prwatch import PRWatch
from taskpod.worker import Worker
from test_inbox import NOW, task
from test_web import TASK, csrf
from test_worker import events, load, submit

web = test_web.web
PR = "https://github.com/acme/shop/pull/7"


async def make_failed(sessions, task_id, *, days=0, **fields) -> Task:
    async with sessions() as s, s.begin():
        t = await s.get(Task, uuid.UUID(str(task_id)))
        t.status, t.failure_reason = "failed", "push_failed"
        t.finished_at = repo.now() - timedelta(days=days)
        for key, value in fields.items():
            setattr(t, key, value)
    return await load(sessions, t.id)


def test_lane_and_status_of_settled_failures():
    old = NOW - timedelta(days=30)
    work = {"work_branch": "claude/x", "continue_branch": "claude/x"}
    failed = task(status="failed", finished_at=NOW)
    assert (inbox.lane(failed, NOW), service.display_status(failed)) == ("needs_you", "failed")
    dismissed = task(status="failed", finished_at=NOW, dismissed_at=NOW, **work)
    assert (inbox.lane(dismissed, NOW), service.display_status(dismissed)) == (None, "dismissed")
    merged = task(status="failed", finished_at=NOW, pr_url=PR, pr_state="merged")
    assert (inbox.lane(merged, NOW), service.display_status(merged)) == ("done", "done")
    assert inbox.lane(task(status="failed", finished_at=NOW, pr_url=PR, pr_state="closed"), NOW) == "done"
    assert inbox.lane(task(status="failed", finished_at=NOW, pr_url=PR, pr_state="open"), NOW) == "needs_you"
    # Saved work without a pull request never just drops out of sight.
    assert inbox.lane(task(status="failed", finished_at=old, **work), NOW) == "needs_you"
    assert inbox.lane(task(status="failed", finished_at=old, branch_deleted_at=NOW, **work), NOW) is None


async def test_dismiss_and_restore(web, cluster, git):
    client, app, _ = web
    c = await client("ann", token=True)
    t = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    url = f"/api/tasks/{t['id']}"
    r = await c.post(f"{url}/dismiss", headers=csrf(c))
    assert r.status_code == 409 and "not_dismissable" in r.text  # still queued
    await make_failed(app.state.sessions, t["id"], failure_detail="no luck")
    other = await client("bob", token=True)
    assert (await other.post(f"{url}/dismiss", headers=csrf(other))).status_code == 404

    page = (await c.get("/")).text
    assert f'action="/tasks/{t["id"]}/dismiss"' in page
    r = await c.post(f"/tasks/{t['id']}/dismiss", data={"csrf_token": c.csrf, "from": "inbox"})
    assert (r.status_code, r.headers["location"]) == (303, "/")
    data = (await c.get(url)).json()
    assert (data["status"], data["display_status"]) == ("failed", "dismissed") and data["dismissed_at"]
    assert "Nothing needs you" in (await c.get("/")).text
    page = (await c.get(f"/tasks/{t['id']}")).text
    assert 'id="restore"' in page and 'id="dismiss"' not in page and 'id="rerun"' in page
    assert (await c.post(f"{url}/dismiss", headers=csrf(c))).status_code == 409

    r = await c.post(f"/tasks/{t['id']}/restore", data={"csrf_token": c.csrf})
    assert r.status_code == 303
    assert (await c.get(url)).json()["display_status"] == "failed"
    assert (await c.post(f"{url}/restore", headers=csrf(c))).status_code == 409
    # Running a dismissed task again makes it an ordinary task.
    await c.post(f"{url}/dismiss", headers=csrf(c))
    assert (await c.post(f"{url}/rerun", headers=csrf(c))).json()["dismissed_at"] is None
    assert (await load(app.state.sessions, uuid.UUID(t["id"]))).dismissed_at is None


async def test_dismiss_picked_tasks(web, cluster, git):
    client, app, _ = web
    c = await client("ann", token=True)
    ids = [(await c.post("/api/tasks", json={**TASK, "title": f"t{i}"}, headers=csrf(c))).json()["id"] for i in range(3)]
    for task_id in ids[:2]:
        await make_failed(app.state.sessions, task_id)
    page = (await c.get("/tasks?status=failed")).text
    assert page.count('name="task_id"') == 2 and 'Failed <span class="count">2</span>' in page
    assert 'name="task_id"' not in (await c.get("/tasks")).text and 's-stopped">work saved' not in page
    row = await load(app.state.sessions, uuid.UUID(ids[0]))
    await make_failed(app.state.sessions, ids[0], continue_branch=row.work_branch)
    assert (await c.get("/tasks?status=failed")).text.count('s-stopped">work saved') == 1
    # The third is still queued (as if run again in another tab): left alone.
    r = await c.post("/tasks/dismiss", data={"csrf_token": c.csrf, "task_id": ids})
    assert r.status_code == 303
    assert [(await c.get(f"/api/tasks/{i}")).json()["display_status"] for i in ids] == ["dismissed", "dismissed", "queued"]
    page = (await c.get("/tasks?status=dropped")).text
    assert 'Failed <span class="count">0</span>' in page and 'Cancelled or dismissed <span class="count">2</span>' in page
    assert (await c.post("/tasks/dismiss", data={"task_id": ids})).status_code == 403  # no CSRF token
    other = await client("bob", token=True)
    r = await other.post("/tasks/dismiss", data={"csrf_token": other.csrf, "task_id": ids[:1]})
    assert r.status_code == 404


async def test_failed_task_whose_pr_is_merged_is_done(web, cluster, git):
    client, app, _ = web
    c = await client("ann", token=True)
    t = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    task_row = await make_failed(app.state.sessions, t["id"], pr_url=PR, merge_state="failed",
                                 merge_detail="push failed", failure_detail="git push failed")
    git.prs[task_row.work_branch] = (PullRequestSpec("acme/shop", "t", "b", "main", task_row.work_branch), PR)
    git.pr_states[7] = "merged"
    assert await PRWatch(make_settings(), app.state.sessions, git).refresh_states(repo.now()) == 1
    assert (await c.get(f"/api/tasks/{t['id']}")).json()["display_status"] == "done"
    page = (await c.get("/")).text
    assert "Nothing needs you" in page and "Merged ·" in page
    page = (await c.get(f"/tasks/{t['id']}")).text
    assert 'id="merged-note"' in page and "Merge stopped" not in page and 'id="dismiss"' not in page


async def test_unmerged_work_is_kept_until_dismissed(sessions, user, cluster, git):
    worker = Worker(make_settings(branch_retention_days=7), sessions, cluster, git)
    task_id = await submit(sessions, user)
    t = await make_failed(sessions, task_id, days=30)
    git.pushed_branches.add(t.work_branch)
    git.comparisons[(t.base_branch, t.work_branch)] = Comparison(status="diverged", ahead_by=4, behind_by=9,
                                                                 head_sha="a" * 40)
    await worker.delete_stale_branches()
    await worker.delete_stale_branches()
    t = await load(sessions, task_id)
    assert git.deleted_branches == [] and t.branch_deleted_at is None
    assert service.task_json(t)["partial_branch"] == t.work_branch  # now offered as "Continue"
    assert inbox.lane(t, repo.now()) == "needs_you"
    assert sum("kept " + t.work_branch in e for e in await events(sessions, task_id)) == 1

    await make_failed(sessions, task_id, days=30, dismissed_at=repo.now() - timedelta(days=6))
    await worker.delete_stale_branches()
    assert git.deleted_branches == []  # restorable for the whole retention time
    await make_failed(sessions, task_id, days=30, dismissed_at=repo.now() - timedelta(days=8))
    await worker.delete_stale_branches()
    assert git.deleted_branches == [t.work_branch]


async def test_branch_is_kept_when_the_comparison_fails(sessions, user, cluster, git, monkeypatch):
    async def down(*args, **kwargs):
        raise GitHostError("GitHub is down")

    worker = Worker(make_settings(branch_retention_days=7), sessions, cluster, git)
    task_id = await submit(sessions, user)
    git.pushed_branches.add((await make_failed(sessions, task_id, days=30)).work_branch)
    monkeypatch.setattr(git, "compare", down)
    await worker.delete_stale_branches()
    assert git.deleted_branches == [] and (await load(sessions, task_id)).branch_deleted_at is None
