"""The optional merge App: which App merges, releases and deletes branches, its setup on the admin
page, the rulesets it allows, and git.requireRulesets."""

import json
import re

import httpx
import pytest
from sqlalchemy import select

from conftest import make_settings
from taskpod import preflight, repos
from taskpod.config import ConfigError, ReleaseConfig, Settings
from taskpod.db.models import GitHubAppRow, MergeAppRow, TaskStatus
from taskpod.git import app_setup
from taskpod.git.base import (GitHostError, GitHostUnavailable, MergeRefused, PullRequestSpec, PushRules,
                              RulesetAccess)
from taskpod.worker import Worker
import test_github_app
from test_github_app import PEM, fake_factory
from test_sec_github import mock_app
from test_worker import load, submit

setup_web = test_github_app.setup_web  # the app fixture without an App in the values

BOTH = {"merge_app_id": "2", "merge_app_private_key": "unused"}


async def two_apps(**overrides):
    created = []
    git = app_setup.AppProvider(make_settings(**{**BOTH, **overrides}), factory=fake_factory(created))
    apps = {app_id: fake for app_id, _, _, fake in created}
    main, merge = apps["1"], apps["2"]
    merge.installed = ["acme/shop"]
    for app in (main, merge):
        await app.open_pull_request(PullRequestSpec("acme/shop", "t", "b", "main", "claude/x"))
    return git, main, merge


def test_settings_go_together_and_name_two_apps():
    env = {"TASKPOD_DATABASE_URL": "postgresql+asyncpg://x", "TASKPOD_MASTER_KEY": "k", "TASKPOD_ALLOWED_REPOS": "a/*",
           "TASKPOD_RUNNER_IMAGE": "r", "TASKPOD_GITHUB_APP_ID": "1", "TASKPOD_GITHUB_APP_PRIVATE_KEY": "x"}
    s = Settings.from_env(env)
    assert (s.merge_app_id, s.require_rulesets) == ("", False)
    with pytest.raises(ConfigError, match="go together"):
        Settings.from_env({**env, "TASKPOD_MERGE_APP_ID": "2"})
    with pytest.raises(ConfigError, match="another GitHub App"):
        Settings.from_env({**env, "TASKPOD_MERGE_APP_ID": "1", "TASKPOD_MERGE_APP_PRIVATE_KEY": "x"})


async def test_only_protected_writes_go_through_the_merge_app():
    git, main, merge = await two_apps()
    await git.merge_pull_request("acme/shop", 1, "a" * 40)
    await git.fast_forward("acme/shop", "prd", "a" * 40)
    await git.create_release("acme/shop", "v1", "a" * 40)
    await git.delete_branch("acme/shop", "claude/x")
    assert merge.merges and merge.fast_forwards and merge.releases and merge.deleted_branches
    assert not (main.merges or main.fast_forwards or main.releases or main.deleted_branches)
    await git.sandbox_token("acme/shop")
    await git.read_token("acme/shop")
    assert len(main.minted) == 2 and merge.minted == []
    assert await git.merge_app_warning("acme/shop") is None


async def test_the_main_app_merges_where_the_merge_app_is_not_installed():
    git, main, merge = await two_apps()
    merge.installed = []
    await git.merge_pull_request("acme/shop", 1, "a" * 40)
    assert main.merges and not merge.merges
    assert "not installed on acme/shop" in await git.merge_app_warning("acme/shop")
    merge.installed = ["acme/shop"]
    assert await git.merge_app_warning("acme/shop") is None


async def test_old_rulesets_keep_merging_with_the_main_app():
    git, main, merge = await two_apps()
    merge.refuse_merge = "Repository rule violations found"
    merge.mergeable[1] = "blocked"
    assert (await git.pull_request_to_merge("acme/shop", 1)).mergeable_state == "clean"
    await git.merge_pull_request("acme/shop", 1, "a" * 40)
    assert main.merges and "Import the repository's rulesets again" in await git.merge_app_warning("acme/shop")
    # New rulesets: the main App is refused, and the merge App's own answer is what counts.
    main.refuse_merge = "main App refused"
    with pytest.raises(MergeRefused, match="rule violations"):
        await git.merge_pull_request("acme/shop", 1, "a" * 40)


async def test_an_unclear_answer_is_not_tried_again_with_the_main_app(monkeypatch):
    git, main, merge = await two_apps()

    async def lost(*_):
        raise GitHostUnavailable("HTTP 502")
    monkeypatch.setattr(merge, "create_release", lost)
    with pytest.raises(GitHostUnavailable):
        await git.create_release("acme/shop", "v1", "a" * 40)
    assert main.releases == []


async def test_without_a_merge_app_nothing_changes():
    created = []
    git = app_setup.AppProvider(make_settings(), factory=fake_factory(created))
    main = created[0][3]
    await git.fast_forward("acme/shop", "prd", "a" * 40)
    assert main.fast_forwards and len(created) == 1
    assert await git.merge_app_warning("acme/shop") is None and not await git.merge_app_on("acme/shop")
    assert await preflight.check_merge_app(git, make_settings()) is None


# Rulesets

def app_bypass(ruleset):
    return [(a["actor_id"], a["bypass_mode"]) for a in ruleset["bypass_actors"] if a["actor_type"] == "Integration"]


def test_rulesets_let_only_the_merge_app_through():
    settings = make_settings(repo_releases={"acme/shop": ReleaseConfig(type="promote", source="dev", to="prd"),
                                            "acme/lib": ReleaseConfig(type="tag", source="main")})
    shop = repos.rulesets(settings, "acme/shop", "1", "2")
    assert app_bypass(shop["taskpod-sandbox"]) == [(2, "pull_request")]
    assert app_bypass(shop["taskpod-release"]) == [(2, "always")] and app_bypass(shop["taskpod-tags"]) == []
    tags = repos.rulesets(settings, "acme/lib", "1", "2")["taskpod-tags"]
    assert {r["type"] for r in tags["rules"]} == {"creation", "update", "deletion"} and app_bypass(tags) == [(2, "always")]


def test_work_branches_block_deletions_only_with_the_merge_app():
    alone = repos.rulesets(make_settings(), "acme/shop", "1")["taskpod-work-branches"]
    assert alone["conditions"]["ref_name"]["include"] == ["refs/heads/claude/**"]
    assert [r["type"] for r in alone["rules"]] == ["non_fast_forward"] and app_bypass(alone) == []
    both = repos.rulesets(make_settings(), "acme/shop", "1", "2")["taskpod-work-branches"]
    assert [r["type"] for r in both["rules"]] == ["non_fast_forward", "deletion"] and app_bypass(both) == [(2, "always")]


async def test_a_blocked_deletion_is_not_taken_for_a_missing_branch():
    answers = iter(["Reference does not exist", "Repository rule violations found"])
    app = mock_app(lambda request: httpx.Response(422, json={"message": next(answers)}), [])
    assert await app.delete_branch("a/b", "claude/x") is False
    with pytest.raises(GitHostError, match="rule violations"):
        await app.delete_branch("a/b", "claude/x")


async def test_github_calls_for_commits_and_ruleset_access():
    def handler(request):
        path = request.url.path
        if path.endswith("/git/commits/abc"):
            return httpx.Response(200, json={"sha": "abc", "tree": {"sha": "t"}, "parents": [{"sha": "p"}, {"sha": "q"}]})
        if path.endswith("/rules/branches/main"):
            return httpx.Response(200, json=[{"type": "update", "ruleset_id": 5}, {"type": "deletion", "ruleset_id": 5}])
        if path.endswith("/rulesets"):
            return httpx.Response(200, json=[{"id": 6, "target": "tag", "enforcement": "active"}])
        if path.endswith("/rulesets/5"):
            return httpx.Response(200, json={"name": "taskpod-sandbox", "rules": [{"type": "update"}],
                                             "current_user_can_bypass": "pull_requests_only"})
        if path.endswith("/rulesets/6"):
            return httpx.Response(200, json={"name": "taskpod-tags", "rules": [{"type": "creation"}],
                                             "conditions": {"ref_name": {"include": ["~ALL"], "exclude": []}}})
        raise AssertionError(path)

    app = mock_app(handler, [])
    commit = await app.commit("a/b", "abc")
    assert (commit.tree, commit.parents) == ("t", ("p", "q"))
    assert await app.ruleset_access("a/b", ["main"]) == [
        RulesetAccess("taskpod-sandbox", frozenset({"update"}), frozenset({"main"}), "pull_requests_only"),
        RulesetAccess("taskpod-tags", frozenset({"creation"}), frozenset({"tags"}), "")]


async def test_preflight_and_repositories_name_what_is_left_to_do():
    git, main, merge = await two_apps()
    settings = make_settings(**BOTH, repo_releases={"acme/shop": ReleaseConfig(type="tag", source="main")})
    main.installed = ["acme/shop", "acme/api"]
    sandbox = ("taskpod-sandbox", frozenset({"update"}), frozenset({"main"}))
    tags = ("taskpod-tags", frozenset({"creation"}), frozenset({"tags"}))
    main.ruleset_views["acme/shop"] = [RulesetAccess(*sandbox, "pull_requests_only"), RulesetAccess(*tags, "never")]
    merge.ruleset_views["acme/shop"] = [RulesetAccess(*sandbox, "never"), RulesetAccess(*tags, "never")]
    check = await preflight.check_merge_app(git, settings)
    assert check.status == preflight.WARN
    assert "main App still merges" in check.repos["acme/api"][0]
    assert check.repos["acme/shop"] == ["the App that sandboxes use still bypasses taskpod-sandbox",
                                        "the merge App does not bypass taskpod-sandbox, taskpod-tags"]
    ov = await repos.RepoCatalog(settings, git).overview({"checks": [vars(check)]})
    rows = {r.name: r for r in ov.rows}
    assert rows["acme/shop"].merge_installed and rows["acme/api"].merge_installed is False
    assert rows["acme/shop"].merge_problems == check.repos["acme/shop"]

    merge.installed = ["acme/shop", "acme/api"]
    main.ruleset_views["acme/shop"] = [RulesetAccess(*sandbox, "never"), RulesetAccess(*tags, "never")]
    merge.ruleset_views["acme/shop"] = [RulesetAccess(*sandbox, "pull_requests_only"), RulesetAccess(*tags, "always")]
    assert (await preflight.check_merge_app(git, settings)).status == preflight.PASS
    # Once the merge App is there, a tag release needs no open tag creation any more.
    main.push_rule_sets["acme/shop"] = PushRules(
        "acme/shop", "main", default_branch_rules=frozenset({"update"}),
        other_branch_rules=frozenset({"creation", "update"}), tag_rules=frozenset({"update", "deletion"}))
    check = await preflight.check_branch_rulesets(git, settings)
    assert check.repos["acme/shop"] == ["tags are not restricted (creation)"]


# The admin page

async def test_create_and_forget_the_merge_app(setup_web, sessions):
    client, app, git, created, _ = setup_web
    admin = await client("root", admin=True)
    assert 'id="merge-app"' not in (await admin.get("/admin")).text  # first the main App
    async with sessions() as s, s.begin():
        await git.save(s, app_id="5", slug="main", html_url="https://github.com/apps/main", owner="", pem=PEM, user_id=None)
    page = (await admin.get("/admin")).text
    assert "Create merge App" in page and "merge App:" not in page
    r = await admin.post("/admin/merge-app", data={"csrf_token": admin.csrf, "owner": "acme"})
    manifest = json.loads(re.search(r'name="manifest" value="([^"]+)"', r.text).group(1).replace("&#34;", '"'))
    assert manifest["default_permissions"] == {"contents": "write", "pull_requests": "read", "metadata": "read"}
    assert manifest["redirect_url"].endswith("/admin/merge-app/callback")
    state = re.search(r"state=([A-Za-z0-9_-]+)", r.text).group(1)
    # The state belongs to the merge App, not to the main one.
    assert (await admin.get("/admin/github-app/callback", params={"code": "abc", "state": state})).status_code == 400
    r = await admin.get("/admin/merge-app/callback", params={"code": "abc", "state": state})
    assert r.headers["location"] == "/admin?merge_app_created=1#merge-app"
    assert git.merge_app.stored.app_id == "77" and git.stored.app_id == "5"
    async with sessions() as s:
        row = (await s.execute(select(MergeAppRow))).scalar_one()
        assert "not-a-real-key" not in row.private_key
        assert (await s.execute(select(GitHubAppRow))).scalar_one().app_id == "5"
    other = app_setup.AppProvider(app.state.settings, sessions, factory=fake_factory(created))
    assert await other.merge_app.load(force=True) and created[-1][:2] == ("77", PEM)
    assert (await admin.post("/admin/merge-app", data={"csrf_token": admin.csrf})).status_code == 409
    next(fake for app_id, _, _, fake in created if app_id == "5").installed = ["acme/shop"]
    assert "main App merges here" in (await admin.get("/admin?refresh=1")).text

    r = await admin.post("/admin/merge-app/forget", data={"csrf_token": admin.csrf, "confirm": "on"})
    assert r.status_code == 303 and not git.merge_app.configured and git.configured
    ann = await client("ann")
    assert (await ann.post("/admin/merge-app", data={"csrf_token": ann.csrf})).status_code == 403


async def test_ruleset_download_uses_the_merge_app_only_where_it_is_installed(setup_web, sessions, monkeypatch):
    client, app, git, created, _ = setup_web
    admin = await client("root", admin=True)
    async with sessions() as s, s.begin():
        for provider, app_id in ((git, "5"), (git.merge_app, "6")):
            await provider.save(s, app_id=app_id, slug="x", html_url="https://github.com/apps/x", owner="", pem=PEM,
                                user_id=None)
    merge = created[-1][3]

    async def info():
        return repos.AppInfo(id="6", slug="x", html_url="https://github.com/apps/x")
    monkeypatch.setattr(merge, "app_info", info)
    url = "/admin/repositories/acme/shop/taskpod-sandbox.json"
    assert app_bypass((await admin.get(url)).json()) == [(4242, "pull_request")]
    merge.installed = ["acme/shop"]
    assert app_bypass((await admin.get(url)).json()) == [(6, "pull_request")]

    async def down(repo):
        raise GitHostUnavailable("HTTP 502")
    monkeypatch.setattr(merge, "installed_on", down)
    assert (await admin.get(url)).status_code == 502


# git.requireRulesets

async def queued(sessions, user, cluster, git, **overrides):
    worker = Worker(make_settings(**overrides), sessions, cluster, git)
    task_id = await submit(sessions, user)
    await worker.tick()
    return worker, task_id


async def test_tasks_need_rulesets_only_when_required(sessions, user, cluster, git):
    git.push_rule_sets["acme/shop"] = PushRules(repo="acme/shop", default_branch="main")
    _, task_id = await queued(sessions, user, cluster, git)
    assert (await load(sessions, task_id)).status == TaskStatus.STARTING
    minted = len(git.minted)
    worker, task_id = await queued(sessions, user, cluster, git, require_rulesets=True)
    task = await load(sessions, task_id)
    assert task.status == TaskStatus.FAILED and "git.requireRulesets" in task.failure_detail
    assert "tags are not restricted" in task.failure_detail and len(git.minted) == minted
    # Imported meanwhile: the next task starts at once, and the answer is reused for a while.
    del git.push_rule_sets["acme/shop"]
    assert await worker._missing_rulesets("acme/shop") == []
    git.push_rule_sets["acme/shop"] = PushRules(repo="acme/shop", default_branch="main")
    assert await worker._missing_rulesets("acme/shop") == []


async def test_a_github_outage_does_not_fail_a_task_that_needs_rulesets(sessions, user, cluster, git, monkeypatch):
    original = git.push_rules

    async def down(repo):
        raise GitHostUnavailable("HTTP 502")
    monkeypatch.setattr(git, "push_rules", down)
    worker, task_id = await queued(sessions, user, cluster, git, require_rulesets=True)
    assert (await load(sessions, task_id)).status == TaskStatus.STARTING and not cluster.jobs and not git.minted
    monkeypatch.setattr(git, "push_rules", original)
    worker._git_retries.clear()
    await worker.tick()
    assert cluster.jobs
