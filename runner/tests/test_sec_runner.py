"""Runner hardening: the prompt on stdin, the credential through a file descriptor, and the
final commit that neither the project's Git hooks nor a stale index.lock can lose.

Needs Docker and the runner images, like test_runner.py and test_wavework.py."""

from test_runner import WORK, needs_image, remote_branches, remote_git, run_entrypoint
from test_wavework import claude_calls
from test_wavework import needs_image as needs_wavework_image
from test_wavework import install_wavework, run as run_wavework

# Above Linux's 128 KiB cap on one argument (MAX_ARG_STRLEN), in multi-byte characters.
BIG_PROMPT = "Add the line 'hello' to README.md.\n" + "Kontext: Größe ändern. " * 7000 + "\nEND OF PROMPT"


def _big_prompt(sandbox):
    (sandbox / "task" / "prompt.md").write_text(BIG_PROMPT)
    assert len(BIG_PROMPT.encode()) > 140 * 1024


# Finding: prompt as one argument

@needs_image
def test_prompt_above_the_argument_limit_goes_in_on_stdin(sandbox):
    _big_prompt(sandbox)
    proc, result = run_entrypoint(sandbox, "edit")
    assert result["result"] == "ok", proc.stdout + proc.stderr
    prompt = (sandbox / "out" / "claude-prompt").read_text()
    assert prompt.endswith(BIG_PROMPT) and "Do not run `git push`" in prompt
    argv = (sandbox / "out" / "claude-argv").read_text().split("\0")[:-1]
    assert argv == ["-p", "--output-format", "stream-json", "--verbose", "--max-turns", "7",
                    "--dangerously-skip-permissions"]


@needs_image
def test_scope_prompt_above_the_argument_limit(sandbox):
    _big_prompt(sandbox)
    proc, result = run_entrypoint(sandbox, "scope", extra_env={"TASKPOD_PIPELINE": "scope"})
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert (sandbox / "out" / "claude-prompt").read_text() == BIG_PROMPT


@needs_wavework_image
def test_wavework_prompt_above_the_argument_limit(sandbox):
    install_wavework(sandbox)
    _big_prompt(sandbox)
    proc, result = run_wavework(sandbox)
    assert result["result"] == "ok", proc.stdout + proc.stderr
    t2t = claude_calls(sandbox)[0]
    assert t2t[1].startswith("/text-to-task Add the line") and BIG_PROMPT in t2t[1]


# Finding: the Claude credential in the environment

@needs_image
def test_token_reaches_claude_through_a_file_descriptor_only(sandbox):
    proc, result = run_entrypoint(sandbox, "edit")
    assert result["result"] == "ok", proc.stdout + proc.stderr
    credential = (sandbox / "out" / "claude-credential").read_text()
    assert credential == "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR=sk-ant-oat01-test"
    env = (sandbox / "out" / "claude-env").read_text()
    assert "sk-ant-" not in env
    assert "CLAUDE_CODE_OAUTH_TOKEN=" not in env and "ANTHROPIC_API_KEY" not in env


@needs_image
def test_api_key_reaches_claude_through_a_file_descriptor_only(sandbox):
    (sandbox / "claude-secrets" / "token").write_text("sk-ant-api03-test")
    proc, result = run_entrypoint(sandbox, "edit", extra_env={"TASKPOD_MODEL_AUTH": "api_key"})
    assert result["result"] == "ok", proc.stdout + proc.stderr
    credential = (sandbox / "out" / "claude-credential").read_text()
    assert credential == "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR=sk-ant-api03-test"
    assert "sk-ant-" not in (sandbox / "out" / "claude-env").read_text()


@needs_image
def test_no_token_file_and_no_variable_is_token_rejected(sandbox):
    (sandbox / "claude-secrets" / "token").unlink()
    _, result = run_entrypoint(sandbox, "edit")
    assert result["result"] == "token_rejected" and "No Claude token" in result["summary"]
    assert remote_branches(sandbox) == ["main"]


# Finding: the final commit under the project's hooks, a stale index.lock and the ERR trap

@needs_image
def test_failing_git_hooks_do_not_lose_the_run(sandbox):
    proc, result = run_entrypoint(sandbox, "hooks")
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert remote_git(sandbox, "rev-parse", WORK) == result["commit"]
    assert remote_git(sandbox, "log", "-1", "--format=%s", WORK) == "Add hello to README"
    assert "hello" in remote_git(sandbox, "show", f"{WORK}:README.md")
    assert "failed" not in proc.stdout + proc.stderr.replace("pre-receive", "")


@needs_image
def test_stale_index_lock_is_removed_before_the_commit(sandbox):
    proc, result = run_entrypoint(sandbox, "lock")
    assert result["result"] == "ok", proc.stdout + proc.stderr
    assert "removed a stale" in proc.stdout
    assert "hello" in remote_git(sandbox, "show", f"{WORK}:README.md")


@needs_image
def test_unexpected_failure_after_the_agent_still_saves_its_work(sandbox):
    # The lock is held by a running git, so it stays and the runner's `git add` fails: the ERR
    # trap must save what the agent did (its own commit) as partial work, not drop it.
    proc, result = run_entrypoint(sandbox, "busy_lock")
    assert result["result"] == "error", proc.stdout + proc.stderr
    assert "failed unexpectedly" in result["summary"]
    assert "git is running; leaving it" in proc.stdout
    assert result["partial_branch"] == WORK
    assert remote_git(sandbox, "log", "-1", "--format=%s", WORK) == "agent commit"
    assert remote_git(sandbox, "rev-parse", WORK) == result["commit"]
