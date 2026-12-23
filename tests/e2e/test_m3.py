"""M3 acceptance tests (BUILD_SPEC section 18): Helm chart and cluster portability, on kind.

Needs a cluster installed with kind-up.sh (the Helm chart). Runs in file order; test 7 uninstalls
the release and reinstalls it at the end, so the cluster stays usable.
"""

import base64
import json
import os
import re
import socket
import subprocess
import time
import uuid
from pathlib import Path

import httpx
import pytest

from test_m1 import NS_SANDBOX, NS_SYSTEM, REPO, github, kubectl
from test_m2 import Browser, claude_token, new_user, port_forward

pytestmark = pytest.mark.skipif(os.environ.get("TASKPOD_E2E") != "1", reason="set TASKPOD_E2E=1 and run kind-up.sh")

ROOT = Path(__file__).resolve().parents[2]
CHART = str(ROOT / "chart" / "taskpod")
CLUSTER = os.environ.get("TASKPOD_E2E_CLUSTER", "taskpod-e2e")
PLAIN_BANNER = "Sandboxes on this cluster share the node kernel."


def helm(*args, check=True) -> subprocess.CompletedProcess:
    return subprocess.run(["helm", *args], capture_output=True, text=True, check=check)


def upgrade(*sets: str) -> None:
    args = ["upgrade", "taskpod", CHART, "-n", NS_SYSTEM, "--reuse-values", "--wait", "--timeout", "5m"]
    for s in sets:
        args += ["--set", s]
    helm(*args)
    kubectl("-n", NS_SYSTEM, "rollout", "status", "deployment/taskpod", "--timeout=180s")


def secret_value(name: str, key: str) -> str:
    raw = kubectl("-n", NS_SYSTEM, "get", "secret", name, "-o", f"jsonpath={{.data.{key}}}")
    return base64.b64decode(raw).decode()


def submit(user: Browser, title: str, prompt: str) -> str:
    r = user.post("/api/tasks", json={"repo": REPO, "title": title, "prompt": prompt})
    assert r.status_code == 201, r.text
    return r.json()["id"]


# 1
def test_1_fresh_install_runs_a_task_through_the_ui():
    status = json.loads(helm("status", "taskpod", "-n", NS_SYSTEM, "-o", "json").stdout)
    assert status["info"]["status"] == "deployed"
    with port_forward() as url:
        user = new_user(url, token=claude_token())
        task_id = submit(user, "Add a line to README", "Append a new line 'Hello from the Helm install' to README.md.")
        task = user.wait(task_id, {"done", "failed"}, timeout=900)
    assert task["status"] == "done", task
    with github() as gh:
        files = gh.get(f"/repos/{REPO}/pulls/{task['pr_url'].rsplit('/', 1)[1]}/files").json()
    assert any(f["filename"] == "README.md" for f in files)


# 2
def test_2_missing_github_app_secret_stops_the_install_readably():
    ns = "taskpod-preflight-" + uuid.uuid4().hex[:6]
    kubectl("create", "namespace", ns)
    try:
        r = helm("install", "taskpod", CHART, "-n", ns, "--set", f"sandbox.namespace={ns}-sandbox",
                 "--set", "image.orchestrator.repository=taskpod-orchestrator",
                 "--set", "image.runner.repository=taskpod-runner",
                 "--set", "git.githubApp.appId=1", "--set", "git.githubApp.privateKeySecretRef=does-not-exist",
                 "--set", f"git.allowedRepos={{{REPO}}}", check=False)
        assert r.returncode != 0
        assert "Preflight check failed: GitHub App key" in r.stderr, r.stderr
        assert 'The Secret "does-not-exist" does not exist' in r.stderr
        assert "kubectl -n " + ns + " create secret generic does-not-exist" in r.stderr
        assert kubectl("get", "namespace", f"{ns}-sandbox", check=False) == ""  # nothing was created
    finally:
        kubectl("delete", "namespace", ns, "--wait=false")


# 3
def test_3_isolation_plain_then_gvisor():
    with port_forward() as url:
        user = new_user(url, token=claude_token())
        first = submit(user, "Plain isolation", "Do not change any files. Reply with the single word OK.")
        task = user.wait(first, {"done", "failed"}, timeout=600)
        assert task["isolation"] == "plain"
        page = user.http.get(f"/tasks/{first}").text
        assert PLAIN_BANNER in page and 'id="isolation-banner"' in user.http.get("/").text

    subprocess.run([str(ROOT / "tests" / "e2e" / "kind-gvisor.sh"), CLUSTER], check=True, capture_output=True)
    kubectl("-n", NS_SYSTEM, "rollout", "restart", "deployment/taskpod")  # isolation is read at startup
    kubectl("-n", NS_SYSTEM, "rollout", "status", "deployment/taskpod", "--timeout=180s")
    try:
        with port_forward() as url:
            user = new_user(url, token=claude_token())
            second = submit(user, "gVisor isolation", "Do not change any files. Reply with the single word OK.")
            task = user.wait(second, {"done", "failed"}, timeout=600)
            assert task["isolation"] == "gvisor", task
            # The runner works under gVisor: Claude ran and reported no changes.
            assert task["failure_reason"] == "no_changes", task
            assert 'id="isolation-banner"' not in user.http.get("/").text
    finally:
        kubectl("delete", "runtimeclass", "gvisor", "--ignore-not-found")
        kubectl("-n", NS_SYSTEM, "rollout", "restart", "deployment/taskpod")
        kubectl("-n", NS_SYSTEM, "rollout", "status", "deployment/taskpod", "--timeout=180s")


EGRESS_PROBE = r"""
t() { if curl -s -o /dev/null -m 10 "$@"; then echo ok; else echo blocked; fi; }
echo "direct_github $(t --noproxy '*' --resolve "github.com:443:$GITHUB_IP" https://github.com/)"
echo "proxy_github $(t -x "$PROXY" https://github.com/)"
echo "proxy_anthropic $(t -x "$PROXY" https://api.anthropic.com/)"
echo "proxy_other $(t -x "$PROXY" https://example.com/)"
echo "proxy_plain_http $(t -f -x "$PROXY" http://github.com/)"  # -f: the proxy denies with HTTP 403
"""


# 4
def test_4_sandbox_egress_only_through_the_allowlist():
    # Like task pods, the probe has no DNS: the proxy's address comes as a hostAliases entry, and the
    # direct connection goes to an address, so only a blocked connection counts as blocked.
    proxy_host = f"taskpod-egress-proxy.{NS_SYSTEM}.svc.cluster.local"
    proxy_ip = kubectl("-n", NS_SYSTEM, "get", "service", "taskpod-egress-proxy", "-o", "jsonpath={.spec.clusterIP}")
    env = {"PROXY": f"http://{proxy_host}:3128", "GITHUB_IP": socket.gethostbyname("github.com")}
    name = "egress-probe-" + uuid.uuid4().hex[:6]
    job = {
        "apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": name, "namespace": NS_SANDBOX},
        "spec": {"backoffLimit": 0, "ttlSecondsAfterFinished": 60, "template": {"spec": {
            "restartPolicy": "Never", "automountServiceAccountToken": False,
            "hostAliases": [{"ip": proxy_ip, "hostnames": [proxy_host]}],
            "securityContext": {"runAsNonRoot": True, "runAsUser": 10001, "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [{"name": "probe", "image": "taskpod-runner:dev", "imagePullPolicy": "IfNotPresent",
                            "command": ["bash", "-c", EGRESS_PROBE],
                            "env": [{"name": k, "value": v} for k, v in env.items()],
                            "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}}}],
        }}}}
    subprocess.run(["kubectl", "apply", "-f", "-"], input=json.dumps(job), text=True, check=True, capture_output=True)
    kubectl("-n", NS_SANDBOX, "wait", "--for=condition=complete", f"job/{name}", "--timeout=180s")
    out = dict(line.split() for line in kubectl("-n", NS_SANDBOX, "logs", f"job/{name}").splitlines() if line.strip())
    # The proxy allows exactly the allowlist, HTTPS only.
    assert {k: v for k, v in out.items() if k != "direct_github"} == {
        "proxy_github": "ok", "proxy_anthropic": "ok", "proxy_other": "blocked", "proxy_plain_http": "blocked"}, out

    with port_forward() as url:
        admin = Browser(url)
        admin.login("admin", secret_value("taskpod-generated", "admin-password"))
        report = admin.post("/api/admin/preflight").json()
        page = admin.http.get("/").text
    checks = {c["name"]: c["status"] for c in report["checks"]}
    assert checks["egress_proxy"] == "pass" and checks["sandbox_access"] == "pass", report
    assert checks["dns_git_host"] == "pass", report
    if os.environ.get("TASKPOD_E2E_CNI") == "calico":
        # BUILD_SPEC 18, M3 test 4 (on a cluster that enforces NetworkPolicy)
        assert out["direct_github"] == "blocked", out
        assert checks["networkpolicy_enforced"] == "pass", report
        assert "does not enforce NetworkPolicy" not in page
    else:
        # kindnet does not enforce egress policies: preflight must say so, and the task page
        # must show the warning (BUILD_SPEC 13).
        assert out["direct_github"] == "ok", out
        assert checks["networkpolicy_enforced"] == "warn", report
        assert "does not enforce NetworkPolicy" in page


# 5
def test_5_upgrade_keeps_the_master_key_and_saved_tokens_work():
    with port_forward() as url:
        user = new_user(url, token=claude_token())  # token saved before the upgrade
    key_before = secret_value("taskpod-generated", "master-key")
    upgrade("sandbox.maxTurns=81")
    assert secret_value("taskpod-generated", "master-key") == key_before
    env = json.loads(kubectl("-n", NS_SYSTEM, "get", "deployment/taskpod", "-o",
                             "jsonpath={.spec.template.spec.containers[0].env}"))
    assert {"name": "TASKPOD_MAX_TURNS", "value": "81"} in env

    with port_forward() as url:
        # Same browser session as before the upgrade: the session secret was kept too.
        user.http = httpx.Client(base_url=url, cookies=user.http.cookies, timeout=30)
        assert user.http.get("/api/me").json()["has_token"] is True
        task_id = submit(user, "After upgrade", "Do not change any files. Reply with the single word OK.")
        task = user.wait(task_id, {"done", "failed"}, timeout=600)
    # The token saved before the upgrade still decrypts: the task reached Claude.
    assert task["failure_reason"] == "no_changes", task


DEX_HOST = "dex.dex.svc.cluster.local:5556"
CALLBACK_PORT = 18765


# 6
def test_6_oidc_login_with_dex():
    subprocess.run(["kubectl", "apply", "-f", str(ROOT / "tests" / "e2e" / "dex.yaml")], check=True,
                   capture_output=True)
    kubectl("-n", "dex", "rollout", "status", "deployment/dex", "--timeout=180s")
    subprocess.run("kubectl -n %s create secret generic taskpod-oidc --from-literal=client-secret="
                   "taskpod-e2e-client-secret --dry-run=client -o yaml | kubectl apply -f -" % NS_SYSTEM,
                   shell=True, check=True, capture_output=True)
    upgrade("auth.mode=oidc", f"auth.oidc.issuer=http://{DEX_HOST}/dex", "auth.oidc.clientId=taskpod",
            "auth.oidc.clientSecretRef=taskpod-oidc", "auth.allowedEmailDomains={example.com}",
            # Without an ingress this only sets the public URL, which the redirect URI is built from.
            f"ingress.host=127.0.0.1:{CALLBACK_PORT}")
    dex_port = 18000 + uuid.uuid4().int % 1000
    dex_forward = subprocess.Popen(["kubectl", "-n", "dex", "port-forward", "svc/dex", f"{dex_port}:5556"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    app_forward = subprocess.Popen(["kubectl", "-n", NS_SYSTEM, "port-forward", "svc/taskpod",
                                    f"{CALLBACK_PORT}:8080"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(3)

        def to_forward(request: httpx.Request):
            # The browser reaches Dex through the port-forward; Dex still sees its own host name.
            if request.url.netloc.decode() == DEX_HOST:
                request.url = request.url.copy_with(host="127.0.0.1", port=dex_port)

        browser = httpx.Client(base_url=f"http://127.0.0.1:{CALLBACK_PORT}", follow_redirects=True,
                               event_hooks={"request": [to_forward]}, timeout=30)
        assert "Log in with your company account" in browser.get("/login").text
        login_page = browser.get("/auth/login")
        action = re.search(r'<form[^>]*method="post"[^>]*action="([^"]+)"', login_page.text) or \
            re.search(r'action="([^"]+)"[^>]*method="post"', login_page.text)
        assert action, login_page.text[:500]
        post_url = httpx.URL(str(login_page.url)).join(action.group(1).replace("&amp;", "&"))
        done = browser.post(post_url, data={"login": "alice@example.com", "password": "password"})
        assert done.url.path == "/notice", done.url  # logged in; first page is the usage notice
        me = browser.get("/api/me").json()
        assert me["email"] == "alice@example.com" and me["subject"] != "alice@example.com"
    finally:
        dex_forward.terminate()
        app_forward.terminate()
        upgrade("auth.mode=local", "auth.allowedEmailDomains=null", "ingress.host=")
        kubectl("delete", "namespace", "dex", "--wait=false")


# 7
def test_7_uninstall_leaves_only_the_postgres_volume_claim():
    helm("uninstall", "taskpod", "-n", NS_SYSTEM, "--wait", "--timeout", "5m")
    try:
        leftover = kubectl("-n", NS_SYSTEM, "get",
                           "deploy,sts,svc,cm,secret,netpol,role,rolebinding,sa,job",
                           "-l", "app.kubernetes.io/name=taskpod", "-o", "name")
        # taskpod-generated is kept on purpose (helm.sh/resource-policy: keep): it holds the master key.
        leftover = "\n".join(l for l in leftover.splitlines() if l != "secret/taskpod-generated")
        assert leftover.strip() == "", leftover
        managed = kubectl("-n", NS_SYSTEM, "get", "secret,cm", "-l", "app.kubernetes.io/managed-by=taskpod",
                          "-o", "name")
        assert managed.strip() == "", managed  # users' token Secrets and the preflight report
        assert "taskpod" not in kubectl("get", "clusterrole,clusterrolebinding", "-o", "name").replace(
            "taskpod-preflight", "")
        deadline = time.time() + 120
        while kubectl("get", "namespace", NS_SANDBOX, "--ignore-not-found", "-o", "name").strip() and \
                time.time() < deadline:
            time.sleep(3)
        assert kubectl("get", "namespace", NS_SANDBOX, "--ignore-not-found", "-o", "name").strip() == ""
        pvcs = kubectl("-n", NS_SYSTEM, "get", "pvc", "-l", "app.kubernetes.io/component=postgres", "-o", "name")
        assert pvcs.strip() == "persistentvolumeclaim/data-taskpod-postgres-0"
    finally:
        # Reinstall, so the cluster is usable again. The kept volume holds the old data.
        env = {**os.environ, "TASKPOD_E2E_SKIP_BUILD": "1"}
        subprocess.run([str(ROOT / "tests" / "e2e" / "kind-up.sh")], env=env, check=True, capture_output=True)
