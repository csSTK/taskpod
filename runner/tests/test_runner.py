"""Runner tests: result mapping on real CLI captures, and the entrypoint inside the runner image.

The entrypoint tests need Docker and the image built as `taskpod-runner:dev`
(or TASKPOD_TEST_RUNNER_IMAGE). `claude` is replaced by fake-claude.sh.
"""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

HERE = Path(__file__).parent
RUNNER = HERE.parent
FIXTURES = HERE / "fixtures"
IMAGE = os.environ.get("TASKPOD_TEST_RUNNER_IMAGE", "taskpod-runner:dev")
# "tree" (default): run this checkout's entrypoint.sh, wavework.sh and jq files in the image, so
# the tests cover the working tree without a rebuild. "image": the image's own copies.
SCRIPTS = os.environ.get("TASKPOD_TEST_RUNNER_SCRIPTS", "tree")
LIB_FILES = ("condense.jq", "waves.jq", "result.jq", "resets.jq", "usage.jq", "wavework.sh", "factory.sh", "beads-sync.mjs")


def map_result(fixture: str) -> tuple[str, str]:
    out = subprocess.run(
        ["jq", "-nR", "-r", "-f", str(RUNNER / "result.jq")],
        stdin=(FIXTURES / fixture).open(), capture_output=True, text=True, check=True,
    ).stdout.rstrip("\n")
    code, _, summary = out.partition("\n")
    return code, summary


# Result mapping

def test_ok_capture():
    code, summary = map_result("ok.jsonl")
    assert code == "ok"
    assert "b.txt" in summary


def test_invalid_token_capture():
    assert map_result("invalid_token.jsonl") == (
        "token_rejected", "Failed to authenticate. API Error: 401 OAuth access token is invalid.")


def test_max_turns_capture():
    assert map_result("max_turns.jsonl")[0] == "max_turns"


def test_plan_limit_from_cli_source():
    assert map_result("plan_limit.from-source.jsonl")[0] == "plan_limit"


def resets_at(lines: str) -> str:
    return subprocess.run(["jq", "-nR", "-f", str(RUNNER / "resets.jq")], input=lines,
                          capture_output=True, text=True, check=True).stdout.strip()


def test_plan_limit_reset_time_from_rate_limit_event():
    assert resets_at((FIXTURES / "plan_limit.from-source.jsonl").read_text()) == "1795021200"


def test_plan_limit_reset_time_from_rejected_window_or_old_text():
    windows = {"five_hour": {"utilization": 1.0, "resetsAt": 1795021200, "status": "rejected"},
               "seven_day": {"utilization": 0.3, "resetsAt": 1795500000, "status": "allowed"}}
    event = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "unifiedWindows": windows}}
    assert resets_at(json.dumps(event) + "\n") == "1795021200"
    old = {"type": "result", "is_error": True, "result": "Claude AI usage limit reached|1795021200"}
    assert resets_at(json.dumps(old) + "\n") == "1795021200"


def test_no_reset_time_without_a_rejected_limit():
    assert resets_at((FIXTURES / "ok.jsonl").read_text()) == ""
    text_only = {"type": "result", "is_error": True, "result": "You've hit your usage limit · resets 6pm"}
    assert resets_at("not json\n" + json.dumps(text_only) + "\n") == ""


def test_transient_capacity_429_is_not_plan_limit():
    assert map_result("capacity_429.from-source.jsonl")[0] == "error"


def test_no_result_event_is_error(tmp_path):
    f = tmp_path / "x.jsonl"
    f.write_text('{"type":"system","subtype":"init"}\nnot json at all\n')
    out = subprocess.run(["jq", "-nR", "-r", "-f", str(RUNNER / "result.jq")], stdin=f.open(),
                         capture_output=True, text=True, check=True).stdout
    assert out.startswith("error\n")


def test_condense_produces_readable_lines():
    out = subprocess.run(["jq", "-R", "-r", "-f", str(RUNNER / "condense.jq")],
                         stdin=(FIXTURES / "ok.jsonl").open(), capture_output=True, text=True, check=True).stdout
    assert "claude: session started" in out
    assert "tool: " in out
    assert "claude: finished (success" in out


def usage(lines: str) -> dict:
    return json.loads(subprocess.run(["jq", "-nR", "-c", "-f", str(RUNNER / "usage.jq")], input=lines,
                                     capture_output=True, text=True, check=True).stdout)


def test_usage_from_the_result_event():
    # modelUsage covers the main loop and sub-agents; the result's own `usage` (main loop only) is not used.
    assert usage((FIXTURES / "usage.from-source.jsonl").read_text()) == {
        "sessions": 1, "turns": 3, "peak_turns": 3, "input_tokens": 18, "output_tokens": 210,
        "cache_read_tokens": 48000, "cache_creation_tokens": 6200, "cost_usd": 1.23456789,
        "models": ["claude-opus-4-6", "claude-haiku-4-5"], "claude_ms": 93000}


def test_usage_without_a_result_is_estimated_from_the_messages():
    # A session stopped before its result: each message id counts once (the last copy), sub-agent
    # calls add tokens but no turns, there is no cost.
    lines = [line for line in (FIXTURES / "usage.from-source.jsonl").read_text().splitlines()
             if '"type":"result"' not in line]
    assert usage("\n".join(lines) + "\nnot json\n") == {
        "sessions": 1, "turns": 2, "peak_turns": 2, "input_tokens": 18, "output_tokens": 210,
        "cache_read_tokens": 48000, "cache_creation_tokens": 6200, "cost_usd": None,
        "models": ["claude-haiku-4-5", "claude-opus-4-6"], "claude_ms": 0, "partial": True}


def test_usage_of_a_real_capture_without_model_usage():
    # The kept captures had their usage figures removed (DECISIONS.md); the turns and cost of the
    # result event still count, the tokens come from the messages.
    u = usage((FIXTURES / "ok.jsonl").read_text())
    assert (u["turns"], u["cost_usd"], u["partial"]) == (2, 0.0025126700000000003, True)
    assert u["output_tokens"] == 19 and u["models"] == ["claude-haiku-5-5"]
    assert usage("") == {"sessions": 1, "turns": 0, "peak_turns": 0, "input_tokens": 0, "output_tokens": 0,
                         "cache_read_tokens": 0, "cache_creation_tokens": 0, "cost_usd": None,
                         "models": [], "claude_ms": 0, "partial": True}


# Entrypoint in the image

def _docker_ok() -> bool:
    if not shutil.which("docker"):
        return False
    return subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode == 0


needs_image = pytest.mark.skipif(not _docker_ok(), reason=f"docker image {IMAGE} not available")


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def run_entrypoint(sandbox: Path, mode: str, *, extra_env=None, command=None, secrets_writable=False,
                   image=IMAGE, fake_claude="fake-claude.sh", fake_bd=None, stop_when_started=False,
                   volumes=()):
    """Runs the image like a Job would. `stop_when_started`: once the fake claude runs, stop the
    container as the kubelet stops a pod: SIGTERM, then SIGKILL after a 20 s grace period."""
    env = {
        "TASKPOD_TASK_ID": "11111111-2222-3333-4444-555555555555",
        "TASKPOD_REPO": "acme/shop",
        "TASKPOD_GIT_HOST": "github.com",
        "TASKPOD_GIT_REMOTE_URL": "file:///remote/repo.git",
        "TASKPOD_BASE_BRANCH": "main",
        "TASKPOD_WORK_BRANCH": "claude/task-11111111",
        "TASKPOD_TITLE": "Add hello to README",
        "TASKPOD_MAX_TURNS": "7",
        "TASKPOD_TERMINATION_LOG": "/out/termination-log",
        "FAKE_CLAUDE_MODE": mode,
        "PATH": "/fake:/usr/local/bin:/usr/bin:/bin",
        # The bind-mounted remote belongs to the host user. git only honours safe.directory from
        # protected config, and strips GIT_CONFIG_COUNT for the local clone's upload-pack, so it
        # goes into a real global config file.
        "GIT_CONFIG_GLOBAL": "/out/gitconfig",
        **(extra_env or {}),
    }
    gitconfig = sandbox / "out" / "gitconfig"
    if not gitconfig.exists():
        gitconfig.write_text("[safe]\n\tdirectory = *\n")
        gitconfig.chmod(0o666)
    args = ["docker", "run", "--rm",
            "-v", f"{sandbox / 'remote'}:/remote",
            "-v", f"{sandbox / 'out'}:/out",
            "-v", f"{sandbox / 'task'}:/task:ro",
            "-v", f"{sandbox / 'secrets'}:/secrets/git" + ("" if secrets_writable else ":ro"),
            "-v", f"{sandbox / 'claude-secrets'}:/secrets/claude:ro",
            "-v", f"{FIXTURES}:/fixtures:ro",
            "-v", f"{HERE / fake_claude}:/fake/claude:ro"]
    if fake_bd:
        args += ["-v", f"{HERE / fake_bd}:/fake/bd:ro"]
    for volume in volumes:
        args += ["-v", volume]
    if SCRIPTS == "tree":
        entrypoint = sandbox / "entrypoint.sh"  # executable, as the image installs it
        shutil.copyfile(RUNNER / "entrypoint.sh", entrypoint)
        entrypoint.chmod(0o755)
        args += ["-v", f"{entrypoint}:/entrypoint.sh:ro"]
        args += [x for f in LIB_FILES for x in ("-v", f"{RUNNER / f}:/usr/local/lib/taskpod/{f}:ro")]
    for k, v in env.items():
        args += ["-e", f"{k}={v}"]
    name = f"taskpod-test-{os.getpid()}-{time.monotonic_ns()}"
    args[3:3] = ["--name", name]
    if command:
        args += ["--entrypoint", "bash", image, "-c", command]
    else:
        args.append(image)
    if stop_when_started:
        started = sandbox / "out" / "claude-started"
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as running:
            deadline = time.monotonic() + 60
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.5)
            subprocess.run(["docker", "stop", "-t", "20", name], capture_output=True, timeout=60)
            stdout, stderr = running.communicate(timeout=60)
        proc = subprocess.CompletedProcess(args, running.returncode, stdout, stderr)
    else:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=120)
    term = sandbox / "out" / "termination-log"
    result = json.loads(term.read_text()) if term.exists() else None
    return proc, result


def remote_branches(sandbox: Path) -> list[str]:
    out = git("--git-dir", str(sandbox / "remote" / "repo.git"), "branch", "--format=%(refname:short)")
    return sorted(out.split())


@needs_image
def test_change_is_committed_and_pushed_to_work_branch_only(sandbox):
    proc, result = run_entrypoint(sandbox, "edit")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert result["result"] == "ok"
    assert "b.txt" in result["summary"]
    assert remote_branches(sandbox) == ["claude/task-11111111", "main"]

    gd = ["--git-dir", str(sandbox / "remote" / "repo.git")]
    assert git(*gd, "rev-parse", "claude/task-11111111") == result["commit"]
    assert git(*gd, "log", "-1", "--format=%s", "main") == "init"  # base branch untouched
    message = git(*gd, "log", "-1", "--format=%B", "claude/task-11111111")
    assert message.startswith("Add hello to README")
    assert "Task: 11111111-2222-3333-4444-555555555555" in message
    assert "hello" in git(*gd, "show", "claude/task-11111111:README.md")

    # Live log lines are condensed, not raw JSON
    assert "[taskpod] cloning acme/shop (main)" in proc.stdout
    assert "claude: session started" in proc.stdout
    assert '{"type"' not in proc.stdout
    # Step markers for the task page (BUILD_SPEC 10.6), in order
    steps = [line.split()[1] for line in proc.stdout.splitlines() if line.startswith("TASKPOD_STEP ")]
    assert steps == ["clone", "claude", "push"]


@needs_image
def test_termination_message_carries_the_usage(sandbox):
    proc, result = run_entrypoint(sandbox, "usage")
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert result["usage"] == {
        "sessions": 1, "turns": 3, "peak_turns": 3, "input_tokens": 18, "output_tokens": 210,
        "cache_read_tokens": 48000, "cache_creation_tokens": 6200, "cost_usd": 1.2346,
        "models": ["claude-haiku-4-5", "claude-opus-4-6"], "claude_ms": 93000}


@needs_image
def test_scope_turn_reads_and_answers_but_never_pushes(sandbox):
    proc, result = run_entrypoint(sandbox, "scope", extra_env={"TASKPOD_PIPELINE": "scope"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert result["result"] == "ok" and "commit" not in result
    line = [x for x in proc.stdout.splitlines() if x.startswith("TASKPOD_SCOPE ")][-1]
    assert json.loads(line.removeprefix("TASKPOD_SCOPE "))["reply"] == "Which `README` section?"
    assert remote_branches(sandbox) == ["main"]  # the stray edit went nowhere
    args = (sandbox / "out" / "claude-args").read_text().split("\0")
    assert args[args.index("--disallowedTools") + 1] == "Edit,Write,NotebookEdit,AskUserQuestion"
    assert args[args.index("-p") + 1] == "Add the line 'hello' to README.md"  # the prompt as is, no task wrapper
    steps = [x.split()[1] for x in proc.stdout.splitlines() if x.startswith("TASKPOD_STEP ")]
    assert steps == ["clone", "answer"]


@needs_image
def test_no_background_commands(sandbox):
    proc, _ = run_entrypoint(sandbox, "noop", command="env; cat /etc/claude-code/managed-settings.json")
    assert "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1" in proc.stdout
    assert all(tool in proc.stdout for tool in ("ScheduleWakeup", "Monitor", "CronCreate"))


@needs_image
def test_throwaway_postgis_database_and_time_zones(sandbox):
    proc, result = run_entrypoint(sandbox, "db")
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert "[taskpod] test database ready: postgresql://taskpod@127.0.0.1:5432/postgres" in proc.stdout
    assert (sandbox / "out" / "db").read_text().split()[-1].startswith("3.")  # PostGIS version
    env = dict(line.split("=", 1) for line in (sandbox / "out" / "claude-env").read_text().splitlines()
               if "=" in line)
    assert env["TASKPOD_POSTGRES_URL"] == "postgresql://taskpod@127.0.0.1:5432/postgres"
    assert env["DATABASE_URL"] == "postgresql://taskpod@127.0.0.1:5432/postgres"
    assert env["TASKPOD_POSTGRES_JDBC_URL"] == "jdbc:postgresql://127.0.0.1:5432/postgres?user=taskpod"
    assert (env["PGHOST"], env["PGPORT"], env["PGUSER"], env["PGDATABASE"]) == (
        "127.0.0.1", "5432", "taskpod", "postgres")
    # Test settings: small WAL, no durability, a cap on temporary files (DECISIONS.md).
    settings = dict(line.split("|") for line in (sandbox / "out" / "db-settings").read_text().split())
    assert settings == {"fsync": "off", "full_page_writes": "off", "max_wal_senders": "0",
                        "max_wal_size": "256MB", "synchronous_commit": "off",
                        "temp_file_limit": "2GB", "wal_level": "minimal"}
    # The agent is told how to reach it, and not to start Docker.
    prompt = (sandbox / "out" / "claude-args").read_text().split("\0")[1]
    assert "127.0.0.1:5432" in prompt and "$TASKPOD_POSTGRES_JDBC_URL" in prompt
    assert "There is no Docker" in prompt and "Testcontainers" in prompt
    proc, _ = run_entrypoint(sandbox, "noop", command="TZ=Europe/Berlin date +%Z")
    assert proc.stdout.strip() in ("CET", "CEST")


@needs_image
def test_installation_env_wins_and_is_named_to_the_agent(sandbox):
    # sandbox.env / sandbox.repoEnv arrive as plain pod env plus TASKPOD_EXTRA_ENV (orchestrator).
    proc, result = run_entrypoint(sandbox, "edit", extra_env={
        "DATABASE_URL": "postgresql://taskpod@127.0.0.1:5432/app_test",
        "SPRING_PROFILES_ACTIVE": "taskpod",
        "TASKPOD_EXTRA_ENV": "DATABASE_URL,SPRING_PROFILES_ACTIVE",
    })
    assert result["result"] == "ok", proc.stdout + proc.stderr
    env = (sandbox / "out" / "claude-env").read_text().splitlines()
    assert "DATABASE_URL=postgresql://taskpod@127.0.0.1:5432/app_test" in env
    prompt = (sandbox / "out" / "claude-args").read_text().split("\0")[1]
    assert "for this repository, usually for its tests: DATABASE_URL, SPRING_PROFILES_ACTIVE." in prompt


@needs_image
def test_maven_and_gradle_get_the_egress_proxy(sandbox):
    proc, result = run_entrypoint(
        sandbox, "edit", extra_env={"HTTPS_PROXY": "http://taskpod-egress-proxy.ns.svc.cluster.local:3128"},
        command="/entrypoint.sh; cat ~/.m2/settings.xml ~/.gradle/gradle.properties")
    assert result["result"] == "ok", proc.stdout + proc.stderr
    out = proc.stdout
    assert out.count("<host>taskpod-egress-proxy.ns.svc.cluster.local</host><port>3128</port>") == 2
    assert "<protocol>https</protocol>" in out and "<nonProxyHosts>localhost|127.0.0.1</nonProxyHosts>" in out
    assert "systemProp.https.proxyHost=taskpod-egress-proxy.ns.svc.cluster.local" in out
    assert "systemProp.http.proxyPort=3128" in out


@needs_image
def test_without_postgres_the_agent_is_told_there_is_none(sandbox):
    # A custom image without PostgreSQL: no database variables, and the note says so.
    proc, result = run_entrypoint(
        sandbox, "edit",
        command="mkdir -p /tmp/nopg && export PATH=/fake:$PATH && "
                "sed 's#/usr/lib/postgresql/16/bin#/tmp/nopg#' /entrypoint.sh > /tmp/e.sh && bash /tmp/e.sh")
    assert result["result"] == "ok", proc.stdout + proc.stderr
    env = (sandbox / "out" / "claude-env").read_text()
    assert "DATABASE_URL" not in env and "TASKPOD_POSTGRES_URL" not in env
    prompt = (sandbox / "out" / "claude-args").read_text().split("\0")[1]
    assert "There is no Docker" in prompt and "127.0.0.1:5432" not in prompt


@needs_image
def test_claude_invocation(sandbox):
    run_entrypoint(sandbox, "edit")
    args = (sandbox / "out" / "claude-args").read_text().split("\0")[:-1]
    assert args[0] == "-p"
    assert "Add the line 'hello' to README.md" in args[1]
    assert "Do not run `git push`" in args[1]
    assert args[2:] == ["--output-format", "stream-json", "--verbose", "--max-turns", "7",
                        "--dangerously-skip-permissions"]
    assert "--bare" not in args
    env = (sandbox / "out" / "claude-env").read_text()
    assert "ANTHROPIC_API_KEY" not in env
    assert "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1" in env
    assert "DISABLE_AUTOUPDATER=1" in env


@needs_image
def test_agent_commit_is_kept(sandbox):
    proc, result = run_entrypoint(sandbox, "commit")
    assert result["result"] == "ok", proc.stdout
    assert "claude/task-11111111" in remote_branches(sandbox)


@needs_image
def test_no_changes(sandbox):
    proc, result = run_entrypoint(sandbox, "noop")
    assert proc.returncode != 0
    assert result["result"] == "no_changes"
    assert remote_branches(sandbox) == ["main"]


@needs_image
def test_token_rejected(sandbox):
    proc, result = run_entrypoint(sandbox, "bad_token")
    assert result["result"] == "token_rejected"
    assert "resets_at" not in result
    assert remote_branches(sandbox) == ["main"]
    # The raw final events are kept in the task log as a sample for the result mapping.
    events = [line for line in proc.stdout.splitlines() if line.startswith("[taskpod] claude event: ")]
    assert any('"api_error_status":401' in line and '"type":"result"' in line for line in events)
    assert all('"type":"assistant"' not in line for line in events)


WORK = "claude/task-11111111"


def remote_git(sandbox: Path, *args) -> str:
    return git("--git-dir", str(sandbox / "remote" / "repo.git"), *args)


@needs_image
def test_max_turns_pushes_partial_work_to_the_work_branch(sandbox):
    proc, result = run_entrypoint(sandbox, "max_turns")
    assert result["result"] == "max_turns"
    assert result["partial_branch"] == WORK
    assert remote_branches(sandbox) == [WORK, "main"]
    assert remote_git(sandbox, "rev-parse", WORK) == result["commit"]
    message = remote_git(sandbox, "log", "-1", "--format=%B", WORK)
    assert message.startswith("WIP (taskpod): Add hello to README")
    assert "(max_turns)" in message and "Task: 11111111-2222-3333-4444-555555555555" in message
    assert "half" in remote_git(sandbox, "show", f"{WORK}:README.md")
    assert remote_git(sandbox, "log", "-1", "--format=%s", "main") == "init"  # base branch untouched
    assert f"partial work pushed to {WORK}" in proc.stdout
    assert result["usage"]["turns"] == 2 and result["usage"]["partial"] is True


@needs_image
def test_plan_limit(sandbox):
    proc, result = run_entrypoint(sandbox, "plan")
    assert result["result"] == "plan_limit"
    assert result["resets_at"] == 1795021200
    assert "plan limit resets at 2026-11-18 17:00 UTC" in proc.stdout
    # Nothing was changed, so there is no partial work to push.
    assert "partial_branch" not in result
    assert remote_branches(sandbox) == ["main"]
    assert "no new partial work to save" in proc.stdout


@needs_image
def test_time_limit_stops_the_agent_and_saves_its_work(sandbox):
    # The runner stops the agent TASKPOD_SAVE_RESERVE_SECONDS (default 120) before the deadline:
    # here 20 s after the start, so the fake agent has written its files by then.
    started = time.monotonic()
    proc, result = run_entrypoint(sandbox, "slow", extra_env={"TASKPOD_DEADLINE": str(int(time.time()) + 140)})
    assert time.monotonic() - started < 60, proc.stdout
    assert result["result"] == "timeout", proc.stdout + proc.stderr
    assert result.get("partial_branch") == WORK, proc.stdout
    assert remote_git(sandbox, "show", f"{WORK}:new-file.txt") == "new"
    assert "time limit is near" in proc.stdout


@needs_image
def test_time_limit_counts_from_the_runners_start(sandbox):
    # The pod started late: TASKPOD_DEADLINE, counted from the Job's creation, has passed already.
    started = time.monotonic()
    proc, result = run_entrypoint(sandbox, "slow", extra_env={"TASKPOD_DEADLINE": str(int(time.time()) - 60),
                                                              "TASKPOD_TIME_LIMIT_SECONDS": "140"})
    assert 15 < time.monotonic() - started < 60, proc.stdout
    assert result["result"] == "timeout", proc.stdout + proc.stderr
    assert result.get("partial_branch") == WORK, proc.stdout


@needs_image
def test_sigterm_saves_partial_work_within_the_grace_period(sandbox):
    proc, result = run_entrypoint(sandbox, "slow", stop_when_started=True)
    assert proc.returncode == 1, proc.stdout + proc.stderr  # finished itself, not killed (137)
    assert result["result"] == "error" and "SIGTERM" in result["summary"]
    assert result["partial_branch"] == WORK
    assert remote_git(sandbox, "rev-parse", WORK) == result["commit"]
    assert "half done" in remote_git(sandbox, "show", f"{WORK}:README.md")
    assert "(stopped)" in remote_git(sandbox, "log", "-1", "--format=%B", WORK)
    # The session in progress had no result yet: its figures are estimated.
    assert result["usage"]["sessions"] == 1 and result["usage"]["partial"] is True


@needs_image
def test_continued_run_builds_on_the_partial_work(sandbox):
    # "Run again" (or the plan limit resume) continues on the work branch: TASKPOD_CONTINUE_BRANCH.
    _, first = run_entrypoint(sandbox, "max_turns")
    proc, result = run_entrypoint(sandbox, "edit", extra_env={"TASKPOD_CONTINUE_BRANCH": WORK})
    assert result["result"] == "ok", proc.stdout
    assert remote_git(sandbox, "rev-parse", f"{WORK}~1") == first["commit"]  # a fast-forward on top
    readme = remote_git(sandbox, "show", f"{WORK}:README.md")
    assert "half" in readme and "hello" in readme
    assert "partial_branch" not in result


@needs_image
def test_no_partial_work_on_a_revision(sandbox):
    # A revision works on an open PR's branch: no WIP commits there.
    proc, result = run_entrypoint(sandbox, "max_turns", extra_env={"TASKPOD_SAVE_PARTIAL": "0"})
    assert result["result"] == "max_turns" and "partial_branch" not in result
    assert remote_branches(sandbox) == ["main"]
    assert "not saving partial work" in proc.stdout


@needs_image
def test_continued_run_that_fails_again_adds_its_work_on_top(sandbox):
    _, first = run_entrypoint(sandbox, "max_turns")
    _, second = run_entrypoint(sandbox, "max_turns", extra_env={"TASKPOD_CONTINUE_BRANCH": WORK})
    assert second["result"] == "max_turns" and second["partial_branch"] == WORK
    assert remote_git(sandbox, "rev-parse", f"{WORK}~1") == first["commit"]
    assert remote_git(sandbox, "rev-parse", WORK) == second["commit"]


@needs_image
def test_crash_without_output_is_error(sandbox):
    _, result = run_entrypoint(sandbox, "crash")
    assert result["result"] == "error"


@needs_image
def test_clone_failed(sandbox):
    _, result = run_entrypoint(sandbox, "edit", extra_env={"TASKPOD_BASE_BRANCH": "does-not-exist"})
    assert result["result"] == "clone_failed"


@needs_image
def test_push_failed(sandbox):
    hook = sandbox / "remote" / "repo.git" / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho rejected >&2\nexit 1\n")
    hook.chmod(0o777)
    _, result = run_entrypoint(sandbox, "edit")
    assert result["result"] == "push_failed"
    assert result["commit"]


@needs_image
def test_push_failed_names_the_missing_workflows_permission(sandbox):
    hook = sandbox / "remote" / "repo.git" / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'refusing to allow a GitHub App to create or update workflow "
                    "`.github/workflows/ci.yml` without `workflows` permission' >&2\nexit 1\n")
    hook.chmod(0o777)
    _, result = run_entrypoint(sandbox, "edit")
    assert result["result"] == "push_failed"
    assert result["summary"].startswith(f"git push of {WORK} failed: pre-receive hook declined.")
    assert "Workflows: read and write permission" in result["summary"]


@needs_image
@pytest.mark.parametrize("mode, code", [("nested", "ok"), ("nested_max_turns", "max_turns")])
def test_git_repositories_inside_the_tree_do_not_lose_the_work(sandbox, mode, code):
    proc, result = run_entrypoint(sandbox, mode)
    assert result["result"] == code, proc.stdout + proc.stderr
    files = remote_git(sandbox, "ls-tree", "-r", "--name-only", WORK).splitlines()
    assert files == ["README.md", "demo/app.txt", "demo/inner/lib.txt", "sp ace/f.txt"]
    assert "hello" in remote_git(sandbox, "show", f"{WORK}:README.md")
    assert "leaving out reference/" in proc.stdout


@needs_image
def test_commits_pushed_during_a_revision_are_merged(sandbox):
    push_earlier_work(sandbox)
    proc, result = run_entrypoint(sandbox, "moved", extra_env={"TASKPOD_CONTINUE_BRANCH": WORK,
                                                               "TASKPOD_SAVE_PARTIAL": "0"})
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert remote_git(sandbox, "rev-parse", WORK) == result["commit"]
    assert remote_git(sandbox, "ls-tree", "-r", "--name-only", WORK).splitlines() == [
        "README.md", "earlier.txt", "review.txt"]
    assert "hello" in remote_git(sandbox, "show", f"{WORK}:README.md")


@needs_image
def test_conflicting_push_during_a_revision_saves_the_work_elsewhere(sandbox):
    push_earlier_work(sandbox)
    proc, result = run_entrypoint(sandbox, "moved_conflict", extra_env={"TASKPOD_CONTINUE_BRANCH": WORK,
                                                                        "TASKPOD_SAVE_PARTIAL": "0"})
    assert result["result"] == "push_failed" and "partial_branch" not in result, proc.stdout + proc.stderr
    saved = f"{WORK}-saved-{result['commit'][:8]}"
    assert f"The work is saved on the branch {saved}." in result["summary"]
    assert "hello" in remote_git(sandbox, "show", f"{saved}:README.md")
    assert "bye" in remote_git(sandbox, "show", f"{WORK}:README.md")  # the reviewer's commit stays


@needs_image
def test_merge_fix_never_takes_in_commits_pushed_meanwhile(sandbox):
    # Its commit is merged without another approval.
    push_earlier_work(sandbox)
    work = sandbox / "seed-earlier"
    (work / "README.md").write_text("# Test repo\nfrom the PR\n")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "pr", cwd=work)
    git("push", "-q", "origin", WORK, cwd=work)
    push_to_main(sandbox, "README.md", "# Test repo\nfrom main\n")
    for p in (sandbox / "remote").rglob("*"):
        p.chmod(0o777 if p.is_dir() else 0o666)
    proc, result = run_entrypoint(sandbox, "moved_resolve", extra_env=MERGE_ENV)
    assert result["result"] == "push_failed", proc.stdout + proc.stderr
    assert remote_git(sandbox, "log", "-1", "--format=%s", WORK) == "from a reviewer"


@needs_image
def test_refused_workflow_change_keeps_the_rest_of_the_work(sandbox):
    hook = sandbox / "remote" / "repo.git" / "hooks" / "pre-receive"
    hook.write_text("""#!/bin/sh
while read old new ref; do
  if git rev-list "$new" --not --all | while read c; do git ls-tree -r --name-only "$c"; done | grep -q '^.github/workflows/'; then
    echo 'refusing to allow a GitHub App to create or update workflow `ci.yml` without `workflows` permission' >&2; exit 1
  fi
done
""")
    hook.chmod(0o777)
    proc, result = run_entrypoint(sandbox, "workflow")
    assert result["result"] == "push_failed" and result.get("partial_branch") == WORK, proc.stdout + proc.stderr
    assert result["commit"] == remote_git(sandbox, "rev-parse", WORK)
    assert remote_git(sandbox, "ls-tree", "-r", "--name-only", WORK) == "README.md"
    assert "hello" in remote_git(sandbox, "show", f"{WORK}:README.md")
    assert "Continue the task from there." in result["summary"] and "+on: push" in proc.stdout


@needs_image
def test_disk_guard_stops_the_agent_and_saves_its_work(sandbox):
    # A limit the clone and the test database alone exceed: the first measurement stops the agent.
    started = time.monotonic()
    proc, result = run_entrypoint(sandbox, "slow", extra_env={"TASKPOD_DISK_LIMIT_BYTES": "1048576",
                                                              "TASKPOD_DISK_CHECK_SECONDS": "1"})
    assert time.monotonic() - started < 60, proc.stdout
    assert result["result"] == "disk_limit", proc.stdout + proc.stderr
    assert "of the sandbox's 0.0 GiB disk limit" in result["summary"]
    assert result.get("partial_branch") == WORK, proc.stdout
    assert remote_git(sandbox, "show", f"{WORK}:new-file.txt") == "new"
    assert "the sandbox's disk is nearly full" in proc.stdout


@needs_image
@pytest.mark.parametrize("mode", ["hang", "orphan"])
def test_session_that_does_not_exit_after_its_result_is_stopped(sandbox, mode):
    started = time.monotonic()
    proc, result = run_entrypoint(sandbox, mode, extra_env={"TASKPOD_CLAUDE_EXIT_GRACE": "2"})
    assert time.monotonic() - started < 60, "the runner waited for the leftover process"
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert result["result"] == "ok"
    assert remote_branches(sandbox) == ["claude/task-11111111", "main"]
    assert "claude: finished (success" in proc.stdout
    assert ("stopping it" in proc.stdout) == (mode == "hang")


@needs_image
def test_quiet_session_without_a_result_is_not_stopped(sandbox):
    proc, result = run_entrypoint(sandbox, "silent", extra_env={"TASKPOD_CLAUDE_EXIT_GRACE": "2"})
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert "stopping it" not in proc.stdout


@needs_image
def test_long_multibyte_summary_fits_termination_message(sandbox):
    _, result = run_entrypoint(sandbox, "long")
    raw = (sandbox / "out" / "termination-log").read_bytes()
    assert len(raw) <= 4000
    raw.decode("utf-8")  # still valid UTF-8 after byte truncation
    assert result["result"] == "ok"
    assert result["summary"].startswith('é"')


@needs_image
def test_refuses_to_run_as_root(sandbox):
    proc = subprocess.run(["docker", "run", "--rm", "--user", "0", "-v", f"{sandbox / 'out'}:/out",
                           "-e", "TASKPOD_TERMINATION_LOG=/out/termination-log", IMAGE],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0
    result = json.loads((sandbox / "out" / "termination-log").read_text())
    assert result["result"] == "error" and "root" in result["summary"]


@needs_image
def test_credential_helper_reads_token_file_on_every_call(sandbox):
    query = "printf 'protocol=https\\nhost=github.com\\n\\n' | git credential fill | grep password"
    command = (f"/entrypoint.sh >/dev/null; {query}; "
               "echo ghs_second_token_value_000000000000000 > /secrets/git/token; "
               f"{query}; git config --global --list | grep -c ghs_ || true")
    proc, _ = run_entrypoint(sandbox, "edit", command=command, secrets_writable=True)
    lines = proc.stdout.split()
    assert lines == ["password=ghs_first_token_value_0000000000000000",
                     "password=ghs_second_token_value_000000000000000",
                     "0"], proc.stdout + proc.stderr


@needs_image
def test_push_is_retried_after_a_transient_failure(sandbox):
    hook = sandbox / "remote" / "repo.git" / "hooks" / "pre-receive"
    # Drops the first push's connection (kills receive-pack), like a reset TLS connection would.
    hook.write_text("#!/bin/sh\nf=\"$(dirname \"$0\")/tried\"\n[ -f \"$f\" ] && exit 0\ntouch \"$f\"\n"
                    "kill -9 $PPID\n")
    hook.chmod(0o777)
    hook.parent.chmod(0o777)
    proc, result = run_entrypoint(sandbox, "edit")
    assert result["result"] == "ok", proc.stdout
    assert "push attempt 1 failed, retrying" in proc.stdout
    assert "claude/task-11111111" in remote_branches(sandbox)


@needs_image
def test_push_retries_stop_after_the_retry_window(sandbox):
    hook = sandbox / "remote" / "repo.git" / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nkill -9 $PPID\n")  # every push loses its connection
    hook.chmod(0o777)
    started = time.monotonic()
    proc, result = run_entrypoint(sandbox, "edit", extra_env={"TASKPOD_PUSH_RETRY_SECONDS": "20"})
    assert result["result"] == "push_failed", proc.stdout
    assert "push attempt 2 failed, retrying in 10s" in proc.stdout
    assert "push attempt 3 failed" not in proc.stdout
    assert time.monotonic() - started < 60


@needs_image
def test_rejected_push_is_not_retried(sandbox):
    hook = sandbox / "remote" / "repo.git" / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o777)
    proc, result = run_entrypoint(sandbox, "edit")
    assert result["result"] == "push_failed", proc.stdout
    assert "push attempt 1 failed" not in proc.stdout


@needs_image
def test_api_key_mode_runs_with_only_the_api_key(sandbox):
    proc, result = run_entrypoint(sandbox, "edit", extra_env={
        "TASKPOD_MODEL_AUTH": "api_key", "ANTHROPIC_API_KEY": "sk-ant-api03-test", "CLAUDE_CODE_OAUTH_TOKEN": ""})
    assert result["result"] == "ok", proc.stdout
    env = (sandbox / "out" / "claude-env").read_text()
    assert "ANTHROPIC_API_KEY=sk-ant-api03-test" in env


@needs_image
def test_only_one_credential_may_be_set(sandbox):
    _, result = run_entrypoint(sandbox, "edit", extra_env={"ANTHROPIC_API_KEY": "sk-ant-api03-test"})
    assert result["result"] == "error" and "subscription mode" in result["summary"]
    _, result = run_entrypoint(sandbox, "edit", extra_env={
        "TASKPOD_MODEL_AUTH": "api_key", "ANTHROPIC_API_KEY": "sk-ant-api03-test",
        "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-test"})
    assert result["result"] == "error" and "CLAUDE_CODE_OAUTH_TOKEN" in result["summary"]


# Continuing earlier work (TASKPOD_CONTINUE_BRANCH): a revision continues its pull request's branch.

def push_earlier_work(sandbox: Path, branch: str = "claude/task-11111111") -> str:
    """Put an earlier attempt's commit on `branch` in the remote, as an open PR's branch would be."""
    work = sandbox / "seed-earlier"
    git("clone", "-q", str(sandbox / "remote" / "repo.git"), str(work))
    git("checkout", "-q", "-b", branch, cwd=work)
    (work / "earlier.txt").write_text("earlier work\n")
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A", cwd=work)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "earlier attempt", cwd=work)
    git("push", "-q", "origin", branch, cwd=work)
    for p in (sandbox / "remote").rglob("*"):
        p.chmod(0o777 if p.is_dir() else 0o666)
    return git("rev-parse", "HEAD", cwd=work)


@needs_image
def test_continue_branch_adds_commits_on_top_of_it(sandbox):
    earlier = push_earlier_work(sandbox)
    proc, result = run_entrypoint(sandbox, "edit", extra_env={"TASKPOD_CONTINUE_BRANCH": "claude/task-11111111"})
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert "[taskpod] cloning acme/shop (claude/task-11111111)" in proc.stdout
    gd = ["--git-dir", str(sandbox / "remote" / "repo.git")]
    head = git(*gd, "rev-parse", "claude/task-11111111")
    assert head == result["commit"] and git(*gd, "rev-parse", f"{head}^") == earlier  # a fast-forward
    assert git(*gd, "show", f"{head}:earlier.txt") == "earlier work"
    assert git(*gd, "log", "-1", "--format=%s", "main") == "init"


@needs_image
def test_continue_branch_without_new_changes_is_no_changes(sandbox):
    earlier = push_earlier_work(sandbox)
    _, result = run_entrypoint(sandbox, "noop", extra_env={"TASKPOD_CONTINUE_BRANCH": "claude/task-11111111"})
    assert result["result"] == "no_changes"
    assert git("--git-dir", str(sandbox / "remote" / "repo.git"), "rev-parse", "claude/task-11111111") == earlier


@needs_image
def test_missing_continue_branch_is_clone_failed(sandbox):
    _, result = run_entrypoint(sandbox, "edit", extra_env={"TASKPOD_CONTINUE_BRANCH": "claude/gone"})
    assert result["result"] == "clone_failed" and "claude/gone" in result["summary"]


# A merge fix (TASKPOD_MERGE_BASE, BUILD_SPEC 9 "Merge"): the base branch is merged into the PR branch.

MERGE_ENV = {"TASKPOD_CONTINUE_BRANCH": "claude/task-11111111", "TASKPOD_MERGE_BASE": "1"}


def push_to_main(sandbox: Path, name: str, text: str) -> str:
    """A commit on main after the PR branch was made."""
    work = sandbox / "seed-main"
    if not work.exists():
        git("clone", "-q", str(sandbox / "remote" / "repo.git"), str(work))
    git("pull", "-q", "origin", "main", cwd=work)
    (work / name).write_text(text)
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A", cwd=work)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", f"main changes {name}", cwd=work)
    git("push", "-q", "origin", "main", cwd=work)
    for p in (sandbox / "remote").rglob("*"):
        p.chmod(0o777 if p.is_dir() else 0o666)
    return git("rev-parse", "HEAD", cwd=work)


def push_conflicting_work(sandbox: Path) -> str:
    work = sandbox / "seed-pr"
    git("clone", "-q", str(sandbox / "remote" / "repo.git"), str(work))
    git("checkout", "-q", "-b", "claude/task-11111111", cwd=work)
    (work / "README.md").write_text("# Test repo\nfrom the PR\n")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "pr work", cwd=work)
    git("push", "-q", "origin", "claude/task-11111111", cwd=work)
    for p in (sandbox / "remote").rglob("*"):
        p.chmod(0o777 if p.is_dir() else 0o666)
    return git("rev-parse", "HEAD", cwd=work)


def parents(sandbox: Path, ref: str) -> list[str]:
    return git("--git-dir", str(sandbox / "remote" / "repo.git"), "rev-list", "--parents", "-n", "1", ref).split()[1:]


@needs_image
def test_merge_fix_without_conflicts_needs_no_agent(sandbox):
    earlier = push_earlier_work(sandbox)
    main = push_to_main(sandbox, "main.txt", "on main\n")
    proc, result = run_entrypoint(sandbox, "crash", extra_env=MERGE_ENV)  # claude must not run
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert not (sandbox / "out" / "claude-args").exists()
    assert parents(sandbox, "claude/task-11111111") == [earlier, main]
    assert result["commit"] == git("--git-dir", str(sandbox / "remote" / "repo.git"), "rev-parse", "claude/task-11111111")
    steps = [line.split()[1] for line in proc.stdout.splitlines() if line.startswith("TASKPOD_STEP ")]
    assert steps == ["clone", "merge", "push"]
    assert "without conflicts" in result["summary"]


@needs_image
@pytest.mark.parametrize("mode", ["resolve", "resolve_commit"])
def test_merge_fix_agent_resolves_conflicts(sandbox, mode):
    pr = push_conflicting_work(sandbox)
    main = push_to_main(sandbox, "README.md", "# Test repo\nfrom main\n")
    proc, result = run_entrypoint(sandbox, mode, extra_env=MERGE_ENV)
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert "conflicts in: README.md" in proc.stdout
    gd = ["--git-dir", str(sandbox / "remote" / "repo.git")]
    assert parents(sandbox, "claude/task-11111111") == [pr, main]
    assert git(*gd, "show", "claude/task-11111111:README.md") == "# Test repo\nfrom main\nfrom the PR"
    assert git(*gd, "log", "-1", "--format=%s", "main") == "main changes README.md"  # base untouched


@needs_image
def test_merge_fix_with_conflict_markers_left_fails(sandbox):
    pr = push_conflicting_work(sandbox)
    push_to_main(sandbox, "README.md", "# Test repo\nfrom main\n")
    _, result = run_entrypoint(sandbox, "noop", extra_env=MERGE_ENV)
    assert result["result"] == "merge_conflicts" and "README.md" in result["summary"]
    assert git("--git-dir", str(sandbox / "remote" / "repo.git"), "rev-parse", "claude/task-11111111") == pr


@needs_image
def test_merge_fix_that_aborts_the_merge_fails(sandbox):
    pr = push_conflicting_work(sandbox)
    push_to_main(sandbox, "README.md", "# Test repo\nfrom main\n")
    _, result = run_entrypoint(sandbox, "abort", extra_env=MERGE_ENV)
    assert result["result"] == "merge_conflicts" and "was not merged" in result["summary"]
    assert git("--git-dir", str(sandbox / "remote" / "repo.git"), "rev-parse", "claude/task-11111111") == pr


# Per-repository setup (.taskpod/setup.sh, BUILD_SPEC 10.3)

def add_setup_script(sandbox: Path, script: str) -> None:
    seed = sandbox / "seed"
    (seed / ".taskpod").mkdir(exist_ok=True)
    (seed / ".taskpod" / "setup.sh").write_text(script)
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A", cwd=seed)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "setup", cwd=seed)
    git("push", "-q", str(sandbox / "remote" / "repo.git"), "main", cwd=seed)
    # The push made object directories as the host user; the runner (uid 10001) must write there too.
    for p in (sandbox / "remote").rglob("*"):
        p.chmod(0o777 if p.is_dir() else 0o666)


@needs_image
def test_setup_script_runs_before_the_agent_and_its_files_stay_out(sandbox):
    add_setup_script(sandbox, "set -e\necho installing deps\nmkdir -p deps && echo x > deps/lib.js\n")
    proc, result = run_entrypoint(sandbox, "edit")
    assert result["result"] == "ok", proc.stdout + proc.stderr
    steps = [line.split()[1] for line in proc.stdout.splitlines() if line.startswith("TASKPOD_STEP ")]
    assert steps == ["clone", "setup", "claude", "push"]
    assert "installing deps" in proc.stdout
    gd = ["--git-dir", str(sandbox / "remote" / "repo.git")]
    files = git(*gd, "ls-tree", "-r", "--name-only", "claude/task-11111111").split()
    assert sorted(files) == [".taskpod/setup.sh", "README.md"]  # no deps/
    assert "hello" in git(*gd, "show", "claude/task-11111111:README.md")
    prompt = (sandbox / "out" / "claude-args").read_text().split("\0")[1]
    assert "setup script .taskpod/setup.sh ran before you started" in prompt


@needs_image
def test_failing_setup_script_is_reported_not_fatal(sandbox):
    add_setup_script(sandbox, "echo 'npm ERR! 404 left-pad'\nexit 3\n")
    proc, result = run_entrypoint(sandbox, "edit", extra_env={"TASKPOD_SETUP_TIMEOUT_SECONDS": "30"})
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert "warning: .taskpod/setup.sh failed with exit code 3" in proc.stdout
    prompt = (sandbox / "out" / "claude-args").read_text().split("\0")[1]
    assert "failed (exit code 3" in prompt and "npm ERR! 404 left-pad" in prompt


@needs_image
def test_setup_script_may_leave_a_background_process(sandbox):
    add_setup_script(sandbox, "sleep 300 &\necho server started\n")
    started = time.monotonic()
    proc, result = run_entrypoint(sandbox, "edit", extra_env={"TASKPOD_SETUP_TIMEOUT_SECONDS": "100"})
    assert time.monotonic() - started < 60, "the runner waited for the background process"
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert "server started" in proc.stdout


@needs_image
def test_new_files_beside_setup_files_are_committed(sandbox):
    add_setup_script(sandbox, "mkdir -p config/sub node_modules many\necho a > config/local.env\necho a > 'my file'\n"
                              "echo a > 'config/sub/größe [1]*.txt'\necho a > 'end '\necho a > node_modules/a.js\n"
                              "for i in $(seq 600); do : > many/$i; done\n")
    proc, result = run_entrypoint(sandbox, "newfiles")
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert remote_git(sandbox, "ls-tree", "-r", "--name-only", WORK).splitlines() == [
        ".taskpod/setup.sh", "README.md", "config/settings.py"]
    prompt = (sandbox / "out" / "claude-args").read_text().split("\0")[1]
    assert "new files included: many/ node_modules/" in prompt


@needs_image
def test_merge_fix_finds_markers_in_a_file_with_a_non_ascii_name(sandbox):
    push_to_main(sandbox, "größe.md", "start\n")
    push_conflicting_work(sandbox)
    work = sandbox / "seed-pr"
    (work / "größe.md").write_text("from the PR\n")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "pr", cwd=work)
    git("push", "-q", "origin", WORK, cwd=work)
    pr = git("rev-parse", "HEAD", cwd=work)
    push_to_main(sandbox, "größe.md", "from main\n")
    proc, result = run_entrypoint(sandbox, "resolve", extra_env=MERGE_ENV)  # overlooks größe.md
    assert result["result"] == "merge_conflicts" and "größe.md" in result["summary"], proc.stdout + proc.stderr
    assert remote_git(sandbox, "rev-parse", WORK) == pr


@needs_image
def test_setup_script_is_not_blamed_for_the_conflicts_of_a_merge_fix(sandbox):
    add_setup_script(sandbox, "echo x >> .taskpod/setup.sh\n")
    push_conflicting_work(sandbox)
    push_to_main(sandbox, "README.md", "# Test repo\nfrom main\n")
    proc, result = run_entrypoint(sandbox, "resolve", extra_env=MERGE_ENV)
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert "changed tracked files: .taskpod/setup.sh \n" in proc.stdout


@needs_image
def test_lfs_and_submodules_are_named_to_the_agent(sandbox):
    seed = sandbox / "seed"
    (seed / "img").mkdir()
    (seed / "img" / ".gitattributes").write_text("*.png filter=lfs diff=lfs merge=lfs -text\n")
    git("update-index", "--add", "--cacheinfo", f"160000,{git('rev-parse', 'HEAD', cwd=seed)},lib", cwd=seed)
    (seed / "lib").mkdir()
    add_setup_script(sandbox, "true\n")
    proc, result = run_entrypoint(sandbox, "edit")
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert "warning: this repository uses Git LFS" in proc.stdout
    assert "warning: this repository has submodules" in proc.stdout
    prompt = (sandbox / "out" / "claude-args").read_text().split("\0")[1]
    assert "no git-lfs" in prompt and "Git submodules" in prompt and "setup.sh ran before you started" in prompt


# A remote that accepts the connection and then stays silent.

def silent_remote(sandbox: Path, what: str) -> str:
    """Sends pushes (`pushInsteadOf`) or all Git traffic (`insteadOf`) to a server that never answers.
    Returns the container command; the server marks its first connection for `stop_when_started`."""
    config = sandbox / "out" / "gitconfig"
    config.write_text(f'[safe]\n\tdirectory = *\n[url "http://127.0.0.1:9418/"]\n\t{what} = file:///remote/\n')
    config.chmod(0o666)
    server = ("use IO::Socket::INET; $s = IO::Socket::INET->new(LocalAddr => \"127.0.0.1:9418\", Listen => 5); "
              "while ($c = $s->accept) { push @open, $c; open F, \">/out/claude-started\"; close F }")
    return f"perl -e '{server}' & exec /entrypoint.sh"


@needs_image
def test_silent_push_is_given_up(sandbox):
    started = time.monotonic()
    proc, result = run_entrypoint(sandbox, "edit", command=silent_remote(sandbox, "pushInsteadOf"), extra_env={
        "TASKPOD_GIT_STALL_SECONDS": "3", "TASKPOD_PUSH_RETRY_SECONDS": "5"})
    assert result["result"] == "push_failed", proc.stdout + proc.stderr
    assert time.monotonic() - started < 90


@needs_image
@pytest.mark.parametrize("what", ["pushInsteadOf", "insteadOf"])
def test_sigterm_is_handled_during_a_silent_push_or_clone(sandbox, what):
    proc, result = run_entrypoint(sandbox, "edit", command=silent_remote(sandbox, what), stop_when_started=True)
    assert proc.returncode == 1, proc.stdout + proc.stderr  # finished itself, not killed (137)
    assert result["result"] == "error" and "SIGTERM" in result["summary"]
