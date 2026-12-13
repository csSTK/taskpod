"""Security fixes around the GitHub client, ref names and releases.

- every page of check runs and commit statuses is read before a merge;
- the claude/** ruleset is checked with read-only calls (preflight `branch_ruleset`);
- tag, branch and repository names cannot move a GitHub API path to another endpoint;
- a release's history row is committed before GitHub is touched, and releases of one repository
  are serialised;
- work branch names are always valid Git refs.
"""

import asyncio
import json
import shutil
import subprocess
import uuid

import httpx
import pytest
from sqlalchemy import select

from taskpod import preflight, releases
from taskpod.config import ReleaseConfig
from taskpod.db.models import Release, User
from taskpod.db.repo import work_branch_for
from taskpod.git.base import GitHostError, PushRules, valid_ref_name
from taskpod.git.github import RULES_PROBE_BRANCH, TOO_MANY_CHECKS, GitHubApp
from taskpod.service import ServiceError
from conftest import make_settings
from fakes import FakeGit


def mock_app(handler, calls: list) -> GitHubApp:
    def wrapped(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        path = request.url.path
        if path.endswith("/installation"):
            return httpx.Response(200, json={"id": 7})
        if path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": "ghs_x"})
        return handler(request)

    from test_merge_release import _key
    return GitHubApp("1", _key(), client=httpx.AsyncClient(base_url="https://api.github.com",
                                                          transport=httpx.MockTransport(wrapped)))


def _git_ref_ok(name: str) -> bool | None:
    if not shutil.which("git"):
        return None
    return subprocess.run(["git", "check-ref-format", f"refs/heads/{name}"]).returncode == 0


# 1. Every page of checks

async def test_check_status_reads_every_page():
    calls: list[httpx.Request] = []

    def handler(request):
        page = int(request.url.params.get("page", "1"))
        assert request.url.params["per_page"] == "100"
        if request.url.path.endswith("/check-runs"):
            runs = ([{"name": f"ok{i}", "status": "completed", "conclusion": "success"} for i in range(100)]
                    if page == 1 else [{"name": "late", "status": "completed", "conclusion": "failure"}])
            return httpx.Response(200, json={"total_count": 101, "check_runs": runs})
        if request.url.path.endswith("/status"):
            sts = ([{"context": f"s{i}", "state": "success"} for i in range(100)]
                   if page == 1 else [{"context": "deploy", "state": "error"}])
            return httpx.Response(200, json={"total_count": 101, "statuses": sts})
        return httpx.Response(404)

    app = mock_app(handler, calls)
    status = await app.check_status("a/b", "s" * 40)
    assert status.failed == ("deploy", "late") and status.pending == ()
    assert sum(1 for c in calls if c.url.path.endswith("/check-runs")) == 2
    assert sum(1 for c in calls if c.url.path.endswith("/status")) == 2


async def test_check_status_beyond_the_bound_counts_as_pending():
    def handler(request):
        if request.url.path.endswith("/check-runs"):
            return httpx.Response(200, json={"total_count": 5000, "check_runs": [
                {"name": "ok", "status": "completed", "conclusion": "success"}] * 100})
        return httpx.Response(200, json={"total_count": 0, "statuses": []})

    status = await mock_app(handler, []).check_status("a/b", "s" * 40)
    assert status.pending == (TOO_MANY_CHECKS,)


# 2. Pull request base, the ruleset check

async def test_pull_request_reports_its_base_branch():
    def handler(request):
        return httpx.Response(200, json={"state": "open", "html_url": "u", "mergeable": True,
                                         "mergeable_state": "clean", "base": {"ref": "main"},
                                         "head": {"ref": "claude/x", "sha": "h", "repo": {"full_name": "a/b"}}})

    pr = await mock_app(handler, []).pull_request("a/b", 3)
    assert pr.base == "main" and pr.head == "claude/x"


async def test_push_rules_uses_read_only_calls():
    calls: list[httpx.Request] = []
    rules = {"main": [{"type": "pull_request"}],
             RULES_PROBE_BRANCH: [{"type": "creation"}, {"type": "update"}, {"type": "deletion"}],
             "claude/taskpod-ruleset-check": []}

    def handler(request):
        path = request.url.path
        if path == "/repos/a/b":
            return httpx.Response(200, json={"default_branch": "main"})
        if path == "/repos/a/b/branches/main":
            return httpx.Response(200, json={"protected": False})
        if path.startswith("/repos/a/b/rules/branches/"):
            return httpx.Response(200, json=rules[path.removeprefix("/repos/a/b/rules/branches/")])
        if path == "/repos/a/b/rulesets":
            assert request.url.params["targets"] == "tag" and request.url.params["includes_parents"] == "true"
            return httpx.Response(200, json=[{"id": 1, "target": "tag", "enforcement": "active"},
                                             {"id": 2, "target": "tag", "enforcement": "active"},
                                             {"id": 3, "target": "tag", "enforcement": "evaluate"}])
        if path == "/repos/a/b/rulesets/1":
            return httpx.Response(200, json={"conditions": {"ref_name": {"include": ["~ALL"], "exclude": []}},
                                             "rules": [{"type": "creation"}, {"type": "update"},
                                                       {"type": "deletion"}]})
        if path == "/repos/a/b/rulesets/2":  # only some tags: not counted
            return httpx.Response(200, json={"conditions": {"ref_name": {"include": ["refs/tags/v*"]}},
                                             "rules": [{"type": "required_signatures"}]})
        return httpx.Response(404)

    pr = await mock_app(handler, calls).push_rules("a/b")
    assert pr.default_branch_rules == {"pull_request"} and pr.other_branch_rules == {"creation", "update", "deletion"}
    assert pr.work_branch_rules == frozenset() and pr.default_branch_protected is False
    assert pr.tag_rules == {"creation", "update", "deletion"}
    assert "/repos/a/b/rulesets/3" not in [c.url.path for c in calls]
    assert preflight.push_rules_problems(pr) == []
    assert all(c.method == "GET" for c in calls if not c.url.path.endswith("/access_tokens"))
    perms = [json.loads(c.content)["permissions"] for c in calls if c.url.path.endswith("/access_tokens")]
    assert perms == [{"contents": "read", "metadata": "read"}]


async def test_installed_repos_lists_every_installation():
    def handler(request):
        if request.url.path == "/app/installations":
            return httpx.Response(200, json=[{"id": 1}, {"id": 2}])
        if request.url.path == "/installation/repositories":
            return httpx.Response(200, json={"total_count": 1, "repositories": [{"full_name": "acme/x"}]})
        return httpx.Response(404)

    calls: list[httpx.Request] = []
    assert await mock_app(handler, calls).installed_repos() == ["acme/x"]
    assert [json.loads(c.content) for c in calls if c.url.path.endswith("/access_tokens")] == [
        {"permissions": {"metadata": "read"}}] * 2


async def test_branch_ruleset_check_passes_and_warns():
    git = FakeGit()
    settings = make_settings(allowed_repos=("acme/*", "solo/repo"),
                             repo_releases={"acme/tool": ReleaseConfig(type="tag", source="main")})
    git.installed = ["acme/shop", "other/x"]
    check = await preflight.check_branch_rulesets(git, settings)
    assert check.status == preflight.PASS and check.detail.startswith("3 repositories")
    assert preflight.branch_rules_warning({"checks": [vars(check)]}) is None

    git.push_rule_sets["acme/shop"] = PushRules(repo="acme/shop", default_branch="main")
    git.push_rule_sets["solo/repo"] = PushRules(
        repo="solo/repo", default_branch="dev", default_branch_protected=True,
        other_branch_rules=frozenset({"creation", "update"}), work_branch_rules=frozenset({"update"}))
    check = await preflight.check_branch_rulesets(git, settings)
    assert check.status == preflight.WARN and check.fix == preflight.BRANCH_RULES_FIX
    assert "acme/shop: branches outside claude/** are not restricted (creation, update)" in check.detail
    assert "the default branch main is not protected" in check.detail
    assert "solo/repo: claude/** branches are restricted too (update)" in check.detail
    assert "other/x" not in check.detail and "acme/tool" not in check.detail
    assert "ruleset" in preflight.branch_rules_warning({"checks": [vars(check)]})


async def test_ruleset_check_warns_without_tag_rules():
    git = FakeGit()
    settings = make_settings(allowed_repos=("acme/app", "acme/lib"),
                             repo_releases={"acme/lib": ReleaseConfig(type="tag", source="main")})
    branches_only = dict(default_branch="main", default_branch_rules=frozenset({"pull_request"}),
                         other_branch_rules=frozenset({"creation", "update", "deletion"}))
    git.push_rule_sets["acme/app"] = PushRules(repo="acme/app", **branches_only)
    git.push_rule_sets["acme/lib"] = PushRules(repo="acme/lib", tag_rules=frozenset({"update", "deletion"}),
                                               **branches_only)
    check = await preflight.check_branch_rulesets(git, settings)
    assert check.status == preflight.WARN
    assert check.repos["acme/app"] == ["tags are not restricted (creation, deletion, update)"]
    assert check.repos["acme/lib"] == []  # a tag release leaves creation to the App


async def test_branch_ruleset_check_never_raises():
    class Broken(FakeGit):
        async def installed_repos(self):
            raise GitHostError("HTTP 401")

        async def push_rules(self, repo):
            raise GitHostError("HTTP 404")

    check = await preflight.check_branch_rulesets(Broken(), make_settings(allowed_repos=("acme/*", "a/b")))
    assert check.status == preflight.WARN
    assert "a/b: could not read its rules" in check.detail and "could not list the App's repositories" in check.detail


async def test_full_preflight_adds_the_ruleset_check(monkeypatch):
    monkeypatch.setattr(preflight, "run", lambda phase, env=None: {"ok": True, "phase": phase, "checks": []})
    report = await preflight.run_async("full", git=FakeGit(), settings=make_settings(allowed_repos=("a/b",)))
    assert [c["name"] for c in report["checks"]] == [preflight.BRANCH_RULES_CHECK]
    report = await preflight.run_async("hook", git=FakeGit(), settings=make_settings())
    assert report["checks"] == []


# 3. Ref names in API paths

@pytest.mark.parametrize("name", ["v1.2.3", "release/1.0", "v1+build", "claude/SHOP-1-abcd1234", "a_b"])
def test_valid_ref_names(name):
    assert valid_ref_name(name) and releases.valid_tag(name)
    assert _git_ref_ok(name) in (True, None)


@pytest.mark.parametrize("name", ["a/../../x", "..", "a/./b", "x.lock", "a/b.lock", ".hidden", "a/.b", "a..b",
                                  "a@{1}", "@", "a/", "a//b", "a.", "a b", "a~1", "a^", "a:b", "a?", "a*",
                                  "a[b", "a\\b", "-x", ""])
def test_invalid_ref_names(name):
    assert not valid_ref_name(name) and not releases.valid_tag(name)


async def test_refs_and_repos_cannot_reach_other_endpoints():
    calls: list[httpx.Request] = []
    app = mock_app(lambda r: httpx.Response(404), calls)
    with pytest.raises(GitHostError):
        await app.tag_exists("a/b", "a/../../../user")
    with pytest.raises(GitHostError):
        await app.create_release("a/b", "x/../y", "s" * 40)
    with pytest.raises(GitHostError):
        await app.fast_forward("a/b", "../../x", "s" * 40)
    with pytest.raises(GitHostError):
        await app.delete_branch("a/b", "claude/../../x")
    with pytest.raises(GitHostError):
        await app.compare("a/b", "main", "../x")
    assert await app.branch_exists("a/b", "a/../../x") is False
    with pytest.raises(GitHostError):
        await app.branch_exists("acme/..", "main")
    assert calls == []


async def test_ref_path_components_are_encoded():
    calls: list[httpx.Request] = []
    app = mock_app(lambda r: httpx.Response(404), calls)
    assert await app.tag_exists("a/b", "v1+build") is False
    assert calls[-1].url.raw_path == b"/repos/a/b/git/ref/tags/v1%2Bbuild"


async def test_release_rejects_dot_segments_in_tags(sessions):
    admin = await _admin(sessions)
    git = FakeGit()
    async with sessions() as s, s.begin():
        with pytest.raises(ServiceError) as exc:
            await releases.create(s, _settings(), git, admin, "acme/tool", sha=SHA, tag="a/../../x")
    assert exc.value.code == "invalid_tag" and git.releases == []


# 4. Releases: history first, one at a time

SHA = "a" * 40


def _settings():
    return make_settings(repo_releases={"acme/tool": ReleaseConfig(type="tag", source="main"),
                                        "acme/shop": ReleaseConfig(type="promote", source="dev", to="prd")})


async def _admin(sessions) -> User:
    async with sessions() as s, s.begin():
        u = User(id=uuid.uuid4(), subject=f"rel-{uuid.uuid4().hex[:6]}", display_name="Admin", is_admin=True)
        s.add(u)
    return u


async def _rows(sessions) -> list[Release]:
    async with sessions() as s:
        return list((await s.execute(select(Release).order_by(Release.id))).scalars())


async def test_release_row_is_committed_before_github_acts(sessions):
    admin = await _admin(sessions)
    seen: list[list[tuple[str, str | None]]] = []

    class Watching(FakeGit):
        async def create_release(self, repo, tag, sha):
            seen.append([(r.ref, r.url) for r in await _rows(sessions)])
            return await super().create_release(repo, tag, sha)

    git = Watching()
    git.heads["main"] = SHA
    async with sessions() as s:
        await s.begin()
        release = await releases.create(s, _settings(), git, admin, "acme/tool", sha=SHA, tag="v1.0.0")
        await s.rollback()  # the caller's transaction fails after GitHub acted
    assert seen == [[("v1.0.0", None)]]
    assert release.url.endswith("/v1.0.0")
    assert [(r.ref, r.url) for r in await _rows(sessions)] == [("v1.0.0", release.url)]


async def test_failed_release_leaves_no_row(sessions):
    admin = await _admin(sessions)
    git = FakeGit()
    git.heads["dev"] = SHA
    from taskpod.git.base import Comparison
    git.comparisons[("prd", "dev")] = Comparison(status="ahead", ahead_by=2, behind_by=0, head_sha=SHA)
    git.fail_release = "could not move prd (HTTP 422)"
    async with sessions() as s, s.begin():
        with pytest.raises(ServiceError) as exc:
            await releases.create(s, _settings(), git, admin, "acme/shop", sha=SHA)
    assert exc.value.status == 502
    assert await _rows(sessions) == []


async def test_concurrent_tag_releases_are_serialised(sessions):
    admin = await _admin(sessions)

    class Slow(FakeGit):
        async def create_release(self, repo, tag, sha):
            await asyncio.sleep(0.3)
            return await super().create_release(repo, tag, sha)

    git = Slow()
    git.heads["main"] = SHA

    async def attempt():
        async with sessions() as s, s.begin():
            return await releases.create(s, _settings(), git, admin, "acme/tool", sha=SHA, tag="v2.0.0")

    results = await asyncio.gather(attempt(), attempt(), return_exceptions=True)
    assert git.releases == [("v2.0.0", SHA)]
    errors = [r for r in results if isinstance(r, ServiceError)]
    assert len(errors) == 1 and errors[0].code == "tag_exists"
    assert len(await _rows(sessions)) == 1


# 5. Work branch names

@pytest.mark.parametrize("key", ["AB..12", "x.lock", "x.lock.", "..x..", "a@{b}", "a/../b", ".lock", "-.-",
                                 "a.-b", "a-.b", "a~^:?*[\\b", "ä ö", "SHOP-142", "a" * 300, "x." * 50,
                                 "@", "a..lock"])
def test_work_branch_is_always_a_valid_ref(key):
    name = work_branch_for(uuid.UUID("12345678-0000-0000-0000-000000000000"), key)
    assert name.startswith("claude/") and name.endswith("-12345678") or name == "claude/task-12345678"
    assert valid_ref_name(name), name
    assert _git_ref_ok(name) in (True, None), name
    assert ".." not in name and "/." not in name and ".-" not in name and "-." not in name


def test_work_branch_examples():
    tid = uuid.UUID("12345678-0000-0000-0000-000000000000")
    assert work_branch_for(tid, "AB..12") == "claude/AB.12-12345678"
    assert work_branch_for(tid, "x.lock") == "claude/x.lock-12345678"
    assert work_branch_for(tid, "..") == "claude/task-12345678"


# Tokens that write commits get the Workflows permission when the installation has it

def _token_app(granted: dict, calls: list):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 7, "permissions": granted})
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": "ghs_x"})
        return httpx.Response(404)

    from test_merge_release import _key
    return GitHubApp("1", _key(), client=httpx.AsyncClient(base_url="https://api.github.com",
                                                          transport=httpx.MockTransport(handler)))


async def test_sandbox_token_asks_for_workflows_only_when_granted():
    for granted, expected in (
        ({"contents": "write", "metadata": "read"}, {"contents": "write"}),
        ({"contents": "write", "workflows": "read"}, {"contents": "write"}),
        ({"contents": "write", "workflows": "write"}, {"contents": "write", "workflows": "write"}),
    ):
        calls: list[httpx.Request] = []
        assert await _token_app(granted, calls).sandbox_token("a/b") == "ghs_x"
        asked = [json.loads(c.content)["permissions"] for c in calls if c.url.path.endswith("/access_tokens")]
        assert asked == [expected], granted
    calls = []
    assert await _token_app({"contents": "write"}, calls).read_token("a/b") == "ghs_x"
    assert [json.loads(c.content)["permissions"] for c in calls
            if c.url.path.endswith("/access_tokens")] == [{"contents": "read"}]
