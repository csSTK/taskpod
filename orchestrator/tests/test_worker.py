"""Reconcile loop against a real Postgres and an in-memory cluster and Git host.

These cover the orchestrator side of the M1 acceptance tests. The same scenarios run end to end
against kind in tests/e2e.
"""

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import CLAUDE_TOKEN, make_settings
from taskpod import service
from taskpod.db import repo
from taskpod.db.models import Task, TaskEvent, User
from taskpod.git.base import PullRequestSpec
from taskpod.k8s.jobs import ANNOTATION_GIT_TOKEN_MINTED
from taskpod.questions import encode_answers, parse_questions
from taskpod.redact import Redactor
from taskpod.worker import Worker


async def submit(sessions, user, *, repo_name="acme/shop", ticket_key=None, pipeline="plain") -> uuid.UUID:
    async with sessions() as s, s.begin():
        task = await repo.create_task(s, user=user, repo=repo_name, title="Add a line to README",
                                      prompt="Add the line 'hello' to README.md", pipeline=pipeline,
                                      ticket_key=ticket_key)
        return task.id


async def load(sessions, task_id) -> Task:
    async with sessions() as s:
        return await s.get(Task, task_id)


async def events(sessions, task_id) -> list[str]:
    async with sessions() as s:
        rows = await s.execute(select(TaskEvent).where(TaskEvent.task_id == task_id).order_by(TaskEvent.id))
        return [f"[{e.stage}] {e.line}" for e in rows.scalars()]


def ok_message(commit="abc123", summary="Added hello to README."):
    return json.dumps({"result": "ok", "commit": commit, "summary": summary})


async def test_task_runs_to_pull_request_and_cleans_up(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user, ticket_key="SHOP-142")

    await worker.tick()
    task = await load(sessions, task_id)
    assert task.status == "starting"
    assert task.isolation == "plain"
    assert task.job_name == f"taskpod-task-{task_id.hex[:8]}-1"
    assert task.work_branch == f"claude/SHOP-142-{task_id.hex[:8]}"
    secret = cluster.secrets[task.job_name]
    assert secret.data["claude-token"] == CLAUDE_TOKEN
    assert secret.data["git-token"] == git.minted[0]
    assert secret.owner == cluster.jobs[task.job_name].state.uid

    cluster.start_pod(task.job_name)
    cluster.log(task.job_name, "[taskpod] cloning acme/shop (main)")
    await worker.tick()
    assert (await load(sessions, task_id)).status == "running"

    cluster.log(task.job_name, "claude: done")
    cluster.terminate(task.job_name, ok_message())
    await worker.tick()
    task = await load(sessions, task_id)
    # PR opened in the same tick as pushing is reached, or the next one
    if task.status == "pushing":
        await worker.tick()
        task = await load(sessions, task_id)
    assert task.status == "done"
    assert task.pr_url == "https://github.com/acme/shop/pull/1"
    assert task.commit_sha == "abc123"

    pr, _ = git.prs[task.work_branch]
    assert pr.title == "SHOP-142: Add a line to README"
    assert pr.base == "main" and pr.head == task.work_branch
    assert "Added hello to README." in pr.body
    assert "Alice Example" in pr.body and str(task_id) in pr.body
    assert "needs human review" in pr.body

    # M1 test 2: nothing left behind
    assert cluster.jobs == {} and cluster.secrets == {}
    log = await events(sessions, task_id)
    assert "[runner] [taskpod] cloning acme/shop (main)" in log
    assert "[runner] claude: done" in log
    # The worker opens the task page's last step itself (BUILD_SPEC 10.6)
    text = "\n".join(log)
    assert text.index("runner finished") < text.index("[orchestrator] TASKPOD_STEP pr Open pull request") \
        < text.index("pull request https://")


async def test_no_changes(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.terminate(name, json.dumps({"result": "no_changes", "summary": "Nothing to do."}), exit_code=1)
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason) == ("failed", "no_changes")
    assert cluster.jobs == {} and cluster.secrets == {}
    assert git.prs == {}


async def test_timeout(sessions, user, cluster, git):
    worker = Worker(make_settings(task_timeout_seconds=30), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    assert cluster.jobs[name].manifest["spec"]["activeDeadlineSeconds"] == 1800 + 30
    cluster.start_pod(name)
    await worker.tick()
    cluster.deadline(name)
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason) == ("failed", "timeout")
    assert name not in cluster.jobs


async def test_wavework_uses_its_own_timeout(sessions, user, cluster, git):
    worker = Worker(make_settings(task_timeout_seconds=30, wavework_timeout_seconds=7200), sessions, cluster, git)
    task_id = await submit(sessions, user, pipeline="wavework")
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    spec = cluster.jobs[name].manifest["spec"]
    assert spec["activeDeadlineSeconds"] == 1800 + 7200
    assert spec["template"]["spec"]["containers"][0]["image"] == "taskpod-runner-wavework:test"


async def test_token_rejected(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.terminate(name, json.dumps({
        "result": "token_rejected", "summary": "Failed to authenticate. API Error: 401 OAuth access token is invalid.",
    }), exit_code=1)
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason) == ("failed", "token_rejected")


async def test_tokens_never_reach_events_or_logs(sessions, user, cluster, git, caplog):
    caplog.set_level(logging.DEBUG)
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    git_token = cluster.secrets[name].data["git-token"]
    cluster.start_pod(name)
    cluster.log(name, f"leaked: CLAUDE_CODE_OAUTH_TOKEN={CLAUDE_TOKEN}")
    cluster.log(name, f"leaked: password={git_token}")
    cluster.terminate(name, json.dumps({"result": "error", "summary": f"oops {CLAUDE_TOKEN} {git_token}"}), 1)
    await worker.tick()

    text = "\n".join(await events(sessions, task_id))
    task = await load(sessions, task_id)
    for token in (CLAUDE_TOKEN, git_token):
        assert token not in text
        assert token not in (task.failure_detail or "")
        assert token not in caplog.text
    assert "[REDACTED]" in text


async def test_restart_while_running_reaches_terminal_state(sessions, user, cluster, git):
    first = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await first.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.log(name, "line before restart")
    await first.tick()
    assert (await load(sessions, task_id)).status == "running"

    # The orchestrator is killed; a fresh process with no memory takes over.
    del first
    second = Worker(make_settings(), sessions, cluster, git)
    cluster.log(name, "line after restart")
    cluster.terminate(name, ok_message())
    await second.tick()
    await second.tick()
    task = await load(sessions, task_id)
    assert task.status == "done"
    log = await events(sessions, task_id)
    assert log.count("[runner] line before restart") == 1
    assert log.count("[runner] line after restart") == 1
    assert len(git.minted) == 1  # no second Job was created


async def test_restart_between_pushing_and_pr_saved_does_not_open_a_second_pr(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.terminate(name, ok_message())
    await worker.reconcile_pod_task(task_id)
    task = await load(sessions, task_id)
    assert task.status == "pushing"
    # Simulate: PR created on GitHub, then crash before the URL was stored.
    await git.open_pull_request(PullRequestSpec(
        repo=task.repo, title="t", body="b", base=task.base_branch, head=task.work_branch))
    await Worker(make_settings(), sessions, cluster, git).tick()
    assert (await load(sessions, task_id)).status == "done"
    assert len(git.prs) == 1


async def test_git_token_is_refreshed_while_running(sessions, user, cluster, git):
    worker = Worker(make_settings(git_token_refresh_seconds=60), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    await worker.tick()
    assert cluster.secrets[name].data["git-token"] == git.minted[0]

    old = (datetime.now(timezone.utc) - timedelta(seconds=61)).isoformat()
    cluster.secrets[name].annotations[ANNOTATION_GIT_TOKEN_MINTED] = old
    await worker.tick()
    assert len(git.minted) == 2
    assert cluster.secrets[name].data["git-token"] == git.minted[1]
    assert cluster.secrets[name].annotations[ANNOTATION_GIT_TOKEN_MINTED] != old


async def test_same_ticket_twice_gets_two_branches(sessions, user, cluster, git):
    a = await load(sessions, await submit(sessions, user, ticket_key="SHOP-142"))
    b = await load(sessions, await submit(sessions, user, ticket_key="SHOP-142"))
    assert a.work_branch != b.work_branch
    assert a.work_branch.startswith("claude/SHOP-142-") and b.work_branch.startswith("claude/SHOP-142-")


async def test_parallel_limits(sessions, user, cluster, git):
    worker = Worker(make_settings(max_parallel_per_user=2, wavework_max_parallel_per_user=1),
                    sessions, cluster, git)
    w1 = await submit(sessions, user, pipeline="wavework")
    w2 = await submit(sessions, user, pipeline="wavework")
    p1 = await submit(sessions, user)
    p2 = await submit(sessions, user)
    await worker.promote_queued()
    statuses = {t: (await load(sessions, t)).status for t in (w1, w2, p1, p2)}
    assert statuses == {w1: "starting", w2: "queued", p1: "starting", p2: "queued"}


async def test_failed_pod_without_result_waits_for_job_condition(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.terminate(name, None, exit_code=137)
    await worker.tick()
    assert (await load(sessions, task_id)).status == "running"
    cluster.fail_job(name, "DeadlineExceeded")
    await worker.tick()
    assert (await load(sessions, task_id)).failure_reason == "timeout"


async def test_crashed_pod_is_pod_error(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.log(name, "TASKPOD_STEP claude Run Claude Code")  # the agent ran: not an early death
    cluster.terminate(name, None, exit_code=137)
    cluster.fail_job(name, "BackoffLimitExceeded")
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason) == ("failed", "pod_error")


async def test_image_pull_error_fails_fast(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    cluster.image_error((await load(sessions, task_id)).job_name)
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason) == ("failed", "pod_error")


async def test_missing_user_token(sessions, user, cluster, git):
    cluster.user_secrets.clear()
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason) == ("failed", "no_token")


async def test_pr_failure(sessions, user, cluster, git):
    git.fail_pr = True
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.terminate(name, ok_message())
    await worker.tick()
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason) == ("failed", "pr_failed")


async def test_git_host_outage_does_not_fail_a_finished_task(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    git.down = True
    await worker.tick()  # no Git token: the task waits in `starting`
    assert (await load(sessions, task_id)).status == "starting" and cluster.jobs == {}
    git.down = False
    await worker.tick()
    assert cluster.jobs == {}  # still pausing
    worker._git_retries.clear()
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.terminate(name, ok_message())
    git.down = True
    await worker.tick()
    await worker.tick()
    assert (await load(sessions, task_id)).status == "pushing"
    (retry,) = worker._git_retries.values()
    assert retry.tries == 1 and retry.next_at > retry.since
    git.down = False
    retry.next_at = 0
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.attempt) == ("done", 1) and task.pr_url and worker._git_retries == {}


async def test_pr_failure_is_retried_without_a_new_run(sessions, user, cluster, git, monkeypatch):
    settings = make_settings()
    worker = Worker(settings, sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    before = await load(sessions, task_id)
    cluster.start_pod(before.job_name)
    cluster.terminate(before.job_name, ok_message())
    git.down = True
    monkeypatch.setattr("taskpod.worker.GIT_RETRY_SECONDS", 0)
    await worker.tick()
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason) == ("failed", "pr_failed") and "HTTP 502" in task.failure_detail
    git.down = False
    async with sessions() as s, s.begin():
        await service.rerun_task(s, settings, await s.get(User, user.id), str(task_id))
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.attempt, task.work_branch) == ("done", 1, before.work_branch)
    assert task.pr_url and task.failure_reason is None and cluster.jobs == {}


async def test_fresh_rerun_after_pr_failure_starts_over(sessions, user, cluster, git):
    git.fail_pr = True
    settings = make_settings()
    worker = Worker(settings, sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.terminate(name, ok_message())
    await worker.tick()
    await worker.tick()
    async with sessions() as s, s.begin():
        await service.rerun_task(s, settings, await s.get(User, user.id), str(task_id), fresh=True)
    task = await load(sessions, task_id)
    assert (task.status, task.attempt, task.continue_branch) == ("queued", 2, None)


async def test_needs_input_reads_questions_and_frees_the_slot(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user, pipeline="wavework")
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.log(name, 'TASKPOD_QUESTIONS ["Which PDF?","Which format?"]')
    cluster.terminate(name, json.dumps({"result": "needs_input"}), exit_code=1)
    await worker.tick()
    task = await load(sessions, task_id)
    assert task.status == "needs_input"
    assert json.loads(task.questions) == ["Which PDF?", "Which format?"]
    assert cluster.jobs == {} and cluster.secrets == {}
    async with sessions() as s:
        assert await repo.active_counts(s, user.id) == (0, 0)


async def test_sweep_removes_leftovers_but_never_a_live_secret(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    live = (await load(sessions, task_id)).job_name
    cluster.secrets[live].created -= timedelta(days=2)  # older than any timeout

    # A per-task Secret and Job left behind by a crashed attempt
    await cluster.create_secret({"metadata": {"name": "taskpod-task-dead0000-1",
                                              "labels": {"taskpod/task-id": str(uuid.uuid4())}},
                                 "stringData": {}})
    await cluster.create_job({"metadata": {"name": "taskpod-task-dead0000-1",
                                           "labels": {"taskpod/task-id": str(uuid.uuid4())}}})
    await worker.sweep()
    assert "taskpod-task-dead0000-1" not in cluster.secrets
    assert "taskpod-task-dead0000-1" not in cluster.jobs
    assert live in cluster.secrets and live in cluster.jobs


async def test_named_runtime_class_missing_fails_task(sessions, user, cluster, git):
    worker = Worker(make_settings(runtime_class="gvisor"), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason) == ("failed", "internal")


async def _ask(worker, cluster, sessions, task_id, questions: list) -> str:
    """Run the current attempt until it ends in needs_input with these questions."""
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.log(name, "TASKPOD_QUESTIONS " + json.dumps(questions))
    cluster.terminate(name, json.dumps({"result": "needs_input"}), exit_code=1)
    await worker.tick()
    assert (await load(sessions, task_id)).status == "needs_input"
    return name


async def answer(sessions, task_id, text):
    async with sessions() as s, s.begin():
        task = await s.get(Task, task_id, with_for_update=True)
        await repo.answer_task(s, task, text, Redactor())


async def test_answers_requeue_as_next_attempt_and_reach_the_prompt(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user, pipeline="wavework")

    first = await _ask(worker, cluster, sessions, task_id, ["Which PDF?"])
    await answer(sessions, task_id, "The invoice PDF.")
    task = await load(sessions, task_id)
    assert (task.status, task.attempt, task.job_name) == ("queued", 2, None)

    second = await _ask(worker, cluster, sessions, task_id, ["Which date format?"])
    assert second != first and second.endswith("-2")  # no name clash with the first attempt
    await answer(sessions, task_id, "ISO 8601.")

    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.attempt, task.job_name.endswith("-3")) == ("starting", 3, True)
    prompt = cluster.secrets[task.job_name].data["prompt.md"]
    assert prompt.startswith("Add the line 'hello' to README.md")
    # M1b test 8: both rounds reach the third run, in order
    assert prompt.index("### Round 1") < prompt.index("- Which PDF?") < prompt.index("The invoice PDF.")
    assert prompt.index("### Round 2") < prompt.index("- Which date format?") < prompt.index("ISO 8601.")
    assert prompt.index("The invoice PDF.") < prompt.index("### Round 2")
    log = await events(sessions, task_id)
    assert log.count("[answers] The invoice PDF.") == 1 and log.count("[answers] ISO 8601.") == 1


async def test_structured_answers_reach_the_prompt(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user, pipeline="wavework")
    question = {"id": "fmt", "question": "Which date format?",
                "options": [{"label": "ISO 8601", "recommended": True}, {"label": "German"}]}
    await _ask(worker, cluster, sessions, task_id, [question])
    async with sessions() as s, s.begin():
        task = await s.get(Task, task_id, with_for_update=True)
        stored = encode_answers(parse_questions(task.questions), [{"id": "fmt", "choice": "German", "note": ""}])
        await repo.answer_task(s, task, stored, Redactor())
    await worker.tick()
    task = await load(sessions, task_id)
    prompt = cluster.secrets[task.job_name].data["prompt.md"]
    assert "1. Which date format?\n   Answer: German" in prompt


async def test_answer_only_for_needs_input(sessions, user, cluster, git):
    task_id = await submit(sessions, user)
    with pytest.raises(repo.NotWaitingForInput):
        await answer(sessions, task_id, "too early")


async def test_long_questions_are_stored_complete(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user, pipeline="wavework")
    questions = [f"Question {i}: " + "x" * 100 for i in range(60)]
    await _ask(worker, cluster, sessions, task_id, questions)
    task = await load(sessions, task_id)
    assert len(task.questions.encode()) > 4096
    assert json.loads(task.questions) == questions


async def test_pipeline_comes_from_repo_settings(sessions, user):
    settings = make_settings(repo_pipelines={"acme/shop": "wavework"})
    assert settings.pipeline_for("acme/shop") == "wavework"
    assert settings.pipeline_for("acme/other") == "plain"
