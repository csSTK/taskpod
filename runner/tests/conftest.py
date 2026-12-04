import subprocess

import pytest


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def sandbox(tmp_path):
    """A bare 'remote' repository with one commit on main, plus mount directories."""
    remote = tmp_path / "remote" / "repo.git"
    seed = tmp_path / "seed"
    git("init", "-q", "--bare", "-b", "main", str(remote))
    git("init", "-q", "-b", "main", str(seed))
    (seed / "README.md").write_text("# Test repo\n")
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A", cwd=seed)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init", cwd=seed)
    git("push", "-q", str(remote), "main", cwd=seed)

    for d in ("out", "task", "secrets", "claude-secrets"):
        (tmp_path / d).mkdir()
    # The Claude credential as the orchestrator mounts it (/secrets/claude/token), no newline.
    (tmp_path / "claude-secrets" / "token").write_text("sk-ant-oat01-test")
    (tmp_path / "task" / "prompt.md").write_text("Add the line 'hello' to README.md\n")
    (tmp_path / "secrets" / "token").write_text("ghs_first_token_value_0000000000000000\n")
    for p in tmp_path.rglob("*"):
        p.chmod(0o777 if p.is_dir() else 0o666)
    tmp_path.chmod(0o777)
    return tmp_path
