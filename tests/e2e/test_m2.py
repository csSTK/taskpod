"""M2 acceptance tests on kind that need a real pod (BUILD_SPEC section 18). Tests 1 to 5 run
against Postgres in orchestrator/tests/test_web.py; here: test 6 (cancel removes the pod within
30 s), test 7 (the live log shows lines while the task runs), and api_key mode with the real CLI.

Talks to the task page over HTTP through `kubectl port-forward`, like a browser would.
"""

import base64
import contextlib
import json
import os
import socket
import subprocess
import time
import uuid

import httpx
import pytest

from test_m1 import NS_SANDBOX, NS_SYSTEM, REPO, kubectl, set_env, unset_env

pytestmark = pytest.mark.skipif(os.environ.get("TASKPOD_E2E") != "1", reason="set TASKPOD_E2E=1 and run kind-up.sh")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def port_forward():
    """A port-forward to the current orchestrator pod. Start it after any Deployment change:
    a rollout replaces the pod and ends an existing forward."""
    port = _free_port()
    proc = subprocess.Popen(["kubectl", "-n", NS_SYSTEM, "port-forward", "svc/taskpod", f"{port}:8080"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                if httpx.get(url + "/readyz", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        yield url
    finally:
        proc.terminate()


@pytest.fixture
def base_url():
    with port_forward() as url:
        yield url


def admin_password() -> str:
    raw = kubectl("-n", NS_SYSTEM, "get", "secret", "taskpod-generated", "-o", "jsonpath={.data.admin-password}")
    return base64.b64decode(raw).decode()


class Browser:
    def __init__(self, base_url: str):
        self.http = httpx.Client(base_url=base_url, timeout=30)
        self.csrf = ""

    def login(self, username: str, password: str):
        r = self.http.post("/auth/local/login", json={"username": username, "password": password})
        assert r.status_code == 200, r.text
        self.csrf = r.json()["csrf_token"]
        self.post("/api/me/accept-notice")

    def post(self, path, **kw):
        return self.http.post(path, headers={"X-CSRF-Token": self.csrf}, **kw)

    def put(self, path, **kw):
        return self.http.put(path, headers={"X-CSRF-Token": self.csrf}, **kw)

    def task(self, task_id):
        return self.http.get(f"/api/tasks/{task_id}").json()

    def wait(self, task_id, statuses, timeout=600):
        deadline = time.time() + timeout
        while time.time() < deadline:
            t = self.task(task_id)
            if t["status"] in statuses:
                return t
            time.sleep(2)
        raise AssertionError(f"{task_id} never reached {statuses}: {t}")


def new_user(base_url: str, *, token: str | None) -> Browser:
    admin = Browser(base_url)
    admin.login("admin", admin_password())
    name = "web-" + uuid.uuid4().hex[:6]
    password = uuid.uuid4().hex
    r = admin.post("/api/admin/users", json={"username": name, "password": password})
    assert r.status_code == 201, r.text
    user = Browser(base_url)
    user.login(name, password)
    if token:
        r = user.put("/api/me/token", json={"token": token})
        assert r.status_code == 200, r.text
    return user


def claude_token() -> str:
    return open(os.environ["TASKPOD_E2E_CLAUDE_TOKEN_FILE"]).read().strip()


def pods(task_id: str) -> str:
    return kubectl("-n", NS_SANDBOX, "get", "pods", "-l", f"taskpod/task-id={task_id}", "-o", "name").strip()


# 6 and 7
def test_live_log_then_cancel_removes_pod_within_30s(base_url):
    user = new_user(base_url, token=claude_token())
    r = user.post("/api/tasks", json={
        "repo": REPO, "title": "Cancel me",
        "prompt": "Run the shell command `sleep 90` and wait for it, three times in a row. Then add a line to README.md."})
    assert r.status_code == 201, r.text
    task_id = r.json()["id"]

    # 7: the live log shows lines while the task runs
    lines, status_seen = [], None
    with user.http.stream("GET", f"/api/tasks/{task_id}/events", timeout=300) as stream:
        kind = None
        for raw in stream.iter_lines():
            if raw.startswith("event: "):
                kind = raw[7:]
            elif raw.startswith("data: ") and kind == "status":
                status_seen = json.loads(raw[6:])["status"]
            elif raw.startswith("data: ") and kind == "line":
                lines.append(json.loads(raw[6:])["line"])
                if status_seen == "running" and any(line.startswith("tool: ") for line in lines):
                    break
    assert any("cloning" in line for line in lines)
    assert any(line.startswith("tool: ") for line in lines)
    assert user.task(task_id)["status"] == "running"
    assert pods(task_id)

    # 6: cancel ends in `cancelled` and the pod is gone within 30 s
    started = time.time()
    r = user.post(f"/api/tasks/{task_id}/cancel")
    assert r.json()["status"] == "cancelled"
    while pods(task_id) and time.time() - started < 30:
        time.sleep(1)
    assert pods(task_id) == "", f"pod still there after {time.time() - started:.0f}s"
    assert user.task(task_id)["status"] == "cancelled"


def test_task_page_renders(base_url):
    user = new_user(base_url, token=None)
    page = user.http.get("/")
    assert page.status_code == 200 and 'id="no-token"' in page.text
    assert user.http.get("/static/app.js").status_code == 200


def test_api_key_mode_with_an_invalid_key_is_token_rejected():
    set_env(TASKPOD_MODEL_AUTH="api_key")
    try:
        with port_forward() as url:
            user = new_user(url, token="sk-ant-api03-" + "x" * 60)
            r = user.post("/api/tasks", json={"repo": REPO, "title": "API key", "prompt": "Add a line to README.md."})
            assert r.status_code == 201, r.text
            task = user.wait(r.json()["id"], {"done", "failed"}, timeout=300)
    finally:
        unset_env("TASKPOD_MODEL_AUTH")
    assert (task["status"], task["failure_reason"]) == ("failed", "token_rejected"), task
