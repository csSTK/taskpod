"""A run that hits the Claude plan limit pauses and resumes on its own (BUILD_SPEC 9)."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import update

from conftest import make_settings
from taskpod.config import ConfigError, Settings
from taskpod.db import repo
from taskpod.db.models import ClaudeAccount, Task, User
from taskpod.worker import PLAN_LIMIT_MARGIN, Worker, parse_termination_message, plan_limit_resume_at
import test_web
from test_web import TASK, csrf

from test_worker import events, load, submit

web = test_web.web  # the shared app fixture

RESETS_AT = int((datetime.now(timezone.utc) + timedelta(hours=2)).timestamp())


def plan_limit(resets_at: int | None = RESETS_AT) -> str:
    message = {"result": "plan_limit", "summary": "You've hit your usage limit · resets 6pm"}
    if resets_at is not None:
        message["resets_at"] = resets_at
    return json.dumps(message)


async def run_into_limit(worker, cluster, sessions, task_id, message=None):
    """Tick until the task's pod exists, then end it with a plan limit result."""
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.terminate(name, message or plan_limit(), exit_code=1)
    await worker.tick()
    return name


async def make_due(sessions, task_id):
    """Fast-forward to the reset: the task's resume time and the limits of its user's accounts."""
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    async with sessions() as s, s.begin():
        task = await s.get(Task, task_id)
        task.resume_at = past
        await s.execute(update(User).where(User.id == task.user_id, User.token_limited_until.is_not(None))
                        .values(token_limited_until=past))
        await s.execute(update(ClaudeAccount).where(ClaudeAccount.user_id == task.user_id,
                                                    ClaudeAccount.limited_until.is_not(None))
                        .values(limited_until=past))


async def test_plan_limit_pauses_then_resumes_on_the_same_branch(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    first_job = await run_into_limit(worker, cluster, sessions, task_id)

    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason, task.plan_limit_resumes) == ("waiting", None, 1)
    assert task.resume_at == datetime.fromtimestamp(RESETS_AT, timezone.utc) + PLAN_LIMIT_MARGIN
    assert task.summary is None and task.finished_at is None
    assert cluster.jobs == {} and cluster.secrets == {}
    log = "\n".join(await events(sessions, task_id))
    assert "paused: plan limit reached (You've hit your usage limit · resets 6pm), resumes at " in log
    assert "(reported reset); automatic resume 1 of 6" in log

    await worker.tick()
    assert (await load(sessions, task_id)).status == "waiting"

    await make_due(sessions, task_id)
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.attempt, task.resume_at) == ("starting", 2, None)
    assert task.job_name == first_job[:-1] + "2"
    assert task.work_branch == f"claude/task-{task_id.hex[:8]}"
    assert "[orchestrator] plan limit reset, queued as attempt 2" in await events(sessions, task_id)

    cluster.start_pod(task.job_name)
    cluster.terminate(task.job_name, json.dumps({"result": "ok", "commit": "abc", "summary": "Done."}))
    await worker.tick()
    await worker.tick()
    task = await load(sessions, task_id)
    assert task.status == "done" and task.pr_url


async def test_without_a_reported_reset_the_retry_delay_applies(sessions, user, cluster, git):
    worker = Worker(make_settings(plan_limit_retry_seconds=1800), sessions, cluster, git)
    task_id = await submit(sessions, user)
    before = datetime.now(timezone.utc)
    await run_into_limit(worker, cluster, sessions, task_id, plan_limit(resets_at=None))
    task = await load(sessions, task_id)
    assert task.status == "waiting"
    assert before + timedelta(seconds=1800) <= task.resume_at <= datetime.now(timezone.utc) + timedelta(seconds=1800)
    assert "(no reset time reported, retry delay)" in "\n".join(await events(sessions, task_id))


async def test_other_queued_tasks_of_the_user_wait_for_the_reset(sessions, user, cluster, git):
    worker = Worker(make_settings(max_parallel_per_user=1), sessions, cluster, git)
    first = await submit(sessions, user)
    second = await submit(sessions, user)
    await run_into_limit(worker, cluster, sessions, first)
    assert (await load(sessions, first)).status == "waiting"

    # The slot is free, but the plan limit is per user: the second task stays queued.
    await worker.tick()
    assert (await load(sessions, second)).status == "queued" and cluster.jobs == {}

    # At the reset the paused task goes first (oldest), the other one follows within the limit.
    await make_due(sessions, first)
    await worker.tick()
    assert (await load(sessions, first)).status == "starting"
    assert (await load(sessions, second)).status == "queued"


async def test_resumes_are_capped(sessions, user, cluster, git):
    worker = Worker(make_settings(plan_limit_max_resumes=1), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await run_into_limit(worker, cluster, sessions, task_id)
    assert (await load(sessions, task_id)).status == "waiting"
    await make_due(sessions, task_id)
    await run_into_limit(worker, cluster, sessions, task_id)
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason, task.attempt) == ("failed", "plan_limit", 2)
    assert task.failure_detail.endswith("Gave up after 1 automatic resumes.")
    assert cluster.jobs == {} and cluster.secrets == {}


async def test_zero_resumes_fails_as_before(sessions, user, cluster, git):
    worker = Worker(make_settings(plan_limit_max_resumes=0), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await run_into_limit(worker, cluster, sessions, task_id)
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason) == ("failed", "plan_limit")
    assert task.failure_detail == "You've hit your usage limit · resets 6pm"


async def test_held_task_is_not_resumed_and_holds_nothing_back(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    async with sessions() as s, s.begin():
        held = (await repo.create_task(s, user=user, repo="acme/shop", title="Later", prompt="p",
                                       pipeline="plain", hold=True)).id
    other = await submit(sessions, user)
    await worker.tick()
    assert (await load(sessions, held)).status == "waiting"
    assert (await load(sessions, other)).status == "starting"


async def test_page_api_start_now_and_cancel(web, cluster, git):
    client, app, settings = web
    c = await client("limit-a", token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    first = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    second = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    await worker.tick()
    name = f"taskpod-task-{first['id'][:8]}-1"
    cluster.start_pod(name)
    cluster.terminate(name, plan_limit(), exit_code=1)
    await worker.tick()

    task = (await c.get(f"/api/tasks/{first['id']}")).json()
    assert task["status"] == "waiting" and task["plan_limit_resumes"] == 1
    resume_at = datetime.fromisoformat(task["resume_at"])
    shown = f"Paused: plan limit, resumes at {resume_at.strftime('%H:%M')} UTC"
    page = (await c.get(f"/tasks/{first['id']}")).text
    assert shown in page and "Start now" in page and "Cancel task" in page
    assert shown in (await c.get("/")).text

    # Start now: queued before the reset, as the next attempt.
    started = (await c.post(f"/api/tasks/{first['id']}/start", headers=csrf(c))).json()
    assert (started["status"], started["attempt"], started["resume_at"]) == ("queued", 2, None)
    await worker.tick()
    assert (await c.get(f"/api/tasks/{first['id']}")).json()["status"] == "starting"

    # The second task hit the limit too; cancelling a paused task works as for any waiting one.
    name = f"taskpod-task-{second['id'][:8]}-1"
    cluster.start_pod(name)
    cluster.terminate(name, plan_limit(), exit_code=1)
    await worker.tick()
    assert (await c.get(f"/api/tasks/{second['id']}")).json()["status"] == "waiting"
    assert (await c.post(f"/api/tasks/{second['id']}/cancel", headers=csrf(c))).json()["status"] == "cancelled"
    again = (await c.post(f"/api/tasks/{second['id']}/rerun", headers=csrf(c))).json()
    assert (again["status"], again["resume_at"], again["plan_limit_resumes"]) == ("queued", None, 0)


def test_termination_message_reset_time():
    result = parse_termination_message(plan_limit(1795021200))
    assert result.resets_at == datetime(2026, 11, 18, 17, 0, tzinfo=timezone.utc)
    assert parse_termination_message(json.dumps({"result": "plan_limit", "resets_at": "6pm"})).resets_at is None
    assert parse_termination_message(json.dumps({"result": "plan_limit", "resets_at": 10**20})).resets_at is None


def test_resume_time_choice():
    at = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
    assert plan_limit_resume_at(at + timedelta(hours=3), at, 3600) == at + timedelta(hours=3) + PLAN_LIMIT_MARGIN
    # Already reset: resume right away (after the margin).
    assert plan_limit_resume_at(at - timedelta(hours=1), at, 3600) == at + PLAN_LIMIT_MARGIN
    # Not plausible, or not reported: the retry delay.
    assert plan_limit_resume_at(at + timedelta(days=30), at, 3600) == at + timedelta(hours=1)
    assert plan_limit_resume_at(None, at, 3600) == at + timedelta(hours=1)


REQUIRED = {"TASKPOD_DATABASE_URL": "x", "TASKPOD_MASTER_KEY": "x", "TASKPOD_GITHUB_APP_ID": "1",
            "TASKPOD_GITHUB_APP_PRIVATE_KEY": "x", "TASKPOD_ALLOWED_REPOS": "a/b", "TASKPOD_RUNNER_IMAGE": "r"}


def test_settings():
    s = Settings.from_env(REQUIRED)
    assert (s.plan_limit_retry_seconds, s.plan_limit_max_resumes) == (3600, 6)
    s = Settings.from_env({**REQUIRED, "TASKPOD_PLAN_LIMIT_RETRY_SECONDS": "600", "TASKPOD_PLAN_LIMIT_MAX_RESUMES": "0"})
    assert (s.plan_limit_retry_seconds, s.plan_limit_max_resumes) == (600, 0)
    with pytest.raises(ConfigError):
        Settings.from_env({**REQUIRED, "TASKPOD_PLAN_LIMIT_RETRY_SECONDS": "0"})
