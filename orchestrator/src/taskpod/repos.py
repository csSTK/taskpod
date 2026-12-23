"""The repositories Taskpod works on, and what the admin page shows about them.

`git.allowedRepos` stays the boundary: Taskpod never works on a repository outside it. A wildcard
entry (`acme/*`) stands for the repositories the GitHub App is installed on that match it, so an
admin adds a repository by installing the App on it, without a Helm upgrade. The task and scoping
forms list those (`RepoCatalog.available`).

The admin page's Repositories section (`RepoCatalog.overview`) shows, per repository, whether the
App is installed and what the last preflight found about its `claude/**` ruleset, plus the
repositories the App is installed on that `git.allowedRepos` does not cover. `rulesets` builds the
rulesets to import on GitHub (Settings > Rules > Rulesets > Import a ruleset).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

from taskpod.config import ReleaseConfig, Settings
from taskpod.git.base import AppInfo
from taskpod.preflight import BRANCH_RULES_CHECK, MERGE_APP_CHECK

log = logging.getLogger("taskpod.repos")

# How long the App's installed repositories are reused, and how soon a failed lookup is retried.
CACHE_SECONDS = 60
RETRY_SECONDS = 20
WILDCARD_CHARS = "*?["
# GitHub's built-in "Repository admin" role, for ruleset bypass lists.
REPOSITORY_ADMIN_ROLE = 5


def is_pattern(entry: str) -> bool:
    return any(ch in entry for ch in WILDCARD_CHARS)


@dataclass
class RepoRow:
    name: str
    installed: bool | None  # None: the App's installations could not be read
    pipeline: str
    release: ReleaseConfig | None
    ruleset: list[str] | None  # what the last preflight found missing; None: not checked yet
    covered_by: str = ""  # the git.allowedRepos entry that allows it
    merge_installed: bool | None = None  # like `installed`, for the merge App
    merge_problems: list[str] | None = None  # like `ruleset`, for the merge App


@dataclass
class Overview:
    app: AppInfo | None
    rows: list[RepoRow]
    not_allowed: list[str]  # installed, but outside git.allowedRepos
    patterns: list[str]  # the wildcard entries of git.allowedRepos
    owners: list[str]  # owners named in git.allowedRepos, for the install link hint
    error: str | None = None
    checked_at: str | None = None
    merge_app: AppInfo | None = None
    merge_error: str | None = None


class RepoCatalog:
    def __init__(self, settings: Settings, git):
        self.settings = settings
        self.git = git
        self._installed: list[str] | None = None
        self._installed_at = 0.0
        self._failed_at = 0.0
        self._error: str | None = None
        self._app: AppInfo | None = None
        self._lock = asyncio.Lock()
        merge_app = getattr(git, "merge_app", None)
        self.merge = RepoCatalog(settings, merge_app) if merge_app is not None else None  # its installations

    def reset(self) -> None:
        """Forget what was cached, e.g. after the GitHub App was created."""
        self._installed, self._installed_at, self._failed_at, self._error, self._app = None, 0.0, 0.0, None, None
        if self.merge is not None:
            self.merge.reset()

    @property
    def exact(self) -> list[str]:
        return [p for p in self.settings.allowed_repos if not is_pattern(p)]

    async def installed(self, *, refresh: bool = False) -> list[str] | None:
        """The App's installed repositories (cached), or None when GitHub could not be asked and
        nothing was cached yet."""
        if not await self._has_app():
            return None
        now = time.monotonic()
        if not refresh and self._fresh(now):
            return self._installed
        async with self._lock:
            now = time.monotonic()
            if not refresh and self._fresh(now):
                return self._installed
            try:
                self._installed = await self.git.installed_repos()
                self._installed_at, self._error = now, None
            except Exception as exc:
                self._failed_at = now
                self._error = f"could not list the GitHub App's repositories: {type(exc).__name__}: {exc}"
                log.warning("listing installed repositories failed", extra={"error": self._error})
            return self._installed

    def _fresh(self, now: float) -> bool:
        if self._installed is not None and now - self._installed_at < CACHE_SECONDS:
            return True
        # After a failure, reuse what there is (maybe nothing) for a while instead of asking again.
        return self._failed_at > self._installed_at and now - self._failed_at < RETRY_SECONDS

    async def available(self) -> list[str]:
        """The repositories a task can be submitted for: the exact entries of git.allowedRepos and
        the installed repositories a wildcard entry covers. Without wildcards, GitHub is not asked."""
        if any(is_pattern(p) for p in self.settings.allowed_repos):
            return self._names(await self.installed())
        return sorted(set(self.exact), key=str.lower)

    def _names(self, installed: list[str] | None) -> list[str]:
        """The exact entries, as configured, and the allowed installed repositories, as GitHub
        writes them; each repository once."""
        found = {r.lower(): r for r in installed or [] if self.settings.repo_allowed(r)}
        found |= {r.lower(): r for r in self.exact}
        return [found[key] for key in sorted(found)]

    async def canonical(self, name: str) -> str:
        """The one spelling of an allowed repository's name that tasks are stored with, whatever
        case it was typed in: as `available` lists it, or as typed when GitHub cannot be asked."""
        known = {r.lower(): r for r in self.exact}
        if name.lower() not in known:
            known = {r.lower(): r for r in await self.available()}
        return known.get(name.lower(), name)

    async def _has_app(self) -> bool:
        """False while no GitHub App is set up (git/app_setup.py): nothing to ask GitHub then."""
        git = self.git
        return not hasattr(type(git), "configured") or git.configured or await git.load()

    async def app_info(self) -> AppInfo | None:
        if self._app is None and await self._has_app():
            try:
                self._app = await self.git.app_info()
            except Exception as exc:
                log.warning("reading the GitHub App failed", extra={"error": f"{type(exc).__name__}: {exc}"})
        return self._app

    async def overview(self, preflight_report: dict | None, *, refresh: bool = False) -> Overview:
        installed = await self.installed(refresh=refresh)
        on_github = {r.lower() for r in installed or []}
        checked, checked_at = _ruleset_results(preflight_report, BRANCH_RULES_CHECK)
        merge_checked, _ = _ruleset_results(preflight_report, MERGE_APP_CHECK)
        merge_repos = await self.merge.installed(refresh=refresh) if self.merge is not None else None
        merge_on = {r.lower() for r in merge_repos or []}
        rows = [RepoRow(name=n, installed=None if installed is None else n.lower() in on_github,
                        pipeline=self.settings.pipeline_for(n), release=self.settings.release_for(n),
                        ruleset=checked.get(n), covered_by=self.settings.allowed_by(n) or "",
                        merge_installed=None if merge_repos is None else n.lower() in merge_on,
                        merge_problems=merge_checked.get(n))
                for n in self._names(installed)]
        not_allowed = sorted((r for r in installed or [] if not self.settings.repo_allowed(r)), key=str.lower)
        patterns = [p for p in self.settings.allowed_repos if is_pattern(p)]
        owners = sorted({p.split("/", 1)[0] for p in self.settings.allowed_repos if "/" in p
                         and not is_pattern(p.split("/", 1)[0])})
        return Overview(app=await self.app_info(), rows=rows, not_allowed=not_allowed, patterns=patterns,
                        owners=owners, error=self._error,
                        checked_at=checked_at,
                        merge_app=await self.merge.app_info() if self.merge is not None else None,
                        merge_error=self.merge._error if self.merge is not None else None)


def _ruleset_results(report: dict | None, name: str) -> tuple[dict[str, list[str]], str | None]:
    for check in (report or {}).get("checks", []):
        if check.get("name") == name:
            return dict(check.get("repos") or {}), (report or {}).get("ran_at")
    return {}, (report or {}).get("ran_at")


def rulesets(settings: Settings, repo: str, app_id: str, merge_app_id: str = "") -> dict[str, dict]:
    """The rulesets that keep the sandbox token on claude/** branches in `repo`, by file name.

    `taskpod-sandbox`: every branch except claude/** (and what the pipeline and the release need)
    restricts creations, updates, deletions and force pushes. Repository admins can always bypass
    it; the Taskpod App only for pull requests, so admins can merge from Taskpod but no token of
    the App can push to those branches directly.

    `taskpod-tags`: every tag. A pushed tag can start a release workflow with publishing secrets,
    so the sandbox token must not create, move or delete one. Only repository admins bypass it;
    with a `tag` release the App must create tags, so that file leaves creation open.

    `taskpod-release` (promote releases only): the release branch is a fast-forward of a direct
    push, so the App must be able to push it. That is also open to the sandbox token, which is
    the price of one-click promote (README, "Merging and releases").

    `merge_app_id`: the merge App, when it is installed on `repo`. It takes the App's place in every
    bypass list, so nothing outside claude/** is open to a sandbox token, tag creation included.

    `taskpod-work-branches` (optional, never checked): claude/** branches take no force pushes, so a
    task cannot rewrite another's branch. Taskpod deletes merged and stale work branches itself, so
    deletions are blocked only when that is done by the merge App.
    """
    release = settings.release_for(repo)
    exclude = ["refs/heads/claude/**"]
    pipeline = settings.pipeline_for(repo)
    if pipeline == "wavework":
        exclude.append("refs/heads/__dolt_remote_info__")  # beads sync (README, Install step 1)
    elif pipeline in settings.factories:
        # Branches a factory syncs itself (factories.<name>.rulesetExclude), like wavework's beads.
        exclude += [f"refs/heads/{b}" for b in settings.factories[pipeline].ruleset_exclude]
    if release and release.type == "promote":
        exclude.append(f"refs/heads/{release.to}")
    admin = {"actor_id": REPOSITORY_ADMIN_ROLE, "actor_type": "RepositoryRole", "bypass_mode": "always"}
    acting = merge_app_id or app_id
    app = int(acting) if str(acting).isdigit() else acting

    def bypass(mode: str) -> dict:
        return {"actor_id": app, "actor_type": "Integration", "bypass_mode": mode}

    out = {"taskpod-sandbox": {
        "name": "taskpod-sandbox", "target": "branch", "enforcement": "active",
        "conditions": {"ref_name": {"include": ["~ALL"], "exclude": exclude}},
        "rules": [{"type": "creation"}, {"type": "update"}, {"type": "deletion"}, {"type": "non_fast_forward"}],
        "bypass_actors": [admin, bypass("pull_request")],
    }}
    if release and release.type == "promote":
        out["taskpod-release"] = {
            "name": "taskpod-release", "target": "branch", "enforcement": "active",
            "conditions": {"ref_name": {"include": [f"refs/heads/{release.to}"], "exclude": []}},
            "rules": [{"type": "update"}, {"type": "deletion"}, {"type": "non_fast_forward"}],
            "bypass_actors": [admin, bypass("always")],
        }
    # Tags: no task ever needs one. A `tag` release creates a new tag. Without a merge App that is
    # the App's token, which GitHub cannot tell from the sandbox's, so creation stays open there;
    # moving or deleting a tag is closed everywhere (Taskpod never does either).
    tag_release = bool(release and release.type == "tag")
    tag_rules = ["update", "deletion"] if tag_release and not merge_app_id else ["creation", "update", "deletion"]
    out["taskpod-tags"] = {
        "name": "taskpod-tags", "target": "tag", "enforcement": "active",
        "conditions": {"ref_name": {"include": ["~ALL"], "exclude": []}},
        "rules": [{"type": t} for t in tag_rules],
        "bypass_actors": [admin, bypass("always")] if tag_release and merge_app_id else [admin],
    }
    out["taskpod-work-branches"] = {
        "name": "taskpod-work-branches", "target": "branch", "enforcement": "active",
        "conditions": {"ref_name": {"include": ["refs/heads/claude/**"], "exclude": []}},
        "rules": [{"type": "non_fast_forward"}] + ([{"type": "deletion"}] if merge_app_id else []),
        "bypass_actors": [admin] + ([bypass("always")] if merge_app_id else []),
    }
    return out
