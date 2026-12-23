"""Task pod hardening in the Job manifest: no DNS for sandboxes (the proxy as a hostAliases
entry), disk requests and limits, and the Claude credential as a mounted file."""

import json
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from conftest import MASTER_KEY, make_settings
from taskpod.config import ConfigError, Settings, parse_quantity
from taskpod.db.models import Task
from taskpod.k8s import jobs

CHART = Path(__file__).resolve().parents[2] / "chart" / "taskpod"
PROXY = "http://taskpod-egress-proxy.taskpod-system.svc.cluster.local:3128"
REAL_RESOLVE_HOST = jobs.resolve_host  # the autouse fixture below replaces it
REQUIRED_ENV = {
    "TASKPOD_DATABASE_URL": "postgresql+asyncpg://x/y",
    "TASKPOD_MASTER_KEY": MASTER_KEY,
    "TASKPOD_GITHUB_APP_ID": "1",
    "TASKPOD_GITHUB_APP_PRIVATE_KEY": "pem",
    "TASKPOD_ALLOWED_REPOS": "acme/*",
    "TASKPOD_RUNNER_IMAGE": "runner:1",
}


def _task(**kw) -> Task:
    base = dict(id=uuid.UUID("12345678-0000-0000-0000-000000000000"), user_id=uuid.uuid4(),
                title="Fix it", prompt="p", repo="acme/shop", base_branch="main",
                work_branch="claude/task-12345678", pipeline="plain", attempt=2)
    base.update(kw)
    return Task(**base)


def _pod(settings) -> dict:
    return jobs.job_manifest(_task(), settings, runtime_class=None)["spec"]["template"]["spec"]


@pytest.fixture(autouse=True)
def _resolver(monkeypatch):
    """No real DNS in these tests: every name resolves to one address unless a test says otherwise."""
    jobs._proxy_address_cache.clear()
    calls: list[str] = []

    def resolve(host):
        calls.append(host)
        return "10.43.12.34"

    monkeypatch.setattr(jobs, "resolve_host", resolve)
    yield calls
    jobs._proxy_address_cache.clear()


# DNS exfiltration: the proxy is reached without DNS

def test_proxy_host_name_reaches_the_pod_as_a_host_alias(_resolver):
    pod = _pod(make_settings(egress_proxy_url=PROXY))
    assert pod["hostAliases"] == [{"ip": "10.43.12.34",
                                   "hostnames": ["taskpod-egress-proxy.taskpod-system.svc.cluster.local"]}]
    env = {e["name"]: e for e in pod["containers"][0]["env"]}
    assert env["HTTPS_PROXY"]["valueFrom"]["secretKeyRef"]["key"] == "proxy-url"  # the URL keeps its name
    _pod(make_settings(egress_proxy_url=PROXY))
    assert _resolver == ["taskpod-egress-proxy.taskpod-system.svc.cluster.local"]  # cached


def test_no_host_alias_without_proxy_or_for_an_ip_literal(_resolver):
    assert "hostAliases" not in _pod(make_settings())
    assert "hostAliases" not in _pod(make_settings(egress_proxy_url="http://10.43.0.7:3128"))
    assert "hostAliases" not in _pod(make_settings(egress_proxy_url="http://[fd00::7]:3128"))
    assert _resolver == []


def test_unresolvable_proxy_falls_back_to_cluster_dns_and_is_retried(monkeypatch, caplog):
    answers = [None, "10.43.0.9"]
    monkeypatch.setattr(jobs, "resolve_host", lambda host: answers.pop(0))
    assert "hostAliases" not in _pod(make_settings(egress_proxy_url=PROXY))
    assert "does not resolve" in caplog.text
    # A failed lookup is cached only briefly; then the next Job tries again.
    assert "hostAliases" not in _pod(make_settings(egress_proxy_url=PROXY))
    monkeypatch.setattr(jobs, "PROXY_ADDRESS_FAILED_TTL_SECONDS", -1)
    assert _pod(make_settings(egress_proxy_url=PROXY))["hostAliases"][0]["ip"] == "10.43.0.9"


def test_a_hanging_lookup_is_given_up(monkeypatch):
    monkeypatch.setattr(jobs, "PROXY_RESOLVE_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(jobs, "resolve_host", lambda host: time.sleep(1) or "10.43.0.9")
    started = time.monotonic()
    assert "hostAliases" not in _pod(make_settings(egress_proxy_url=PROXY))
    assert time.monotonic() - started < 0.9


def test_resolve_host_returns_an_address_or_none():
    assert REAL_RESOLVE_HOST("localhost") in ("127.0.0.1", "::1")
    assert REAL_RESOLVE_HOST("name.invalid") is None


@pytest.mark.skipif(not shutil.which("helm"), reason="helm not installed")
def test_sandbox_network_policy_allows_only_the_proxy():
    out = subprocess.run(["helm", "template", "t", str(CHART), "--namespace", "taskpod-system",
                          "--set", "git.githubApp.appId=1", "--set", "git.githubApp.privateKeySecretRef=app",
                          "--set", "git.allowedRepos[0]=owner/repo",
                          "--show-only", "templates/networkpolicies.yaml"],
                         capture_output=True, text=True, check=True).stdout
    yaml = pytest.importorskip("yaml")
    policies = {d["metadata"]["name"]: d for d in yaml.safe_load_all(out)
                if d and d.get("kind") == "NetworkPolicy"}
    allow = [p for p in policies.values()
             if p["metadata"].get("namespace") == "taskpod-sandbox" and "Egress" in p["spec"]["policyTypes"]
             and p["spec"].get("egress")]
    assert len(allow) == 1
    rules = allow[0]["spec"]["egress"]
    assert len(rules) == 1
    assert rules[0]["ports"] == [{"protocol": "TCP", "port": 3128}]
    assert rules[0]["to"][0]["podSelector"]["matchLabels"]["app.kubernetes.io/component"] == "egress-proxy"
    assert "53" not in json.dumps(allow) and "kube-dns" not in out


@pytest.mark.skipif(not shutil.which("helm"), reason="helm not installed")
def test_egress_proxy_matches_names_only_and_refuses_ip_literals():
    out = subprocess.run(["helm", "template", "t", str(CHART), "--namespace", "taskpod-system",
                          "--set", "git.allowedRepos[0]=owner/repo",
                          "--show-only", "templates/egress-proxy.yaml"],
                         capture_output=True, text=True, check=True).stdout
    yaml = pytest.importorskip("yaml")
    conf = next(d for d in yaml.safe_load_all(out) if d and d.get("kind") == "ConfigMap")["data"]["squid.conf"]
    lines = [ln.strip() for ln in conf.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    # No reverse DNS: an IP-literal CONNECT must not match an allowed name through its PTR record.
    assert 'acl allowed_hosts dstdomain -n "/etc/squid/taskpod/allowed-hosts"' in lines
    assert "acl ip_literal dstdom_regex -n ^[0-9.]+$ :" in lines
    access = [ln for ln in lines if ln.startswith("http_access")]
    assert access == ["http_access deny !tls_port", "http_access deny ip_literal",
                      "http_access allow CONNECT allowed_hosts", "http_access deny all"]


# Disk: requests, merged resources, sizeLimit

def test_default_resources_request_disk_and_bound_work():
    pod = _pod(make_settings())
    res = pod["containers"][0]["resources"]
    assert res == {"requests": {"cpu": "500m", "memory": "1Gi", "ephemeral-storage": "2Gi"},
                   "limits": {"cpu": "2", "memory": "4Gi", "ephemeral-storage": "10Gi"}}
    work = next(v for v in pod["volumes"] if v["name"] == "work")
    assert work == {"name": "work", "emptyDir": {"sizeLimit": "10Gi"}}


def test_admin_resources_merge_over_the_defaults():
    res = jobs.resources_from(make_settings(sandbox_resources={"limits": {"cpu": "4", "memory": "8Gi"}}))
    assert res["limits"] == {"cpu": "4", "memory": "8Gi", "ephemeral-storage": "10Gi"}
    assert res["requests"]["ephemeral-storage"] == "2Gi"
    res = jobs.resources_from(make_settings(sandbox_resources={
        "requests": {"ephemeral-storage": "5Gi"}, "limits": {"ephemeral-storage": "30Gi"}}))
    assert res["requests"] == {"cpu": "500m", "memory": "1Gi", "ephemeral-storage": "5Gi"}
    assert res["limits"]["ephemeral-storage"] == "30Gi"
    pod = _pod(make_settings(sandbox_resources={"limits": {"ephemeral-storage": "30Gi"}}))
    assert next(v for v in pod["volumes"] if v["name"] == "work")["emptyDir"] == {"sizeLimit": "30Gi"}


def test_runner_gets_the_disk_limit_for_its_guard():
    def disk_env(pod):
        return {e["name"]: e.get("value") for e in pod["containers"][0]["env"]}.get("TASKPOD_DISK_LIMIT_BYTES")
    assert disk_env(_pod(make_settings())) == str(10 * 2**30)
    assert disk_env(_pod(make_settings(sandbox_resources={"limits": {"ephemeral-storage": "30G"}}))) == str(30 * 10**9)
    assert disk_env(_pod(make_settings(sandbox_resources={"limits": {"ephemeral-storage": None}}))) is None


def test_null_drops_a_default():
    res = jobs.resources_from(make_settings(sandbox_resources={"limits": {"cpu": None, "ephemeral-storage": None}}))
    assert res["limits"] == {"memory": "4Gi"}
    pod = _pod(make_settings(sandbox_resources={"limits": {"ephemeral-storage": None}}))
    assert next(v for v in pod["volumes"] if v["name"] == "work")["emptyDir"] == {}


def test_defaults_follow_a_configured_value_so_the_pod_stays_valid():
    # A configured limit below the default request lowers the request ...
    res = jobs.resources_from(make_settings(sandbox_resources={"limits": {"ephemeral-storage": "1Gi", "memory": "512Mi"}}))
    assert res["requests"]["ephemeral-storage"] == "1Gi" and res["requests"]["memory"] == "512Mi"
    # ... and a configured request above the default limit raises the limit.
    res = jobs.resources_from(make_settings(sandbox_resources={"requests": {"ephemeral-storage": "20Gi", "cpu": 3}}))
    assert res["limits"]["ephemeral-storage"] == "20Gi" and res["limits"]["cpu"] == "3"


def test_config_validates_sandbox_resources():
    s = Settings.from_env({**REQUIRED_ENV, "TASKPOD_SANDBOX_RESOURCES":
                           '{"requests": {"cpu": 1, "memory": "2Gi"}, "limits": {"cpu": null}}'})
    assert s.sandbox_resources == {"requests": {"cpu": "1", "memory": "2Gi"}, "limits": {"cpu": None}}
    assert Settings.from_env(REQUIRED_ENV).sandbox_resources == {}


@pytest.mark.parametrize("raw, message", [
    ('{"cpu": "2"}', "unknown keys cpu"),
    ('{"limits": ["2Gi"]}', "must map resource names"),
    ('{"limits": {"ephemeral-storage": "ten gigs"}}', "not a quantity"),
    ('{"limits": {"memory": "4GB"}}', "not a quantity"),
    ('{"limits": {"memory": true}}', "not a quantity"),
    ('{"limits": {"memory": {"a": 1}}}', "must be a quantity"),
    ('{"limits": {"bad key!": "1"}}', "not a resource name"),
    ('{"limits": {"memory": "-1Gi"}}', "not a quantity"),
    ('{"requests": {"ephemeral-storage": "20Gi"}, "limits": {"ephemeral-storage": "10Gi"}}', "above its limit"),
])
def test_config_rejects_bad_sandbox_resources(raw, message):
    with pytest.raises(ConfigError, match=message):
        Settings.from_env({**REQUIRED_ENV, "TASKPOD_SANDBOX_RESOURCES": raw})


def test_parse_quantity():
    assert parse_quantity("500m") == parse_quantity("0.5")
    assert parse_quantity("2Gi") == 2 * 1024**3
    assert parse_quantity("1G") == 10**9
    assert parse_quantity("1e3") == 1000
    assert parse_quantity(2) == 2
    with pytest.raises(ValueError):
        parse_quantity("2 Gi")


# The Claude credential: a mounted file, not an environment variable

@pytest.mark.parametrize("model_auth", ["subscription", "api_key"])
def test_claude_credential_is_a_mounted_file(model_auth):
    pod = _pod(make_settings(model_auth=model_auth))
    c = pod["containers"][0]
    names = {e["name"] for e in c["env"]}
    assert not names & {"CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"}
    assert all("claude-token" not in json.dumps(e) for e in c["env"])
    mounts = {m["mountPath"]: m for m in c["volumeMounts"]}
    assert mounts["/secrets/claude"] == {"name": "claude-token", "mountPath": "/secrets/claude", "readOnly": True}
    assert all("subPath" not in m for m in c["volumeMounts"])
    volume = next(v for v in pod["volumes"] if v["name"] == "claude-token")
    assert volume["secret"]["items"] == [{"key": "claude-token", "path": "token"}]
    assert volume["secret"]["defaultMode"] == 0o440
    env = {e["name"]: e.get("value") for e in c["env"]}
    assert env["TASKPOD_MODEL_AUTH"] == model_auth  # tells the runner which kind the file holds


# Pull secrets and the preflight probe

def test_pull_secrets_reach_task_pods():
    assert "imagePullSecrets" not in _pod(make_settings())
    pod = _pod(make_settings(image_pull_secrets=["regcred", "other"]))
    assert pod["imagePullSecrets"] == [{"name": "regcred"}, {"name": "other"}]


def test_pull_secret_names_parses_the_env_var():
    from taskpod.config import pull_secret_names
    assert pull_secret_names("") == []
    assert pull_secret_names(" regcred, ,other ") == ["regcred", "other"]


def test_preflight_probe_has_proxy_alias_pull_secrets_and_resolved_direct_url():
    from taskpod import preflight
    env = preflight.Env(git_host="github.com", system_ns="taskpod-system", sandbox_ns="taskpod-sandbox",
                        proxy_url=PROXY, runner_image="runner:1", runtime_class="auto",
                        image_pull_secrets=["regcred"])
    pod = preflight.probe_job(env, "p")["spec"]["template"]["spec"]
    res = pod["containers"][0]["resources"]
    assert res["requests"] == res["limits"]  # unequal: the kubelet may stop a gVisor pod at once
    assert pod["hostAliases"][0]["ip"] == "10.43.12.34"
    assert pod["imagePullSecrets"] == [{"name": "regcred"}]
    envs = {e["name"]: e["value"] for e in pod["containers"][0]["env"]}
    assert envs["DIRECT_URL"] == "http://10.43.12.34:8080/healthz"
    assert "$DIRECT_URL" in preflight.PROBE_SCRIPT and "cluster.local" not in preflight.PROBE_SCRIPT
