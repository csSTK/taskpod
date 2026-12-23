"""Settings from environment variables (BUILD_SPEC section 6)."""

from __future__ import annotations

import fnmatch
import json
import os
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Mapping

MODEL_AUTH_VALUES = ("subscription", "api_key", "bedrock", "vertex")
IMPLEMENTED_MODEL_AUTH = ("subscription", "api_key")
AUTH_MODES = ("local", "oidc")
PIPELINES = ("plain", "wavework")  # built in; factories (docs/factories.md) add their own names
# Names a factory cannot take: the built-in pipelines and what the runner and the pages use.
_RESERVED_PIPELINES = frozenset({*PIPELINES, "scope", "merge", "factory"})
_FACTORY_NAME = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
_STEP_ID = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
_IMAGE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}$")
FACTORY_GIT_MODES = ("working-tree", "local-origin")
RELEASE_TYPES = ("promote", "tag")
_BRANCH_NAME = re.compile(r"^(?!/)(?!.*\.\.)(?!.*//)[A-Za-z0-9._/-]+(?<!/)(?<!\.lock)$")

# Extra task pod env (sandbox.env, sandbox.repoEnv) must not replace what the orchestrator or the
# runner sets: credentials, the proxy, Claude Code's own switches and the TASKPOD_* contract.
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED_ENV_PREFIXES = ("TASKPOD_", "ANTHROPIC_", "CLAUDE_CODE_")
_RESERVED_ENV_NAMES = frozenset({
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "DISABLE_AUTOUPDATER", "ENABLE_CLAUDEAI_MCP_SERVERS",
    "HOME", "PATH",
})


class ConfigError(Exception):
    pass


def _repo_images(value: dict) -> dict[str, str]:
    out = {}
    for repo, image in value.items():
        if not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", str(repo)):
            raise ConfigError(f"TASKPOD_SANDBOX_REPO_IMAGES: {repo!r} is not owner/name")
        if not isinstance(image, str) or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}$", image):
            raise ConfigError(f"TASKPOD_SANDBOX_REPO_IMAGES[{repo}] is not an image reference")
        out[str(repo)] = image
    return out


@dataclass(frozen=True)
class FactoryConfig:
    """A factory pipeline from the Helm values (`factories.<name>`, docs/factories.md).

    `manifest` is the factory's manifest when the values carry it inline; otherwise the runner
    image has it (/usr/local/lib/taskpod/factories/<name>/factory.json) and only the runner reads it.
    Without `image` the factory runs in image.runner, which ships the example factory.
    """
    name: str
    image: str = ""                 # empty: image.runner
    timeout_seconds: int = 0        # 0: sandbox.timeoutSeconds
    max_parallel_per_user: int = 0  # 0: only sandbox.maxParallelPerUser applies
    description: str = ""
    ruleset_exclude: tuple[str, ...] = ()  # branches the sandbox ruleset leaves open, e.g. sync refs
    manifest: dict | None = None

    @property
    def steps(self) -> list[tuple[str, str]]:
        """(id, title) of the manifest's steps, when it is known here."""
        return [(st["id"], st.get("title") or st["id"]) for st in (self.manifest or {}).get("steps", [])]


def validate_manifest(manifest: object, where: str) -> dict:
    """The same checks as the runner's factory_load (runner/factory.sh), so a bad manifest in the
    values fails at startup instead of in every task."""
    if not isinstance(manifest, dict):
        raise ConfigError(f"{where} must be an object")
    if manifest.get("git", "working-tree") not in FACTORY_GIT_MODES:
        raise ConfigError(f"{where}.git must be one of {', '.join(FACTORY_GIT_MODES)}")
    requires = manifest.get("requires", [])
    if not isinstance(requires, list) or not all(isinstance(r, str) for r in requires):
        raise ConfigError(f"{where}.requires must be a list of paths")
    steps = manifest.get("steps", [])
    if not isinstance(steps, list) or not all(isinstance(st, dict) for st in steps):
        raise ConfigError(f"{where}.steps must be a list of objects")
    if manifest.get("script"):
        raise ConfigError(f"{where}.script: a script comes with the factory's package in the runner image, "
                          "not inline in the values")
    if not steps:
        raise ConfigError(f"{where} needs at least one step")
    ids = []
    for i, st in enumerate(steps):
        if not isinstance(st.get("id"), str) or not _STEP_ID.match(st["id"]):
            raise ConfigError(f"{where}.steps[{i}].id must be lowercase letters, digits, - and _")
        if not isinstance(st.get("prompt"), str) or not st["prompt"]:
            raise ConfigError(f"{where}.steps[{i}] needs a prompt")
        ids.append(st["id"])
    if len(ids) != len(set(ids)):
        raise ConfigError(f"{where}: step ids must be unique")
    return manifest


def _factories(value: dict) -> dict[str, FactoryConfig]:
    out = {}
    for name, raw in value.items():
        where = f"TASKPOD_FACTORIES[{name}]"
        if not _FACTORY_NAME.match(str(name)) or name in _RESERVED_PIPELINES:
            raise ConfigError(f"TASKPOD_FACTORIES: {name!r} is not a valid factory name (lowercase letters, "
                              f"digits and -, not {', '.join(sorted(_RESERVED_PIPELINES))})")
        raw = raw or {}
        if not isinstance(raw, dict):
            raise ConfigError(f"{where} must be an object")
        image = raw.get("image") or ""
        if image and (not isinstance(image, str) or not _IMAGE_REF.match(image)):
            raise ConfigError(f"{where}.image is not an image reference")
        numbers = {}
        for key in ("timeoutSeconds", "maxParallelPerUser"):
            v = raw.get(key) or 0
            if not isinstance(v, int) or isinstance(v, bool) or v < 0:
                raise ConfigError(f"{where}.{key} must be a whole number")
            numbers[key] = v
        exclude = raw.get("rulesetExclude") or []
        if not isinstance(exclude, list) or not all(isinstance(b, str) and _BRANCH_NAME.match(b) for b in exclude):
            raise ConfigError(f"{where}.rulesetExclude must be a list of branch names")
        manifest = raw.get("manifest")
        if manifest is not None:
            manifest = validate_manifest(manifest, f"{where}.manifest")
        out[name] = FactoryConfig(
            name=name, image=image, timeout_seconds=numbers["timeoutSeconds"],
            max_parallel_per_user=numbers["maxParallelPerUser"], description=str(raw.get("description") or ""),
            ruleset_exclude=tuple(exclude), manifest=manifest)
    return out


def _jira_url(raw: str) -> str:
    url = raw.strip().rstrip("/")
    if url and not re.match(r"^https://[A-Za-z0-9.-]+(:[0-9]+)?$", url):
        raise ConfigError("TASKPOD_JIRA_URL must be https://<host>, e.g. https://acme.atlassian.net")
    return url


def _jira_projects(value: dict) -> dict[str, str]:
    out = {}
    for key, repo in value.items():
        if not re.match(r"^[A-Z][A-Z0-9_]{0,49}$", str(key)):
            raise ConfigError(f"TASKPOD_JIRA_PROJECTS: {key!r} is not a Jira project key")
        if not isinstance(repo, str) or not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", repo):
            raise ConfigError(f"TASKPOD_JIRA_PROJECTS[{key}] must be owner/name")
        out[str(key)] = repo
    return out


def _int(env: Mapping[str, str], name: str, default: int, minimum: int = 1) -> int:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise ConfigError(f"{name} must be at least {minimum}, got {value}")
    return value


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = (env.get(name) or "").strip().lower()
    if raw == "":
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false, got {raw!r}")


def _json_object(env: Mapping[str, str], name: str) -> dict:
    raw = env.get(name) or "{}"
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{name} must be a JSON object") from exc
    if not isinstance(value, dict):
        raise ConfigError(f"{name} must be a JSON object")
    return value


def _env_vars(value: object, name: str) -> dict[str, str]:
    """A {NAME: value} map for task pods. Scalars become strings (Helm's toJson keeps numbers)."""
    if not isinstance(value, dict):
        raise ConfigError(f"{name} must map variable names to values")
    out: dict[str, str] = {}
    for key, val in value.items():
        if not _ENV_NAME.match(key):
            raise ConfigError(f"{name}: {key!r} is not a valid environment variable name")
        upper = key.upper()
        if upper in _RESERVED_ENV_NAMES or upper.startswith(_RESERVED_ENV_PREFIXES):
            raise ConfigError(f"{name}: {key} is set by Taskpod and cannot be overridden")
        if isinstance(val, bool):
            val = "true" if val else "false"
        elif val is None or isinstance(val, (dict, list)):
            raise ConfigError(f"{name}: {key} must be a string, number or boolean")
        out[key] = str(val)
    return out


# Kubernetes resource quantities (k8s.io/apimachinery resource.Quantity), enough for task pods.
_QUANTITY = re.compile(r"^([+]?[0-9]+(?:\.[0-9]*)?|[+]?\.[0-9]+)([a-zA-Z]{0,2}|[eE][+-]?[0-9]+)$")
_QUANTITY_SUFFIXES = {
    "": 1, "m": Decimal("0.001"), "k": 10**3, "M": 10**6, "G": 10**9, "T": 10**12, "P": 10**15, "E": 10**18,
    "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "Pi": 2**50, "Ei": 2**60,
}
_RESOURCE_NAME = re.compile(r"^[A-Za-z0-9]([-A-Za-z0-9_./]*[A-Za-z0-9])?$")


def parse_quantity(value: object) -> Decimal:
    """A Kubernetes quantity ("500m", "4Gi", "2", 1.5) as a number. Raises ValueError."""
    if isinstance(value, bool):
        raise ValueError(f"{value!r} is not a quantity")
    m = _QUANTITY.match(str(value).strip())
    if not m:
        raise ValueError(f"{value!r} is not a quantity")
    number, suffix = m.groups()
    try:
        base = Decimal(number)
    except InvalidOperation as exc:
        raise ValueError(f"{value!r} is not a quantity") from exc
    if suffix[:1] in ("e", "E"):
        return base * (Decimal(10) ** int(suffix[1:]))
    if suffix not in _QUANTITY_SUFFIXES:
        raise ValueError(f"{value!r} has an unknown unit {suffix!r}")
    return base * _QUANTITY_SUFFIXES[suffix]


def _resources(value: dict) -> dict:
    """sandbox.resources: {requests: {name: quantity}, limits: {name: quantity}}. The orchestrator
    merges it over its defaults (k8s/jobs.py), so a null value drops a default. Numbers (Helm's
    toJson keeps them) become strings."""
    name = "TASKPOD_SANDBOX_RESOURCES"
    unknown = set(value) - {"requests", "limits"}
    if unknown:
        raise ConfigError(f"{name}: unknown keys {', '.join(sorted(unknown))} (only requests and limits)")
    out: dict[str, dict[str, str | None]] = {}
    for section in ("requests", "limits"):
        raw = value.get(section)
        if raw is None:
            continue
        if not isinstance(raw, dict):
            raise ConfigError(f"{name}.{section} must map resource names to quantities")
        values: dict[str, str | None] = {}
        for key, quantity in raw.items():
            if not isinstance(key, str) or not _RESOURCE_NAME.match(key):
                raise ConfigError(f"{name}.{section}: {key!r} is not a resource name")
            if quantity is None:
                values[key] = None
                continue
            if isinstance(quantity, (dict, list)):
                raise ConfigError(f"{name}.{section}.{key} must be a quantity such as 2Gi or 500m")
            try:
                if parse_quantity(quantity) < 0:
                    raise ValueError("negative")
            except ValueError as exc:
                raise ConfigError(f"{name}.{section}.{key}: {quantity!r} is not a quantity such as 2Gi or 500m") from exc
            values[key] = str(quantity)
        out[section] = values
    for key, request in out.get("requests", {}).items():
        limit = out.get("limits", {}).get(key)
        if request is not None and limit is not None and parse_quantity(request) > parse_quantity(limit):
            raise ConfigError(f"{name}: the {key} request {request} is above its limit {limit}")
    return out


@dataclass(frozen=True)
class ReleaseConfig:
    """How a repository is released (git.repoReleases, BUILD_SPEC 9 "Releases").

    `promote`: fast-forward `to` to the head of `source` (e.g. prd to dev).
    `tag`: create a tag and a GitHub release with generated notes on the head of `source`.
    """
    type: str
    source: str
    to: str = ""


def _releases(value: dict) -> dict[str, ReleaseConfig]:
    name = "TASKPOD_REPO_RELEASES"
    out: dict[str, ReleaseConfig] = {}
    for repo, raw in value.items():
        if not isinstance(raw, dict):
            raise ConfigError(f"{name}[{repo}] must be an object with a type")
        unknown = set(raw) - {"type", "from", "to", "branch"}
        if unknown:
            raise ConfigError(f"{name}[{repo}]: unknown keys {', '.join(sorted(unknown))}")
        kind = raw.get("type")
        if kind not in RELEASE_TYPES:
            raise ConfigError(f"{name}[{repo}].type must be one of {', '.join(RELEASE_TYPES)}")
        if kind == "promote":
            source, to = str(raw.get("from") or ""), str(raw.get("to") or "")
            if not source or not to:
                raise ConfigError(f"{name}[{repo}]: type promote needs from and to branches")
            if source == to:
                raise ConfigError(f"{name}[{repo}]: from and to must differ")
        else:
            source, to = str(raw.get("branch") or "main"), ""
        for branch in filter(None, (source, to)):
            if not _BRANCH_NAME.match(branch):
                raise ConfigError(f"{name}[{repo}]: {branch!r} is not a valid branch name")
        out[repo] = ReleaseConfig(type=kind, source=source, to=to)
    return out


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
    # Optional second App that merges, promotes and releases (git.mergeApp); never used for a sandbox.
    merge_app_id: str = ""
    merge_app_private_key: str = ""
    require_rulesets: bool = False  # git.requireRulesets: no task without the claude/** and tag rulesets
    git_api_host: str = ""  # the API's host where it differs from git_host ("": see git.github.api_base_for)
    model_auth: str = "subscription"
    git_provider: str = "github"
    system_namespace: str = "taskpod-system"
    sandbox_namespace: str = "taskpod-sandbox"
    runner_image_wavework: str = ""
    runtime_class: str = "auto"
    task_timeout_seconds: int = 3600
    wavework_timeout_seconds: int = 3600
    scope_timeout_seconds: int = 900
    # How long a pod may take to start (scheduling, image pull) before its time limit begins.
    start_timeout_seconds: int = 1800
    scope_max_turns: int = 40
    scope_max_parallel_per_user: int = 1
    max_turns: int = 80
    max_parallel_per_user: int = 2
    wavework_max_parallel_per_user: int = 1
    egress_proxy_url: str = ""
    # egress.networkPolicies: sandboxes have no DNS, so a task pod needs the proxy's address.
    network_policies: bool = False
    image_pull_secrets: list[str] = field(default_factory=list)
    pipeline_default: str = "plain"
    repo_pipelines: dict[str, str] = field(default_factory=dict)
    factories: dict[str, FactoryConfig] = field(default_factory=dict)
    repo_releases: dict[str, ReleaseConfig] = field(default_factory=dict)
    merge_wait_seconds: int = 21600
    git_token_refresh_seconds: int = 2700
    reconcile_interval_seconds: int = 5
    git_author_name: str = "Taskpod"
    git_author_email: str = "taskpod@users.noreply.github.com"
    session_secret: str = ""
    auth_mode: str = "local"
    cookie_secure: bool = True
    local_admin_password: str = ""
    allowed_email_domains: tuple[str, ...] = ()
    run_worker: bool = True
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = ""
    public_url: str = ""
    sandbox_resources: dict = field(default_factory=dict)
    sandbox_env: dict[str, str] = field(default_factory=dict)
    sandbox_repo_env: dict[str, dict[str, str]] = field(default_factory=dict)
    # Per repository ("owner/name"): the image its tasks run in instead of image.runner /
    # image.runnerWavework, e.g. a toolchain image (runner/images) or a team's own.
    sandbox_repo_images: dict[str, str] = field(default_factory=dict)
    setup_timeout_seconds: int = 900  # the repository's .taskpod/setup.sh (BUILD_SPEC 10.3)
    branch_retention_days: int = 7
    event_retention_days: int = 30
    needs_input_days: int = 14
    housekeeping_interval_seconds: int = 300
    plan_limit_retry_seconds: int = 3600
    plan_limit_max_resumes: int = 6
    timeout_max_resumes: int = 1
    # Webhooks may go to private, loopback or cluster addresses, and over plain http (off: only
    # https to public addresses, so a user cannot make the orchestrator call internal services).
    notify_allow_private_hosts: bool = False
    # Issue intake (BUILD_SPEC 15.4): the label that turns an open issue into a task ("": off), and
    # how often the allowed repositories are polled for it.
    intake_label: str = ""
    intake_poll_seconds: int = 60
    # Jira intake: site URL, the account and API token Taskpod reads and comments with, the label,
    # and which repository each Jira project's tasks go to ({"SHOP": "acme/shop"}).
    jira_url: str = ""
    jira_email: str = ""
    jira_api_token: str = ""
    jira_label: str = "taskpod"
    jira_projects: dict[str, str] = field(default_factory=dict)

    @property
    def jira_enabled(self) -> bool:
        return bool(self.jira_url and self.jira_email and self.jira_api_token and self.jira_projects)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env

        # Optional: without them an admin creates the App on the admin page (git/app_setup.py).
        github_app_id = env.get("TASKPOD_GITHUB_APP_ID", "").strip()
        github_app_key = env.get("TASKPOD_GITHUB_APP_PRIVATE_KEY", "")
        if bool(github_app_id) != bool(github_app_key):
            raise ConfigError("TASKPOD_GITHUB_APP_ID and TASKPOD_GITHUB_APP_PRIVATE_KEY go together: set both or neither")
        merge_app_id = env.get("TASKPOD_MERGE_APP_ID", "").strip()
        merge_app_key = env.get("TASKPOD_MERGE_APP_PRIVATE_KEY", "")
        if bool(merge_app_id) != bool(merge_app_key):
            raise ConfigError("TASKPOD_MERGE_APP_ID and TASKPOD_MERGE_APP_PRIVATE_KEY go together: set both or neither")
        if merge_app_id and merge_app_id == github_app_id:
            raise ConfigError("TASKPOD_MERGE_APP_ID must be another GitHub App than TASKPOD_GITHUB_APP_ID")

        model_auth = env.get("TASKPOD_MODEL_AUTH", "subscription")
        if model_auth not in MODEL_AUTH_VALUES:
            raise ConfigError(
                f"TASKPOD_MODEL_AUTH must be one of {', '.join(MODEL_AUTH_VALUES)}, got {model_auth!r}"
            )
        if model_auth not in IMPLEMENTED_MODEL_AUTH:
            raise ConfigError(f"TASKPOD_MODEL_AUTH={model_auth} is not implemented in v1")

        auth_mode = env.get("TASKPOD_AUTH_MODE", "local") or "local"
        if auth_mode not in AUTH_MODES:
            raise ConfigError(f"TASKPOD_AUTH_MODE must be one of {', '.join(AUTH_MODES)}, got {auth_mode!r}")

        git_provider = env.get("TASKPOD_GIT_PROVIDER", "github")
        if git_provider != "github":
            raise ConfigError(f"TASKPOD_GIT_PROVIDER={git_provider} is not implemented in v1")

        factories = _factories(_json_object(env, "TASKPOD_FACTORIES"))
        pipelines = (*PIPELINES, *factories)
        pipeline_default = env.get("TASKPOD_PIPELINE_DEFAULT", "plain")
        if pipeline_default not in pipelines:
            raise ConfigError(f"TASKPOD_PIPELINE_DEFAULT must be one of {', '.join(pipelines)}")

        try:
            repo_pipelines = json.loads(env.get("TASKPOD_REPO_PIPELINES") or "{}")
        except json.JSONDecodeError as exc:
            raise ConfigError("TASKPOD_REPO_PIPELINES must be a JSON object") from exc
        if not isinstance(repo_pipelines, dict) or any(
            v not in pipelines for v in repo_pipelines.values()
        ):
            raise ConfigError(f"TASKPOD_REPO_PIPELINES must map owner/name to one of {', '.join(pipelines)} "
                              "(a factory must be defined in TASKPOD_FACTORIES)")

        allowed_repos = tuple(
            p.strip() for p in _required(env, "TASKPOD_ALLOWED_REPOS").split(",") if p.strip()
        )

        runtime_class = env.get("TASKPOD_RUNTIME_CLASS", "auto") or "auto"

        return cls(
            database_url=_required(env, "TASKPOD_DATABASE_URL"),
            master_key=_required(env, "TASKPOD_MASTER_KEY"),
            git_host=env.get("TASKPOD_GIT_HOST", "github.com") or "github.com",
            git_api_host=env.get("TASKPOD_GIT_API_HOST", "").strip(),
            github_app_id=github_app_id,
            github_app_private_key=github_app_key,
            merge_app_id=merge_app_id,
            merge_app_private_key=merge_app_key,
            require_rulesets=_bool(env, "TASKPOD_REQUIRE_RULESETS", False),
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
            scope_timeout_seconds=_int(env, "TASKPOD_SCOPE_TIMEOUT_SECONDS", 900),
            start_timeout_seconds=_int(env, "TASKPOD_START_TIMEOUT_SECONDS", 1800),
            scope_max_turns=_int(env, "TASKPOD_SCOPE_MAX_TURNS", 40),
            max_turns=_int(env, "TASKPOD_MAX_TURNS", 80),
            max_parallel_per_user=_int(env, "TASKPOD_MAX_PARALLEL_PER_USER", 2),
            wavework_max_parallel_per_user=_int(env, "TASKPOD_WAVEWORK_MAX_PARALLEL_PER_USER", 1),
            egress_proxy_url=env.get("TASKPOD_EGRESS_PROXY_URL", ""),
            network_policies=_bool(env, "TASKPOD_NETWORK_POLICIES", False),
            image_pull_secrets=pull_secret_names(env.get("TASKPOD_IMAGE_PULL_SECRETS", "")),
            pipeline_default=pipeline_default,
            repo_pipelines=repo_pipelines,
            factories=factories,
            repo_releases=_releases(_json_object(env, "TASKPOD_REPO_RELEASES")),
            merge_wait_seconds=_int(env, "TASKPOD_MERGE_WAIT_SECONDS", 21600),
            git_token_refresh_seconds=_int(env, "TASKPOD_GIT_TOKEN_REFRESH_SECONDS", 2700),
            reconcile_interval_seconds=_int(env, "TASKPOD_RECONCILE_INTERVAL_SECONDS", 5),
            git_author_name=env.get("TASKPOD_GIT_AUTHOR_NAME", "Taskpod") or "Taskpod",
            git_author_email=env.get("TASKPOD_GIT_AUTHOR_EMAIL", "taskpod@users.noreply.github.com")
            or "taskpod@users.noreply.github.com",
            session_secret=env.get("TASKPOD_SESSION_SECRET", ""),
            auth_mode=auth_mode,
            cookie_secure=_bool(env, "TASKPOD_COOKIE_SECURE", True),
            local_admin_password=env.get("TASKPOD_LOCAL_ADMIN_PASSWORD", ""),
            allowed_email_domains=tuple(
                d.strip().lower() for d in env.get("TASKPOD_ALLOWED_EMAIL_DOMAINS", "").split(",") if d.strip()
            ),
            run_worker=_bool(env, "TASKPOD_RUN_WORKER", True),
            oidc_issuer=env.get("TASKPOD_OIDC_ISSUER", "").rstrip("/"),
            oidc_client_id=env.get("TASKPOD_OIDC_CLIENT_ID", ""),
            oidc_client_secret=env.get("TASKPOD_OIDC_CLIENT_SECRET", ""),
            public_url=env.get("TASKPOD_PUBLIC_URL", "").rstrip("/"),
            notify_allow_private_hosts=_bool(env, "TASKPOD_NOTIFY_ALLOW_PRIVATE_HOSTS", False),
            intake_label=env.get("TASKPOD_INTAKE_LABEL", "").strip(),
            intake_poll_seconds=_int(env, "TASKPOD_INTAKE_POLL_SECONDS", 60, minimum=15),
            jira_url=_jira_url(env.get("TASKPOD_JIRA_URL", "")),
            jira_email=env.get("TASKPOD_JIRA_EMAIL", "").strip(),
            jira_api_token=env.get("TASKPOD_JIRA_API_TOKEN", "").strip(),
            jira_label=env.get("TASKPOD_JIRA_LABEL", "").strip() or "taskpod",
            jira_projects=_jira_projects(_json_object(env, "TASKPOD_JIRA_PROJECTS")),
            sandbox_resources=_resources(_json_object(env, "TASKPOD_SANDBOX_RESOURCES")),
            sandbox_env=_env_vars(_json_object(env, "TASKPOD_SANDBOX_ENV"), "TASKPOD_SANDBOX_ENV"),
            setup_timeout_seconds=_int(env, "TASKPOD_SETUP_TIMEOUT_SECONDS", 900, minimum=30),
            sandbox_repo_images=_repo_images(_json_object(env, "TASKPOD_SANDBOX_REPO_IMAGES")),
            sandbox_repo_env={
                repo: _env_vars(repo_vars, f"TASKPOD_SANDBOX_REPO_ENV[{repo}]")
                for repo, repo_vars in _json_object(env, "TASKPOD_SANDBOX_REPO_ENV").items()
            },
            branch_retention_days=_int(env, "TASKPOD_BRANCH_RETENTION_DAYS", 7),
            event_retention_days=_int(env, "TASKPOD_EVENT_RETENTION_DAYS", 30, minimum=0),
            needs_input_days=_int(env, "TASKPOD_NEEDS_INPUT_DAYS", 14),
            housekeeping_interval_seconds=_int(env, "TASKPOD_HOUSEKEEPING_INTERVAL_SECONDS", 300),
            plan_limit_retry_seconds=_int(env, "TASKPOD_PLAN_LIMIT_RETRY_SECONDS", 3600),
            plan_limit_max_resumes=_int(env, "TASKPOD_PLAN_LIMIT_MAX_RESUMES", 6, minimum=0),
            timeout_max_resumes=_int(env, "TASKPOD_TIMEOUT_MAX_RESUMES", 1, minimum=0),
        )

    # Git hosts ignore case in repository names, so every lookup by name does too.

    def allowed_by(self, repo: str) -> str | None:
        """The git.allowedRepos entry that allows `repo`."""
        return next((p for p in self.allowed_repos if fnmatch.fnmatchcase(repo.lower(), p.lower())), None)

    def repo_allowed(self, repo: str) -> bool:
        return self.allowed_by(repo) is not None

    def pipeline_for(self, repo: str) -> str:
        return _by_repo(self.repo_pipelines, repo) or self.pipeline_default

    def release_for(self, repo: str) -> ReleaseConfig | None:
        return _by_repo(self.repo_releases, repo)

    def sandbox_env_for(self, repo: str) -> dict[str, str]:
        """Extra env for a task pod: sandbox.env, with sandbox.repoEnv of that repo on top."""
        return {**self.sandbox_env, **(_by_repo(self.sandbox_repo_env, repo) or {})}

    def image_for(self, repo: str, pipeline: str) -> str:
        """The task pod image: sandbox.repoImages of the repository, else the pipeline's image."""
        found = _by_repo(self.sandbox_repo_images, repo)
        if found:
            return found
        if pipeline == "wavework":
            return self.runner_image_wavework
        if pipeline in self.factories:
            return self.factories[pipeline].image or self.runner_image
        return self.runner_image

    def timeout_for(self, pipeline: str) -> int:
        if pipeline == "scope":
            return self.scope_timeout_seconds
        if pipeline == "wavework":
            return self.wavework_timeout_seconds
        if pipeline in self.factories:
            return self.factories[pipeline].timeout_seconds or self.task_timeout_seconds
        return self.task_timeout_seconds

    def max_parallel_for(self, pipeline: str) -> int | None:
        """The per-user limit of running tasks of this pipeline, on top of max_parallel_per_user."""
        if pipeline == "wavework":
            return self.wavework_max_parallel_per_user
        factory = self.factories.get(pipeline)
        return factory.max_parallel_per_user or None if factory else None

    @property
    def pipelines(self) -> tuple[str, ...]:
        return (*PIPELINES, *self.factories)

    def require_web(self) -> None:
        """Settings the web app needs on top of the reconcile loop."""
        if len(self.session_secret) < 32:
            raise ConfigError("TASKPOD_SESSION_SECRET must be at least 32 characters")
        if self.auth_mode == "oidc" and not (self.oidc_issuer and self.oidc_client_id and self.oidc_client_secret):
            raise ConfigError("auth mode oidc needs TASKPOD_OIDC_ISSUER, TASKPOD_OIDC_CLIENT_ID and "
                              "TASKPOD_OIDC_CLIENT_SECRET")

    @property
    def credential_kind(self) -> str:
        """What a user saves: a Claude subscription token or an Anthropic API key."""
        return "api_key" if self.model_auth == "api_key" else "token"

    @property
    def max_timeout_seconds(self) -> int:
        return max(self.task_timeout_seconds, self.wavework_timeout_seconds,
                   *(self.timeout_for(name) for name in self.factories))


def _by_repo(values: Mapping, repo: str):
    """The value of a per-repository setting: the exact name, else one that differs only in case."""
    return values.get(repo) or next((v for r, v in values.items() if r.lower() == repo.lower()), None)


def pull_secret_names(value: str) -> list[str]:
    """TASKPOD_IMAGE_PULL_SECRETS: comma-separated Secret names, set by the chart from image.pullSecrets."""
    return [n.strip() for n in value.split(",") if n.strip()]
