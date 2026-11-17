"""M4 acceptance tests (BUILD_SPEC section 18) on kind. Test 4 (identical usage notice) runs
without a cluster in orchestrator/tests/test_m4.py."""

import json
import os
import subprocess
import time
import uuid

import pytest

from test_m1 import NS_SANDBOX, kubectl, psql
from test_m2 import Browser, claude_token, new_user, port_forward

pytestmark = pytest.mark.skipif(os.environ.get("TASKPOD_E2E") != "1", reason="set TASKPOD_E2E=1 and run kind-up.sh")


# 1
def test_1_repo_outside_allowed_repos_is_rejected():
    with port_forward() as url:
        user = new_user(url, token=claude_token())
        r = user.post("/api/tasks", json={"repo": "someone-else/private", "title": "x", "prompt": "y"})
    assert r.status_code == 403 and r.json()["code"] == "repo_not_allowed"


# 2
def test_2_left_behind_task_secret_is_removed():
    name = "taskpod-task-dead" + uuid.uuid4().hex[:4] + "-1"
    secret = {"apiVersion": "v1", "kind": "Secret", "metadata": {
        "name": name, "namespace": NS_SANDBOX,
        "labels": {"taskpod/task-id": str(uuid.uuid4()), "app.kubernetes.io/managed-by": "taskpod"}},
        "stringData": {"claude-token": "simulated"}}
    subprocess.run(["kubectl", "apply", "-f", "-"], input=json.dumps(secret), text=True, check=True,
                   capture_output=True)
    deadline = time.time() + 60
    while kubectl("-n", NS_SANDBOX, "get", "secret", name, "--ignore-not-found", "-o", "name").strip():
        assert time.time() < deadline, "the leftover Secret was not removed within 60 s"
        time.sleep(2)


# 3
def test_3_token_expiring_within_30_days_shows_the_warning():
    with port_forward() as url:
        user = new_user(url, token=claude_token())
        me = user.http.get("/api/me").json()
        assert me["token_expiring"] is False
        psql(f"UPDATE users SET token_expires_at = now() + interval '20 days' WHERE id = '{me['id']}'")
        assert user.http.get("/api/me").json()["token_expiring"] is True
        assert 'id="expiry-banner"' in user.http.get("/").text


# 5
def test_5_metrics():
    with port_forward() as url:
        text = Browser(url).http.get("/metrics").text
    for metric in ("taskpod_tasks{status=", "taskpod_queue_length", "taskpod_task_failures",
                   "# TYPE taskpod_task_duration_seconds histogram"):
        assert metric in text, metric


PRIVILEGED = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "pss-check", "namespace": NS_SANDBOX},
              "spec": {"containers": [{"name": "c", "image": "taskpod-runner:dev",
                                       "securityContext": {"privileged": True}}]}}


# 6
def test_6_sandbox_pods_meet_the_restricted_pod_security_standard():
    labels = json.loads(kubectl("get", "namespace", NS_SANDBOX, "-o", "jsonpath={.metadata.labels}"))
    assert labels["pod-security.kubernetes.io/enforce"] == "restricted"
    # Enforcement is on: a privileged pod is refused ...
    r = subprocess.run(["kubectl", "apply", "--dry-run=server", "-f", "-"], input=json.dumps(PRIVILEGED),
                       text=True, capture_output=True)
    assert r.returncode != 0 and "violates PodSecurity" in r.stderr, r.stderr
    # ... while task pods run there (the earlier suites ran tasks in this namespace).
    count = psql("SELECT count(*) FROM tasks WHERE isolation IS NOT NULL").strip()
    assert int(count) > 0
