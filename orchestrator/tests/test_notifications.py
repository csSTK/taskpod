"""Notifications (BUILD_SPEC 15.3): state keys, the scan, webhook checks and delivery, API and page."""

import asyncio
import json
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select, update

from conftest import MASTER_KEY, make_settings
from taskpod import notifications, vault
from taskpod.db import repo
from taskpod.db.models import MergeState, Notification, Task, TaskStatus, User, WebhookState
from taskpod.notifications import WebhookError
from taskpod.worker import Worker
import test_web
from test_web import csrf
from test_worker import ok_message, submit

web = test_web.web  # the shared app fixture

KEY = vault.load_master_key(MASTER_KEY)
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


def task(**kw) -> Task:
    base = dict(id=uuid.uuid4(), user_id=uuid.uuid4(), title="T", prompt="p", repo="acme/shop",
                work_branch="claude/x", status=TaskStatus.QUEUED, attempt=1)
    base.update(kw)
    return Task(**base)


class Recorder:
    """An httpx transport that records requests and answers with `status`."""

    def __init__(self, status=200, error: Exception | None = None):
        self.status, self.error, self.requests = status, error, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.error:
            raise self.error
        return httpx.Response(self.status)

    @property
    def transport(self):
        return httpx.MockTransport(self)


# State keys

def test_state_of_each_kind():
    assert notifications.state(task()) is None
    assert notifications.state(task(status=TaskStatus.RUNNING)) is None
    assert notifications.state(task(status=TaskStatus.DONE)).kind == "pr_opened"
    assert notifications.state(task(status=TaskStatus.DONE, revised_at=NOW)).kind == "pr_updated"
    failed = notifications.state(task(status=TaskStatus.FAILED, failure_reason="timeout"))
    assert (failed.kind, failed.text) == ("failed", "Failed: Hit time limit")
    assert notifications.state(task(status=TaskStatus.FAILED, failure_reason="stopped")).kind == "stopped"
    assert notifications.state(task(status=TaskStatus.NEEDS_INPUT)).kind == "needs_input"
    paused = notifications.state(task(status=TaskStatus.WAITING, resume_at=NOW))
    assert paused.kind == "paused" and "12:00 UTC" in paused.text
    assert notifications.state(task(status=TaskStatus.WAITING)) is None  # held, not paused
    assert notifications.state(task(status=TaskStatus.DONE, merge_state=MergeState.REQUESTED)) is None
    assert notifications.state(task(status=TaskStatus.DONE, merge_state=MergeState.MERGED)).kind == "merged"
    mf = notifications.state(task(status=TaskStatus.DONE, merge_state=MergeState.FAILED,
                                  merge_detail="Checks failed\nmore", merge_requested_at=NOW))
    assert (mf.kind, mf.text) == ("merge_failed", "Merge failed: Checks failed")


def test_state_key_changes_with_the_attempt():
    assert notifications.state(task(status=TaskStatus.DONE, attempt=1)).key != \
        notifications.state(task(status=TaskStatus.DONE, attempt=2)).key


# Webhook URL checks

@pytest.mark.parametrize("url", [
    "http://example.com/hook",                 # plain http
    "https://127.0.0.1/hook", "https://10.1.2.3/hook", "https://169.254.169.254/latest",
    "https://[::1]/hook", "https://[::ffff:127.0.0.1]/hook", "https://localhost/hook",
    "https://user:pw@example.com/hook", "ftp://example.com/", "not a url", "",
])
async def test_resolve_refuses(url):
    with pytest.raises(WebhookError):
        await notifications.resolve(url, allow_private=False)


async def test_resolve_with_private_hosts_allowed():
    t = await notifications.resolve("http://127.0.0.1:8080/hook?k=v", allow_private=True)
    assert (t.host, t.port, t.ip) == ("127.0.0.1", 8080, "127.0.0.1")


async def test_resolve_public_ip_literal():
    t = await notifications.resolve("https://8.8.8.8/x", allow_private=False)
    assert (t.ip, t.port) == ("8.8.8.8", 443)


async def test_post_goes_to_the_checked_address_with_the_host_header():
    rec = Recorder()
    target = notifications.Target(url="https://hooks.example.com/services/T/B/secret", host="hooks.example.com",
                                  port=443, ip="203.0.113.7")
    await notifications.post(target, {"text": "hi"}, rec.transport)
    req = rec.requests[0]
    assert str(req.url) == "https://203.0.113.7/services/T/B/secret"
    assert req.headers["host"] == "hooks.example.com"
    assert req.extensions["sni_hostname"] == "hooks.example.com"
    assert json.loads(req.content) == {"text": "hi"}


async def test_post_errors_do_not_contain_the_url():
    target = notifications.Target(url="https://h.example.com/secret-path", host="h.example.com", port=443,
                                  ip="203.0.113.7")
    for rec in (Recorder(status=404), Recorder(error=httpx.ConnectError("boom https://h.example.com/secret-path"))):
        with pytest.raises(WebhookError) as exc:
            await notifications.post(target, {}, rec.transport)
        assert "secret-path" not in str(exc.value)


def test_webhook_ciphertext_is_bound_to_its_purpose():
    uid = uuid.uuid4()
    stored = vault.encrypt(KEY, uid, "https://example.com/x", notifications.WEBHOOK_PURPOSE)
    assert vault.decrypt(KEY, uid, stored, notifications.WEBHOOK_PURPOSE) == "https://example.com/x"
    with pytest.raises(vault.VaultError):
        vault.decrypt(KEY, uid, stored)  # not usable as the Claude token


# Scan and delivery through the worker

async def finish(worker, cluster, sessions, task_id):
    """Run a submitted task to `done` with the fake cluster."""
    await worker.tick()
    t = await load(sessions, task_id)
    cluster.start_pod(t.job_name)
    await worker.tick()
    cluster.terminate(t.job_name, ok_message())
    await worker.tick()
    await worker.tick()
    assert (await load(sessions, task_id)).status == TaskStatus.DONE


async def load(sessions, task_id) -> Task:
    async with sessions() as s:
        return await s.get(Task, task_id)


async def notes(sessions) -> list[Notification]:
    async with sessions() as s:
        return list((await s.execute(select(Notification).order_by(Notification.id))).scalars())


async def set_webhook(sessions, user, url="http://127.0.0.1:9/hook"):
    async with sessions() as s, s.begin():
        u = await s.get(User, user.id)
        await notifications.save_webhook(u, url, KEY, allow_private=True)


async def test_done_task_notifies_once_and_sends_the_webhook(sessions, user, cluster, git):
    worker = Worker(make_settings(notify_allow_private_hosts=True, public_url="https://taskpod.example"),
                    sessions, cluster, git)
    rec = Recorder()
    worker.notify_transport = rec.transport
    await set_webhook(sessions, user)
    task_id = await submit(sessions, user)
    await finish(worker, cluster, sessions, task_id)
    await worker.tick()
    assert rec.requests == []  # not from the reconcile loop
    await worker.deliver_webhooks()
    await worker.deliver_webhooks()

    [n] = await notes(sessions)
    assert (n.kind, n.webhook_state, n.webhook_attempts) == ("pr_opened", WebhookState.SENT, 1)
    [req] = rec.requests
    body = json.loads(req.content)
    assert body["event"] == "task.pr_opened"
    assert body["task"]["id"] == str(task_id)
    assert body["task"]["url"] == f"https://taskpod.example/tasks/{task_id}"
    assert body["text"] == body["content"]
    assert "https://github.com/acme/shop/pull/1" in body["text"]


async def test_rerun_notifies_again_and_legacy_tasks_stay_silent(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await finish(worker, cluster, sessions, task_id)
    legacy = await submit(sessions, user)
    async with sessions() as s, s.begin():  # a task from before the migration, already done
        await s.execute(update(Task).where(Task.id == legacy).values(status=TaskStatus.DONE, notified_state=None,
                                                                      finished_at=repo.now()))
    await worker.notify()
    await worker.notify()
    assert [n.task_id for n in await notes(sessions)] == [task_id]
    assert (await load(sessions, legacy)).notified_state == "1:done"
    assert (await notes(sessions))[0].webhook_state == WebhookState.NONE  # no webhook saved

    async with sessions() as s, s.begin():
        t = await s.get(Task, task_id)
        await repo.revise_task(s, t, "please fix", "revise")
    await finish(worker, cluster, sessions, task_id)
    assert [n.kind for n in await notes(sessions)] == ["pr_opened", "pr_updated"]


async def test_revision_without_changes_says_so(sessions, user, cluster, git):
    worker = Worker(make_settings(notify_allow_private_hosts=True), sessions, cluster, git)
    rec = Recorder()
    worker.notify_transport = rec.transport
    await set_webhook(sessions, user)
    task_id = await submit(sessions, user)
    await finish(worker, cluster, sessions, task_id)
    async with sessions() as s, s.begin():
        await repo.revise_task(s, await s.get(Task, task_id), "is this right?", "revise")
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.terminate(name, json.dumps({"result": "no_changes", "summary": "It is."}), exit_code=1)
    await worker.tick()
    await worker.tick()
    await worker.notify()
    await worker.deliver_webhooks()
    last = (await notes(sessions))[-1]
    assert (last.kind, last.text) == ("pr_updated", "Revision finished, nothing to change")
    body = json.loads(rec.requests[-1].content)
    assert body["event"] == "task.pr_updated"  # what receivers know
    assert "Revision finished, nothing to change" in body["text"] and "/pull/1" in body["text"]


async def test_webhook_retries_then_fails(sessions, user, cluster, git):
    worker = Worker(make_settings(notify_allow_private_hosts=True), sessions, cluster, git)
    rec = Recorder(status=500)
    worker.notify_transport = rec.transport
    await set_webhook(sessions, user)
    task_id = await submit(sessions, user)
    async with sessions() as s, s.begin():
        await s.execute(update(Task).where(Task.id == task_id).values(status=TaskStatus.NEEDS_INPUT))
    await worker.notify()
    await worker.deliver_webhooks()
    [n] = await notes(sessions)
    assert (n.kind, n.webhook_state, n.webhook_attempts) == ("needs_input", WebhookState.PENDING, 1)
    assert n.webhook_error == "The webhook answered HTTP 500."
    for _ in range(len(notifications.RETRY_DELAYS)):
        async with sessions() as s, s.begin():
            await s.execute(update(Notification).values(webhook_next_at=repo.now() - timedelta(seconds=1)))
        await worker.deliver_webhooks()
    [n] = await notes(sessions)
    assert (n.webhook_state, n.webhook_attempts) == (WebhookState.FAILED, 4)
    assert len(rec.requests) == 4


async def test_webhook_deleted_before_sending(sessions, user, cluster, git):
    worker = Worker(make_settings(notify_allow_private_hosts=True), sessions, cluster, git)
    await set_webhook(sessions, user)
    task_id = await submit(sessions, user)
    async with sessions() as s, s.begin():
        await s.execute(update(Task).where(Task.id == task_id).values(status=TaskStatus.NEEDS_INPUT))
        await notifications.scan(s, repo.now())
        u = await s.get(User, user.id)
        notifications.delete_webhook(u)
    await worker.deliver_webhooks()
    [n] = await notes(sessions)
    assert n.webhook_state == WebhookState.FAILED


async def test_old_notifications_are_deleted(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    async with sessions() as s, s.begin():
        s.add(Notification(user_id=user.id, task_id=task_id, kind="failed", text="Failed",
                           at=repo.now() - timedelta(days=31), webhook_state=WebhookState.NONE))
        s.add(Notification(user_id=user.id, task_id=task_id, kind="failed", text="Failed",
                           at=repo.now(), webhook_state=WebhookState.NONE))
    assert await worker.delete_old_notifications() == 1
    assert len(await notes(sessions)) == 1


# API and page

async def test_webhook_api(web, sessions):
    client, app, settings = web
    rec = Recorder()
    app.state.notify_transport = rec.transport
    c = await client("bob")
    r = await c.put("/api/me/webhook", json={"url": "https://127.0.0.1/hook"}, headers=csrf(c))
    assert r.status_code == 422 and r.json()["code"] == "invalid_webhook"
    r = await c.post("/api/me/webhook/test", headers=csrf(c))
    assert r.status_code == 422

    r = await c.put("/api/me/webhook", json={"url": "https://8.8.8.8/services/secret"}, headers=csrf(c))
    assert r.status_code == 200, r.text
    assert r.json()["webhook_host"] == "8.8.8.8"
    assert "secret" not in r.text
    me = (await c.get("/api/me")).json()
    assert me["webhook_host"] == "8.8.8.8" and "secret" not in json.dumps(me)

    r = await c.post("/api/me/webhook/test", headers=csrf(c))
    assert r.status_code == 200, r.text
    assert json.loads(rec.requests[0].content)["event"] == "test"

    r = await c.delete("/api/me/webhook", headers=csrf(c))
    assert r.json()["webhook_host"] is None


async def test_notifications_api_lists_only_own(web, sessions):
    client, app, settings = web
    a = await client("ann")
    b = await client("ben")
    async with sessions() as s, s.begin():
        users = {u.subject: u for u in (await s.execute(select(User))).scalars()}
        tid = (await repo.create_task(s, user=users["ann"], repo="acme/shop", title="Fix it", prompt="p", pipeline="plain")).id
        for i in range(3):
            s.add(Notification(user_id=users["ann"].id, task_id=tid, kind="failed", text=f"n{i}",
                               webhook_state=WebhookState.NONE))
    items = (await a.get("/api/me/notifications")).json()["items"]
    assert [i["text"] for i in items] == ["n2", "n1", "n0"]
    assert items[0]["task"] == {"id": str(tid), "title": "Fix it", "repo": "acme/shop", "url": f"/tasks/{tid}"}
    newer = (await a.get(f"/api/me/notifications?after={items[2]['id']}")).json()["items"]
    assert [i["text"] for i in newer] == ["n1", "n2"]
    assert (await b.get("/api/me/notifications")).json()["items"] == []

    page = await a.get("/notifications")
    assert page.status_code == 200 and "Fix it" in page.text and "n2" in page.text


async def test_notifications_page_saves_webhook(web, sessions):
    client, app, settings = web
    c = await client("cat")
    r = await c.post("/notifications/webhook", data={"url": "https://10.0.0.5/x", "csrf_token": c.csrf})
    assert r.status_code == 422 and "private or internal" in r.text
    r = await c.post("/notifications/webhook", data={"url": "https://8.8.8.8/x", "csrf_token": c.csrf})
    assert r.status_code == 303
    page = await c.get(r.headers["location"])
    assert "Webhook saved" in page.text and "8.8.8.8" in page.text


# Endpoints that answer slowly, endlessly or not at all, and restarts

async def serve(handler):
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, await notifications.resolve(f"http://127.0.0.1:{port}/hook", allow_private=True)


async def test_post_does_not_read_the_body():
    async def handler(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n")
        await writer.drain()
        await reader.read()  # the body never comes; the client hangs up

    server, target = await serve(handler)
    started = time.monotonic()
    await notifications.post(target, {"text": "hi"})
    assert time.monotonic() - started < 2
    server.close()


async def test_post_has_one_deadline_for_everything(monkeypatch):
    monkeypatch.setattr(notifications, "TIMEOUT_SECONDS", 0.6)

    async def handler(reader, writer):  # a header every 0.2 s: no single read ever times out
        writer.write(b"HTTP/1.1 200 OK\r\n")
        try:
            for i in range(20):
                writer.write(b"X-%d: y\r\n" % i)
                await writer.drain()
                await asyncio.sleep(0.2)
        except ConnectionError:
            pass

    server, target = await serve(handler)
    started = time.monotonic()
    with pytest.raises(WebhookError, match="did not answer"):
        await notifications.post(target, {})
    assert time.monotonic() - started < 2
    server.close()


async def test_slow_name_server_has_a_deadline(monkeypatch):
    monkeypatch.setattr(notifications, "TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(notifications.socket, "getaddrinfo", lambda *a, **kw: time.sleep(0.5))
    with pytest.raises(WebhookError, match="in time"):
        await notifications.resolve("https://slow.example/x", allow_private=False)


async def pending(sessions, user, attempts=0) -> int:
    task_id = await submit(sessions, user)
    async with sessions() as s, s.begin():
        n = Notification(user_id=user.id, task_id=task_id, kind="failed", text="Failed", webhook_attempts=attempts,
                         webhook_state=WebhookState.PENDING, webhook_next_at=repo.now() - timedelta(seconds=1))
        s.add(n)
        await s.flush()
        return n.id


async def test_delivery_cut_off_by_a_restart_is_sent_again_after_its_lease(sessions, user, monkeypatch):
    await set_webhook(sessions, user)
    await pending(sessions, user)
    rec = Recorder()

    async def deliver(at):
        await notifications.deliver_due(sessions, rec.transport, KEY, "", at, allow_private=True)

    async def killed(*a):
        raise asyncio.CancelledError

    at = repo.now()
    with monkeypatch.context() as m:
        m.setattr(notifications, "_deliver", killed)
        with pytest.raises(asyncio.CancelledError):
            await deliver(at)
    [n] = await notes(sessions)
    assert (n.webhook_state, n.webhook_attempts) == (WebhookState.PENDING, 1)  # counted before it was sent
    await deliver(at + timedelta(seconds=30))
    assert rec.requests == []
    await deliver(at + timedelta(minutes=3))
    [n] = await notes(sessions)
    assert (n.webhook_state, n.webhook_attempts, len(rec.requests)) == (WebhookState.SENT, 2, 1)


async def test_delivery_that_keeps_ending_the_process_is_given_up(sessions, user):
    await set_webhook(sessions, user)
    await pending(sessions, user, attempts=len(notifications.RETRY_DELAYS) + 1)
    rec = Recorder()
    await notifications.deliver_due(sessions, rec.transport, KEY, "", repo.now(), allow_private=True)
    [n] = await notes(sessions)
    assert n.webhook_state == WebhookState.FAILED and "restarted" in n.webhook_error and rec.requests == []


async def test_any_error_counts_as_a_failed_attempt(sessions, user):
    await set_webhook(sessions, user)
    await pending(sessions, user)
    rec = Recorder(error=RuntimeError("https://h.example/secret"))
    await notifications.deliver_due(sessions, rec.transport, KEY, "", repo.now(), allow_private=True)
    [n] = await notes(sessions)
    assert (n.webhook_state, n.webhook_attempts) == (WebhookState.PENDING, 1)
    assert n.webhook_error == "The webhook could not be called (RuntimeError)." and n.webhook_next_at > repo.now()


async def test_internationalized_and_unsendable_urls():
    assert notifications.parse_url("https://b\u00fccher.example/hook", allow_private=False)[1] == "xn--bcher-kva.example"
    for url in ("https://example.com/\x7f", "https://-bad-\u00fc.example/"):
        with pytest.raises(WebhookError, match="not a valid URL"):
            notifications.parse_url(url, allow_private=False)
    rec = Recorder()
    target = notifications.Target(url="https://b\u00fccher.example:8443/h", host="xn--bcher-kva.example", port=8443,
                                  ip="203.0.113.7")
    await notifications.post(target, {}, rec.transport)
    assert rec.requests[0].headers["host"] == "xn--bcher-kva.example:8443"


async def test_revision_after_a_failed_merge_notifies_again(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await finish(worker, cluster, sessions, task_id)
    async with sessions() as s, s.begin():
        await s.execute(update(Task).where(Task.id == task_id).values(
            merge_state=MergeState.FAILED, merge_detail="Checks failed", merge_requested_at=repo.now()))
    await worker.notify()
    async with sessions() as s, s.begin():
        await repo.revise_task(s, await s.get(Task, task_id), "please fix", "revise")
    t = await load(sessions, task_id)
    assert (t.merge_state, t.merge_detail) == (None, None)
    async with sessions() as s, s.begin():
        await s.execute(update(Task).where(Task.id == task_id).values(status=TaskStatus.NEEDS_INPUT))
    await worker.notify()
    assert [n.kind for n in await notes(sessions)] == ["pr_opened", "merge_failed", "needs_input"]


async def test_running_worker_sends_webhooks_beside_its_ticks(sessions, user, cluster, git, monkeypatch):
    worker = Worker(make_settings(notify_allow_private_hosts=True), sessions, cluster, git)
    rec = Recorder()
    worker.notify_transport = rec.transport
    await set_webhook(sessions, user)
    await pending(sessions, user)

    async def stuck():
        await asyncio.sleep(60)

    monkeypatch.setattr(worker, "tick", stuck)
    monkeypatch.setattr(worker, "run_intake_forever", stuck)
    running = asyncio.create_task(worker.run_forever())
    for _ in range(100):
        if (await notes(sessions))[0].webhook_state == WebhookState.SENT:
            break
        await asyncio.sleep(0.05)
    for t in (running, worker._webhook_task, worker._intake_task):
        t.cancel()
    assert len(rec.requests) == 1
