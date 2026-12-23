"""Forms of the task page: refused ones come back filled in, ones sent twice count once."""

import asyncio
import json
import re
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

import test_web
from taskpod import inbox
from taskpod.db import repo
from taskpod.db.models import ScopeMessage, ScopeSession, Task
from test_scope import DRAFT
from test_web import TASK, csrf

web = test_web.web
FORM = {"repo": "acme/shop", "base_branch": "main", "title": "Fix it", "prompt": "Fix the\r\nfooter."}
PR = "https://github.com/acme/shop/pull/7"


def first_submit(page: str, form_id: str) -> str:
    """The button that Enter in one of the form's text fields presses: the first in the page's order."""
    inside = page.index(f'id="{form_id}"')
    end = page.index("</form>", inside)
    for m in re.finditer(r'<button type="submit"[^>]*>', page):
        if f'form="{form_id}"' in m.group() or inside < m.start() < end:
            return m.group()
    raise AssertionError("no submit button")


async def all_tasks(app) -> list[Task]:
    async with app.state.sessions() as s:
        return list((await s.execute(select(Task).order_by(Task.created_at))).scalars())


async def set_task(app, task_id: str, **values) -> None:
    async with app.state.sessions() as s, s.begin():
        t = await s.get(Task, uuid.UUID(task_id))
        for k, v in values.items():
            setattr(t, k, v)


async def new_task(c, **kw) -> str:
    return (await c.post("/api/tasks", json={**TASK, **kw}, headers=csrf(c))).json()["id"]


def key_of(page: str) -> str:
    return re.search(r'name="form_key" value="([^"]+)"', page).group(1)


# Enter

async def test_enter_submits_the_task_not_a_shortcut(web, git):
    client, *_ = web
    c = await client("ann", token=True)
    await new_task(c)
    page = (await c.get("/tasks/new")).text
    assert "start_after_click" in page and "name=" not in first_submit(page, "task-form")
    git.branches = {"dev", "main"}
    r = await c.post("/tasks", data={**FORM, "base_branch": "Dev", "csrf_token": c.csrf})
    assert r.status_code == 422 and 'name="base_branch_fix"' in r.text
    assert "name=" not in first_submit(r.text, "task-form")
    r = await c.post("/scope", data={"repo": "acme/shop", "base_branch": "Dev", "message": "Hi", "csrf_token": c.csrf})
    assert r.status_code == 422 and 'name="base_branch_fix"' in r.text
    assert "name=" not in first_submit(r.text, "scope-form")


# Refused forms

async def test_refused_batch_keeps_its_repositories(web):
    client, app, _ = web
    c = await client("ann", token=True)
    app.state.repos.available = lambda: asyncio.sleep(0, ["acme/shop", "acme/a", "acme/b", "acme/c"])
    first = await new_task(c)
    r = await c.post("/tasks", data={**FORM, "csrf_token": c.csrf, "also_repos": ["acme/a", "acme/c"],
                                     "start_after": first})
    assert r.status_code == 422
    assert re.findall(r'value="([^"]+)" checked', r.text) == ["acme/a", "acme/c"]


async def test_refused_template_keeps_the_task_form(web):
    client, *_ = web
    c = await client("ann", token=True)
    r = await c.post("/templates", data={**FORM, "csrf_token": c.csrf, "template_name": " "})
    assert r.status_code == 422 and "needs a name" in r.text
    assert 'id="task-form"' in r.text and "Fix the\r\nfooter.</textarea>" in r.text
    assert 'id="save-template" open' in r.text


async def test_refused_revision_keeps_the_instructions(web, git):
    client, app, _ = web
    c = await client("ann", token=True)
    tid = await new_task(c)
    await set_task(app, tid, status="done", pr_url=PR)  # a pull request the Git host does not know
    git.pr_states[7] = "closed"
    git._pr = lambda number: type("Spec", (), {"head": "x", "base": "main"})()
    r = await c.post(f"/tasks/{tid}/revise", data={"csrf_token": c.csrf, "instructions": "Rename <it>."})
    assert r.status_code == 409 and "Pull request #7 is closed" in r.text
    assert "Rename &lt;it&gt;.</textarea>" in r.text and 'id="revise" open' in r.text
    r = await c.post(f"/tasks/{uuid.uuid4()}/revise", data={"csrf_token": c.csrf, "instructions": "x"})
    assert r.status_code == 404
    other = await client("root", admin=True)
    r = await other.post(f"/tasks/{tid}/revise", data={"csrf_token": other.csrf, "instructions": "x"})
    assert r.status_code == 403 and f'href="/tasks/{tid}">Back to the task' in r.text


async def test_refused_answers_come_back(web):
    client, app, _ = web
    c = await client("ann", token=True)
    tid = await new_task(c)
    questions = [{"id": "maps", "question": "Which map?", "options": [{"label": "A"}, {"label": "B"}]},
                 {"id": "who", "question": "Whose?", "options": [{"label": "C"}]}, {"id": "why", "question": "Why?"}]
    await set_task(app, tid, status="needs_input", questions=json.dumps(questions))
    r = await c.post(f"/tasks/{tid}/answer", data={
        "csrf_token": c.csrf, "choice-maps": "1", "note-maps": "", "choice-who": "other", "note-who": "  ",
        "note-why": "Because."})
    assert r.status_code == 422 and "needs an option or your own answer" in r.text
    assert re.findall(r'name="choice-(\w+)" value="(\w+)" required checked', r.text) == [("maps", "1"), ("who", "other")]
    assert ">Because.</textarea>" in r.text


async def scope_with_draft(app, c) -> str:
    sid = (await c.post("/api/scopes", json={"repo": "acme/shop", "message": "Plan it."}, headers=csrf(c))).json()["scope_id"]
    async with app.state.sessions() as s, s.begin():
        sc = await s.get(ScopeSession, uuid.UUID(sid))
        sc.status, sc.draft = "idle", json.dumps(DRAFT)
    return sid


async def test_refused_scope_task_keeps_the_edited_text(web, git):
    client, app, _ = web
    c = await client("ann", token=True)
    sid = await scope_with_draft(app, c)
    git.branches = {"other"}
    r = await c.post(f"/scope/{sid}/task", data={"csrf_token": c.csrf, "title": "My title", "prompt": "My text"})
    assert r.status_code == 422
    assert 'value="My title"' in r.text and ">My text</textarea>" in r.text and 'class="edit-draft" open' in r.text


async def test_refused_scope_message_stays_in_the_box(web):
    client, app, _ = web
    c = await client("ann", token=True)
    sid = await scope_with_draft(app, c)
    async with app.state.sessions() as s, s.begin():
        (await s.get(ScopeSession, uuid.UUID(sid))).status = "running"
    r = await c.post(f"/scope/{sid}/messages", data={"csrf_token": c.csrf, "message": "One more thing"})
    assert r.status_code == 409 and "still answering" in r.text and ">One more thing</textarea>" in r.text


# Sent twice

@pytest.mark.parametrize("batch", [False, True])
async def test_a_second_click_creates_no_second_task(web, batch):
    client, app, _ = web
    c = await client("ann", token=True)
    data = {**FORM, "csrf_token": c.csrf, "form_key": key_of((await c.get("/tasks/new")).text)}
    if batch:
        data["also_repos"] = ["acme/a"]
    answers = await asyncio.gather(*[c.post("/tasks", data=data) for _ in range(3)])
    assert [r.status_code for r in answers] == [303] * 3
    tasks = await all_tasks(app)
    assert len(tasks) == (2 if batch else 1)
    assert {r.headers["location"] for r in answers} <= {f"/tasks/{t.id}" for t in tasks}
    assert len({r.headers["location"] for r in answers}) == 1
    # Back in the browser, another text: a new task. So is the same text from a new form.
    assert (await c.post("/tasks", data={**data, "prompt": "Something else"})).status_code == 303
    assert len(await all_tasks(app)) == 2 * len(tasks)
    key = key_of((await c.get("/tasks/new")).text)
    assert (await c.post("/tasks", data={**data, "form_key": key})).status_code == 303
    assert (await c.post("/tasks", data={**data, "form_key": "nonsense"})).status_code == 303
    assert len(await all_tasks(app)) == 4 * len(tasks)


async def test_a_second_click_starts_no_second_chat_and_sends_no_second_message(web):
    client, app, _ = web
    c = await client("ann", token=True)
    data = {"csrf_token": c.csrf, "repo": "acme/shop", "base_branch": "main", "message": "Plan it.",
            "form_key": key_of((await c.get("/scope")).text)}
    answers = await asyncio.gather(*[c.post("/scope", data=data) for _ in range(2)])
    assert [r.status_code for r in answers] == [303, 303]
    where = {r.headers["location"] for r in answers}
    assert len(where) == 1
    sid = where.pop().rsplit("/", 1)[1]
    async with app.state.sessions() as s, s.begin():
        (await s.get(ScopeSession, uuid.UUID(sid))).status = "idle"
    message = {"csrf_token": c.csrf, "message": "And tests."}
    answers = [await c.post(f"/scope/{sid}/messages", data=message) for _ in range(2)]
    assert [r.status_code for r in answers] == [303, 303]
    async with app.state.sessions() as s:
        assert len((await s.execute(select(ScopeSession))).scalars().all()) == 1
        assert [m.text for m in (await s.execute(select(ScopeMessage).order_by(ScopeMessage.id))).scalars()] \
            == ["Plan it.", "And tests."]


# What a pull request allows

async def test_failed_revision_offers_revise_not_run_again(web):
    client, app, _ = web
    c = await client("ann", token=True)
    tid = await new_task(c)
    await set_task(app, tid, status="failed", failure_reason="timeout", pr_url=PR, finished_at=repo.now())
    page = (await c.get("/")).text
    assert f'action="/tasks/{tid}/rerun"' not in page and f'href="/tasks/{tid}#revise">Revise</a>' in page
    assert inbox.explain((await all_tasks(app))[0]) == {"text": "It ran longer than the time limit.", "action": "revise"}


async def test_closed_pull_request_offers_no_merge_and_no_revision_until_reopened(web, git):
    client, app, _ = web
    c = await client("root", admin=True, token=True)
    tid = await new_task(c)
    await set_task(app, tid, status="done", pr_url=PR, pr_state="closed", finished_at=repo.now() - timedelta(days=1))
    git._pr = lambda number: type("Spec", (), {"head": "x", "base": "main"})()
    git.pr_states[7] = "closed"
    for state in ("closed", "open"):
        git.pr_states[7] = state
        r = await c.post(f"/tasks/{tid}/check-pr", data={"csrf_token": c.csrf})
        assert r.status_code == 303
        page = (await c.get(f"/tasks/{tid}")).text
        assert ('id="pr-closed"' in page) is (state == "closed")
        assert ('id="merge"' in page) is ('id="revise"' in page) is (state == "open")


# Pages that refresh a part of themselves

async def test_refresh_without_a_session_goes_to_the_login_as_a_whole(web):
    client, *_ = web
    c = await client()
    r = await c.get("/", headers={"HX-Request": "true"})
    assert r.headers["hx-redirect"] == "/login" and "location" not in r.headers
    assert (await c.get("/")).headers["location"] == "/login"
