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


def run(sandbox, *, t2t="epic", nt="push", extra_env=None, **kwargs):
    env = {"TASKPOD_PIPELINE": "wavework", "FAKE_T2T": t2t, "FAKE_NT": nt, **(extra_env or {})}
    return run_entrypoint(sandbox, "unused", extra_env=env, image=IMAGE,
                          fake_claude="fake-claude-wavework.sh", fake_bd="fake-bd.sh", **kwargs)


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
@pytest.mark.parametrize("push, merge", [
    ("behind", ["bd dolt pull"]),
    ("conflict", ["bd vc merge origin/main --strategy theirs", "bd dolt pull"]),
])
def test_beads_pushed_by_someone_else_are_merged_first(sandbox, push, merge):
    install_wavework(sandbox)
    proc, result = run(sandbox, extra_env={"FAKE_BD_PUSH": push})
    assert result["result"] == "ok", proc.stdout + proc.stderr
    calls = bd_calls(sandbox)
    assert calls[-len(merge) - 1:] == [*merge, "bd dolt push"]
    assert calls.count("bd dolt push") == 2  # refused, then accepted
    assert "bd dolt push failed" not in proc.stdout


# Two clones of one database, with the image's real bd. Both number a new child of the same epic
# <epic>.1, and both change the same task.
COLLISION = r"""
set -euo pipefail
export HOME=/tmp/h BD_NON_INTERACTIVE=1; mkdir -p "$HOME" /tmp/a; cd /tmp/a
git config --global user.name t; git config --global user.email t@example.invalid; git init -q
bd init --prefix t --non-interactive >/dev/null 2>&1
bd dolt remote add origin file:///tmp/shared >/dev/null 2>&1
epic="$(bd create Standing -t epic --silent 2>/dev/null)"; task="$(bd create Task --silent 2>/dev/null)"
bd dolt push >/dev/null 2>&1; cp -r /tmp/a /tmp/b
since="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
bd create "from a" --parent "$epic" -l model:sonnet --silent >/dev/null 2>&1
bd update "$task" --append-notes "note from a" >/dev/null 2>&1; bd dolt push >/dev/null 2>&1
sleep 1.1; cd /tmp/b
bd create "from b" --parent "$epic" -l model:haiku --silent >/dev/null 2>&1
bd close "$task" --reason "Done in abc" >/dev/null 2>&1
node /usr/local/lib/taskpod/beads-sync.mjs push --published-wins --since "$since" >&2
cd /tmp/a; bd dolt pull >/dev/null 2>&1; bd export --all 2>/dev/null
"""


@needs_image
def test_beads_with_the_same_id_all_survive(sandbox):
    """Real bd: before beads-sync.mjs, `--strategy theirs` dropped this run's bead and its close."""
    proc, _ = run_entrypoint(sandbox, "unused", image=IMAGE, command=COLLISION)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    beads = {b["title"]: b for b in map(json.loads, proc.stdout.splitlines()) if "title" in b}
    assert set(beads) == {"Standing", "Task", "from a", "from b"}
    assert beads["from a"]["labels"] == ["model:sonnet"] and beads["from b"]["labels"] == ["model:haiku"]
    assert beads["Task"]["status"] == "closed" and "note from a" in beads["Task"]["notes"]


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
def test_text_to_task_is_told_to_keep_one_epic_level(sandbox):
    install_wavework(sandbox)
    run(sandbox)
    prompt = claude_calls(sandbox)[0][claude_calls(sandbox)[0].index("-p") + 1]
    assert "never another epic" in prompt and "instead of sub-epics" in prompt


def prompts(sandbox) -> list[str]:
    return [call[call.index("-p") + 1].split("\n")[0] for call in claude_calls(sandbox)][1:]


def pushed_log(sandbox) -> list[str]:
    gd = ["--git-dir", str(sandbox / "remote" / "repo.git")]
    return git(*gd, "log", "--format=%s", "main..claude/task-11111111").splitlines()[::-1]


@needs_image
def test_sub_epics_run_in_dependency_order_then_the_parent_closes(sandbox):
    """next-task runs only an epic's direct children: each sub-epic gets its own session,
    e2e-x1.2 before e2e-x1.1 (whose task depends on it), and the parent, left with no tasks of
    its own, is closed without a session."""
    install_wavework(sandbox)
    proc, result = run(sandbox, t2t="nested")
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert prompts(sandbox) == ["/next-task e2e-x1.2", "/next-task e2e-x1.1"]
    assert pushed_log(sandbox) == ["Implement e2e-x1.2", "Implement e2e-x1.1"]
    assert "bd close e2e-x1 --reason All sub-epics are done" in bd_calls(sandbox)
    assert "**e2e-x1.2**\nEpic e2e-x1.2 is done." in result["summary"]
    assert "**e2e-x1.1**\nEpic e2e-x1.1 is done." in result["summary"]
    assert "epics in order: e2e-x1.2 e2e-x1.1 e2e-x1" in proc.stdout
    steps = [line for line in proc.stdout.splitlines() if line.startswith("TASKPOD_STEP implement")]
    assert len(steps) == 2


@needs_image
def test_parent_with_own_tasks_runs_after_its_sub_epics(sandbox):
    install_wavework(sandbox)
    proc, result = run(sandbox, t2t="mixed")
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert prompts(sandbox) == ["/next-task e2e-x1.1", "/next-task e2e-x1"]
    assert not any(c.startswith("bd close") for c in bd_calls(sandbox))


@needs_image
def test_stopped_sub_epic_keeps_the_earlier_work(sandbox):
    install_wavework(sandbox)
    proc, result = run(sandbox, t2t="nested", nt="stop-sub")
    assert result["result"] == "stopped", proc.stdout
    assert "next-task stopped before finishing e2e-x1.2, a sub-epic of e2e-x1" in result["summary"]
    assert prompts(sandbox) == ["/next-task e2e-x1.2"]
    assert "bd dolt push" not in bd_calls(sandbox)


@needs_image
def test_parent_that_stops_after_its_sub_epics_is_not_ok(sandbox):
    """The sub-epic is pushed already, but the parent's own task isn't done: no pull request may
    pass for the whole epic."""
    install_wavework(sandbox)
    proc, result = run(sandbox, t2t="mixed", nt="parent-stopped")
    assert prompts(sandbox) == ["/next-task e2e-x1.1", "/next-task e2e-x1"]
    assert result["result"] == "stopped" and "implemented" not in result, proc.stdout
    assert "the frontend checks cannot run here" in result["summary"]
    assert result["partial_branch"] == "claude/task-11111111"  # the sub-epic's work is kept
    assert pushed_log(sandbox) == ["Implement e2e-x1.1"]
    assert "bd dolt push" not in bd_calls(sandbox)


@needs_image
def test_parent_that_stops_at_its_final_checks_reports_the_work_as_implemented(sandbox):
    install_wavework(sandbox)
    proc, result = run(sandbox, t2t="mixed", nt="parent-gate")
    assert (result["result"], result.get("implemented")) == ("stopped", True), proc.stdout
    assert pushed_log(sandbox) == ["Implement e2e-x1.1", "Bead (e2e-x1.2)"]
    assert bd_calls(sandbox)[-1] == "bd dolt push"


@needs_image
def test_epic_that_stops_after_its_blockers_is_not_ok(sandbox):
    install_wavework(sandbox)
    proc, result = run(sandbox, t2t="blocked", nt="stopped")
    assert result["result"] == "stopped" and "implemented" not in result, proc.stdout
    assert pushed_log(sandbox) == ["Blockers (e2e-zz.4 e2e-zz.3)"]


@needs_image
def test_open_blockers_outside_the_epic_run_first(sandbox):
    """e2e-x1.1 depends on e2e-zz.4 outside the epic, which depends on e2e-zz.3 (open) and
    e2e-zz.2 (closed): the two open ones run with next-task-beads, then the epic."""
    install_wavework(sandbox)
    proc, result = run(sandbox, t2t="blocked")
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert prompts(sandbox) == ["/next-task-beads e2e-zz.4 e2e-zz.3", "/next-task e2e-x1"]
    assert pushed_log(sandbox) == ["Blockers (e2e-zz.4 e2e-zz.3)", "Implement e2e-x1"]
    assert "**e2e-zz.4 e2e-zz.3** (blockers of e2e-x1)" in result["summary"]


@needs_image
def test_unfinished_blockers_stop_before_the_epic(sandbox):
    install_wavework(sandbox)
    proc, result = run(sandbox, t2t="blocked", extra_env={"FAKE_NTB": "stopped"})
    assert result["result"] == "stopped", proc.stdout
    assert "stopped before finishing e2e-zz.4, which e2e-x1 depends on" in result["summary"]
    assert prompts(sandbox) == ["/next-task-beads e2e-zz.4 e2e-zz.3"]


@needs_image
def test_open_epic_outside_is_an_error_before_any_session(sandbox):
    install_wavework(sandbox)
    _, result = run(sandbox, t2t="outer-epic")
    assert result["result"] == "error"
    assert "depends on the open epic e2e-zz outside it" in result["summary"]
    assert prompts(sandbox) == []


@needs_image
def test_dependency_loop_through_an_outside_bead_is_an_error(sandbox):
    install_wavework(sandbox)
    _, result = run(sandbox, t2t="loop")
    assert result["result"] == "error"
    assert "dependency loop: e2e-x1 depends on e2e-zz.1 outside it, which depends on e2e-x1.2" in result["summary"]
    assert prompts(sandbox) == []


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
def test_plan_limit_keeps_the_unfinished_epic_worktree(sandbox):
    install_wavework(sandbox)
    proc, result = run(sandbox, nt="worktree")
    assert result["result"] == "plan_limit", proc.stdout
    assert result["partial_branch"] == "claude/task-11111111"
    gd = ["--git-dir", str(sandbox / "remote" / "repo.git")]
    assert git(*gd, "rev-parse", "claude/task-11111111") == result["commit"]
    subjects = git(*gd, "log", "-3", "--format=%s", "claude/task-11111111").splitlines()
    assert subjects[0].startswith("WIP (taskpod): ")
    assert subjects[1:] == ["Child one (e2e-x2.1)", "Wave 1 (e2e-x1.1)"]
    assert git(*gd, "show", "claude/task-11111111:child2.txt") == "child two, unfinished"
    assert "keeping the unfinished work in repo-e2e-x2 (epic/e2e-x2)" in proc.stdout
    assert git(*gd, "log", "-1", "--format=%s", "main") == "wavework"


@needs_image
def test_continued_run_closes_the_beads_committed_earlier(sandbox):
    install_wavework(sandbox)
    _, first = run(sandbox, t2t="two", nt="commit-one")
    assert first["result"] == "plan_limit"
    (sandbox / "out" / "bd-calls").unlink()
    proc, result = run(sandbox, t2t="two", extra_env={"TASKPOD_CONTINUE_BRANCH": "claude/task-11111111"})
    assert result["result"] == "ok", proc.stdout
    closes = [c for c in bd_calls(sandbox) if c.startswith("bd close ")]
    assert closes[0].startswith("bd close e2e-x1.1 --reason Committed in ")
    assert not any(c.startswith("bd close e2e-x1.2 --reason Committed") for c in closes)
    assert "closed beads already committed on claude/task-11111111: e2e-x1.1" in proc.stdout
    # next-task saw only the bead that wasn't committed (the WIP commit names none).
    assert (sandbox / "out" / "nt-open-kids").read_text().splitlines()[-1].split() == ["e2e-x1.2"]


@needs_image
def test_stop_at_the_final_checks_reports_the_work_as_implemented(sandbox):
    """Every child is committed and only the final checks are open: a draft pull request follows."""
    install_wavework(sandbox)
    proc, result = run(sandbox, t2t="chain", nt="gate")
    assert (result["result"], result.get("implemented")) == ("stopped", True), proc.stdout
    assert result["partial_branch"] == "claude/task-11111111" and "2 flaky tests" in result["summary"]
    gd = ["--git-dir", str(sandbox / "remote" / "repo.git")]
    assert git(*gd, "rev-parse", "claude/task-11111111") == result["commit"]
    assert {"Bead (e2e-x1.1)", "Bead (e2e-x1.2)"} <= set(pushed_log(sandbox))
    calls = bd_calls(sandbox)
    assert [c.split()[2] for c in calls if c.startswith("bd close")] == ["e2e-x1.1", "e2e-x1.2"]  # not the epic
    assert calls[-1] == "bd dolt push"


@needs_image
def test_stop_in_a_sub_epic_with_other_work_open_is_not_implemented(sandbox):
    install_wavework(sandbox)
    _, result = run(sandbox, t2t="nested", nt="gate")  # stops in e2e-x1.2; e2e-x1.1.1 never ran
    assert result["result"] == "stopped" and "implemented" not in result
    assert result["partial_branch"] == "claude/task-11111111"
    assert "bd dolt push" not in bd_calls(sandbox)


@needs_image
def test_revision_that_stops_at_the_final_checks_stays_stopped(sandbox):
    install_wavework(sandbox)
    _, result = run(sandbox, t2t="chain", nt="gate", extra_env={"TASKPOD_SAVE_PARTIAL": "0"})
    assert result["result"] == "stopped" and "implemented" not in result


@needs_image
def test_continued_run_that_stops_with_every_bead_implemented_reports_it(sandbox):
    """The orchestrator then opens a draft pull request for the earlier attempts' commits."""
    install_wavework(sandbox)
    _, first = run(sandbox, t2t="chain", nt="commit-all")
    assert first["result"] == "plan_limit"
    (sandbox / "out" / "bd-calls").unlink()
    proc, result = run(sandbox, t2t="chain", nt="stopped",
                       extra_env={"TASKPOD_CONTINUE_BRANCH": "claude/task-11111111"})
    assert (result["result"], result.get("implemented")) == ("stopped", True), proc.stdout
    assert result["commit"] == first["commit"]
    assert "frontend checks cannot run" in result["summary"]  # the pull request says what is open
    # Oldest first: bd refuses to close e2e-x1.2 while e2e-x1.1, which it depends on, is open.
    assert "closed beads already committed on claude/task-11111111: e2e-x1.1 e2e-x1.2" in proc.stdout
    assert bd_calls(sandbox)[-1] == "bd dolt push"
    nt = claude_calls(sandbox)[-1]
    system = nt[nt.index("--append-system-prompt") + 1]
    assert "may exist only on that branch" in system and "claude/task-11111111" in system


@needs_image
def test_continued_run_that_stops_with_an_open_bead_stays_stopped(sandbox):
    install_wavework(sandbox)
    _, first = run(sandbox, t2t="two", nt="commit-one")
    assert first["result"] == "plan_limit"
    _, result = run(sandbox, t2t="two", nt="stopped", extra_env={"TASKPOD_CONTINUE_BRANCH": "claude/task-11111111"})
    assert result["result"] == "stopped" and "implemented" not in result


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
def test_stopped_next_task_is_stopped(sandbox):
    """next-task ended on its own without finishing the epic: not an error, the agent handed over."""
    install_wavework(sandbox)
    _, result = run(sandbox, nt="stopped")
    assert result["result"] == "stopped"
    assert "child e2e-x1.1 is blocked" in result["summary"]
    assert remote_branches(sandbox) == ["main"]


@needs_image
def test_what_a_stopped_run_needs_survives_a_long_summary(sandbox):
    install_wavework(sandbox)
    _, result = run(sandbox, nt="needs")
    assert result["result"] == "stopped"
    assert result["summary"].startswith("TASKPOD_NEEDS decision: Keep the old API or drop it?\n\nnext-task stopped")
    assert result["summary"].count("TASKPOD_NEEDS") == 1
    nt = claude_calls(sandbox)[-1]
    assert "TASKPOD_NEEDS <kind>: <text>" in nt[nt.index("--append-system-prompt") + 1]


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


@needs_image
def test_sigterm_during_the_bead_push_keeps_the_ok_result(sandbox):
    install_wavework(sandbox)
    proc, result = run(sandbox, extra_env={"FAKE_BD_PUSH": "hang"}, stop_when_started=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert result["result"] == "ok" and "Epic e2e-x1 is done" in result["summary"]
    assert git("--git-dir", str(sandbox / "remote" / "repo.git"), "rev-parse", "claude/task-11111111") == result["commit"]


@needs_image
def test_epic_is_not_closed_when_beads_cannot_list_its_tasks(sandbox):
    install_wavework(sandbox)
    proc, result = run(sandbox, t2t="mixed", extra_env={"FAKE_BD_LIST": "fail-later"})
    assert result["result"] == "error" and "bd list failed" in result["summary"], proc.stdout + proc.stderr
    assert "database is locked" in proc.stdout + proc.stderr
    assert result["partial_branch"] == "claude/task-11111111"  # the sub-epic's work
    assert not any(call.startswith("bd close e2e-x1 ") for call in bd_calls(sandbox))


@needs_image
def test_closed_epic_whose_push_is_missing_keeps_its_commits(sandbox):
    install_wavework(sandbox)
    proc, result = run(sandbox, nt="unpushed")
    assert result["result"] == "stopped" and "were not pushed" in result["summary"], proc.stdout + proc.stderr
    assert git("--git-dir", str(sandbox / "remote" / "repo.git"), "show", f"{result['partial_branch']}:one.txt") == "one"


@needs_image
def test_unreadable_tracker_reports_the_error_of_bd(sandbox):
    install_wavework(sandbox)
    _, result = run(sandbox, extra_env={"FAKE_BD_SHOW": "skew"})
    assert result["result"] == "error"
    assert "bd could not read the epic" in result["summary"]
    assert "schema version mismatch: database is at v74" in result["summary"]
    assert "does not exist" not in result["summary"]
