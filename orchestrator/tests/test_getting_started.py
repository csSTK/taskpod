"""The first-run checklist on the Tasks page (BUILD_SPEC 15)."""

import test_web
from test_web import csrf

web = test_web.web


async def test_checklist_until_the_first_task(web):
    client, app, _ = web
    c = await client("ann")
    page = (await c.get("/")).text
    assert 'class="todo">An admin adds a repository' in page  # nothing installed yet
    app.state.git.installed = ["acme/a"]
    app.state.repos.reset()
    page = (await c.get("/")).text
    assert 'id="getting-started"' in page
    assert 'class="todo"><a href="/token">Save your Claude token' in page
    assert "An admin creates the GitHub App" in page and 'class="done"' in page  # the App exists (fake)

    r = await c.put("/api/me/token", json={"token": test_web.CLAUDE_TOKEN}, headers=csrf(c))
    assert r.status_code == 200
    page = (await c.get("/")).text
    assert 'class="todo"><a href="/tasks/new">Submit your first task' in page

    r = await c.post("/api/tasks", json={"repo": "acme/a", "title": "T", "prompt": "P"}, headers=csrf(c))
    assert r.status_code == 201
    assert 'id="getting-started"' not in (await c.get("/")).text


async def test_checklist_for_admins_without_an_app(web):
    client, app, _ = web
    app.state.git.configured = False
    c = await client("root", admin=True)
    page = (await c.get("/")).text
    assert '<a href="/admin#github-app">Create the GitHub App</a>' in page
