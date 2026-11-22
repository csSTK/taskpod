"""Preflight (BUILD_SPEC section 16).

Install-time checks that only need the chart values and the API (required values, GitHub App
Secret, default StorageClass, IngressClass) run in the chart templates (`checks.yaml`) and stop
`helm install` with a readable message. This module runs the checks that need the cluster:

- phase `hook`: Helm pre-install / pre-upgrade hook. Kubernetes version, RuntimeClass, DNS for
  the Git host, and whether api.anthropic.com is reachable (through the egress proxy once it
  exists, directly before the first install).
- phase `full`: run by the orchestrator at startup and from the admin page. Adds access to the
  sandbox namespace and a probe Job in the sandbox that shows whether NetworkPolicy is enforced
  and whether the egress proxy allows exactly what it should.

The report goes to ConfigMap `taskpod-preflight` (key `report.json`).
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import ssl
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import partial
from urllib.parse import urlparse

PASS, WARN, FAIL = "pass", "warn", "fail"
CONFIGMAP = "taskpod-preflight"
PROBE_TIMEOUT = 120


@dataclass
class Check:
    name: str
    status: str
    detail: str
    fix: str = ""


@dataclass
class Env:
    git_host: str
    system_ns: str
    sandbox_ns: str
    proxy_url: str
    runner_image: str
    runtime_class: str

    @classmethod
    def from_environ(cls) -> "Env":
        e = os.environ
        return cls(
            git_host=e.get("TASKPOD_GIT_HOST", "github.com"),
            system_ns=e.get("TASKPOD_SYSTEM_NAMESPACE", "taskpod-system"),
            sandbox_ns=e.get("TASKPOD_SANDBOX_NAMESPACE", "taskpod-sandbox"),
            proxy_url=e.get("TASKPOD_EGRESS_PROXY_URL", ""),
            runner_image=e.get("TASKPOD_RUNNER_IMAGE", ""),
            runtime_class=e.get("TASKPOD_RUNTIME_CLASS", "auto"),
        )


# Individual checks. Each returns a Check and never raises.

def check_version(version_api) -> Check:
    try:
        info = version_api.get_code()
        major, minor = int(info.major), int("".join(ch for ch in info.minor if ch.isdigit()))
    except Exception as exc:
        return Check("kubernetes_version", FAIL, f"could not read the version: {type(exc).__name__}")
    if (major, minor) < (1, 27):
        return Check("kubernetes_version", FAIL, f"{info.git_version}", "Taskpod needs Kubernetes 1.27 or newer.")
    return Check("kubernetes_version", PASS, info.git_version)


def check_runtime_class(node_api, setting: str) -> Check:
    from taskpod.k8s.runtime import RuntimeClassMissing, select_isolation

    try:
        classes = [(rc.metadata.name, rc.handler) for rc in node_api.list_runtime_class().items]
        iso = select_isolation(setting, classes)
    except RuntimeClassMissing as exc:
        return Check("runtime_class", FAIL, str(exc), "Set sandbox.runtimeClass to an existing RuntimeClass or auto.")
    except Exception as exc:
        return Check("runtime_class", WARN, f"could not list RuntimeClasses: {type(exc).__name__}")
    if iso.mode == "plain":
        return Check("runtime_class", WARN, "no Kata or gVisor RuntimeClass; sandboxes share the node kernel",
                     "Install gVisor or Kata Containers and create a RuntimeClass for it.")
    return Check("runtime_class", PASS, f"{iso.mode} ({iso.runtime_class})")


def check_dns(host: str) -> Check:
    try:
        addrs = sorted({a[4][0] for a in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)})
    except OSError as exc:
        return Check("dns_git_host", FAIL, f"{host} does not resolve: {exc}", "Check the cluster DNS and git.host.")
    return Check("dns_git_host", PASS, f"{host} -> {', '.join(addrs[:3])}")


def _tls_via(host: str, proxy_url: str | None, timeout: float = 10) -> None:
    """TLS handshake with host:443, through an HTTP CONNECT proxy when given."""
    if proxy_url:
        p = urlparse(proxy_url)
        sock = socket.create_connection((p.hostname, p.port or 3128), timeout=timeout)
        sock.sendall(f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode())
        reply = sock.recv(4096).decode(errors="replace")
        if " 200 " not in reply.split("\r\n", 1)[0] + " ":
            sock.close()
            raise OSError(f"proxy refused: {reply.splitlines()[0] if reply else 'no reply'}")
    else:
        sock = socket.create_connection((host, 443), timeout=timeout)
    with ssl.create_default_context().wrap_socket(sock, server_hostname=host):
        pass


def check_anthropic(proxy_url: str) -> Check:
    via_proxy = False
    if proxy_url:
        try:
            socket.getaddrinfo(urlparse(proxy_url).hostname, None)
            via_proxy = True
        except OSError:
            pass  # first install: the proxy does not exist yet
    fix = "Allow outbound HTTPS to api.anthropic.com from the cluster (and from the proxy)."
    if via_proxy:
        try:
            _tls_via("api.anthropic.com", proxy_url)
            return Check("anthropic_reachable", PASS, "api.anthropic.com:443 via egress proxy")
        except OSError as exc:
            proxy_error = exc
        # Before an upgrade the current proxy may be the thing the upgrade fixes, so only the
        # cluster's own route decides here. The full preflight after the rollout checks the proxy.
        try:
            _tls_via("api.anthropic.com", None)
        except OSError as exc:
            return Check("anthropic_reachable", FAIL, f"api.anthropic.com:443 not reachable directly: {exc}", fix)
        return Check("anthropic_reachable", WARN,
                     f"reachable directly, but not through the current egress proxy ({proxy_error}); "
                     "the full preflight checks the proxy again after the rollout")
    try:
        _tls_via("api.anthropic.com", None)
    except OSError as exc:
        return Check("anthropic_reachable", FAIL,
                     f"api.anthropic.com:443 not reachable directly (the egress proxy is not installed yet): {exc}", fix)
    return Check("anthropic_reachable", PASS, "api.anthropic.com:443 direct")


def check_sandbox_access(authz_api, ns: str) -> Check:
    from kubernetes import client

    missing = []
    for group, resource in (("batch", "jobs"), ("", "secrets")):
        review = client.V1SelfSubjectAccessReview(spec=client.V1SelfSubjectAccessReviewSpec(
            resource_attributes=client.V1ResourceAttributes(namespace=ns, verb="create", group=group,
                                                            resource=resource)))
        try:
            if not authz_api.create_self_subject_access_review(review).status.allowed:
                missing.append(resource)
        except Exception as exc:
            return Check("sandbox_access", FAIL, f"access review failed: {type(exc).__name__}")
    if missing:
        return Check("sandbox_access", FAIL, f"cannot create {', '.join(missing)} in {ns}",
                     "Reinstall the chart; its Role grants these rights.")
    return Check("sandbox_access", PASS, f"can create Jobs and Secrets in {ns}")


# Some policy engines (kube-router in k3s) apply NetworkPolicy to a new pod only after it has
# started: for its first moments egress is open and the proxy, which admits only known sandbox
# pods, refuses it. Wait until the proxy accepts the pod (up to 20 s) so the checks see the
# steady state a task runs in, not that window.
PROBE_SCRIPT = r"""
p() { echo "TASKPOD_PROBE $1 $2"; }
for i in $(seq 1 20); do curl -s -o /dev/null -m 2 -x "$PROXY" https://api.anthropic.com/ && break; sleep 1; done
sleep 2
if curl -s -o /dev/null -m 5 --noproxy '*' "http://taskpod.$SYSTEM_NS.svc.cluster.local:8080/healthz"; then p direct open; else p direct blocked; fi
if curl -s -o /dev/null -m 10 -x "$PROXY" https://api.anthropic.com/; then p anthropic ok; else p anthropic fail; fi
if curl -s -o /dev/null -m 10 -x "$PROXY" https://example.com/; then p other open; else p other denied; fi
"""


def probe_job(env: Env, name: str) -> dict:
    """A short-lived Job in the sandbox namespace, under the same NetworkPolicies as task pods."""
    return {
        "apiVersion": "batch/v1", "kind": "Job",
        "metadata": {"name": name, "namespace": env.sandbox_ns,
                     "labels": {"app.kubernetes.io/managed-by": "taskpod", "taskpod/preflight": "probe"}},
        "spec": {
            "backoffLimit": 0, "activeDeadlineSeconds": PROBE_TIMEOUT, "ttlSecondsAfterFinished": 60,
            "template": {
                "metadata": {"labels": {"taskpod/preflight": "probe"}},
                "spec": {
                    "restartPolicy": "Never", "automountServiceAccountToken": False,
                    "terminationGracePeriodSeconds": 1,
                    "securityContext": {"runAsNonRoot": True, "runAsUser": 10001,
                                        "seccompProfile": {"type": "RuntimeDefault"}},
                    "containers": [{
                        "name": "probe", "image": env.runner_image, "imagePullPolicy": "IfNotPresent",
                        "command": ["bash", "-c", PROBE_SCRIPT],
                        "env": [{"name": "PROXY", "value": env.proxy_url},
                                {"name": "SYSTEM_NS", "value": env.system_ns}],
                        "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
                        "resources": {"limits": {"cpu": "200m", "memory": "128Mi"}},
                    }],
                },
            },
        },
    }


def run_probe(core, batch, env: Env) -> dict[str, str]:
    name = f"taskpod-preflight-{uuid.uuid4().hex[:6]}"
    batch.create_namespaced_job(env.sandbox_ns, probe_job(env, name))
    try:
        deadline = time.time() + PROBE_TIMEOUT + 30
        while time.time() < deadline:
            pods = core.list_namespaced_pod(env.sandbox_ns, label_selector=f"job-name={name}").items
            if pods and pods[0].status.phase in ("Succeeded", "Failed"):
                log = core.read_namespaced_pod_log(pods[0].metadata.name, env.sandbox_ns)
                return {parts[1]: parts[2] for line in log.splitlines()
                        if (parts := line.split()) and parts[0] == "TASKPOD_PROBE" and len(parts) == 3}
            time.sleep(2)
        return {}
    finally:
        try:
            batch.delete_namespaced_job(name, env.sandbox_ns, propagation_policy="Background")
        except Exception:
            pass


def probe_checks(results: dict[str, str]) -> list[Check]:
    if not results:
        return [Check("networkpolicy_enforced", WARN, "the probe Job did not report back"),
                Check("egress_proxy", FAIL, "the probe Job did not report back",
                      "Check that the runner image can be pulled in the sandbox namespace.")]
    checks = []
    if results.get("direct") == "blocked":
        checks.append(Check("networkpolicy_enforced", PASS, "a direct connection from the sandbox was blocked"))
    else:
        checks.append(Check("networkpolicy_enforced", WARN,
                            "a direct connection from the sandbox was NOT blocked: the network plugin does not "
                            "enforce NetworkPolicy, so a task could bypass the egress proxy",
                            "Use a network plugin that enforces NetworkPolicy (Calico, Cilium, ...)."))
    if results.get("anthropic") == "ok" and results.get("other") == "denied":
        checks.append(Check("egress_proxy", PASS, "the proxy allows api.anthropic.com and denies other hosts"))
    elif results.get("anthropic") != "ok":
        checks.append(Check("egress_proxy", FAIL, "the sandbox cannot reach api.anthropic.com through the proxy",
                            "Check the egress proxy pod and outbound HTTPS from the cluster."))
    else:
        checks.append(Check("egress_proxy", FAIL, "the proxy allowed a host that is not on the allowlist",
                            "Check egress.allowedHosts and the proxy configuration."))
    return checks


def run(phase: str, env: Env | None = None) -> dict:
    from kubernetes import client

    env = env or Env.from_environ()
    checks = [
        check_version(client.VersionApi()),
        check_runtime_class(client.NodeV1Api(), env.runtime_class),
        check_dns(env.git_host),
    ]
    if phase == "full":
        checks.append(check_sandbox_access(client.AuthorizationV1Api(), env.sandbox_ns))
        if env.runner_image and env.proxy_url:
            checks += probe_checks(run_probe(client.CoreV1Api(), client.BatchV1Api(), env))
        else:
            checks.append(Check("egress_proxy", WARN, "no egress proxy configured; sandboxes reach the network directly"))
    else:
        checks.append(check_anthropic(env.proxy_url))
    return {
        "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "phase": phase,
        "ok": all(c.status != FAIL for c in checks),
        "checks": [asdict(c) for c in checks],
    }


def write_report(report: dict, namespace: str) -> None:
    from kubernetes import client
    from kubernetes.client.rest import ApiException

    core = client.CoreV1Api()
    body = {"metadata": {"name": CONFIGMAP, "labels": {"app.kubernetes.io/managed-by": "taskpod"}},
            "data": {"report.json": json.dumps(report, indent=2)}}
    try:
        core.replace_namespaced_config_map(CONFIGMAP, namespace, body)
    except ApiException as exc:
        if exc.status != 404:
            raise
        core.create_namespaced_config_map(namespace, body)


def read_report(namespace: str) -> dict | None:
    from kubernetes import client
    from kubernetes.client.rest import ApiException

    try:
        cm = client.CoreV1Api().read_namespaced_config_map(CONFIGMAP, namespace)
    except ApiException as exc:
        if exc.status in (403, 404):
            return None
        raise
    raw = (cm.data or {}).get("report.json")
    return json.loads(raw) if raw else None


def format_report(report: dict) -> str:
    lines = [f"Taskpod preflight ({report['phase']}), {report['ran_at']}"]
    for c in report["checks"]:
        lines.append(f"  [{c['status'].upper():4}] {c['name']}: {c['detail']}")
        if c["status"] != PASS and c.get("fix"):
            lines.append(f"         fix: {c['fix']}")
    lines.append("Result: " + ("OK" if report["ok"] else "FAILED (see the checks marked FAIL)"))
    return "\n".join(lines)


async def run_async(phase: str, env: Env | None = None) -> dict:
    return await asyncio.to_thread(partial(run, phase, env))
