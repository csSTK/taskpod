"""Job and per-task Secret manifests (BUILD_SPEC section 10.2). No API calls; the one lookup is
the egress proxy's address (proxy_host_aliases), cached."""

from __future__ import annotations

import base64
import ipaddress
import json
import logging
import socket
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from urllib.parse import urlparse

from taskpod.attachments import Mounted

from taskpod.config import Settings, parse_quantity
from taskpod.db.models import Task

log = logging.getLogger(__name__)

LABEL_TASK = "taskpod/task-id"
LABEL_USER = "taskpod/user-id"
LABEL_ATTEMPT = "taskpod/attempt"
LABEL_KIND = "taskpod/kind"
ANNOTATION_GIT_TOKEN_MINTED = "taskpod/git-token-minted-at"
# On the Job: its time limit, counted from the start of the runner container. A Job without it
# (created by an older release) has its limit counted from its creation.
ANNOTATION_TIME_LIMIT = "taskpod/time-limit-seconds"

CONTAINER = "runner"
RUNNER_UID = 10001
GIT_TOKEN_DIR = "/secrets/git"
CLAUDE_TOKEN_DIR = "/secrets/claude"
PROMPT_DIR = "/task"
TERMINATION_GRACE_SECONDS = 20
# The loop deletes finished Jobs itself. Until it has read one, the Job holds the only copy of the
# result, so this must outlast an outage of the orchestrator.
JOB_TTL_SECONDS = 86400


@dataclass(frozen=True)
class Resources:
    requests_cpu: str = "500m"
    requests_memory: str = "1Gi"
    limits_cpu: str = "2"
    limits_memory: str = "4Gi"
    # A request as well as a limit: with only a limit the scheduler counts the pod's disk as
    # zero, packs too many task pods on a node and the kubelet evicts them under disk pressure.
    requests_ephemeral: str = "2Gi"
    limits_ephemeral: str = "10Gi"


def job_name(task: Task) -> str:
    # A scoping chat turn (BUILD_SPEC 15.1) runs through the same Job code with `pipeline` "scope".
    kind = "scope" if task.pipeline == "scope" else "task"
    return f"taskpod-{kind}-{task.short_id}-{task.attempt}"


def sandbox_name(task: Task) -> str:
    """The Job and Secret name: the task's stored `job_name` (a sandbox restarted after an early
    death has a suffix, see early_death.py), else `job_name`."""
    return getattr(task, "job_name", None) or job_name(task)


def labels(task: Task) -> dict[str, str]:
    return {
        LABEL_TASK: str(task.id),
        LABEL_USER: str(task.user_id),
        LABEL_ATTEMPT: str(task.attempt),
        LABEL_KIND: "scope" if task.pipeline == "scope" else "task",
        "app.kubernetes.io/managed-by": "taskpod",
    }


def task_secret(task: Task, settings: Settings, *, claude_token: str, git_token: str,
                prompt: str, minted_at: str, attachments: Sequence[Mounted] = ()) -> dict:
    """Per-task Secret. Same name as the Job; the ownerReference is added after the Job exists.

    Screenshots of a scoping chat (BUILD_SPEC 15.2) are binary, so they go under `data`."""
    string_data = {
        "claude-token": claude_token,
        "git-token": git_token,
        "prompt.md": prompt,
    }
    if settings.egress_proxy_url:
        string_data["proxy-url"] = settings.egress_proxy_url
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": sandbox_name(task),
            "namespace": settings.sandbox_namespace,
            "labels": labels(task),
            "annotations": {ANNOTATION_GIT_TOKEN_MINTED: minted_at},
        },
        "type": "Opaque",
        "stringData": string_data,
    }
    if attachments:
        secret["data"] = {a.key: base64.b64encode(a.data).decode() for a in attachments}
    return secret


def _secret_env(name: str, secret: str, key: str) -> dict:
    return {"name": name, "valueFrom": {"secretKeyRef": {"name": secret, "key": key}}}


def default_resources() -> dict:
    r = Resources()
    return {
        "requests": {"cpu": r.requests_cpu, "memory": r.requests_memory, "ephemeral-storage": r.requests_ephemeral},
        "limits": {"cpu": r.limits_cpu, "memory": r.limits_memory, "ephemeral-storage": r.limits_ephemeral},
    }


def resources_from(settings: Settings) -> dict:
    """Task pod resources: the spec defaults (10.2) with chart value sandbox.resources merged over
    them key by key, so setting only cpu or memory keeps the disk request and limit. A null value
    drops a default. A default request above a configured limit (or a default limit below a
    configured request) follows the configured value, so the pod stays valid."""
    defaults = default_resources()
    user = settings.sandbox_resources or {}
    merged: dict[str, dict] = {}
    for section in ("requests", "limits"):
        values = dict(defaults[section])
        for key, value in (user.get(section) or {}).items():
            if value is None:
                values.pop(key, None)
            else:
                values[key] = str(value)
        merged[section] = values
    requests, limits = merged["requests"], merged["limits"]
    user_requests, user_limits = user.get("requests") or {}, user.get("limits") or {}
    for key in set(requests) & set(limits):
        if parse_quantity(requests[key]) <= parse_quantity(limits[key]):
            continue
        if key not in user_requests:
            requests[key] = limits[key]
        elif key not in user_limits:
            limits[key] = requests[key]
        # both configured: config validation has already rejected request > limit
    return {section: values for section, values in merged.items() if values}


# The egress proxy's address, resolved by the orchestrator: sandboxes get no DNS (the
# NetworkPolicy admits only the proxy, so DNS lookups cannot carry data out), so the proxy's
# host name reaches them as a hostAliases entry. Cached; a Service keeps its ClusterIP, so
# after a failed lookup the last known address stays in use. A failure is cached briefly, and a
# lookup that hangs is given up after a few seconds, so Job creation never waits long on DNS.
PROXY_ADDRESS_TTL_SECONDS = 300
PROXY_ADDRESS_FAILED_TTL_SECONDS = 30
PROXY_RESOLVE_TIMEOUT_SECONDS = 3
_proxy_address_cache: dict[str, tuple[float, bool, str | None]] = {}  # host -> (looked up at, failed, address)
_resolver_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="taskpod-resolve")


def resolve_host(host: str) -> str | None:
    """The host's IPv4 (else IPv6) address, or None."""
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return None
    for family in (socket.AF_INET, socket.AF_INET6):
        for info in infos:
            if info[0] == family:
                return str(info[4][0])
    return None


def _resolve_with_timeout(host: str) -> str | None:
    try:
        return _resolver_pool.submit(resolve_host, host).result(timeout=PROXY_RESOLVE_TIMEOUT_SECONDS)
    except FutureTimeout:
        return None


def proxy_host_aliases(proxy_url: str) -> list[dict]:
    """A hostAliases entry that maps the proxy URL's host name to its address, or [] for no
    proxy, an IP literal, or a name that never resolved (then the pod needs cluster DNS:
    fine with egress.networkPolicies off; with them on see proxy_unresolved)."""
    host = urlparse(proxy_url).hostname if proxy_url else None
    if not host:
        return []
    try:
        ipaddress.ip_address(host)
        return []
    except ValueError:
        pass
    now = time.monotonic()
    cached = _proxy_address_cache.get(host)
    if cached is None or now - cached[0] > (PROXY_ADDRESS_FAILED_TTL_SECONDS if cached[1] else PROXY_ADDRESS_TTL_SECONDS):
        address = _resolve_with_timeout(host)
        failed = address is None
        if failed:
            address = cached[2] if cached else None
            log.warning("egress proxy %s does not resolve; %s", host,
                        f"using its last address {address}" if address else "task pods need cluster DNS to reach it")
        cached = _proxy_address_cache[host] = (now, failed, address)
    if cached[2] is None:
        return []
    return [{"ip": cached[2], "hostnames": [host]}]


def proxy_unresolved(settings: Settings) -> bool:
    """Whether a task pod could not reach the egress proxy now: its name does not resolve here, and
    the NetworkPolicies keep the pod from asking DNS itself."""
    if not settings.network_policies or not settings.egress_proxy_url:
        return False
    try:
        ipaddress.ip_address(urlparse(settings.egress_proxy_url).hostname or "")
        return False
    except ValueError:
        return not proxy_host_aliases(settings.egress_proxy_url)


def _merge_fix(task: Task) -> bool:
    return getattr(task, "merge_state", None) == "fixing"


def job_manifest(task: Task, settings: Settings, *, runtime_class: str | None,
                 attachments: Sequence[Mounted] = ()) -> dict:
    name = sandbox_name(task)
    time_limit = settings.timeout_for(task.pipeline)
    image = settings.image_for(task.repo, task.pipeline)

    # The Claude credential is a mounted file, not an environment variable (TASKPOD_MODEL_AUTH says
    # which kind): the runner hands it to the claude process alone, through a file descriptor, so
    # it is not inherited by every process in the pod.
    env: list[dict] = []
    if settings.egress_proxy_url:
        env += [
            _secret_env("HTTPS_PROXY", name, "proxy-url"),
            _secret_env("HTTP_PROXY", name, "proxy-url"),
            {"name": "NO_PROXY", "value": "localhost,127.0.0.1,::1"},
        ]
    plain = {
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
        # Keep the sandbox's egress to the Anthropic API: no claude.ai connectors
        # (mcp-proxy.anthropic.com) and no Artifact tool (*.frame.claudeusercontent.com).
        "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
        "CLAUDE_CODE_DISABLE_ARTIFACT": "1",
        "TASKPOD_TASK_ID": str(task.id),
        "TASKPOD_MODEL_AUTH": settings.model_auth,
        # A merge fix (BUILD_SPEC 9, "Merge") runs the plain pipeline whatever the task's pipeline.
        "TASKPOD_PIPELINE": "plain" if _merge_fix(task) else (
            "factory" if task.pipeline in settings.factories else task.pipeline),
        "TASKPOD_REPO": task.repo,
        "TASKPOD_GIT_HOST": settings.git_host,
        "TASKPOD_BASE_BRANCH": task.base_branch,
        "TASKPOD_WORK_BRANCH": task.work_branch,
        "TASKPOD_MAX_TURNS": str(settings.scope_max_turns if task.pipeline == "scope" else settings.max_turns),
        "TASKPOD_SETUP_TIMEOUT_SECONDS": str(settings.setup_timeout_seconds),
        "TASKPOD_TITLE": task.title,
        "TASKPOD_GIT_AUTHOR_NAME": settings.git_author_name,
        "TASKPOD_GIT_AUTHOR_EMAIL": settings.git_author_email,
    }
    # Extra env from the chart (sandbox.env, sandbox.repoEnv), e.g. a switch that points the
    # project's tests at the sandbox's PostgreSQL. Config validation keeps it off the names set
    # here. TASKPOD_EXTRA_ENV lists the names, so the runner can tell the agent about them.
    extra = settings.sandbox_env_for(task.repo)
    if extra:
        plain["TASKPOD_EXTRA_ENV"] = ",".join(sorted(extra))
    # Start from this branch instead of the base branch: a revision continues its PR, a failed or
    # paused run continues on the partial work it pushed to its work branch.
    continue_branch = getattr(task, "continue_branch", None)
    if continue_branch:
        plain["TASKPOD_CONTINUE_BRANCH"] = continue_branch
    if _merge_fix(task):
        plain["TASKPOD_MERGE_BASE"] = "1"
    elif task.pipeline in settings.factories:
        # A factory (docs/factories.md): the runner finds its package in the image by name, or
        # takes the manifest given inline in the values.
        factory = settings.factories[task.pipeline]
        plain["TASKPOD_FACTORY"] = factory.name
        if factory.manifest is not None:
            plain["TASKPOD_FACTORY_MANIFEST"] = json.dumps(factory.manifest, separators=(",", ":"))
    if task.pipeline != "scope":
        # Partial work (BUILD_SPEC 10.3): the runner stops the agent shortly before its time limit
        # ends, so it can still push the agent's work. The limit counts from the runner's start.
        # Runner images that do not know TASKPOD_TIME_LIMIT_SECONDS use TASKPOD_DEADLINE, which
        # must not be later than the Job's deadline: counted from now, it never is.
        plain["TASKPOD_TIME_LIMIT_SECONDS"] = str(time_limit)
        plain["TASKPOD_DEADLINE"] = str(int(time.time()) + time_limit)
        if getattr(task, "pr_url", None):
            # A revision works on an open PR's branch: unfinished WIP commits must not land there.
            plain["TASKPOD_SAVE_PARTIAL"] = "0"
    resources = resources_from(settings)
    if "ephemeral-storage" in resources.get("limits", {}):
        # The kubelet evicts a pod over this limit at once, with no time to save its work, so
        # the runner watches its disk use and stops the agent first (runner/entrypoint.sh).
        plain["TASKPOD_DISK_LIMIT_BYTES"] = str(int(parse_quantity(resources["limits"]["ephemeral-storage"])))
    env += [{"name": k, "value": v} for k, v in plain.items()]
    env += [{"name": k, "value": v} for k, v in extra.items()]

    work_volume: dict = {}
    if "ephemeral-storage" in resources.get("limits", {}):
        # /work holds the clone, the build caches and the test database: the bulk of the disk.
        work_volume["sizeLimit"] = resources["limits"]["ephemeral-storage"]

    pod_spec: dict = {
        "restartPolicy": "Never",
        # On SIGTERM the runner pushes partial work (one push of at most 10 s), then exits. A
        # cancelled task's pod must still be gone within 30 s (M2 test 6), so the grace period stays short.
        "terminationGracePeriodSeconds": TERMINATION_GRACE_SECONDS,
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": RUNNER_UID,
            "runAsGroup": RUNNER_UID,
            "fsGroup": RUNNER_UID,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "containers": [
            {
                "name": CONTAINER,
                "image": image,
                "imagePullPolicy": "IfNotPresent",
                "env": env,
                "terminationMessagePath": "/dev/termination-log",
                "terminationMessagePolicy": "File",
                "securityContext": {
                    "allowPrivilegeEscalation": False,
                    "capabilities": {"drop": ["ALL"]},
                    "runAsNonRoot": True,
                    "runAsUser": RUNNER_UID,
                    "seccompProfile": {"type": "RuntimeDefault"},
                },
                "resources": resources,
                # Whole-directory Secret mounts, never subPath: the kubelet only refreshes
                # those, and the Git token is replaced while the task runs.
                "volumeMounts": [
                    {"name": "work", "mountPath": "/work"},
                    {"name": "git-token", "mountPath": GIT_TOKEN_DIR, "readOnly": True},
                    {"name": "claude-token", "mountPath": CLAUDE_TOKEN_DIR, "readOnly": True},
                    {"name": "prompt", "mountPath": PROMPT_DIR, "readOnly": True},
                ],
            }
        ],
        "volumes": [
            {"name": "work", "emptyDir": work_volume},
            {"name": "git-token", "secret": {
                "secretName": name, "items": [{"key": "git-token", "path": "token"}],
                "defaultMode": 0o440,
            }},
            {"name": "claude-token", "secret": {
                "secretName": name, "items": [{"key": "claude-token", "path": "token"}],
                "defaultMode": 0o440,
            }},
            {"name": "prompt", "secret": {
                "secretName": name,
                "items": [{"key": "prompt.md", "path": "prompt.md"}]
                + [{"key": a.key, "path": f"attachments/{a.filename}"} for a in attachments],
                "defaultMode": 0o440,
            }},
        ],
    }
    if runtime_class:
        pod_spec["runtimeClassName"] = runtime_class
    aliases = proxy_host_aliases(settings.egress_proxy_url)
    if aliases:
        pod_spec["hostAliases"] = aliases
    if settings.image_pull_secrets:
        pod_spec["imagePullSecrets"] = [{"name": n} for n in settings.image_pull_secrets]

    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "namespace": settings.sandbox_namespace, "labels": labels(task),
                     "annotations": {ANNOTATION_TIME_LIMIT: str(time_limit)}},
        "spec": {
            "backoffLimit": 0,
            # The outer bound. Once the container runs, the loop sets it to the container's start
            # plus the time limit (Worker._set_deadline).
            "activeDeadlineSeconds": settings.start_timeout_seconds + time_limit,
            "ttlSecondsAfterFinished": JOB_TTL_SECONDS,
            "template": {"metadata": {"labels": labels(task)}, "spec": pod_spec},
        },
    }
