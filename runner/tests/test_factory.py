"""Factory pipelines (runner/factory.sh, docs/factories.md) in the runner image, with a fake `claude`
(fake-claude-factory.sh). Factory packages are mounted at /factories (TASKPOD_FACTORY_ROOT).

Needs the image built as `taskpod-runner:dev` (or TASKPOD_TEST_RUNNER_IMAGE).
"""

import json
import subprocess

import pytest

from test_runner import IMAGE, git, push_earlier_work, remote_branches, run_entrypoint

needs_image = pytest.mark.skipif(
    subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode != 0,
    reason=f"docker image {IMAGE} not available")

TWO_STEPS = {
    "requires": [".factory/config.json"],
    "steps": [
        {"id": "plan", "title": "Plan", "prompt": "/plan {task}", "model": "opus", "questions": True,
         "output": "the id of the epic", "savePartial": False},
        {"id": "build", "title": "Build", "prompt": "/build {output:plan}", "model": "sonnet", "maxTurns": 300},
    ],
}


def setup_repo(sandbox, path=".factory/config.json"):
    """Commit the file the factory requires to the remote's main."""
    work = sandbox / "seed-factory"
    git("clone", "-q", str(sandbox / "remote" / "repo.git"), str(work))
    (work / path).parent.mkdir(parents=True, exist_ok=True)
    (work / path).write_text("{}\n")
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A", cwd=work)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "factory setup", cwd=work)
    git("push", "-q", "origin", "main", cwd=work)
    for p in (sandbox / "remote").rglob("*"):
        p.chmod(0o777 if p.is_dir() else 0o666)
    return git("rev-parse", "HEAD", cwd=work)


def package(sandbox, manifest, script=None, name="acme"):
    """A factory package directory, as an image would install it."""
    root = sandbox / "factories"
    (root / name).mkdir(parents=True, exist_ok=True)
    (root / name / "factory.json").write_text(json.dumps(manifest))
    if script is not None:
        (root / name / "factory.sh").write_text(script)
    for p in root.rglob("*"):
        p.chmod(0o777 if p.is_dir() else 0o666)
    return root


def run(sandbox, *, manifest=None, inline=None, fake=None, extra_env=None, name="acme"):
    env = {"TASKPOD_PIPELINE": "factory", "TASKPOD_FACTORY": name, "TASKPOD_FACTORY_ROOT": "/factories",
           **{f"FAKE_{k.upper()}": v for k, v in (fake or {}).items()}, **(extra_env or {})}
    if inline is not None:
        env["TASKPOD_FACTORY_MANIFEST"] = json.dumps(inline)
    root = package(sandbox, manifest, name=name) if manifest is not None else sandbox / "factories"
    root.mkdir(exist_ok=True)
    root.chmod(0o777)
    return run_entrypoint(sandbox, "unused", extra_env=env, fake_claude="fake-claude-factory.sh",
                          volumes=[f"{root}:/factories:ro"])


def claude_calls(sandbox) -> list[list[str]]:
    path = sandbox / "out" / "claude-args"
    if not path.exists():
        return []
    calls, current = [], []
    for arg in path.read_text().split("\0")[:-1]:
        if arg == "-p" and current:
            calls.append(current)
            current = []
        current.append(arg)
    calls.append(current)
    return calls


def flag(call, name):
    return call[call.index(name) + 1]


def step_lines(proc):
    return [line.split(" ", 2)[1] for line in proc.stdout.splitlines() if line.startswith("TASKPOD_STEP ")]


gd = lambda sandbox: ["--git-dir", str(sandbox / "remote" / "repo.git")]  # noqa: E731


@needs_image
def test_steps_run_in_order_and_the_result_is_pushed_to_the_work_branch(sandbox):
    main_before = setup_repo(sandbox)
    proc, result = run(sandbox, manifest=TWO_STEPS, fake={"plan": "output", "build": "edit"})
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert remote_branches(sandbox) == ["claude/task-11111111", "main"]
    assert git(*gd(sandbox), "rev-parse", "main") == main_before  # base branch untouched
    assert git(*gd(sandbox), "rev-parse", "claude/task-11111111") == result["commit"]
    assert git(*gd(sandbox), "log", "-1", "--format=%s", "claude/task-11111111") == "Add hello to README"
    assert step_lines(proc) == ["clone", "plan", "build", "push"]
    # Both sessions' summaries, under the step titles.
    assert "**Plan**" in result["summary"] and "**Build**" in result["summary"]
    assert result["usage"]["sessions"] == 2

    plan, build = claude_calls(sandbox)
    assert plan[1] == "/plan Add the line 'hello' to README.md"
    assert build[1] == "/build epic-42"  # the plan step's TASKPOD_OUTPUT
    assert flag(plan, "--model") == "opus" and flag(build, "--model") == "sonnet"
    assert flag(build, "--max-turns") == "300" and flag(plan, "--max-turns") == "7"
    assert "AskUserQuestion" in flag(plan, "--disallowedTools")
    assert "TASKPOD_QUESTIONS" in flag(plan, "--append-system-prompt")
    assert "TASKPOD_QUESTIONS" not in flag(build, "--append-system-prompt")
    assert "TASKPOD_OUTPUT" in flag(plan, "--append-system-prompt")


@needs_image
def test_inline_manifest_needs_no_package(sandbox):
    setup_repo(sandbox)
    proc, result = run(sandbox, inline={"steps": [{"id": "go", "prompt": "/go {task}"}]}, fake={"go": "commit"})
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert git(*gd(sandbox), "log", "-1", "--format=%s", "claude/task-11111111") == "go (bead-1)"


@needs_image
def test_missing_setup_in_the_repository_is_pipeline_not_installed(sandbox):
    proc, result = run(sandbox, manifest=TWO_STEPS)
    assert result["result"] == "pipeline_not_installed"
    assert ".factory/config.json" in result["summary"]
    assert claude_calls(sandbox) == []


@needs_image
def test_unknown_factory_is_pipeline_not_installed(sandbox):
    proc, result = run(sandbox, name="nope")
    assert result["result"] == "pipeline_not_installed"
    assert "nope" in result["summary"]


@pytest.mark.parametrize("manifest, problem", [
    ({"steps": []}, "steps or a script"),
    ({"steps": [{"id": "Bad Id", "prompt": "x"}]}, "id"),
    ({"steps": [{"id": "a", "prompt": "x"}, {"id": "a", "prompt": "y"}]}, "unique"),
    ({"git": "push-to-github", "steps": [{"id": "a", "prompt": "x"}]}, "git must be"),
])
@needs_image
def test_invalid_manifest_fails_before_any_session(sandbox, manifest, problem):
    setup_repo(sandbox)
    proc, result = run(sandbox, inline=manifest)
    assert result["result"] == "error"
    assert problem in result["summary"]
    assert claude_calls(sandbox) == []


@needs_image
def test_questions_end_the_run_with_needs_input(sandbox):
    setup_repo(sandbox)
    proc, result = run(sandbox, manifest=TWO_STEPS, fake={"plan": "questions"})
    assert result["result"] == "needs_input"
    line = next(x for x in proc.stdout.splitlines() if x.startswith("TASKPOD_QUESTIONS "))
    assert json.loads(line.split(" ", 1)[1])[0]["id"] == "db"
    assert remote_branches(sandbox) == ["main"]  # planning saves nothing
    assert len(claude_calls(sandbox)) == 1


@needs_image
def test_missing_output_fails_the_step(sandbox):
    setup_repo(sandbox)
    proc, result = run(sandbox, manifest=TWO_STEPS, fake={"plan": "nooutput"})
    assert result["result"] == "error"
    assert "TASKPOD_OUTPUT" in result["summary"]
    assert len(claude_calls(sandbox)) == 1


@needs_image
def test_failed_step_saves_partial_work(sandbox):
    setup_repo(sandbox)
    proc, result = run(sandbox, manifest=TWO_STEPS, fake={"plan": "output", "build": "half"})
    assert result["result"] == "max_turns", proc.stdout + proc.stderr
    assert result["partial_branch"] == "claude/task-11111111"
    assert git(*gd(sandbox), "log", "-1", "--format=%s", "claude/task-11111111").startswith("WIP (taskpod)")


@needs_image
def test_partial_work_keeps_the_factorys_worktrees(sandbox):
    setup_repo(sandbox)
    manifest = {"steps": [{"id": "build", "prompt": "/build {task}"}]}
    proc, result = run(sandbox, manifest=manifest, fake={"build": "worktree"})
    assert result["result"] == "max_turns", proc.stdout + proc.stderr
    files = git(*gd(sandbox), "ls-tree", "-r", "--name-only", "claude/task-11111111").split()
    assert "wip.txt" in files


@needs_image
def test_no_changes(sandbox):
    setup_repo(sandbox)
    proc, result = run(sandbox, manifest={"steps": [{"id": "build", "prompt": "/build"}]}, fake={"build": "noop"})
    assert result["result"] == "no_changes"
    assert remote_branches(sandbox) == ["main"]


@needs_image
def test_local_origin_pushes_what_reached_the_local_origin(sandbox):
    main_before = setup_repo(sandbox)
    manifest = {"git": "local-origin", "steps": [{"id": "ship", "prompt": "/ship {task}"}]}
    proc, result = run(sandbox, manifest=manifest, fake={"ship": "push"})
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert git(*gd(sandbox), "rev-parse", "main") == main_before  # the real base branch is untouched
    assert git(*gd(sandbox), "log", "-1", "--format=%s", "claude/task-11111111") == "ship"
    assert "local copy" in flag(claude_calls(sandbox)[0], "--append-system-prompt")


@needs_image
def test_local_origin_without_a_push_is_no_changes(sandbox):
    setup_repo(sandbox)
    manifest = {"git": "local-origin", "steps": [{"id": "ship", "prompt": "/ship"}]}
    proc, result = run(sandbox, manifest=manifest, fake={"ship": "noop"})
    assert result["result"] == "no_changes" and "partial_branch" not in result


@needs_image
@pytest.mark.parametrize("mode, file", [("commit", "ship.txt"), ("edit", "README.md")])
def test_local_origin_work_that_was_not_pushed_is_kept(sandbox, mode, file):
    setup_repo(sandbox)
    manifest = {"git": "local-origin", "steps": [{"id": "ship", "prompt": "/ship"}]}
    proc, result = run(sandbox, manifest=manifest, fake={"ship": mode})
    assert result["result"] == "stopped" and "without pushing" in result["summary"], proc.stdout + proc.stderr
    assert result["partial_branch"] == "claude/task-11111111"
    assert "from ship" in git(*gd(sandbox), "show", f"claude/task-11111111:{file}")


@needs_image
def test_rewritten_history_keeps_the_work(sandbox):
    setup_repo(sandbox)
    proc, result = run(sandbox, manifest={"steps": [{"id": "go", "prompt": "/go"}]}, fake={"go": "rewrite"})
    assert result["result"] == "error" and "rewrote the history" in result["summary"], proc.stdout + proc.stderr
    assert git(*gd(sandbox), "show", f"{result['partial_branch']}:go.txt") == "from go"


@needs_image
def test_failed_step_with_save_partial_false_saves_nothing(sandbox):
    setup_repo(sandbox)
    proc, result = run(sandbox, manifest=TWO_STEPS, fake={"plan": "half"})
    assert result["result"] == "max_turns" and "partial_branch" not in result, proc.stdout + proc.stderr
    assert remote_branches(sandbox) == ["main"]


@needs_image
def test_sigterm_after_the_push_keeps_the_ok_result(sandbox):
    setup_repo(sandbox)
    script = "factory_after_push() { touch /out/claude-started; sleep 600 & wait; }\n"
    root = package(sandbox, {"script": "factory.sh", "steps": [{"id": "go", "prompt": "/go"}]}, script=script)
    proc, result = run_entrypoint(
        sandbox, "unused", fake_claude="fake-claude-factory.sh", volumes=[f"{root}:/factories:ro"],
        stop_when_started=True,
        extra_env={"TASKPOD_PIPELINE": "factory", "TASKPOD_FACTORY": "acme", "TASKPOD_FACTORY_ROOT": "/factories"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert result["result"] == "ok"
    assert git(*gd(sandbox), "rev-parse", "claude/task-11111111") == result["commit"]


@needs_image
def test_continue_branch_builds_on_earlier_work(sandbox):
    setup_repo(sandbox)
    earlier = push_earlier_work(sandbox)
    proc, result = run(sandbox, inline={"steps": [{"id": "go", "prompt": "/go"}]},
                       extra_env={"TASKPOD_CONTINUE_BRANCH": "claude/task-11111111"})
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert git(*gd(sandbox), "rev-parse", "claude/task-11111111~1") == earlier


@needs_image
def test_script_runs_with_the_helpers(sandbox):
    setup_repo(sandbox)
    script = """
factory_before_steps() { echo "prepared" > prepared.txt; log "before steps"; }
factory_after_push() { echo "after push $1" > /out/after-push; }
"""
    root = package(sandbox, {"script": "factory.sh", "steps": [{"id": "go", "prompt": "/go"}]}, script=script)
    proc, result = run_entrypoint(
        sandbox, "unused", fake_claude="fake-claude-factory.sh", volumes=[f"{root}:/factories:ro"],
        extra_env={"TASKPOD_PIPELINE": "factory", "TASKPOD_FACTORY": "acme", "TASKPOD_FACTORY_ROOT": "/factories"})
    assert result["result"] == "ok", proc.stdout + proc.stderr
    files = git(*gd(sandbox), "ls-tree", "-r", "--name-only", "claude/task-11111111").split()
    assert "prepared.txt" in files
    assert (sandbox / "out" / "after-push").read_text().strip() == f"after push {result['commit']}"


@needs_image
def test_script_with_its_own_run_factory(sandbox):
    setup_repo(sandbox)
    script = """
run_factory() {
  factory_clone
  step custom "Custom step"
  echo custom > custom.txt
  factory_publish
}
"""
    root = package(sandbox, {"script": "factory.sh"}, script=script)
    proc, result = run_entrypoint(
        sandbox, "unused", fake_claude="fake-claude-factory.sh", volumes=[f"{root}:/factories:ro"],
        extra_env={"TASKPOD_PIPELINE": "factory", "TASKPOD_FACTORY": "acme", "TASKPOD_FACTORY_ROOT": "/factories"})
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert step_lines(proc) == ["clone", "custom", "push"]
    assert claude_calls(sandbox) == []


@needs_image
def test_script_outside_the_package_is_refused(sandbox):
    setup_repo(sandbox)
    proc, result = run(sandbox, manifest={"script": "../evil.sh", "steps": [{"id": "a", "prompt": "x"}]})
    assert result["result"] == "pipeline_not_installed"


@needs_image
def test_the_example_package(sandbox):
    """runner/factories/example, as the runner image ships it."""
    from test_runner import RUNNER
    proc, result = run_entrypoint(
        sandbox, "unused", fake_claude="fake-claude-factory.sh",
        volumes=[f"{RUNNER / 'factories'}:/factories:ro"],
        extra_env={"TASKPOD_PIPELINE": "factory", "TASKPOD_FACTORY": "example", "TASKPOD_FACTORY_ROOT": "/factories",
                   "FAKE_PLAN": "output", "FAKE_REVIEW": "commit"})
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert step_lines(proc) == ["clone", "plan", "implement", "review", "push"]
    plan, implement, review = claude_calls(sandbox)
    assert "acme/shop" in plan[1] and "Add the line 'hello' to README.md" in plan[1]
    assert "Edit" in flag(plan, "--disallowedTools")
    assert '("epic-42")' in implement[1]
    assert "git diff main...HEAD" in review[1]
