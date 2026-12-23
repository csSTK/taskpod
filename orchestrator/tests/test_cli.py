"""Personal API tokens (BUILD_SPEC 14) and the `taskpod` CLI (cli/) against a real server."""

import asyncio
import io
import json
import os
import socket
import sys
import threading
import time
from datetime import timedelta

import httpx
import pytest
import uvicorn
from sqlalchemy import select, update

import test_web
from conftest import CLAUDE_TOKEN, make_settings
from taskpod import service
from taskpod.db import repo
from taskpod.db.models import ApiToken, Task, TaskEvent, User
from taskpod.main import create_app
from test_web import csrf

web = test_web.web


# API tokens

async def test_api_token_lifecycle(web, sessions):
    client, app, _ = web
    c = await client("ann", token=True)
    r = await c.post("/api/me/tokens", json={"name": "laptop", "days": 30}, headers=csrf(c))
    assert r.status_code == 201, r.text
    plain, tid = r.json()["token"], r.json()["id"]
    assert plain.startswith("tp_") and r.json()["prefix"] == plain[:10]
    async with sessions() as s:
        row = (await s.execute(select(ApiToken))).scalar_one()
    assert row.token_hash != plain and plain not in row.token_hash  # only the hash is stored
    listed = (await c.get("/api/me/tokens")).json()["tokens"]
    assert listed[0]["id"] == tid and "token" not in listed[0]

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as bare:
        auth = {"Authorization": f"Bearer {plain}"}
        assert (await bare.get("/api/me", headers=auth)).json()["subject"] == "ann"
        # No cookie and no CSRF token needed for a token.
        r = await bare.post("/api/tasks", json={"repo": "acme/a", "title": "T", "prompt": "P"}, headers=auth)
        assert r.status_code == 201, r.text
        # A token cannot make tokens.
        r = await bare.post("/api/me/tokens", json={"name": "x", "days": 30}, headers=auth)
        assert r.status_code == 403 and r.json()["code"] == "session_required"
        # Wrong, malformed or other schemes never fall back to anything.
        for header in ("Bearer tp_wrong", "Bearer abc", "Basic dXNlcjpwYXNz"):
            assert (await bare.get("/api/me", headers={"Authorization": header})).status_code == 401
        async with sessions() as s, s.begin():
            await s.execute(update(ApiToken).values(expires_at=repo.now() - timedelta(seconds=1)))
        assert (await bare.get("/api/me", headers=auth)).status_code == 401
    assert (await c.delete(f"/api/me/tokens/{tid}", headers=csrf(c))).status_code == 204
    assert (await c.get("/api/me/tokens")).json()["tokens"] == []
    r = await c.post("/api/me/tokens", json={"name": "x", "days": 7}, headers=csrf(c))
    assert r.status_code == 422


async def test_api_token_page_shows_it_once(web):
    client, _, _ = web
    c = await client("bo")
    r = await c.post("/token/api-tokens", data={"csrf_token": c.csrf, "name": "ci", "days": "90"})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert 'id="new-api-token"' in r.text and "tp_" in r.text
    again = await c.get("/token")
    assert 'id="new-api-token"' not in again.text and "ci" in again.text


# The CLI against a real server

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(database_url, sessions, cluster, git):
    """The app served by uvicorn in a thread, with its own engine in that thread's loop."""
    port = free_port()
    settings = test_web.app_for(sessions, cluster, git)[1]
    state = {}

    def run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        sm = repo.make_sessionmaker(repo.make_engine(database_url))
        app = create_app(settings, sm, cluster, git, start_worker=False)
        srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
        state["srv"] = srv
        loop.run_until_complete(srv.serve())

    t = threading.Thread(target=run, daemon=True)
    t.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=1)
            break
        except httpx.HTTPError:
            time.sleep(0.1)
    yield f"http://127.0.0.1:{port}"
    state["srv"].should_exit = True
    t.join(timeout=10)


async def make_token(sessions, cluster, name="cli-user") -> str:
    async with sessions() as s, s.begin():
        u = User(subject=name, display_name=name, accepted_notice_at=repo.now())
        s.add(u)
        await s.flush()
        await service.save_token(s, cluster, make_settings(), u, CLAUDE_TOKEN)
        _, plain = await service.create_api_token(s, u, "test", 30)
    return plain


def cli(*argv, stdin=None):
    from taskpod_cli import main as cli_main
    out = io.StringIO()
    old = sys.stdin
    if stdin is not None:
        sys.stdin = io.StringIO(stdin)
    try:
        code = cli_main.main(list(argv), out=out)
    finally:
        sys.stdin = old
    return code, out.getvalue()


async def test_cli_end_to_end(server, sessions, cluster, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("TASKPOD_URL", raising=False)
    monkeypatch.delenv("TASKPOD_TOKEN", raising=False)
    token = await make_token(sessions, cluster)

    def run(*argv, stdin=None):
        return asyncio.get_running_loop().run_in_executor(None, lambda: cli(*argv, stdin=stdin))

    code, out = await run("whoami")
    assert code == 2  # not logged in
    code, out = await run("login", "--url", server, "--token-stdin", stdin=token + "\n")
    assert code == 0 and "as cli-user" in out
    cfg = tmp_path / "taskpod" / "config.json"
    assert json.loads(cfg.read_text())["token"] == token and oct(os.stat(cfg).st_mode & 0o777) == "0o600"

    code, out = await run("repos")
    assert code == 0
    code, out = await run("submit", "acme/shop", "-m", "Fix the footer year\n\nIt says 2025.", "-k", "SHOP-1")
    assert code == 0 and "acme/shop" in out and "queued" in out
    async with sessions() as s:
        task = (await s.execute(select(Task))).scalar_one()
    assert task.title == "Fix the footer year" and task.ticket_key == "SHOP-1"
    short = str(task.id)[:8]

    code, out = await run("list")
    assert code == 0 and short in out and "Fix the footer year" in out
    code, out = await run("show", short, "--json")
    assert json.loads(out)["id"] == str(task.id)
    code, out = await run("submit", "acme/a", "--also", "acme/b", "-t", "Bump", "-m", "Bump deps", "--hold")
    assert code == 0 and out.count("waiting") == 2
    code, out = await run("cancel", short)
    assert code == 0 and "cancelled" in out
    code, out = await run("wait", short)
    assert code == 1  # cancelled
    code, out = await run("logs", short)
    assert code == 0 and "cancelled" in out
    code, out = await run("open", short, "--print-only")
    assert out.strip() == f"{server}/tasks/{task.id}"
    code, out = await run("show", "zzzz")
    assert code == 1


async def test_logs_without_follow_prints_a_long_log_to_its_end(server, sessions, cluster, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("TASKPOD_URL", server)
    monkeypatch.setenv("TASKPOD_TOKEN", await make_token(sessions, cluster))

    def run(*argv):
        return asyncio.get_running_loop().run_in_executor(None, lambda: cli(*argv))

    await run("submit", "acme/shop", "-m", "Long log")
    async with sessions() as s, s.begin():
        task = (await s.execute(select(Task))).scalar_one()
        s.add_all(TaskEvent(task_id=task.id, stage="runner", line=f"L{n}", at=repo.now()) for n in range(1200))
    code, out = await run("logs", str(task.id))
    lines = out.splitlines()
    assert code == 0 and lines[-2].endswith("L1199") and lines[-1] == "-- queued"
    assert sum("[runner] L" in line for line in lines) == 1200


# The CLI against a scripted server

TASK_ID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def scripted(monkeypatch, tmp_path):
    """scripted(answers, *argv): runs the CLI; each request gets the next answer (a response or an exception)."""
    from taskpod_cli import main as cli_main
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("TASKPOD_URL", "https://taskpod.test")
    monkeypatch.setenv("TASKPOD_TOKEN", "tp_x")
    monkeypatch.setattr(cli_main.time, "sleep", lambda seconds: None)

    def run(answers, *argv):
        requests, left = [], list(answers)

        def handler(request):
            requests.append(request)
            answer = left.pop(0) if len(left) > 1 else left[0]
            if isinstance(answer, Exception):
                raise answer
            return answer

        out = io.StringIO()
        code = cli_main.main(list(argv), transport=httpx.MockTransport(handler), out=out)
        return code, out.getvalue(), requests

    return run


def task_answer(status, **extra):
    return httpx.Response(200, json={"id": TASK_ID, "status": status, "title": "T", "repo": "acme/a", **extra})


def sse(*events, drop=False):
    """An event stream; `drop` breaks the connection at its end instead of closing it."""
    class Body(httpx.SyncByteStream):
        def __iter__(self):
            for event_id, event, data in events:
                yield (f"id: {event_id}\n" if event_id else "").encode()
                yield f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()
            if drop:
                raise httpx.RemoteProtocolError("peer closed connection")

    return httpx.Response(200, stream=Body())


def log_line(n, text=None):
    return (n, "line", {"id": n, "at": "2026-12-01T10:00:00+00:00", "stage": "runner", "line": text or f"L{n}"})


def test_wait_survives_a_restart_of_taskpod(scripted, capsys):
    code, out, requests = scripted(
        [task_answer("running"), httpx.ConnectError("refused"), httpx.Response(503, text="no server"),
         task_answer("running"), task_answer("done")], "wait", TASK_ID)
    assert code == 0 and "done" in out and len(requests) == 5
    assert capsys.readouterr().err.count("trying again") == 1


def test_wait_gives_up_with_its_own_exit_code(scripted, monkeypatch):
    from taskpod_cli import main as cli_main
    monkeypatch.setattr(cli_main, "RETRY_SECONDS", 0)
    assert scripted([httpx.ConnectError("refused")], "wait", TASK_ID)[0] == 4
    assert scripted([httpx.ConnectError("refused")], "wait", "11111111")[0] == 4
    assert scripted([httpx.ConnectError("refused")], "list")[0] == 1  # other commands do not wait


def test_logs_follow_reconnects_after_the_last_line(scripted):
    status = ("", "status", {"status": "running"})
    code, out, requests = scripted(
        [sse(log_line(7), status, drop=True), sse(log_line(8), status),
         sse(log_line(9), ("", "status", {"status": "done"}), ("", "end", {}))], "logs", "-f", TASK_ID)
    assert code == 0
    assert [line.split()[-1] for line in out.splitlines()] == ["L7", "running", "L8", "L9", "done"]
    assert [r.headers.get("last-event-id") for r in requests] == [None, "7", "8"]


def test_dropped_log_without_follow_is_an_error_not_a_traceback(scripted, capsys):
    code, _, requests = scripted([sse(log_line(1), drop=True)], "logs", TASK_ID)
    assert code == 1 and len(requests) == 1 and "RemoteProtocolError" in capsys.readouterr().err


def test_control_characters_do_not_reach_the_terminal(scripted, capsys):
    evil = "a\x1b]52;c;QUJD\x07b\x9b2Jc\td\u00e9"
    clean = "a?]52;c;QUJD?b?2Jc\td\u00e9"
    _, out, _ = scripted([sse(log_line(1, evil), ("", "status", {"status": "done"}))], "logs", TASK_ID)
    assert clean in out
    _, out, _ = scripted([task_answer("done", summary=evil + "\nsecond line")], "show", TASK_ID)
    assert clean + "\n    second line" in out
    _, out, _ = scripted([task_answer("done", summary=evil)], "show", TASK_ID, "--json")
    assert json.loads(out)["summary"] == evil
    scripted([httpx.Response(404, json={"message": evil})], "show", TASK_ID)
    assert clean in capsys.readouterr().err


def test_redirects_and_other_pages_are_explained(scripted, capsys):
    code, _, _ = scripted([httpx.Response(308, headers={"location": "https://t.example/api/me"})], "whoami")
    assert code == 1 and "redirects to https://t.example/api/me" in capsys.readouterr().err
    code, _, _ = scripted([httpx.Response(200, text="<html>")], "whoami")
    assert code == 1 and "Is the address right?" in capsys.readouterr().err


@pytest.mark.parametrize("url, warned", [("http://t.example", True), ("https://t.example", False),
                                         ("http://127.0.0.1:8080", False), ("http://localhost", False)])
def test_login_warns_about_http(scripted, monkeypatch, capsys, url, warned):
    monkeypatch.setattr(sys, "stdin", io.StringIO("tp_x\n"))
    code, _, _ = scripted([httpx.Response(200, json={"subject": "ann"})], "login", "--url", url, "--token-stdin")
    assert code == 0 and ("not encrypted" in capsys.readouterr().err) == warned


def test_submit_with_a_missing_file(scripted, capsys):
    code, _, requests = scripted([task_answer("queued")], "submit", "acme/a", "-f", "/nonexistent")
    assert code == 2 and requests == [] and "No such file" in capsys.readouterr().err
