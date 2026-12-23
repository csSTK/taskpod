"""Operations: rollbacks, timeouts of Kubernetes calls, the liveness check, pods that do not start,
the egress proxy's address, and the preflight probe."""

import os
import socket
import subprocess
import sys
import time
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace as NS

import httpx
import pytest
from kubernetes import client as k8s
from kubernetes.client.rest import ApiException
from sqlalchemy import select, text

from conftest import make_settings
from fakes import utcnow
from taskpod import main, preflight, service, worker as worker_mod
from taskpod.config import Settings
from taskpod.db.models import ScopeMessage, ScopeSession, User
from taskpod.git.github import GitHubApp, api_base_for
from taskpod.k8s import cluster as cluster_mod
from taskpod.k8s import jobs
from taskpod.k8s.watch import PodState, job_state_from, pod_state_from
from taskpod.worker import Worker
from test_sec_jobs import PROXY, REQUIRED_ENV
from test_web import SECRET
from test_worker import events, load, submit


@pytest.fixture(autouse=True)
def _no_cached_address():
    jobs._proxy_address_cache.clear()
    yield
    jobs._proxy_address_cache.clear()


# Settings

def test_event_retention_zero_keeps_log_lines():
    assert Settings.from_env({**REQUIRED_ENV, "TASKPOD_EVENT_RETENTION_DAYS": "0"}).event_retention_days == 0


def test_api_host():
    assert api_base_for("github.com") == api_base_for("github.com", "other.example.com") == "https://api.github.com"
    assert api_base_for("ghe.example.com") == "https://ghe.example.com/api/v3"
    assert api_base_for("ghe.example.com", "api.example.com") == "https://api.example.com/api/v3"
    assert api_base_for("acme.ghe.com", "api.acme.ghe.com") == "https://api.acme.ghe.com"
    s = Settings.from_env({**REQUIRED_ENV, "TASKPOD_GIT_HOST": "ghe.example.com", "TASKPOD_GIT_API_HOST": "api.example.com"})
    from taskpod.git.app_setup import AppProvider
    app = AppProvider(s)._app
    assert isinstance(app, GitHubApp) and str(app._client.base_url) == "https://api.example.com/api/v3/"


# Rollback

async def test_migrate_accepts_a_newer_schema(sessions, database_url):
    async def revision(value=None):
        async with sessions() as s, s.begin():
            if value:
                await s.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": value})
            return await s.scalar(text("SELECT version_num FROM alembic_version"))

    current = await revision()
    try:
        await revision("9999")
        done = subprocess.run([sys.executable, "-m", "taskpod.cli", "migrate"], capture_output=True, text=True,
                              env={**os.environ, "TASKPOD_DATABASE_URL": database_url})
        assert done.returncode == 0, done.stderr
        assert "newer than this version" in done.stderr and "9999" in done.stderr
        assert await revision() == "9999"
    finally:
        await revision(current)


# Kubernetes calls end, and a stuck loop is noticed

async def test_a_kubernetes_call_without_an_answer_ends(monkeypatch):
    monkeypatch.setattr(cluster_mod, "REQUEST_TIMEOUT", (1, 1))
    with socket.create_server(("127.0.0.1", 0)) as server:  # accepts, never answers
        config = k8s.Configuration(host=f"http://127.0.0.1:{server.getsockname()[1]}")
        config.retries = False
        cluster = cluster_mod.Cluster("sandbox", "system")
        cluster._batch = k8s.BatchV1Api(k8s.ApiClient(config))
        started = time.monotonic()
        with pytest.raises(Exception, match="(?i)time"):
            await cluster.get_job("x")
        assert time.monotonic() - started < 10


async def test_a_kubernetes_call_has_a_total_limit(monkeypatch):
    monkeypatch.setattr(cluster_mod, "CALL_TIMEOUT_SECONDS", 0.1)
    cluster = cluster_mod.Cluster("sandbox", "system")
    with pytest.raises(TimeoutError):
        await cluster._call(lambda _request_timeout: time.sleep(1))


async def test_healthz_fails_only_when_the_loop_is_stuck(sessions, cluster, git, monkeypatch):
    made = []

    async def idle(self):
        made.append(self)

    monkeypatch.setattr(Worker, "run_forever", idle)
    app = main.create_app(make_settings(session_secret=SECRET), sessions, cluster, git, start_worker=True)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
        assert (await c.get("/healthz")).status_code == 200
        made[0]._progress_at -= worker_mod.STALL_SECONDS + 1
        assert (await c.get("/healthz")).status_code == 503


async def test_every_task_step_counts_as_progress(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    worker._progress_at -= worker_mod.STALL_SECONDS + 1
    assert worker.stalled

    async def fails(task_id):
        raise RuntimeError("the API server is down")

    await worker._guard(await submit(sessions, user), fails)
    assert not worker.stalled


# Pods that do not start

def _pending(name, *, age=300, reason="Unschedulable", message="0/3 nodes are available: 3 Insufficient cpu."):
    return PodState(name=f"{name}-pod", phase="Pending", waiting_reason=reason, pending_message=message,
                    created_at=utcnow() - timedelta(seconds=age))


def test_pod_state_has_the_schedulers_reason():
    pod = NS(metadata=NS(name="p", creation_timestamp=utcnow()), status=NS(
        phase="Pending", container_statuses=None, reason=None, message=None,
        conditions=[NS(type="PodScheduled", status="False", reason="Unschedulable", message="no cpu")]))
    state = pod_state_from(pod, "runner")
    assert (state.waiting_reason, state.pending_message, state.started) == ("Unschedulable", "no cpu", False)


async def test_a_pod_that_does_not_start_says_why(sessions, user, cluster, git):
    worker = Worker(make_settings(task_timeout_seconds=3600), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.jobs[name].pod = _pending(name, age=30)
    await worker.tick()
    assert "has not started yet" not in "\n".join(await events(sessions, task_id))
    cluster.jobs[name].pod = _pending(name)
    await worker.tick()
    cluster.jobs[name].pod = _pending(name, message="0/3 nodes are available: 2 Insufficient cpu.")
    await worker.tick()
    log = "\n".join(await events(sessions, task_id))
    assert log.count("has not started yet (Unschedulable): 0/3 nodes") == 1
    cluster.deadline(name)
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason) == ("failed", "pod_error")
    assert "not seen running" in task.failure_detail and "Insufficient cpu" in task.failure_detail


# The time limit counts from the container's start

def _older_release(job):
    """As a Job created before time limits counted from the container's start."""
    job.state = replace(job.state, time_limit_seconds=None, deadline_seconds=3600)


def _age(job, seconds):
    job.state = replace(job.state, started_at=utcnow() - timedelta(seconds=seconds))


def _run(cluster, name, *, waited):
    cluster.start_pod(name)
    job = cluster.jobs[name]
    job.pod = replace(job.pod, started_at=job.state.started_at + timedelta(seconds=waited))


async def test_the_deadline_counts_from_the_containers_start(sessions, user, cluster, git, monkeypatch):
    worker = Worker(make_settings(task_timeout_seconds=3600), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    assert cluster.jobs[name].state.deadline_seconds == 1800 + 3600
    _age(cluster.jobs[name], 1500)
    cluster.jobs[name].pod = _pending(name, age=1500)
    await worker.tick()
    assert cluster.deadlines_set == []
    _run(cluster, name, waited=1400)

    async def refused(*args):
        raise ApiException(status=403)
    with monkeypatch.context() as m:
        m.setattr(cluster, "set_job_deadline", refused)
        await worker.tick()
    assert (await load(sessions, task_id)).status == "running"  # goes on with the first deadline
    await worker.tick()
    await worker.tick()
    assert cluster.deadlines_set == [(name, 1400 + 3600)]


async def test_a_pod_that_uses_up_its_time_to_start_fails_with_the_reason(sessions, user, cluster, git):
    worker = Worker(make_settings(start_timeout_seconds=1800), sessions, cluster, git)
    pending, no_pod = await submit(sessions, user), await submit(sessions, user)
    await worker.tick()
    names = {t: (await load(sessions, t)).job_name for t in (pending, no_pod)}
    cluster.jobs[names[pending]].pod = _pending(names[pending], age=1700)
    for name in names.values():
        _age(cluster.jobs[name], 1700)
    await worker.tick()
    assert {(await load(sessions, t)).status for t in names} == {"starting"}
    for name in names.values():
        _age(cluster.jobs[name], 1801)
    await worker.tick()
    for t, reason in ((pending, "Unschedulable: 0/3 nodes are available"), (no_pod, "created no pod")):
        task = await load(sessions, t)
        assert (task.status, task.failure_reason) == ("failed", "pod_error")
        assert "did not start within 1800 seconds" in task.failure_detail and reason in task.failure_detail
    assert cluster.jobs == {}


async def test_a_started_pod_is_not_held_to_the_time_to_start(sessions, user, cluster, git):
    # Seen for the first time long after its start, e.g. after an outage of the orchestrator.
    worker = Worker(make_settings(task_timeout_seconds=3600), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    _age(cluster.jobs[name], 3000)
    _run(cluster, name, waited=2400)
    await worker.tick()
    assert (await load(sessions, task_id)).status == "running"
    assert cluster.deadlines_set == [(name, 2400 + 3600)]


async def test_jobs_of_an_older_release_keep_their_deadline(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    job = cluster.jobs[name]
    _older_release(job)
    _age(job, 3000)
    job.pod = _pending(name, age=3000)
    await worker.tick()
    assert (await load(sessions, task_id)).status == "starting"
    _run(cluster, name, waited=3000)
    await worker.tick()
    assert (await load(sessions, task_id)).status == "running" and cluster.deadlines_set == []


def test_job_state_has_its_times():
    created, started = utcnow() - timedelta(seconds=5), utcnow()

    def obj(annotations, start_time):
        return NS(metadata=NS(name="j", uid="u", annotations=annotations, creation_timestamp=created),
                  spec=NS(active_deadline_seconds=5400), status=NS(conditions=None, start_time=start_time))
    job = job_state_from(obj({jobs.ANNOTATION_TIME_LIMIT: "3600"}, started))
    assert (job.started_at, job.deadline_seconds, job.time_limit_seconds) == (started, 5400, 3600)
    job = job_state_from(obj(None, None))
    assert (job.started_at, job.time_limit_seconds) == (created, None)


async def test_the_deadline_is_patched_on_the_job():
    calls = []
    cluster = cluster_mod.Cluster.__new__(cluster_mod.Cluster)
    cluster.sandbox_ns = "sandbox"
    cluster._batch = NS(patch_namespaced_job=lambda *args, **kw: calls.append(args))
    await cluster.set_job_deadline("j", 5000)
    assert calls == [("j", "sandbox", {"spec": {"activeDeadlineSeconds": 5000}})]


async def test_chat_turns_have_the_same_limits(sessions, user, cluster, git):
    worker = Worker(make_settings(scope_timeout_seconds=900), sessions, cluster, git)

    async def turn():
        async with sessions() as s, s.begin():
            owner = await s.get(User, user.id)
            owner.accepted_notice_at = utcnow()
            sc = await service.create_scope(s, make_settings(), owner, repo_name="acme/shop",
                                             message="Plan the next step.", base_branch="main")
        await worker.tick()
        async with sessions() as s:
            return sc.id, (await s.get(ScopeSession, sc.id)).job_name

    async def state(sid):
        async with sessions() as s:
            errors = (await s.execute(select(ScopeMessage.text).where(
                ScopeMessage.session_id == sid, ScopeMessage.role == "error"))).scalars().all()
            return (await s.get(ScopeSession, sid)).status, errors

    sid, name = await turn()
    cluster.jobs[name].pod = _pending(name)
    _age(cluster.jobs[name], 1000)  # longer than the turn's time limit
    await worker.tick()
    assert (await state(sid)) == ("running", [])
    _run(cluster, name, waited=990)
    await worker.tick()
    assert cluster.deadlines_set == [(name, 990 + 900)]
    cluster.jobs[name].pod = _pending(name)
    _age(cluster.jobs[name], 1801)
    await worker.tick()
    status, [error] = await state(sid)
    assert status == "idle" and "did not start within 1800 seconds" in error and "Insufficient cpu" in error


# The egress proxy's address

def test_a_failed_lookup_keeps_the_last_address(monkeypatch):
    answers = ["10.0.0.9", None, "10.0.0.10"]
    clock = [1000.0]
    monkeypatch.setattr(jobs, "resolve_host", lambda host: answers.pop(0))
    monkeypatch.setattr(jobs, "time", NS(monotonic=lambda: clock[0]))
    assert jobs.proxy_host_aliases(PROXY)[0]["ip"] == "10.0.0.9"
    clock[0] += jobs.PROXY_ADDRESS_TTL_SECONDS + 1
    assert jobs.proxy_host_aliases(PROXY)[0]["ip"] == "10.0.0.9"
    clock[0] += jobs.PROXY_ADDRESS_FAILED_TTL_SECONDS + 1  # looked up again soon
    assert jobs.proxy_host_aliases(PROXY)[0]["ip"] == "10.0.0.10"


async def test_no_job_while_the_proxy_does_not_resolve(sessions, user, cluster, git, monkeypatch):
    address = [None]
    monkeypatch.setattr(jobs, "resolve_host", lambda host: address[0])
    worker = Worker(make_settings(egress_proxy_url=PROXY, network_policies=True), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    await worker.tick()
    assert (await load(sessions, task_id)).status == "starting" and cluster.jobs == {} and git.minted == []
    assert "\n".join(await events(sessions, task_id)).count("the egress proxy's name does not resolve") == 1
    address[0] = "10.0.0.9"
    jobs._proxy_address_cache.clear()
    await worker.tick()
    [job] = cluster.jobs.values()
    assert job.manifest["spec"]["template"]["spec"]["hostAliases"][0]["ip"] == "10.0.0.9"


def test_without_network_policies_the_pod_may_use_dns(monkeypatch):
    monkeypatch.setattr(jobs, "resolve_host", lambda host: None)
    assert not jobs.proxy_unresolved(make_settings(egress_proxy_url=PROXY))
    assert not jobs.proxy_unresolved(make_settings(egress_proxy_url="http://10.0.0.9:3128", network_policies=True))
    assert not jobs.proxy_unresolved(make_settings(network_policies=True))
    assert Settings.from_env({**REQUIRED_ENV, "TASKPOD_NETWORK_POLICIES": "true"}).network_policies


# The preflight probe

ENV = preflight.Env(git_host="github.com", system_ns="sys", sandbox_ns="sandbox", proxy_url=PROXY,
                    runner_image="runner:1", runtime_class="auto")


class ProbeApi:
    """CoreV1Api and BatchV1Api: `states` are the probe pod's container states, one per poll."""

    def __init__(self, *states, log=""):
        self.states, self.log, self.job, self.deleted = list(states), log, None, False

    def create_namespaced_job(self, ns, body, **kw):
        self.job = body

    def delete_namespaced_job(self, name, ns, **kw):
        self.deleted = True

    def read_namespaced_pod_log(self, name, ns, **kw):
        return self.log

    def list_namespaced_pod(self, ns, **kw):
        phase, state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        parts = dict.fromkeys(("waiting", "running", "terminated"))
        kind, value = state
        parts[kind] = value
        return NS(items=[NS(metadata=NS(name="p", creation_timestamp=utcnow()), status=NS(
            phase=phase, conditions=None, reason=None, message=None,
            container_statuses=[NS(name="probe", state=NS(**parts))]))])


@pytest.fixture
def clock(monkeypatch):
    """Time passes only in sleep()."""
    now = [0.0]
    monkeypatch.setattr(jobs, "resolve_host", lambda host: "10.0.0.9")
    monkeypatch.setattr(preflight, "time", NS(monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s)))
    return now


WAITING = ("Pending", ("waiting", NS(reason="ContainerCreating")))
RUNNING = ("Running", ("running", NS(started_at=None)))
ENDED = ("Succeeded", ("terminated", NS(started_at=None, finished_at=None, exit_code=0, message=None, reason="Completed")))


def test_probe_does_not_count_the_image_pull(clock):
    api = ProbeApi(*[WAITING] * 140, *[RUNNING] * 30, ENDED,
                   log="TASKPOD_PROBE direct blocked\nTASKPOD_PROBE anthropic ok\nTASKPOD_PROBE other denied\n")
    results, _ = preflight.run_probe(api, api, ENV, "gvisor")
    assert clock[0] > 300 and api.deleted
    assert [c.status for c in preflight.probe_checks(results)] == ["pass", "pass"]
    assert api.job["spec"]["template"]["spec"]["runtimeClassName"] == "gvisor"
    assert api.job["spec"]["activeDeadlineSeconds"] >= preflight.PROBE_START_TIMEOUT + preflight.PROBE_TIMEOUT


def test_probe_that_does_not_start_is_unknown_not_unenforced(clock):
    api = ProbeApi(WAITING)
    network, proxy = preflight.probe_checks(*preflight.run_probe(api, api, ENV))
    assert (network.status, proxy.status) == ("unknown", "fail")
    assert "did not start: ContainerCreating" in network.detail
    warning = main._egress_warning({"checks": [{"name": network.name, "status": network.status}]})
    assert "could not check" in warning and "does not enforce" not in warning
    assert "does not enforce" in main._egress_warning({"checks": [{"name": network.name, "status": "warn"}]})
    assert main._egress_warning({"checks": [{"name": network.name, "status": "pass"}]}) is None


def test_probe_gives_up_early_on_an_image_error(clock):
    api = ProbeApi(("Pending", ("waiting", NS(reason="ImagePullBackOff"))))
    assert preflight.run_probe(api, api, ENV) == ({}, "it did not start: ImagePullBackOff")
    assert clock[0] < 10


def test_a_probe_cut_off_halfway_is_unknown():
    assert preflight.probe_checks({"anthropic": "ok"})[0].status == "unknown"


async def test_startup_preflight_runs_again_when_the_probe_did_not_report(sessions, cluster, git, monkeypatch):
    monkeypatch.setattr(main, "PREFLIGHT_DELAYS", (0, 0, 0))
    statuses = ["unknown", "pass", "pass"]

    async def run_preflight(**kw):
        return {"ok": True, "checks": [{"name": "networkpolicy_enforced", "status": statuses.pop(0)}]}

    async def idle(self):
        pass

    monkeypatch.setattr(Worker, "run_forever", idle)
    cluster.run_preflight = run_preflight
    app = main.create_app(make_settings(session_secret=SECRET), sessions, cluster, git, start_worker=True)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
        for _ in range(20):
            await c.get("/readyz")
    assert statuses == ["pass"]
