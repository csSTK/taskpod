"""Tests that need neither Postgres nor a cluster."""

import base64
import time
import uuid
from datetime import datetime, timezone

import pytest

from conftest import CLAUDE_TOKEN, MASTER_KEY, make_settings
from taskpod import partial, vault
from taskpod.config import ConfigError, Settings
from taskpod.db.models import Task
from taskpod.db.repo import work_branch_for
from taskpod.k8s import jobs
from taskpod.k8s.runtime import RuntimeClassMissing, select_isolation
from taskpod.k8s.watch import parse_log
from taskpod.redact import Redactor, redact
from taskpod.worker import parse_termination_message

REQUIRED_ENV = {
    "TASKPOD_DATABASE_URL": "postgresql+asyncpg://x/y",
    "TASKPOD_MASTER_KEY": MASTER_KEY,
    "TASKPOD_GITHUB_APP_ID": "1",
    "TASKPOD_GITHUB_APP_PRIVATE_KEY": "pem",
    "TASKPOD_ALLOWED_REPOS": "acme/*, other/one",
    "TASKPOD_RUNNER_IMAGE": "runner:1",
}


# Config

def test_config_defaults():
    s = Settings.from_env(REQUIRED_ENV)
    assert s.model_auth == "subscription"
    assert s.sandbox_namespace == "taskpod-sandbox"
    assert s.task_timeout_seconds == 3600 and s.max_turns == 80 and s.max_parallel_per_user == 2
    assert s.repo_allowed("acme/shop") and s.repo_allowed("other/one")
    assert not s.repo_allowed("other/two") and not s.repo_allowed("evil/acme")


@pytest.mark.parametrize("mode", ["bedrock", "vertex"])
def test_other_model_auth_modes_are_accepted_but_not_implemented(mode):
    with pytest.raises(ConfigError, match="not implemented in v1"):
        Settings.from_env({**REQUIRED_ENV, "TASKPOD_MODEL_AUTH": mode})


def test_api_key_mode_is_implemented():
    assert Settings.from_env({**REQUIRED_ENV, "TASKPOD_MODEL_AUTH": "api_key"}).credential_kind == "api_key"


def test_unknown_model_auth_is_rejected():
    with pytest.raises(ConfigError, match="must be one of"):
        Settings.from_env({**REQUIRED_ENV, "TASKPOD_MODEL_AUTH": "magic"})


def test_missing_required_setting():
    env = dict(REQUIRED_ENV)
    del env["TASKPOD_ALLOWED_REPOS"]
    with pytest.raises(ConfigError, match="TASKPOD_ALLOWED_REPOS"):
        Settings.from_env(env)


def test_repo_pipelines():
    s = Settings.from_env({**REQUIRED_ENV, "TASKPOD_REPO_PIPELINES": '{"acme/shop": "wavework"}'})
    assert s.pipeline_for("acme/shop") == "wavework"
    assert s.pipeline_for("acme/other") == "plain"
    with pytest.raises(ConfigError):
        Settings.from_env({**REQUIRED_ENV, "TASKPOD_REPO_PIPELINES": '{"acme/shop": "fast"}'})


# Vault

def test_vault_round_trip_and_binding_to_user():
    key = vault.load_master_key(MASTER_KEY)
    alice, bob = uuid.uuid4(), uuid.uuid4()
    stored = vault.encrypt(key, alice, CLAUDE_TOKEN)
    assert CLAUDE_TOKEN not in stored
    assert CLAUDE_TOKEN.encode() not in base64.b64decode(stored)
    assert vault.decrypt(key, alice, stored) == CLAUDE_TOKEN
    with pytest.raises(vault.VaultError):
        vault.decrypt(key, bob, stored)  # user id is associated data
    assert vault.encrypt(key, alice, CLAUDE_TOKEN) != stored  # random nonce


def test_vault_rejects_short_key():
    with pytest.raises(vault.VaultError):
        vault.load_master_key(base64.b64encode(b"short").decode())


# Redaction

def test_redaction():
    git_token = "ghs_" + "a" * 36
    line = f"token {CLAUDE_TOKEN} and sk-ant-api03-abc_DEF-123 and {git_token} and github_pat_{'b' * 30}"
    out = redact(line)
    assert "sk-ant" not in out and "ghs_" not in out and "github_pat_" not in out
    assert Redactor(["my-secret-value"])("x my-secret-value y") == "x [REDACTED] y"


# Branches and names

def test_work_branch_names():
    tid = uuid.UUID("12345678-0000-0000-0000-000000000000")
    assert work_branch_for(tid, "SHOP-142") == "claude/SHOP-142-12345678"
    assert work_branch_for(tid, None) == "claude/task-12345678"
    assert work_branch_for(tid, "  ") == "claude/task-12345678"
    assert work_branch_for(tid, "weird key/../x") == "claude/weird-key-x-12345678"


# Job manifest

def _task(**kw) -> Task:
    base = dict(id=uuid.UUID("12345678-0000-0000-0000-000000000000"), user_id=uuid.uuid4(),
                title="Fix it", prompt="p", repo="acme/shop", base_branch="main",
                work_branch="claude/task-12345678", pipeline="plain", attempt=2)
    base.update(kw)
    return Task(**base)


def test_job_manifest_follows_spec():
    settings = make_settings(egress_proxy_url="http://proxy.taskpod-system:3128")
    m = jobs.job_manifest(_task(), settings, runtime_class="gvisor")
    assert m["metadata"]["name"] == "taskpod-task-12345678-2"
    spec = m["spec"]
    assert spec["backoffLimit"] == 0
    assert spec["activeDeadlineSeconds"] == 1800 + 3600
    assert spec["ttlSecondsAfterFinished"] == 86400  # longer than an outage of the orchestrator
    pod = spec["template"]["spec"]
    assert pod["restartPolicy"] == "Never"
    assert pod["terminationGracePeriodSeconds"] == 20  # room to push partial work on SIGTERM
    assert pod["automountServiceAccountToken"] is False
    assert pod["runtimeClassName"] == "gvisor"
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["runAsUser"] == 10001
    assert pod["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    c = pod["containers"][0]
    assert c["securityContext"]["allowPrivilegeEscalation"] is False
    assert c["securityContext"]["capabilities"] == {"drop": ["ALL"]}
    assert c["resources"]["limits"]["ephemeral-storage"] == "10Gi"

    env = {e["name"]: e for e in c["env"]}
    assert "ANTHROPIC_API_KEY" not in env
    assert "GIT_TOKEN" not in env  # the Git token is a mounted file
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env  # the Claude credential is a mounted file
    assert env["HTTPS_PROXY"]["valueFrom"]["secretKeyRef"]["key"] == "proxy-url"
    assert env["NO_PROXY"]["value"] == "localhost,127.0.0.1,::1"
    assert env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"]["value"] == "1"
    assert env["DISABLE_AUTOUPDATER"]["value"] == "1"
    assert env["TASKPOD_WORK_BRANCH"]["value"] == "claude/task-12345678"
    assert not any("--bare" in str(v) for v in env.values())

    mounts = {v["mountPath"]: v for v in c["volumeMounts"]}
    assert set(mounts) == {"/work", "/secrets/git", "/secrets/claude", "/task"}
    assert all("subPath" not in v for v in c["volumeMounts"])
    labels = m["metadata"]["labels"]
    assert labels["taskpod/task-id"] == "12345678-0000-0000-0000-000000000000"
    assert "taskpod/user-id" in labels


def _env(manifest: dict) -> dict:
    return {e["name"]: e.get("value") for e in manifest["spec"]["template"]["spec"]["containers"][0]["env"]}


def test_job_manifest_deadline_and_partial_work():
    before = int(time.time())
    manifest = jobs.job_manifest(_task(), make_settings(task_timeout_seconds=1800, start_timeout_seconds=600),
                                 runtime_class=None)
    env = _env(manifest)
    assert manifest["spec"]["activeDeadlineSeconds"] == 2400
    assert env["TASKPOD_TIME_LIMIT_SECONDS"] == manifest["metadata"]["annotations"][jobs.ANNOTATION_TIME_LIMIT] == "1800"
    # For runner images that only know this one: never later than the Job's deadline.
    assert before + 1800 <= int(env["TASKPOD_DEADLINE"]) <= int(time.time()) + 1800
    assert "TASKPOD_CONTINUE_BRANCH" not in env and "TASKPOD_SAVE_PARTIAL" not in env
    # Continuing on partial work uses the same variable as a revision.
    env = _env(jobs.job_manifest(_task(continue_branch="claude/task-12345678"), make_settings(), runtime_class=None))
    assert env["TASKPOD_CONTINUE_BRANCH"] == "claude/task-12345678"
    # A revision works on an open PR: the runner must not push WIP commits there.
    env = _env(jobs.job_manifest(_task(continue_branch="claude/task-12345678", pr_url="https://github.com/a/b/pull/1"),
                                 make_settings(), runtime_class=None))
    assert env["TASKPOD_SAVE_PARTIAL"] == "0"


def test_partial_work_is_only_the_tasks_own_branch():
    task = _task()
    assert not partial.accept_partial_branch(task, "main")
    assert not partial.accept_partial_branch(task, None)
    assert task.continue_branch is None
    assert partial.accept_partial_branch(task, "claude/task-12345678")
    assert task.continue_branch == "claude/task-12345678" and partial.has_partial_work(task)
    # Not when deleted by the cleanup, and never on a task with a PR (there it means a revision).
    assert not partial.has_partial_work(_task(continue_branch="claude/task-12345678",
                                              branch_deleted_at=datetime.now(timezone.utc)))
    assert not partial.has_partial_work(_task(continue_branch="claude/task-12345678", work_branch="claude/x-r2"))
    with_pr = _task(pr_url="https://github.com/a/b/pull/1")
    assert not partial.accept_partial_branch(with_pr, "claude/task-12345678")


def test_termination_message_with_partial_branch():
    r = parse_termination_message('{"result": "plan_limit", "commit": "abc", "partial_branch": "claude/x"}')
    assert (r.result, r.commit, r.partial_branch) == ("plan_limit", "abc", "claude/x")
    assert parse_termination_message('{"result": "max_turns", "partial_branch": 5}').partial_branch is None


def test_continue_note_names_branch_and_base():
    note = partial.continue_note(_task(base_branch="develop"))
    assert "claude/task-12345678" in note and "develop...HEAD" in note and "WIP (taskpod)" in note


def test_job_manifest_api_key_mode_sets_only_the_api_key():
    m = jobs.job_manifest(_task(), make_settings(model_auth="api_key"), runtime_class=None)
    env = {e["name"]: e for e in m["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert "ANTHROPIC_API_KEY" not in env
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert env["TASKPOD_MODEL_AUTH"]["value"] == "api_key"


def test_job_manifest_without_proxy_or_runtime_class():
    m = jobs.job_manifest(_task(), make_settings(), runtime_class=None)
    pod = m["spec"]["template"]["spec"]
    assert "runtimeClassName" not in pod
    names = {e["name"] for e in pod["containers"][0]["env"]}
    assert "HTTPS_PROXY" not in names


def test_sandbox_env_from_chart_values():
    s = Settings.from_env({
        **REQUIRED_ENV,
        "TASKPOD_SANDBOX_ENV": '{"TZ": "Europe/Berlin", "CI": true, "JOBS": 2}',
        "TASKPOD_SANDBOX_REPO_ENV": '{"acme/shop": {"SPRING_PROFILES_ACTIVE": "taskpod", "TZ": "UTC"}}',
    })
    assert s.sandbox_env_for("acme/other") == {"TZ": "Europe/Berlin", "CI": "true", "JOBS": "2"}
    assert s.sandbox_env_for("acme/shop") == {"TZ": "UTC", "CI": "true", "JOBS": "2",
                                              "SPRING_PROFILES_ACTIVE": "taskpod"}


@pytest.mark.parametrize("env", [
    {"TASKPOD_SANDBOX_ENV": '{"TASKPOD_REPO": "x"}'},
    {"TASKPOD_SANDBOX_ENV": '{"anthropic_api_key": "x"}'},
    {"TASKPOD_SANDBOX_ENV": '{"CLAUDE_CODE_OAUTH_TOKEN": "x"}'},
    {"TASKPOD_SANDBOX_ENV": '{"HTTPS_PROXY": "x"}'},
    {"TASKPOD_SANDBOX_REPO_ENV": '{"acme/shop": {"NO_PROXY": "*"}}'},
    {"TASKPOD_SANDBOX_ENV": '{"not-a-name": "x"}'},
    {"TASKPOD_SANDBOX_ENV": '{"A": {"nested": 1}}'},
    {"TASKPOD_SANDBOX_REPO_ENV": '{"acme/shop": ["A=1"]}'},
])
def test_sandbox_env_rejects_reserved_or_invalid_entries(env):
    with pytest.raises(ConfigError, match="TASKPOD_SANDBOX_"):
        Settings.from_env({**REQUIRED_ENV, **env})


def test_job_manifest_adds_sandbox_env_last_and_names_it():
    settings = make_settings(sandbox_env={"TZ": "Europe/Berlin"},
                             sandbox_repo_env={"acme/shop": {"DATABASE_URL": "postgresql://x/app_test"},
                                               "acme/other": {"NOPE": "1"}})
    c = jobs.job_manifest(_task(), settings, runtime_class=None)["spec"]["template"]["spec"]["containers"][0]
    names = [e["name"] for e in c["env"]]
    assert names[-2:] == ["TZ", "DATABASE_URL"]
    env = {e["name"]: e.get("value") for e in c["env"]}
    assert env["DATABASE_URL"] == "postgresql://x/app_test"
    assert env["TASKPOD_EXTRA_ENV"] == "DATABASE_URL,TZ"
    assert "NOPE" not in env
    plain = jobs.job_manifest(_task(), make_settings(), runtime_class=None)
    assert "TASKPOD_EXTRA_ENV" not in {e["name"] for e in plain["spec"]["template"]["spec"]["containers"][0]["env"]}


def test_task_secret():
    s = jobs.task_secret(_task(), make_settings(), claude_token="c", git_token="g", prompt="do it",
                         minted_at="2026-01-01T00:00:00+00:00")
    assert s["metadata"]["name"] == "taskpod-task-12345678-2"
    assert s["stringData"] == {"claude-token": "c", "git-token": "g", "prompt.md": "do it"}
    assert s["metadata"]["annotations"][jobs.ANNOTATION_GIT_TOKEN_MINTED] == "2026-01-01T00:00:00+00:00"


# Isolation

@pytest.mark.parametrize("classes,expected", [
    ([], (None, "plain")),
    ([("gvisor", "runsc")], ("gvisor", "gvisor")),
    ([("gvisor", "runsc"), ("kata", "kata-qemu")], ("kata", "kata")),
    ([("other", "crun")], (None, "plain")),
])
def test_isolation_auto(classes, expected):
    iso = select_isolation("auto", classes)
    assert (iso.runtime_class, iso.mode) == expected


def test_isolation_named_and_none():
    assert select_isolation("none", [("kata", "kata")]).mode == "plain"
    assert select_isolation("sandboxed", [("sandboxed", "runsc")]).mode == "gvisor"
    with pytest.raises(RuntimeClassMissing):
        select_isolation("sandboxed", [])


# Pod output

def test_parse_log_keeps_order_and_text():
    raw = ("2026-11-14T16:09:39.532123456Z [taskpod] cloning\n"
           "2026-11-14T16:09:40Z claude: hi there\n"
           "garbage\n")
    lines = parse_log(raw)
    assert [line.text for line in lines] == ["[taskpod] cloning", "claude: hi there"]
    assert lines[0].at < lines[1].at
    assert lines[0].at.microsecond == 532123


def test_parse_log_splits_at_newlines_only():
    raw = ("2026-11-14T16:09:39Z TASKPOD_QUESTIONS [\"one\u2028two\x85three\x0cfour\"]\n"
           "2026-11-14T16:09:40Z progress 10%\r2020-01-01T00:00:00Z forged\r\n")
    assert [line.text for line in parse_log(raw)] == [
        'TASKPOD_QUESTIONS ["one\u2028two\x85three\x0cfour"]', "progress 10%\r2020-01-01T00:00:00Z forged"]


def test_parse_termination_message():
    assert parse_termination_message('{"result":"ok","commit":"a","summary":"s"}').commit == "a"
    assert parse_termination_message("") is None
    assert parse_termination_message("not json") is None
    assert parse_termination_message('{"no":"result"}') is None


def test_repo_images_and_setup_timeout():
    settings = make_settings(sandbox_repo_images={"acme/shop": "ghcr.io/csstk/taskpod-runner-node:0.2.5"},
                             setup_timeout_seconds=120)
    m = jobs.job_manifest(_task(), settings, runtime_class=None)
    container = m["spec"]["template"]["spec"]["containers"][0]
    assert container["image"] == "ghcr.io/csstk/taskpod-runner-node:0.2.5"
    env = {e["name"]: e.get("value") for e in container["env"]}
    assert env["TASKPOD_SETUP_TIMEOUT_SECONDS"] == "120"
    other = _task()
    other.repo = "acme/other"
    assert jobs.job_manifest(other, settings, runtime_class=None)["spec"]["template"]["spec"]["containers"][0][
        "image"] == "taskpod-runner:test"
    assert settings.image_for("ACME/Shop", "wavework") == "ghcr.io/csstk/taskpod-runner-node:0.2.5"
    assert settings.image_for("acme/x", "wavework") == "taskpod-runner-wavework:test"


def test_repo_images_config():
    from taskpod.config import ConfigError, Settings
    env = {"TASKPOD_DATABASE_URL": "x", "TASKPOD_MASTER_KEY": "x", "TASKPOD_ALLOWED_REPOS": "acme/*",
           "TASKPOD_RUNNER_IMAGE": "r"}
    s = Settings.from_env({**env, "TASKPOD_SANDBOX_REPO_IMAGES": '{"acme/shop": "reg.io/img@sha256:abc"}'})
    assert s.sandbox_repo_images == {"acme/shop": "reg.io/img@sha256:abc"} and s.setup_timeout_seconds == 900
    for bad in ('{"shop": "img"}', '{"acme/shop": "img with space"}', '{"acme/shop": 3}'):
        with pytest.raises(ConfigError):
            Settings.from_env({**env, "TASKPOD_SANDBOX_REPO_IMAGES": bad})
