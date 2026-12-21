"""Keep the work of a failed run (BUILD_SPEC 9 and 10.3): the runner pushes partial work to the
work branch, the task records it, and "Run again" continues on it unless the user starts fresh."""

import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from conftest import make_settings
from taskpod import service
from taskpod.db.models import Task, TaskAttempt, User
from taskpod.git.base import Comparison
from taskpod.worker import Worker, parse_termination_message
import test_web
from test_web import TASK, csrf

from test_worker import events, load, ok_message, submit

web = test_web.web  # the shared app fixture


def env_of(cluster, name) -> dict:
    return {e["name"]: e.get("value") for e in
            cluster.jobs[name].manifest["spec"]["template"]["spec"]["containers"][0]["env"]}


async def fail_with_partial(worker, cluster, sessions, task_id, result="max_turns", *, branch=None):
    await worker.tick()
    task = await load(sessions, task_id)
    cluster.start_pod(task.job_name)
    await worker.tick()
    cluster.terminate(task.job_name, json.dumps({
        "result": result, "commit": "wip123", "summary": "limit",
        "partial_branch": branch or task.work_branch}), exit_code=1)
    await worker.tick()
    return await load(sessions, task_id)


async def rerun(sessions, user, task_id, *, fresh=False):
    async with sessions() as s, s.begin():
        return await service.rerun_task(s, make_settings(), user, str(task_id), fresh=fresh)


async def test_partial_work_is_recorded_and_run_again_continues_on_it(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    task = await fail_with_partial(worker, cluster, sessions, task_id)
    branch = task.work_branch
    assert (task.status, task.failure_reason, task.continue_branch, task.commit_sha) == (
        "failed", "max_turns", branch, "wip123")
    assert git.prs == {}  # partial work never gets a pull request
    assert f"[orchestrator] partial work saved on {branch} (wip123)" in await events(sessions, task_id)
    assert service.task_json(task)["partial_branch"] == branch

    again = await rerun(sessions, user, task_id)
    assert (again.status, again.attempt, again.work_branch, again.continue_branch) == ("queued", 2, branch, branch)
    await worker.tick()
    task = await load(sessions, task_id)
    env = env_of(cluster, task.job_name)
    assert env["TASKPOD_CONTINUE_BRANCH"] == branch and env["TASKPOD_WORK_BRANCH"] == branch
    assert "TASKPOD_SAVE_PARTIAL" not in env
    prompt = cluster.secrets[task.job_name].data["prompt.md"]
    assert prompt.startswith("Add the line 'hello' to README.md")
    assert "## Earlier partial work" in prompt and f"`{branch}`" in prompt

    cluster.start_pod(task.job_name)
    cluster.terminate(task.job_name, ok_message())
    await worker.tick()
    await worker.tick()
    task = await load(sessions, task_id)
    assert task.status == "done" and git.prs[branch][0].head == branch


async def test_plan_limit_pause_resumes_on_the_partial_work(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    task = await fail_with_partial(worker, cluster, sessions, task_id, "plan_limit")
    branch = task.work_branch
    assert (task.status, task.continue_branch) == ("waiting", branch)  # paused, not failed
    async with sessions() as s, s.begin():
        (await s.get(Task, task_id)).resume_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        (await s.get(User, user.id)).token_limited_until = None
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.attempt, task.work_branch) == ("starting", 2, branch)
    assert env_of(cluster, task.job_name)["TASKPOD_CONTINUE_BRANCH"] == branch
    assert "## Earlier partial work" in cluster.secrets[task.job_name].data["prompt.md"]


async def test_start_fresh_uses_a_new_branch_without_the_partial_work(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    first = await fail_with_partial(worker, cluster, sessions, task_id)
    again = await rerun(sessions, user, task_id, fresh=True)
    assert again.work_branch == first.work_branch + "-r2" and again.continue_branch is None
    await worker.tick()
    task = await load(sessions, task_id)
    assert "TASKPOD_CONTINUE_BRANCH" not in env_of(cluster, task.job_name)
    assert "Earlier partial work" not in cluster.secrets[task.job_name].data["prompt.md"]


async def test_continued_run_that_fails_again_keeps_the_branch(sessions, user, cluster, git):
    worker = Worker(make_settings(timeout_max_resumes=0), sessions, cluster, git)
    task_id = await submit(sessions, user)
    first = await fail_with_partial(worker, cluster, sessions, task_id)
    await rerun(sessions, user, task_id)
    task = await fail_with_partial(worker, cluster, sessions, task_id, "timeout")
    assert (task.failure_reason, task.work_branch, task.continue_branch) == ("timeout", first.work_branch,
                                                                            first.work_branch)
    again = await rerun(sessions, user, task_id)
    assert again.attempt == 3 and again.work_branch == first.work_branch


async def test_only_the_tasks_own_branch_is_accepted(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    task = await fail_with_partial(worker, cluster, sessions, task_id, branch="main")
    assert task.status == "failed" and task.continue_branch is None
    again = await rerun(sessions, user, task_id)
    assert again.work_branch.endswith("-r2")


async def test_runner_timeout_result(sessions, user, cluster, git):
    worker = Worker(make_settings(timeout_max_resumes=0, task_timeout_seconds=900), sessions, cluster, git)
    task_id = await submit(sessions, user)
    task = await fail_with_partial(worker, cluster, sessions, task_id, "timeout")
    assert (task.status, task.failure_reason, task.continue_branch) == ("failed", "timeout", task.work_branch)
    assert task.failure_detail == "The task reached its time limit of 900 seconds"


async def test_time_limit_continues_once_on_the_saved_work(sessions, user, cluster, git):
    worker = Worker(make_settings(task_timeout_seconds=900), sessions, cluster, git)
    task_id = await submit(sessions, user)
    task = await fail_with_partial(worker, cluster, sessions, task_id, "timeout")
    branch = task.work_branch
    assert (task.status, task.attempt, task.failure_reason, task.continue_branch) == ("queued", 2, None, branch)
    assert any("continuing on its saved work (1 of 1)" in e for e in await events(sessions, task_id))
    await worker.tick()
    task = await load(sessions, task_id)
    assert env_of(cluster, task.job_name)["TASKPOD_CONTINUE_BRANCH"] == branch
    assert "## Earlier partial work" in cluster.secrets[task.job_name].data["prompt.md"]
    # The second time limit in a row fails the task.
    task = await fail_with_partial(worker, cluster, sessions, task_id, "timeout")
    assert (task.status, task.attempt, task.failure_reason) == ("failed", 2, "timeout")
    assert "Gave up after 1 automatic continuation" in task.failure_detail
    async with sessions() as s:
        rows = (await s.execute(select(TaskAttempt).where(TaskAttempt.task_id == task_id)
                                .order_by(TaskAttempt.attempt))).scalars().all()
        assert [(r.trigger, r.end_reason) for r in rows] == [("submitted", "timeout"), ("timeout_resume", "timeout")]
    # Run again by a person: one more automatic continuation.
    await rerun(sessions, user, task_id)
    task = await fail_with_partial(worker, cluster, sessions, task_id, "timeout")
    assert (task.status, task.attempt) == ("queued", 4)


async def test_time_limit_without_saved_work_fails(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    task = await fail_with_partial(worker, cluster, sessions, task_id, "timeout", branch="main")  # not accepted
    assert (task.status, task.failure_reason, task.attempt) == ("failed", "timeout", 1)


async def test_hard_deadline_continues_on_a_branch_it_finds(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    task = await load(sessions, task_id)
    cluster.start_pod(task.job_name)
    await worker.tick()
    git.pushed_branches.add(task.work_branch)
    cluster.deadline(task.job_name)
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.attempt, task.continue_branch) == ("queued", 2, task.work_branch)


async def test_deadline_waits_for_the_stopping_pod_and_reads_its_result(sessions, user, cluster, git):
    worker = Worker(make_settings(timeout_max_resumes=0, task_timeout_seconds=900), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    await worker.tick()
    cluster.fail_job(name, "DeadlineExceeded")  # the pod got SIGTERM and is saving its work
    await worker.tick()
    assert (await load(sessions, task_id)).status == "running"
    task = await load(sessions, task_id)
    cluster.terminate(name, json.dumps({"result": "error", "summary": "The runner was stopped (SIGTERM)",
                                        "commit": "wip9", "partial_branch": task.work_branch}), exit_code=1)
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason, task.continue_branch) == ("failed", "timeout", task.work_branch)
    assert task.failure_detail == "The task ran longer than 900 seconds"


async def test_deadline_does_not_wait_forever_for_a_stuck_pod(sessions, user, cluster, git):
    worker = Worker(make_settings(task_timeout_seconds=900), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.fail_job(name, "DeadlineExceeded")
    async with sessions() as s, s.begin():
        (await s.get(Task, task_id)).started_at -= timedelta(seconds=900 + 120)
    await worker.tick()
    assert (await load(sessions, task_id)).failure_reason == "timeout"


async def test_pod_gone_without_result_finds_the_pushed_branch(sessions, user, cluster, git):
    worker = Worker(make_settings(timeout_max_resumes=0), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    task = await load(sessions, task_id)
    cluster.start_pod(task.job_name)
    await worker.tick()
    git.pushed_branches.add(task.work_branch)
    cluster.deadline(task.job_name)
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.failure_reason, task.continue_branch) == ("timeout", task.work_branch)
    assert f"[orchestrator] partial work found on {task.work_branch}" in await events(sessions, task_id)


async def test_pod_gone_without_result_and_without_branch(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    task = await load(sessions, task_id)
    cluster.start_pod(task.job_name)
    cluster.deadline(task.job_name)
    await worker.tick()
    assert (await load(sessions, task_id)).continue_branch is None


async def test_deleted_branch_is_no_longer_offered(sessions, user, cluster, git):
    worker = Worker(make_settings(branch_retention_days=0), sessions, cluster, git)
    task_id = await submit(sessions, user)
    task = await fail_with_partial(worker, cluster, sessions, task_id)
    await worker.delete_stale_branches()
    task = await load(sessions, task_id)
    assert task.branch_deleted_at is not None and service.task_json(task)["partial_branch"] is None
    again = await rerun(sessions, user, task_id)
    assert again.work_branch.endswith("-r2")


# Task page and API

async def test_task_page_offers_continue_and_start_fresh(web, cluster, git):
    client, app, settings = web
    c = await client("partial-a", token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    url, branch = f"/api/tasks/{task['id']}", task["work_branch"]
    await worker.tick()
    name = next(iter(cluster.jobs))
    cluster.start_pod(name)
    cluster.terminate(name, json.dumps({"result": "max_turns", "commit": "wip1", "partial_branch": branch}),
                      exit_code=1)
    await worker.tick()
    assert (await c.get(url)).json()["partial_branch"] == branch

    page = (await c.get(f"/tasks/{task['id']}")).text
    assert 'id="partial-work"' in page
    assert f'href="https://github.com/acme/shop/tree/{branch}"' in page
    assert f'href="https://github.com/acme/shop/compare/main...{branch}"' in page
    assert ">Continue</button>" in page and 'id="rerun-fresh"' in page

    # The page's default button continues on the branch.
    r = await c.post(f"/tasks/{task['id']}/rerun", data={"csrf_token": c.csrf})
    assert r.status_code == 303
    again = (await c.get(url)).json()
    assert (again["status"], again["attempt"], again["work_branch"]) == ("queued", 2, branch)
    page = (await c.get(f"/tasks/{task['id']}")).text
    assert 'id="partial-work"' not in page  # only shown while the task is failed or cancelled


async def test_api_rerun_fresh(web, cluster, git):
    client, app, settings = web
    c = await client("partial-b", token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    await worker.tick()
    name = next(iter(cluster.jobs))
    cluster.start_pod(name)
    cluster.terminate(name, json.dumps({"result": "max_turns", "partial_branch": task["work_branch"]}), exit_code=1)
    await worker.tick()
    again = (await c.post(f"/api/tasks/{task['id']}/rerun?fresh=1", headers=csrf(c))).json()
    assert again["work_branch"] == task["work_branch"] + "-r2" and again["partial_branch"] is None
    page = (await c.get(f"/tasks/{task['id']}")).text
    assert "Start fresh" not in page


async def test_agent_stopped_on_purpose_shows_as_a_warning(web, cluster, git):
    """A wavework run whose agent stopped before finishing (result `stopped`) fails softly: the
    task stays `failed` so Continue works, but the UI shows a yellow "Stopped" instead of red."""
    client, app, settings = web
    c = await client("partial-c", token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    url, branch = f"/api/tasks/{task['id']}", task["work_branch"]
    await worker.tick()
    name = next(iter(cluster.jobs))
    cluster.start_pod(name)
    cluster.terminate(name, json.dumps({"result": "stopped", "commit": "wip1", "partial_branch": branch,
                                        "summary": "next-task stopped before pushing. A must-fix is left."}),
                      exit_code=1)
    await worker.tick()
    data = (await c.get(url)).json()
    assert (data["status"], data["failure_reason"], data["display_status"]) == ("failed", "stopped", "stopped")
    assert data["partial_branch"] == branch

    page = (await c.get(f"/tasks/{task['id']}")).text
    assert 'class="task-icon s-stopped"' in page and 'aria-label="Stopped"' in page
    assert 'id="stopped-note"' in page and "error-card" not in page
    assert "Stopped, work saved" in page and ">Continue</button>" in page
    listing = (await c.get("/tasks")).text
    assert 's-stopped' in listing and "<code>stopped</code>" not in listing


def test_what_a_stopped_run_needs_is_read_from_its_summary():
    def parse(summary, result="stopped"):
        return parse_termination_message(json.dumps({"result": result, "summary": summary}))

    r = parse("TASKPOD_NEEDS decision: Keep the API?\n\nnext-task stopped.")
    assert (r.needs, r.summary) == ("Needs your decision: Keep the API?", "Needs your decision: Keep the API?\n\nnext-task stopped.")
    assert parse("TASKPOD_NEEDS other: Look.").needs == "Needs you: Look."
    for r in (parse("next-task stopped."), parse("TASKPOD_NEEDS decision:"), parse("TASKPOD_NEEDS fix: x", "error")):
        assert r.needs is None
    assert parse("next-task stopped.").summary == "next-task stopped."


async def test_inbox_says_what_a_stopped_task_needs(web, cluster, git):
    client, app, settings = web
    c = await client("partial-n", token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    await worker.tick()
    name = next(iter(cluster.jobs))
    cluster.start_pod(name)
    cluster.terminate(name, json.dumps({"result": "stopped", "summary":
                                        "TASKPOD_NEEDS decision: Keep <b>v1</b>?\n\nnext-task stopped."}), exit_code=1)
    await worker.tick()
    for page in ((await c.get("/")).text, (await c.get(f"/tasks/{task['id']}")).text):
        assert "Needs your decision: Keep &lt;b&gt;v1&lt;/b&gt;?" in page and "TASKPOD_NEEDS" not in page
        stopped = page.split('icon icon-stopped"', 1)[1].split("</svg>", 1)[0]
        assert "<rect" in stopped and "M8.5 8.5l7 7" not in stopped  # its own sign, not the failure's X


async def test_other_failures_stay_red(web, cluster, git):
    client, app, settings = web
    c = await client("partial-d", token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    await worker.tick()
    name = next(iter(cluster.jobs))
    cluster.start_pod(name)
    cluster.terminate(name, json.dumps({"result": "max_turns", "summary": "limit"}), exit_code=1)
    await worker.tick()
    data = (await c.get(f"/api/tasks/{task['id']}")).json()
    assert data["display_status"] == "failed"
    page = (await c.get(f"/tasks/{task['id']}")).text
    assert 'class="task-icon s-failed"' in page and 'id="stopped-note"' not in page


async def finish_continued_run(worker, cluster, sessions, task_id, result: str = "no_changes"):
    await worker.tick()
    task = await load(sessions, task_id)
    cluster.start_pod(task.job_name)
    await worker.tick()
    cluster.terminate(task.job_name, json.dumps({"result": result, "summary": "nothing left to do"}),
                      exit_code=1)
    await worker.tick()
    await worker.tick()
    return await load(sessions, task_id)


async def test_continued_run_without_new_commits_opens_a_pr_for_the_earlier_work(sessions, user, cluster, git):
    # The earlier attempts' commits are on the work branch but not on the base branch: a continued
    # run that finds nothing left to add must still get them a pull request.
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    first = await fail_with_partial(worker, cluster, sessions, task_id)
    branch = first.work_branch
    git.comparisons[(first.base_branch, branch)] = Comparison(status="ahead", ahead_by=3, behind_by=0,
                                                              head_sha="a" * 40)
    await rerun(sessions, user, task_id)
    task = await finish_continued_run(worker, cluster, sessions, task_id)
    assert (task.status, task.failure_reason, task.commit_sha) == ("done", None, "a" * 40)
    assert git.prs[branch][0].head == branch and task.pr_url
    assert task.summary == "nothing left to do"
    assert any("without new commits" in e for e in await events(sessions, task_id))


async def test_continued_run_without_new_commits_and_nothing_unmerged_is_no_changes(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await fail_with_partial(worker, cluster, sessions, task_id)
    await rerun(sessions, user, task_id)
    task = await finish_continued_run(worker, cluster, sessions, task_id)  # compare: identical
    assert (task.status, task.failure_reason) == ("failed", "no_changes") and git.prs == {}


async def test_continued_run_keeps_no_changes_when_the_compare_fails(sessions, user, cluster, git, monkeypatch):
    from taskpod.git.base import GitHostError

    async def down(*args, **kwargs):
        raise GitHostError("GitHub is down")

    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await fail_with_partial(worker, cluster, sessions, task_id)
    await rerun(sessions, user, task_id)
    monkeypatch.setattr(git, "compare", down)
    task = await finish_continued_run(worker, cluster, sessions, task_id)
    assert (task.status, task.failure_reason) == ("failed", "no_changes") and git.prs == {}
