"""The chart's checks against a live cluster (templates/checks.yaml).

`helm template` alone skips them, because `lookup` finds nothing. Here `--dry-run=server` renders
against a stand-in for the Kubernetes API that knows what the checks look up and the kinds of the chart.
"""

import json
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

CHART = Path(__file__).resolve().parents[2] / "chart" / "taskpod"
pytestmark = pytest.mark.skipif(not shutil.which("helm"), reason="helm is not installed")

NAMESPACED = {
    "v1": [("secrets", "Secret"), ("services", "Service"), ("configmaps", "ConfigMap"),
           ("serviceaccounts", "ServiceAccount"), ("persistentvolumeclaims", "PersistentVolumeClaim")],
    "apps/v1": [("deployments", "Deployment"), ("statefulsets", "StatefulSet")],
    "batch/v1": [("jobs", "Job")],
    "networking.k8s.io/v1": [("networkpolicies", "NetworkPolicy"), ("ingresses", "Ingress")],
    "rbac.authorization.k8s.io/v1": [("roles", "Role"), ("rolebindings", "RoleBinding")],
}
CLUSTER = {
    "v1": [("namespaces", "Namespace")],
    "storage.k8s.io/v1": [("storageclasses", "StorageClass")],
    "networking.k8s.io/v1": [("ingressclasses", "IngressClass")],
    "rbac.authorization.k8s.io/v1": [("clusterroles", "ClusterRole"), ("clusterrolebindings", "ClusterRoleBinding")],
}
STORAGE_CLASS = {"metadata": {"name": "standard",
                              "annotations": {"storageclass.kubernetes.io/is-default-class": "true"}}}


@pytest.fixture
def api(tmp_path):
    """Renders the chart against a cluster with the given Secrets in taskpod-system."""
    secrets: dict[str, dict] = {}

    def answer(path: str):
        if path == "/version":
            return {"major": "1", "minor": "31", "gitVersion": "v1.31.0"}
        if path == "/api":
            return {"kind": "APIVersions", "versions": ["v1"]}
        if path == "/apis":
            groups = sorted(g for g in {*NAMESPACED, *CLUSTER} if "/" in g)
            return {"kind": "APIGroupList", "apiVersion": "v1", "groups": [
                {"name": g.split("/")[0], "versions": [{"groupVersion": g, "version": "v1"}],
                 "preferredVersion": {"groupVersion": g, "version": "v1"}} for g in groups]}
        for gv in {*NAMESPACED, *CLUSTER}:
            root = "/api/v1" if gv == "v1" else f"/apis/{gv}"
            if path == root:
                return {"kind": "APIResourceList", "apiVersion": "v1", "groupVersion": gv, "resources": [
                    {"name": n, "kind": k, "namespaced": scoped, "singularName": "", "verbs": ["get", "list"]}
                    for scoped, table in ((True, NAMESPACED), (False, CLUSTER)) for n, k in table.get(gv, [])]}
        if path == "/api/v1/namespaces/kube-system":
            return {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "kube-system"}}
        if path == "/apis/storage.k8s.io/v1/storageclasses":
            return {"apiVersion": "storage.k8s.io/v1", "kind": "StorageClassList", "items": [STORAGE_CLASS]}
        base = "/api/v1/namespaces/taskpod-system/secrets"
        if path == base:
            return {"apiVersion": "v1", "kind": "SecretList", "metadata": {}, "items": list(secrets.values())}
        return secrets.get(path.removeprefix(base + "/"))

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = answer(self.path.split("?")[0].rstrip("/"))
            code = 200 if body is not None else 404
            data = json.dumps(body or {"kind": "Status", "apiVersion": "v1", "status": "Failure",
                                       "reason": "NotFound", "code": 404}).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.write_text(json.dumps({
        "apiVersion": "v1", "kind": "Config", "current-context": "t",
        "clusters": [{"name": "t", "cluster": {"server": f"http://127.0.0.1:{server.server_port}"}}],
        "contexts": [{"name": "t", "context": {"cluster": "t", "user": "t"}}], "users": [{"name": "t", "user": {}}]}))

    def render(*sets: str, **data: dict):
        secrets.update({name.replace("_", "-"): {"apiVersion": "v1", "kind": "Secret", "data": d,
                                                 "metadata": {"name": name.replace("_", "-"),
                                                              "namespace": "taskpod-system"}}
                        for name, d in data.items()})
        return subprocess.run(
            ["helm", "template", "taskpod", str(CHART), "-n", "taskpod-system", "--dry-run=server",
             "--disable-openapi-validation",  # the stand-in serves no schema
             "--kubeconfig", str(kubeconfig), "--set", "git.allowedRepos[0]=acme/shop",
             *(a for s in sets for a in ("--set", s))], capture_output=True, text=True, timeout=60)

    yield render
    server.shutdown()


APP = ("git.githubApp.appId=1", "git.githubApp.privateKeySecretRef=my-app")


def test_installs_without_a_github_app(api):
    """The default: the App is created on the admin page after the install."""
    result = api(other={"key": "eA=="})
    assert result.returncode == 0, result.stderr
    assert "kind: Deployment" in result.stdout


def test_a_named_app_key_must_exist(api):
    result = api(*APP)
    assert result.returncode != 0 and 'The Secret "my-app" does not exist' in result.stderr


@pytest.mark.parametrize("data", [{"wrong": "eA=="}, None])
def test_the_app_key_secret_needs_its_key(api, data):
    result = api(*APP, my_app=data)
    assert result.returncode != 0 and 'has no key "private-key"' in result.stderr


def test_the_merge_app_key_must_exist_too(api):
    merge = ("git.mergeApp.appId=2", "git.mergeApp.privateKeySecretRef=merge-app")
    result = api(*APP, *merge, my_app={"private-key": "eA=="})
    assert result.returncode != 0 and 'The Secret "merge-app" does not exist' in result.stderr
    assert api(*APP, *merge, my_app={"private-key": "eA=="}, merge_app={"private-key": "eA=="}).returncode == 0


def test_installs_with_an_app_key(api):
    result = api(*APP, my_app={"private-key": "eA=="})
    assert result.returncode == 0, result.stderr
