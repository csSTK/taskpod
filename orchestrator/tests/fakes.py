"""In-memory stand-ins for the Kubernetes cluster and the Git host."""

from __future__ import annotations

import itertools
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone

from taskpod.git.base import (CheckStatus, Commit, Comparison, Feedback, GitHostUnavailable, PullRequestSpec, PullRequestState,
                              PushRules, Release)
from taskpod.k8s.cluster import SecretInfo
from taskpod.k8s.jobs import ANNOTATION_GIT_TOKEN_MINTED, ANNOTATION_TIME_LIMIT, LABEL_TASK
from taskpod.k8s.watch import JobState, LogLine, PodState


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class FakeJob:
    manifest: dict
    state: JobState
    pod: PodState | None = None
    logs: list[LogLine] = field(default_factory=list)


@dataclass
class FakeSecret:
    manifest: dict
    data: dict[str, str]
    annotations: dict[str, str]
    created: datetime
    owner: str | None = None


class FakeCluster:
    def __init__(self, runtime_classes: list[tuple[str, str]] | None = None):
        self.jobs: dict[str, FakeJob] = {}
        self.secrets: dict[str, FakeSecret] = {}
        self.user_secrets: dict[str, str] = {}
        self._runtime_classes = runtime_classes or []
        self.deleted_jobs: list[str] = []
        self.deadlines_set: list[tuple[str, int]] = []

    # API used by the worker

    async def create_secret(self, manifest: dict) -> None:
        name = manifest["metadata"]["name"]
        self.secrets.setdefault(name, FakeSecret(
            manifest=manifest, data={**manifest.get("data", {}), **manifest["stringData"]},  # data: base64
            annotations=dict(manifest["metadata"].get("annotations", {})), created=utcnow(),
        ))

    async def create_job(self, manifest: dict) -> None:
        name = manifest["metadata"]["name"]
        limit = manifest["metadata"].get("annotations", {}).get(ANNOTATION_TIME_LIMIT)
        self.jobs.setdefault(name, FakeJob(manifest=manifest, state=JobState(
            name=name, uid=str(uuid.uuid4()), started_at=utcnow(),
            deadline_seconds=manifest.get("spec", {}).get("activeDeadlineSeconds"),
            time_limit_seconds=int(limit) if limit else None)))

    async def set_job_deadline(self, name: str, seconds: int) -> None:
        self.deadlines_set.append((name, seconds))
        self.jobs[name].state = replace(self.jobs[name].state, deadline_seconds=seconds)

    async def set_secret_owner(self, secret_name: str, job: JobState) -> None:
        self.secrets[secret_name].owner = job.uid

    async def update_git_token(self, secret_name: str, token: str, minted_at: str) -> None:
        secret = self.secrets[secret_name]
        secret.data["git-token"] = token
        secret.annotations[ANNOTATION_GIT_TOKEN_MINTED] = minted_at

    async def get_job(self, name: str) -> JobState | None:
        job = self.jobs.get(name)
        return job.state if job else None

    async def get_pod(self, job_name: str) -> PodState | None:
        job = self.jobs.get(job_name)
        return job.pod if job else None

    async def pod_logs(self, pod_name: str, since: datetime | None = None) -> list[LogLine]:
        for job in self.jobs.values():
            if job.pod and job.pod.name == pod_name:
                return list(job.logs)
        return []

    async def delete_job(self, name: str) -> None:
        if self.jobs.pop(name, None) is not None:
            self.deleted_jobs.append(name)
        # ownerReference: the per-task Secret goes with its Job
        for sname, secret in list(self.secrets.items()):
            if secret.owner and sname == name:
                del self.secrets[sname]

    async def delete_secret(self, name: str) -> None:
        self.secrets.pop(name, None)

    async def list_task_jobs(self) -> list[tuple[str, str]]:
        return [(n, j.manifest["metadata"]["labels"][LABEL_TASK]) for n, j in self.jobs.items()]

    async def list_task_secrets(self) -> list[SecretInfo]:
        return [
            SecretInfo(name=n, task_id=s.manifest["metadata"]["labels"].get(LABEL_TASK),
                       created=s.created, annotations=s.annotations)
            for n, s in self.secrets.items()
        ]

    async def get_secret_annotations(self, name: str) -> dict[str, str] | None:
        s = self.secrets.get(name)
        return dict(s.annotations) if s else None

    async def read_user_secret(self, name: str) -> str | None:
        return self.user_secrets.get(name)

    async def write_user_secret(self, name: str, stored: str) -> None:
        self.user_secrets[name] = stored

    async def user_secret_names(self) -> set[str]:
        return set(self.user_secrets)

    async def delete_user_secret(self, name: str) -> None:
        self.user_secrets.pop(name, None)

    async def runtime_classes(self) -> list[tuple[str, str]]:
        return list(self._runtime_classes)

    # Test controls: what the kubelet and Job controller would do

    def start_pod(self, job_name: str) -> None:
        self.jobs[job_name].pod = PodState(name=f"{job_name}-pod", phase="Running", started=True)

    def log(self, job_name: str, text: str) -> None:
        job = self.jobs[job_name]
        last = job.logs[-1].at if job.logs else utcnow()
        job.logs.append(LogLine(at=last + timedelta(milliseconds=1), text=text))

    def terminate(self, job_name: str, message: str | None, exit_code: int = 0, *, reason: str | None = None,
                  ran_seconds: float | None = None) -> None:
        job = self.jobs[job_name]
        job.pod = PodState(name=f"{job_name}-pod", phase="Succeeded" if exit_code == 0 else "Failed",
                           started=True, terminated=True, exit_code=exit_code, termination_message=message,
                           terminated_reason=reason or ("Completed" if exit_code == 0 else "Error"),
                           ran_seconds=ran_seconds)

    def fail_job(self, job_name: str, reason: str) -> None:
        job = self.jobs[job_name]
        job.state = replace(job.state, failed_reason=reason)

    def deadline(self, job_name: str) -> None:
        job = self.jobs[job_name]
        job.state = replace(job.state, failed_reason="DeadlineExceeded")
        job.pod = None  # the Job controller deletes the running pod

    def image_error(self, job_name: str) -> None:
        self.jobs[job_name].pod = PodState(name=f"{job_name}-pod", phase="Pending", waiting_reason="ImagePullBackOff")


class FakeGit:
    def __init__(self):
        self._counter = itertools.count(1)
        self.minted: list[str] = []
        self.revoked: list[str] = []
        self.updated_ats: dict[int, datetime] = {}  # number -> the PR's updated_at (default unknown)
        self.prs: dict[str, tuple[PullRequestSpec, str]] = {}
        self.fail_pr = False
        self.down = False  # every call for a token, a pull request or a comment gets a 502
        self.deleted_branches: list[str] = []
        self.existing_branches: set[str] | None = None  # None: every branch exists
        self.merged: set[str] = set()  # PR URLs that count as merged
        self.merge_checks: list[str] = []
        self.pr_states: dict[int, str] = {}  # number -> open, closed or merged (default open)
        self.feedback: list[Feedback] = []  # review feedback on every PR
        self.feedback_since: list[datetime | None] = []
        self.comments: list[tuple[int, str]] = []
        self.fail_comment = False
        self.pushed_branches: set[str] = set()  # what branch_exists reports for work branches
        self.branches: set[str] | None = None  # other branches; None: every one exists
        self.branches_down = False  # the Git host cannot be reached for branch lookups
        self.branch_lookups = 0
        # Merging (BUILD_SPEC 9, "Merge")
        self.drafts: set[str] = set()  # head branches whose pull request was opened as a draft
        self.mergeable: dict[int, str] = {}  # number -> GitHub mergeable_state (default clean)
        self.checks = CheckStatus()
        self.check_reads: list[str] = []
        self.checks_forbidden = False  # the App lacks Checks: read
        self.merges: list[tuple[int, str]] = []  # (number, head sha)
        self.refuse_merge: str | None = None  # a MergeRefused message
        # Releases: branch and tag heads, and what was done
        self.heads: dict[str, str] = {}
        self.comparisons: dict[tuple[str, str], Comparison] = {}
        self.latest: Release | None = None
        self.tags: set[str] = set()
        self.fast_forwards: list[tuple[str, str]] = []
        self.releases: list[tuple[str, str]] = []
        self.fail_release: str | None = None  # a GitHostError message for fast_forward / create_release
        # The claude/** ruleset check: repo -> PushRules (default: a correct ruleset)
        self.push_rule_sets: dict[str, PushRules] = {}
        self.installed: list[str] = []
        self.installed_lookups = 0
        self.installed_down = False
        self.check_failures: list = []  # what failed_checks reports
        self.failed_check_reads: list[str] = []
        self.head_shas: dict[int, str] = {}  # number -> PR head sha (default f"{number:040d}")
        self.commits: dict[str, Commit] = {}
        self.test_merges: dict[int, str] = {}  # number -> GitHub's test merge commit
        self.ruleset_views: dict[str, list] = {}  # repo -> RulesetAccess, as this App sees them
        self.issues: dict = {}
        self.label_events: dict = {}
        self.issue_edits: dict = {}  # (repo, number) -> [(when, login or "")]
        self.issue_texts_down = False
        self.issue_comment_list: dict = {}
        self.issue_comments_made: list[tuple[str, int, str]] = []
        self.issues_write = True
        self.issues_forbidden: set[str] = set()
        self.default_branches: dict[str, str] = {}
        self.issue_lists = 0
        self.label_lookups = 0

    # Issue intake: repo -> issues; (repo, number) -> label event; comments made on issues
    def add_issue(self, repo: str, number: int, *, title="Fix the footer", body="The footer is wrong.",
                  actor: str | None = "alice-gh", event_id: int | None = None, updated_at=None, labelled_at=None):
        from taskpod.git.base import Issue, LabelEvent

        self.issues.setdefault(repo, [])
        self.issues[repo] = [i for i in self.issues[repo] if i.number != number]
        self.issues[repo].append(Issue(repo=repo, number=number, title=title, body=body,
                                       url=f"https://github.com/{repo}/issues/{number}",
                                       updated_at=updated_at or utcnow()))
        self.label_events[(repo, number)] = (
            LabelEvent(id=event_id or 1000 + number, actor=actor, at=labelled_at or utcnow()) if actor else None)

    async def issue_text(self, repo: str, number: int, since):
        from taskpod.git.base import IssueText

        if self.issue_texts_down:
            raise GitHostUnavailable("POST /graphql (HTTP 502)")
        [issue] = [i for i in self.issues[repo] if i.number == number]
        edits = self.issue_edits.get((repo, number), [])
        return IssueText(title=issue.title, body=issue.body, editors=frozenset(who for at, who in edits if at >= since))

    async def labeled_issues(self, repo: str, label: str):
        from taskpod.git.base import GitHostError

        if repo in self.issues_forbidden:
            raise GitHostError(f"could not mint installation token for {repo} (HTTP 422)")
        self.issue_lists += 1
        return list(self.issues.get(repo, []))

    async def label_event(self, repo: str, number: int, label: str):
        self.label_lookups += 1
        return self.label_events.get((repo, number))

    async def issue_comments(self, repo: str, number: int):
        return list(self.issue_comment_list.get((repo, number), []))

    async def comment_on_issue(self, repo: str, number: int, body: str, marker: str) -> bool:
        if not self.issues_write:
            return False
        if not any(marker in b for (r, n, b) in self.issue_comments_made if (r, n) == (repo, number)):
            self.issue_comments_made.append((repo, number, body))
        return True

    async def default_branch(self, repo: str) -> str:
        return self.default_branches.get(repo, "main")

    async def read_token(self, repo: str) -> str:
        token = f"ghs_read{next(self._counter):032d}"
        self.minted.append(token)
        return token

    def _check_up(self) -> None:
        if self.down:
            raise GitHostUnavailable("GET /repos/acme/shop/installation (HTTP 502)")

    async def sandbox_token(self, repo: str) -> str:
        self._check_up()
        token = f"ghs_{next(self._counter):036d}"
        self.minted.append(token)
        return token

    async def revoke_token(self, token: str) -> None:
        self.revoked.append(token)

    async def open_pull_request(self, pr: PullRequestSpec) -> str:
        from taskpod.git.base import GitHostError

        self._check_up()
        if self.fail_pr:
            raise GitHostError("could not open pull request (HTTP 422)")
        if pr.draft:
            self.drafts.add(pr.head)
        if pr.head not in self.prs:
            self.prs[pr.head] = (pr, f"https://github.com/{pr.repo}/pull/{len(self.prs) + 1}")
        return self.prs[pr.head][1]

    async def pull_request_merged(self, repo: str, pr_url: str) -> bool:
        self.merge_checks.append(pr_url)
        return pr_url in self.merged

    async def delete_branch(self, repo: str, branch: str) -> bool:
        if self.existing_branches is not None and branch not in self.existing_branches:
            return False
        self.deleted_branches.append(branch)
        return True

    def _pr(self, number: int) -> PullRequestSpec:
        return next(spec for spec, url in self.prs.values() if url.endswith(f"/pull/{number}"))

    async def pull_request(self, repo: str, number: int) -> PullRequestState:
        spec = self._pr(number)
        return PullRequestState(number=number, state=self.pr_states.get(number, "open"), head=spec.head,
                                url=f"https://github.com/{repo}/pull/{number}",
                                head_sha=self.head_shas.get(number, f"{number:040d}"),
                                mergeable_state=self.mergeable.get(number, "clean"), base=spec.base,
                                merge_commit_sha=self.test_merges.get(number, ""),
                                updated_at=self.updated_ats.get(number))

    async def pull_request_to_merge(self, repo: str, number: int) -> PullRequestState:
        return await self.pull_request(repo, number)

    async def commit(self, repo: str, sha: str) -> Commit:
        from taskpod.git.base import GitHostError

        if sha not in self.commits:
            raise GitHostError(f"could not read commit {sha[:12]} (HTTP 404)")
        return self.commits[sha]

    async def merge_app_on(self, repo: str) -> bool:
        return False

    async def merge_app_warning(self, repo: str) -> str | None:
        return None

    async def installed_on(self, repo: str) -> bool:
        return repo in self.installed

    async def ruleset_access(self, repo: str, branches: list[str]):
        return list(self.ruleset_views.get(repo, []))

    async def failed_checks(self, repo: str, sha: str):
        self.failed_check_reads.append(sha)
        return list(self.check_failures)

    async def check_status(self, repo: str, sha: str) -> CheckStatus:
        from taskpod.git.base import GitHostError

        self.check_reads.append(sha)
        if self.checks_forbidden:
            raise GitHostError("could not mint installation token for acme/shop (HTTP 422)")
        return self.checks

    async def merge_pull_request(self, repo: str, number: int, sha: str) -> str:
        from taskpod.git.base import MergeRefused

        if self.refuse_merge:
            raise MergeRefused(self.refuse_merge)
        self.merges.append((number, sha))
        self.pr_states[number] = "merged"
        return "f" * 40

    async def compare(self, repo: str, base: str, head: str) -> Comparison:
        cmp = self.comparisons.get((base, head))
        if cmp is None:
            return Comparison(status="identical", ahead_by=0, behind_by=0, head_sha=self.heads.get(head, "0" * 40))
        return cmp

    async def fast_forward(self, repo: str, branch: str, sha: str) -> None:
        from taskpod.git.base import GitHostError

        if self.fail_release:
            raise GitHostError(self.fail_release)
        self.fast_forwards.append((branch, sha))

    async def latest_release(self, repo: str) -> Release | None:
        return self.latest

    async def tag_exists(self, repo: str, tag: str) -> bool:
        return tag in self.tags

    async def create_release(self, repo: str, tag: str, sha: str) -> str:
        from taskpod.git.base import GitHostError

        if self.fail_release:
            raise GitHostError(self.fail_release)
        self.releases.append((tag, sha))
        self.tags.add(tag)
        return f"https://github.com/{repo}/releases/tag/{tag}"

    async def pull_request_feedback(self, repo: str, number: int, since: datetime | None) -> list[Feedback]:
        self.feedback_since.append(since)
        return [f for f in self.feedback if since is None or f.at > since]

    async def comment_on_pull_request(self, repo: str, number: int, body: str, marker: str) -> None:
        from taskpod.git.base import GitHostError

        self._check_up()
        if self.fail_comment:
            raise GitHostError("could not comment on pull request #1 (HTTP 403)")
        if not any(marker in b for n, b in self.comments if n == number):
            self.comments.append((number, body))

    async def branch_exists(self, repo: str, branch: str) -> bool:
        from taskpod.git.base import GitHostError

        if self.branches_down:
            raise GitHostError("GET /repos/x/installation: ConnectError")
        self.branch_lookups += 1
        if branch in self.pushed_branches or branch.startswith("claude/"):
            return branch in self.pushed_branches
        return self.branches is None or branch in self.branches

    async def list_branches(self, repo: str) -> list[str]:
        from taskpod.git.base import GitHostError

        if self.branches_down:
            raise GitHostError("GET /repos/x/installation: ConnectError")
        self.branch_lookups += 1
        return sorted(self.branches if self.branches is not None else {"main"})

    async def push_rules(self, repo: str) -> PushRules:
        return self.push_rule_sets.get(repo) or PushRules(
            repo=repo, default_branch="main", default_branch_rules=frozenset({"pull_request"}),
            other_branch_rules=frozenset({"creation", "update", "deletion"}),
            tag_rules=frozenset({"creation", "update", "deletion"}))

    async def installed_repos(self) -> list[str]:
        from taskpod.git.base import GitHostError

        self.installed_lookups += 1
        if self.installed_down:
            raise GitHostError("GET /app/installations: ConnectError")
        return list(self.installed)

    async def app_info(self):
        from taskpod.git.base import AppInfo

        return AppInfo(id="4242", slug="taskpod-test", html_url="https://github.com/apps/taskpod-test")
