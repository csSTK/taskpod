"""What the chart renders (`helm template`), and scripts/quickstart.sh with stand-in tools."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "chart" / "taskpod"
needs_helm = pytest.mark.skipif(not shutil.which("helm"), reason="helm is not installed")


def render(*sets: str, chart: Path = CHART) -> str:
    result = subprocess.run(["helm", "template", "taskpod", str(chart), "-n", "taskpod-system",
                             "--set", "git.allowedRepos[0]=acme/shop", *(a for s in sets for a in ("--set", s))],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return result.stdout


def document(rendered: str, kind: str, name: str) -> str:
    return next(d for d in rendered.split("\n---\n")
                if re.search(rf"^kind: {kind}$", d, re.M) and re.search(rf"^  name: {name}$", d, re.M))


@needs_helm
def test_a_new_version_does_not_restart_the_proxy_or_postgres(tmp_path):
    newer = tmp_path / "taskpod"
    shutil.copytree(CHART, newer)
    chart = (newer / "Chart.yaml").read_text()
    (newer / "Chart.yaml").write_text(re.sub(r"^((?:appV|v)ersion:).*$", r'\1 "99.0.0"', chart, flags=re.M))
    before, after = render(), render(chart=newer)
    for kind, name in (("Deployment", "taskpod-egress-proxy"), ("StatefulSet", "taskpod-postgres")):
        old, new = (document(r, kind, name) for r in (before, after))
        assert old != new  # the object's own labels carry the version
        assert old.split("  template:\n")[1] == new.split("  template:\n")[1]


@needs_helm
def test_network_policies_and_api_host_reach_the_orchestrator():
    assert '{name: TASKPOD_NETWORK_POLICIES, value: "true"}' in render()
    assert "TASKPOD_GIT_API_HOST" not in render()
    out = render("egress.networkPolicies=false", "git.host=ghe.example.com", "git.apiHost=api.example.com")
    assert '{name: TASKPOD_NETWORK_POLICIES, value: "false"}' in out
    assert '{name: TASKPOD_GIT_API_HOST, value: "api.example.com"}' in out


@needs_helm
def test_the_merge_app_and_required_rulesets_are_optional():
    plain = render()
    assert "TASKPOD_MERGE_APP" not in plain and '{name: TASKPOD_REQUIRE_RULESETS, value: "false"}' in plain
    assert "TASKPOD_MERGE_APP" not in render("git.mergeApp=null")  # values kept from an older chart
    out = render("git.mergeApp.appId=234567", "git.mergeApp.privateKeySecretRef=taskpod-merge-app",
                 "git.requireRulesets=true")
    assert '{name: TASKPOD_MERGE_APP_ID, value: "234567"}' in out
    assert "valueFrom: {secretKeyRef: {name: taskpod-merge-app, key: private-key}}" in out
    assert '{name: TASKPOD_REQUIRE_RULESETS, value: "true"}' in out
    for wrong in (["git.mergeApp.appId=2"], ["git.mergeApp.privateKeySecretRef=x"],
                  ["git.githubApp.appId=2", "git.githubApp.privateKeySecretRef=x", "git.mergeApp.appId=2",
                   "git.mergeApp.privateKeySecretRef=y"]):
        with pytest.raises(AssertionError, match="git.mergeApp"):
            render(*wrong)


@needs_helm
def test_the_labels_and_values_the_e2e_tests_use():
    orchestrator = document(render(), "Deployment", "taskpod")
    assert "app.kubernetes.io/component: orchestrator" in orchestrator.split("  template:\n")[1]
    out = render("auth.mode=oidc", "auth.oidc.issuer=http://dex/dex", "auth.oidc.clientId=taskpod",
                 "auth.oidc.clientSecretRef=taskpod-oidc", "ingress.host=127.0.0.1:18765")
    public_url = '{name: TASKPOD_PUBLIC_URL, value: "http://127.0.0.1:18765"}'
    assert public_url in out and "kind: Ingress" not in out
    assert 'redirectURIs: ["http://127.0.0.1:18765/auth/callback"]' in (ROOT / "tests/e2e/dex.yaml").read_text()


@pytest.mark.parametrize("has_calico, flag, ok, says", [
    (False, True, False, "cannot add it"), (True, True, True, "no TLS."), (True, False, True, "no TLS."),
    (False, False, True, "does not enforce")])
def test_quickstart_on_an_existing_cluster(tmp_path, has_calico, flag, ok, says):
    tools = {"docker": "", "kind": "echo taskpod", "helm": "",
             "kubectl": f'case "$*" in *calico-node*) exit {0 if has_calico else 1} ;; esac'}
    for name, body in tools.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    result = subprocess.run([str(ROOT / "scripts" / "quickstart.sh"), "--repos", "acme/*", *(["--calico"] if flag else [])],
                            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
                            capture_output=True, text=True, timeout=60)
    assert (result.returncode == 0) == ok, result.stderr
    assert says in result.stdout + result.stderr
    if has_calico:
        assert "does not enforce" not in result.stdout


@needs_helm
def test_the_time_to_start_and_the_right_to_move_a_deadline():
    assert '{name: TASKPOD_START_TIMEOUT_SECONDS, value: "1800"}' in render()
    out = render("sandbox.startTimeoutSeconds=7200")
    assert '{name: TASKPOD_START_TIMEOUT_SECONDS, value: "7200"}' in out
    jobs = next(r for r in document(out, "Role", "taskpod-orchestrator").split("- apiGroups:") if '["jobs"]' in r)
    assert '"patch"' in jobs
