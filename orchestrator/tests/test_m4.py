"""M4: housekeeping, metrics, audit lines, the usage notice in every place."""

import json
import logging
import re
from datetime import timedelta
from pathlib import Path

import httpx
from sqlalchemy import func, select

from conftest import make_settings
from taskpod.auth.sessions import hash_token
from taskpod.db import repo
from taskpod.db.models import ApiToken, Task, TaskEvent
from taskpod.logs import JsonFormatter
from taskpod.main import create_app
from taskpod.notice import USAGE_NOTICE
from taskpod.worker import Worker
from test_worker import load, submit

ROOT = Path(__file__).resolve().parents[2]


async def _age(sessions, task_id, *, status, days, pr_url=None):
    async with sessions() as s, s.begin():
        t = await s.get(Task, task_id)
        t.status, t.pr_url = status, pr_url
        t.finished_at = repo.now() - timedelta(days=days)
        await s.execute(TaskEvent.__table__.update().where(TaskEvent.task_id == task_id)
                        .values(at=repo.now() - timedelta(days=days)))


async def test_stale_work_branches_are_deleted_once(sessions, user, cluster, git):
    worker = Worker(make_settings(branch_retention_days=7), sessions, cluster, git)
    old_failed = await submit(sessions, user)
    old_with_pr = await submit(sessions, user)
    recent = await submit(sessions, user)
    old_done = await submit(sessions, user)
    await _age(sessions, old_failed, status="failed", days=8)
    await _age(sessions, old_with_pr, status="failed", days=8, pr_url="https://github.com/acme/shop/pull/9")
    await _age(sessions, recent, status="cancelled", days=2)
    await _age(sessions, old_done, status="done", days=30)

    await worker.delete_stale_branches()
    branch = (await load(sessions, old_failed)).work_branch
    assert git.deleted_branches == [branch]
    assert (await load(sessions, old_failed)).branch_deleted_at is not None
    await worker.delete_stale_branches()
    assert git.deleted_branches == [branch]  # never twice


async def test_old_task_logs_are_deleted(sessions, user, cluster, git):
    worker = Worker(make_settings(event_retention_days=30), sessions, cluster, git)
    old_done = await submit(sessions, user)
    old_failed = await submit(sessions, user)
    recent = await submit(sessions, user)
    waiting = await submit(sessions, user)
    async with sessions() as s, s.begin():
        for tid in (old_done, old_failed, recent, waiting):
            s.add_all(TaskEvent(task_id=tid, stage="claude", line=f"line {i}") for i in range(3))
    await _age(sessions, old_done, status="done", days=31)
    await _age(sessions, old_failed, status="failed", days=40)
    await _age(sessions, recent, status="done", days=5)
    await _age(sessions, waiting, status="needs_input", days=60)

    async def lines(task_id):
        async with sessions() as s:
            return await s.scalar(select(func.count()).select_from(TaskEvent).where(TaskEvent.task_id == task_id))

    assert await worker.delete_old_events(batch=1) > 0  # several batches
    assert await lines(old_done) == 0 and await lines(old_failed) == 0
    assert await lines(recent) > 0 and await lines(waiting) > 0
    assert (await load(sessions, old_done)).status == "done"  # the task itself stays
    assert await worker.delete_old_events() == 0


async def test_task_logs_kept_when_retention_is_off(sessions, user, cluster, git):
    worker = Worker(make_settings(event_retention_days=0), sessions, cluster, git)
    task = await submit(sessions, user)
    await _age(sessions, task, status="done", days=400)
    assert await worker.delete_old_events() == 0


async def test_unanswered_questions_expire(sessions, user, cluster, git):
    worker = Worker(make_settings(needs_input_days=14), sessions, cluster, git)
    stale = await submit(sessions, user)
    fresh = await submit(sessions, user)
    for tid, days in ((stale, 15), (fresh, 3)):
        async with sessions() as s, s.begin():
            t = await s.get(Task, tid)
            t.status = "needs_input"
            s.add(TaskEvent(task_id=tid, stage="questions", line='["?"]', at=repo.now() - timedelta(days=days)))
    await worker.expire_needs_input()
    assert (await load(sessions, stale)).status == "cancelled"
    assert (await load(sessions, fresh)).status == "needs_input"


async def test_metrics(sessions, user, cluster, git):
    for _ in range(2):
        await submit(sessions, user)
    failed = await submit(sessions, user)
    async with sessions() as s, s.begin():
        t = await s.get(Task, failed)
        t.status, t.failure_reason = "failed", "token_rejected"
    app = create_app(make_settings(session_secret="s" * 40), sessions, cluster, git, start_worker=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://t") as c:
        text = (await c.get("/metrics")).text
    assert 'taskpod_tasks{status="queued"} 2.0' in text
    assert 'taskpod_tasks{status="failed"} 1.0' in text
    assert "taskpod_queue_length 2.0" in text
    assert 'taskpod_task_failures{reason="token_rejected"} 1.0' in text
    assert "# TYPE taskpod_task_duration_seconds histogram" in text


async def test_finished_task_is_observed_in_the_duration_histogram(sessions, user, cluster, git):
    from taskpod import metrics
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.terminate(name, json.dumps({"result": "no_changes"}), exit_code=1)
    labels = {"pipeline": "plain", "status": "failed"}
    before = metrics.REGISTRY.get_sample_value("taskpod_task_duration_seconds_count", labels) or 0
    await worker.tick()
    assert metrics.REGISTRY.get_sample_value("taskpod_task_duration_seconds_count", labels) == before + 1


async def test_audit_lines(sessions, user, cluster, git, caplog):
    caplog.set_level(logging.INFO)
    worker = Worker(make_settings(), sessions, cluster, git)
    await submit(sessions, user)
    await worker.tick()
    records = [json.loads(JsonFormatter().format(r)) for r in caplog.records]
    audits = [r for r in records if r.get("audit") is True]
    assert any(r["action"] == "job_created" and r["user_id"] == str(user.id) for r in audits)


def test_usage_notice_is_identical_everywhere():
    expected = [f"> {line}" for line in USAGE_NOTICE]
    readme = (ROOT / "README.md").read_text().splitlines()
    notes = (ROOT / "chart" / "taskpod" / "templates" / "NOTES.txt").read_text().splitlines()
    for name, lines in (("README.md", readme), ("NOTES.txt", notes)):
        quoted = [line for line in lines if line.startswith("> ")]
        assert quoted == expected, f"{name} differs from taskpod/notice.py"
    spec = (ROOT / "BUILD_SPEC.md").read_text()
    for line in USAGE_NOTICE:
        assert re.search(re.escape(f"> {line}"), spec), line


async def test_metrics_from_outside_need_a_login(sessions, user, cluster, git):
    app = create_app(make_settings(session_secret="s" * 40, public_url="https://taskpod.example.com"), sessions,
                     cluster, git, start_worker=False)
    async with sessions() as s, s.begin():
        s.add(ApiToken(user_id=user.id, name="prometheus", prefix="tp_x", token_hash=hash_token("tp_x"),
                       expires_at=repo.now() + timedelta(days=1)))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://10.0.0.7:8080") as c:
        async def status(**headers):
            return (await c.get("/metrics", headers={k.replace("_", "-"): v for k, v in headers.items()})).status_code

        assert await status() == 200  # Prometheus in the cluster, by pod address or Service name
        assert await status(host="taskpod.taskpod-system.svc:8080") == 200
        for host in ("taskpod.example.com", "Taskpod.example.com:443", "taskpod.example.com."):
            assert await status(host=host) == 401
        assert await status(host="other", x_forwarded_for="203.0.113.9") == 401
        assert await status(host="taskpod.example.com", authorization="Bearer tp_x") == 200
