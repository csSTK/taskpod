"""Several Claude accounts per user: a run that hits the plan limit continues on the next one."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import CLAUDE_TOKEN, MASTER_KEY, make_settings
from taskpod import accounts, vault
from taskpod.db.models import User
from taskpod.worker import PLAN_LIMIT_MARGIN, Worker
import test_web
from test_web import TASK, csrf

from test_plan_limit import RESETS_AT, make_due, plan_limit, run_into_limit
from test_worker import events, load, submit

web = test_web.web  # the shared app fixture

SECOND = "sk-ant-oat01-" + "Y" * 60
THIRD = "sk-ant-oat01-" + "X" * 60
KEY = vault.load_master_key(MASTER_KEY)


async def add_account(sessions, cluster, user, token=SECOND, label="Second"):
    async with sessions() as s, s.begin():
        u = await s.get(User, user.id)
        account = await accounts.add(s, cluster, KEY, u, token, label, at=datetime.now(timezone.utc), expires=True)
        return account.slot


def run_token(cluster, job_name) -> str:
    return cluster.secrets[job_name].data["claude-token"]


async def test_limit_hit_continues_on_the_next_account_at_once(sessions, user, cluster, git):
    await add_account(sessions, cluster, user)
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)

    await worker.tick()
    first = (await load(sessions, task_id)).job_name
    assert run_token(cluster, first) == CLAUDE_TOKEN
    assert (await load(sessions, task_id)).claude_slot == 1
    await run_into_limit(worker, cluster, sessions, task_id)

    # Not paused: queued again as the next attempt, on account 2, without using up a resume.
    task = await load(sessions, task_id)
    assert (task.status, task.attempt, task.plan_limit_resumes, task.resume_at) == ("queued", 2, 0, None)
    log = "\n".join(await events(sessions, task_id))
    assert "plan limit of Claude account Account 1 reached (You've hit your usage limit · resets 6pm)" in log
    assert "continuing on Claude account Second" in log
    assert "switched Claude account, queued as attempt 2" in log

    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.claude_slot) == ("starting", 2)
    assert run_token(cluster, task.job_name) == SECOND
    assert "on Claude account Second" in (await events(sessions, task_id))[-1]

    async with sessions() as s:
        pool = await accounts.pool(s, user.id)
    reset = datetime.fromtimestamp(RESETS_AT, timezone.utc) + PLAN_LIMIT_MARGIN
    assert [(a.slot, a.limited_until) for a in pool] == [(1, reset), (2, None)]


async def test_new_tasks_start_on_a_free_account(sessions, user, cluster, git):
    await add_account(sessions, cluster, user)
    async with sessions() as s, s.begin():
        await accounts.mark_limited(s, user.id, 1, datetime.now(timezone.utc) + timedelta(hours=1))
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.claude_slot) == ("starting", 2)
    assert run_token(cluster, task.job_name) == SECOND


async def test_all_accounts_limited_waits_for_the_first_reset(sessions, user, cluster, git):
    await add_account(sessions, cluster, user)
    worker = Worker(make_settings(max_parallel_per_user=1), sessions, cluster, git)
    task_id = await submit(sessions, user)
    other = await submit(sessions, user)
    await run_into_limit(worker, cluster, sessions, task_id)  # account 1
    await worker.tick()
    assert (await load(sessions, task_id)).claude_slot == 2

    # Account 2 resets an hour before account 1: the task waits for that one.
    sooner = int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp())
    name = (await load(sessions, task_id)).job_name
    cluster.start_pod(name)
    cluster.terminate(name, plan_limit(sooner), exit_code=1)
    await worker.tick()
    task = await load(sessions, task_id)
    assert (task.status, task.plan_limit_resumes) == ("waiting", 1)
    assert task.resume_at == datetime.fromtimestamp(sooner, timezone.utc) + PLAN_LIMIT_MARGIN
    assert "(first reset of your Claude accounts)" in "\n".join(await events(sessions, task_id))

    # Both accounts are at the limit: the user's other task is held back.
    await worker.tick()
    assert (await load(sessions, other)).status == "queued"

    await make_due(sessions, task_id)
    await worker.tick()
    assert (await load(sessions, task_id)).status == "starting"


async def test_at_most_one_round_through_the_accounts_between_pauses(sessions, user, cluster, git):
    await add_account(sessions, cluster, user)
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await run_into_limit(worker, cluster, sessions, task_id)  # account 1 -> account 2
    # Account 1 is free again (a reset reported as already past), but the task went round once:
    # the next limit hit pauses instead of switching back and forth.
    async with sessions() as s, s.begin():
        await accounts.mark_limited(s, user.id, 1, datetime.now(timezone.utc) - timedelta(seconds=1))
    await run_into_limit(worker, cluster, sessions, task_id)
    task = await load(sessions, task_id)
    assert (task.status, task.attempt, task.plan_limit_resumes) == ("waiting", 2, 1)

    # After the pause, switching works again.
    await make_due(sessions, task_id)
    await run_into_limit(worker, cluster, sessions, task_id)
    task = await load(sessions, task_id)
    assert (task.status, task.attempt, task.plan_limit_resumes) == ("queued", 4, 1)


async def test_one_account_behaves_as_before(sessions, user, cluster, git):
    worker = Worker(make_settings(), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await run_into_limit(worker, cluster, sessions, task_id)
    task = await load(sessions, task_id)
    assert (task.status, task.plan_limit_resumes) == ("waiting", 1)
    assert "(reported reset)" in "\n".join(await events(sessions, task_id))


def test_stored_tokens_are_bound_to_their_slot():
    import uuid
    user_id = uuid.uuid4()
    stored = vault.encrypt(KEY, user_id, SECOND, accounts.purpose(2))
    assert vault.decrypt(KEY, user_id, stored, accounts.purpose(2)) == SECOND
    with pytest.raises(vault.VaultError):
        vault.decrypt(KEY, user_id, stored)  # not usable as the main token
    with pytest.raises(vault.VaultError):
        vault.decrypt(KEY, user_id, stored, accounts.purpose(3))
    assert accounts.secret_name(user_id, 1) == f"taskpod-user-{user_id}"
    assert accounts.secret_name(user_id, 2) == f"taskpod-user-{user_id}-2"


async def test_api_and_page(web, cluster):
    client, app, settings = web
    c = await client("acc-a", token=False)
    r = await c.post("/api/me/accounts", json={"token": SECOND}, headers=csrf(c))
    assert (r.status_code, r.json()["code"]) == (409, "no_token")

    await c.put("/api/me/token", json={"token": CLAUDE_TOKEN}, headers=csrf(c))
    r = await c.post("/api/me/accounts", json={"token": "nope"}, headers=csrf(c))
    assert (r.status_code, r.json()["code"]) == (422, "invalid_token")
    r = await c.post("/api/me/accounts", json={"token": SECOND, "label": "Pro B"}, headers=csrf(c))
    assert r.status_code == 201
    assert [(a["slot"], a["label"], a["limited_until"]) for a in r.json()["accounts"]] == \
        [(1, "Account 1", None), (2, "Pro B", None)]
    assert SECOND not in r.text

    async with app.state.sessions() as s:
        user = (await s.execute(select(User).where(User.subject == "acc-a"))).scalar_one()
    stored = cluster.user_secrets[accounts.secret_name(user.id, 2)]
    assert vault.decrypt(KEY, user.id, stored, accounts.purpose(2)) == SECOND

    page = (await c.get("/token")).text
    assert 'id="account-list"' in page and "Pro B" in page and SECOND not in page

    # Form: default name, then the cap of three extra accounts.
    r = await c.post("/token/accounts", data={"csrf_token": c.csrf, "token": THIRD, "label": ""})
    assert r.status_code == 303
    await c.post("/api/me/accounts", json={"token": THIRD}, headers=csrf(c))
    r = await c.post("/api/me/accounts", json={"token": THIRD}, headers=csrf(c))
    assert (r.status_code, r.json()["code"]) == (422, "invalid_account")
    labels = [a["label"] for a in (await c.get("/api/me/accounts")).json()["accounts"]]
    assert labels == ["Account 1", "Pro B", "Account 3", "Account 4"]

    r = await c.delete("/api/me/accounts/2", headers=csrf(c))
    assert [a["slot"] for a in r.json()["accounts"]] == [1, 3, 4]
    assert accounts.secret_name(user.id, 2) not in cluster.user_secrets
    assert (await c.delete("/api/me/accounts/2", headers=csrf(c))).status_code == 404
    assert (await c.delete("/api/me/accounts/1", headers=csrf(c))).status_code == 404

    # Other users cannot see them.
    b = await client("acc-b", token=True)
    assert [a["slot"] for a in (await b.get("/api/me/accounts")).json()["accounts"]] == [1]


async def test_api_keys_have_no_extra_accounts(sessions, cluster, git):
    import httpx
    from test_web import app_for, login, make_user
    app, _ = app_for(sessions, cluster, git, model_auth="api_key")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as c:
        await make_user(sessions, "keys")
        await login(c, "keys")
        await c.post("/api/me/accept-notice", headers=csrf(c))
        r = await c.post("/api/me/accounts", json={"token": SECOND}, headers=csrf(c))
        assert (r.status_code, r.json()["code"]) == (409, "not_plan_tokens")
        assert 'id="accounts"' not in (await c.get("/token")).text


async def test_start_now_tries_every_account_again(web, cluster, git):
    client, app, settings = web
    c = await client("acc-start", token=True)
    worker = Worker(settings, app.state.sessions, cluster, git)
    task = (await c.post("/api/tasks", json=TASK, headers=csrf(c))).json()
    await worker.tick()
    name = f"taskpod-task-{task['id'][:8]}-1"
    cluster.start_pod(name)
    cluster.terminate(name, plan_limit(), exit_code=1)
    await worker.tick()
    assert (await c.get("/api/me/accounts")).json()["accounts"][0]["limited_until"]

    await c.post(f"/api/tasks/{task['id']}/start", headers=csrf(c))
    assert (await c.get("/api/me/accounts")).json()["accounts"][0]["limited_until"] is None
    await worker.tick()
    assert (await c.get(f"/api/tasks/{task['id']}")).json()["status"] == "starting"

