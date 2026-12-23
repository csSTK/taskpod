"""Preflight (BUILD_SPEC section 16).

Install-time checks that only need the chart values and the API (required values, GitHub App
Secret, default StorageClass, IngressClass) run in the chart templates (`checks.yaml`) and stop
`helm install` with a readable message. This module runs the checks that need the cluster:

- phase `hook`: Helm pre-install / pre-upgrade hook. Kubernetes version, RuntimeClass, DNS for
  the Git host, and whether api.anthropic.com is reachable (through the egress proxy once it
  exists, directly before the first install).
- phase `full`: run by the orchestrator at startup and from the admin page. Adds access to the
  sandbox namespace and a probe Job in the sandbox that shows whether NetworkPolicy is enforced
  and whether the egress proxy allows exactly what it should. From the orchestrator
  (`run_async`) it also checks, with read-only GitHub calls, that each allowed repository has the
  ruleset that keeps the sandbox token on `claude/**` branches (check `branch_ruleset`).

The report goes to ConfigMap `taskpod-preflight` (key `report.json`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import ssl
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from functools import partial
from urllib.parse import urlparse

from taskpod.config import pull_secret_names
from taskpod.git.github import RULES_PROBE_BRANCH
from taskpod.k8s import jobs
from taskpod.k8s.cluster import REQUEST_TIMEOUT
from taskpod.k8s.watch import pod_state_from

log = logging.getLogger("taskpod.preflight")

PASS, WARN, FAIL = "pass", "warn", "fail"
UNKNOWN = "unknown"  # could not be checked
CONFIGMAP = "taskpod-preflight"
NETWORKPOLICY_CHECK = "networkpolicy_enforced"
PROBE_TIMEOUT = 120  # once the probe container runs
PROBE_START_TIMEOUT = 300  # before that: scheduling and, on a new cluster, pulling the runner image
PROBE_IMAGE_ERRORS = ("ImagePullBackOff", "InvalidImageName", "ErrImageNeverPull")


@dataclass
class Check:
    name: str
    status: str
    detail: str
    fix: str = ""
    # branch_ruleset only: owner/name -> what is missing in that repository ([] = fine).
    repos: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class Env:
    git_host: str
    system_ns: str
    sandbox_ns: str
    proxy_url: str
    runner_image: str
    runtime_class: str
    image_pull_secrets: list[str] = field(default_factory=list)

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
            image_pull_secrets=pull_secret_names(e.get("TASKPOD_IMAGE_PULL_SECRETS", "")),
        )


# Individual checks. Each returns a Check and never raises.

def check_version(version_api) -> Check:
    try:
        info = version_api.get_code(_request_timeout=REQUEST_TIMEOUT)
        major, minor = int(info.major), int("".join(ch for ch in info.minor if ch.isdigit()))
    except Exception as exc:
        return Check("kubernetes_version", FAIL, f"could not read the version: {type(exc).__name__}")
    if (major, minor) < (1, 27):
        return Check("kubernetes_version", FAIL, f"{info.git_version}", "Taskpod needs Kubernetes 1.27 or newer.")
    return Check("kubernetes_version", PASS, info.git_version)


def _isolation(node_api, setting: str):
    from taskpod.k8s.runtime import select_isolation

    items = node_api.list_runtime_class(_request_timeout=REQUEST_TIMEOUT).items
    return select_isolation(setting, [(rc.metadata.name, rc.handler) for rc in items])


def check_runtime_class(node_api, setting: str) -> Check:
    from taskpod.k8s.runtime import RuntimeClassMissing

    try:
        iso = _isolation(node_api, setting)
    except RuntimeClassMissing as exc:
        return Check("runtime_class", FAIL, str(exc), "Set sandbox.runtimeClass to an existing RuntimeClass or auto.")
    except Exception as exc:
        return Check("runtime_class", WARN, f"could not list RuntimeClasses: {type(exc).__name__}")
    if iso.mode == "plain":
        return Check("runtime_class", WARN, "no Kata or gVisor RuntimeClass; sandboxes share the node kernel",
                     "Install gVisor or Kata Containers and create a RuntimeClass for it.")
    return Check("runtime_class", PASS, f"{iso.mode} ({iso.runtime_class})")


def probe_runtime_class(node_api, setting: str) -> str | None:
    """The RuntimeClass task pods get. The probe runs in it too, so a class whose handler the node
    lacks shows up here and not in the first task. None when check_runtime_class has the problem."""
    try:
        return _isolation(node_api, setting).runtime_class
    except Exception:
        return None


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
            if not authz_api.create_self_subject_access_review(
                    review, _request_timeout=REQUEST_TIMEOUT).status.allowed:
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
if curl -s -o /dev/null -m 5 --noproxy '*' "$DIRECT_URL"; then p direct open; else p direct blocked; fi
if curl -s -o /dev/null -m 10 -x "$PROXY" https://api.anthropic.com/; then p anthropic ok; else p anthropic fail; fi
if curl -s -o /dev/null -m 10 -x "$PROXY" https://example.com/; then p other open; else p other denied; fi
"""


def direct_url(env: Env) -> str:
    """The orchestrator's health URL for the probe's "direct" check. Sandboxes have no DNS, so the
    Service name is resolved here; otherwise a failed lookup would pass for a NetworkPolicy block."""
    host = f"taskpod.{env.system_ns}.svc.cluster.local"
    ip = jobs.resolve_host(host)
    addr = (f"[{ip}]" if ":" in ip else ip) if ip else host
    return f"http://{addr}:8080/healthz"


def probe_job(env: Env, name: str, runtime_class: str | None = None) -> dict:
    """A short-lived Job in the sandbox namespace, under the same NetworkPolicies as task pods."""
    spec = _probe_job(env, name)
    pod = spec["spec"]["template"]["spec"]
    aliases = jobs.proxy_host_aliases(env.proxy_url)
    if aliases:
        pod["hostAliases"] = aliases
    if runtime_class:
        pod["runtimeClassName"] = runtime_class
    if env.image_pull_secrets:
        pod["imagePullSecrets"] = [{"name": n} for n in env.image_pull_secrets]
    return spec


def _probe_job(env: Env, name: str) -> dict:
    return {
        "apiVersion": "batch/v1", "kind": "Job",
        "metadata": {"name": name, "namespace": env.sandbox_ns,
                     "labels": {"app.kubernetes.io/managed-by": "taskpod", "taskpod/preflight": "probe"}},
        "spec": {
            "backoffLimit": 0, "activeDeadlineSeconds": PROBE_START_TIMEOUT + PROBE_TIMEOUT, "ttlSecondsAfterFinished": 60,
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
                                {"name": "SYSTEM_NS", "value": env.system_ns},
                                {"name": "DIRECT_URL", "value": direct_url(env)}],
                        "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
                        # Room for a gVisor or Kata sandbox around the few curl calls. Requests equal the
                        # limits: some kubelets stop a gVisor pod right after its start otherwise (exit 143).
                        "resources": {"requests": {"cpu": "500m", "memory": "256Mi"},
                                      "limits": {"cpu": "500m", "memory": "256Mi"}},
                    }],
                },
            },
        },
    }


def run_probe(core, batch, env: Env, runtime_class: str | None = None) -> tuple[dict[str, str], str]:
    """The probe's results, and why there are none."""
    name = f"taskpod-preflight-{uuid.uuid4().hex[:6]}"
    batch.create_namespaced_job(env.sandbox_ns, probe_job(env, name, runtime_class), _request_timeout=REQUEST_TIMEOUT)
    try:
        started = False
        deadline = time.monotonic() + PROBE_START_TIMEOUT
        state = "no pod was created"
        while time.monotonic() < deadline:
            pods = core.list_namespaced_pod(env.sandbox_ns, label_selector=f"job-name={name}",
                                            _request_timeout=REQUEST_TIMEOUT).items
            if pods:
                pod = pod_state_from(pods[0], "probe")
                if pod.phase in ("Succeeded", "Failed"):
                    text = core.read_namespaced_pod_log(pod.name, env.sandbox_ns, _request_timeout=REQUEST_TIMEOUT)
                    results = {parts[1]: parts[2] for line in text.splitlines()
                               if (parts := line.split()) and parts[0] == "TASKPOD_PROBE" and len(parts) == 3}
                    return results, f"it ended with exit code {pod.exit_code}.{pod.pod_note()}"
                if pod.started and not started:
                    started = True
                    deadline = time.monotonic() + PROBE_TIMEOUT
                    state = f"it did not finish within {PROBE_TIMEOUT} seconds"
                elif not started:
                    state = f"it did not start: {pod.waiting_reason or pod.phase}"
                    if pod.pending_message:
                        state += f" ({pod.pending_message})"
                    if pod.waiting_reason in PROBE_IMAGE_ERRORS:
                        break
            time.sleep(2)
        return {}, state
    finally:
        try:
            batch.delete_namespaced_job(name, env.sandbox_ns, propagation_policy="Background",
                                        _request_timeout=REQUEST_TIMEOUT)
        except Exception:
            pass


def probe_checks(results: dict[str, str], why: str = "") -> list[Check]:
    if not {"direct", "anthropic", "other"} <= results.keys():
        detail = "the probe pod did not report back" + (f": {why}" if why else "")
        fix = ("Check that pods start in the sandbox namespace (runner image, free resources, RuntimeClass), "
               "then run the preflight again.")
        return [Check(NETWORKPOLICY_CHECK, UNKNOWN, detail, fix), Check("egress_proxy", FAIL, detail, fix)]
    checks = []
    if results.get("direct") == "blocked":
        checks.append(Check(NETWORKPOLICY_CHECK, PASS, "a direct connection from the sandbox was blocked"))
    else:
        checks.append(Check(NETWORKPOLICY_CHECK, WARN,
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


def networkpolicy_status(report: dict | None) -> str | None:
    """Status of the NetworkPolicy check in a report; None when it was not part of it."""
    return next((c.get("status") for c in (report or {}).get("checks", []) if c.get("name") == NETWORKPOLICY_CHECK),
                None)


# The claude/** ruleset (README, Install step 1). The sandbox token has `contents: write` on the
# whole repository; only a ruleset on GitHub's side keeps it to `claude/**` branches.

BRANCH_RULES_CHECK = "branch_ruleset"
GITHUB_APP_CHECK = "github_app"
MERGE_APP_CHECK = "merge_app"
MERGE_APP_FIX = ("Install the merge App on the repository, then download its rulesets from the admin page again and "
                 "replace the ones on GitHub with them (README, \"A separate App for merging\").")
MAX_RULE_REPOS = 30
MAX_NAMED_REPOS = 5  # in the banner
# A new branch outside claude/** must be covered by rules that stop the App creating and updating it.
OUTSIDE_RULES = frozenset({"creation", "update"})
# The default branch must not take direct pushes: an update restriction or a required pull request.
BASE_RULES = frozenset({"update", "pull_request"})
# Tags: a pushed tag can start a release workflow, so the sandbox must not create, move or delete one.
TAG_RULES = frozenset({"creation", "update", "deletion"})
# A `tag` release creates tags with the App's token, so creation must stay open there.
TAG_RELEASE_RULES = frozenset({"update", "deletion"})
BRANCH_RULES_FIX = ("Import the repository's taskpod-sandbox and taskpod-tags rulesets from the admin page: all "
                    "branches except claude/** and all tags restrict creations, updates and deletions, and the "
                    "Taskpod GitHub App is not a bypass actor for pushes (README, Install step 1).")


def repos_to_check(settings, installed: list[str] | None) -> list[str]:
    """Allowed repositories: the exact entries of git.allowedRepos and git.repoReleases, and the
    App's installed repositories that match a wildcard entry."""
    # One spelling per repository, the one the admin page shows (repos.RepoCatalog).
    names = {r.lower(): r for r in settings.repo_releases if settings.repo_allowed(r)}
    names |= {r.lower(): r for r in installed or [] if settings.repo_allowed(r)}
    names |= {p.lower(): p for p in settings.allowed_repos if not any(ch in p for ch in "*?[")}
    return sorted(names.values())


def push_rules_problems(rules, *, tag_release: bool = False) -> list[str]:
    """What is wrong with one repository's `PushRules` (git.base); see `unrestricted`."""
    problems = unrestricted(rules, tag_release=tag_release)
    blocked = sorted(OUTSIDE_RULES & rules.work_branch_rules)
    if blocked:
        problems.insert(0, f"claude/** branches are restricted too ({', '.join(blocked)}), so tasks cannot push")
    return problems


def unrestricted(rules, *, tag_release: bool = False) -> list[str]:
    """Where one repository's `PushRules` leave the sandbox token free. `tag_release`: the repository
    has a `tag` release that the App makes, so tag creation is left to it."""
    problems = []
    missing = sorted(OUTSIDE_RULES - rules.other_branch_rules)
    if missing:
        problems.append(f"branches outside claude/** are not restricted ({', '.join(missing)})")
    if not (BASE_RULES & rules.default_branch_rules) and not rules.default_branch_protected:
        problems.append(f"the default branch {rules.default_branch} is not protected")
    missing = sorted((TAG_RELEASE_RULES if tag_release else TAG_RULES) - rules.tag_rules)
    if missing:
        problems.append(f"tags are not restricted ({', '.join(missing)})")
    return problems


async def _checked_repos(git, settings) -> tuple[list[str], list[str]]:
    """The repositories a GitHub check looks at, and notes on what it leaves out."""
    installed: list[str] | None = None
    notes: list[str] = []
    if any(any(ch in p for ch in "*?[") for p in settings.allowed_repos):
        try:
            installed = await git.installed_repos()
        except Exception as exc:
            notes.append(f"could not list the App's repositories: {type(exc).__name__}: {exc}")
    repos = repos_to_check(settings, installed)
    if len(repos) > MAX_RULE_REPOS:
        notes.append(f"checked the first {MAX_RULE_REPOS} of {len(repos)} repositories")
        repos = repos[:MAX_RULE_REPOS]
    return repos, notes


async def check_branch_rulesets(git, settings) -> Check:
    """Whether every allowed repository restricts pushes outside claude/**. Never raises."""
    repos, notes = await _checked_repos(git, settings)
    if not repos:
        return Check(BRANCH_RULES_CHECK, WARN, "; ".join(notes) or "no repository to check", BRANCH_RULES_FIX)
    bad: list[str] = []
    per_repo: dict[str, list[str]] = {}
    for name in repos:
        try:
            release = settings.release_for(name)
            # With a merge App the sandbox's App needs no tag creation for a `tag` release.
            by_app = bool(release and release.type == "tag") and not await git.merge_app_on(name)
            problems = push_rules_problems(await git.push_rules(name), tag_release=by_app)
        except Exception as exc:
            problems = [f"could not read its rules: {type(exc).__name__}: {exc}"]
        per_repo[name] = problems
        if problems:
            bad.append(f"{name}: {'; '.join(problems)}")
    if bad:
        return Check(BRANCH_RULES_CHECK, WARN,
                     "the sandbox Git token is not limited to claude/** branches and no tags in: " + " | ".join(bad + notes),
                     BRANCH_RULES_FIX, per_repo)
    detail = (f"{len(repos)} repositories restrict branches outside claude/** and tags "
              "(bypass actors are not visible to Taskpod; keep the App off them for pushes)")
    if notes:
        return Check(BRANCH_RULES_CHECK, WARN, detail + "; " + "; ".join(notes), BRANCH_RULES_FIX, per_repo)
    return Check(BRANCH_RULES_CHECK, PASS, detail, repos=per_repo)


def merge_app_problems(main, merge, *, release=None, default_branch: str) -> list[str]:
    """What keeps a repository from relying on the merge App alone. `main` and `merge` are what each
    App sees of the rulesets (git.base.RulesetAccess)."""
    problems = []
    open_to = sorted({r.name for r in main if r.bypass not in ("", "never")})
    if open_to:
        problems.append(f"the App that sandboxes use still bypasses {', '.join(open_to)}")

    def refused(ref: str, rule: str) -> set[str]:
        """Rulesets with `rule` on `ref` that the merge App does not bypass; "for pull requests only"
        is enough to merge one, not to write a branch or tag directly."""
        enough = ("always", "exempt", "") + (("pull_requests_only",) if ref == default_branch else ())
        return {r.name for r in merge if ref in r.refs and rule in r.rules and r.bypass not in enough}

    closed = refused(default_branch, "update")
    if release and release.type == "promote":
        closed |= refused(release.to, "update")
    elif release and release.type == "tag":
        closed |= refused("tags", "creation")
    if closed:
        problems.append(f"the merge App does not bypass {', '.join(sorted(closed))}")
    return problems


async def check_merge_app(git, settings) -> Check | None:
    """Per repository, whether the merge App is installed and the rulesets let it, and not the
    sandbox's App, through. None without a merge App. Never raises."""
    merge = getattr(git, "merge_app", None)
    if merge is None or not (merge.configured or await merge.load()):
        return None
    repos, notes = await _checked_repos(git, settings)
    per_repo: dict[str, list[str]] = {}
    for name in repos:
        try:
            if not await merge.installed_on(name):
                per_repo[name] = ["the merge App is not installed, so the main App still merges and releases here"]
                continue
            release = settings.release_for(name)
            default = await git.default_branch(name)
            refs = [default, RULES_PROBE_BRANCH] + ([release.to] if release and release.to else [])
            per_repo[name] = merge_app_problems(await git.ruleset_access(name, refs),
                                                await merge.ruleset_access(name, refs),
                                                release=release, default_branch=default)
        except Exception as exc:
            per_repo[name] = [f"could not check the merge App: {type(exc).__name__}: {exc}"]
    bad = [f"{name}: {'; '.join(problems)}" for name, problems in per_repo.items() if problems]
    if bad or notes:
        return Check(MERGE_APP_CHECK, WARN, " | ".join(bad + notes), MERGE_APP_FIX, per_repo)
    return Check(MERGE_APP_CHECK, PASS, f"only the merge App merges and releases in {len(repos)} repositories",
                 repos=per_repo)


def branch_rules_warning(report: dict | None) -> str | None:
    """Banner text when the last report found repositories without the claude/** ruleset."""
    for check in (report or {}).get("checks", []):
        if check.get("name") == BRANCH_RULES_CHECK and check.get("status") != PASS:
            bad = [name for name, problems in (check.get("repos") or {}).items() if problems]
            if bad:
                more = f" and {len(bad) - MAX_NAMED_REPOS} more" if len(bad) > MAX_NAMED_REPOS else ""
                return (f"The rulesets that keep the sandbox Git token on claude/** branches are missing or incomplete "
                        f"in {', '.join(bad[:MAX_NAMED_REPOS])}{more}, so a task there could push to other branches or "
                        "tags. An admin can download them on the admin page (Repositories).")
            return ("Not every allowed repository has the rulesets that keep the sandbox Git token on claude/** "
                    "branches, so a task could push to other branches or tags. See the preflight report on the admin page.")
    return None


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
            runtime_class = probe_runtime_class(client.NodeV1Api(), env.runtime_class)
            checks += probe_checks(*run_probe(client.CoreV1Api(), client.BatchV1Api(), env, runtime_class))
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
        core.replace_namespaced_config_map(CONFIGMAP, namespace, body, _request_timeout=REQUEST_TIMEOUT)
    except ApiException as exc:
        if exc.status != 404:
            raise
        core.create_namespaced_config_map(namespace, body, _request_timeout=REQUEST_TIMEOUT)


def read_report(namespace: str) -> dict | None:
    from kubernetes import client
    from kubernetes.client.rest import ApiException

    try:
        cm = client.CoreV1Api().read_namespaced_config_map(CONFIGMAP, namespace,
                                                           _request_timeout=REQUEST_TIMEOUT)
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


async def run_async(phase: str, env: Env | None = None, *, git=None, settings=None) -> dict:
    """`run` in a thread; the `full` phase adds the GitHub ruleset check. Without `git` and
    `settings` they come from the orchestrator's environment; when that is not configured, the
    ruleset check is left out."""
    report = await asyncio.to_thread(partial(run, phase, env))
    if phase != "full":
        return report
    own_git = None
    try:
        if settings is None:
            from taskpod.config import Settings
            settings = Settings.from_env()
        if git is None and not settings.github_app_id:
            return report  # the orchestrator's own run checks the App created on the admin page
        if git is None:
            from taskpod.git.app_setup import AppProvider
            git = own_git = AppProvider(settings)
    except Exception as exc:
        log.warning("skipping the ruleset check", extra={"error": f"{type(exc).__name__}: {exc}"})
        return report
    if git is not None and hasattr(type(git), "configured") and not (git.configured or await git.load(force=True)):
        report["checks"].append(asdict(Check(
            GITHUB_APP_CHECK, WARN, "no GitHub App yet, so tasks cannot clone or push",
            "Create it on the admin page (GitHub App → Create GitHub App), or set git.githubApp in the Helm values.")))
        return report
    try:
        report["checks"].append(asdict(await check_branch_rulesets(git, settings)))
        if (merge_check := await check_merge_app(git, settings)) is not None:
            report["checks"].append(asdict(merge_check))
    finally:
        if own_git is not None:
            await own_git.aclose()
    return report
