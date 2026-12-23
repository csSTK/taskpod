"""Work whose final checks did not pass gets a draft pull request (BUILD_SPEC 9, "Draft pull requests")."""

import json
import uuid

import httpx

from conftest import make_settings
from taskpod import merging, notifications, service
from taskpod.db.models import MergeState, Task
from taskpod.git.base import PullRequestSpec, PullRequestState
from taskpod.git.github import GitHubApp
from taskpod.worker import Worker, parse_termination_message
import test_web
from test_web import TASK, csrf
from test_worker import events, load, ok_message, submit

web = test_web.web  # the shared app fixture


async def stop(worker, cluster, sessions, task_id, **extra):
    await worker.tick()
    task = await load(sessions, task_id)
    cluster.start_pod(task.job_name)
    await worker.tick()
    cluster.terminate(task.job_name, json.dumps({
        "result": "stopped", "commit": "abc123", "summary": "Stopped: 2 tests fail.",
        "partial_branch": task.work_branch, **extra}), exit_code=1)
    await worker.tick()
    await worker.tick()
    return await load(sessions, task_id)


def test_only_a_literal_true_counts_as_implemented():
    assert parse_termination_message('{"result": "stopped", "implemented": true}').implemented is True
    for other in ('"yes"', "1", "null", "false"):
        assert parse_termination_message('{"result": "stopped", "implemented": %s}' % other).implemented is False


async def test_finished_work_gets_a_draft_pr(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    task = await stop(worker, cluster, sessions, task_id, implemented=True)
    assert (task.status, task.failure_reason, task.gate_failed, task.commit_sha) == ("done", None, True, "abc123")
    spec, url = git.prs[task.work_branch]
    assert spec.draft and task.pr_url == url and task.work_branch in git.drafts
    assert spec.body.startswith("> **The final checks did not pass.**") and "2 tests fail" in spec.body
    assert any("opening a draft pull request" in e for e in await events(sessions, task_id))
    assert "final checks did not pass" in notifications.state(task).text
    assert service.task_json(task)["gate_failed"] is True


async def test_the_draft_says_what_the_agent_needs(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task = await stop(worker, cluster, sessions, await submit(sessions, user), implemented=True,
                      summary="TASKPOD_NEEDS environment: The e2e tests need Docker.\n\nStopped.")
    body = git.prs[task.work_branch][0].body
    assert "The sandbox cannot do this: The e2e tests need Docker." in body and "TASKPOD_NEEDS" not in body


async def test_unfinished_work_still_stops(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task = await stop(worker, cluster, sessions, await submit(sessions, user))
    assert (task.status, task.failure_reason, task.gate_failed) == ("failed", "stopped", False) and git.prs == {}


async def test_implemented_without_a_saved_branch_still_stops(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task = await stop(worker, cluster, sessions, await submit(sessions, user), implemented=True,
                      partial_branch="main")  # not the task's branch: not accepted
    assert (task.status, task.failure_reason) == ("failed", "stopped") and git.prs == {}


async def test_a_finished_revision_clears_the_warning_but_a_merge_fix_does_not(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await stop(worker, cluster, sessions, task_id, implemented=True)
    for merge_state, expected in ((MergeState.FIXING, True), (None, False)):
        async with sessions() as s, s.begin():
            t = await s.get(Task, task_id)
            t.status, t.merge_state, t.job_name, t.attempt = "queued", merge_state, None, t.attempt + 1
            t.continue_branch = t.work_branch
        await worker.tick()
        task = await load(sessions, task_id)
        cluster.start_pod(task.job_name)
        cluster.terminate(task.job_name, ok_message())
        await worker.tick()
        assert (await load(sessions, task_id)).gate_failed is expected


async def test_a_merge_fix_without_commits_still_fails(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await stop(worker, cluster, sessions, task_id, implemented=True)
    async with sessions() as s, s.begin():
        t = await s.get(Task, task_id)
        t.status, t.merge_state, t.job_name, t.attempt = "queued", MergeState.FIXING, None, 2
        t.continue_branch = t.work_branch
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.terminate(name, json.dumps({"result": "no_changes"}), exit_code=1)
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason) == ("failed", "no_changes")


async def test_pages_say_that_the_checks_did_not_pass(web, cluster, git):
    client, app, settings = web
    c = await client("draft-a", token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    await stop(worker, cluster, app.state.sessions, uuid.UUID(task["id"]), implemented=True)
    assert 'id="gate-failed"' in (await c.get(f"/tasks/{task['id']}")).text
    assert "The final checks did not pass" in (await c.get("/")).text


def test_taskpod_never_merges_a_draft():
    task = Task(work_branch="claude/x", base_branch="main", merge_head_sha="s", merge_state=MergeState.REQUESTED)
    for pr in (PullRequestState(1, "open", "claude/x", "", "s", "clean", draft=True),
               PullRequestState(1, "open", "claude/x", "", "s", "draft")):
        decision = merging.decide(task, pr, None)
        assert decision.action == "fail" and "is a draft" in decision.detail


async def _open(draft: bool, drafts_supported: bool) -> list[dict]:
    posted = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 5})
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": "ghs_x"})
        if request.method == "GET":
            return httpx.Response(200, json=[])
        posted.append(json.loads(request.content))
        if posted[-1].get("draft") and not drafts_supported:
            return httpx.Response(422, json={"message": "Draft pull requests are not supported in this repository."})
        return httpx.Response(201, json={"html_url": "https://github.com/acme/shop/pull/7"})

    app = GitHubApp("1", "unused", client=httpx.AsyncClient(base_url="https://api.github.com",
                                                             transport=httpx.MockTransport(handler)))
    app._app_jwt = lambda: "jwt"
    spec = PullRequestSpec(repo="acme/shop", title="Add it", body="b", base="main", head="claude/x", draft=draft)
    assert await app.open_pull_request(spec) == "https://github.com/acme/shop/pull/7"
    return posted


async def test_github_opens_a_draft_and_falls_back_where_drafts_are_not_supported():
    assert [p.get("draft") for p in await _open(True, True)] == [True]
    assert "draft" not in (await _open(False, True))[0]
    first, second = await _open(True, False)
    assert first["draft"] is True and "draft" not in second and second["title"] == "[Checks not passed] Add it"
