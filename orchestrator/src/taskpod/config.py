"""Settings from environment variables (BUILD_SPEC section 6)."""

from __future__ import annotations

import fnmatch
import json
import os
from dataclasses import dataclass, field
from typing import Mapping

MODEL_AUTH_VALUES = ("subscription", "api_key", "bedrock", "vertex")
PIPELINES = ("plain", "wavework")


class ConfigError(Exception):
    pass


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if value <= 0:
        raise ConfigError(f"{name} must be positive, got {value}")
    return value


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "")
    if not value:
        raise ConfigError(f"{name} is required")
    return value


@dataclass(frozen=True)
class Settings:
    database_url: str
    master_key: str
    git_host: str
    github_app_id: str
    github_app_private_key: str
    allowed_repos: tuple[str, ...]
    runner_image: str
    model_auth: str = "subscription"
    git_provider: str = "github"
    system_namespace: str = "taskpod-system"
    sandbox_namespace: str = "taskpod-sandbox"
    runner_image_wavework: str = ""
    runtime_class: str = "auto"
    task_timeout_seconds: int = 3600
    wavework_timeout_seconds: int = 3600
    max_turns: int = 80
    max_parallel_per_user: int = 2
    wavework_max_parallel_per_user: int = 1
    egress_proxy_url: str = ""
    pipeline_default: str = "plain"
    repo_pipelines: dict[str, str] = field(default_factory=dict)
    git_token_refresh_seconds: int = 2700
    reconcile_interval_seconds: int = 5
    git_author_name: str = "Taskpod"
    git_author_email: str = "taskpod@users.noreply.github.com"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env

        model_auth = env.get("TASKPOD_MODEL_AUTH", "subscription")
        if model_auth not in MODEL_AUTH_VALUES:
            raise ConfigError(
                f"TASKPOD_MODEL_AUTH must be one of {', '.join(MODEL_AUTH_VALUES)}, got {model_auth!r}"
            )
        if model_auth != "subscription":
            raise ConfigError(f"TASKPOD_MODEL_AUTH={model_auth} is not implemented in v1")

        git_provider = env.get("TASKPOD_GIT_PROVIDER", "github")
        if git_provider != "github":
            raise ConfigError(f"TASKPOD_GIT_PROVIDER={git_provider} is not implemented in v1")

        pipeline_default = env.get("TASKPOD_PIPELINE_DEFAULT", "plain")
        if pipeline_default not in PIPELINES:
            raise ConfigError(f"TASKPOD_PIPELINE_DEFAULT must be one of {', '.join(PIPELINES)}")

        try:
            repo_pipelines = json.loads(env.get("TASKPOD_REPO_PIPELINES") or "{}")
        except json.JSONDecodeError as exc:
            raise ConfigError("TASKPOD_REPO_PIPELINES must be a JSON object") from exc
        if not isinstance(repo_pipelines, dict) or any(
            v not in PIPELINES for v in repo_pipelines.values()
        ):
            raise ConfigError("TASKPOD_REPO_PIPELINES must map owner/name to plain or wavework")

        allowed_repos = tuple(
            p.strip() for p in _required(env, "TASKPOD_ALLOWED_REPOS").split(",") if p.strip()
        )

        runtime_class = env.get("TASKPOD_RUNTIME_CLASS", "auto") or "auto"

        return cls(
            database_url=_required(env, "TASKPOD_DATABASE_URL"),
            master_key=_required(env, "TASKPOD_MASTER_KEY"),
            git_host=env.get("TASKPOD_GIT_HOST", "github.com") or "github.com",
            github_app_id=_required(env, "TASKPOD_GITHUB_APP_ID"),
            github_app_private_key=_required(env, "TASKPOD_GITHUB_APP_PRIVATE_KEY"),
            allowed_repos=allowed_repos,
            runner_image=_required(env, "TASKPOD_RUNNER_IMAGE"),
            model_auth=model_auth,
            git_provider=git_provider,
            system_namespace=env.get("TASKPOD_SYSTEM_NAMESPACE", "taskpod-system"),
            sandbox_namespace=env.get("TASKPOD_SANDBOX_NAMESPACE", "taskpod-sandbox"),
            runner_image_wavework=env.get("TASKPOD_RUNNER_IMAGE_WAVEWORK", ""),
            runtime_class=runtime_class,
            task_timeout_seconds=_int(env, "TASKPOD_TASK_TIMEOUT_SECONDS", 3600),
            wavework_timeout_seconds=_int(env, "TASKPOD_WAVEWORK_TIMEOUT_SECONDS", 3600),
            max_turns=_int(env, "TASKPOD_MAX_TURNS", 80),
            max_parallel_per_user=_int(env, "TASKPOD_MAX_PARALLEL_PER_USER", 2),
            wavework_max_parallel_per_user=_int(env, "TASKPOD_WAVEWORK_MAX_PARALLEL_PER_USER", 1),
            egress_proxy_url=env.get("TASKPOD_EGRESS_PROXY_URL", ""),
            pipeline_default=pipeline_default,
            repo_pipelines=repo_pipelines,
            git_token_refresh_seconds=_int(env, "TASKPOD_GIT_TOKEN_REFRESH_SECONDS", 2700),
            reconcile_interval_seconds=_int(env, "TASKPOD_RECONCILE_INTERVAL_SECONDS", 5),
            git_author_name=env.get("TASKPOD_GIT_AUTHOR_NAME", "Taskpod") or "Taskpod",
            git_author_email=env.get("TASKPOD_GIT_AUTHOR_EMAIL", "taskpod@users.noreply.github.com")
            or "taskpod@users.noreply.github.com",
        )

    def repo_allowed(self, repo: str) -> bool:
        return any(fnmatch.fnmatchcase(repo, pattern) for pattern in self.allowed_repos)

    def pipeline_for(self, repo: str) -> str:
        return self.repo_pipelines.get(repo, self.pipeline_default)

    def timeout_for(self, pipeline: str) -> int:
        return self.wavework_timeout_seconds if pipeline == "wavework" else self.task_timeout_seconds

    @property
    def max_timeout_seconds(self) -> int:
        return max(self.task_timeout_seconds, self.wavework_timeout_seconds)
