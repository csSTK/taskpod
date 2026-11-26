"""Wave view of wavework runs (BUILD_SPEC 10.6): deriving it from the runner's TASKPOD_WAVEWORK
lines, rendering it, and the task page and SSE stream that carry it."""

import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from conftest import CLAUDE_TOKEN
from taskpod import wavework
from taskpod.worker import Worker
from test_web import TASK, app_for, csrf, login, make_user

T0 = datetime(2026, 11, 26, 10, 0, tzinfo=timezone.utc)

BEADS = [
    {"k": "epic", "id": "e2e-x1", "title": "Discount epic"},
    {"k": "bead", "id": "e2e-x1.3", "title": "Cart discount", "status": "open", "deps": ["e2e-x1.1", "e2e-x1.2"]},
    {"k": "bead", "id": "e2e-x1.2", "title": "Round prices", "status": "open", "deps": []},
    {"k": "bead", "id": "e2e-x1.1", "title": "Discount line", "status": "open", "deps": []},
]
# What runner/waves.jq prints for runner/tests/fixtures/next_task_waves.from-source.jsonl
# (asserted in runner/tests/test_wavework.py), with the readable log lines in between.
SESSION = [
    "tool: Agent Implement e2e-x1.1",
    "tool: Agent Implement e2e-x1.2",
    {"k": "agent", "id": "toolu_a1", "desc": "Implement e2e-x1.1", "type": "implementer-sonnet", "model": None,
     "role": "implement", "bead": "e2e-x1.1"},
    {"k": "agent", "id": "toolu_a2", "desc": "Implement e2e-x1.2", "type": "implementer-haiku", "model": None,
     "role": "implement", "bead": "e2e-x1.2"},
    {"k": "agent_end", "id": "toolu_a1", "agent": "a1111111111111111", "status": "done"},
    {"k": "agent_end", "id": "toolu_a2", "agent": "a2222222222222222", "status": "done"},
    {"k": "agent", "id": "toolu_r1", "desc": "Review e2e-x1.1", "type": "implementer-sonnet", "model": None,
     "role": "review", "bead": "e2e-x1.1"},
    {"k": "agent", "id": "toolu_r2", "desc": "Review e2e-x1.2", "type": "implementer-sonnet", "model": None,
     "role": "review", "bead": "e2e-x1.2"},
    {"k": "agent_end", "id": "toolu_r1", "agent": "a3333333333333333", "status": "done"},
    {"k": "agent_end", "id": "toolu_r2", "agent": "a4444444444444444", "status": "done"},
    {"k": "commit", "beads": ["e2e-x1.1"]},
    {"k": "resume", "id": "toolu_m1", "agent": "a2222222222222222"},
    {"k": "agent_end", "id": "toolu_m1", "agent": "a2222222222222222", "status": "done"},
    {"k": "commit", "beads": ["e2e-x1.2"]},
    "tool: Agent Implement e2e-x1.3",
    {"k": "agent", "id": "toolu_a3", "desc": "Implement e2e-x1.3", "type": "implementer-sonnet", "model": None,
     "role": "implement", "bead": "e2e-x1.3"},
    {"k": "agent_end", "id": "toolu_a3", "agent": "a5555555555555555", "status": "running"},
    {"k": "agent_end", "id": "toolu_a3", "agent": "a5555555555555555", "status": "done"},
    {"k": "commit", "beads": ["e2e-x1.3"]},
    {"k": "agent", "id": "toolu_g1", "desc": "Full test gate", "type": "implementer-sonnet", "model": None,
     "role": "other", "bead": None},
    {"k": "agent_end", "id": "toolu_g1", "agent": "a6666666666666666", "status": "done"},
    {"k": "bead_status", "beads": ["e2e-x1.1", "e2e-x1.2", "e2e-x1.3"], "status": "closed"},
    {"k": "push"},
]
AFTER = [BEADS[0]] + [{**b, "status": "closed"} for b in BEADS[1:]]


def line(item) -> str:
    return item if isinstance(item, str) else wavework.MARKER + json.dumps(item)


def events(*items, attempt=1, start_id=1):
    """(id, at, stage, line) events, one second apart, opened by `starting attempt N`."""
    out = [(start_id, T0, "orchestrator", f"starting attempt {attempt} (job x)")]
    for k, item in enumerate(items, start=1):
        out.append((start_id + k, T0 + timedelta(seconds=k), "runner", line(item)))
    return out


def find(items, key, value):
    return next(x for x in items if x[key] == value)


def test_finished_run_has_two_waves():
    p = wavework.derive(events(*BEADS, *SESSION, *AFTER), "done")
    assert p["epic"] == {"id": "e2e-x1", "title": "Discount epic"}
    assert [[b["id"] for b in w["beads"]] for w in p["waves"]] == [["e2e-x1.1", "e2e-x1.2"], ["e2e-x1.3"]]
    assert [w["status"] for w in p["waves"]] == ["done", "done"]
    assert [w["commits"] for w in p["waves"]] == [2, 1]
    x2 = p["waves"][0]["beads"][1]
    assert x2["title"] == "Round prices" and x2["status"] == "closed"
    assert [(a["role"], a["status"]) for a in x2["agents"]] == [("implement", "done"), ("review", "done")]
    # The implementer was sent back once (SendMessage) and reported again.
    assert x2["agents"][0]["seconds"] == 17 - 8
    assert x2["ev"] == 9  # its log anchor: the implementer's progress line
    assert [a["desc"] for a in p["others"]] == ["Full test gate"]
    assert (p["done"], p["total"], p["pending"], p["estimated"]) == (3, 3, [], False)
    assert p["pushed"] is not None
    assert wavework.headline(p) == "2 waves · 3/3 beads done"


def test_live_run_estimates_the_waves_to_come():
    # Wave 1 implemented, reviews running; e2e-x1.3 waits for both.
    p = wavework.derive(events(*BEADS, *SESSION[:9]), "running")
    assert p["live"] and p["current_wave"] == 1 and p["total_waves"] == 2 and p["estimated"]
    w = p["waves"][0]
    assert w["status"] == "running" and w["seconds"] is None
    assert [b["status"] for b in w["beads"]] == ["review", "review"]
    assert [b["id"] for b in p["pending"]] == ["e2e-x1.3"]
    assert p["pending"][0]["status"] == "queued"
    assert wavework.headline(p) == "Wave 1 of ~2 · 0/3 beads done"


def test_running_implementer_and_bead_before_any_agent():
    p = wavework.derive(events(*BEADS, *SESSION[:4]), "running")
    assert [b["status"] for b in p["waves"][0]["beads"]] == ["running", "running"]
    assert p["waves"][0]["beads"][0]["running"] and p["waves"][0]["beads"][0]["start"]
    p = wavework.derive(events(*BEADS), "running")
    assert p["waves"] == [] and wavework.headline(p) == "Not started, ~2 waves · 0/3 beads done"


def test_second_wave_starts_after_the_first_is_committed():
    # e2e-x1.3's implementer starts while e2e-x1.2 is not committed yet: still wave 1.
    early = SESSION[:11] + SESSION[15:17]
    p = wavework.derive(events(*BEADS, *early), "running")
    assert [[b["id"] for b in w["beads"]] for w in p["waves"]] == [["e2e-x1.1", "e2e-x1.2", "e2e-x1.3"]]


def test_stopped_run_marks_unfinished_work():
    p = wavework.derive(events(*BEADS, *SESSION[:9]), "failed")
    assert not p["live"]
    w = p["waves"][0]
    assert w["status"] == "stopped" and [b["status"] for b in w["beads"]] == ["stopped", "stopped"]
    assert find(w["beads"][1]["agents"], "role", "review")["status"] == "stopped"
    assert wavework.headline(p) == "1 wave of ~2 · 0/3 beads done"


def test_blocked_child():
    blocked = [
        *SESSION[:4],
        {"k": "agent_end", "id": "toolu_a1", "agent": "a1", "status": "done"},
        {"k": "agent_end", "id": "toolu_a2", "agent": "a2", "status": "blocked"},
        {"k": "commit", "beads": ["e2e-x1.1"]},
        {"k": "bead_status", "beads": ["e2e-x1.2"], "status": "blocked"},
    ]
    p = wavework.derive(events(*BEADS, *blocked), "failed")
    w = p["waves"][0]
    assert [b["status"] for b in w["beads"]] == ["done", "blocked"]
    assert w["status"] == "blocked" and w["seconds"] is not None
    assert p["done"] == 1


def test_failed_agent_and_background_notification():
    items = [*SESSION[:4], {"k": "agent_end", "id": "toolu_a1", "agent": "a1", "status": "running"},
             {"k": "agent_end", "id": "other-call", "agent": "a1", "status": "failed"}]
    p = wavework.derive(events(*BEADS, *items), "running")
    # The notification names the background agent by its id, not by the call.
    assert p["waves"][0]["beads"][0]["status"] == "failed"


def test_latest_attempt_with_progress_is_shown():
    first = events(*BEADS, *SESSION[:4])
    second = [(100, T0 + timedelta(hours=1), "orchestrator", "starting attempt 2 (job y)")]
    p = wavework.derive(first + second, "running")
    assert p["attempt"] == 1 and not p["live"]  # attempt 2 has not reached next-task yet
    assert {b["status"] for b in p["waves"][0]["beads"]} == {"stopped"}
    third = events(BEADS[0], BEADS[3], {**SESSION[2], "id": "t9"}, attempt=2, start_id=200)
    p = wavework.derive(first + third, "running")
    assert p["attempt"] == 2 and p["live"] and [b["id"] for b in p["waves"][0]["beads"]] == ["e2e-x1.1"]


def test_beads_closed_before_the_run_and_unknown_lines():
    before = [BEADS[0], {**BEADS[3], "status": "closed"}, BEADS[2]]
    junk = [wavework.MARKER + "{not json", wavework.MARKER + "[1]", {"k": "agent_end", "id": "nope"},
            {"k": "resume", "agent": "nobody"}, {"k": "something new"}]
    p = wavework.derive(events(*before, *junk), "running")
    assert [b["id"] for b in p["earlier"]] == ["e2e-x1.1"]
    assert [b["id"] for b in p["pending"]] == ["e2e-x1.2"]
    assert (p["done"], p["total"]) == (1, 2)
    assert wavework.derive(events("plain log line"), "running") is None
    assert wavework.derive([], "queued") is None


def test_duration_format():
    assert [wavework.duration(s) for s in (None, -1, 4.6, 65, 3725)] == ["", "", "5s", "1m 5s", "1h 2m"]


def test_render_panel():
    beads = [BEADS[0], {**BEADS[3], "title": "<script>alert(1)</script>"}, *BEADS[1:3]]
    html = wavework.render(wavework.derive(events(*beads, *SESSION[:9]), "running"))
    assert "Wave 1 of ~2 · 0/3 beads done" in html
    assert 'data-wave="1"' in html and "Not started" in html and "Cart discount" in html
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert 'href="#ev-8" data-ev="8"' in html  # e2e-x1.1's implementer line
    assert "data-since=" in html and "In review" in html
    assert '<progress class="waves-meter" max="3" value="0"' in html
    assert wavework.render(None).strip() == ""


# Task page and live updates

@pytest.fixture
async def wave_web(sessions, cluster, git):
    app, settings = app_for(sessions, cluster, git, repo_pipelines={"acme/shop": "wavework"})
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver")
    await make_user(sessions, "ann")
    await login(c, "ann")
    await c.post("/api/me/accept-notice", headers=csrf(c))
    assert (await c.put("/api/me/token", json={"token": CLAUDE_TOKEN}, headers=csrf(c))).status_code == 200
    yield c, app, settings
    await c.aclose()


async def test_task_page_and_stream_show_waves(wave_web, cluster, git):
    c, app, settings = wave_web
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    assert task["pipeline"] == "wavework"
    page = (await c.get(f"/tasks/{task['id']}")).text
    assert '<section class="waves-card" id="waves" aria-labelledby="waves-title" hidden>' in page

    worker = Worker(settings, app.state.sessions, cluster, git)
    await worker.tick()
    job = f"taskpod-task-{uuid.UUID(task['id']).hex[:8]}-1"
    cluster.start_pod(job)
    for item in (*BEADS, *SESSION[:9]):
        cluster.log(job, line(item))
    await worker.tick()

    page = (await c.get(f"/tasks/{task['id']}")).text
    assert 'id="waves" aria-labelledby="waves-title">' in page
    assert "Wave 1 of ~2 · 0/3 beads done" in page and "Discount line" in page

    cluster.terminate(job, json.dumps({"result": "error", "summary": "stopped"}), exit_code=1)
    await worker.tick()
    kinds, waves = [], []
    async with c.stream("GET", f"/api/tasks/{task['id']}/events") as r:
        kind = None
        async for raw in r.aiter_lines():
            if raw.startswith("event: "):
                kind = raw[7:]
                kinds.append(kind)
            elif raw.startswith("data: ") and kind == "waves":
                waves.append(json.loads(raw[6:])["html"])
            elif kind == "end":
                break
    assert kinds.index("waves") > kinds.index("line")  # after the log lines it links to
    assert "1 wave of ~2 · 0/3 beads done" in waves[-1] and "Stopped" in waves[-1]


async def test_plain_task_has_no_wave_view(sessions, cluster, git):
    app, _ = app_for(sessions, cluster, git)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
        await make_user(sessions, "bob")
        await login(c, "bob")
        await c.post("/api/me/accept-notice", headers=csrf(c))
        await c.put("/api/me/token", json={"token": CLAUDE_TOKEN}, headers=csrf(c))
        task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
        assert task["pipeline"] == "plain"
        assert 'id="waves"' not in (await c.get(f"/tasks/{task['id']}")).text
