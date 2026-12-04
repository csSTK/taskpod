"""Merging a task's pull request and releasing repositories (BUILD_SPEC 9, "Merge" and "Releases").

The flow runs against Postgres, the fake cluster and the fake Git host; the GitHub calls run
against a mocked GitHub API.
"""

import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import update

from taskpod import merging
from taskpod.config import ConfigError, ReleaseConfig, Settings
from taskpod.db.models import Task
from taskpod.git.base import CheckStatus, Comparison, Release, pr_number
from taskpod.git.github import GitHubApp
from taskpod.worker import Worker
from conftest import CLAUDE_TOKEN
from test_revise import done_task, run_attempt
from test_web import app_for, csrf, login, make_user

RELEASES = {"acme/shop": ReleaseConfig(type="promote", source="dev", to="prd"),
            "acme/tool": ReleaseConfig(type="tag", source="main")}
SHA_DEV = "d" * 40
SHA_MAIN = "a" * 40


@pytest.fixture
async def web(sessions, cluster, git):
    app, settings = app_for(sessions, cluster, git, repo_releases=RELEASES)
    clients = []

    async def client(name, *, admin=False, token=False):
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver")
        clients.append(c)
        await make_user(sessions, name, admin=admin)
        await login(c, name)
        await c.post("/api/me/accept-notice", headers=csrf(c))
        if token:
            assert (await c.put("/api/me/token", json={"token": CLAUDE_TOKEN}, headers=csrf(c))).status_code == 200
        return c

    yield client, app, settings
    for c in clients:
        await c.aclose()


async def settle(app, task_id):
    """Moves the merge request and the last attempt back past merging.SETTLE_SECONDS."""
    back = timedelta(seconds=merging.SETTLE_SECONDS + 1)
    async with app.state.sessions() as s, s.begin():
        await s.execute(update(Task).where(Task.id == task_id).values(
            merge_requested_at=Task.merge_requested_at - back, finished_at=Task.finished_at - back))


def job_env(cluster, job):
    return {e["name"]: e.get("value") for e in
            cluster.jobs[job].manifest["spec"]["template"]["spec"]["containers"][0]["env"]}


# Merge

async def test_admin_merges_a_clean_pull_request_and_its_branch_is_deleted(web, cluster, git):
    client, app, settings = web
    c, admin = await client("m-user", token=True), await client("m-admin", admin=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    task = await done_task(c, worker, cluster)
    url = f"/api/tasks/{task['id']}"
    number = pr_number(task["pr_url"])

    assert "Merge pull request" not in (await c.get(f"/tasks/{task['id']}")).text
    assert "Merge pull request" in (await admin.get(f"/tasks/{task['id']}")).text
    assert (await c.post(f"{url}/merge", headers=csrf(c))).status_code == 403  # admins only

    git.checks = CheckStatus(pending=("ci",))
    r = await admin.post(f"{url}/merge", headers=csrf(admin))
    assert r.status_code == 200, r.text
    assert r.json()["merge_state"] == "requested"
    assert (await admin.post(f"{url}/merge", headers=csrf(admin))).status_code == 409  # already under way
    # The submitter cannot revise while the merge is under way.
    assert (await c.post(f"{url}/revise", json={"instructions": "x"}, headers=csrf(c))).status_code == 409

    await worker.advance_merges(poll=True)
    waiting = (await admin.get(url)).json()
    assert waiting["merge_state"] == "requested" and "Waiting for checks: ci" in waiting["merge_detail"]
    assert git.merges == []

    git.checks = CheckStatus()
    await worker.advance_merges(poll=True)  # requested just now: CI may not have registered its checks
    assert (await admin.get(url)).json()["merge_state"] == "requested" and git.merges == []
    await settle(app, task["id"])
    await worker.advance_merges(poll=True)
    merged = (await admin.get(url)).json()
    assert merged["merge_state"] == "merged" and merged["merged_at"]
    assert git.merges == [(number, f"{number:040d}")]  # only while the head is the one checked
    assert git.deleted_branches == [task["work_branch"]]
    assert "Merged" in (await admin.get(f"/tasks/{task['id']}")).text
    assert (await admin.post(f"{url}/merge", headers=csrf(admin))).status_code == 409


async def test_failed_checks_stop_the_merge(web, cluster, git):
    client, app, settings = web
    admin = await client("m-admin2", admin=True, token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    task = await done_task(admin, worker, cluster)
    git.checks = CheckStatus(failed=("runner",))
    assert (await admin.post(f"/api/tasks/{task['id']}/merge", headers=csrf(admin))).status_code == 200
    await worker.advance_merges(poll=True)
    t = (await admin.get(f"/api/tasks/{task['id']}")).json()
    assert t["merge_state"] == "failed" and "Checks failed: runner" in t["merge_detail"]
    assert git.merges == []
    # It can be requested again once fixed.
    git.checks = CheckStatus()
    assert (await admin.post(f"/api/tasks/{task['id']}/merge", headers=csrf(admin))).status_code == 200


async def test_conflicts_get_one_fix_attempt_then_the_merge(web, cluster, git):
    client, app, settings = web
    admin = await client("m-admin3", admin=True, token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    task = await done_task(admin, worker, cluster)
    url = f"/api/tasks/{task['id']}"
    number = pr_number(task["pr_url"])
    cluster.jobs.clear()

    git.mergeable[number] = "dirty"
    assert (await admin.post(f"{url}/merge", headers=csrf(admin))).status_code == 200
    await worker.advance_merges(poll=True)
    t = (await admin.get(url)).json()
    assert (t["merge_state"], t["status"], t["attempt"]) == ("fixing", "queued", 2)
    assert git.check_reads == []  # no checks run while there are conflicts

    await worker.tick()
    job = f"taskpod-task-{task['id'][:8]}-2"
    env = job_env(cluster, job)
    assert env["TASKPOD_PIPELINE"] == "plain" and env["TASKPOD_MERGE_BASE"] == "1"
    assert env["TASKPOD_CONTINUE_BRANCH"] == task["work_branch"] and env["TASKPOD_SAVE_PARTIAL"] == "0"
    prompt = cluster.secrets[job].data["prompt.md"]
    assert prompt.startswith("## Merge `main` into this pull request")
    assert "has conflicts with main" in prompt and "<original-task>" in prompt
    assert "Resolve conflicts" in (await admin.get(f"/tasks/{task['id']}")).text

    git.mergeable[number] = "clean"
    cluster.start_pod(job)
    # The fix attempt's commit is the new head of the PR (the fake reports a fixed head).
    cluster.terminate(job, json.dumps({"result": "ok", "commit": f"{number:040d}", "summary": "Resolved README."}))
    await worker.tick()
    await worker.tick()  # pushing -> done, comments on the PR
    await worker.advance_merges(poll=False)
    t = (await admin.get(url)).json()
    assert (t["status"], t["merge_state"]) == ("done", "fixed")
    body = git.comments[-1][1]
    assert "Taskpod merged `main` into this branch" in body and "Resolved README." in body

    await worker.advance_merges(poll=True)  # still settling: GitHub registers the new checks
    assert git.merges == []
    await settle(app, t["id"])
    await worker.advance_merges(poll=True)
    assert git.merges == [(number, f"{number:040d}")]
    assert (await admin.get(url)).json()["merge_state"] == "merged"


async def test_conflicts_left_after_the_fix_stop_the_merge(web, cluster, git):
    client, app, settings = web
    admin = await client("m-admin4", admin=True, token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    task = await done_task(admin, worker, cluster)
    number = pr_number(task["pr_url"])
    cluster.jobs.clear()
    git.mergeable[number] = "dirty"
    await admin.post(f"/api/tasks/{task['id']}/merge", headers=csrf(admin))
    await worker.advance_merges(poll=True)
    await run_attempt(worker, cluster, result="merge_conflicts", summary="Conflict markers are left in: a.py")
    await worker.advance_merges(poll=False)
    t = (await admin.get(f"/api/tasks/{task['id']}")).json()
    assert t["status"] == "failed" and t["failure_reason"] == "merge_conflicts"
    assert t["merge_state"] == "failed" and "a.py" in t["merge_detail"]
    assert git.merges == []


async def test_withdraw_and_pr_closed(web, cluster, git):
    client, app, settings = web
    admin = await client("m-admin5", admin=True, token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    task = await done_task(admin, worker, cluster)
    url = f"/api/tasks/{task['id']}"
    number = pr_number(task["pr_url"])
    git.checks = CheckStatus(pending=("ci",))
    await admin.post(f"{url}/merge", headers=csrf(admin))
    r = await admin.delete(f"{url}/merge", headers=csrf(admin))
    assert r.status_code == 200 and r.json()["merge_state"] is None
    await admin.post(f"{url}/merge", headers=csrf(admin))
    git.pr_states[number] = "closed"
    await worker.advance_merges(poll=True)
    t = (await admin.get(url)).json()
    assert t["merge_state"] == "failed" and "closed" in t["merge_detail"]


async def test_without_checks_permission_githubs_state_decides(web, cluster, git):
    client, app, settings = web
    admin = await client("m-admin6", admin=True, token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    task = await done_task(admin, worker, cluster)
    url = f"/api/tasks/{task['id']}"
    number = pr_number(task["pr_url"])
    git.checks_forbidden = True
    git.mergeable[number] = "unstable"
    await admin.post(f"{url}/merge", headers=csrf(admin))
    await worker.advance_merges(poll=True)
    t = (await admin.get(url)).json()
    assert t["merge_state"] == "requested" and "Checks: read" in t["merge_detail"]
    git.mergeable[number] = "clean"
    await settle(app, task["id"])
    await worker.advance_merges(poll=True)
    assert (await admin.get(url)).json()["merge_state"] == "merged"


def test_decide_blocked_and_unknown():
    task = Task(work_branch="claude/x", base_branch="main", merge_state="requested", merge_head_sha="s")
    from taskpod.git.base import PullRequestState
    pr = PullRequestState(number=1, state="open", head="claude/x", url="", head_sha="s", mergeable_state="unknown")
    assert merging.decide(task, pr, CheckStatus()).action == "wait"
    pr = PullRequestState(number=1, state="open", head="claude/x", url="", head_sha="s", mergeable_state="blocked")
    assert merging.decide(task, pr, CheckStatus()).action == "fail"
    pr = PullRequestState(number=1, state="open", head="claude/x", url="", head_sha="s", mergeable_state="behind")
    assert merging.decide(task, pr, None).action == "fix"
    task.merge_state = "fixed"
    assert merging.decide(task, pr, None).action == "fail"


# Releases

async def test_promote_release_fast_forwards_the_release_branch(web, git):
    client, app, settings = web
    c, admin = await client("r-user"), await client("r-admin", admin=True)
    git.comparisons[("prd", "dev")] = Comparison(status="ahead", ahead_by=2, behind_by=0, head_sha=SHA_DEV,
                                                 commits=(("1" * 40, "First change"), ("2" * 40, "Second change")))
    git.heads["prd"] = "9" * 40

    assert (await c.get("/api/releases")).status_code == 403
    assert "Releases" not in (await c.get("/")).text
    page = await admin.get("/releases")
    assert page.status_code == 200 and "Second change" in page.text and "move prd to ddddddd" in page.text
    data = (await admin.get("/api/releases")).json()
    shop = next(r for r in data["repos"] if r["repo"] == "acme/shop")
    assert (shop["pending"], shop["sha"], shop["releasable"]) == (2, SHA_DEV, True)

    # dev moved since the page was loaded: refused.
    r = await admin.post("/api/releases", json={"repo": "acme/shop", "sha": "e" * 40}, headers=csrf(admin))
    assert r.status_code == 409 and r.json()["code"] == "source_moved"
    r = await admin.post("/api/releases", json={"repo": "acme/shop", "sha": SHA_DEV}, headers=csrf(admin))
    assert r.status_code == 201, r.text
    assert git.fast_forwards == [("prd", SHA_DEV)]
    assert r.json()["previous_sha"] == "9" * 40 and r.json()["commits"] == 2
    assert (await admin.get("/api/releases")).json()["history"][0]["ref"] == "prd"


async def test_promote_refused_when_release_branch_diverged(web, git):
    client, app, settings = web
    admin = await client("r-admin2", admin=True)
    git.comparisons[("prd", "dev")] = Comparison(status="diverged", ahead_by=1, behind_by=1, head_sha=SHA_DEV)
    r = await admin.post("/api/releases", json={"repo": "acme/shop", "sha": SHA_DEV}, headers=csrf(admin))
    assert r.status_code == 409 and "cannot be fast-forwarded" in r.json()["message"]
    assert git.fast_forwards == []


async def test_tag_release_suggests_the_next_version(web, git):
    client, app, settings = web
    admin = await client("r-admin3", admin=True)
    git.latest = Release(tag="v0.1.10", url="https://github.com/acme/tool/releases/tag/v0.1.10")
    git.tags.add("v0.1.10")
    git.comparisons[("v0.1.10", "main")] = Comparison(status="ahead", ahead_by=1, behind_by=0, head_sha=SHA_MAIN,
                                                      commits=(("3" * 40, "Fix"),))
    tool = next(r for r in (await admin.get("/api/releases")).json()["repos"] if r["repo"] == "acme/tool")
    assert tool["suggested_tag"] == "v0.1.11" and tool["latest_tag"] == "v0.1.10"
    r = await admin.post("/api/releases", json={"repo": "acme/tool", "sha": SHA_MAIN, "tag": "v0.1.10"},
                         headers=csrf(admin))
    assert r.status_code == 409 and r.json()["code"] == "tag_exists"
    r = await admin.post("/api/releases", json={"repo": "acme/tool", "sha": SHA_MAIN, "tag": "-bad"},
                         headers=csrf(admin))
    assert r.status_code == 422
    # The form posts too.
    r = await admin.post("/releases", data={"repo": "acme/tool", "sha": SHA_MAIN, "tag": "v0.1.11",
                                            "csrf_token": admin.csrf})
    assert r.status_code == 303, r.text
    assert git.releases == [("v0.1.11", SHA_MAIN)]
    assert "v0.1.11" in (await admin.get("/releases")).text
    r = await admin.post("/api/releases", json={"repo": "acme/other", "sha": SHA_MAIN}, headers=csrf(admin))
    assert r.status_code == 404


def test_release_config_from_env():
    env = {"TASKPOD_DATABASE_URL": "x", "TASKPOD_MASTER_KEY": "x", "TASKPOD_GITHUB_APP_ID": "1",
           "TASKPOD_GITHUB_APP_PRIVATE_KEY": "x", "TASKPOD_ALLOWED_REPOS": "a/*", "TASKPOD_RUNNER_IMAGE": "x",
           "TASKPOD_REPO_RELEASES": '{"a/b": {"type": "promote", "from": "dev", "to": "prd"}, "a/c": {"type": "tag"}}'}
    s = Settings.from_env(env)
    assert s.repo_releases == {"a/b": ReleaseConfig("promote", "dev", "prd"), "a/c": ReleaseConfig("tag", "main")}
    with pytest.raises(ConfigError):
        Settings.from_env({**env, "TASKPOD_REPO_RELEASES": '{"a/b": {"type": "promote", "from": "dev"}}'})


# The GitHub calls

async def test_github_merge_checks_and_release_calls():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, request.content and json.loads(request.content)))
        path = request.url.path
        if path.endswith("/installation"):
            return httpx.Response(200, json={"id": 7})
        if path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": "ghs_x"})
        if path.endswith("/check-runs"):
            return httpx.Response(200, json={"check_runs": [
                {"name": "build", "status": "completed", "conclusion": "success"},
                {"name": "e2e", "status": "in_progress", "conclusion": None},
                {"name": "lint", "status": "completed", "conclusion": "failure"}]})
        if path.endswith("/status"):
            return httpx.Response(200, json={"statuses": [{"context": "deploy", "state": "pending"}]})
        if path.endswith("/merge"):
            return httpx.Response(200, json={"sha": "m" * 40, "merged": True})
        if "/compare/" in path:
            return httpx.Response(200, json={"status": "ahead", "ahead_by": 1, "behind_by": 0,
                                             "commits": [{"sha": "c" * 40, "commit": {"message": "Title\n\nBody"}}]})
        if "/commits/" in path:
            return httpx.Response(200, text="h" * 40)
        if path.endswith("/git/refs/heads/prd"):
            return httpx.Response(200, json={})
        if path.endswith("/releases"):
            return httpx.Response(201, json={"html_url": "https://github.com/a/b/releases/tag/v1"})
        return httpx.Response(404, json={"message": "Not Found"})

    client = httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(handler))
    app = GitHubApp("1", _key(), client=client)
    checks = await app.check_status("a/b", "s" * 40)
    assert checks == CheckStatus(pending=("deploy", "e2e"), failed=("lint",))
    assert await app.merge_pull_request("a/b", 3, "s" * 40) == "m" * 40
    merge = next(c for c in calls if c[1].endswith("/merge"))
    assert merge[0] == "PUT" and merge[2] == {"merge_method": "merge", "sha": "s" * 40}
    cmp = await app.compare("a/b", "prd", "dev")
    assert (cmp.status, cmp.head_sha, cmp.commits) == ("ahead", "h" * 40, (("c" * 40, "Title"),))
    await app.fast_forward("a/b", "prd", "h" * 40)
    ff = next(c for c in calls if c[1].endswith("/git/refs/heads/prd"))
    assert ff[0] == "PATCH" and ff[2] == {"sha": "h" * 40, "force": False}
    assert await app.latest_release("a/b") is None
    assert (await app.create_release("a/b", "v1", "h" * 40)).endswith("/v1")
    rel = next(c for c in calls if c[1].endswith("/releases") and c[0] == "POST")
    assert rel[2]["generate_release_notes"] is True and rel[2]["target_commitish"] == "h" * 40
    tokens = [c[2]["permissions"] for c in calls if c[1].endswith("/access_tokens")]
    assert {"checks": "read", "statuses": "read"} in tokens
    assert {"pull_requests": "write", "contents": "write"} in tokens


def _key() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()
