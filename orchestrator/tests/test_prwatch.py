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


# Fixing failing checks

from taskpod.git.base import CheckFailure, CheckStatus  # noqa: E402
from taskpod.prwatch import MAX_CI_FIXES, ci_instructions  # noqa: E402


async def ci_task(sessions, user, cluster, git):
    _, task_id = await done_task(sessions, user, cluster, git, opt_in=False)
    async with sessions() as s, s.begin():
        await s.execute(update(User).values(auto_fix_ci_since=repo.now() - timedelta(minutes=5)))
    git.head_shas[1] = "abc123" + "0" * 34  # the task's own commit (ok_message reports abc123)
    git.checks = CheckStatus(failed=("tests",))
    git.check_failures = [CheckFailure(name="tests", conclusion="failure", url="https://ci/1",
                                       output="2 failed", annotations=("app.py:3: failure: boom",),
                                       log_tail="E   assert 1 == 2")]
    return task_id


def test_ci_instructions():
    text = ci_instructions("abc123def4567", [CheckFailure(name="lint", conclusion="failure", output="x" * 30_000)])
    assert "`abc123def456`" in text and "### lint (failure)" in text and text.endswith("[cut: more output than fits]")
    assert len(text) < 18_100


async def test_failing_checks_start_one_fix_per_head(sessions, user, cluster, git):
    task_id = await ci_task(sessions, user, cluster, git)
    watch = PRWatch(make_settings(), sessions, git)
    git.checks = CheckStatus(pending=("tests",), failed=("lint",))
    assert await watch.poll() == 0  # wait until every check finished
    git.checks = CheckStatus(failed=("tests",))
    assert await watch.poll() == 1
    task = await load(sessions, task_id)
    assert (task.ci_fixes, task.ci_fixed_sha, task.status) == (1, "abc123" + "0" * 34, TaskStatus.QUEUED)
    async with sessions() as s:
        from taskpod.db.models import TaskEvent
        from sqlalchemy import select
        lines = [e.line for e in (await s.execute(select(TaskEvent).where(TaskEvent.task_id == task_id))).scalars()]
    assert any("fix of failing checks 1 of 2: failing checks: tests" in line for line in lines)
    revision = next(line for line in lines if line.startswith("## Revision requested"))
    assert "E   assert 1 == 2" in revision and "app.py:3: failure: boom" in revision

    # Done again on the same head (nothing new pushed): no second fix for it.
    async with sessions() as s, s.begin():
        await s.execute(update(Task).values(status=TaskStatus.DONE))
    assert await watch.poll() == 0


async def test_ci_fix_skips_foreign_heads_and_caps(sessions, user, cluster, git):
    task_id = await ci_task(sessions, user, cluster, git)
    watch = PRWatch(make_settings(), sessions, git)
    git.head_shas[1] = "f" * 40  # someone else pushed
    assert await watch.poll() == 0
    git.head_shas[1] = "abc123" + "0" * 34
    async with sessions() as s, s.begin():
        await s.execute(update(Task).values(ci_fixes=MAX_CI_FIXES))
    assert await watch.poll() == 0
    assert git.failed_check_reads == []
    assert (await load(sessions, task_id)).ci_fixes == MAX_CI_FIXES


async def test_github_failed_checks():
    import httpx
    from test_sec_github import mock_app

    calls = []

    def handler(request):
        path = request.url.path
        if path.endswith("/check-runs"):
            return httpx.Response(200, json={"total_count": 2, "check_runs": [
                {"id": 5, "name": "tests", "status": "completed", "conclusion": "failure", "html_url": "https://gh/5",
                 "app": {"slug": "github-actions"}, "output": {"title": "2 failed", "summary": "see log",
                                                                "annotations_count": 1}},
                {"id": 6, "name": "lint", "status": "completed", "conclusion": "success", "output": {}}]})
        if path.endswith("/check-runs/5/annotations"):
            return httpx.Response(200, json=[{"path": "a.py", "start_line": 3, "annotation_level": "failure",
                                              "message": "boom"}])
        if path.endswith("/actions/jobs/5/logs"):
            return httpx.Response(404)
        if path.endswith("/status"):
            return httpx.Response(200, json={"statuses": [{"context": "ci/ext", "state": "error",
                                                           "description": "timed out", "target_url": "https://x"}]})
        raise AssertionError(path)

    gh = mock_app(handler, calls)
    found = await gh.failed_checks("acme/shop", "a" * 40)
    assert [(f.name, f.conclusion) for f in found] == [("tests", "failure"), ("ci/ext", "error")]
    assert found[0].output == "2 failed\n\nsee log" and found[0].annotations == ("a.py:3: failure: boom",)
    assert found[0].log_tail == "" and found[1].output == "timed out"
