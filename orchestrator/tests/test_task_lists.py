"""Lists of tasks (Inbox, All tasks, GET /api/tasks, `taskpod list`) for people with many tasks."""

import asyncio
import re
import uuid
from datetime import timedelta

import pytest

import test_cli
import test_web
from taskpod import inbox, service
from taskpod.db import repo
from taskpod.db.models import Task, User

web = test_web.web
server = test_cli.server
PR = "https://github.com/acme/shop/pull/7"


async def add_tasks(sessions, name, *specs) -> list[Task]:
    """Tasks of the user, the first one the oldest."""
    async with sessions() as s, s.begin():
        user = await repo.get_user_by_subject(s, name)
        start = repo.now() - timedelta(days=30)
        tasks = []
        for i, spec in enumerate(specs):
            tid = spec.get("id") or uuid.uuid4()
            tasks.append(Task(**{"id": tid, "user_id": user.id, "title": f"Task {i}", "prompt": "x", "repo": "acme/shop",
                                 "work_branch": f"claude/task-{tid.hex}", "status": "cancelled",
                                 "created_at": start + timedelta(minutes=i), "finished_at": start + timedelta(minutes=i),
                                 **spec}))
        s.add_all(tasks)
    return tasks


OPEN = [{"title": "Old question", "status": "needs_input", "questions": '["Which PDF?"]', "finished_at": None},
        {"title": "Old draft", "status": "waiting", "finished_at": None},
        {"title": "Old review", "status": "done", "pr_url": PR},
        {"title": "Old saved work", "status": "failed", "failure_reason": "timeout"}]


async def add_many(sessions, name, newer=205) -> list[Task]:
    tid = uuid.uuid4()
    saved = {**OPEN[3], "id": tid, "work_branch": f"claude/task-{tid.hex}", "continue_branch": f"claude/task-{tid.hex}"}
    return await add_tasks(sessions, name, {"title": "Old and over"}, *OPEN[:3], saved, *[{}] * newer)


async def test_open_tasks_stay_in_the_inbox_and_the_api_behind_200_newer_ones(web, sessions):
    client, *_ = web
    c = await client("ann", token=True)
    old = await add_many(sessions, "ann")
    page = (await c.get("/")).text
    assert "3 tasks need you" in page
    for spec in OPEN:
        assert spec["title"] in page
    assert "Old and over" not in page

    body = (await c.get("/api/tasks")).json()  # clients that know no pages: same shape, nothing open missing
    assert list(body) == ["tasks"] and len(body["tasks"]) == 204
    assert {spec["title"] for spec in OPEN} <= {t["title"] for t in body["tasks"]}
    page = (await c.get("/api/tasks", params={"limit": 50, "offset": 200})).json()
    assert page["total"] == 210 and len(page["tasks"]) == 10 and page["tasks"][-1]["title"] == "Old and over"
    asking = (await c.get("/api/tasks", params={"status": "needs_input"})).json()["tasks"]
    assert [t["title"] for t in asking] == ["Old question"]
    assert (await c.get("/api/tasks", params={"status": "nope"})).status_code == 422
    assert len((await c.get("/api/tasks", params={"limit": 5000})).json()["tasks"]) == 200
    found = (await c.get("/api/tasks", params={"id_prefix": str(old[0].id)[:10]})).json()["tasks"]
    assert [t["id"] for t in found] == [str(old[0].id)]
    assert (await c.get("/api/tasks", params={"id_prefix": "%"})).json()["tasks"] == []


async def test_id_prefix_finds_only_what_the_user_may_see(web, sessions):
    client, *_ = web
    await client("ann")
    task, = await add_tasks(sessions, "ann", {})
    bob, admin = await client("bob"), await client("root", admin=True)
    ask = {"all": 1, "id_prefix": task.id.hex[:8]}
    assert (await bob.get("/api/tasks", params=ask)).json()["tasks"] == []
    assert len((await admin.get("/api/tasks", params=ask)).json()["tasks"]) == 1


async def test_all_tasks_page_counts_every_task_and_has_pages(web, sessions):
    client, *_ = web
    c = await client("ann")
    await add_many(sessions, "ann")
    first = (await c.get("/tasks")).text
    assert "1–100 of 210 · page 1 of 3" in first and "Old question" not in first
    assert re.search(r'Needs you <span class="count">1<', first) and re.search(r'>All <span class="count">210<', first)
    last = (await c.get("/tasks?status=all&page=3")).text
    assert "201–210 of 210" in last and "Old and over" in last and 'hx-get="/tasks?status=all&page=3"' in last
    assert "Old question" in (await c.get("/tasks?status=needs_input")).text
    assert "page 3 of 3" in (await c.get("/tasks?page=99")).text


async def test_filter_counts_and_dismiss_form_refresh_with_the_list(web, sessions):
    client, *_ = web
    c = await client("ann")
    await add_tasks(sessions, "ann", {"status": "failed"})
    part = (await c.get("/tasks?status=failed")).text.split('id="task-list"', 1)[1]
    assert 'class="chips"' in part and 'id="dismiss-form"' in part and 'name="task_id"' in part


async def test_sql_conditions_agree_with_the_python_ones(sessions, user):
    """Every kind of old task: the same display status and the same place in the inbox."""
    specs = [{"status": st, "failure_reason": reason, "pr_url": url, "pr_state": state, "merge_state": merge,
              "dismissed_at": gone, "continue_branch": branch, "work_branch": f"claude/{i}-{k}"}
             for i, (st, reason) in enumerate([("needs_input", None), ("waiting", None), ("running", None), ("done", None),
                                               ("failed", "timeout"), ("failed", "stopped"), ("cancelled", None)])
             for k, (url, state, merge, gone, branch) in enumerate(
                 (url, state, merge, gone, branch)
                 for url, state, merge in [(None, None, None), (PR, None, None), (PR, "open", "failed"), (PR, "closed", None),
                                           (PR, "merged", None), (PR, None, "merged")]
                 for gone in (None, repo.now()) for branch in (None, f"claude/{i}-{len(str(url))}"))]
    for spec in specs:
        if spec["continue_branch"]:
            spec["continue_branch"] = spec["work_branch"]
    tasks = await add_tasks(sessions, "alice", *specs)
    async with sessions() as s:
        alice = await s.get(User, user.id)
        loaded = {t.id for t in await inbox.load(s, alice, repo.now())}
        assert {t.id for t in tasks if inbox.lane(t, repo.now())} == loaded
        counts = await service.count_by_shown_status(s, alice)
    expected: dict[str, int] = {}
    for t in tasks:
        expected[service.display_status(t)] = expected.get(service.display_status(t), 0) + 1
    assert counts == expected


@pytest.mark.parametrize("ref", ["short", "dashed"])
async def test_cli_finds_and_lists_old_tasks(server, sessions, cluster, monkeypatch, ref):
    monkeypatch.setenv("TASKPOD_URL", server)
    monkeypatch.setenv("TASKPOD_TOKEN", await test_cli.make_token(sessions, cluster))
    old = await add_many(sessions, "cli-user")

    async def run(*argv):
        return await asyncio.get_running_loop().run_in_executor(None, lambda: test_cli.cli(*argv))

    code, out = await run("show", old[0].id.hex[:8] if ref == "short" else str(old[0].id)[:13])
    assert code == 0 and "Old and over" in out
    code, out = await run("list", "--status", "needs_input")
    assert code == 0 and "Old question" in out and len(out.splitlines()) == 1
    code, out = await run("list", "-n", "207")
    assert len(out.splitlines()) == 207
