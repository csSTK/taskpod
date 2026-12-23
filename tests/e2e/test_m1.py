"""M1 acceptance tests (BUILD_SPEC section 18) against a kind cluster set up by kind-up.sh.

Needs: kubectl pointing at the cluster, TASKPOD_E2E_REPO, and TASKPOD_E2E_GITHUB_TOKEN with read
access to the test repo (to inspect PRs and branches). Tests run real Claude sessions on the
seeded user's plan; each takes one to a few minutes.

    TASKPOD_E2E=1 pytest tests/e2e -v
"""

import json
import os
import subprocess
import time

import httpx
import pytest

pytestmark = pytest.mark.skipif(os.environ.get("TASKPOD_E2E") != "1", reason="set TASKPOD_E2E=1 and run kind-up.sh")

NS_SYSTEM = "taskpod-system"
NS_SANDBOX = "taskpod-sandbox"
REPO = os.environ.get("TASKPOD_E2E_REPO", "")
TERMINAL = {"done", "failed", "cancelled", "needs_input"}


def kubectl(*args, input=None, check=True) -> str:
    return subprocess.run(["kubectl", *args], input=input, capture_output=True, text=True, check=check).stdout


def taskpod(*args) -> str:
    return kubectl("-n", NS_SYSTEM, "exec", "deploy/taskpod", "--", "taskpod", *args)


E2E_USER = os.environ.get("TASKPOD_E2E_USER", "e2e")


def submit(title: str, prompt: str, *extra, wait=True) -> dict:
    if "--user" not in extra:
        extra = (*extra, "--user", E2E_USER)
    args = ["submit", "--repo", REPO, "--title", title, "--prompt", prompt, *extra]
    if wait:
        args += ["--wait", "--timeout", "1800"]
    return json.loads(taskpod(*args).strip().splitlines()[-1])


def show(task_id: str) -> dict:
    # Retries: right after a pod restart, `kubectl exec deploy/taskpod` can land on the old,
    # terminating pod and be killed (exit 137).
    for attempt in range(10):
        try:
            return json.loads(taskpod("show", task_id))
        except subprocess.CalledProcessError:
            if attempt == 9:
                raise
            time.sleep(3)


def wait_for(task_id: str, statuses: set[str], timeout=1800) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        task = show(task_id)
        if task["status"] in statuses:
            return task
        time.sleep(3)
    raise AssertionError(f"task {task_id} did not reach {statuses}")


def psql(sql: str) -> str:
    return kubectl("-n", NS_SYSTEM, "exec", "statefulset/taskpod-postgres", "--",
                   "psql", "-U", "taskpod", "-At", "-c", sql)


def leftovers(task_id: str) -> str:
    return kubectl("-n", NS_SANDBOX, "get", "jobs,pods,secrets", "-l", f"taskpod/task-id={task_id}",
                   "-o", "name")


def wait_no_leftovers(task_id: str, timeout=60) -> None:
    deadline = time.time() + timeout
    while leftovers(task_id).strip() and time.time() < deadline:
        time.sleep(2)
    assert leftovers(task_id).strip() == ""


def github() -> httpx.Client:
    return httpx.Client(base_url="https://api.github.com", headers={
        "Authorization": f"Bearer {os.environ['TASKPOD_E2E_GITHUB_TOKEN']}",
        "Accept": "application/vnd.github+json"})


def set_env(**env) -> None:
    kubectl("-n", NS_SYSTEM, "set", "env", "deployment/taskpod", *[f"{k}={v}" for k, v in env.items()])
    kubectl("-n", NS_SYSTEM, "rollout", "status", "deployment/taskpod", "--timeout=180s")


def unset_env(*names) -> None:
    kubectl("-n", NS_SYSTEM, "set", "env", "deployment/taskpod", *[f"{n}-" for n in names])
    kubectl("-n", NS_SYSTEM, "rollout", "status", "deployment/taskpod", "--timeout=180s")


# 1 and 2
def test_task_ends_with_pull_request_and_no_leftovers():
    task = submit("Add a line to README", "Append a new line 'Hello from Taskpod' to README.md.")
    assert task["status"] == "done", task
    number = task["pr_url"].rsplit("/", 1)[1]
    with github() as gh:
        files = gh.get(f"/repos/{REPO}/pulls/{number}/files").json()
    assert any(f["filename"] == "README.md" for f in files)
    wait_no_leftovers(task["task_id"])


# 3
def test_no_changes():
    task = submit("Nothing to do", "Do not change any files. Reply with the single word OK.")
    assert (task["status"], task["failure_reason"]) == ("failed", "no_changes")
    wait_no_leftovers(task["task_id"])


# 4
def test_timeout():
    set_env(TASKPOD_TASK_TIMEOUT_SECONDS="30")
    try:
        task = submit("Slow task", "Run the shell command `sleep 90` and wait for it, then run `sleep 90` "
                      "again and wait for it, then add a line to README.md.")
    finally:
        unset_env("TASKPOD_TASK_TIMEOUT_SECONDS")
    assert (task["status"], task["failure_reason"]) == ("failed", "timeout")
    wait_no_leftovers(task["task_id"])


# 5
def test_invalid_token_is_rejected():
    kubectl("-n", NS_SYSTEM, "exec", "-i", "deploy/taskpod", "--", "taskpod", "seed-user",
            "--subject", "bad-token", input="sk-ant-oat01-invalid-e2e-token\n")
    task = submit("Bad token", "Add a line to README.md.", "--user", "bad-token")
    assert (task["status"], task["failure_reason"]) == ("failed", "token_rejected")


# 6
def test_tokens_never_in_events_or_logs():
    token_file = os.environ["TASKPOD_E2E_CLAUDE_TOKEN_FILE"]
    claude_token = open(token_file).read().strip()
    events = psql("SELECT line FROM task_events")
    logs = kubectl("-n", NS_SYSTEM, "logs", "deploy/taskpod", "--all-containers")
    for text in (events, logs):
        assert claude_token not in text
        assert "ghs_" not in text
        assert "sk-ant-oat01-invalid-e2e-token" not in text


ORCHESTRATOR = "app.kubernetes.io/component=orchestrator"


def orchestrator_pods() -> set[str]:
    return set(kubectl("-n", NS_SYSTEM, "get", "pods", "-l", ORCHESTRATOR,
                       "-o", "jsonpath={.items[*].metadata.uid}").split())


# 7
def test_restart_while_running():
    task_id = submit("Restart test", "Append the line 'restart test' to README.md.", wait=False)["task_id"]
    wait_for(task_id, {"running"}, timeout=300)
    before = orchestrator_pods()
    assert before
    kubectl("-n", NS_SYSTEM, "delete", "pod", "-l", ORCHESTRATOR, "--wait=false")
    task = wait_for(task_id, TERMINAL)
    after = orchestrator_pods()
    assert after and not after & before, "the orchestrator pod was not replaced"
    assert task["status"] == "done", task
    wait_no_leftovers(task_id)


# 8
def test_git_token_refresh_and_push_after_revocation():
    set_env(TASKPOD_GIT_TOKEN_REFRESH_SECONDS="60")
    try:
        task_id = submit("Refresh test",
                         "Run the shell command `sleep 90` and wait for it to finish, then do the same twice "
                         "more (three times in total, one after another). Then append the line 'refresh test' "
                         "to README.md.",
                         wait=False)["task_id"]
        wait_for(task_id, {"running"}, timeout=300)
        pod = kubectl("-n", NS_SANDBOX, "get", "pods", "-l", f"taskpod/task-id={task_id}",
                      "-o", "jsonpath={.items[0].metadata.name}")
        first = kubectl("-n", NS_SANDBOX, "exec", pod, "--", "cat", "/secrets/git/token").strip()
        deadline = time.time() + 180
        while time.time() < deadline:
            current = kubectl("-n", NS_SANDBOX, "exec", pod, "--", "cat", "/secrets/git/token").strip()
            if current != first:
                break
            time.sleep(10)
        assert current != first, "the mounted Git token was not refreshed"
        # Revoke the first token; the push at the end must use the refreshed one.
        resp = httpx.delete("https://api.github.com/installation/token",
                            headers={"Authorization": f"Bearer {first}"})
        assert resp.status_code == 204
        task = wait_for(task_id, TERMINAL)
    finally:
        unset_env("TASKPOD_GIT_TOKEN_REFRESH_SECONDS")
    assert task["status"] == "done", task


# 9
def test_same_ticket_twice_gets_two_branches():
    prompt = "Do not change any files. Reply OK."
    a = submit("Twice", prompt, "--ticket-key", "E2E-1", wait=False)["task_id"]
    b = submit("Twice", prompt, "--ticket-key", "E2E-1", wait=False)["task_id"]
    branch_a, branch_b = show(a)["work_branch"], show(b)["work_branch"]
    assert branch_a != branch_b
    assert branch_a.startswith("claude/E2E-1-") and branch_b.startswith("claude/E2E-1-")
    wait_for(a, TERMINAL)
    wait_for(b, TERMINAL)
