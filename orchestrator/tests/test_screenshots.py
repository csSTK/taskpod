"""Screenshots on scoping chat messages (BUILD_SPEC 15.2): limits, the sandbox files, deletion."""

import base64
import json
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from conftest import make_settings
from taskpod import attachments, scope, service
from taskpod.db import repo
from taskpod.db.models import ScopeAttachment, ScopeMessage, ScopeSession, Task, TaskEvent
from taskpod.k8s import jobs
from taskpod.worker import Worker
import test_web
from test_web import csrf

web = test_web.web  # the shared app fixture

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200
JPEG = b"\xff\xd8\xff\xe0" + b"\x01" * 300
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x02" * 50


# Limits and prompt text (no database)

def test_types_are_sniffed_from_the_content():
    assert attachments.sniff(PNG) == "image/png" and attachments.sniff(JPEG) == "image/jpeg"
    assert attachments.sniff(WEBP) == "image/webp" and attachments.sniff(b"GIF89a....") == "image/gif"
    assert attachments.sniff(b"<svg onload=alert(1)>") is None
    with pytest.raises(attachments.AttachmentError, match="PNG, JPEG"):
        attachments.validate([("evil.png", b"<html>")], chat_count=0, chat_bytes=0)


def test_limits():
    ok = attachments.validate([("a/../b\".png", PNG), ("", JPEG), ("empty", b"")], chat_count=2, chat_bytes=0)
    assert [(u.name, u.mime) for u in ok] == [("a..b.png", "image/png"), ("screenshot-4", "image/jpeg")]
    with pytest.raises(attachments.AttachmentError, match="at most 4 screenshots to one message"):
        attachments.validate([("x", PNG)] * 5, chat_count=0, chat_bytes=0)
    with pytest.raises(attachments.AttachmentError, match="at most 8 screenshots"):
        attachments.validate([("x", PNG)] * 2, chat_count=7, chat_bytes=0)
    with pytest.raises(attachments.AttachmentError, match="larger than 450 KB"):
        attachments.validate([("big", PNG + b"\x00" * attachments.MAX_BYTES)], chat_count=0, chat_bytes=0)
    with pytest.raises(attachments.AttachmentError, match="600 KB together"):
        attachments.validate([("x", PNG + b"\x00" * 300_000)], chat_count=1, chat_bytes=400_000)


def _mounted(n, size=100, message_id=1):
    return attachments.Mounted(n, message_id, f"shot{n}.png", "image/png", PNG + b"\x00" * size)


def test_fit_keeps_the_newest_that_fit_next_to_the_prompt():
    shots = [_mounted(1, 300_000), _mounted(2, 300_000), _mounted(3, 300_000)]
    kept, omitted = attachments.fit(shots, "p" * 100)
    assert [m.number for m in kept] == [2, 3] and omitted == 1
    kept, omitted = attachments.fit(shots, "p" * 900_000)
    assert kept == [] and omitted == 3


def test_scope_prompt_names_the_files_under_their_message():
    prompt = scope.compose_prompt("acme/shop", "main", [
        ("user", "The login form breaks.", ["/task/attachments/1.png", "/task/attachments/2.jpg"]),
        ("agent", "Which browser?"), ("user", "Firefox.", [])], scope.normalize_draft(None))
    assert ("The login form breaks.\n\nScreenshots with this message (look at them with the Read tool): "
            "`/task/attachments/1.png`, `/task/attachments/2.jpg`") in prompt
    assert prompt.count("Screenshots with this message") == 1


def test_secret_and_job_mount_the_files_beside_the_prompt():
    run = scope.ScopeRun(id=uuid.uuid4(), user_id=uuid.uuid4(), repo="acme/shop", base_branch="main", attempt=1)
    shots = [_mounted(1), attachments.Mounted(2, 1, "b", "image/jpeg", JPEG)]
    secret = jobs.task_secret(run, make_settings(), claude_token="c", git_token="g", prompt="p", minted_at="t",
                              attachments=shots)
    assert base64.b64decode(secret["data"]["attachment-2.jpg"]) == JPEG
    assert "attachment-1.png" not in secret["stringData"]
    m = jobs.job_manifest(run, make_settings(), runtime_class=None, attachments=shots)
    prompt_volume = next(v for v in m["spec"]["template"]["spec"]["volumes"] if v["name"] == "prompt")
    assert prompt_volume["secret"]["items"] == [
        {"key": "prompt.md", "path": "prompt.md"},
        {"key": "attachment-1.png", "path": "attachments/1.png"},
        {"key": "attachment-2.jpg", "path": "attachments/2.jpg"}]
    assert shots[0].path == "/task/attachments/1.png"
    # Without screenshots nothing changes
    plain = jobs.task_secret(run, make_settings(), claude_token="c", git_token="g", prompt="p", minted_at="t")
    assert "data" not in plain


# Worker: the chat's turns and the task's runs get the files; done deletes them

async def _accept(sessions, user):
    async with sessions() as s, s.begin():
        u = await s.get(type(user), user.id)
        u.accepted_notice_at = repo.now()


async def _scope_with_shots(sessions, user, shots=(("login.png", PNG),)) -> uuid.UUID:
    await _accept(sessions, user)
    async with sessions() as s, s.begin():
        u = await s.get(type(user), user.id)
        sc = await service.create_scope(s, make_settings(), u, repo_name="acme/shop", message="The login form breaks.",
                                        base_branch="main", screenshots=list(shots))
        return sc.id


async def _shots(sessions, sid):
    async with sessions() as s:
        return (await s.execute(select(ScopeAttachment).where(ScopeAttachment.session_id == sid)
                                .order_by(ScopeAttachment.id))).scalars().all()


async def test_turns_and_task_runs_get_the_screenshots_and_done_deletes_them(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    sid = await _scope_with_shots(sessions, user, [("login.png", PNG), ("error.jpg", JPEG)])
    await worker.tick()
    async with sessions() as s:
        sc = await s.get(ScopeSession, sid)
    secret = cluster.secrets[sc.job_name]
    assert base64.b64decode(secret.data["attachment-1.png"]) == PNG
    assert base64.b64decode(secret.data["attachment-2.jpg"]) == JPEG
    assert "`/task/attachments/1.png`, `/task/attachments/2.jpg`" in secret.data["prompt.md"]

    cluster.start_pod(sc.job_name)
    cluster.log(sc.job_name, "TASKPOD_SCOPE " + json.dumps({"reply": "Got it.", "draft": {
        "title": "Fix login", "task_text": "Fix the login form."}}))
    cluster.terminate(sc.job_name, json.dumps({"result": "ok", "summary": "x"}))
    await worker.tick()

    async with sessions() as s, s.begin():
        u = await s.get(type(user), user.id)
        task = await service.task_from_scope(s, make_settings(), u, str(sid))
        task_id = task.id
    await worker.tick()
    async with sessions() as s:
        task = await s.get(Task, task_id)
    secret = cluster.secrets[task.job_name].data
    assert base64.b64decode(secret["attachment-2.jpg"]) == JPEG
    assert secret["prompt.md"].startswith("Fix the login form.")
    assert "## Screenshots" in secret["prompt.md"]
    assert '- `/task/attachments/1.png` (login.png), with the message: "The login form breaks."' in secret["prompt.md"]

    cluster.start_pod(task.job_name)
    cluster.terminate(task.job_name, json.dumps({"result": "ok", "commit": "abc", "summary": "Fixed."}))
    await worker.tick()
    async with sessions() as s:
        if (await s.get(Task, task_id)).status == "pushing":
            await worker.tick()
    async with sessions() as s:
        assert (await s.get(Task, task_id)).status == "done"
        lines = (await s.execute(select(TaskEvent.line).where(TaskEvent.task_id == task_id))).scalars().all()
    shots = await _shots(sessions, sid)
    assert [(a.data, a.deleted_at is not None, a.name) for a in shots] == [
        (None, True, "login.png"), (None, True, "error.jpg")]
    assert "deleted 2 screenshots from the scoping chat" in lines


async def test_failed_task_keeps_them_for_run_again_until_housekeeping(sessions, user, cluster, git):
    worker = Worker(make_settings(branch_retention_days=7, needs_input_days=14), sessions, cluster, git)
    sid = await _scope_with_shots(sessions, user)
    async with sessions() as s, s.begin():
        sc = await s.get(ScopeSession, sid)
        sc.status, sc.draft = "idle", json.dumps({"title": "T", "task_text": "Do it."})
        task = await service.task_from_scope(s, make_settings(), await s.get(type(user), user.id), str(sid))
        task.status, task.finished_at = "failed", repo.now() - timedelta(days=2)
    # An idle chat without a task, untouched for long, and a closed one
    old = await _scope_with_shots(sessions, user)
    closed = await _scope_with_shots(sessions, user)
    fresh = await _scope_with_shots(sessions, user)
    async with sessions() as s, s.begin():
        for x in (old, closed, fresh):
            (await s.get(ScopeSession, x)).status = "idle"
        (await s.get(ScopeSession, old)).updated_at = repo.now() - timedelta(days=15)
        (await s.get(ScopeSession, closed)).status = "closed"
    assert await worker.delete_stale_screenshots() == 2
    assert (await _shots(sessions, sid))[0].data == PNG  # failed 2 days ago: "Run again" still has it
    assert (await _shots(sessions, fresh))[0].data == PNG
    assert (await _shots(sessions, old))[0].data is None and (await _shots(sessions, closed))[0].data is None

    async with sessions() as s, s.begin():
        (await s.get(Task, task.id)).finished_at = repo.now() - timedelta(days=8)
    assert await worker.delete_stale_screenshots() == 1
    assert (await _shots(sessions, sid))[0].data is None


async def test_closing_a_chat_deletes_its_screenshots(sessions, user):
    sid = await _scope_with_shots(sessions, user)
    async with sessions() as s, s.begin():
        (await s.get(ScopeSession, sid)).status = "idle"
    async with sessions() as s, s.begin():
        await service.close_scope(s, await s.get(type(user), user.id), str(sid))
    assert (await _shots(sessions, sid))[0].data is None


# Page and API

async def test_upload_on_the_page_view_it_and_keep_the_text_on_errors(web):
    client, app, _ = web
    c = await client("ann", token=True)
    r = await c.post("/scope", data={"csrf_token": c.csrf, "repo": "acme/shop", "base_branch": "main",
                                     "message": "Look at this."},
                     files=[("screenshots", ("bug.png", PNG, "image/png"))])
    assert r.status_code == 303, r.text
    sid = r.headers["location"].rsplit("/", 1)[1]
    async with app.state.sessions() as s, s.begin():
        sc = await s.get(ScopeSession, uuid.UUID(sid))
        sc.status = "idle"
        shot = (await s.execute(select(ScopeAttachment).where(ScopeAttachment.session_id == sc.id))).scalar()
    page = (await c.get(f"/scope/{sid}")).text
    assert f'src="/scope/{sid}/screenshots/{shot.id}"' in page and 'alt="Screenshot: bug.png"' in page
    assert 'enctype="multipart/form-data"' in page and 'name="screenshots"' in page

    img = await c.get(f"/scope/{sid}/screenshots/{shot.id}")
    assert img.status_code == 200 and img.content == PNG and img.headers["content-type"] == "image/png"
    assert "sandbox" in img.headers["content-security-policy"] and img.headers["cache-control"] == "private, no-store"
    other = await client("bob", token=True)
    assert (await other.get(f"/scope/{sid}/screenshots/{shot.id}")).status_code == 404

    # A file that is not an image: the page says so and keeps the message
    r = await c.post(f"/scope/{sid}/messages", data={"csrf_token": c.csrf, "message": "And this one."},
                     files=[("screenshots", ("x.png", b"<html>", "image/png"))])
    assert r.status_code == 422 and "PNG, JPEG, GIF or WebP" in r.text and ">And this one.</textarea>" in r.text
    # An empty file input sends no screenshot
    r = await c.post(f"/scope/{sid}/messages", data={"csrf_token": c.csrf, "message": "No picture."},
                     files=[("screenshots", ("", b"", "application/octet-stream"))])
    assert r.status_code == 303
    assert len(await _shots(app.state.sessions, uuid.UUID(sid))) == 1

    # Deleted: the chat says so, the file is gone
    async with app.state.sessions() as s, s.begin():
        await attachments.delete_for_session(s, uuid.UUID(sid), repo.now())
    assert (await c.get(f"/scope/{sid}/screenshots/{shot.id}")).status_code == 404
    assert "Screenshot deleted: bug.png" in (await c.get(f"/scope/{sid}")).text


async def test_api_takes_base64_and_lists_them_and_the_task_page_tells(web):
    client, app, _ = web
    c = await client("ann", token=True)
    r = await c.post("/api/scopes", json={"repo": "acme/shop", "message": "See screenshot.", "screenshots": [
        {"name": "a.png", "data": base64.b64encode(PNG).decode()}]}, headers=csrf(c))
    assert r.status_code == 201, r.text
    body = r.json()
    shot = body["messages"][0]["screenshots"][0]
    assert {k: shot[k] for k in ("name", "mime", "size", "deleted_at")} == {
        "name": "a.png", "mime": "image/png", "size": len(PNG), "deleted_at": None}
    sid = body["scope_id"]
    got = await c.get(f"/api/scopes/{sid}/screenshots/{shot['id']}")
    assert got.status_code == 200 and got.content == PNG
    bad = await c.post("/api/scopes", json={"repo": "acme/shop", "message": "x", "screenshots": [
        {"data": "not base64!"}]}, headers=csrf(c))
    assert bad.status_code == 422 and bad.json()["code"] == "invalid_screenshot"

    async with app.state.sessions() as s, s.begin():
        sc = await s.get(ScopeSession, uuid.UUID(sid))
        sc.status, sc.draft = "idle", json.dumps({"title": "T", "task_text": "Do it."})
    r = await c.post(f"/api/scopes/{sid}/task", json={}, headers=csrf(c))
    task_id = r.json()["id"]
    page = (await c.get(f"/tasks/{task_id}")).text
    assert "1 screenshot from the" in page and "deleted when its pull request is opened" in page
