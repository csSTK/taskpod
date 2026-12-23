"""static/app.js in a real browser. Skipped unless TASKPOD_PLAYWRIGHT names an installed
`playwright` or `playwright-core` package directory (with its Chromium) and `node` is there:

    TASKPOD_PLAYWRIGHT=/path/to/node_modules/playwright-core python -m pytest tests/test_browser.py
"""

import asyncio
import json
import os
import shutil
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

import test_cli
import test_web
from taskpod import service
from taskpod.db import repo
from taskpod.db.models import ScopeSession, Task, TaskAttempt, TaskEvent, User
from conftest import CLAUDE_TOKEN, make_settings
from test_task_lists import add_tasks

pytestmark = pytest.mark.skipif(not os.environ.get("TASKPOD_PLAYWRIGHT") or not shutil.which("node"),
                                reason="TASKPOD_PLAYWRIGHT is not set")
server = test_cli.server
PR = "https://github.com/acme/shop/pull/7"
LOGIN = """await page.goto("/login"); await page.fill("input[name=username]", "ann");
await page.fill("input[name=password]", %s); await page.click("main button[type=submit]");
await page.waitForURL((u) => u.pathname !== "/login");""" % json.dumps(test_web.PASSWORD)
FOCUS = "return page.evaluate(() => document.activeElement.id || document.activeElement.tagName);"


@pytest.fixture
async def js(server, sessions, cluster, git):
    """Runs JavaScript with Playwright's `page`; ann is logged in."""
    git.installed = ["acme/shop"]
    user = await test_web.make_user(sessions, "ann", admin=True)
    async with sessions() as s, s.begin():
        ann = await s.get(User, user.id)
        await service.accept_notice(s, ann)
        await service.save_token(s, cluster, make_settings(), ann, CLAUDE_TOKEN)
    node = await asyncio.create_subprocess_exec(
        "node", str(Path(__file__).parent / "browser" / "driver.mjs"), server,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=2**24)

    async def run(code: str):
        node.stdin.write(json.dumps(code).encode() + b"\n")
        await node.stdin.drain()
        answer = json.loads(await asyncio.wait_for(node.stdout.readline(), 60))
        assert "error" not in answer, answer["error"]
        return answer.get("value")

    await run(LOGIN)
    yield run
    node.stdin.close()
    await asyncio.wait_for(node.wait(), 20)


async def change(sessions, task_id, **values):
    async with sessions() as s, s.begin():
        t = await s.get(Task, task_id)
        for k, v in values.items():
            setattr(t, k, v)


async def log(sessions, task_id, *lines, stage="runner", at=None):
    async with sessions() as s, s.begin():
        for line in lines:
            s.add(TaskEvent(task_id=task_id, stage=stage, line=line, at=at or repo.now()))
            await s.flush()


async def running(sessions) -> uuid.UUID:
    task, = await add_tasks(sessions, "ann", {"status": "running", "finished_at": None})
    await log(sessions, task.id, "starting attempt 1", stage="orchestrator")
    await log(sessions, task.id, "TASKPOD_STEP clone Clone repository", "cloned", "TASKPOD_STEP claude Run Claude Code",
              *[f"line {i}" for i in range(200)])
    return task.id


async def test_screenshots_are_shrunk_and_previewed(js):
    r = await js("""
      await page.goto("/scope");
      const png = await page.evaluate(async () => {
        const c = document.createElement("canvas"); c.width = 2400; c.height = 1500;
        const g = c.getContext("2d"), d = g.createImageData(2400, 1500);
        for (let i = 0; i < d.data.length; i += 65536) crypto.getRandomValues(d.data.subarray(i, i + 65536));
        for (let i = 0; i < d.data.length; i++) d.data[i] = i % 4 === 3 ? 255 : 100 + (i / 1e5) + d.data[i] % 8;
        g.putImageData(d, 0, 0);
        return c.toDataURL("image/png").split(",")[1];
      });
      const file = (name) => ({ name, mimeType: "image/png", buffer: Buffer.from(png, "base64") });
      await page.setInputFiles("#scope-shots", [file("a.png"), file("b.png")]);
      await page.waitForFunction(() => document.querySelectorAll(".shots-preview img").length === 2);
      await page.waitForFunction(() => [...document.querySelectorAll(".shots-preview img")].every((i) => i.complete));
      const sizes = await page.$eval("#scope-shots", (i) => [...i.files].map((f) => f.size));
      const widths = await page.$$eval(".shots-preview img", (l) => l.map((i) => i.naturalWidth));
      await page.fill("textarea[name=message]", "Look at these.");
      await page.click("#scope-form button:not(.sr-only)");
      await page.waitForURL(/\\/scope\\/.+/);
      return { before: png.length * 3 / 4, sizes, widths, sent: await page.$$eval(".shots a", (l) => l.length), problems };""")
    assert r["before"] > 2_000_000 and sum(r["sizes"]) <= 600_000 and r["widths"] == [1568, 1568], r
    assert r["sent"] == 2 and r["problems"] == []


async def test_enter_and_double_click_in_the_task_form(js, sessions):
    await add_tasks(sessions, "ann", {"status": "queued", "finished_at": None})
    path = await js("""
      await page.goto("/tasks/new"); await page.fill("textarea[name=prompt]", "Do it");
      await page.fill("#task-form input[name=title]", "By Enter"); await page.press("#task-form input[name=title]", "Enter");
      await page.waitForURL(/\\/tasks\\/[0-9a-f-]{36}$/); return page.url();""")
    async with sessions() as s:
        assert (await s.get(Task, uuid.UUID(path[-36:]))).status == "queued"
    await js("""
      await page.goto("/tasks/new"); await page.fill("textarea[name=prompt]", "Keep it");
      await page.fill("#task-form input[name=title]", "Kept"); await page.click("#save-template summary");
      await page.fill("input[name=template_name]", "Mine"); await page.press("input[name=template_name]", "Enter");
      await page.waitForURL(/\\/templates\\?saved=1/);""")
    disabled = await js("""
      await page.goto("/tasks/new"); await page.fill("textarea[name=prompt]", "Twice");
      await context.route("**/tasks", async (r) => { await new Promise((ok) => setTimeout(ok, 1500)); await r.continue(); });
      await page.evaluate(() => {
        const form = document.getElementById("task-form"), b = form.querySelector("div.wide > button");
        b.click();
        setTimeout(() => { sessionStorage.setItem("off", b.disabled); form.requestSubmit(); }, 300);
      });
      await page.waitForURL(/\\/tasks\\/[0-9a-f-]{36}$/); await context.unroute("**/tasks");
      return page.evaluate(() => sessionStorage.getItem("off"));""")
    async with sessions() as s:
        titles = [t.title for t in (await s.execute(select(Task))).scalars()]
    assert disabled == "true" and titles.count("Twice") == 1 and "Kept" not in titles
    keys = await js("""
      await page.goto("/tasks/new"); const k = () => page.$eval("input[name=form_key]", (i) => i.value);
      const first = await k(); await page.goto("/settings"); await page.goBack(); return [first, await k()];""")
    assert keys[0] != keys[1] and uuid.UUID(keys[1])


async def test_running_log_keeps_scroll_and_focus(js, sessions):
    tid = await running(sessions)
    r = await js(f"""
      await page.goto("/tasks/{tid}");
      await page.waitForFunction(() => document.querySelectorAll(".step.open .ln").length === 200);
      const top = (v) => page.$eval(".step.open .step-log", (l, v) => {{ if (v !== null) l.scrollTop = v; return l.scrollTop; }}, v);
      const end = await top(null); await top(700);
      await page.focus(".step.open .step-head"); await page.waitForTimeout(2500);
      const auto = [await top(null), await page.evaluate(() => document.activeElement.className)];
      await page.focus(".attempt"); await page.waitForTimeout(1500);
      return {{ end, auto, attempt: await page.evaluate(() => document.activeElement.className) }};""")
    assert r["end"] > 2000 and r["auto"] == [700, "step-head"] and r["attempt"] == "attempt"
    await log(sessions, tid, "one more")
    r = await js("""await page.waitForFunction(() => document.querySelectorAll(".step.open .ln").length === 201);
      const l = page.locator(".step.open .step-log"); const kept = await l.evaluate((x) => x.scrollTop);
      await l.evaluate((x) => { x.scrollTop = x.scrollHeight; }); return kept;""")
    assert r == 700
    await log(sessions, tid, "the last")  # at the end: follows
    assert await js("""await page.waitForFunction(() => document.querySelectorAll(".step.open .ln").length === 202);
      return page.$eval(".step.open .step-log", (x) => x.scrollHeight - x.clientHeight - x.scrollTop);""") < 2


async def test_stream_reconnects_and_says_when_the_session_ended(js, sessions):
    tid = await running(sessions)
    r = await js(f"""
      let n = 0;
      await context.route("**/events*", (r) => {{ n += 1;
        if (n === 1) return r.fulfill({{ contentType: "text/event-stream", body: "retry: 200\\n\\n" }});
        if (n < 4) return r.fulfill({{ status: 503, body: "" }});
        return r.continue(); }});
      await page.goto("/tasks/{tid}");
      await page.waitForFunction(() => document.getElementById("stream-note").textContent.includes("Connection lost"));
      const shown = await page.isVisible("#stream-note");
      await page.waitForFunction(() => document.querySelectorAll(".step.open .ln").length === 200);
      const hidden = await page.isHidden("#stream-note"); await context.unroute("**/events*"); return [n, shown, hidden];""")
    assert r == [4, True, True]
    note = await js("""
      await context.route("**/events*", (r) => r.fulfill({ status: 401, body: "" }));
      await context.route("**/api/tasks/*", (r) => r.fulfill({ status: 401, body: "" }));
      await page.reload(); await page.waitForSelector("#stream-note a");
      await context.unroute("**/events*"); await context.unroute("**/api/tasks/*"); return page.textContent("#stream-note");""")
    assert "Your session ended" in note


async def test_earlier_attempts_are_over(js, sessions):
    tid = await running(sessions)
    old = repo.now() - timedelta(hours=5)
    async with sessions() as s, s.begin():
        for e in (await s.execute(select(TaskEvent))).scalars():
            e.at = old
        s.add(TaskAttempt(task_id=tid, attempt=1, trigger="submitted", started_at=old, ended_at=old + timedelta(minutes=3),
                          end_reason="timeout"))
    await log(sessions, tid, "starting attempt 2", stage="orchestrator")
    await log(sessions, tid, "starting attempt 3", stage="orchestrator")
    rows = """await page.waitForFunction((n) => document.querySelectorAll(".attempt").length === n, 3);
      return page.$$eval(".attempt", (l) => l.map((b) => [b.querySelector("svg").getAttribute("aria-label"), b.textContent]));"""
    r = await js(f'await page.goto("/tasks/{tid}");' + rows)
    assert r == [["Running", "Attempt 3Running"], ["Ended", "Attempt 2Ended"], ["Failed", "Attempt 1Failed"]]
    times = await js("""await page.click(".attempt >> nth=2"); return page.$$eval(".step-time", (l) => l.map((t) => t.textContent));""")
    assert times[-1] == "3m 0s"
    await change(sessions, tid, status="failed", dismissed_at=repo.now(), finished_at=repo.now())
    assert (await js(f'await page.goto("/tasks/{tid}");' + rows))[0] == ["Dismissed", "Attempt 3Dismissed"]


async def test_polling_keeps_focus_and_goes_to_the_login(js, sessions):
    a, b = await add_tasks(sessions, "ann", {"status": "failed", "failure_reason": "timeout", "finished_at": repo.now()},
                           {"status": "running", "finished_at": None})
    poll = """await page.waitForResponse((r) => r.request().headers()["hx-request"] === "true");
      await page.waitForTimeout(400);"""
    mark = 'await page.evaluate(() => { document.querySelector("h3").mark = 1; });'
    marked = 'return page.evaluate(() => document.querySelector("h3").mark === 1);'
    dismiss = f"dismiss-{a.short_id}"
    await js(f'await page.goto("/"); await page.focus("#{dismiss}");' + mark + poll)
    assert await js(FOCUS) == dismiss and await js(marked)  # nothing new: nothing replaced
    await change(sessions, b.id, status="done", pr_url=PR)
    await js(poll)
    assert await js(FOCUS) == dismiss and not await js(marked)

    # The failed filter: chips, Dismiss button and list change together; picks stop the refresh.
    await js('await page.goto("/tasks?status=failed");')
    await change(sessions, b.id, status="failed", pr_url=None)
    assert await js(poll + 'return page.textContent("#filter-failed .count");') == "2"
    await js('await page.check(".task-row input");')
    await change(sessions, b.id, status="done")
    assert await js('await page.waitForTimeout(6000); return page.locator(".task-row input:checked").count();') == 1

    await js('await page.goto("/"); await context.clearCookies(); await page.waitForURL("**/login");')


async def test_text_survives_an_ended_session(js, sessions):
    r = await js("""await page.goto("/tasks/new"); await page.fill("textarea[name=prompt]", "A long text");
      await page.fill("#task-form input[name=title]", "Mine"); await context.clearCookies();
      await page.click("#task-form div.wide > button"); await page.waitForURL("**/login");""" + LOGIN + """
      await page.waitForURL("**/tasks/new"); await page.waitForSelector("#draft-note");
      return [await page.inputValue("textarea[name=prompt]"), await page.inputValue("#task-form input[name=title]")];""")
    assert r == ["A long text", "Mine"]
    await js('await page.click("#task-form div.wide > button"); await page.waitForURL(/\\/tasks\\/[0-9a-f-]{36}$/);')
    assert await js("""await page.goto("/tasks/new"); return [await page.inputValue("textarea[name=prompt]"),
      await page.locator("#draft-note").count(), await page.evaluate(() => sessionStorage.length)];""") == ["", 0, 0]


async def test_answers_survive_an_ended_session(js, sessions):
    task, = await add_tasks(sessions, "ann", {"status": "needs_input", "questions": json.dumps(
        [{"id": "maps", "question": "Which?", "options": [{"label": "A"}, {"label": "B"}]}]), "finished_at": None})
    r = await js(f"""await page.goto("/tasks/{task.id}"); await page.check("input[value='1']");
      await page.fill("textarea[name=note-maps]", "with care"); await page.click(".q-next"); await context.clearCookies();
      await page.click(".q-submit"); await page.waitForURL("**/login");""" + LOGIN + """
      await page.waitForSelector("#draft-note", { state: "attached" });
      return [await page.isChecked("input[value='1']"), await page.inputValue("textarea[name=note-maps]")];""")
    assert r == [True, "with care"]


async def test_merge_progress_reaches_the_page(js, sessions):
    task, = await add_tasks(sessions, "ann", {"status": "done", "pr_url": PR, "merge_state": "requested"})
    await js(f'await page.goto("/tasks/{task.id}");')
    await change(sessions, task.id, merge_detail="Waiting for checks.")
    await js('await page.waitForFunction(() => document.getElementById("merge-detail").textContent === "Waiting for checks.");')
    await change(sessions, task.id, merge_state="failed", merge_detail="Checks failed.")
    assert "Checks failed." in await js("""await page.waitForSelector("#merge-status.error-card");
      return page.textContent("#merge-status");""")


async def test_unsent_chat_message_stays_when_the_agent_answers(js, sessions):
    async with sessions() as s, s.begin():
        user = await repo.get_user_by_subject(s, "ann")
        sc = ScopeSession(id=uuid.uuid4(), user_id=user.id, repo="acme/shop", base_branch="main", status="idle", turn=0)
        s.add(sc)
    await js(f'await page.goto("/scope/{sc.id}");')
    async with sessions() as s, s.begin():
        (await s.get(ScopeSession, sc.id)).status = "running"  # from another tab
    await js("""await page.fill("#scope-msg", "Another thing"); await page.click(".composer button");
      await page.waitForSelector("#message-error");""")
    async with sessions() as s, s.begin():
        (await s.get(ScopeSession, sc.id)).status = "idle"
    assert await js("""await page.waitForSelector("#scope-msg:enabled"); return page.inputValue("#scope-msg");""") == "Another thing"
