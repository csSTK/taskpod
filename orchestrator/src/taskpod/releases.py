"""Releases (BUILD_SPEC 9, "Releases"): admins release the repositories in git.repoReleases.

`promote` fast-forwards a release branch to the head of its source branch (e.g. prd to dev); the
push to the release branch starts the repository's own release workflow. `tag` creates a tag and
a GitHub release with generated notes on the head of a branch; the tag push starts the workflow.

Both act on the commit the admin saw: the form carries its SHA, and the release is refused when
the source branch has moved since the page was loaded.

Releases of one repository are serialised with a Postgres advisory lock held by the caller's
transaction, so two admins cannot tag or promote the same repository at once (this holds across
replicas too). The history row is committed in its own transaction before Taskpod acts on GitHub,
with an empty `url`, and completed afterwards: if Taskpod dies in between, the row stays without a
link, so the history still shows that a release was attempted. It is deleted again when GitHub
refuses the release. When GitHub's answer got lost (a timeout, a 5xx), Taskpod looks at the tag or
the release branch: the row is completed when the release is there, and stays without a link if not.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from taskpod.config import ReleaseConfig, Settings
from taskpod.db import repo
from taskpod.db.models import Release, User
from taskpod.git.base import (Comparison, GitHostError, GitHostRateLimited, GitHostUnavailable,
                              valid_ref_name)
from taskpod.logs import audit
from taskpod.service import ServiceError

log = logging.getLogger("taskpod.releases")

_TAG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/+-]{0,99}$")  # and valid_ref_name (no `..`, `.lock`, ...)
_SEMVER = re.compile(r"^(v?)(\d+)\.(\d+)\.(\d+)$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
SHOWN_COMMITS = 50


@dataclass
class Overview:
    """What releasing a repository would do now, for the Releases page and the API."""
    repo: str
    config: ReleaseConfig
    sha: str = ""  # head of the source branch: what would be released
    commits: list[tuple[str, str]] = field(default_factory=list)  # not yet released, oldest first
    pending: int = 0  # how many commits are not yet released
    latest_tag: str | None = None
    latest_url: str | None = None
    suggested_tag: str = ""
    problem: str | None = None  # why it cannot be released now
    warning: str | None = None  # the merge App is set up but not used here

    @property
    def releasable(self) -> bool:
        return self.problem is None and self.pending > 0

    def json(self) -> dict:
        return {"repo": self.repo, "type": self.config.type, "from": self.config.source,
                "to": self.config.to or None, "sha": self.sha or None, "pending": self.pending,
                "commits": [{"sha": c, "title": t} for c, t in self.commits],
                "latest_tag": self.latest_tag, "latest_url": self.latest_url,
                "suggested_tag": self.suggested_tag or None, "problem": self.problem, "warning": self.warning,
                "releasable": self.releasable}


def next_tag(tag: str | None) -> str:
    """The next patch version after `tag` (v1.2.3 -> v1.2.4), or v0.1.0 without one."""
    if not tag:
        return "v0.1.0"
    m = _SEMVER.match(tag)
    if not m:
        return ""
    prefix, major, minor, patch = m.groups()
    return f"{prefix}{major}.{minor}.{int(patch) + 1}"


def valid_tag(tag: str) -> bool:
    return bool(_TAG.match(tag)) and valid_ref_name(tag)


def _require_admin(user: User) -> None:
    if not user.is_admin:
        raise ServiceError(403, "admin_only", "Only admins can make releases.")


def _config(settings: Settings, repo_name: str) -> ReleaseConfig:
    config = settings.repo_releases.get(repo_name)
    if config is None:
        raise ServiceError(404, "no_release_config", f"No release is configured for {repo_name} (git.repoReleases).")
    return config


def _pending(cmp: Comparison) -> tuple[int, list[tuple[str, str]]]:
    commits = list(cmp.commits)[-SHOWN_COMMITS:]
    return cmp.ahead_by, commits


async def overview(git, repo_name: str, config: ReleaseConfig) -> Overview:
    ov = Overview(repo=repo_name, config=config)
    try:
        if config.type == "promote":
            cmp = await git.compare(repo_name, config.to, config.source)
            ov.sha = cmp.head_sha
            if cmp.status in ("behind", "diverged"):
                ov.problem = (f"{config.to} has commits that {config.source} does not have, so it cannot be "
                              f"fast-forwarded. Bring them into {config.source} first.")
            else:
                ov.pending, ov.commits = _pending(cmp)
        else:
            latest = await git.latest_release(repo_name)
            if latest is not None:
                ov.latest_tag, ov.latest_url = latest.tag, latest.url
                cmp = await git.compare(repo_name, latest.tag, config.source)
                ov.sha = cmp.head_sha
                if cmp.status in ("behind", "diverged") and cmp.ahead_by == 0:
                    ov.problem = f"{config.source} does not contain anything after {latest.tag}."
                ov.pending, ov.commits = _pending(cmp)
            else:
                cmp = await git.compare(repo_name, config.source, config.source)
                ov.sha, ov.pending = cmp.head_sha, 1  # first release: everything
            ov.suggested_tag = next_tag(ov.latest_tag)
    except GitHostError as exc:
        ov.problem = f"Could not read the repository: {exc}"
    ov.warning = await git.merge_app_warning(repo_name)
    return ov


async def overviews(settings: Settings, git) -> list[Overview]:
    return [await overview(git, name, config) for name, config in sorted(settings.repo_releases.items())]


async def history(s: AsyncSession, limit: int = 50) -> list[Release]:
    return list((await s.execute(select(Release).order_by(Release.id.desc()).limit(limit))).scalars())


def release_json(r: Release) -> dict:
    return {"id": r.id, "repo": r.repo, "kind": r.kind, "ref": r.ref, "sha": r.sha, "previous_sha": r.previous_sha,
            "commits": r.commits, "url": r.url, "user_id": str(r.user_id), "at": r.at.isoformat() if r.at else None}


async def _happened(git, repo_name: str, config: ReleaseConfig, ref: str, sha: str) -> bool:
    """Whether a release without an answer from GitHub is there all the same."""
    try:
        if config.type == "promote":
            return (await git.compare(repo_name, config.source, ref)).head_sha == sha
        return await git.tag_exists(repo_name, ref)
    except GitHostError as exc:
        log.warning("could not check a release", extra={"repo": repo_name, "ref": ref, "error": str(exc)})
        return False


async def create(s: AsyncSession, settings: Settings, git, user: User, repo_name: str, *, sha: str,
                 tag: str | None = None) -> Release:
    """Releases `repo_name` at `sha`, which must still be the head of the source branch."""
    _require_admin(user)
    config = _config(settings, repo_name)
    sha = (sha or "").strip().lower()
    if not _SHA.match(sha):
        raise ServiceError(422, "invalid_release", "The release needs the full commit SHA shown on the page.")
    tag = (tag or "").strip()
    if config.type == "tag" and not valid_tag(tag):
        raise ServiceError(422, "invalid_tag", "Give a tag name such as v1.2.3 (letters, digits, . _ / + -).")
    # One release per repository at a time; released when the caller's transaction ends.
    await s.execute(text("SELECT pg_advisory_xact_lock(hashtext('taskpod.release'), hashtext(:repo))"),
                    {"repo": repo_name})
    current = await overview(git, repo_name, config)
    if current.problem:
        raise ServiceError(409, "not_releasable", current.problem)
    if current.sha != sha:
        raise ServiceError(409, "source_moved", f"{config.source} has moved since the page was loaded "
                                                f"(now {current.sha[:12]}). Reload and check the commits again.")
    if current.pending == 0:
        raise ServiceError(409, "nothing_to_release", "There is nothing new to release.")
    try:
        if config.type == "promote":
            previous = (await git.compare(repo_name, config.source, config.to)).head_sha
            ref = config.to
        else:
            if await git.tag_exists(repo_name, tag):
                raise ServiceError(409, "tag_exists", f"The tag {tag} already exists.")
            previous, ref = None, tag
    except GitHostError as exc:
        raise ServiceError(502, "git_host_error", f"The release failed: {exc}") from None

    # The history row first, in its own transaction, so it survives whatever happens next.
    release = Release(repo=repo_name, kind=config.type, ref=ref, sha=sha, previous_sha=previous,
                      commits=current.pending, url=None, user_id=user.id, at=repo.now())
    async with AsyncSession(s.bind, expire_on_commit=False) as own:
        own.add(release)
        await own.commit()
        audit(log, "release_started", user_id=str(user.id), repo=repo_name, kind=config.type, ref=ref, sha=sha)
        try:
            if config.type == "promote":
                await git.fast_forward(repo_name, config.to, sha)
                url = f"https://{settings.git_host}/{repo_name}/tree/{config.to}"
            else:
                url = await git.create_release(repo_name, tag, sha)
        except GitHostError as exc:
            # A timeout or a 5xx may come after GitHub did it; every other error is a refusal.
            unknown = isinstance(exc, GitHostUnavailable) and not isinstance(exc, GitHostRateLimited)
            if not unknown:
                await own.delete(release)
                await own.commit()
                raise ServiceError(502, "git_host_error", f"The release failed: {exc}") from None
            if not await _happened(git, repo_name, config, ref, sha):
                raise ServiceError(502, "release_unknown", (
                    f"GitHub did not confirm the release ({exc}). Check {ref} on GitHub before you try again: "
                    "it may still have been made.")) from None
            url = (f"https://{settings.git_host}/{repo_name}/tree/{ref}" if config.type == "promote"
                   else f"https://{settings.git_host}/{repo_name}/releases/tag/{ref}")
        release.url = url
        await own.commit()
    audit(log, "release_created", user_id=str(user.id), repo=repo_name, kind=config.type, ref=ref, sha=sha)
    return release
