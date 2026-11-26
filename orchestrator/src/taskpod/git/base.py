"""Git host interface. GitHub in v1; GitLab can implement the same methods later."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


class GitHostError(Exception):
    pass


@dataclass(frozen=True)
class PullRequestSpec:
    repo: str
    title: str
    body: str
    base: str
    head: str


@dataclass(frozen=True)
class PullRequestState:
    number: int
    state: str  # open, closed or merged
    head: str  # head branch name
    url: str


@dataclass(frozen=True)
class Feedback:
    """One piece of review feedback on a pull request (BUILD_SPEC 9, revising a task)."""
    kind: str  # review (a review's summary), review_comment (on a line of code), comment (conversation)
    author: str
    body: str
    at: datetime
    path: str | None = None
    line: int | None = None
    outdated: bool = False  # a review comment whose line has changed since it was written
    state: str | None = None  # a review's state: approved, changes_requested, commented


# Taskpod's own revision comments start with this, so they are never fed back as review feedback.
REVISION_MARKER = "<!-- taskpod-revision"

_PR_URL = re.compile(r"/pull/(\d+)/?$")


def pr_number(url: str | None) -> int | None:
    """The number of a pull request from its web URL."""
    match = _PR_URL.search(url or "")
    return int(match.group(1)) if match else None


class GitHost(Protocol):
    async def sandbox_token(self, repo: str) -> str:
        """Short-lived token for one repository that can push branches and nothing else."""
        ...

    async def read_token(self, repo: str) -> str:
        """Short-lived token for one repository that can only read it (scoping chats)."""
        ...

    async def open_pull_request(self, pr: PullRequestSpec) -> str:
        """Open the PR, or return the existing one for the same head. Returns its URL."""
        ...

    async def pull_request_merged(self, repo: str, pr_url: str) -> bool:
        """Whether the pull request at `pr_url` is merged (polled; there are no webhooks)."""
        ...

    async def pull_request(self, repo: str, number: int) -> PullRequestState:
        """State and head branch of one pull request."""
        ...

    async def pull_request_feedback(self, repo: str, number: int, since: datetime | None) -> list[Feedback]:
        """Review summaries, review comments and conversation comments written after `since`,
        oldest first, without Taskpod's own comments."""
        ...

    async def comment_on_pull_request(self, repo: str, number: int, body: str, marker: str) -> None:
        """Add a conversation comment, unless one containing `marker` exists already."""
        ...

    async def delete_branch(self, repo: str, branch: str) -> bool:
        """Delete a remote branch. False when it was already gone."""
        ...

    async def branch_exists(self, repo: str, branch: str) -> bool:
        """Whether a remote branch exists (partial work of a pod that ended without a result; the
        base branch of a new task or scoping chat)."""
        ...

    async def list_branches(self, repo: str) -> list[str]:
        """Names of the repository's branches (at most MAX_PAGES pages of 100)."""
        ...
