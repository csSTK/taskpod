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
from taskpod.db.models import ApiToken, Task, User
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
