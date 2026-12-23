"""Git host interface. GitHub in v1; GitLab can implement the same methods later."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


class GitHostError(Exception):
    pass


class GitHostUnavailable(GitHostError):
    """The Git host did not answer, failed (5xx) or limited the rate: the same call may work later."""


class GitHostRateLimited(GitHostUnavailable):
    """The Git host refused the call because of its rate limit; `retry_after` seconds from now it
    may answer again. Polling stops until then, so it does not starve the calls tasks need."""

    def __init__(self, message: str, retry_after: float = 60):
        super().__init__(message)
        self.retry_after = retry_after


class AppNotInstalled(GitHostError):
    """The GitHub App is not installed on the repository (or its installation is suspended)."""


class MergeRefused(GitHostError):
    """GitHub refused to merge: not mergeable (405) or the head moved (409)."""


@dataclass(frozen=True)
class AppInfo:
    """The GitHub App itself: its numeric id (for ruleset bypass lists) and its public page."""
    id: str
    slug: str
    html_url: str


@dataclass(frozen=True)
class PullRequestSpec:
    repo: str
    title: str
    body: str
    base: str
    head: str
    draft: bool = False


@dataclass(frozen=True)
class PullRequestState:
    number: int
    state: str  # open, closed or merged
    head: str  # head branch name
    url: str
    head_sha: str = ""
    # GitHub's mergeable_state: clean, unstable, has_hooks, dirty (conflicts), behind, blocked,
    # draft, or unknown while GitHub still computes it.
    mergeable_state: str = "unknown"
    base: str = ""  # base branch name; "" when unknown
    merged_at: datetime | None = None  # when GitHub merged it
    draft: bool = False
    # When anything on the PR last changed (reviews, comments, pushes; not checks). None: unknown.
    updated_at: datetime | None = None
    # GitHub's own test merge of the head into the base; "" when there is none (conflicts) or it is
    # still being computed.
    merge_commit_sha: str = ""


@dataclass(frozen=True)
class Commit:
    sha: str
    tree: str  # the SHA of its content: equal trees are equal files
    parents: tuple[str, ...] = ()


@dataclass(frozen=True)
class RulesetAccess:
    """An active ruleset of a repository and whether the App that asked may bypass it."""
    name: str
    rules: frozenset[str]  # rule types
    refs: frozenset[str]  # the branches asked about that it covers; "tags" for a ruleset on every tag
    bypass: str = ""  # always, pull_requests_only, exempt, never; "" when GitHub does not say


@dataclass(frozen=True)
class PushRules:
    """What GitHub enforces on pushes to one repository, as far as a read-only token can see it.

    The sandbox token has `contents: write` on the whole repository; only a ruleset keeps it on
    `claude/**`. Rule types are GitHub's ruleset rule types (creation, update, deletion,
    pull_request, ...). Bypass actors are not visible to Taskpod's token.
    """
    repo: str
    default_branch: str
    default_branch_rules: frozenset[str] = frozenset()
    default_branch_protected: bool = False  # classic branch protection
    other_branch_rules: frozenset[str] = frozenset()  # a new branch outside claude/**
    work_branch_rules: frozenset[str] = frozenset()  # a new branch under claude/**
    tag_rules: frozenset[str] = frozenset()  # active tag rulesets that cover every tag (~ALL)


@dataclass(frozen=True)
class CheckStatus:
    """Check runs and commit statuses of one commit, by name."""
    pending: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    # Cancelled or stale, and no other run of that check on the commit ended otherwise.
    cancelled: tuple[str, ...] = ()


@dataclass(frozen=True)
class CheckFailure:
    """A failed check run or commit status of a commit, with what it reported (BUILD_SPEC 9,
    "Fixing failing checks")."""
    name: str
    conclusion: str  # failure, timed_out, action_required, error (status) ...
    url: str = ""
    output: str = ""  # the check run's title, summary and text, or the status's description
    annotations: tuple[str, ...] = ()  # "path:line: level: message"
    log_tail: str = ""  # last lines of the GitHub Actions job log (with Actions: read)


@dataclass(frozen=True)
class Comparison:
    """`head` compared with `base`: `ahead` when head only adds commits (a fast-forward)."""
    status: str  # ahead, behind, diverged, identical
    ahead_by: int
    behind_by: int
    head_sha: str
    # (sha, first line of the message), oldest first; with more than 100 only the newest ones
    commits: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Release:
    tag: str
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


@dataclass(frozen=True)
class Issue:
    """An open issue (not a pull request) that carries the intake label (BUILD_SPEC 15.4)."""
    repo: str
    number: int
    title: str
    body: str
    url: str
    updated_at: datetime


@dataclass(frozen=True)
class LabelEvent:
    """The latest time the intake label was added to an issue, and who added it."""
    id: int
    actor: str  # GitHub login
    at: datetime


@dataclass(frozen=True)
class IssueText:
    """An issue's title and body as they are now, and who edited them since a given time: GitHub
    logins, "" for an editor GitHub does not name."""
    title: str
    body: str
    editors: frozenset[str] = frozenset()


# git check-ref-format: characters that may never appear in a ref name.
_REF_FORBIDDEN = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]")


def valid_ref_name(name: str) -> bool:
    """Whether `name` (a branch or tag name, without refs/heads/ or refs/tags/) is a valid Git ref
    name under the rules of `git check-ref-format`, plus: no leading '-' (it reads as an option).

    Rejects `.` and `..` components, so a ref can never move an API URL path to another endpoint.
    """
    if not name or len(name) > 255 or name == "@":
        return False
    if _REF_FORBIDDEN.search(name) or ".." in name or "@{" in name:
        return False
    if name.startswith(("-", "/")) or name.endswith(("/", ".")) or "//" in name:
        return False
    return all(part and not part.startswith(".") and not part.endswith(".lock") for part in name.split("/"))


# Taskpod's own revision comments start with this, so they are never fed back as review feedback.
REVISION_MARKER = "<!-- taskpod-revision"
# Taskpod's comments on issues it took in (BUILD_SPEC 15.4); never part of a task's prompt.
INTAKE_MARKER = "<!-- taskpod-intake"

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

    async def revoke_token(self, token: str) -> None:
        """End a token from `sandbox_token` or `read_token` before it expires. One that is no
        longer valid is fine."""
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

    async def pull_request_to_merge(self, repo: str, number: int) -> PullRequestState:
        """`pull_request`, as the App that merges sees it: whether branch rules block the merge can
        depend on who asks."""
        ...

    async def commit(self, repo: str, sha: str) -> Commit:
        """A commit's tree and parents."""
        ...

    async def pull_request_feedback(self, repo: str, number: int, since: datetime | None) -> list[Feedback]:
        """Review summaries, review comments and conversation comments submitted after `since` by
        people with write access, oldest first, without Taskpod's own comments."""
        ...

    async def comment_on_pull_request(self, repo: str, number: int, body: str, marker: str) -> None:
        """Add a conversation comment, unless one containing `marker` exists already."""
        ...

    async def labeled_issues(self, repo: str, label: str) -> list[Issue]:
        """Open issues (no pull requests) with `label`, at most MAX_PAGES pages. Needs Issues: read."""
        ...

    async def issue_text(self, repo: str, number: int, since: datetime) -> IssueText:
        """The issue's title and body, and who edited them at or after `since`, read together."""
        ...

    async def label_event(self, repo: str, number: int, label: str) -> LabelEvent | None:
        """The latest `labeled` event of `label` on the issue, None if there is none."""
        ...

    async def issue_comments(self, repo: str, number: int) -> list[Feedback]:
        """Comments on an issue by people with write access, oldest first, without Taskpod's own."""
        ...

    async def comment_on_issue(self, repo: str, number: int, body: str, marker: str) -> bool:
        """Comment unless a comment with `marker` exists. False when the App may not write issues."""
        ...

    async def default_branch(self, repo: str) -> str:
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

    async def check_status(self, repo: str, sha: str) -> CheckStatus:
        """Pending and failed check runs and commit statuses of a commit (every page of both)."""
        ...

    async def failed_checks(self, repo: str, sha: str) -> list[CheckFailure]:
        """The failed check runs (not the cancelled ones) and commit statuses of a commit, with their
        output, annotations and, for GitHub Actions jobs when the App may read Actions, log tails."""
        ...

    async def push_rules(self, repo: str) -> PushRules:
        """The branch rules and protection that apply to pushes (read-only calls)."""
        ...

    async def ruleset_access(self, repo: str, branches: list[str]) -> list[RulesetAccess]:
        """The active rulesets on `branches` and on every tag, and whether this App bypasses them."""
        ...

    async def installed_on(self, repo: str) -> bool:
        """Whether the App can work on `repo`."""
        ...

    async def merge_app_on(self, repo: str) -> bool:
        """Whether a separate merge App is set up and installed on `repo`."""
        ...

    async def merge_app_warning(self, repo: str) -> str | None:
        """Why merges and releases of `repo` use the main App although a merge App is set up."""
        ...

    async def installed_repos(self) -> list[str]:
        """owner/name of every repository the App is installed on (bounded), without those of
        suspended installations."""
        ...

    async def app_info(self) -> AppInfo:
        """The App's id, slug and page (App JWT, no installation token)."""
        ...

    async def merge_pull_request(self, repo: str, number: int, sha: str) -> str:
        """Merge with a merge commit, only while the head is still `sha`. Returns the merge commit.
        Raises MergeRefused when GitHub will not merge it."""
        ...

    async def compare(self, repo: str, base: str, head: str) -> Comparison:
        """How `head` relates to `base` (branch names, tags or commits)."""
        ...

    async def fast_forward(self, repo: str, branch: str, sha: str) -> None:
        """Move `branch` to `sha`; GitHub refuses unless that is a fast-forward."""
        ...

    async def latest_release(self, repo: str) -> Release | None:
        """The latest published release, if any."""
        ...

    async def tag_exists(self, repo: str, tag: str) -> bool:
        ...

    async def create_release(self, repo: str, tag: str, sha: str) -> str:
        """Create the tag `tag` on `sha` and a release with generated notes. Returns its URL."""
        ...
