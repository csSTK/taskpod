"""Factory pipelines (docs/factories.md): settings, Job env, limits, rulesets and pages."""

import json
import uuid

import httpx
import pytest

from conftest import CLAUDE_TOKEN, make_settings
from taskpod import repos
from taskpod.config import ConfigError, FactoryConfig, Settings
from taskpod.db.models import Task
from taskpod.k8s import jobs
from taskpod.ui.routes import pipeline_steps
from taskpod.worker import Worker
from test_units import REQUIRED_ENV
from test_worker import load, submit
from test_web import PASSWORD, TASK, app_for, csrf, login, make_user

MANIFEST = {"requires": [".speckit/config.yaml"], "steps": [
    {"id": "specify", "title": "Specify", "prompt": "/specify {task}", "questions": True},
    {"id": "implement", "title": "Implement", "prompt": "/implement"}]}


def env_with(factories: dict, **extra) -> dict:
    return {**REQUIRED_ENV, "TASKPOD_FACTORIES": json.dumps(factories), **extra}


def speckit(**kw) -> FactoryConfig:
    return FactoryConfig(**{"name": "speckit", "image": "reg.io/speckit:1", "manifest": MANIFEST, **kw})


# Settings

def test_factories_from_env():
    s = Settings.from_env(env_with(
        {"speckit": {"image": "reg.io/speckit:1", "timeoutSeconds": 7200, "maxParallelPerUser": 1,
                     "description": "Spec first", "rulesetExclude": ["speckit-sync"]},
         "lite": {"manifest": MANIFEST}},
        TASKPOD_REPO_PIPELINES='{"acme/shop": "speckit", "acme/lib": "wavework"}',
        TASKPOD_PIPELINE_DEFAULT="lite"))
    assert s.pipelines == ("plain", "wavework", "speckit", "lite")
    assert s.pipeline_for("acme/shop") == "speckit" and s.pipeline_for("acme/x") == "lite"
    assert s.image_for("acme/shop", "speckit") == "reg.io/speckit:1"
    assert s.image_for("acme/x", "lite") == s.runner_image  # no image: the base runner
    assert s.timeout_for("speckit") == 7200 and s.timeout_for("lite") == s.task_timeout_seconds
    assert s.max_parallel_for("speckit") == 1 and s.max_parallel_for("lite") is None
    assert s.max_timeout_seconds == 7200
    assert s.factories["lite"].steps == [("specify", "Specify"), ("implement", "Implement")]
    # wavework is unchanged.
    assert s.image_for("acme/lib", "wavework") == s.runner_image_wavework
    assert s.max_parallel_for("wavework") == s.wavework_max_parallel_per_user
    assert s.max_parallel_for("plain") is None


def test_factory_from_the_runner_image_needs_no_settings():
    s = Settings.from_env(env_with({"example": {}}, TASKPOD_REPO_PIPELINES='{"acme/shop": "example"}'))
    assert s.image_for("acme/shop", "example") == s.runner_image
    assert s.factories["example"].manifest is None


def test_repo_images_still_win_over_a_factorys_image():
    s = make_settings(factories={"speckit": speckit()}, sandbox_repo_images={"acme/shop": "reg.io/node:1"})
    assert s.image_for("acme/shop", "speckit") == "reg.io/node:1"


@pytest.mark.parametrize("factories, message", [
    ({"Bad_Name": {"image": "a/b"}}, "not a valid factory name"),
    ({"wavework": {"image": "a/b"}}, "not a valid factory name"),
    ({"scope": {"image": "a/b"}}, "not a valid factory name"),
    ({"x": {"image": "not an image!"}}, "image reference"),
    ({"x": {"image": "a/b", "timeoutSeconds": -1}}, "whole number"),
    ({"x": {"image": "a/b", "rulesetExclude": ["../main"]}}, "branch names"),
    ({"x": {"manifest": {"steps": []}}}, "at least one step"),
    ({"x": {"manifest": {"steps": [{"id": "Bad Id", "prompt": "p"}]}}}, "lowercase"),
    ({"x": {"manifest": {"steps": [{"id": "a"}]}}}, "needs a prompt"),
    ({"x": {"manifest": {"steps": [{"id": "a", "prompt": "p"}, {"id": "a", "prompt": "q"}]}}}, "unique"),
    ({"x": {"manifest": {"git": "github", "steps": [{"id": "a", "prompt": "p"}]}}}, "git must be"),
    ({"x": {"manifest": {"script": "factory.sh", "steps": [{"id": "a", "prompt": "p"}]}}}, "script"),
])
def test_invalid_factories_fail_at_startup(factories, message):
    with pytest.raises(ConfigError, match=message):
        Settings.from_env(env_with(factories))


def test_repo_pipeline_must_name_a_defined_factory():
    with pytest.raises(ConfigError, match="TASKPOD_REPO_PIPELINES"):
        Settings.from_env(env_with({}, TASKPOD_REPO_PIPELINES='{"acme/shop": "speckit"}'))
    with pytest.raises(ConfigError, match="TASKPOD_PIPELINE_DEFAULT"):
        Settings.from_env(env_with({}, TASKPOD_PIPELINE_DEFAULT="speckit"))


# Job

def _task(**kw) -> Task:
    base = dict(id=uuid.UUID("12345678-0000-0000-0000-000000000000"), user_id=uuid.uuid4(), title="Fix it",
                prompt="p", repo="acme/shop", base_branch="main", work_branch="claude/task-12345678",
                pipeline="speckit", attempt=1)
    return Task(**{**base, **kw})


def _env(manifest: dict) -> dict:
    return {e["name"]: e.get("value") for e in manifest["spec"]["template"]["spec"]["containers"][0]["env"]}


def test_job_runs_the_factory_pipeline_with_its_image_and_timeout():
    settings = make_settings(factories={"speckit": speckit(timeout_seconds=7200)})
    m = jobs.job_manifest(_task(), settings, runtime_class=None)
    env = _env(m)
    assert env["TASKPOD_PIPELINE"] == "factory" and env["TASKPOD_FACTORY"] == "speckit"
    assert json.loads(env["TASKPOD_FACTORY_MANIFEST"]) == MANIFEST
    assert m["spec"]["template"]["spec"]["containers"][0]["image"] == "reg.io/speckit:1"
    assert m["spec"]["activeDeadlineSeconds"] == 1800 + 7200


def test_job_without_an_inline_manifest_leaves_it_to_the_image():
    settings = make_settings(factories={"speckit": speckit(manifest=None)})
    env = _env(jobs.job_manifest(_task(), settings, runtime_class=None))
    assert env["TASKPOD_FACTORY"] == "speckit" and "TASKPOD_FACTORY_MANIFEST" not in env


def test_merge_fix_of_a_factory_task_runs_the_plain_pipeline():
    settings = make_settings(factories={"speckit": speckit()})
    env = _env(jobs.job_manifest(_task(merge_state="fixing", continue_branch="claude/task-12345678"),
                                 settings, runtime_class=None))
    assert env["TASKPOD_PIPELINE"] == "plain" and "TASKPOD_FACTORY" not in env


def test_wavework_job_is_unchanged():
    settings = make_settings(factories={"speckit": speckit()})
    env = _env(jobs.job_manifest(_task(pipeline="wavework"), settings, runtime_class=None))
    assert env["TASKPOD_PIPELINE"] == "wavework" and "TASKPOD_FACTORY" not in env


# Rulesets and pages

def test_ruleset_leaves_the_factorys_sync_branches_open():
    settings = make_settings(factories={"speckit": speckit(ruleset_exclude=("speckit-sync",))},
                             repo_pipelines={"acme/shop": "speckit", "acme/lib": "wavework"})
    exclude = repos.rulesets(settings, "acme/shop", "1")["taskpod-sandbox"]["conditions"]["ref_name"]["exclude"]
    assert exclude == ["refs/heads/claude/**", "refs/heads/speckit-sync"]
    lib = repos.rulesets(settings, "acme/lib", "1")["taskpod-sandbox"]["conditions"]["ref_name"]["exclude"]
    assert "refs/heads/__dolt_remote_info__" in lib


def test_planned_steps():
    settings = make_settings(factories={"speckit": speckit(), "boxed": speckit(name="boxed", manifest=None)})
    assert [i for i, _ in pipeline_steps(settings, "speckit")] == ["clone", "specify", "implement", "push", "pr"]
    assert [i for i, _ in pipeline_steps(settings, "boxed")] == ["clone", "push", "pr"]
    assert [i for i, _ in pipeline_steps(settings, "wavework")][:3] == ["clone", "beads", "plan"]
    assert pipeline_steps(settings, "gone") == []


# Worker

async def test_factory_parallel_limit(sessions, user, cluster, git):
    settings = make_settings(max_parallel_per_user=3, factories={"speckit": speckit(max_parallel_per_user=1)})
    worker = Worker(settings, sessions, cluster, git)
    f1 = await submit(sessions, user, pipeline="speckit")
    f2 = await submit(sessions, user, pipeline="speckit")
    p1 = await submit(sessions, user)
    await worker.promote_queued()
    statuses = {t: (await load(sessions, t)).status for t in (f1, f2, p1)}
    assert statuses == {f1: "starting", f2: "queued", p1: "starting"}


async def test_task_of_a_removed_factory_fails_clearly(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user, pipeline="speckit")
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.failure_reason) == ("failed", "pipeline_not_installed")
    assert "speckit" in task.failure_detail


async def test_factory_task_runs_and_reads_questions(sessions, user, cluster, git):
    worker = Worker(make_settings(factories={"speckit": speckit()}), sessions, cluster, git)
    task_id = await submit(sessions, user, pipeline="speckit")
    await worker.tick()
    name = (await load(sessions, task_id)).job_name
    assert _env(cluster.jobs[name].manifest)["TASKPOD_FACTORY"] == "speckit"
    cluster.start_pod(name)
    cluster.log(name, "TASKPOD_STEP specify Specify")
    cluster.log(name, 'TASKPOD_QUESTIONS ["Which database?"]')
    cluster.terminate(name, json.dumps({"result": "needs_input"}), exit_code=1)
    await worker.tick()
    task = await load(sessions, task_id)
    assert task.status == "needs_input" and "Which database?" in task.questions


# Pages

@pytest.fixture
async def client_for_factories(sessions, cluster, git):
    app, _ = app_for(sessions, cluster, git, factories={"speckit": speckit()},
                     repo_pipelines={"acme/shop": "speckit"})
    clients = []

    async def client(name, *, admin=False, token=False):
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver")
        clients.append(c)
        await make_user(sessions, name, admin=admin)
        await login(c, name, PASSWORD)
        await c.post("/api/me/accept-notice", headers=csrf(c))
        if token:
            assert (await c.put("/api/me/token", json={"token": CLAUDE_TOKEN}, headers=csrf(c))).status_code == 200
        return c

    yield client
    for c in clients:
        await c.aclose()


async def test_admin_page_lists_factories(client_for_factories):
    c = await client_for_factories("root", admin=True)
    page = (await c.get("/admin")).text
    assert 'id="factories"' in page
    assert "speckit" in page and "reg.io/speckit:1" in page and "Specify → Implement" in page
    assert "acme/shop" in page


async def test_task_page_shows_the_factorys_steps(client_for_factories):
    c = await client_for_factories("ann", token=True)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    assert task["pipeline"] == "speckit"
    page = (await c.get(f"/tasks/{task['id']}")).text
    assert '"title": "Specify"' in page and '"id": "implement"' in page
