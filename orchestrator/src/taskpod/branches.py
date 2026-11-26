"""Base branch check for new tasks and scoping chats (BUILD_SPEC 8 and 15.1).

A task or chat on a branch that does not exist fails only once its sandbox tries to clone it.
So submitting asks the Git host first. When the host cannot be reached, submitting is not
blocked: the clone would still report the problem.

The branch list (for the form's suggestions and "Did you mean …?") is cached per repository for a
minute, in memory: it is a convenience, nothing depends on it for correctness.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from taskpod.git.base import GitHostError

log = logging.getLogger("taskpod.branches")

CACHE_SECONDS = 60
_cache: dict[str, tuple[float, list[str]]] = {}


@dataclass(frozen=True)
class Missing:
    branch: str
    suggestion: str | None  # an existing branch with the same name in another case


async def list_branches(git, repo: str) -> list[str] | None:
    """The repository's branch names, briefly cached. None when the Git host fails."""
    hit = _cache.get(repo)
    if hit is not None and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]
    try:
        names = sorted(await git.list_branches(repo))
    except (GitHostError, AttributeError) as exc:
        log.warning("listing branches failed", extra={"repo": repo, "error": str(exc)})
        return None
    _cache[repo] = (time.monotonic(), names)
    return names


def forget(repo: str | None = None) -> None:
    """Drop the cache (tests, or one repository)."""
    if repo is None:
        _cache.clear()
    else:
        _cache.pop(repo, None)


def suggest(branch: str, names: list[str]) -> str | None:
    """An existing branch that differs from `branch` only in case."""
    folded = branch.casefold()
    return next((n for n in names if n.casefold() == folded and n != branch), None)


async def check(git, repo: str, branch: str) -> Missing | None:
    """Missing(...) when the Git host says `branch` does not exist in `repo`; None when it exists
    or the host could not be asked (a warning is logged)."""
    try:
        if await git.branch_exists(repo, branch):
            return None
    except GitHostError as exc:
        log.warning("checking the base branch failed; not blocking",
                    extra={"repo": repo, "branch": branch, "error": str(exc)})
        return None
    forget(repo)  # the user may have just pushed the branch; don't suggest from a stale list
    names = await list_branches(git, repo)
    return Missing(branch=branch, suggestion=suggest(branch, names or []))
