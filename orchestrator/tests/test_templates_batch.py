"""Batch tasks (BUILD_SPEC 9, "Batch") and task templates (BUILD_SPEC 15, "Templates")."""

import uuid

from sqlalchemy import select

import test_web
from taskpod.db.models import Task
from test_web import csrf

web = test_web.web


async def tasks(sessions) -> list[Task]:
    async with sessions() as s:
        return list((await s.execute(select(Task).order_by(Task.repo))).scalars())


async def test_batch_api_creates_one_task_per_repo(web, sessions, git):
    client, _, _ = web
    c = await client("ann", token=True)
    git.branches = {"dev"}  # acme/a and acme/b have dev; acme/c's default branch is used
    git.default_branches["acme/c"] = "trunk"

    async def branch_exists(repo, branch):
        return repo != "acme/c" and branch == "dev"
    git.branch_exists = branch_exists

    r = await c.post("/api/tasks/batch", json={"repos": ["acme/a", "acme/b", "acme/c", "acme/a"], "title": "Bump deps",
                                               "prompt": "Update all dependencies", "base_branch": "dev"},
                     headers=csrf(c))
    assert r.status_code == 201, r.text
    body = r.json()
    assert len(body["tasks"]) == 3 and {t["batch_id"] for t in body["tasks"]} == {body["batch_id"]}
    rows = await tasks(sessions)
    assert [(t.repo, t.base_branch, t.title) for t in rows] == [
        ("acme/a", "dev", "Bump deps"), ("acme/b", "dev", "Bump deps"), ("acme/c", "trunk", "Bump deps")]
    assert len({t.work_branch for t in rows}) == 3


async def test_batch_is_all_or_nothing(web, sessions):
    client, _, _ = web
    c = await client("ben", token=True)
    r = await c.post("/api/tasks/batch", json={"repos": ["acme/a", "evil/x"], "title": "T", "prompt": "P"},
                     headers=csrf(c))
    assert r.status_code == 403 and r.json()["code"] == "repo_not_allowed"
    assert await tasks(sessions) == []
    r = await c.post("/api/tasks/batch", json={"repos": [f"acme/r{i}" for i in range(21)], "title": "T", "prompt": "P"},
                     headers=csrf(c))
    assert r.status_code == 422


async def test_batch_from_the_form_and_task_page(web, sessions):
    client, _, _ = web
    c = await client("cat", token=True)
    r = await c.post("/tasks", data={"csrf_token": c.csrf, "repo": "acme/a", "base_branch": "main", "title": "Fix lint",
                                     "prompt": "Fix the lint errors", "also_repos": ["acme/b", "acme/a"]})
    assert r.status_code == 303
    rows = await tasks(sessions)
    assert [t.repo for t in rows] == ["acme/a", "acme/b"] and rows[0].batch_id == rows[1].batch_id
    page = await c.get(r.headers["location"])
    assert 'id="batch"' in page.text and f'href="/tasks/{rows[1].id}">acme/b' in page.text


async def test_templates(web):
    client, _, _ = web
    admin = await client("root", admin=True)
    ann = await client("ann")
    bob = await client("bob")
    r = await ann.post("/api/templates", json={"name": "Deps", "title": "Bump deps", "prompt": "Update deps",
                                               "repo": "acme/a", "base_branch": "dev"}, headers=csrf(ann))
    assert r.status_code == 201 and r.json()["mine"] is True
    mine = r.json()["id"]
    r = await ann.post("/api/templates", json={"name": "Deps", "title": "Bump deps v2", "prompt": "x"}, headers=csrf(ann))
    assert r.json()["id"] == mine and r.json()["title"] == "Bump deps v2"  # same name replaces
    r = await ann.post("/api/templates", json={"name": "S", "title": "t", "prompt": "p", "shared": True}, headers=csrf(ann))
    assert r.status_code == 403
    r = await admin.post("/api/templates", json={"name": "Team", "title": "Release notes", "prompt": "Write them",
                                                 "shared": True}, headers=csrf(admin))
    shared = r.json()["id"]
    assert [t["name"] for t in (await bob.get("/api/templates")).json()["templates"]] == ["Team"]
    assert [t["name"] for t in (await ann.get("/api/templates")).json()["templates"]] == ["Deps", "Team"]
    assert (await bob.delete(f"/api/templates/{mine}", headers=csrf(bob))).status_code == 404
    assert (await bob.delete(f"/api/templates/{shared}", headers=csrf(bob))).status_code == 404
    assert (await admin.delete(f"/api/templates/{shared}", headers=csrf(admin))).status_code == 204
    assert (await ann.delete(f"/api/templates/{uuid.uuid4()}", headers=csrf(ann))).status_code == 404
    r = await ann.post("/api/templates", json={"name": "X", "title": "t", "prompt": "p", "repo": "evil/x"},
                       headers=csrf(ann))
    assert r.status_code == 403


async def test_template_pages(web):
    client, _, _ = web
    c = await client("dee", token=True)
    r = await c.post("/templates", data={"csrf_token": c.csrf, "template_name": "Weekly", "repo": "acme/a",
                                         "base_branch": "main", "title": "Weekly deps", "prompt": "Bump them"})
    assert r.status_code == 303
    page = await c.get("/templates")
    assert "Weekly deps" in page.text
    form = await c.get("/tasks/new")
    assert 'id="template-pick"' in form.text and 'data-title="Weekly deps"' in form.text
    r = await c.post("/templates", data={"csrf_token": c.csrf, "template_name": "", "title": "t", "prompt": "p"})
    assert r.status_code == 422 and "needs a name" in r.text
