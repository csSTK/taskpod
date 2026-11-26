"""wavework pipeline in the runner image, with fake `claude` and `bd` (fake-claude-wavework.sh,
fake-bd.sh). The real skills run in the kind end-to-end tests.

Needs the image built as `taskpod-runner-wavework:dev` (or TASKPOD_TEST_RUNNER_WAVEWORK_IMAGE).
"""

import json
import os
import subprocess

import pytest

from test_runner import git, push_earlier_work, remote_branches, run_entrypoint

IMAGE = os.environ.get("TASKPOD_TEST_RUNNER_WAVEWORK_IMAGE", "taskpod-runner-wavework:dev")
WAVEWORK_CONFIG = {"baseBranch": "main", "checks": [{"name": "app", "dir": ".", "whenPaths": ["."],
                                                    "focused": "true", "full": "true"}],
                   "models": {"planning": "sonnet", "orchestration": "opus"}}

needs_image = pytest.mark.skipif(
    subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode != 0,
    reason=f"docker image {IMAGE} not available")


def install_wavework(sandbox, config=WAVEWORK_CONFIG):
    """Commit a wavework config and a beads setup to the remote's main."""
    work = sandbox / "seed-wavework"
    git("clone", "-q", str(sandbox / "remote" / "repo.git"), str(work))
    (work / ".claude").mkdir()
    (work / ".claude" / "wavework.json").write_text(json.dumps(config))
    (work / ".beads").mkdir()
    (work / ".beads" / "config.yaml").write_text('sync:\n    remote: "git+https://example.invalid/x.git"\n')
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A", cwd=work)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "wavework", cwd=work)
    git("push", "-q", "origin", "main", cwd=work)
    for p in (sandbox / "remote").rglob("*"):
        p.chmod(0o777 if p.is_dir() else 0o666)


def run(sandbox, *, t2t="epic", nt="push", extra_env=None):
    env = {"TASKPOD_PIPELINE": "wavework", "FAKE_T2T": t2t, "FAKE_NT": nt, **(extra_env or {})}
    return run_entrypoint(sandbox, "unused", extra_env=env, image=IMAGE,
                          fake_claude="fake-claude-wavework.sh", fake_bd="fake-bd.sh")


def claude_calls(sandbox) -> list[list[str]]:
    raw = (sandbox / "out" / "claude-args").read_text().split("\0")[:-1]
    calls, current = [], []
    for arg in raw:
        if arg == "-p" and current:
            calls.append(current)
            current = []
        current.append(arg)
    calls.append(current)
    return calls


def bd_calls(sandbox) -> list[str]:
    path = sandbox / "out" / "bd-calls"
    return path.read_text().splitlines() if path.exists() else []


@needs_image
def test_epic_is_pushed_to_the_work_branch_only(sandbox):
    install_wavework(sandbox)
    main_before = git("--git-dir", str(sandbox / "remote" / "repo.git"), "rev-parse", "main")
    proc, result = run(sandbox)
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert remote_branches(sandbox) == ["claude/task-11111111", "main"]
    gd = ["--git-dir", str(sandbox / "remote" / "repo.git")]
    assert git(*gd, "rev-parse", "main") == main_before  # base branch untouched (M1b test 3)
    assert git(*gd, "rev-parse", "claude/task-11111111") == result["commit"]
    assert git(*gd, "log", "-1", "--format=%s", "claude/task-11111111") == "Add discount (e2e-x1.1)"
    assert "Epic e2e-x1 is done" in result["summary"]
    # Usage adds up both sessions (text-to-task and next-task); the fake results carry no figures.
    assert {k: result["usage"][k] for k in ("sessions", "turns", "peak_turns", "partial")} == {
        "sessions": 2, "turns": 6, "peak_turns": 3, "partial": True}

    t2t, nt = claude_calls(sandbox)
    assert t2t[1].startswith("/text-to-task Add the line 'hello' to README.md")
    assert "TASKPOD_EPIC <epic-id>" in t2t[1]
    assert t2t[t2t.index("--model") + 1] == "sonnet"  # models.planning
    assert nt[1] == "/next-task e2e-x1"
    assert nt[nt.index("--model") + 1] == "opus"  # models.orchestration
    for call in (t2t, nt):
        assert call[call.index("--disallowedTools") + 1] == "AskUserQuestion"
        system = call[call.index("--append-system-prompt") + 1]
        assert "unattended run" in system
        assert "There is no Docker" in system and "$TASKPOD_POSTGRES_URL" in system
        assert "--bare" not in call

    calls = bd_calls(sandbox)
    assert calls[0] == "bd bootstrap --non-interactive"
    assert calls[-1] == "bd dolt push"  # beads published after the code push


@needs_image
def test_steps_are_announced_in_order(sandbox):
    install_wavework(sandbox)
    proc, result = run(sandbox)
    assert result["result"] == "ok", proc.stdout
    steps = [line for line in proc.stdout.splitlines() if line.startswith("TASKPOD_STEP ")]
    assert [line.split()[1] for line in steps] == ["clone", "beads", "plan", "implement", "push"]
    assert "TASKPOD_STEP implement Implement e2e-x1 with next-task (opus)" in steps


def wave_lines(proc) -> list[dict]:
    return [json.loads(line.removeprefix("TASKPOD_WAVEWORK ")) for line in proc.stdout.splitlines()
            if line.startswith("TASKPOD_WAVEWORK ")]


@needs_image
def test_wave_progress_lines(sandbox):
    """next-task's sub-agents, commits and push become TASKPOD_WAVEWORK lines (BUILD_SPEC 10.6),
    framed by the beads before and after the session."""
    install_wavework(sandbox)
    proc, result = run(sandbox, nt="waves")
    assert result["result"] == "ok", proc.stdout + proc.stderr
    lines = wave_lines(proc)
    kinds = [x["k"] for x in lines]
    # The bead snapshot comes before the session's first line and again after it.
    assert kinds[:4] == ["epic", "bead", "bead", "bead"]
    assert kinds[-4:] == ["epic", "bead", "bead", "bead"]
    assert lines[0] == {"k": "epic", "id": "e2e-x1", "title": "Discount epic"}
    assert lines[3] == {"k": "bead", "id": "e2e-x1.3", "title": "Cart discount", "status": "open",
                        "deps": ["e2e-x1.1", "e2e-x1.2"]}
    assert {x["status"] for x in lines[-3:]} == {"closed"}

    session = lines[4:-4]
    agents = [x for x in session if x["k"] == "agent"]
    assert [(a["id"], a["role"], a["bead"]) for a in agents] == [
        ("toolu_a1", "implement", "e2e-x1.1"), ("toolu_a2", "implement", "e2e-x1.2"),
        ("toolu_r1", "review", "e2e-x1.1"), ("toolu_r2", "review", "e2e-x1.2"),
        ("toolu_a3", "implement", "e2e-x1.3"), ("toolu_g1", "other", None)]
    assert agents[0]["type"] == "implementer-sonnet" and agents[0]["desc"] == "Implement e2e-x1.1"
    ends = [(x["id"], x["status"]) for x in session if x["k"] == "agent_end"]
    assert ("toolu_a3", "running") in ends and ("toolu_a3", "done") in ends  # background launch, then notification
    assert {"k": "resume", "id": "toolu_m1", "agent": "a2222222222222222"} in session
    # A sub-agent's own `git commit` is not counted; the orchestrator's are, with the child id.
    assert [x["beads"] for x in session if x["k"] == "commit"] == [["e2e-x1.1"], ["e2e-x1.2"], ["e2e-x1.3"]]
    assert {"k": "bead_status", "beads": ["e2e-x1.1", "e2e-x1.2", "e2e-x1.3"], "status": "closed"} in session
    assert session[-1] == {"k": "push"}
    # The readable log lines stay as they were.
    assert "tool: Agent Implement e2e-x1.1" in proc.stdout


@needs_image
def test_text_to_task_writes_no_wave_lines(sandbox):
    install_wavework(sandbox)
    proc, result = run(sandbox, t2t="questions")
    assert result["result"] == "needs_input" and set(result) == {"result", "usage"}
    assert wave_lines(proc) == []


@needs_image
def test_missing_wavework_setup_fails_before_any_model_call(sandbox):
    proc, result = run(sandbox)
    assert result["result"] == "pipeline_not_installed", proc.stdout
    assert not (sandbox / "out" / "claude-args").exists()
    assert bd_calls(sandbox) == []


@needs_image
def test_base_branch_must_match_wavework_config(sandbox):
    install_wavework(sandbox, {**WAVEWORK_CONFIG, "baseBranch": "dev"})
    _, result = run(sandbox)
    assert result["result"] == "error"
    assert "baseBranch is 'dev'" in result["summary"]
    assert not (sandbox / "out" / "claude-args").exists()


@needs_image
def test_questions_end_in_needs_input(sandbox):
    install_wavework(sandbox)
    proc, result = run(sandbox, t2t="questions")
    assert result["result"] == "needs_input" and set(result) == {"result", "usage"}
    marker = [line for line in proc.stdout.splitlines() if line.startswith("TASKPOD_QUESTIONS ")]
    assert json.loads(marker[-1].removeprefix("TASKPOD_QUESTIONS ")) == ["Which PDF?", "Which date format?"]
    assert len(claude_calls(sandbox)) == 1  # next-task never ran
    assert "bd dolt push" not in bd_calls(sandbox)
    assert remote_branches(sandbox) == ["main"]


@needs_image
def test_questions_with_options_pass_through(sandbox):
    install_wavework(sandbox)
    proc, result = run(sandbox, t2t="options")
    assert result["result"] == "needs_input" and set(result) == {"result", "usage"}
    line = [line for line in proc.stdout.splitlines() if line.startswith("TASKPOD_QUESTIONS ")][-1]
    questions = json.loads(line.removeprefix("TASKPOD_QUESTIONS "))
    assert questions[0]["id"] == "maps-app"
    assert questions[0]["question"] == "Which maps app should `mapsUrl` open?"  # inner backticks kept
    assert questions[0]["options"][0] == {"label": "Google Maps", "recommended": True}
    assert questions[1] == "Anything else?"


@needs_image
def test_text_to_task_is_told_to_ask_with_options(sandbox):
    install_wavework(sandbox)
    run(sandbox, t2t="options")
    prompt = claude_calls(sandbox)[0][claude_calls(sandbox)[0].index("-p") + 1]
    assert "TASKPOD_QUESTIONS <JSON array>" in prompt and '"recommended": true' in prompt


@needs_image
def test_empty_question_list_is_error(sandbox):
    install_wavework(sandbox)
    _, result = run(sandbox, t2t="empty")
    assert result["result"] == "error"
    assert "unreadable format" in result["summary"]


@needs_image
def test_long_questions_arrive_complete_in_the_log(sandbox):
    install_wavework(sandbox)
    proc, result = run(sandbox, t2t="long")
    assert result["result"] == "needs_input" and set(result) == {"result", "usage"}
    line = [line for line in proc.stdout.splitlines() if line.startswith("TASKPOD_QUESTIONS ")][-1]
    assert len(line.encode()) > 4096
    assert len(json.loads(line.removeprefix("TASKPOD_QUESTIONS "))) == 60


@needs_image
def test_text_to_task_without_marker_is_error(sandbox):
    install_wavework(sandbox)
    _, result = run(sandbox, t2t="garbled")
    assert result["result"] == "error"
    assert "without an epic or questions" in result["summary"]


@needs_image
def test_plan_limit_during_next_task(sandbox):
    install_wavework(sandbox)
    _, result = run(sandbox, nt="plan")
    assert result["result"] == "plan_limit"
    assert remote_branches(sandbox) == ["main"]
    assert "bd dolt push" not in bd_calls(sandbox)


@needs_image
def test_plan_limit_keeps_pushed_waves_and_the_unfinished_one(sandbox):
    install_wavework(sandbox)
    proc, result = run(sandbox, nt="partial")
    assert result["result"] == "plan_limit", proc.stdout
    assert result["partial_branch"] == "claude/task-11111111"
    gd = ["--git-dir", str(sandbox / "remote" / "repo.git")]
    assert git(*gd, "rev-parse", "claude/task-11111111") == result["commit"]
    assert git(*gd, "log", "-1", "--format=%s", "claude/task-11111111").startswith("WIP (taskpod): ")
    assert git(*gd, "log", "-1", "--format=%s", "claude/task-11111111~1") == "Wave 1 (e2e-x1.1)"
    assert git(*gd, "show", "claude/task-11111111:wave2.txt") == "wave two, unfinished"
    assert git(*gd, "log", "-1", "--format=%s", "main") == "wavework"  # base branch untouched
    assert "bd dolt push" not in bd_calls(sandbox)


@needs_image
def test_continued_run_builds_on_the_partial_work(sandbox):
    install_wavework(sandbox)
    _, first = run(sandbox, nt="partial")
    proc, result = run(sandbox, extra_env={"TASKPOD_CONTINUE_BRANCH": "claude/task-11111111"})
    assert result["result"] == "ok", proc.stdout
    gd = ["--git-dir", str(sandbox / "remote" / "repo.git")]
    assert git(*gd, "rev-parse", "claude/task-11111111~1") == first["commit"]  # a fast-forward
    assert git(*gd, "log", "-1", "--format=%s", "main") == "wavework"


@needs_image
def test_closed_epic_without_commits_is_no_changes(sandbox):
    install_wavework(sandbox)
    _, result = run(sandbox, nt="nothing")
    assert result["result"] == "no_changes"


@needs_image
def test_stopped_next_task_is_error(sandbox):
    install_wavework(sandbox)
    _, result = run(sandbox, nt="stopped")
    assert result["result"] == "error"
    assert "child e2e-x1.1 is blocked" in result["summary"]
    assert remote_branches(sandbox) == ["main"]


@needs_image
def test_bootstrap_failure(sandbox):
    install_wavework(sandbox)
    _, result = run(sandbox, extra_env={"FAKE_BD_BOOTSTRAP": "fail"})
    assert result["result"] == "error"
    assert "bd bootstrap failed" in result["summary"]


@needs_image
def test_continue_branch_builds_on_it(sandbox):
    install_wavework(sandbox)
    earlier = push_earlier_work(sandbox)
    gd = ["--git-dir", str(sandbox / "remote" / "repo.git")]
    main_before = git(*gd, "rev-parse", "main")
    proc, result = run(sandbox, extra_env={"TASKPOD_CONTINUE_BRANCH": "claude/task-11111111"})
    assert result["result"] == "ok", proc.stdout + proc.stderr
    head = git(*gd, "rev-parse", "claude/task-11111111")
    assert head == result["commit"] and head != earlier
    git(*gd, "merge-base", "--is-ancestor", earlier, head)  # raises unless a fast-forward
    assert git(*gd, "rev-parse", "main") == main_before
