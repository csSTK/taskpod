"""Task steps that must hold when a sandbox misbehaves or Kubernetes or the Git host fails (BUILD_SPEC 9)."""

import dataclasses
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from kubernetes.client.rest import ApiException
from sqlalchemy import select

from conftest import make_settings
from taskpod import questions, scope, service, usage, wavework
from taskpod.db import repo
from taskpod.db.models import ScopeMessage, ScopeSession, Task, TaskAttempt, TaskEvent
from taskpod.git.base import Comparison, GitHostError
from taskpod.k8s.watch import LogLine, parse_log
from taskpod.worker import Worker, parse_termination_message
from test_worker import events, load, ok_message, submit

HUGE = "1" * 5000  # json.loads refuses it with a ValueError that is no JSONDecodeError
DEEP = "[" * 200_000


def now():
    return datetime.now(timezone.utc)


async def change(sessions, task_id, **fields):
    async with sessions() as s, s.begin():
        task = await s.get(Task, task_id)
        for k, v in fields.items():
            setattr(task, k, v)


async def running(worker, cluster, sessions, user, **kw):
    task_id = await submit(sessions, user, **kw)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    await worker.tick()
    assert (await load(sessions, task_id)).status == "running"
    return task_id, name


# Sandbox output

@pytest.mark.parametrize("message", [
    {"result": "ok", "commit": "abc", "summary": "a\0b\ud800"},
    {"result": "ok", "commit": {"a": 1}, "summary": {"a": 1}},
    {"result": "ok", "commit": "abc", "summary": "s",
     "usage": {"turns": 10**400, "sessions": 2**40, "cost_usd": 10**400, "models": ["m\0"]}},
])
async def test_malformed_results_do_not_block_a_task(sessions, user, cluster, git, message):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id, name = await running(worker, cluster, sessions, user)
    cluster.log(name, "abc\0def")
    cluster.terminate(name, json.dumps(message))
    await worker.tick()
    assert (await load(sessions, task_id)).status in ("pushing", "done")
    assert "[runner] abcdef" in await events(sessions, task_id)


def test_termination_message_is_checked():
    assert parse_termination_message('{"result": "ok", "resets_at": ' + HUGE + "}") is None
    assert parse_termination_message(DEEP) is None
    r = parse_termination_message(json.dumps({"result": "ok", "commit": "rm -rf", "summary": ["x"]}))
    assert (r.commit, r.summary) == (None, None)
    u = usage.parse_usage({"turns": 10**12, "input_tokens": 10**12})
    assert (u.turns, u.input_tokens) == (2**31 - 1, 10**12)


def test_only_line_feeds_end_a_log_line():
    lines = parse_log("2026-01-01T00:00:00Z x\r2099-01-01T00:00:00Z done\n"
                      "2026-01-01T00:00:01Z TASKPOD_QUESTIONS [\"a\u2028b\"]\r\n2026-01-01T00:00:02Z \0z\n")
    assert [line.text for line in lines] == ["x\r2099-01-01T00:00:00Z done", 'TASKPOD_QUESTIONS ["a\u2028b"]', "z"]
    assert max(line.at.year for line in lines) == 2026


async def test_a_wrong_time_in_an_earlier_attempt_hides_nothing(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id, name = await running(worker, cluster, sessions, user)
    cluster.jobs[name].logs.append(LogLine(at=datetime(2099, 1, 1, tzinfo=timezone.utc), text="future"))
    cluster.terminate(name, json.dumps({"result": "max_turns"}), exit_code=1)
    await worker.tick()
    async with sessions() as s, s.begin():
        await service.rerun_task(s, make_settings(), user, str(task_id))
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.log(name, "second attempt")
    await worker.tick()
    await worker.tick()
    assert (await events(sessions, task_id)).count("[runner] second attempt") == 1


async def test_a_scope_reply_with_nul_is_kept(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    async with sessions() as s, s.begin():
        sc = ScopeSession(id=uuid.uuid4(), user_id=user.id, repo="acme/shop", base_branch="main", status="queued", turn=0)
        s.add(sc)
        await s.flush()
        s.add(ScopeMessage(session_id=sc.id, role="user", text="NUL bytes?"))
    await worker.tick()
    name = next(iter(cluster.jobs))
    cluster.start_pod(name)
    cluster.log(name, scope.MARKER + json.dumps({"reply": "a \0 byte \ud800", "draft": {"title": "t\0"}}))
    cluster.terminate(name, json.dumps({"result": "ok"}))
    await worker.tick()
    async with sessions() as s:
        last = (await s.execute(select(ScopeMessage).order_by(ScopeMessage.id.desc()).limit(1))).scalar_one()
        assert (last.role, last.text) == ("agent", "a  byte")
        assert scope.load_draft((await s.get(ScopeSession, sc.id)).draft)["title"] == "t"
    assert cluster.jobs == {} and cluster.secrets == {}


@pytest.mark.parametrize("raw", [f"[{HUGE}]", DEEP, '[{"id": {"a": 1}, "question": "a\\u0000\\ud800b"}]'])
def test_malformed_questions_never_raise(raw):
    task = Task(id=uuid.uuid4(), user_id=uuid.uuid4(), title="t", prompt="p", repo="acme/shop", work_branch="w",
                status="cancelled", questions=raw)
    items = service.task_json(task)["question_items"]
    json.dumps(items, ensure_ascii=False).encode()
    assert len(items) == 1


@pytest.mark.parametrize("answers", ['[{"id": "a", "note": 5}]', '[{"id": "a", "choice": ["x"]}]', '[{"id": ["a"]}]',
                                     f"[{HUGE}]"])
def test_plain_answers_that_look_like_json(answers):
    lines = questions.format_round('[{"id": "a", "question": "Which?"}]', answers)
    assert lines[-1] == answers


@pytest.mark.parametrize("payload", ['{"k": "agent", "id": "x", "role": ["a"]}', '{"k": "agent", "id": "x", "role": {}}',
                                     '{"k": "bead", "id": "e2e-x1\u00b23"}', DEEP])
def test_malformed_wavework_lines(payload):
    row = (1, now(), "orchestrator", "starting attempt 1"), (2, now(), "runner", wavework.MARKER + payload), \
        (3, now(), "runner", wavework.MARKER + '{"k": "bead", "id": "e2e-x1.2"}')
    wavework.derive(list(row), "running")


async def test_a_broken_wavework_panel_is_left_out(sessions, user, monkeypatch):
    task_id = await submit(sessions, user, pipeline="wavework")
    monkeypatch.setattr(wavework, "derive", lambda *a: 1 / 0)
    async with sessions() as s:
        assert await wavework.load(s, await s.get(Task, task_id)) is None


# Results outlive a crash and an outage

async def test_a_failed_commit_keeps_the_sandbox_and_its_result(sessions, user, cluster, git, monkeypatch):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id, name = await running(worker, cluster, sessions, user)
    cluster.terminate(name, ok_message())
    with monkeypatch.context() as m:
        real = Worker._to_pushing

        async def crash(self, s, task):
            await real(self, s, task)
            raise ConnectionError("Postgres restarts")
        m.setattr(Worker, "_to_pushing", crash)
        await worker._guard(task_id, worker.reconcile_pod_task)
    assert (await load(sessions, task_id)).status == "running" and name in cluster.jobs
    await worker.tick()
    await worker.tick()
    task = await load(sessions, task_id)
    assert task.status == "done" and task.pr_url and cluster.jobs == {} and cluster.secrets == {}


async def test_sweep_goes_on_after_one_failed_deletion(sessions, user, cluster, git, monkeypatch):
    worker = Worker(make_settings(), sessions, cluster, git)
    _, a = await running(worker, cluster, sessions, user)
    _, b = await running(worker, cluster, sessions, user)
    for name in (a, b):
        cluster.terminate(name, json.dumps({"result": "max_turns"}), exit_code=1)
    real = cluster.delete_job

    async def flaky(name):
        if name == a:
            raise ApiException(status=500)
        await real(name)
    monkeypatch.setattr(cluster, "delete_job", flaky)
    await worker.tick()
    assert list(cluster.jobs) == [a]


@pytest.mark.parametrize("gone", ["job", "pod"])
@pytest.mark.parametrize("status", ["starting", "running"])
async def test_pushed_work_is_found_when_the_sandbox_is_gone(sessions, user, cluster, git, gone, status):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    task = await load(sessions, task_id)
    await change(sessions, task_id, status=status)
    git.pushed_branches.add(task.work_branch)
    if gone == "job":
        cluster.jobs.clear()
        cluster.secrets.clear()
    else:
        cluster.fail_job(task.job_name, "BackoffLimitExceeded")
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason, task.continue_branch) == ("failed", "pod_error", task.work_branch)
    assert cluster.jobs == {}  # and no second run


async def test_the_search_for_pushed_work_waits_for_the_git_host(sessions, user, cluster, git, monkeypatch):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id, name = await running(worker, cluster, sessions, user)
    git.pushed_branches.add((await load(sessions, task_id)).work_branch)
    cluster.jobs.clear()
    real = git.branch_exists

    async def down(*args):
        git._check_up()
        return await real(*args)
    monkeypatch.setattr(git, "branch_exists", down)
    git.down = True
    await worker.tick()
    assert (await load(sessions, task_id)).status == "running"
    git.down = False
    next(iter(worker._git_retries.values())).next_at = 0
    await worker.tick()
    task = await load(sessions, task_id)
    assert task.status == "failed" and task.continue_branch == task.work_branch


# Unreadable logs

async def test_unreadable_logs_do_not_stop_the_deadline(sessions, user, cluster, git, monkeypatch):
    worker = Worker(make_settings(task_timeout_seconds=30), sessions, cluster, git)
    task_id, name = await running(worker, cluster, sessions, user)

    async def unreachable(*args, **kwargs):
        raise ApiException(status=500, reason="node is down")
    monkeypatch.setattr(cluster, "pod_logs", unreachable)
    cluster.jobs[name].state = dataclasses.replace(cluster.jobs[name].state, failed_reason="DeadlineExceeded",
                                                   failed_at=now() - timedelta(minutes=5))
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason) == ("failed", "timeout")


async def test_an_ended_pod_waits_a_little_for_its_log(sessions, user, cluster, git, monkeypatch):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id, name = await running(worker, cluster, sessions, user)
    cluster.terminate(name, ok_message())
    job = cluster.jobs[name]
    job.pod = dataclasses.replace(job.pod, finished_at=now())
    cluster.log(name, "last words")
    with monkeypatch.context() as m:
        async def unreachable(*args, **kwargs):
            raise ApiException(status=502)
        m.setattr(cluster, "pod_logs", unreachable)
        await worker.tick()
        assert (await load(sessions, task_id)).status == "running"
    await worker.tick()
    assert (await load(sessions, task_id)).status == "pushing"
    assert "[runner] last words" in await events(sessions, task_id)


# Kubernetes refuses the sandbox

def api_error(status, message):
    exc = ApiException(status=status, reason="Forbidden")
    exc.body = json.dumps({"kind": "Status", "message": message})
    return exc


async def test_a_refused_job_fails_the_task_with_the_reason(sessions, user, cluster, git, monkeypatch):
    async def refuse(manifest):
        raise api_error(403, "admission webhook denied the request: no gVisor")
    monkeypatch.setattr(cluster, "create_job", refuse)
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason) == ("failed", "internal")
    assert "admission webhook denied the request: no gVisor" in task.failure_detail and cluster.secrets == {}


@pytest.mark.parametrize("error", [api_error(500, "etcd is slow"), api_error(403, 'jobs is forbidden: exceeded quota: q')])
async def test_a_passing_error_is_retried_with_pauses(sessions, user, cluster, git, monkeypatch, error):
    async def fail(manifest):
        raise error
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    with monkeypatch.context() as m:
        m.setattr(cluster, "create_job", fail)
        for _ in range(5):
            await worker.tick()
        assert len(git.minted) == 1
    assert sum("trying again until it does" in e for e in await events(sessions, task_id)) == 1
    next(iter(worker._kube_retries.values())).next_at = 0
    await worker.tick()
    assert len(cluster.jobs) == 1 and worker._kube_retries == {}


async def test_a_refused_scoping_sandbox_ends_the_turn(sessions, user, cluster, git, monkeypatch):
    async def refuse(manifest):
        raise api_error(422, "invalid Job")
    monkeypatch.setattr(cluster, "create_job", refuse)
    async with sessions() as s, s.begin():
        sc = ScopeSession(id=uuid.uuid4(), user_id=user.id, repo="acme/shop", base_branch="main", status="queued", turn=0)
        s.add(sc)
        await s.flush()
        s.add(ScopeMessage(session_id=sc.id, role="user", text="hi"))
    await Worker(make_settings(), sessions, cluster, git).tick()
    async with sessions() as s:
        assert (await s.get(ScopeSession, sc.id)).status == "idle"
        assert "invalid Job" in (await s.execute(select(ScopeMessage.text).order_by(ScopeMessage.id.desc()).limit(1))).scalar_one()


async def test_a_repository_removed_from_the_values_gets_no_token(sessions, user, cluster, git):
    task_id = await submit(sessions, user)
    await Worker(make_settings(allowed_repos=("acme/other",)), sessions, cluster, git).tick()
    task = await load(sessions, task_id)
    assert task.status == "failed" and "no longer an allowed repository" in task.failure_detail
    assert git.minted == [] and cluster.jobs == {}


# Attempts

async def test_a_later_attempt_keeps_its_grace_period(sessions, user, cluster, git):
    worker = Worker(make_settings(task_timeout_seconds=30), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await change(sessions, task_id, status="needs_input", started_at=now() - timedelta(hours=6), plan_limit_resumes=6)
    async with sessions() as s, s.begin():
        await service.answer_task(s, user, str(task_id), "Yes.")
    await worker.tick()
    task = await load(sessions, task_id)
    assert task.plan_limit_resumes == 0
    cluster.start_pod(task.job_name)
    cluster.fail_job(task.job_name, "DeadlineExceeded")
    await worker.tick()
    assert (await load(sessions, task_id)).status == "running"  # the pod still saves its work


async def test_a_revision_starts_with_all_plan_limit_resumes(sessions, user):
    task_id = await submit(sessions, user)
    await change(sessions, task_id, status="cancelled", plan_limit_resumes=6, resume_at=now(), pr_url="https://x/pull/1")
    async with sessions() as s, s.begin():
        await repo.revise_task(s, await s.get(Task, task_id), "do it", "revision")
    task = await load(sessions, task_id)
    assert (task.plan_limit_resumes, task.resume_at) == (0, None)


async def paused_behind(sessions, user, resume_at):
    first, second = await submit(sessions, user), await submit(sessions, user)
    await change(sessions, first, status="needs_input")
    await change(sessions, second, status="waiting", resume_at=resume_at)
    async with sessions() as s, s.begin():
        await usage.end_attempt(s, await s.get(Task, second), "plan_limit", now())
        await service.set_dependency(s, make_settings(), user, str(second), str(first), "done")
    return first, second


async def test_a_paused_task_waits_for_its_dependency_too(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    first, second = await paused_behind(sessions, user, now() - timedelta(minutes=1))
    await worker.tick()
    assert (await load(sessions, second)).status == "waiting"
    await change(sessions, first, status="done", pr_url="https://github.com/acme/shop/pull/7")
    await worker.tick()
    task = await load(sessions, second)
    assert (task.status, task.attempt, task.resume_at, task.depends_pending) == ("starting", 2, None, None)
    async with sessions() as s:
        row = (await s.execute(select(TaskAttempt).where(TaskAttempt.task_id == second, TaskAttempt.attempt == 2))).scalar_one()
        assert row.ended_at is None


async def test_a_finished_dependency_does_not_end_the_plan_limit_pause(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    first, second = await paused_behind(sessions, user, now() + timedelta(hours=1))
    await change(sessions, first, status="done", pr_url="https://github.com/acme/shop/pull/7")
    await worker.tick()
    task = await load(sessions, second)
    assert (task.status, task.attempt, task.depends_pending) == ("waiting", 1, None) and task.resume_at


# Dependents of a task whose later attempt failed

@pytest.mark.parametrize("status,reason", [("failed", "no_changes"), ("failed", "timeout"), ("failed", "pr_failed"),
                                           ("failed", "merge_conflicts"), ("cancelled", None)])
async def test_an_open_pull_request_keeps_its_dependents(sessions, user, cluster, git, status, reason):
    worker = Worker(make_settings(), sessions, cluster, git)
    pr = "https://github.com/acme/shop/pull/7"
    first, second = await submit(sessions, user), await submit(sessions, user)
    async with sessions() as s, s.begin():
        await service.set_dependency(s, make_settings(), user, str(second), str(first), "merged")
    await change(sessions, first, status=status, failure_reason=reason, pr_url=pr, dismissed_at=now())
    await worker.release_dependents(poll_merges=True)
    assert (await load(sessions, second)).status == "waiting"
    git.merged.add(pr)
    await worker.release_dependents(poll_merges=True)
    assert (await load(sessions, second)).status == "queued"


async def test_a_closed_pull_request_cancels_its_dependents(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    first, second = await submit(sessions, user), await submit(sessions, user)
    async with sessions() as s, s.begin():
        await service.set_dependency(s, make_settings(), user, str(second), str(first), "merged")
    await change(sessions, first, status="failed", failure_reason="timeout", pr_state="closed",
                 pr_url="https://github.com/acme/shop/pull/7")
    await worker.release_dependents(poll_merges=True)
    assert (await load(sessions, second)).status == "cancelled"
    # Run again: waits again only for a pull request that is still open.
    for state, expected in (("closed", None), (None, "merged")):
        await change(sessions, first, pr_state=state)
        await change(sessions, second, status="cancelled", depends_pending="merged")
        async with sessions() as s, s.begin():
            assert (await service.rerun_task(s, make_settings(), user, str(second))).depends_pending == expected


# Stale work branches

async def stale(sessions, user, **fields):
    task_id = await submit(sessions, user)
    await change(sessions, task_id, status="cancelled", finished_at=now() - timedelta(days=30), **fields)
    return task_id


async def test_a_task_continued_during_the_cleanup_keeps_its_branch(sessions, user, cluster, git, monkeypatch):
    worker = Worker(make_settings(branch_retention_days=7), sessions, cluster, git)
    ids = [await stale(sessions, user), await stale(sessions, user)]
    branches = [(await load(sessions, i)).work_branch for i in ids]
    for i, b in zip(ids, branches):
        await change(sessions, i, continue_branch=b)
    real = git.delete_branch

    async def slow(repo_name, branch):
        other = ids[1 - branches.index(branch)]
        if (await load(sessions, other)).status == "cancelled":  # the user presses Continue meanwhile
            async with sessions() as s, s.begin():
                await service.rerun_task(s, make_settings(), user, str(other))
        return await real(repo_name, branch)
    monkeypatch.setattr(git, "delete_branch", slow)
    await worker.delete_stale_branches()
    tasks = [await load(sessions, i) for i in ids]
    assert len(git.deleted_branches) == 1
    kept = next(t for t in tasks if t.status == "queued")
    assert kept.branch_deleted_at is None and kept.work_branch not in git.deleted_branches


async def test_kept_and_failing_branches_are_not_asked_for_every_time(sessions, user, cluster, git, monkeypatch):
    worker = Worker(make_settings(branch_retention_days=7), sessions, cluster, git)
    task_id = await stale(sessions, user)
    await change(sessions, task_id, status="failed", failure_reason="timeout")
    t = await load(sessions, task_id)
    git.pushed_branches.add(t.work_branch)
    git.comparisons[(t.base_branch, t.work_branch)] = Comparison(status="ahead", ahead_by=1, behind_by=0, head_sha="a" * 40)
    await worker.delete_stale_branches()
    lookups = git.branch_lookups
    await worker.delete_stale_branches()
    assert git.branch_lookups == lookups == 1

    async def down(*args):
        git.deleted_branches.append("tried")
        raise GitHostError("no access")
    await stale(sessions, user)
    monkeypatch.setattr(git, "delete_branch", down)
    await worker.delete_stale_branches()
    await worker.delete_stale_branches()
    assert git.deleted_branches == ["tried"]


async def test_one_failing_housekeeping_step_does_not_stop_the_others(sessions, user, cluster, git, monkeypatch):
    worker = Worker(make_settings(event_retention_days=1), sessions, cluster, git)
    task_id = await stale(sessions, user)

    async def broken():
        raise RuntimeError("boom")
    monkeypatch.setattr(worker, "expire_needs_input", broken)
    await worker.housekeeping()
    async with sessions() as s:
        left = (await s.execute(select(TaskEvent.line).where(TaskEvent.task_id == task_id))).scalars().all()
    assert all("deleted work branch" in line for line in left) and git.deleted_branches
