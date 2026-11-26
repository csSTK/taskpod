"""Git host interface. GitHub in v1; GitLab can implement the same methods later."""

from __future__ import annotations

from dataclasses import dataclass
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

    async def delete_branch(self, repo: str, branch: str) -> bool:
        """Delete a remote branch. False when it was already gone."""
        ...
