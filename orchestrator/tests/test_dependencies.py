"""Start after (task dependencies) and overlap warnings (BUILD_SPEC 7, 8, 9 and 15)."""

import json
import uuid

import httpx
from sqlalchemy import select

from taskpod.db.models import ScopeSession, Task, TaskEvent
from taskpod.git.github import GitHubApp
from taskpod.worker import Worker
import test_web
from test_web import TASK, csrf

web = test_web.web  # the shared app fixture

PR = "https://github.com/acme/shop/pull/7"


async def _set(app, task_id, **fields):
    async with app.state.sessions() as s, s.begin():
        t = await s.get(Task, uuid.UUID(task_id))
        for k, v in fields.items():
            setattr(t, k, v)


async def _get(c, task_id):
    return (await c.get(f"/api/tasks/{task_id}")).json()


async def test_task_starts_after_its_dependency_opens_a_pr(web, cluster, git):
    client, app, settings = web
    c = await client("dep-a", token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    first = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    r = await c.post("/api/tasks", json={**TASK, "title": "Second", "start_after": first["id"]}, headers=csrf(c))
    assert r.status_code == 201
    second = r.json()
    assert (second["status"], second["depends_on"], second["depends_pending"]) == ("waiting", first["id"], "done")
    assert [o["id"] for o in second["overlaps"]] == [first["id"]]  # the warning, for API clients

    await worker.tick()
    assert (await _get(c, first["id"]))["status"] == "starting"
    assert (await _get(c, second["id"]))["status"] == "waiting" and len(cluster.jobs) == 1
    listed = (await c.get("/tasks")).text.split('id="task-list"', 1)[1]
    assert f"href=\"/tasks/{first['id']}\">#{first['id'][:8]}</a>" in listed.split("waits for", 1)[1]
    page = (await c.get(f"/tasks/{second['id']}")).text
    assert 'id="dependency"' in page and "starts by itself once its pull request is opened" in page
    assert "Waiting for this task:" in (await c.get(f"/tasks/{first['id']}")).text

    await _set(app, first["id"], status="done", pr_url=PR)
    await worker.tick()  # released and promoted in the same tick
    got = await _get(c, second["id"])
    assert (got["status"], got["depends_on"], got["depends_pending"]) == ("starting", first["id"], None)
    async with app.state.sessions() as s:
        lines = (await s.execute(select(TaskEvent.line).where(TaskEvent.task_id == uuid.UUID(second["id"])))).scalars()
        assert f"queued: task {first['id'][:8]} opened its pull request" in list(lines)
    assert "Set to start after" in (await c.get(f"/tasks/{second['id']}")).text


async def test_after_merge_polls_the_git_host(web, cluster, git):
    client, app, settings = web
    c = await client("dep-m", token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    first = (await c.post("/api/tasks", json={**TASK, "hold": True}, headers=csrf(c))).json()
    second = (await c.post("/api/tasks", json={**TASK, "start_after": first["id"], "start_when": "merged"},
                           headers=csrf(c))).json()
    assert second["depends_pending"] == "merged"
    await _set(app, first["id"], status="done", pr_url=PR)
    await worker.release_dependents(poll_merges=True)
    assert (await _get(c, second["id"]))["status"] == "waiting" and git.merge_checks == [PR]
    git.merged.add(PR)
    await worker.release_dependents(poll_merges=False)  # between polls: no call, no change
    assert (await _get(c, second["id"]))["status"] == "waiting" and git.merge_checks == [PR]
    await worker.release_dependents(poll_merges=True)
    assert (await _get(c, second["id"]))["status"] == "queued"


async def test_failed_dependency_cancels_the_task(web, cluster, git):
    client, app, settings = web
    c = await client("dep-f", token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    first = (await c.post("/api/tasks", json={**TASK, "hold": True}, headers=csrf(c))).json()
    second = (await c.post("/api/tasks", json={**TASK, "start_after": first["id"]}, headers=csrf(c))).json()
    held = (await c.post("/api/tasks", json={**TASK, "hold": True}, headers=csrf(c))).json()
    await _set(app, first["id"], status="failed", failure_reason="timeout")
    await worker.tick()
    got = await _get(c, second["id"])
    assert (got["status"], got["depends_on"]) == ("cancelled", first["id"])
    assert f"Task {first['id'][:8]}, which this task was set to start after, failed" in got["failure_detail"]
    assert (await _get(c, held["id"]))["status"] == "waiting"  # waiting without a dependency: left alone
    async with app.state.sessions() as s:
        lines = (await s.execute(select(TaskEvent.line).where(TaskEvent.task_id == uuid.UUID(second["id"])))).scalars()
        assert f"cancelled: task {first['id'][:8]} it starts after failed" in list(lines)
    assert "which this task was set to start after, failed" in (await c.get(f"/tasks/{second['id']}")).text
    # Like any cancelled task without a PR, it can run again; without waiting, as the other one is still failed.
    got = (await c.post(f"/api/tasks/{second['id']}/rerun", headers=csrf(c))).json()
    assert (got["status"], got["depends_pending"]) == ("queued", None)


async def test_run_again_waits_for_the_dependency_that_runs_again(web, cluster, git):
    client, app, settings = web
    c = await client("dep-again", token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    first = (await c.post("/api/tasks", json={**TASK, "hold": True}, headers=csrf(c))).json()
    second = (await c.post("/api/tasks", json={**TASK, "start_after": first["id"]}, headers=csrf(c))).json()
    await _set(app, first["id"], status="failed", failure_reason="timeout")
    await worker.release_dependents()
    assert (await _get(c, second["id"]))["status"] == "cancelled"
    await _set(app, first["id"], status="running", failure_reason=None)
    got = (await c.post(f"/api/tasks/{second['id']}/rerun", headers=csrf(c))).json()
    assert (got["status"], got["depends_pending"], got["attempt"]) == ("waiting", "done", 2)
    await worker.release_dependents()
    assert (await _get(c, second["id"]))["status"] == "waiting"
    await _set(app, first["id"], status="done", pr_url=PR)
    await worker.release_dependents()
    assert (await _get(c, second["id"]))["status"] == "queued"


async def test_a_stopped_dependency_keeps_the_task_waiting(web, cluster, git):
    client, app, settings = web
    c = await client("dep-stop", token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    first = (await c.post("/api/tasks", json={**TASK, "hold": True}, headers=csrf(c))).json()
    second = (await c.post("/api/tasks", json={**TASK, "start_after": first["id"]}, headers=csrf(c))).json()
    await _set(app, first["id"], status="failed", failure_reason="stopped")
    await worker.release_dependents()
    got = await _get(c, second["id"])
    assert (got["status"], got["depends_pending"]) == ("waiting", "done")
    assert "which stopped and needs you" in (await c.get(f"/tasks/{second['id']}")).text
    # Given up: dismissed.
    assert (await c.post(f"/api/tasks/{first['id']}/dismiss", headers=csrf(c))).status_code == 200
    await worker.release_dependents()
    assert (await _get(c, second["id"]))["status"] == "cancelled"


async def test_a_stopped_revision_still_releases_after_its_merge(web, cluster, git):
    client, app, settings = web
    c = await client("dep-rev", token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    first = (await c.post("/api/tasks", json={**TASK, "hold": True}, headers=csrf(c))).json()
    second = (await c.post("/api/tasks", json={**TASK, "start_after": first["id"], "start_when": "merged"},
                           headers=csrf(c))).json()
    await _set(app, first["id"], status="failed", failure_reason="stopped", pr_url=PR)
    await worker.release_dependents(poll_merges=True)
    assert (await _get(c, second["id"]))["status"] == "waiting"
    git.merged.add(PR)
    await worker.release_dependents(poll_merges=True)
    assert (await _get(c, second["id"]))["status"] == "queued"


async def test_dependency_rules_and_cycles(web, cluster, git):
    client, app, settings = web
    c, other = await client("dep-r", token=True), await client("dep-o", token=True)
    a = (await c.post("/api/tasks", json={**TASK, "hold": True}, headers=csrf(c))).json()
    theirs = (await other.post("/api/tasks", json=TASK, headers=csrf(other))).json()
    for start_after in (theirs["id"], "not-a-uuid", str(uuid.uuid4())):
        r = await c.post("/api/tasks", json={**TASK, "start_after": start_after}, headers=csrf(c))
        assert r.status_code == 422 and r.json()["code"] == "invalid_dependency"
    r = await c.post("/api/tasks", json={**TASK, "repo": "acme/other", "start_after": a["id"]}, headers=csrf(c))
    assert r.status_code == 422 and r.json()["code"] == "invalid_dependency"
    r = await c.post("/api/tasks", json={**TASK, "start_after": a["id"], "start_when": "later"}, headers=csrf(c))
    assert r.status_code == 422

    b = (await c.post("/api/tasks", json={**TASK, "start_after": a["id"]}, headers=csrf(c))).json()
    d = (await c.post("/api/tasks", json={**TASK, "start_after": b["id"]}, headers=csrf(c))).json()
    for target, dep in ((a, d), (a, a)):  # a <- b <- d: a may not wait for d, nor for itself
        r = await c.post(f"/api/tasks/{target['id']}/start-after", json={"task_id": dep["id"]}, headers=csrf(c))
        assert r.status_code == 422 and r.json()["code"] == "dependency_cycle"
    r = await other.post(f"/api/tasks/{b['id']}/start-after", json={"task_id": None}, headers=csrf(other))
    assert r.status_code == 404
    r = await c.post(f"/api/tasks/{b['id']}/start-after", json={"task_id": None}, headers=csrf(c))
    assert (r.json()["status"], r.json()["depends_pending"]) == ("waiting", None)  # stays until started
    r = await c.post(f"/api/tasks/{b['id']}/start-after", json={"task_id": a["id"], "when": "merged"}, headers=csrf(c))
    assert (r.json()["status"], r.json()["depends_pending"]) == ("waiting", "merged")
    await _set(app, d["id"], status="running")
    r = await c.post(f"/api/tasks/{d['id']}/start-after", json={"task_id": a["id"]}, headers=csrf(c))
    assert r.status_code == 409


async def test_overlap_warning_on_the_form_and_the_task_page(web, cluster, git):
    client, app, settings = web
    c = await client("dep-w", token=True)
    first = (await c.post("/api/tasks", json={**TASK, "title": "Migrations"}, headers=csrf(c))).json()
    form = (await c.get("/tasks/new")).text
    assert "data-overlap" in form and f'name="start_after_click" value="{first["id"]}"' in form

    # One click on "Start after this" submits the form with the dependency.
    r = await c.post("/tasks", data={**TASK, "csrf_token": c.csrf, "start_after": "",
                                     "start_after_click": first["id"]})
    assert r.status_code == 303
    second = await _get(c, r.headers["location"].rsplit("/", 1)[1])
    assert (second["status"], second["depends_on"]) == ("waiting", first["id"])

    # Submitted without choosing: the task page offers it afterwards, while the task is queued.
    r = await c.post("/tasks", data={**TASK, "csrf_token": c.csrf})
    third_id = r.headers["location"].rsplit("/", 1)[1]
    page = (await c.get(f"/tasks/{third_id}")).text
    assert 'id="overlaps"' in page and f"/tasks/{third_id}/start-after" in page
    r = await c.post(f"/tasks/{third_id}/start-after",
                     data={"csrf_token": c.csrf, "task_id": second["id"], "start_when": "merged"})
    assert r.status_code == 303
    third = await _get(c, third_id)
    assert (third["status"], third["depends_on"], third["depends_pending"]) == ("waiting", second["id"], "merged")
    assert 'id="overlaps"' not in (await c.get(f"/tasks/{third_id}")).text

    # Other base branch, other user: no warning.
    other = await client("dep-w2", token=True)
    r = (await other.post("/api/tasks", json=TASK, headers=csrf(other))).json()
    assert r["overlaps"] == []
    r = (await c.post("/api/tasks", json={**TASK, "base_branch": "develop"}, headers=csrf(c))).json()
    assert r["overlaps"] == []


async def test_scope_task_can_start_after(web, cluster, git):
    client, app, settings = web
    c = await client("dep-s", token=True)
    first = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    sid = (await c.post("/api/scopes", json={"repo": "acme/shop", "message": "Scope it."}, headers=csrf(c))).json()["scope_id"]
    async with app.state.sessions() as s, s.begin():
        sc = await s.get(ScopeSession, uuid.UUID(sid))
        sc.status, sc.draft = "idle", json.dumps({"title": "Scoped", "task_text": "Do it."})
    page = (await c.get(f"/scope/{sid}")).text
    assert "data-overlap" in page and f'name="start_after_click" value="{first["id"]}"' in page
    r = await c.post(f"/scope/{sid}/task", data={"csrf_token": c.csrf, "start_after_click": first["id"]})
    assert r.status_code == 303
    task = await _get(c, r.headers["location"].rsplit("/", 1)[1])
    assert (task["status"], task["depends_on"], task["title"]) == ("waiting", first["id"], "Scoped")


async def test_github_pull_request_merged():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 5})
        if request.url.path.endswith("/access_tokens"):
            assert json.loads(request.content)["permissions"] == {"pull_requests": "read"}
            return httpx.Response(201, json={"token": "ghs_x"})
        return httpx.Response(200, json={"merged": request.url.path.endswith("/7")})

    app = GitHubApp("1", "unused", client=httpx.AsyncClient(base_url="https://api.github.com",
                                                             transport=httpx.MockTransport(handler)))
    app._app_jwt = lambda: "jwt"
    assert await app.pull_request_merged("acme/shop", PR) is True
    assert await app.pull_request_merged("acme/shop", "https://github.com/acme/shop/pull/8") is False
    assert ("GET", "/repos/acme/shop/pulls/7") in seen
