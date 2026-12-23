"""Robust starts (BUILD_SPEC 9 and 15.1): sandboxes that die right after they start are started
again, and a base branch that does not exist is refused at submit time."""

import json
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from conftest import make_settings
from taskpod import branches, early_death, service
from taskpod import worker as worker_mod
from taskpod.db import repo
from taskpod.db.models import ScopeMessage, ScopeSession, Task, User
from taskpod.k8s.watch import PodState
from taskpod.worker import Worker
import test_web
from test_scope import TURN, _load, _scope
from test_web import TASK, csrf
from test_worker import events, load, submit

web = test_web.web  # the shared app fixture

SIGTERM_RESULT = json.dumps({"result": "error", "summary": "The runner was stopped (SIGTERM) before it finished"})


@pytest.fixture(autouse=True)
def _fresh_branch_cache():
    branches.forget()
    yield
    branches.forget()


@pytest.fixture
def no_backoff(monkeypatch):
    monkeypatch.setattr(early_death, "BACKOFF_SECONDS", (0, 0))


def _pod(**kw) -> PodState:
    return PodState(**{"name": "p", "phase": "Failed", "started": True, "terminated": True, **kw})


# Early death: which pod endings count (no database)

def test_early_death_classification():
    ed = early_death.early_death
    assert ed(_pod(exit_code=143, ran_seconds=0.01), None, None, None, []).startswith("the pod was killed")
    assert ed(_pod(exit_code=137), None, None, None, ["[taskpod] cloning"]) is not None
    assert "could not start (ContainerCannotRun)" in ed(_pod(exit_code=128, terminated_reason="ContainerCannotRun"),
                                                        None, None, None, ["TASKPOD_STEP claude Run"])
    assert "SIGTERM" in ed(_pod(exit_code=1, ran_seconds=3), "error", json.loads(SIGTERM_RESULT)["summary"], None,
                           ["TASKPOD_STEP clone Clone acme/shop (main)"])
    # Real failures stay failures
    assert ed(_pod(exit_code=143), None, None, None, ["TASKPOD_STEP clone x", "TASKPOD_STEP claude Run"]) is None
    assert ed(_pod(exit_code=143, ran_seconds=300), None, None, None, []) is None  # not "at start"
    assert ed(_pod(exit_code=1), "token_rejected", "rejected", None, []) is None
    assert ed(_pod(exit_code=1), "error", "jq failed", None, []) is None
    assert ed(_pod(exit_code=1), None, None, None, []) is None  # not killed
    assert ed(_pod(exit_code=1), "error", SIGTERM_RESULT, "claude/task-1", []) is None  # saved partial work
    assert ed(PodState(name="p", phase="Running", started=True), None, None, None, []) is None
    assert early_death.agent_started(["TASKPOD_STEP answer Answer"])  # the scope runner's agent step
    assert [early_death.backoff(n) for n in (1, 2, 3)] == [10, 30, 30]


# Scoping chats

async def test_scope_turn_restarts_after_an_early_death(sessions, user, cluster, git, no_backoff):
    worker = Worker(make_settings(), sessions, cluster, git)
    sid = await _scope(sessions, user)
    await worker.tick()
    sc, _ = await _load(sessions, sid)
    first = sc.job_name
    cluster.start_pod(first)
    cluster.terminate(first, None, exit_code=143, ran_seconds=0.02)
    cluster.fail_job(first, "BackoffLimitExceeded")
    await worker.tick()
    sc, msgs = await _load(sessions, sid)
    assert first not in cluster.jobs and first not in cluster.secrets
    assert msgs[-1].role == "restart" and "Sandbox restarted" in msgs[-1].text and "exit code 143" in msgs[-1].text
    assert sc.status == "queued"
    # Started again in a new pod on the next tick (no backoff here), with the same conversation
    await worker.tick()
    sc, _ = await _load(sessions, sid)
    assert sc.status == "running" and sc.job_name != first and sc.job_name in cluster.jobs
    prompt = cluster.secrets[sc.job_name].data["prompt.md"]
    assert "Help me scope it." in prompt and "Sandbox restarted" not in prompt

    cluster.start_pod(sc.job_name)
    cluster.log(sc.job_name, "TASKPOD_SCOPE " + json.dumps(TURN))
    cluster.terminate(sc.job_name, json.dumps({"result": "ok", "summary": "x"}))
    await worker.tick()
    sc, msgs = await _load(sessions, sid)
    assert sc.status == "idle" and [m.role for m in msgs] == ["user", "restart", "agent"]


async def test_scope_restarts_are_capped(sessions, user, cluster, git, no_backoff):
    worker = Worker(make_settings(), sessions, cluster, git)
    sid = await _scope(sessions, user)
    await worker.tick()
    for _ in range(early_death.MAX_RESTARTS + 1):
        sc, _ = await _load(sessions, sid)
        cluster.start_pod(sc.job_name)
        cluster.terminate(sc.job_name, SIGTERM_RESULT, exit_code=1, ran_seconds=1)
        await worker.tick()
        await worker.tick()
    sc, msgs = await _load(sessions, sid)
    assert sc.status == "idle" and cluster.jobs == {}
    assert [m.role for m in msgs] == ["user", "restart", "restart", "error"]
    assert "SIGTERM" in msgs[-1].text

    # A new message starts with a fresh restart budget
    async with sessions() as s, s.begin():
        u = await s.get(type(user), user.id)
        await service.add_scope_message(s, make_settings(), u, str(sid), "Try again")
    await worker.tick()
    sc, _ = await _load(sessions, sid)
    cluster.start_pod(sc.job_name)
    cluster.terminate(sc.job_name, None, exit_code=143)
    cluster.fail_job(sc.job_name, "BackoffLimitExceeded")
    await worker.tick()
    sc, msgs = await _load(sessions, sid)
    assert msgs[-1].role == "restart"


async def test_scope_restart_waits_for_its_backoff(sessions, user, cluster, git, monkeypatch):
    worker = Worker(make_settings(), sessions, cluster, git)
    sid = await _scope(sessions, user)
    await worker.tick()
    sc, _ = await _load(sessions, sid)
    cluster.start_pod(sc.job_name)
    cluster.terminate(sc.job_name, None, exit_code=143, ran_seconds=0)
    cluster.fail_job(sc.job_name, "BackoffLimitExceeded")
    await worker.tick()
    await worker.tick()
    sc, msgs = await _load(sessions, sid)
    assert sc.status == "queued" and cluster.jobs == {} and "in 10 s" in msgs[-1].text
    real_now = worker_mod.now
    monkeypatch.setattr(worker_mod, "now", lambda: real_now() + timedelta(seconds=11))
    await worker.tick()
    sc, _ = await _load(sessions, sid)
    assert sc.status == "running" and sc.job_name in cluster.jobs


async def test_real_scope_failure_is_not_restarted(sessions, user, cluster, git, no_backoff):
    worker = Worker(make_settings(), sessions, cluster, git)
    sid = await _scope(sessions, user)
    await worker.tick()
    sc, _ = await _load(sessions, sid)
    cluster.start_pod(sc.job_name)
    cluster.log(sc.job_name, "TASKPOD_STEP clone Clone acme/shop (dev)")
    cluster.log(sc.job_name, "TASKPOD_STEP answer Answer")
    cluster.terminate(sc.job_name, None, exit_code=143, ran_seconds=5)
    cluster.fail_job(sc.job_name, "BackoffLimitExceeded")
    await worker.tick()
    sc, msgs = await _load(sessions, sid)
    assert sc.status == "idle" and msgs[-1].role == "error" and "exit code 143" in msgs[-1].text


async def test_restart_message_shows_in_the_chat(web, cluster, git):
    client, app, _ = web
    c = await client("ann", token=True)
    r = await c.post("/api/scopes", json={"repo": "acme/shop", "message": "Scope it."}, headers=csrf(c))
    sid = uuid.UUID(r.json()["scope_id"])
    async with app.state.sessions() as s, s.begin():
        s.add(ScopeMessage(session_id=sid, role="restart", text="Sandbox restarted: the pod was killed."))
    page = (await c.get(f"/scope/{sid}")).text
    assert 'class="msg notice-msg" role="status">Sandbox restarted: the pod was killed.' in page
    assert (await c.get(f"/api/scopes/{sid}")).json()["messages"][-1]["role"] == "restart"


# Tasks: the same early-death restart, without a new attempt

async def test_task_sandbox_restarts_after_an_early_death(sessions, user, cluster, git, no_backoff):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    first = (await load(sessions, task_id)).job_name
    cluster.start_pod(first)
    await worker.tick()
    cluster.terminate(first, None, exit_code=143, ran_seconds=0.01)
    cluster.fail_job(first, "BackoffLimitExceeded")
    await worker.tick()
    task = await load(sessions, task_id)
    assert task.status == "starting" and task.attempt == 1 and task.job_name == first + "-r1"
    assert first not in cluster.jobs and first not in cluster.secrets
    log = await events(sessions, task_id)
    assert any(line.startswith("[orchestrator] sandbox restarted: the pod was killed") and "Nothing to save" in line
               for line in log)
    assert sum(line.startswith("[orchestrator] starting attempt") for line in log) == 1  # same attempt
    assert task.continue_branch is None  # an early death saves no partial work
    await worker.tick()
    second = first + "-r1"
    assert second in cluster.jobs and second in cluster.secrets
    assert cluster.jobs[second].manifest["spec"]["template"]["spec"]["volumes"][1]["secret"]["secretName"] == second

    await worker.sweep()
    assert second in cluster.jobs  # the restarted Job belongs to the task
    cluster.start_pod(second)
    cluster.log(second, "TASKPOD_STEP claude Run Claude Code")
    cluster.terminate(second, json.dumps({"result": "ok", "commit": "abc", "summary": "done"}))
    await worker.tick()
    await worker.tick()
    task = await load(sessions, task_id)
    assert task.status == "done" and task.attempt == 1


async def test_task_restarts_are_capped_then_pod_error(sessions, user, cluster, git, no_backoff):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    for _ in range(early_death.MAX_RESTARTS + 1):
        name = (await load(sessions, task_id)).job_name
        cluster.start_pod(name)
        cluster.terminate(name, None, exit_code=128, reason="StartError")
        cluster.fail_job(name, "BackoffLimitExceeded")
        await worker.tick()
        await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason, task.attempt) == ("failed", "pod_error", 1)
    assert task.job_name.endswith("-r2") and cluster.jobs == {}
    log = await events(sessions, task_id)
    assert sum("sandbox restarted" in line for line in log) == 2
    assert any("no restart after 2" in line for line in log)


async def test_task_restart_waits_for_backoff(sessions, user, cluster, git, monkeypatch):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.terminate(name, SIGTERM_RESULT, exit_code=1, ran_seconds=2)
    await worker.tick()
    await worker.tick()
    assert cluster.jobs == {} and (await load(sessions, task_id)).status == "starting"
    real_now = worker_mod.now
    monkeypatch.setattr(worker_mod, "now", lambda: real_now() + timedelta(seconds=11))
    await worker.tick()
    assert list(cluster.jobs) == [name + "-r1"]


async def test_task_failure_after_the_agent_started_is_not_restarted(sessions, user, cluster, git, no_backoff):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.log(name, "TASKPOD_STEP claude Run Claude Code")
    cluster.terminate(name, SIGTERM_RESULT, exit_code=1, ran_seconds=2)
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason) == ("failed", "pod_error") and task.job_name == name


# Base branch check

async def test_api_refuses_a_missing_base_branch_and_suggests_the_case_fix(web, cluster, git):
    client, app, _ = web
    git.branches = {"main", "dev"}
    c = await client("ann", token=True)
    r = await c.post("/api/tasks", json={**TASK, "base_branch": "Dev"}, headers=csrf(c))
    assert r.status_code == 422
    body = r.json()
    assert body["code"] == "unknown_branch" and body["suggestion"] == "dev" and body["branch"] == "Dev"
    assert "Did you mean `dev`?" in body["message"]
    r = await c.post("/api/tasks", json={**TASK, "base_branch": "nope"}, headers=csrf(c))
    assert r.status_code == 422 and r.json()["suggestion"] is None and "Did you mean" not in r.json()["message"]
    async with app.state.sessions() as s:
        assert (await s.execute(select(Task))).scalars().all() == []
    r = await c.post("/api/tasks", json={**TASK, "base_branch": "dev"}, headers=csrf(c))
    assert r.status_code == 201

    r = await c.post("/api/scopes", json={"repo": "acme/shop", "message": "Scope it.", "base_branch": "Dev"},
                     headers=csrf(c))
    assert r.status_code == 422 and r.json()["suggestion"] == "dev"


async def test_unreachable_git_host_does_not_block(web, cluster, git):
    client, _, _ = web
    git.branches_down = True
    c = await client("ann", token=True)
    r = await c.post("/api/tasks", json={**TASK, "base_branch": "Dev"}, headers=csrf(c))
    assert r.status_code == 201
    r = await c.get("/api/repos/acme/shop/branches")
    assert r.status_code == 200 and r.json() == {"repo": "acme/shop", "branches": [], "available": False}


async def test_branch_list_endpoint_is_cached_and_limited_to_allowed_repos(web, cluster, git):
    client, _, _ = web
    git.branches = {"main", "dev", "release/1.0"}
    c = await client("ann", token=True)
    r = await c.get("/api/repos/acme/shop/branches")
    assert r.json() == {"repo": "acme/shop", "branches": ["dev", "main", "release/1.0"], "available": True}
    lookups = git.branch_lookups
    git.branches.add("feature")
    assert "feature" not in (await c.get("/api/repos/acme/shop/branches")).json()["branches"]
    assert git.branch_lookups == lookups  # served from the cache
    assert (await c.get("/api/repos/evil/repo/branches")).status_code == 403
    anon = await client()
    assert (await anon.get("/api/repos/acme/shop/branches")).status_code == 401


async def test_task_form_offers_the_case_fix(web, cluster, git):
    client, _, _ = web
    git.branches = {"main", "dev"}
    c = await client("ann", token=True)
    page = (await c.get("/tasks/new")).text
    assert 'list="task-branches"' in page and '<datalist id="task-branches">' in page
    form = {"csrf_token": c.csrf, "repo": "acme/shop", "title": "Fix it", "prompt": "Do it.", "base_branch": "Dev"}
    r = await c.post("/tasks", data=form)
    assert r.status_code == 422
    assert "has no branch `Dev`. Did you mean `dev`?" in r.text.replace("&#96;", "`")
    assert 'name="base_branch_fix" value="dev"' in r.text and 'form="task-form"' in r.text
    r = await c.post("/tasks", data={**form, "base_branch_fix": "dev"})
    assert r.status_code == 303
    task = (await c.get("/api/tasks/" + r.headers["location"].rsplit("/", 1)[1])).json()
    assert task["base_branch"] == "dev"


async def test_scope_form_and_create_task_offer_the_case_fix(web, cluster, git):
    client, app, _ = web
    git.branches = {"main", "dev"}
    c = await client("ann", token=True)
    form = {"csrf_token": c.csrf, "repo": "acme/shop", "base_branch": "Dev", "message": "Scope it."}
    r = await c.post("/scope", data=form)
    assert r.status_code == 422 and 'name="base_branch_fix" value="dev"' in r.text
    r = await c.post("/scope", data={**form, "base_branch_fix": "dev"})
    assert r.status_code == 303

    # A chat created before the check (like chat eeb0be32) still has the wrong case
    async with app.state.sessions() as s, s.begin():
        u = (await s.execute(select(User).where(User.subject == "ann"))).scalar_one()
        sc = ScopeSession(id=uuid.uuid4(), user_id=u.id, repo="acme/shop", base_branch="Dev", status="idle", turn=1,
                          draft=json.dumps({"title": "T", "task_text": "Do the thing."}))
        s.add(sc)
    r = await c.post(f"/scope/{sc.id}/task", data={"csrf_token": c.csrf, "hold": "1"})
    assert r.status_code == 422 and "Did you mean" in r.text.replace("&#96;", "`")
    assert 'name="base_branch_fix" value="dev"' in r.text and 'name="hold" value="1"' in r.text
    r = await c.post(f"/scope/{sc.id}/task", data={"csrf_token": c.csrf, "hold": "1", "base_branch_fix": "dev"})
    assert r.status_code == 303
    async with app.state.sessions() as s:
        task = await s.get(Task, uuid.UUID(r.headers["location"].rsplit("/", 1)[1]))
        sc = await s.get(ScopeSession, sc.id)
    assert (task.base_branch, task.status, sc.base_branch, sc.status) == ("dev", "waiting", "dev", "closed")


async def test_scope_api_create_task_takes_a_base_branch(web, cluster, git):
    client, app, _ = web
    git.branches = {"main", "dev"}
    c = await client("ann", token=True)
    r = await c.post("/api/scopes", json={"repo": "acme/shop", "message": "Scope it.", "base_branch": "dev"},
                     headers=csrf(c))
    sid = uuid.UUID(r.json()["scope_id"])
    async with app.state.sessions() as s, s.begin():
        sc = await s.get(ScopeSession, sid)
        sc.status, sc.base_branch = "idle", "DEV"
        sc.draft = json.dumps({"title": "T", "task_text": "Do it."})
    r = await c.post(f"/api/scopes/{sid}/task", json={}, headers=csrf(c))
    assert r.status_code == 422 and r.json()["suggestion"] == "dev"
    r = await c.post(f"/api/scopes/{sid}/task", json={"base_branch": "dev"}, headers=csrf(c))
    assert r.status_code == 201 and r.json()["base_branch"] == "dev"


async def test_service_without_git_host_skips_the_check(sessions, user):
    async with sessions() as s, s.begin():
        u = await s.get(type(user), user.id)
        u.accepted_notice_at = repo.now()
        task = await service.create_task(s, make_settings(), u, repo_name="acme/shop", title="t", prompt="p",
                                         base_branch="Whatever")
    assert task.base_branch == "Whatever"


def test_pod_state_reports_how_long_the_container_ran():
    from datetime import datetime, timezone

    from kubernetes import client as k8s

    from taskpod.k8s.jobs import CONTAINER
    from taskpod.k8s.watch import pod_state_from

    start = datetime(2026, 11, 25, 10, 0, 0, tzinfo=timezone.utc)
    term = k8s.V1ContainerStateTerminated(exit_code=143, reason="Error", started_at=start,
                                          finished_at=start + timedelta(milliseconds=40))
    pod = k8s.V1Pod(metadata=k8s.V1ObjectMeta(name="p"), status=k8s.V1PodStatus(phase="Failed", container_statuses=[
        k8s.V1ContainerStatus(name=CONTAINER, image="i", image_id="", ready=False, restart_count=0,
                              state=k8s.V1ContainerState(terminated=term))]))
    state = pod_state_from(pod, CONTAINER)
    assert state.terminated and state.exit_code == 143 and state.ran_seconds == pytest.approx(0.04)
    term.started_at = None
    assert pod_state_from(pod, CONTAINER).ran_seconds is None
