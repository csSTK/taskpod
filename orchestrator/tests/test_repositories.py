"""Repositories: wildcard entries of git.allowedRepos list the App's installed repositories, and
the admin page shows each repository with its ruleset state, a guide to add one, and the
rulesets to import on GitHub."""

import httpx

from conftest import make_settings
from fakes import FakeGit
from taskpod import preflight, repos
from taskpod.config import ReleaseConfig
from taskpod.git.base import PushRules
import test_web
from test_sec_github import mock_app
from test_web import TASK, csrf

web = test_web.web  # the shared app fixture


# Catalog

async def test_exact_entries_never_ask_github():
    git = FakeGit()
    catalog = repos.RepoCatalog(make_settings(allowed_repos=("b/two", "A/one")), git)
    assert await catalog.available() == ["A/one", "b/two"]
    assert git.installed_lookups == 0


async def test_wildcards_list_installed_repositories_and_cache_them():
    git = FakeGit()
    git.installed = ["acme/shop", "acme/api", "other/x"]
    catalog = repos.RepoCatalog(make_settings(allowed_repos=("acme/*", "solo/repo")), git)
    assert await catalog.available() == ["acme/api", "acme/shop", "solo/repo"]
    git.installed.append("acme/new")
    assert "acme/new" not in await catalog.available()  # cached
    assert git.installed_lookups == 1
    await catalog.installed(refresh=True)
    assert "acme/new" in await catalog.available()


async def test_github_down_falls_back_to_exact_entries_and_keeps_the_last_list():
    git = FakeGit()
    git.installed_down = True
    catalog = repos.RepoCatalog(make_settings(allowed_repos=("acme/*", "solo/repo")), git)
    assert await catalog.available() == ["solo/repo"]
    assert await catalog.available() == ["solo/repo"]
    assert git.installed_lookups == 1  # a failure is not retried on every page load

    git.installed_down, git.installed = False, ["acme/shop"]
    await catalog.installed(refresh=True)
    git.installed_down = True
    await catalog.installed(refresh=True)
    assert await catalog.available() == ["acme/shop", "solo/repo"]


async def test_overview_rows_ruleset_results_and_uncovered_installs():
    git = FakeGit()
    git.installed = ["acme/shop", "acme/api", "other/x"]
    settings = make_settings(allowed_repos=("acme/*", "solo/repo"), repo_pipelines={"acme/shop": "wavework"},
                             repo_releases={"acme/shop": ReleaseConfig(type="promote", source="dev", to="prd")})
    report = {"ran_at": "2026-12-04T14:00:00+00:00", "checks": [
        {"name": "branch_ruleset", "status": "warn", "detail": "", "repos": {"acme/shop": [], "solo/repo": ["x"]}}]}
    ov = await repos.RepoCatalog(settings, git).overview(report)
    rows = {r.name: r for r in ov.rows}
    assert list(rows) == ["acme/api", "acme/shop", "solo/repo"]
    assert rows["acme/shop"].ruleset == [] and rows["solo/repo"].ruleset == ["x"] and rows["acme/api"].ruleset is None
    assert rows["solo/repo"].installed is False and rows["acme/shop"].installed is True
    assert rows["acme/shop"].pipeline == "wavework" and rows["acme/shop"].release.to == "prd"
    assert rows["acme/api"].covered_by == "acme/*" and rows["solo/repo"].covered_by == "solo/repo"
    assert ov.not_allowed == ["other/x"] and ov.patterns == ["acme/*"] and ov.owners == ["acme", "solo"]
    assert ov.app.slug == "taskpod-test" and ov.checked_at == "2026-12-04T14:00:00+00:00" and ov.error is None


async def test_rulesets_exclude_work_beads_and_release_branches():
    settings = make_settings(repo_pipelines={"acme/shop": "wavework"},
                             repo_releases={"acme/shop": ReleaseConfig(type="promote", source="dev", to="prd"),
                                            "acme/lib": ReleaseConfig(type="tag", source="main")})
    shop = repos.rulesets(settings, "acme/shop", "4242")
    sandbox = shop["taskpod-sandbox"]
    assert sandbox["conditions"]["ref_name"] == {
        "include": ["~ALL"], "exclude": ["refs/heads/claude/**", "refs/heads/__dolt_remote_info__", "refs/heads/prd"]}
    assert {r["type"] for r in sandbox["rules"]} == {"creation", "update", "deletion", "non_fast_forward"}
    assert {"actor_id": 4242, "actor_type": "Integration", "bypass_mode": "pull_request"} in sandbox["bypass_actors"]
    assert shop["taskpod-release"]["conditions"]["ref_name"]["include"] == ["refs/heads/prd"]
    assert {"actor_id": 4242, "actor_type": "Integration", "bypass_mode": "always"} in shop["taskpod-release"]["bypass_actors"]

    lib = repos.rulesets(settings, "acme/lib", "4242")
    assert list(lib) == ["taskpod-sandbox", "taskpod-tags", "taskpod-work-branches"]
    assert lib["taskpod-sandbox"]["conditions"]["ref_name"]["exclude"] == ["refs/heads/claude/**"]


async def test_tags_ruleset_covers_every_tag_and_bypasses_only_admins():
    settings = make_settings(repo_releases={"acme/lib": ReleaseConfig(type="tag", source="main"),
                                            "acme/shop": ReleaseConfig(type="promote", source="dev", to="prd")})
    for repo in ("acme/plain", "acme/shop"):
        tags = repos.rulesets(settings, repo, "4242")["taskpod-tags"]
        assert tags["target"] == "tag" and tags["enforcement"] == "active"
        assert tags["conditions"]["ref_name"] == {"include": ["~ALL"], "exclude": []}
        assert {r["type"] for r in tags["rules"]} == {"creation", "update", "deletion"}
        assert all(a["actor_type"] != "Integration" for a in tags["bypass_actors"])
    # A tag release creates the tag with the App's token: creation open, moving and deleting closed.
    lib = repos.rulesets(settings, "acme/lib", "4242")["taskpod-tags"]
    assert {r["type"] for r in lib["rules"]} == {"update", "deletion"}
    assert all(a["actor_type"] != "Integration" for a in lib["bypass_actors"])


async def test_preflight_check_records_each_repository():
    git = FakeGit()
    git.installed = ["acme/shop"]
    git.push_rule_sets["solo/repo"] = PushRules(repo="solo/repo", default_branch="main")
    check = await preflight.check_branch_rulesets(git, make_settings(allowed_repos=("acme/*", "solo/repo")))
    assert check.repos["acme/shop"] == [] and "the default branch main is not protected" in check.repos["solo/repo"]


async def test_app_info_reads_the_app():
    calls: list[httpx.Request] = []
    info = await mock_app(lambda r: httpx.Response(200, json={"id": 99, "slug": "my-taskpod",
                                                             "html_url": "https://github.com/apps/my-taskpod"}),
                          calls).app_info()
    assert (info.id, info.slug, info.html_url) == ("99", "my-taskpod", "https://github.com/apps/my-taskpod")
    assert calls[0].url.path == "/app" and calls[0].headers["Authorization"].startswith("Bearer ey")


# Pages

REPORT = {"ran_at": "2026-12-04T14:00:00+00:00", "phase": "full", "ok": True, "checks": [
    {"name": "branch_ruleset", "status": "warn", "detail": "", "fix": "", "repos": {"acme/shop": ["missing x"]}}]}


async def test_task_form_lists_installed_repositories_not_the_pattern(web, git):
    client, *_ = web
    git.installed = ["acme/shop", "elsewhere/x"]
    c = await client("ann", token=True)
    page = (await c.get("/tasks/new")).text
    assert ">acme/shop</option>" in page
    assert ">acme/*</option>" not in page and "elsewhere/x" not in page
    r = await c.post("/api/tasks", json=TASK, headers=csrf(c))
    assert r.status_code == 201, r.text
    assert ">acme/shop</option>" in (await c.get("/scope")).text


async def test_admin_repositories_section_and_ruleset_download(web, git):
    client, app, _ = web
    git.installed = ["acme/shop", "elsewhere/x"]

    async def report():
        return REPORT
    app.state.preflight_report = report
    admin = await client("root", admin=True)
    page = (await admin.get("/admin")).text
    assert 'id="repositories"' in page and "missing x" in page and "Add a repository" in page
    assert "https://github.com/apps/taskpod-test/installations/new" in page
    assert "elsewhere/x" in page and "does not cover it" in page
    assert "/admin/repositories/acme/shop/taskpod-sandbox.json" in page

    r = await admin.get("/admin/repositories/acme/shop/taskpod-sandbox.json")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    assert r.json()["bypass_actors"][1] == {"actor_id": 4242, "actor_type": "Integration", "bypass_mode": "pull_request"}
    assert (await admin.get("/admin/repositories/acme/shop/taskpod-release.json")).status_code == 404
    assert (await admin.get("/admin/repositories/evil/repo/taskpod-sandbox.json")).status_code == 404

    ann = await client("ann")
    assert (await ann.get("/admin/repositories/acme/shop/taskpod-sandbox.json")).status_code == 403
