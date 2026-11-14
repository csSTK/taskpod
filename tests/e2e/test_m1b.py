"""M1b acceptance tests (BUILD_SPEC section 18) against kind, with the real wavework skills.

Same setup as test_m1.py. The test repo must have wavework and beads installed on `main` and a
branch `no-wavework` without them. Each wavework run is a real planning + implementation
session on the seeded user's plan (a few minutes each).

Covered below at the level where they can be tested reliably (a real model decides itself
whether to ask, how many questions, and how long they are):
  test 7 (questions > 4096 bytes):  runner/tests/test_wavework.py, orchestrator test_worker.py
  test 8 (two rounds of questions): orchestrator test_worker.py
  limits and wavework timeout:      orchestrator test_worker.py
"""

import json
import os
import subprocess

import pytest

from test_m1 import (NS_SYSTEM, REPO, github, set_env, show, submit, taskpod, unset_env,
                     wait_no_leftovers)

pytestmark = pytest.mark.skipif(os.environ.get("TASKPOD_E2E") != "1", reason="set TASKPOD_E2E=1 and run kind-up.sh")


@pytest.fixture(scope="module")
def wavework_repo():
    set_env(TASKPOD_REPO_PIPELINES=json.dumps({REPO: "wavework"}), TASKPOD_WAVEWORK_TIMEOUT_SECONDS="2400")
    yield
    unset_env("TASKPOD_REPO_PIPELINES", "TASKPOD_WAVEWORK_TIMEOUT_SECONDS")


def ref(name: str) -> str:
    out = subprocess.run(["git", "ls-remote", f"https://github.com/{REPO}.git", name],
                         capture_output=True, text=True, check=True).stdout.split()
    return out[0] if out else ""


def answer(task_id: str, text: str) -> dict:
    out = taskpod("answer", task_id, "--answers", text, "--wait", "--timeout", "2400")
    return json.loads(out.strip().splitlines()[-1])


CLEAR_TASK = ("Add a function applyDiscount(cents, percent) to src/invoice.mjs. It returns the amount in "
              "integer cents after taking off `percent` percent, rounded half up to the nearest cent. "
              "percent must be a number from 0 to 100; anything else throws a RangeError. "
              "Add tests in test/invoice.test.mjs.")


# 1, 2, 3
def test_clear_task_runs_through_wavework_to_a_pull_request(wavework_repo):
    main_before, beads_before = ref("refs/heads/main"), ref("refs/dolt/data")
    task = submit("Add applyDiscount", CLEAR_TASK)
    assert task["pipeline"] == "wavework"
    assert task["status"] == "done", task

    number = task["pr_url"].rsplit("/", 1)[1]
    with github() as gh:
        commits = gh.get(f"/repos/{REPO}/pulls/{number}/commits").json()
        files = [f["filename"] for f in gh.get(f"/repos/{REPO}/pulls/{number}/files").json()]
    messages = [c["commit"]["message"] for c in commits]
    # produced by wavework: per-child commits carry the bead id, e.g. "... (e2e-abc.1)"
    assert any("(e2e-" in m for m in messages), messages
    assert "src/invoice.mjs" in files and "test/invoice.test.mjs" in files

    assert ref("refs/heads/main") == main_before  # the PR is the only change
    assert ref("refs/dolt/data") != beads_before  # the epic and children reached the tracker
    wait_no_leftovers(task["task_id"])


# 4
def test_vague_task_asks_and_finishes_after_answers(wavework_repo):
    task = submit("Improve invoices", "Make the invoices better.")
    assert task["status"] == "needs_input", task
    questions = json.loads(show(task["task_id"])["questions"])
    assert isinstance(questions, list) and questions
    wait_no_leftovers(task["task_id"])

    done = answer(task["task_id"],
                  "Add a function formatDate(date) to src/invoice.mjs that returns the date as YYYY-MM-DD "
                  "in UTC, with tests in test/invoice.test.mjs. Nothing else.")
    assert done["status"] == "done", done
    assert done["attempt"] == 2


# 5
def test_repo_without_wavework_fails_before_any_model_call(wavework_repo):
    task = submit("No wavework", "Add a line to README.md.", "--base-branch", "no-wavework")
    assert (task["status"], task["failure_reason"]) == ("failed", "pipeline_not_installed")
    events = subprocess.run(
        ["kubectl", "-n", NS_SYSTEM, "exec", "statefulset/taskpod-postgres", "--", "psql", "-U", "taskpod",
         "-At", "-c", f"SELECT line FROM task_events WHERE task_id = '{task['task_id']}'"],
        capture_output=True, text=True, check=True).stdout
    assert "running text-to-task" not in events and "claude:" not in events


# 6
def test_same_repo_on_plain_still_passes(wavework_repo):
    set_env(TASKPOD_REPO_PIPELINES="{}")
    task = submit("Add a line to README", "Append a new line 'Hello again from Taskpod' to README.md.")
    assert task["pipeline"] == "plain"
    assert task["status"] == "done", task
    with github() as gh:
        files = gh.get(f"/repos/{REPO}/pulls/{task['pr_url'].rsplit('/', 1)[1]}/files").json()
    assert any(f["filename"] == "README.md" for f in files)


def test_no_tokens_in_wavework_events():
    claude_token = open(os.environ["TASKPOD_E2E_CLAUDE_TOKEN_FILE"]).read().strip()
    events = subprocess.run(
        ["kubectl", "-n", NS_SYSTEM, "exec", "statefulset/taskpod-postgres", "--", "psql", "-U", "taskpod",
         "-At", "-c", "SELECT line FROM task_events"], capture_output=True, text=True, check=True).stdout
    assert claude_token not in events and "ghs_" not in events
