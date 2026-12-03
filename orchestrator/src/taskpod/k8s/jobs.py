"""Job and per-task Secret manifests (BUILD_SPEC section 10.2). Pure functions, no API calls."""

from __future__ import annotations

import base64
import time
from collections.abc import Sequence
from dataclasses import dataclass

from taskpod.attachments import Mounted

from taskpod.config import Settings
from taskpod.db.models import Task

LABEL_TASK = "taskpod/task-id"
LABEL_USER = "taskpod/user-id"
LABEL_ATTEMPT = "taskpod/attempt"
LABEL_KIND = "taskpod/kind"
ANNOTATION_GIT_TOKEN_MINTED = "taskpod/git-token-minted-at"

CONTAINER = "runner"
RUNNER_UID = 10001
GIT_TOKEN_DIR = "/secrets/git"
PROMPT_DIR = "/task"
TERMINATION_GRACE_SECONDS = 20


@dataclass(frozen=True)
class Resources:
    requests_cpu: str = "500m"
    requests_memory: str = "1Gi"
    limits_cpu: str = "2"
    limits_memory: str = "4Gi"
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


def resources_from(settings: Settings) -> dict:
    """Task pod resources: chart value sandbox.resources, else the spec defaults (10.2)."""
    if settings.sandbox_resources:
        return settings.sandbox_resources
    r = Resources()
    return {
        "requests": {"cpu": r.requests_cpu, "memory": r.requests_memory},
        "limits": {"cpu": r.limits_cpu, "memory": r.limits_memory, "ephemeral-storage": r.limits_ephemeral},
    }


def _merge_fix(task: Task) -> bool:
    return getattr(task, "merge_state", None) == "fixing"


def job_manifest(task: Task, settings: Settings, *, runtime_class: str | None,
                 attachments: Sequence[Mounted] = ()) -> dict:
    name = sandbox_name(task)
    image = settings.runner_image_wavework if task.pipeline == "wavework" else settings.runner_image

    # Exactly one credential: with both set, Claude Code prefers ANTHROPIC_API_KEY.
    credential_var = "ANTHROPIC_API_KEY" if settings.model_auth == "api_key" else "CLAUDE_CODE_OAUTH_TOKEN"
    env = [_secret_env(credential_var, name, "claude-token")]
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
        "TASKPOD_PIPELINE": "plain" if _merge_fix(task) else task.pipeline,
        "TASKPOD_REPO": task.repo,
        "TASKPOD_GIT_HOST": settings.git_host,
        "TASKPOD_BASE_BRANCH": task.base_branch,
        "TASKPOD_WORK_BRANCH": task.work_branch,
        "TASKPOD_MAX_TURNS": str(settings.scope_max_turns if task.pipeline == "scope" else settings.max_turns),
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
    if task.pipeline != "scope":
        # Partial work (BUILD_SPEC 10.3): the runner stops the agent shortly before the Job's
        # deadline, so it can still push the agent's work.
        plain["TASKPOD_DEADLINE"] = str(int(time.time()) + settings.timeout_for(task.pipeline))
        if getattr(task, "pr_url", None):
            # A revision works on an open PR's branch: unfinished WIP commits must not land there.
            plain["TASKPOD_SAVE_PARTIAL"] = "0"
    env += [{"name": k, "value": v} for k, v in plain.items()]
    env += [{"name": k, "value": v} for k, v in extra.items()]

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
                "resources": resources_from(settings),
                # Whole-directory Secret mounts, never subPath: the kubelet only refreshes
                # those, and the Git token is replaced while the task runs.
                "volumeMounts": [
                    {"name": "work", "mountPath": "/work"},
                    {"name": "git-token", "mountPath": GIT_TOKEN_DIR, "readOnly": True},
                    {"name": "prompt", "mountPath": PROMPT_DIR, "readOnly": True},
                ],
            }
        ],
        "volumes": [
            {"name": "work", "emptyDir": {}},
            {"name": "git-token", "secret": {
                "secretName": name, "items": [{"key": "git-token", "path": "token"}],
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

    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "namespace": settings.sandbox_namespace, "labels": labels(task)},
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": settings.timeout_for(task.pipeline),
            "ttlSecondsAfterFinished": 600,
            "template": {"metadata": {"labels": labels(task)}, "spec": pod_spec},
        },
    }
