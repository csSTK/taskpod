"""Time and usage per attempt (taskpod.usage): recording, the task JSON and pages, the admin summary."""

import json
from datetime import timedelta

import httpx

from conftest import CLAUDE_TOKEN, MASTER_KEY, make_settings
from taskpod import metrics, service, usage, vault
from taskpod.db import repo
from taskpod.db.models import Task, TaskAttempt, User
from taskpod.main import create_app
from taskpod.redact import Redactor
from taskpod.worker import Worker, parse_termination_message
from test_web import SECRET, login, make_user
from test_worker import load, submit

USAGE = {"sessions": 2, "turns": 57, "peak_turns": 50, "input_tokens": 1200, "output_tokens": 34000,
         "cache_read_tokens": 2_500_000, "cache_creation_tokens": 180_000, "cost_usd": 3.4567,
         "models": ["claude-opus-4-6", "claude-haiku-4-5"], "claude_ms": 1_800_000}


async def attempts(sessions, task_id) -> list[TaskAttempt]:
    async with sessions() as s:
        return await usage.attempts_of(s, task_id)


async def run_to_end(worker, cluster, sessions, task_id, message, exit_code=0):
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    await worker.tick()
    cluster.terminate(name, message, exit_code=exit_code)
    await worker.tick()
    await worker.tick()
    return name


def test_parse_usage_keeps_known_fields_and_drops_bad_ones():
    u = usage.parse_usage({**USAGE, "turns": "many", "input_tokens": -5, "cost_usd": float("nan"),
                           "models": ["a", 3, "b"], "extra": 1})
    assert u.turns is None and u.input_tokens == 0 and u.cost_usd is None and u.models == ("a", "b")
    assert u.partial is True  # without a cost the figures are not complete
    assert usage.parse_usage(USAGE).partial is False
    assert usage.parse_usage("nope") is None and usage.parse_usage(None) is None
    result = parse_termination_message(json.dumps({"result": "ok", "usage": USAGE}))
    assert result.usage.turns == 57 and result.usage.cost_usd == 3.4567
    assert parse_termination_message(json.dumps({"result": "ok"})).usage is None


def test_formatting_and_percentiles():
    assert [usage.format_duration(s) for s in (None, 42, 125, 1800, 22_000)] == ["–", "42s", "2m 05s", "30m", "6h 06m"]
    assert [usage.format_tokens(n) for n in (None, 950, 12_345, 2_500_000)] == ["–", "950", "12.3k", "2.5M"]
    assert [usage.format_cost(c) for c in (None, 0.0, 0.004, 12.345)] == ["–", "$0.00", "<$0.01", "$12.35"]
    assert usage.percentile([], 50) is None
    assert usage.percentile([5, 1, 3, 2, 4], 50) == 3
    assert usage.percentile(list(range(1, 11)), 90) == 9


async def test_attempt_records_time_turns_tokens_and_cost(sessions, user, cluster, git):
    worker = Worker(make_settings(max_turns=400), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await run_to_end(worker, cluster, sessions, task_id,
                     json.dumps({"result": "ok", "commit": "abc", "summary": "Done.", "usage": USAGE}))
    assert (await load(sessions, task_id)).status == "done"
    [a] = await attempts(sessions, task_id)
    assert (a.attempt, a.trigger, a.end_reason, a.max_turns) == (1, "submitted", "ok", 400)
    assert a.queued_at <= a.started_at <= a.pod_started_at <= a.ended_at
    assert (a.sessions, a.turns, a.peak_turns, a.output_tokens, a.cost_usd) == (2, 57, 50, 34000, 3.4567)
    assert a.models == "claude-opus-4-6,claude-haiku-4-5" and a.usage_partial is False


async def test_pod_killed_without_a_result_has_unknown_usage(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    await worker.tick()
    cluster.deadline(name)
    async with sessions() as s, s.begin():  # past the grace period
        t = await s.get(Task, task_id)
        t.started_at = repo.now() - timedelta(hours=3)
    await worker.tick()
    assert (await load(sessions, task_id)).failure_reason == "timeout"
    [a] = await attempts(sessions, task_id)
    assert a.end_reason == "timeout" and a.turns is None and a.ended_at is not None
    j = usage.attempt_json(a)
    assert j["usage_known"] is False and j["api_equivalent_cost_usd"] is None


async def test_each_requeue_opens_an_attempt_with_its_trigger(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    # 1: questions; 2: answered, then the turn limit with an estimate; 3: run again; 4: cancelled
    await run_to_end(worker, cluster, sessions, task_id, json.dumps({"result": "needs_input"}), exit_code=1)
    async with sessions() as s, s.begin():
        await repo.answer_task(s, await s.get(Task, task_id), "Use ISO dates.", Redactor())
    partial = {"sessions": 1, "turns": 81, "peak_turns": 81, "output_tokens": 900, "partial": True}
    await run_to_end(worker, cluster, sessions, task_id,
                     json.dumps({"result": "max_turns", "summary": "x", "usage": partial}), exit_code=1)
    async with sessions() as s, s.begin():
        await repo.rerun_task(s, await s.get(Task, task_id))
    await worker.tick()
    cluster.start_pod((await load(sessions, task_id)).job_name)
    await worker.tick()
    assert (await load(sessions, task_id)).status == "running"
    rows = await attempts(sessions, task_id)
    assert [(a.attempt, a.trigger, a.end_reason) for a in rows] == [
        (1, "submitted", "needs_input"), (2, "answers", "max_turns"), (3, "run_again", None)]
    assert rows[1].turns == 81 and rows[1].usage_partial is True and rows[1].cost_usd is None
    async with sessions() as s, s.begin():
        await service.cancel_task(s, await s.get(User, user.id), str(task_id))
    rows = await attempts(sessions, task_id)
    assert rows[2].end_reason == "cancelled" and rows[2].turns is None
    totals = usage.totals(rows)
    assert totals["turns"] == 81 and totals["attempts"] == 3 and totals["complete"] is False


async def test_plan_limit_resume_and_revise_triggers(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await run_to_end(worker, cluster, sessions, task_id,
                     json.dumps({"result": "plan_limit", "resets_at": 1, "usage": USAGE}), exit_code=1)
    assert (await load(sessions, task_id)).status == "waiting"
    async with sessions() as s, s.begin():
        await repo.resume_task(s, await s.get(Task, task_id), "plan limit reset")
    async with sessions() as s, s.begin():
        task = await s.get(Task, task_id)
        task.status, task.pr_url = "done", "https://github.com/acme/shop/pull/9"
        await repo.revise_task(s, task, "Please rename it.", "revision")
    rows = await attempts(sessions, task_id)
    assert [(a.trigger, a.end_reason) for a in rows] == [
        ("submitted", "plan_limit"), ("plan_limit_resume", None), ("revise", None)]


async def test_held_task_queue_wait_starts_when_it_is_started(sessions, user, cluster, git):
    async with sessions() as s, s.begin():
        task = await repo.create_task(s, user=user, repo="acme/shop", title="t", prompt="p", pipeline="plain",
                                      hold=True)
        task_id = task.id
    [a] = await attempts(sessions, task_id)
    assert a.queued_at is None
    async with sessions() as s, s.begin():
        await service.start_task(s, make_settings(), await s.get(User, user.id), str(task_id))
    [a] = await attempts(sessions, task_id)
    assert a.queued_at is not None and a.started_at is None


async def test_task_json_page_list_and_admin_summary(sessions, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    ann = await make_user(sessions, "ann", admin=True)
    async with sessions() as s, s.begin():
        u = await s.get(User, ann.id)
        u.has_token, u.accepted_notice_at = True, repo.now()
    await cluster.write_user_secret(vault.user_secret_name(ann.id),
                                    vault.encrypt(vault.load_master_key(MASTER_KEY), ann.id, CLAUDE_TOKEN))
    task_id = await submit(sessions, u)
    await run_to_end(worker, cluster, sessions, task_id,
                     json.dumps({"result": "max_turns", "summary": "x", "usage": USAGE}), exit_code=1)
    app = create_app(make_settings(session_secret=SECRET), sessions, cluster, git, start_worker=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
        await login(c, "ann")
        data = (await c.get(f"/api/tasks/{task_id}")).json()
        assert data["usage"]["totals"]["turns"] == 57
        assert data["usage"]["totals"]["api_equivalent_cost_usd"] == 3.4567
        [a] = data["usage"]["attempts"]
        assert (a["trigger"], a["end_reason"], a["turns"], a["max_turns"]) == ("submitted", "max_turns", 57, 80)
        assert a["run_seconds"] is not None and a["models"] == ["claude-opus-4-6", "claude-haiku-4-5"]
        listed = (await c.get("/api/tasks")).json()["tasks"]
        assert listed[0]["usage"]["totals"]["turns"] == 57
        page = (await c.get(f"/tasks/{task_id}")).text
        assert "Time and usage" in page and "API-equivalent cost" in page and "Hit max turns" in page
        assert "$3.46" in page
        assert "57 turns" in (await c.get("/tasks")).text
        admin = (await c.get("/admin")).text
        assert "Runs in the last 30 days" in admin and "100%" in admin
        assert "100% of plain runs hit max_turns (80)" in admin
        text = (await c.get("/metrics")).text
        assert 'taskpod_attempts_last_30d{end_reason="max_turns",pipeline="plain"} 1.0' in text


async def test_summary_shares_percentiles_and_hints(sessions, user):
    async with sessions() as s, s.begin():
        task = await repo.create_task(s, user=user, repo="acme/shop", title="t", prompt="p", pipeline="wavework")
        await s.execute(TaskAttempt.__table__.delete().where(TaskAttempt.task_id == task.id))
        end = repo.now()
        for i in range(20):
            reason = "max_turns" if i < 3 else "ok"
            s.add(TaskAttempt(task_id=task.id, attempt=i + 1, trigger="submitted", started_at=end - timedelta(hours=2),
                              pod_started_at=end - timedelta(minutes=10 * (i + 1)), ended_at=end, end_reason=reason,
                              turns=20 * (i + 1), cost_usd=1.0))
        s.add(TaskAttempt(task_id=task.id, attempt=99, trigger="submitted", started_at=end - timedelta(days=40),
                          ended_at=end - timedelta(days=31), end_reason="timeout"))  # outside the window
    async with sessions() as s:
        [item] = await usage.summary(s, repo.now(), make_settings(max_turns=400, wavework_timeout_seconds=28800))
    assert (item["pipeline"], item["tasks"], item["runs"]) == ("wavework", 1, 20)
    assert item["median_turns"] == 200 and item["p90_turns"] == 360
    assert item["median_seconds"] == 6000 and item["p90_seconds"] == 10800
    assert item["max_turns_share"] == 0.15 and item["timeout_share"] == 0 and item["cost_usd"] == 20.0
    assert item["hints"][0] == "15% of wavework runs hit max_turns (400): raise TASKPOD_MAX_TURNS, or split such tasks."
    assert item["hints"][1] == "No wavework run hit the time limit; 90% took at most 3h 00m of 8h 00m."


async def test_ended_attempt_is_observed_in_the_histograms(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    labels = {"pipeline": "plain", "end_reason": "ok"}
    before = metrics.REGISTRY.get_sample_value("taskpod_attempt_turns_count", labels) or 0
    cost_before = metrics.REGISTRY.get_sample_value(
        "taskpod_attempt_api_equivalent_cost_usd_total", {"pipeline": "plain"}) or 0
    await run_to_end(worker, cluster, sessions, task_id,
                     json.dumps({"result": "ok", "commit": "abc", "usage": USAGE}))
    assert metrics.REGISTRY.get_sample_value("taskpod_attempt_turns_count", labels) == before + 1
    assert metrics.REGISTRY.get_sample_value("taskpod_attempt_duration_seconds_count", labels) >= 1
    assert metrics.REGISTRY.get_sample_value(
        "taskpod_attempt_api_equivalent_cost_usd_total", {"pipeline": "plain"}) == cost_before + 3.4567
