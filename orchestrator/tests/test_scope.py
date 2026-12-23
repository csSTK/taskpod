"""Scoping chats (BUILD_SPEC 15.1): parsing, the worker's agent turns, the page and the API."""

import json
import uuid

import pytest
from kubernetes.client.rest import ApiException
from sqlalchemy import select

from conftest import CLAUDE_TOKEN, make_settings
from taskpod import scope, service
from taskpod.db import repo
from taskpod.db.models import ScopeMessage, ScopeSession, Task
from taskpod.k8s import jobs
from taskpod.worker import Worker
import test_web
from test_web import csrf

web = test_web.web  # the shared app fixture

DRAFT = {"title": "Transit plans (backend)", "summary": "TransitRouter plus a Transitous client.",
         "scope": ["TransitRouter protocol", "Transitous client"], "out_of_scope": ["Frontend"],
         "decisions": ["Split backend and frontend"], "open_questions": ["Timeout behaviour"],
         "task_text": "Add a TransitRouter protocol in integrations/routing/ ..."}
TURN = {"reply": "I read docs/research/transit.md. How should a slow Transitous be handled?",
        "options": [{"label": "5 s timeout, no plan", "recommended": True}, {"label": "Retry once"}],
        "draft": DRAFT}


# Parsing (no database)

def test_parse_turn_from_the_marker_line():
    lines = ["[taskpod] cloning", "tool: Bash cat docs/research/transit.md", "TASKPOD_SCOPE " + json.dumps(TURN)]
    turn = scope.parse_turn(lines, "ignored summary")
    assert turn.reply.startswith("I read docs/research/transit.md")
    assert turn.options == [{"label": "5 s timeout, no plan", "recommended": True},
                            {"label": "Retry once", "recommended": False}]
    assert turn.draft["open_questions"] == ["Timeout behaviour"] and turn.draft["task_text"].startswith("Add a")


def test_parse_turn_without_marker_uses_the_final_message():
    turn = scope.parse_turn(["claude: hello"], "Here is my answer.\nTASKPOD_SCOPE {broken")
    assert (turn.reply, turn.options, turn.draft) == ("Here is my answer.", [], None)
    assert scope.parse_turn([], None).reply == "The agent ended without a reply."
    # An unreadable marker falls back the same way
    assert scope.parse_turn(["TASKPOD_SCOPE {not json"], "Fallback.").reply == "Fallback."


def test_draft_and_options_are_normalized():
    draft = scope.normalize_draft({"title": 5, "scope": "not a list", "decisions": ["a", {"x": 1}, " b "],
                                   "evil": "dropped", "task_text": "t" * 130_000})
    assert draft["title"] == "5" and draft["scope"] == [] and draft["decisions"] == ["a", "b"]
    assert "evil" not in draft and len(draft["task_text"]) == scope.MAX_TASK_TEXT
    options = scope.normalize_options([{"label": "a", "recommended": True}, {"label": "b", "recommended": True},
                                       "a", "c", None])
    assert options == [{"label": "a", "recommended": True}, {"label": "b", "recommended": False},
                       {"label": "c", "recommended": False}]
    assert scope.load_draft("{oops") == scope.normalize_draft(None)


def test_prompt_holds_the_conversation_and_draft():
    prompt = scope.compose_prompt("acme/shop", "dev", [("user", "Next: transit plans."), ("agent", "Split it?"),
                                                      ("error", "sandbox failed")], DRAFT)
    assert "acme/shop (branch dev)" in prompt and "read-only sandbox" in prompt
    assert prompt.index("### User\n\nNext: transit plans.") < prompt.index("### You\n\nSplit it?")
    assert "sandbox failed" not in prompt
    assert '"open_questions": [\n    "Timeout behaviour"' in prompt and "TASKPOD_SCOPE {" in prompt


def test_scope_job_is_read_only_and_named_apart():
    settings = make_settings(scope_max_turns=40)
    run = scope.ScopeRun(id=uuid.uuid4(), user_id=uuid.uuid4(), repo="acme/shop", base_branch="dev", attempt=3)
    m = jobs.job_manifest(run, settings, runtime_class=None)
    assert m["metadata"]["name"] == f"taskpod-scope-{run.short_id}-3"
    assert m["metadata"]["labels"][jobs.LABEL_KIND] == "scope"
    container = m["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e.get("value") for e in container["env"]}
    assert env["TASKPOD_PIPELINE"] == "scope" and env["TASKPOD_MAX_TURNS"] == "40"
    assert container["image"] == settings.runner_image
    assert m["spec"]["activeDeadlineSeconds"] == settings.start_timeout_seconds + settings.scope_timeout_seconds
    assert m["metadata"]["annotations"][jobs.ANNOTATION_TIME_LIMIT] == str(settings.scope_timeout_seconds)
    assert "TASKPOD_TIME_LIMIT_SECONDS" not in env  # nothing to save: the Job's deadline ends a turn


# Worker: one Job per agent turn

async def _scope(sessions, user, message="Next: transit plans. Help me scope it.") -> uuid.UUID:
    async with sessions() as s, s.begin():
        u = await s.get(type(user), user.id)
        u.accepted_notice_at = repo.now()
        sc = await service.create_scope(s, make_settings(), u, repo_name="acme/shop", message=message,
                                        base_branch="dev")
        return sc.id


async def _load(sessions, sid):
    async with sessions() as s:
        sc = await s.get(ScopeSession, sid)
        msgs = (await s.execute(select(ScopeMessage).where(ScopeMessage.session_id == sid)
                                .order_by(ScopeMessage.id))).scalars().all()
        return sc, msgs


async def test_agent_turn_runs_in_a_read_only_job_and_updates_the_draft(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    sid = await _scope(sessions, user)
    await worker.tick()
    sc, _ = await _load(sessions, sid)
    assert (sc.status, sc.turn, sc.job_name) == ("running", 1, f"taskpod-scope-{sid.hex[:8]}-1")
    secret = cluster.secrets[sc.job_name].data
    assert secret["claude-token"] == CLAUDE_TOKEN
    assert secret["git-token"].startswith("ghs_read")  # contents: read only
    assert "Next: transit plans. Help me scope it." in secret["prompt.md"]

    await worker.sweep()
    assert sc.job_name in cluster.jobs  # a running turn is never swept

    cluster.start_pod(sc.job_name)
    cluster.log(sc.job_name, "tool: Bash cat docs/research/transit.md")
    cluster.log(sc.job_name, "TASKPOD_SCOPE " + json.dumps(TURN))
    cluster.terminate(sc.job_name, json.dumps({"result": "ok", "summary": "x"}))
    await worker.tick()
    sc, msgs = await _load(sessions, sid)
    assert sc.status == "idle" and cluster.jobs == {} and cluster.secrets == {}
    agent = msgs[-1]
    assert agent.role == "agent" and agent.text == TURN["reply"]
    assert json.loads(agent.options)[0] == {"label": "5 s timeout, no plan", "recommended": True}
    assert json.loads(agent.tools) == ["Bash cat docs/research/transit.md"]
    assert json.loads(sc.draft)["title"] == "Transit plans (backend)"

    # The next turn gets the whole conversation and the current draft
    async with sessions() as s, s.begin():
        u = await s.get(type(user), user.id)
        await service.add_scope_message(s, make_settings(), u, str(sid), "5 s timeout, no plan")
    await worker.tick()
    sc, _ = await _load(sessions, sid)
    prompt = cluster.secrets[sc.job_name].data["prompt.md"]
    assert sc.job_name.endswith("-2")
    assert prompt.index("Help me scope it.") < prompt.index(TURN["reply"]) < prompt.index("5 s timeout, no plan")
    assert '"title": "Transit plans (backend)"' in prompt


async def test_failed_turn_becomes_an_error_message(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    sid = await _scope(sessions, user)
    await worker.tick()
    sc, _ = await _load(sessions, sid)
    cluster.start_pod(sc.job_name)
    cluster.terminate(sc.job_name, json.dumps({"result": "token_rejected"}), exit_code=1)
    await worker.tick()
    sc, msgs = await _load(sessions, sid)
    assert sc.status == "idle" and sc.draft is None
    assert msgs[-1].role == "error" and "token was rejected" in msgs[-1].text


async def test_timeout_and_one_turn_at_a_time_per_user(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    first = await _scope(sessions, user)
    second = await _scope(sessions, user, "Another idea.")
    await worker.tick()
    (a, _), (b, _) = await _load(sessions, first), await _load(sessions, second)
    assert sorted([a.status, b.status]) == ["queued", "running"]
    running = a if a.status == "running" else b
    cluster.deadline(running.job_name)
    await worker.tick()
    sc, msgs = await _load(sessions, running.id)
    assert sc.status == "idle" and "took longer than" in msgs[-1].text
    await worker.tick()
    other = await _load(sessions, (b if running is a else a).id)
    assert other[0].status == "running"


# Page and API

async def test_scope_page_flow_and_task_from_draft(web, cluster, git):
    client, app, settings = web
    c = await client("ann", token=True)
    assert "Start chat" in (await c.get("/scope")).text
    r = await c.post("/scope", data={"csrf_token": c.csrf, "repo": "acme/shop", "base_branch": "main",
                                     "message": "Scope the date format change."})
    assert r.status_code == 303
    sid = r.headers["location"].rsplit("/", 1)[1]
    page = (await c.get(f"/scope/{sid}")).text
    assert "Scope the date format change." in page and 'hx-trigger="every 2s"' in page  # waiting for the agent
    r = await c.post(f"/scope/{sid}/messages", data={"csrf_token": c.csrf, "message": "too early"})
    assert r.status_code == 409

    async with app.state.sessions() as s, s.begin():
        sc = await s.get(ScopeSession, uuid.UUID(sid))
        sc.status, sc.draft = "idle", json.dumps(DRAFT)
        s.add(ScopeMessage(session_id=sc.id, role="agent", text=TURN["reply"], options=json.dumps(TURN["options"])))
    page = (await c.get(f"/scope/{sid}")).text
    assert "every 2s" not in page and "5 s timeout, no plan · recommended" in page
    assert "Timeout behaviour" in page and "1 open question" in page and 'id="create-task"' in page

    other = await client("bob", token=True)
    assert (await other.get(f"/scope/{sid}")).status_code == 404  # chats are private

    r = await c.post(f"/scope/{sid}/task", data={"csrf_token": c.csrf})
    assert r.status_code == 303 and r.headers["location"].startswith("/tasks/")
    async with app.state.sessions() as s:
        task = await s.get(Task, uuid.UUID(r.headers["location"].rsplit("/", 1)[1]))
        sc = await s.get(ScopeSession, uuid.UUID(sid))
    assert (task.title, task.prompt, task.repo) == (DRAFT["title"], DRAFT["task_text"], "acme/shop")
    assert sc.task_id == task.id and sc.status == "closed"
    again = await c.post(f"/scope/{sid}/task", data={"csrf_token": c.csrf})  # a second click: the same task
    assert again.status_code == 303 and again.headers["location"] == f"/tasks/{task.id}"
    async with app.state.sessions() as s:
        assert len((await s.execute(select(Task))).scalars().all()) == 1


async def test_scope_api(web, cluster, git):
    client, app, settings = web
    c = await client("ann", token=True)
    r = await c.post("/api/scopes", json={"repo": "acme/shop", "message": "Scope it."}, headers=csrf(c))
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == "queued" and body["messages"][0] == {**body["messages"][0], "role": "user",
                                                                   "text": "Scope it."}
    assert (await c.post("/api/scopes", json={"repo": "evil/repo", "message": "x"}, headers=csrf(c))).status_code == 403
    assert (await c.post("/api/scopes", json={"repo": "acme/shop", "message": "  "}, headers=csrf(c))).status_code == 422
    sid = body["scope_id"]
    async with app.state.sessions() as s, s.begin():
        sc = await s.get(ScopeSession, uuid.UUID(sid))
        sc.status, sc.draft = "idle", json.dumps(DRAFT)
    got = (await c.get(f"/api/scopes/{sid}")).json()
    assert got["readiness"] == {"ready": False, "open": 1, "has_text": True}
    r = await c.post(f"/api/scopes/{sid}/task", json={"title": "Edited", "prompt": "Edited text."}, headers=csrf(c))
    assert r.status_code == 201 and r.json()["title"] == "Edited"
    assert [x["scope_id"] for x in (await c.get("/api/scopes")).json()["scopes"]] == [sid]
    no_token = await client("carl")
    r = await no_token.post("/api/scopes", json={"repo": "acme/shop", "message": "x"}, headers=csrf(no_token))
    assert r.status_code == 409 and r.json()["code"] == "no_token"


def test_long_drafts_are_kept_and_cuts_are_named():
    def turn(draft):
        return scope.parse_turn(["TASKPOD_SCOPE " + json.dumps({"reply": "r", "draft": draft})], None)

    long = turn({"task_text": "t" * 26_000, "open_questions": ["q"] * 12})
    assert len(long.draft["task_text"]) == 26_000 and long.cut == ()
    assert turn({"task_text": "t" * 100_001, "open_questions": ["q"] * 13, "scope": ["s" * 2001]}).cut == (
        "task text", "scope", "open questions")


def test_prompt_leaves_out_the_middle_of_a_very_long_chat():
    messages = [("user", "THE GOAL")] + [("agent", f"m{i:03d} " + "x" * 9_000) for i in range(60)]
    prompt = scope.compose_prompt("acme/shop", "dev", messages, DRAFT)
    assert len(prompt.encode()) < scope.MAX_CONVERSATION + 10_000
    assert "THE GOAL" in prompt and "m059 " in prompt and "m010 " not in prompt
    assert "[27 older messages left out" in prompt
    assert "left out" not in scope.compose_prompt("acme/shop", "dev", messages[:20], DRAFT)


async def test_cut_draft_is_said_in_the_chat(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    sid = await _scope(sessions, user)
    await worker.tick()
    sc, _ = await _load(sessions, sid)
    cluster.start_pod(sc.job_name)
    cluster.log(sc.job_name, "TASKPOD_SCOPE " + json.dumps({"reply": "r", "draft": {"scope": ["s"] * 13}}))
    cluster.terminate(sc.job_name, json.dumps({"result": "ok"}))
    await worker.tick()
    _, msgs = await _load(sessions, sid)
    assert [m.role for m in msgs] == ["user", "agent", "error"] and "was cut: scope." in msgs[-1].text


async def test_turn_the_cluster_refuses_ends_with_an_error(sessions, user, cluster, git, monkeypatch):
    status = 500

    async def refuse(manifest):
        raise ApiException(status=status, reason="Forbidden")

    monkeypatch.setattr(cluster, "create_secret", refuse)
    worker = Worker(make_settings(), sessions, cluster, git)
    sid = await _scope(sessions, user)
    await worker.tick()
    assert (await _load(sessions, sid))[0].status == "queued"  # may pass: tried again
    status = 403
    next(iter(worker._kube_retries.values())).next_at = 0
    await worker.tick()
    sc, msgs = await _load(sessions, sid)
    assert sc.status == "idle" and msgs[-1].role == "error" and "HTTP 403: Forbidden" in msgs[-1].text


async def test_busy_chat_can_be_closed(web, cluster, git):
    client, app, settings = web
    c = await client("ann", token=True)
    r = await c.post("/scope", data={"csrf_token": c.csrf, "repo": "acme/shop", "message": "Scope it."})
    url = r.headers["location"]
    worker = Worker(settings, app.state.sessions, cluster, git)
    await worker.tick()
    assert len(cluster.jobs) == 1 and 'id="stop-scope"' in (await c.get(url)).text
    assert (await c.post(f"{url}/close", data={"csrf_token": c.csrf})).status_code == 303
    await worker.tick()
    assert cluster.jobs == {} and cluster.secrets == {}
    assert "This chat is closed." in (await c.get(url)).text


async def test_chat_stops_when_its_repository_is_no_longer_allowed(sessions, user, cluster, git):
    sid = await _scope(sessions, user)
    elsewhere = make_settings(allowed_repos=("acme/other",))
    await Worker(elsewhere, sessions, cluster, git).tick()
    sc, msgs = await _load(sessions, sid)
    assert sc.status == "idle" and cluster.jobs == {} and git.minted == []
    assert "no longer an allowed repository" in msgs[-1].text
    async with sessions() as s, s.begin():
        with pytest.raises(service.ServiceError) as exc:
            await service.add_scope_message(s, elsewhere, await s.get(type(user), user.id), str(sid), "more")
    assert exc.value.code == "repo_not_allowed"
