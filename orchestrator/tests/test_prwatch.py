"""Automatic revisions (BUILD_SPEC 9): reviewers' change requests revise a done task, opt-in."""

from datetime import timedelta

from sqlalchemy import update

import test_web
from conftest import make_settings
from taskpod.db import repo
from taskpod.db.models import Task, TaskStatus, User
from taskpod.git.base import Feedback
from taskpod.prwatch import MAX_AUTO_REVISIONS, PRWatch, trigger
from taskpod.worker import Worker
from test_notifications import finish, load
from test_web import csrf
from test_worker import submit

web = test_web.web


def fb(kind="review", state="changes_requested", body="Rename the helper.", author="rev", minutes=0):
    return Feedback(kind=kind, author=author, body=body, at=repo.now() + timedelta(minutes=minutes), state=state)


def test_trigger():
    assert trigger([]) == (None, "")
    assert trigger([fb(state="approved"), fb(kind="comment", state=None, body="looks good")]) == (None, "")
    assert trigger([fb()])[0] == "@rev requested changes"
    why, instr = trigger([fb(kind="comment", state=None, body="/taskpod revise use snake_case\nand add a test"),
                          fb(kind="comment", state=None, body="/TaskPod revise")])
    assert why == "@rev commented /taskpod revise" and instr == "use snake_case\nand add a test"


async def done_task(sessions, user, cluster, git, *, opt_in=True):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    async with sessions() as s, s.begin():
        await s.execute(update(User).where(User.id == user.id).values(
            accepted_notice_at=repo.now(), auto_revise_since=repo.now() if opt_in else None))
    await finish(worker, cluster, sessions, task_id)
    return worker, task_id


async def test_change_request_revises_once(sessions, user, cluster, git):
    worker, task_id = await done_task(sessions, user, cluster, git)
    watch = PRWatch(make_settings(), sessions, git)
    assert await watch.poll() == 0  # no feedback yet

    git.feedback = [fb(kind="comment", state=None, body="nice"), fb()]
    assert await watch.poll() == 1
    task = await load(sessions, task_id)
    assert (task.status, task.auto_revisions, task.attempt) == (TaskStatus.QUEUED, 1, 2)
    assert task.continue_branch == task.work_branch
    # The queued revision is not started twice.
    assert await watch.poll() == 0

    # Run the revision to done: the same review does not trigger again (it is before revised_at).
    await finish(worker, cluster, sessions, task_id)
    assert await watch.poll() == 0
    git.feedback.append(fb(minutes=10))
    assert await watch.poll() == 1


async def test_needs_opt_in_and_counts_only_later_feedback(sessions, user, cluster, git):
    _, task_id = await done_task(sessions, user, cluster, git, opt_in=False)
    git.feedback = [fb()]
    watch = PRWatch(make_settings(), sessions, git)
    assert await watch.poll() == 0
    async with sessions() as s, s.begin():  # opting in now: the earlier review does not count
        await s.execute(update(User).values(auto_revise_since=repo.now() + timedelta(minutes=5)))
    assert await watch.poll() == 0
    git.feedback.append(fb(kind="comment", state=None, body="/taskpod revise please", minutes=6))
    assert await watch.poll() == 1
    assert (await load(sessions, task_id)).auto_revisions == 1


async def test_cap_and_closed_prs(sessions, user, cluster, git):
    _, task_id = await done_task(sessions, user, cluster, git)
    git.feedback = [fb()]
    async with sessions() as s, s.begin():
        await s.execute(update(Task).values(auto_revisions=MAX_AUTO_REVISIONS))
    watch = PRWatch(make_settings(), sessions, git)
    assert await watch.poll() == 0
    async with sessions() as s, s.begin():
        await s.execute(update(Task).values(auto_revisions=0))
    git.pr_states[1] = "merged"
    assert await watch.poll() == 0
    assert (await load(sessions, task_id)).pr_state == "merged"
    git.pr_states[1] = "open"
    assert await watch.poll() == 0  # a merged PR is never watched again


async def test_automation_setting(web):
    client, _, _ = web
    c = await client("dee")
    r = await c.put("/api/me/automation", json={"auto_revise": True}, headers=csrf(c))
    assert r.json()["auto_revise"] is True
    page = await c.get("/token")
    assert 'name="auto_revise" checked' in page.text
    r = await c.post("/token/automation", data={"csrf_token": c.csrf})
    assert r.status_code == 303
    assert (await c.get("/api/me")).json()["auto_revise"] is False
