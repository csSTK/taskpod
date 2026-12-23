"""Security audit fixes in merging and the reconcile loop: the merge is pinned to the approved head,
waits for CI to register, re-checks the allowed repositories; log retention keeps what prompts are
rebuilt from; orphaned dependents end; pod logs are read incrementally without losing lines;
evictions are named; repository names and ticket keys are validated."""

import dataclasses
import json
from datetime import datetime, timedelta, timezone

import pytest
from kubernetes import client as k8s
from sqlalchemy import func, select

from conftest import make_settings
from taskpod import merging, service
from taskpod.db import repo
from taskpod.db.models import Task, TaskEvent, User
from taskpod.git.base import CheckStatus, Commit, PullRequestState, pr_number
from taskpod.k8s.cluster import LOG_SINCE_MARGIN_SECONDS, Cluster
from taskpod.k8s.jobs import CONTAINER
from taskpod.k8s.watch import LogLine, PodState, pod_state_from
from taskpod.worker import Worker
from test_m4 import _age
import test_merge_release
from test_merge_release import settle
from test_revise import done_task
from test_web import csrf
from test_worker import load, submit

web = test_merge_release.web  # the shared app fixture

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)


def moved_head(git, sha):
    """Makes the fake Git host report `sha` as the head of every pull request."""
    original = git.pull_request

    async def pull_request(repo_name, number):
        return dataclasses.replace(await original(repo_name, number), head_sha=sha)
    git.pull_request = pull_request


# 1. The merge is pinned to the head it was requested for

async def test_a_head_pushed_after_the_request_is_not_merged(web, cluster, git):
    client, app, settings = web
    admin = await client("sec-m1", admin=True, token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    task = await done_task(admin, worker, cluster)
    url = f"/api/tasks/{task['id']}"
    number = pr_number(task["pr_url"])
    assert (await admin.post(f"{url}/merge", headers=csrf(admin))).status_code == 200
    async with app.state.sessions() as s:
        assert (await s.get(Task, task["id"])).merge_head_sha == f"{number:040d}"

    moved_head(git, "f" * 40)  # e.g. another task's agent pushed to the claude/* branch
    await settle(app, task["id"])
    await worker.advance_merges(poll=True)
    t = (await admin.get(url)).json()
    assert t["merge_state"] == "failed" and t["merge_detail"] == merging.HEAD_MOVED
    assert git.merges == []
    # Requested again, the new head is what gets reviewed and merged.
    assert (await admin.post(f"{url}/merge", headers=csrf(admin))).status_code == 200
    await settle(app, task["id"])
    await worker.advance_merges(poll=True)
    assert git.merges == [(number, "f" * 40)]


APPROVED, BASE, FIX, TREE = f"{1:040d}", "b" * 40, "e" * 40, "7" * 40


async def fixed(web, cluster, git, name, *, state="behind", test_merge=True, reported=FIX):
    """A task whose merge needed a fix attempt, which ended; returns its admin, worker and API URL."""
    client, app, settings = web
    admin = await client(name, admin=True, token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    task = await done_task(admin, worker, cluster)
    url = f"/api/tasks/{task['id']}"
    cluster.jobs.clear()
    git.mergeable[1] = state
    if test_merge:
        git.test_merges[1] = "d" * 40
        git.commits["d" * 40] = Commit("d" * 40, TREE, (BASE, APPROVED))
    await admin.post(f"{url}/merge", headers=csrf(admin))
    await worker.advance_merges(poll=True)
    await worker.tick()
    job = next(iter(cluster.jobs))
    git.mergeable[1] = "clean"
    cluster.start_pod(job)
    cluster.terminate(job, json.dumps({"result": "ok", "commit": reported, "summary": "Merged main."}))
    await worker.tick()
    await worker.tick()
    await worker.advance_merges(poll=False)
    async with app.state.sessions() as s:
        t = await s.get(Task, task["id"])
        assert (t.merge_state, t.merge_head_sha) == ("fixed", APPROVED)  # not what the pod reported
    await settle(app, task["id"])
    return admin, worker, url


async def test_a_clean_merge_fix_is_merged_without_asking(web, cluster, git):
    admin, worker, url = await fixed(web, cluster, git, "sec-m2", reported="c" * 40)
    git.head_shas[1] = FIX
    await worker.advance_merges(poll=True)  # GitHub does not tell the commit: try again
    assert (await admin.get(url)).json()["merge_state"] == "fixed" and git.merges == []
    git.commits[FIX] = Commit(FIX, TREE, (APPROVED, BASE))
    await worker.advance_merges(poll=True)
    assert git.merges == [(1, FIX)] and (await admin.get(url)).json()["merge_state"] == "merged"


@pytest.mark.parametrize("name, head, extra", [
    ("extra-changes", Commit(FIX, "8" * 40, (APPROVED, BASE)), {}),
    ("more-commits", Commit(FIX, TREE, ("a" * 40,)), {}),
    ("other-branch", Commit(FIX, TREE, ("a" * 40, BASE)), {}),
    ("base-moved", Commit(FIX, TREE, (APPROVED, "a" * 40)), {}),
    ("conflicts", Commit(FIX, TREE, (APPROVED, BASE)), {"state": "dirty", "test_merge": False}),
])
async def test_any_other_fix_needs_an_admins_look(web, cluster, git, name, head, extra):
    admin, worker, url = await fixed(web, cluster, git, f"m-{name}", **extra)
    git.head_shas[1], git.commits[FIX] = FIX, head
    await worker.advance_merges(poll=True)
    t = (await admin.get(url)).json()
    assert git.merges == [] and (t["merge_state"], t["merge_review_sha"]) == ("failed", FIX)
    assert t["merge_detail"].startswith(f"Look at the pull request's new head {FIX[:12]}")
    page = (await admin.get(f"/tasks/{t['id']}")).text
    assert f"/compare/{APPROVED}...{FIX}" in page and f"Merge pull request at {FIX[:7]}" in page
    assert f'name="head_sha" value="{FIX}"' in page
    await worker.notify()
    assert "Look at the pull request" in (await admin.get("/notifications")).text

    r = await admin.post(f"/tasks/{t['id']}/merge", data={"csrf_token": admin.csrf, "head_sha": FIX})
    assert r.status_code == 303
    await settle(web[1], t["id"])
    await worker.advance_merges(poll=True)
    assert git.merges == [(1, FIX)] and (await admin.get(url)).json()["merge_review_sha"] is None


async def test_a_push_after_the_accepted_fix_is_not_merged(web, cluster, git):
    admin, worker, url = await fixed(web, cluster, git, "sec-m4")
    git.head_shas[1], git.commits[FIX] = FIX, Commit(FIX, TREE, (APPROVED, BASE))
    git.checks = CheckStatus(pending=("ci",))
    await worker.advance_merges(poll=True)
    assert (await admin.get(url)).json()["merge_state"] == "fixed"
    git.checks = CheckStatus()
    git.head_shas[1] = "9" * 40
    git.commits["9" * 40] = Commit("9" * 40, TREE, (FIX, BASE))
    await worker.advance_merges(poll=True)
    t = (await admin.get(url)).json()
    assert (t["merge_state"], t["merge_review_sha"]) == ("failed", "9" * 40) and git.merges == []


def test_decide_checks_head_and_base():
    task = Task(work_branch="claude/x", base_branch="main", merge_state="requested", merge_head_sha="s")
    pr = PullRequestState(number=1, state="open", head="claude/x", url="", head_sha="s", base="main",
                             mergeable_state="clean")
    assert merging.decide(task, pr, CheckStatus()).action == "merge"
    moved = dataclasses.replace(pr, head_sha="t")
    assert merging.decide(task, moved, CheckStatus()) == merging.Decision("fail", merging.HEAD_MOVED)
    retargeted = dataclasses.replace(pr, base="release")
    decision = merging.decide(task, retargeted, CheckStatus())
    assert decision.action == "fail" and "now targets release, not main" in decision.detail
    # A merge requested before the head was recorded is not merged blindly.
    task.merge_head_sha = None
    assert merging.decide(task, pr, CheckStatus()).action == "fail"
    # A Git host that does not report the base: only the head decides.
    task.merge_head_sha = "s"
    plain = PullRequestState(number=1, state="open", head="claude/x", url="", head_sha="s", mergeable_state="clean")
    assert merging.decide(task, plain, CheckStatus()).action == "merge"


# 2. No merge before CI registered its checks

def test_too_soon_after_the_request_or_the_last_push():
    settle = timedelta(seconds=merging.SETTLE_SECONDS)
    task = Task(merge_requested_at=NOW, finished_at=NOW - timedelta(days=1))
    assert merging.too_soon(task, NOW + settle - timedelta(seconds=1))
    assert not merging.too_soon(task, NOW + settle + timedelta(seconds=1))
    task = Task(merge_requested_at=NOW - timedelta(hours=1), finished_at=NOW)
    assert merging.too_soon(task, NOW + timedelta(seconds=5))


# 8. The allowed repositories are checked again before merging

async def test_merge_stops_when_the_repository_is_no_longer_allowed(web, cluster, git):
    client, app, settings = web
    admin = await client("sec-m3", admin=True, token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    task = await done_task(admin, worker, cluster)
    assert (await admin.post(f"/api/tasks/{task['id']}/merge", headers=csrf(admin))).status_code == 200
    await settle(app, task["id"])
    narrowed = Worker(dataclasses.replace(settings, allowed_repos=("other/*",)), app.state.sessions, cluster, git)
    await narrowed.advance_merges(poll=True)
    t = (await admin.get(f"/api/tasks/{task['id']}")).json()
    assert t["merge_state"] == "failed" and "no longer an allowed repository" in t["merge_detail"]
    assert git.merges == []


# 3. Log retention keeps the events later prompts are rebuilt from

async def test_retention_keeps_questions_answers_and_revisions(sessions, user, cluster, git):
    worker = Worker(make_settings(event_retention_days=30), sessions, cluster, git)
    task_id = await submit(sessions, user)
    async with sessions() as s, s.begin():
        for stage in ("runner", "orchestrator", "questions", "answers", "revision"):
            s.add(TaskEvent(task_id=task_id, stage=stage, line=f"{stage} line"))
    await _age(sessions, task_id, status="done", days=40)
    assert await worker.delete_old_events() > 0
    async with sessions() as s:
        left = set((await s.execute(select(TaskEvent.stage).where(TaskEvent.task_id == task_id))).scalars())
        assert left == {"questions", "answers", "revision"}
        assert await repo.question_rounds(s, task_id) == [("questions line", "answers line")]
    assert await worker.delete_old_events() == 0


# 5. Pod logs: read from the last stored line on, without losing lines that share its timestamp

class LogCluster:
    def __init__(self):
        self.lines: list[LogLine] = []
        self.since: list[datetime | None] = []

    async def pod_logs(self, pod_name, since=None):
        self.since.append(since)
        return [line for line in self.lines if since is None or line.at >= since - timedelta(seconds=1)]


async def test_log_lines_sharing_a_timestamp_across_polls_are_kept(sessions, user, git):
    cluster = LogCluster()
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    t1, t2 = NOW, NOW + timedelta(microseconds=1)

    async def poll():
        async with sessions() as s, s.begin():
            await worker._stream_logs(s, await s.get(Task, task_id), "p")

    async def stored():
        async with sessions() as s:
            return list((await s.execute(select(TaskEvent.line).where(
                TaskEvent.task_id == task_id, TaskEvent.stage == "runner").order_by(TaskEvent.id))).scalars())

    cluster.lines = [LogLine(t1 - timedelta(seconds=5), "zero"), LogLine(t1, "a")]
    await poll()
    cluster.lines += [LogLine(t1, "b"), LogLine(t2, "c")]  # "b" has the timestamp of the last stored line
    await poll()
    await poll()  # nothing new
    assert await stored() == ["zero", "a", "b", "c"]
    assert cluster.since[0] is None and cluster.since[1] == t1 and cluster.since[2] == t2


async def test_cluster_reads_pod_logs_since_a_time():
    calls = []

    class Core:
        def read_namespaced_pod_log(self, name, namespace, **kwargs):
            calls.append(kwargs)
            return "2026-12-03T12:00:00.123456789Z hello\n"

    c = Cluster.__new__(Cluster)
    c.sandbox_ns, c._core = "taskpod-sandbox", Core()
    assert [line.text for line in await c.pod_logs("p")] == ["hello"]
    assert "since_seconds" not in calls[-1]
    await c.pod_logs("p", since=datetime.now(timezone.utc) - timedelta(seconds=30))
    assert 30 + LOG_SINCE_MARGIN_SECONDS <= calls[-1]["since_seconds"] <= 32 + LOG_SINCE_MARGIN_SECONDS
    assert calls[-1]["timestamps"] is True and calls[-1]["container"] == CONTAINER


# 6. Evictions are named in the failure

def test_pod_state_reports_an_eviction():
    term = k8s.V1ContainerStateTerminated(exit_code=137, reason="Error")
    pod = k8s.V1Pod(metadata=k8s.V1ObjectMeta(name="p"), status=k8s.V1PodStatus(
        phase="Failed", reason="Evicted", message="The node was low on resource: ephemeral-storage.",
        container_statuses=[k8s.V1ContainerStatus(name=CONTAINER, image="i", image_id="", ready=False,
                                                  restart_count=0, state=k8s.V1ContainerState(terminated=term))]))
    state = pod_state_from(pod, CONTAINER)
    assert (state.reason, state.terminated) == ("Evicted", True)
    assert state.pod_note() == " Pod Evicted: The node was low on resource: ephemeral-storage."
    assert PodState(name="p", phase="Failed").pod_note() == ""


async def test_an_evicted_pod_is_named_in_the_failure(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    job = next(iter(cluster.jobs))
    cluster.start_pod(job)
    await worker.tick()
    cluster.terminate(job, None, exit_code=137, ran_seconds=600)  # long after the start
    cluster.jobs[job].pod = dataclasses.replace(cluster.jobs[job].pod, reason="Evicted",
                                                message="The node was low on resource: ephemeral-storage.")
    cluster.fail_job(job, "BackoffLimitExceeded")
    await worker.tick()
    task = await load(sessions, task_id)
    assert task.status == "failed" and task.failure_reason == "pod_error"
    assert "Pod Evicted: The node was low on resource: ephemeral-storage." in task.failure_detail


# 4. A task whose dependency failed does not wait forever: see test_dependencies.py

# 7. Repository names and ticket keys

async def _create(sessions, user, **kwargs):
    async with sessions() as s, s.begin():
        u = await s.get(User, user.id)
        u.accepted_notice_at = repo.now()
        return await service.create_task(s, make_settings(), u, title="t", prompt="p",
                                         **{"repo_name": "acme/shop", **kwargs})


@pytest.mark.parametrize("name", ["acme/..", "acme/.", "../shop", "./shop"])
async def test_dot_segments_in_repository_names_are_rejected(sessions, user, name):
    with pytest.raises(service.ServiceError) as err:
        await _create(sessions, user, repo_name=name)
    assert err.value.code == "repo_not_allowed"


@pytest.mark.parametrize("key", ["A..B", "SHOP.lock", ".SHOP", "-SHOP", "SHOP.", "SHOP 1", "a/b", "x~1", "K" * 101])
async def test_ticket_keys_that_break_git_refs_are_rejected(sessions, user, key):
    with pytest.raises(service.ServiceError) as err:
        await _create(sessions, user, ticket_key=key)
    assert err.value.code == "invalid_task" and "ticket key" in err.value.message


async def test_valid_ticket_keys_are_kept(sessions, user):
    task = await _create(sessions, user, ticket_key="  SHOP-142  ")
    assert task.ticket_key == "SHOP-142" and task.work_branch.startswith("claude/SHOP-142-")
    assert (await _create(sessions, user, ticket_key="  ")).ticket_key is None
    async with sessions() as s:
        assert await s.scalar(select(func.count()).select_from(Task)) == 2
