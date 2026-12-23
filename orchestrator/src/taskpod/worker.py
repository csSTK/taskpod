"""Reconcile loop (BUILD_SPEC section 9).

Idempotent and restart-safe: every tick re-reads Postgres and Kubernetes and moves each task
one step forward. Nothing needed for correctness is held in memory.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from kubernetes.client.rest import ApiException
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from taskpod import (accounts, attachments, early_death, intake, jira, merging, metrics, notifications, partial,
                     preflight, prwatch, revise, scope, usage, vault)
from taskpod.config import Settings
from taskpod.db import repo
from taskpod.db.models import (FailureReason, MergeState, ScopeMessage, ScopeSession, ScopeStatus, Task, TaskEvent,
                                TaskStatus, User)
from taskpod.git.base import GitHost, GitHostError, GitHostUnavailable, MergeRefused, PullRequestSpec, pr_number
from taskpod.k8s import jobs
from taskpod.k8s.runtime import Isolation, RuntimeClassMissing, select_isolation
from taskpod.logs import audit
from taskpod.redact import Redactor, clean_text

log = logging.getLogger("taskpod.worker")

# Runner result codes that map one-to-one to a failure_reason (BUILD_SPEC 10.3).
RESULT_FAILURES = {
    "no_changes": FailureReason.NO_CHANGES,
    "clone_failed": FailureReason.CLONE_FAILED,
    "token_rejected": FailureReason.TOKEN_REJECTED,
    "plan_limit": FailureReason.PLAN_LIMIT,
    "max_turns": FailureReason.MAX_TURNS,
    "timeout": FailureReason.TIMEOUT,
    "disk_limit": FailureReason.DISK_LIMIT,
    "push_failed": FailureReason.PUSH_FAILED,
    "pipeline_not_installed": FailureReason.PIPELINE_NOT_INSTALLED,
    "merge_conflicts": FailureReason.MERGE_CONFLICTS,
    "stopped": FailureReason.STOPPED,
}
IMAGE_ERRORS = ("ErrImagePull", "ImagePullBackOff", "InvalidImageName", "ErrImageNeverPull")
QUESTIONS_MARKER = "TASKPOD_QUESTIONS "
ISOLATION_TTL_SECONDS = 600
RULESETS_SECONDS = 300  # how long git.requireRulesets trusts a complete set of rulesets
MERGE_POLL_SECONDS = 60  # how often "start after ... is merged" asks the Git host (no webhooks)
MERGE_ADVANCE_SECONDS = 30  # how often a requested merge reads its pull request and checks
# Resume this long after the reset time the runner reported, against clock skew.
PLAN_LIMIT_MARGIN = timedelta(seconds=60)
# A reported reset further away than this is not trusted (the weekly limit resets within 7 days; the
# hour is for clock skew).
PLAN_LIMIT_MAX_WAIT = timedelta(days=7, hours=1)
GIT_RETRY_SECONDS = 1800  # how long a task step waits for a Git host that is down
GIT_RETRY_MAX_PAUSE = 300
STALL_SECONDS = 1800  # the loop counts as stuck after this long without finishing any step (healthz)
PENDING_NOTE_SECONDS = 120  # a pod that has not started by then gets a line in the task's log
PENDING_EVENT = "the sandbox pod has not started yet"  # task_events line prefix
LOG_RETRY_SECONDS = 300  # how long the result of an ended pod waits for its unreadable log
MAX_LOG_LINE = 100_000
MAX_QUESTIONS_LINE = 500_000
BRANCH_LOOKUPS = 50  # stale work branches looked at per housekeeping run
BRANCH_KEPT_RECHECK_SECONDS = 86400  # a kept branch may have been merged by hand meanwhile
BRANCH_ERROR_RECHECK_SECONDS = 3600
SWITCH_EVENT = "plan limit of Claude account"  # a run moved on to the user's next account

STAGE_RUNNER = "runner"
STAGE_ORCHESTRATOR = "orchestrator"
# Events that log retention keeps: the prompts of later attempts are rebuilt from them
# (repo.question_rounds, revise.compose).
KEPT_STAGES = ("questions", "answers", revise.STAGE)


@dataclass(frozen=True)
class RunnerResult:
    result: str
    commit: str | None = None
    summary: str | None = None
    resets_at: datetime | None = None  # plan_limit: when the limit resets, if Claude Code said
    implemented: bool = False  # stopped: all of the work is committed, only the final checks are open
    partial_branch: str | None = None  # a failed run pushed its partial work there (BUILD_SPEC 10.3)
    needs: str | None = None  # stopped: what the agent needs from the submitter, in a sentence
    usage: usage.Usage | None = None  # turns, tokens and API-equivalent cost of the attempt


_COMMIT = re.compile(r"[0-9A-Za-z]{1,64}")

# The first line of a stopped run's summary (runner: needs_first).
_NEEDS = re.compile(r"\ATASKPOD_NEEDS\s+(\w+)\s*:\s*(\S.*)(?:\n+|\Z)")
NEEDS_LABELS = {"decision": "Needs your decision", "environment": "The sandbox cannot do this",
                "fix": "Still open"}


def split_needs(summary: str | None) -> tuple[str | None, str | None]:
    """(what a stopped run needs, the summary with that line in plain words)."""
    m = _NEEDS.match(summary or "")
    if m is None:
        return None, summary
    needs = f"{NEEDS_LABELS.get(m.group(1).lower(), 'Needs you')}: {m.group(2).strip()}"
    return needs, f"{needs}\n\n{summary[m.end():]}".strip()


def parse_termination_message(message: str | None) -> RunnerResult | None:
    if not message:
        return None
    try:
        data = json.loads(message)
    except (ValueError, RecursionError):  # also a number with too many digits, or too deep nesting
        return None
    if not isinstance(data, dict) or not isinstance(data.get("result"), str):
        return None
    resets_at = data.get("resets_at")
    try:
        resets_at = datetime.fromtimestamp(resets_at, timezone.utc) if isinstance(resets_at, (int, float)) else None
    except (OverflowError, OSError, ValueError):
        resets_at = None
    partial_branch = data.get("partial_branch")
    result, commit = clean_text(data["result"])[:100], data.get("commit")
    needs, summary = None, data.get("summary")
    summary = clean_text(summary) if isinstance(summary, str) else None
    if result == "stopped":
        needs, summary = split_needs(summary)
    return RunnerResult(result=result, summary=summary, needs=needs,
                        commit=commit if isinstance(commit, str) and _COMMIT.fullmatch(commit) else None,
                        resets_at=resets_at, implemented=data.get("implemented") is True,
                        partial_branch=partial_branch if isinstance(partial_branch, str) else None,
                        usage=usage.parse_usage(data.get("usage")))


def plan_limit_resume_at(resets_at: datetime | None, at: datetime, retry_seconds: int) -> datetime:
    """When to queue a task again after the plan limit: the reported reset, else a fixed delay."""
    if resets_at is not None and resets_at <= at + PLAN_LIMIT_MAX_WAIT:
        return max(resets_at, at) + PLAN_LIMIT_MARGIN
    return at + timedelta(seconds=retry_seconds)


def format_utc(at: datetime) -> str:
    return at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def pr_title(task: Task) -> str:
    return f"{task.ticket_key}: {task.title}" if task.ticket_key else task.title


def pr_body(task: Task, user: User) -> str:
    who = user.display_name or user.subject
    summary = (task.summary or "").strip() or "_No summary was returned by the session._"
    closes = intake.closes_line(task)
    warning = (
        "> **The final checks did not pass.** All of the work is committed, but the agent stopped at its "
        "last checks: a test failed or could not run in the sandbox, or a review finding is still open. "
        "It says why below. Check this pull request's own checks and the open points before you merge it.\n\n"
    ) if task.gate_failed else ""
    return (
        f"{warning}{summary}\n\n" + (f"{closes}\n\n" if closes else "") + "---\n\n"
        f"Submitted by {who} · Taskpod task `{task.id}` · pipeline `{task.pipeline}`\n\n"
        "This change was produced by an automated Claude Code session and needs human review."
    )


def now() -> datetime:
    return datetime.now(timezone.utc)


def _restarts(job_name: str | None, base: str) -> int:
    """How often the sandbox of this attempt was restarted: the `-r<n>` suffix of its job name."""
    suffix = (job_name or "").removeprefix(base + "-r")
    return int(suffix) if job_name and job_name != suffix and suffix.isdigit() else 0


@dataclass
class Retry:
    """A step that waits for the Git host, or for Kubernetes, to work again."""
    since: float
    tries: int = 0
    next_at: float = 0.0


def _kube_message(exc: ApiException) -> str:
    """What the Kubernetes API says about a failed call."""
    try:
        message = json.loads(exc.body)["message"]
    except (TypeError, ValueError, KeyError):
        message = exc.reason
    return f"HTTP {exc.status}: {str(message)[:1000]}"


def _kube_refused(exc: ApiException) -> bool:
    """Whether Kubernetes refused an object for good (invalid, or a policy forbids it), so that the
    same request cannot work later. A used-up quota gets free again."""
    return exc.status in (400, 403, 413, 422) and "exceeded quota" not in _kube_message(exc)
NO_NEW_COMMITS = "runner finished without new commits"  # how that task event begins


class Worker:
    def __init__(self, settings: Settings, sessions: async_sessionmaker[AsyncSession], cluster, git: GitHost):
        self.settings = settings
        self.sessions = sessions
        self.cluster = cluster
        self.git = git
        self.master_key = vault.load_master_key(settings.master_key)
        self._isolation_cache: tuple[float, list[tuple[str, str]]] | None = None
        self._last_merge_poll = 0.0
        self._last_merge_advance = 0.0
        # By task and attempt (or chat and turn); in memory: a restart tries at once.
        self._git_retries: dict[tuple[uuid.UUID, int], Retry] = {}
        self._kube_retries: dict[tuple[uuid.UUID, int], Retry] = {}
        # When to look at a stale work branch again, by task, attempt and whether it is dismissed.
        self._branch_rechecks: dict[tuple[uuid.UUID, int, bool], float] = {}
        self._proxy_waits: set[tuple[uuid.UUID, int]] = set()  # tasks told that the egress proxy does not resolve
        self._progress_at = time.monotonic()
        self._rulesets_ok: dict[str, float] = {}  # repository -> until when its rulesets count as complete
        self.stopping = asyncio.Event()  # set on shutdown: the step under way is the last one
        # Git tokens handed to sandboxes, by Job name, to revoke once the sandbox is gone. In memory:
        # after a restart they just expire (within an hour).
        self._sandbox_tokens: dict[str, list[str]] = {}
        self.notify_transport = None  # httpx transport for webhooks; tests replace it

    # Loop

    async def run_forever(self) -> None:
        log.info("reconcile loop started", extra={"interval": self.settings.reconcile_interval_seconds})
        # Its own loop (issue intake, watching PRs): a slow Git host or Jira must not delay task steps.
        self._intake_task = asyncio.create_task(self.run_intake_forever())
        self._housekeeping_task = asyncio.create_task(self.run_housekeeping_forever())
        # Nor must a user's webhook endpoint.
        self._webhook_task = asyncio.create_task(self.run_webhooks_forever())
        try:
            while not self.stopping.is_set():
                try:
                    await self.tick()
                except Exception:
                    log.exception("reconcile tick failed")
                self._progress()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.stopping.wait(), self.settings.reconcile_interval_seconds)
        finally:
            self._intake_task.cancel()
            self._housekeeping_task.cancel()
            self._webhook_task.cancel()

    def _progress(self) -> None:
        """Called after every step of a tick, so a long tick that still gets on never looks stuck."""
        self._progress_at = time.monotonic()

    @property
    def stalled(self) -> bool:
        """Whether the loop hangs in one step. Every outside call has a timeout, so a single step
        takes minutes at worst; /healthz fails then and the kubelet restarts the pod."""
        return time.monotonic() - self._progress_at > STALL_SECONDS

    async def run_intake_forever(self) -> None:
        sources = [prwatch.PRWatch(self.settings, self.sessions, self.git)]
        if self.settings.intake_label:
            sources.append(intake.Intake(self.settings, self.sessions, self.git))
        if self.settings.jira_enabled:
            sources.append(jira.JiraIntake(self.settings, self.sessions, self.git))
        log.info("issue intake started", extra={"label": self.settings.intake_label, "jira": self.settings.jira_enabled,
                                                "interval": self.settings.intake_poll_seconds})
        while True:
            for source in sources:
                try:
                    await source.poll()
                except Exception:
                    log.exception("issue intake failed", extra={"source": type(source).__name__})
            await asyncio.sleep(self.settings.intake_poll_seconds)

    async def run_housekeeping_forever(self) -> None:
        """Its own loop too: it asks the Git host about every stale work branch."""
        while True:
            await self.housekeeping()
            await asyncio.sleep(self.settings.housekeeping_interval_seconds)

    async def run_webhooks_forever(self) -> None:
        while True:
            try:
                await self.deliver_webhooks()
            except Exception:
                log.exception("webhook delivery failed")
            await asyncio.sleep(self.settings.reconcile_interval_seconds)

    async def tick(self) -> None:
        await self.release_dependents()
        await self.advance_merges()
        await self.resume_after_plan_limit()
        await self.promote_queued()
        async with self.sessions() as s:
            with_pod = await repo.tasks_in(s, TaskStatus.WITH_POD)
            pushing = await repo.tasks_in(s, (TaskStatus.PUSHING,))
        for task in with_pod:
            await self._guard(task.id, self.reconcile_pod_task)
        for task in pushing:
            await self._guard(task.id, self.open_pull_request)
        await self.reconcile_scopes()
        if self.stopping.is_set():
            return
        await self.sweep()
        await self.notify()

    # A Git host that is down for a moment must not fail a task (BUILD_SPEC 9, "Git host outage").

    def _waits_for_git(self, task: Task) -> bool:
        retry = self._git_retries.get((task.id, task.attempt))
        return retry is not None and time.monotonic() < retry.next_at

    async def _retry_git(self, s: AsyncSession, task: Task, exc: GitHostError) -> bool:
        """Whether the task's current step is tried again later, instead of failing the task."""
        if not isinstance(exc, GitHostUnavailable):
            self._git_retries.pop((task.id, task.attempt), None)
            return False
        at = time.monotonic()
        retry = self._git_retries.setdefault((task.id, task.attempt), Retry(since=at))
        if at - retry.since >= GIT_RETRY_SECONDS:
            del self._git_retries[(task.id, task.attempt)]
            return False
        if retry.tries == 0:
            await repo.add_event(s, task.id, STAGE_ORCHESTRATOR,
                                 f"the Git host does not work right now, trying again for up to "
                                 f"{GIT_RETRY_SECONDS // 60} minutes: {exc}", Redactor())
        log.warning("Git host unavailable, trying again", extra={"task_id": str(task.id), "error": str(exc)})
        retry.next_at = at + min(GIT_RETRY_MAX_PAUSE, 10 * 2 ** retry.tries)
        retry.tries += 1
        return True

    # Kubernetes may refuse a sandbox's Secret or Job for good, or only for now (BUILD_SPEC 9).

    def _waits_for_kube(self, key: tuple[uuid.UUID, int]) -> bool:
        retry = self._kube_retries.get(key)
        return retry is not None and time.monotonic() < retry.next_at

    def _retry_kube(self, key: tuple[uuid.UUID, int], exc: ApiException) -> Retry:
        """Plans the next try to create the sandbox."""
        at = time.monotonic()
        retry = self._kube_retries.setdefault(key, Retry(since=at))
        retry.next_at = at + min(GIT_RETRY_MAX_PAUSE, 10 * 2 ** min(retry.tries, 10))
        retry.tries += 1
        log.warning("creating a sandbox failed, trying again", extra={"id": str(key[0]), "error": _kube_message(exc)})
        return retry

    async def _create_sandbox(self, secret: dict, manifest: dict) -> None:
        await self.cluster.create_secret(secret)
        try:
            await self.cluster.create_job(manifest)
        except ApiException as exc:
            if 400 <= (exc.status or 0) < 500:  # not created: the next try brings its own tokens
                await self.cluster.delete_secret(secret["metadata"]["name"])
            raise

    async def _guard(self, task_id: uuid.UUID, step) -> None:
        """One task's error must not stop the others."""
        if self.stopping.is_set():
            return
        try:
            await step(task_id)
        except Exception:
            log.exception("reconcile step failed", extra={"task_id": str(task_id), "step": step.__name__})
        self._progress()

    # Step 0: waiting -> queued, for tasks that start after another task (BUILD_SPEC 9). Only
    # tasks with a pending dependency: other `waiting` tasks are left alone.

    async def release_dependents(self, *, poll_merges: bool | None = None) -> None:
        await self.cancel_orphaned_dependents()
        if poll_merges is None:
            poll_merges = time.monotonic() - self._last_merge_poll >= MERGE_POLL_SECONDS
        dep = aliased(Task)
        async with self.sessions() as s:
            rows = (await s.execute(
                select(Task.id, Task.depends_pending, dep.repo, dep.pr_url)
                .join(dep, dep.id == Task.depends_on)
                .where(Task.status == TaskStatus.WAITING, Task.depends_pending.is_not(None),
                       # A revision, CI fix or merge fix that failed or was cancelled leaves the pull
                       # request open: it can still be merged.
                       or_(dep.status == TaskStatus.DONE,
                           and_(dep.status.in_((TaskStatus.FAILED, TaskStatus.CANCELLED)),
                                dep.pr_url.is_not(None)))))).all()
        if poll_merges and any(pending == "merged" for _, pending, _, _ in rows):
            self._last_merge_poll = time.monotonic()
        merged: dict[str, bool] = {}
        ready = []
        for task_id, pending, repo_name, pr_url in rows:
            if pending == "merged":
                if not poll_merges or not pr_url:
                    continue
                if pr_url not in merged:
                    try:
                        merged[pr_url] = await self.git.pull_request_merged(repo_name, pr_url)
                    except GitHostError as exc:
                        log.warning("checking a pull request failed", extra={"pr_url": pr_url, "error": str(exc)})
                        merged[pr_url] = False
                    self._progress()
                if not merged[pr_url]:
                    continue
            ready.append(task_id)
        for task_id in ready:
            async with self.sessions() as s, s.begin():
                task = (await s.execute(select(Task).where(Task.id == task_id)
                                        .with_for_update(skip_locked=True))).scalar_one_or_none()
                if task is None or task.status != TaskStatus.WAITING or not task.depends_pending:
                    continue  # changed meanwhile (started by hand, cancelled, dependency removed)
                what = "merged its pull request" if task.depends_pending == "merged" else "opened its pull request"
                task.depends_pending = None
                if task.resume_at is not None:
                    # Paused by the plan limit when it was set to wait: its next attempt starts at the
                    # reset (resume_after_plan_limit), in this tick if that has passed.
                    line = f"task {task.depends_on.hex[:8]} {what}; resumes once the plan limit resets"
                else:
                    task.status = TaskStatus.QUEUED
                    await usage.mark_queued(s, task, now())
                    line = f"queued: task {task.depends_on.hex[:8]} {what}"
                await repo.add_event(s, task.id, STAGE_ORCHESTRATOR, line, Redactor())
                audit(log, "task_released", task_id=str(task.id), depends_on=str(task.depends_on))

    async def cancel_orphaned_dependents(self) -> None:
        """Cancels `waiting` tasks whose dependency failed or was cancelled: they would never start.
        A dependency that only stopped (FailureReason.SOFT) is usually continued, so its dependents
        keep waiting until it is done, or is dismissed or cancelled. One that has a pull request only
        failed at a later attempt: its dependents wait for the pull request, unless that was closed.
        The same rule as service.dependency_lost.
        Like any cancelled task without a PR they can run again, e.g. after the dependency did."""
        dep = aliased(Task)
        async with self.sessions() as s, s.begin():
            rows = (await s.execute(
                select(Task, dep.status).join(dep, dep.id == Task.depends_on)
                .where(Task.status == TaskStatus.WAITING, Task.depends_pending.is_not(None),
                       dep.status.in_((TaskStatus.FAILED, TaskStatus.CANCELLED)),
                       or_(dep.pr_state == "closed",
                           and_(dep.pr_url.is_(None),
                                or_(dep.status == TaskStatus.CANCELLED, dep.failure_reason.is_(None),
                                    dep.failure_reason.not_in(FailureReason.SOFT), dep.dismissed_at.is_not(None)))))
                .with_for_update(of=Task, skip_locked=True))).all()
            for task, dep_status in rows:
                detail = (f"Task {task.depends_on.hex[:8]}, which this task was set to start after, "
                          f"{dep_status}. Run that task again, then run this one again.")
                task.status = TaskStatus.CANCELLED  # depends_pending stays: service.rerun_task waits again
                task.failure_detail = detail
                task.finished_at = now()
                await usage.end_attempt(s, task, "cancelled", task.finished_at)
                await repo.add_event(s, task.id, STAGE_ORCHESTRATOR,
                                     f"cancelled: task {task.depends_on.hex[:8]} it starts after {dep_status}",
                                     Redactor())
                audit(log, "task_cancelled", task_id=str(task.id), reason="dependency_" + dep_status,
                      depends_on=str(task.depends_on))

    # Merging a task's pull request (BUILD_SPEC 9, "Merge"; taskpod.merging)

    async def advance_merges(self, *, poll: bool | None = None) -> None:
        """Moves each requested merge one step: after a fix attempt, then (every
        MERGE_ADVANCE_SECONDS) reads the PR and its checks and merges, fixes, waits or gives up."""
        async with self.sessions() as s, s.begin():
            rows = await s.execute(select(Task).where(Task.merge_state == MergeState.FIXING)
                                   .with_for_update(skip_locked=True))
            for task in rows.scalars():
                await self._after_fix(s, task)
        if poll is None:
            poll = time.monotonic() - self._last_merge_advance >= MERGE_ADVANCE_SECONDS
        if not poll:
            return
        self._last_merge_advance = time.monotonic()
        async with self.sessions() as s:
            ids = list((await s.execute(select(Task.id).where(
                Task.merge_state.in_(MergeState.POLLED), Task.status.in_(TaskStatus.TERMINAL)))).scalars())
        for task_id in ids:
            await self._guard(task_id, self._advance_merge)

    async def _after_fix(self, s: AsyncSession, task: Task) -> None:
        if task.status == TaskStatus.DONE:
            task.merge_state = MergeState.FIXED  # merge_head_sha stays the approved head: _check_fix
            await self._merge_event(s, task, f"{task.base_branch} merged into {task.work_branch}; "
                                             "waiting for the checks of the new head")
        elif task.status in (TaskStatus.FAILED, TaskStatus.CANCELLED):
            why = task.failure_detail or task.failure_reason or task.status
            await self._merge_failed(s, task, f"Merging {task.base_branch} into the pull request did not "
                                              f"finish ({task.failure_reason or task.status}): {why}")

    async def _merge_event(self, s: AsyncSession, task: Task, line: str) -> None:
        await repo.add_event(s, task.id, merging.STAGE, line, Redactor())

    async def _merge_failed(self, s: AsyncSession, task: Task, detail: str) -> None:
        task.merge_state = MergeState.FAILED
        task.merge_detail = Redactor()(detail)[:2000]
        await self._merge_event(s, task, f"merge stopped: {detail}")
        audit(log, "merge_failed", task_id=str(task.id), detail=detail[:300])

    async def _check_fix(self, s: AsyncSession, task: Task, pr) -> bool:
        """After a fix attempt: whether the pull request's new head may be merged. The attempt ran
        code from the repository, so the head and what it holds are read from GitHub."""
        try:
            head = await self.git.commit(task.repo, pr.head_sha)
        except GitHostError as exc:
            task.merge_detail = Redactor()(f"Could not read the new head: {exc}")[:2000]
            return False
        why = merging.unapproved(task, head)
        if why is None:
            await self._merge_event(s, task, f"the new head {pr.head_sha[:12]} only merges {task.base_branch} "
                                             f"({task.merge_test_base[:12]}) into the approved commit")
            task.merge_head_sha = pr.head_sha
        else:
            await self._merge_failed(s, task, f"Look at the pull request's new head {pr.head_sha[:12]}, then merge it "
                                              f"again at that commit: {why}.")
            task.merge_review_sha = pr.head_sha
        task.merge_test_base = task.merge_test_tree = None  # for this one head only
        return why is None

    async def _note_test_merge(self, task: Task, pr=None) -> None:
        """Best effort: without GitHub's test merge, the fix needs an admin's look."""
        try:
            pr = pr or await self.git.pull_request(task.repo, pr_number(task.pr_url))
            if pr.merge_commit_sha:
                merging.note_test_merge(task, pr, await self.git.commit(task.repo, pr.merge_commit_sha))
        except GitHostError as exc:
            log.warning("reading a test merge failed", extra={"task_id": str(task.id), "error": str(exc)})

    async def _advance_merge(self, task_id: uuid.UUID) -> None:
        async with self.sessions() as s, s.begin():
            task = (await s.execute(select(Task).where(Task.id == task_id)
                                    .with_for_update(skip_locked=True))).scalar_one_or_none()
            if task is None or task.merge_state not in MergeState.POLLED or task.status not in TaskStatus.TERMINAL:
                return
            at = now()
            if merging.settling(task, at):
                return
            if merging.gave_up(task, at, self.settings.merge_wait_seconds):
                hours = self.settings.merge_wait_seconds / 3600
                await self._merge_failed(s, task, f"Gave up after {hours:g} hours. "
                                                  f"Last state: {task.merge_detail or 'unknown'}")
                return
            if not self.settings.repo_allowed(task.repo):
                await self._merge_failed(s, task, f"{task.repo} is no longer an allowed repository.")
                return
            number = pr_number(task.pr_url)
            if number is None:
                await self._merge_failed(s, task, f"{task.pr_url} is not a pull request URL")
                return
            try:
                pr = await self.git.pull_request_to_merge(task.repo, number)
            except GitHostError as exc:
                # Usually passing: keep the message, try again later.
                task.merge_detail = Redactor()(f"Could not read the pull request: {exc}")[:2000]
                log.warning("reading a pull request to merge failed", extra={"task_id": str(task.id), "error": str(exc)})
                return
            if task.merge_state == MergeState.FIXED and pr.state == "open" and pr.head == task.work_branch \
                    and pr.head_sha and pr.head_sha != task.merge_head_sha and not await self._check_fix(s, task, pr):
                return
            checks, checks_error = None, None
            if pr.state == "open" and pr.mergeable_state not in merging.NEEDS_FIX and pr.head_sha:
                try:
                    checks = await self.git.check_status(task.repo, pr.head_sha)
                except GitHostError as exc:  # e.g. the App lacks Checks: read; GitHub's state decides
                    checks_error = str(exc)
            decision = merging.decide(task, pr, checks, checks_error)
            if decision.action == "wait":
                task.merge_detail = decision.detail
            elif decision.action == "merged":
                await self._merged(s, task, decision.detail)
            elif decision.action == "fail":
                await self._merge_failed(s, task, decision.detail)
            elif decision.action == "fix":
                owner = await s.get(User, task.user_id)
                if owner.disabled_at is not None:  # the fix would run on their Claude account
                    await self._merge_failed(s, task, f"{decision.detail}. Taskpod cannot fix that: the "
                                                      "submitter's account is disabled")
                    return
                task.merge_state = MergeState.FIXING
                task.merge_detail = decision.detail
                task.merge_test_base = task.merge_test_tree = None
                await self._note_test_merge(task, pr)
                await self._merge_event(s, task, decision.detail)
                await repo.queue_merge_fix(s, task, decision.detail)
            elif decision.action == "merge":
                if merging.too_soon(task, at):  # unregistered checks would count as passed
                    task.merge_detail = "Waiting for GitHub to register the checks of the pull request."
                    return
                try:
                    # Only the pinned head: GitHub refuses the merge if the head moved meanwhile.
                    merge_sha = await self.git.merge_pull_request(task.repo, number, task.merge_head_sha)
                except MergeRefused as exc:
                    task.merge_detail = Redactor()(str(exc))[:2000]  # e.g. the head moved: read it again
                    return
                except GitHostError as exc:
                    await self._merge_failed(s, task, str(exc))
                    return
                await self._merged(s, task, f"Merged pull request #{number} ({merge_sha[:12] or 'merge commit'}).")
                if warning := await self.git.merge_app_warning(task.repo):
                    await self._merge_event(s, task, f"warning: {warning}")
                await self._delete_merged_branch(s, task)

    async def _merged(self, s: AsyncSession, task: Task, detail: str) -> None:
        task.merge_state = MergeState.MERGED
        task.merge_detail = detail
        task.merged_at = now()
        await self._merge_event(s, task, detail)
        audit(log, "pull_request_merged", task_id=str(task.id), pr_url=task.pr_url)

    async def _delete_merged_branch(self, s: AsyncSession, task: Task) -> None:
        try:
            deleted = await self.git.delete_branch(task.repo, task.work_branch)
        except GitHostError as exc:
            log.warning("deleting a merged branch failed", extra={"task_id": str(task.id), "error": str(exc)})
            return
        task.branch_deleted_at = now()
        if deleted:
            await repo.add_event(s, task.id, STAGE_ORCHESTRATOR, f"deleted work branch {task.work_branch}", Redactor())

    # Step 1: queued -> starting

    async def resume_after_plan_limit(self) -> None:
        """waiting -> queued for tasks paused by the plan limit whose `resume_at` has passed."""
        async with self.sessions() as s, s.begin():
            for task in await repo.lock_due_resumes(s, now()):
                await repo.resume_task(s, task, "plan limit reset")
                audit(log, "task_resumed", task_id=str(task.id), user_id=str(task.user_id), attempt=task.attempt)

    async def promote_queued(self) -> None:
        async with self.sessions() as s:
            user_ids = await repo.users_with_queued_tasks(s)
            # The plan limit is per account: while all of a user's accounts are at it, a new run
            # would hit it too.
            at = now()
            limited = {u for u in user_ids
                       if (pool := await accounts.pool(s, u)) and not any(a.free(at) for a in pool)}
        for user_id in user_ids:
            if user_id in limited:
                continue
            async with self.sessions() as s, s.begin():
                by_pipeline = await repo.active_by_pipeline(s, user_id)
                total = sum(by_pipeline.values())
                for task in await repo.lock_queued_for_user(s, user_id):
                    if total >= self.settings.max_parallel_per_user:
                        break
                    # wavework and factories may have a lower limit of their own.
                    limit = self.settings.max_parallel_for(task.pipeline)
                    if limit is not None and by_pipeline.get(task.pipeline, 0) >= limit:
                        continue
                    task.status = TaskStatus.STARTING
                    task.job_name = jobs.job_name(task)
                    task.started_at = task.started_at or now()
                    await usage.start_attempt(s, task, now(), self.settings.max_turns)
                    total += 1
                    by_pipeline[task.pipeline] = by_pipeline.get(task.pipeline, 0) + 1
                    await repo.add_event(s, task.id, STAGE_ORCHESTRATOR,
                                         f"starting attempt {task.attempt}", Redactor())

    # Steps 2-4: create the Job, follow the pod, read the result

    async def reconcile_pod_task(self, task_id: uuid.UUID) -> None:
        async with self.sessions() as s, s.begin():
            task = await s.get(Task, task_id, with_for_update=True)
            if task is None or task.status not in TaskStatus.WITH_POD:
                return
            job = await self.cluster.get_job(task.job_name)
            if job is None:
                # A Job that was created and is gone may have run, and pushed: never run it again.
                if task.status == TaskStatus.STARTING and await repo.job_created_event(s, task) is None:
                    if not await self._restart_backoff(s, task):
                        await self._create_job(s, task)
                elif await self._check_partial_branch(s, task) is not None:
                    await self._finish(s, task, TaskStatus.FAILED, FailureReason.POD_ERROR,
                                       "The Job disappeared while the task was running")
                return

            pod = await self.cluster.get_pod(task.job_name)
            if pod is not None:
                logs_read = await self._stream_logs(s, task, pod.name)
                if task.status == TaskStatus.STARTING and pod.started:
                    task.status = TaskStatus.RUNNING
                    await usage.pod_started(s, task, pod.started_at or now())
                    await repo.add_event(s, task.id, STAGE_ORCHESTRATOR, "running", Redactor())
                if task.status == TaskStatus.STARTING:
                    await self._note_pending(s, task, pod)
                if not logs_read and self._log_may_return(pod):
                    return  # the sandbox, and its log with it, is deleted once the result is handled

            if job.failed_reason == "DeadlineExceeded":
                # The runner saves partial work on SIGTERM: read its result while the pod is there.
                if pod is not None and pod.terminated and parse_termination_message(pod.termination_message):
                    await self._handle_result(s, task, pod, timed_out=True)
                    return
                grace_ends = job.failed_at or (task.started_at or now()) + timedelta(
                    seconds=self.settings.timeout_for(task.pipeline))
                grace_ends += timedelta(seconds=jobs.TERMINATION_GRACE_SECONDS + 60)
                if pod is not None and not pod.terminated and now() < grace_ends:
                    return  # still within its termination grace period
                saved = await self._check_partial_branch(s, task)
                if saved is None:
                    return
                timeout = self.settings.timeout_for(task.pipeline)
                if task.status == TaskStatus.STARTING and not saved:  # never seen running
                    await self._finish(s, task, TaskStatus.FAILED, FailureReason.POD_ERROR,
                                       "The sandbox pod was not seen running before its Job's deadline."
                                       f"{await self._last_pending_note(s, task, job)}")
                    return
                await self._time_limit(s, task, saved, f"The task ran longer than {timeout} seconds")
                return
            if pod is not None and pod.terminated:
                await self._handle_result(s, task, pod)
                return
            if job.failed_reason:
                # E.g. a drained node: the pod may have pushed its work before it was removed.
                if await self._check_partial_branch(s, task) is None:
                    return
                note = pod.pod_note() if pod is not None else ""
                await self._finish(s, task, TaskStatus.FAILED, FailureReason.POD_ERROR,
                                   f"The Job failed: {job.failed_reason}.{note}")
                return
            if pod is not None and pod.waiting_reason in IMAGE_ERRORS:
                await self._finish(s, task, TaskStatus.FAILED, FailureReason.POD_ERROR,
                                   f"The runner image could not be pulled: {pod.waiting_reason}")
                return
            if task.status == TaskStatus.STARTING and (why := self._not_started(job, pod)):
                await self._finish(s, task, TaskStatus.FAILED, FailureReason.POD_ERROR, why)
                return

            await self._set_deadline(job, pod)
            await self._refresh_git_token(task)

    # The time limit counts from the start of the runner container; before it the pod has
    # start_timeout_seconds for scheduling and the image pull. A Job of an older release (no
    # time_limit_seconds) keeps the deadline it was created with, which its runner knows too.

    def _not_started(self, job, pod) -> str | None:
        """Why the sandbox failed when its pod has used up its time to start, else None."""
        allowed = self.settings.start_timeout_seconds
        if (job.time_limit_seconds is None or job.started_at is None or job.succeeded
                or pod is not None and (pod.started or pod.terminated)
                or now() < job.started_at + timedelta(seconds=allowed)):
            return None
        if pod is None:
            state = "Kubernetes created no pod"
        else:
            state = pod.waiting_reason or pod.phase
            if pod.pending_message:
                state += f": {pod.pending_message[:300]}"
        return f"The sandbox pod did not start within {allowed} seconds. Last state: {state}"

    async def _set_deadline(self, job, pod) -> None:
        """Moves the Job's deadline to the container's start plus the time limit. Until that works,
        the Job keeps its first deadline (time to start plus time limit)."""
        if (job.time_limit_seconds is None or job.started_at is None or job.succeeded or job.failed_reason
                or pod is None or pod.terminated or pod.started_at is None):
            return
        waited = max(math.ceil((pod.started_at - job.started_at).total_seconds()), 0)
        seconds = waited + job.time_limit_seconds
        if seconds == job.deadline_seconds:
            return
        try:
            await self.cluster.set_job_deadline(job.name, seconds)
        except Exception as exc:  # the next tick tries again
            log.warning("setting a Job's deadline failed",
                        extra={"job": job.name, "error": f"{type(exc).__name__}: {exc}"[:500]})

    async def _note_pending(self, s: AsyncSession, task: Task, pod) -> None:
        """Says in the task's log why its pod does not start; again only when the reason changes."""
        if (pod.started or pod.terminated or pod.created_at is None or pod.waiting_reason in IMAGE_ERRORS
                or now() < pod.created_at + timedelta(seconds=PENDING_NOTE_SECONDS)):
            return
        line = f"{PENDING_EVENT} ({pod.waiting_reason or pod.phase})"
        last = await self._last_pending(s, task, pod.created_at)
        if last is None or not last.startswith(line):
            message = f": {pod.pending_message[:300]}" if pod.pending_message else ""
            await repo.add_event(s, task.id, STAGE_ORCHESTRATOR, line + message, Redactor())

    async def _last_pending(self, s: AsyncSession, task: Task, since: datetime | None) -> str | None:
        return await s.scalar(select(TaskEvent.line).where(
            TaskEvent.task_id == task.id, TaskEvent.stage == STAGE_ORCHESTRATOR, TaskEvent.at >= since,
            TaskEvent.line.startswith(PENDING_EVENT)).order_by(TaskEvent.id.desc()).limit(1))

    async def _last_pending_note(self, s: AsyncSession, task: Task, job) -> str:
        since = job.started_at or now() - timedelta(seconds=self.settings.timeout_for(task.pipeline))
        line = await self._last_pending(s, task, since)
        return f" Last state:{line.removeprefix(PENDING_EVENT)}" if line else ""

    async def _create_job(self, s: AsyncSession, task: Task) -> None:
        key = (task.id, task.attempt)
        if self._waits_for_git(task) or self._waits_for_kube(key):
            return
        settings = self.settings
        if not settings.repo_allowed(task.repo):  # removed from the values while the task waited
            await self._finish(s, task, TaskStatus.FAILED, FailureReason.INTERNAL,
                               f"{task.repo} is no longer an allowed repository (git.allowedRepos in the Helm values)")
            return
        if jobs.proxy_unresolved(settings):  # the pod could not even clone: try again next tick
            if key not in self._proxy_waits:
                self._proxy_waits.add(key)
                await repo.add_event(s, task.id, STAGE_ORCHESTRATOR, "waiting: the egress proxy's name does not "
                                     "resolve (cluster DNS). The sandbox starts when it does", Redactor())
            return
        self._proxy_waits.discard(key)
        if task.pipeline == "wavework" and not settings.image_for(task.repo, "wavework"):
            await self._finish(s, task, TaskStatus.FAILED, FailureReason.INTERNAL,
                               "No runner image is configured for the wavework pipeline")
            return
        if task.pipeline not in (*settings.pipelines, "scope"):
            # A factory removed from the values while its tasks were queued.
            await self._finish(s, task, TaskStatus.FAILED, FailureReason.PIPELINE_NOT_INSTALLED,
                               f"The pipeline {task.pipeline!r} is no longer configured (factories in the Helm values)")
            return
        try:
            isolation = await self._isolation()
        except RuntimeClassMissing as exc:
            await self._finish(s, task, TaskStatus.FAILED, FailureReason.INTERNAL, str(exc))
            return

        try:
            chosen = await accounts.read_token(s, self.cluster, self.master_key, task.user_id, now())
        except vault.VaultError as exc:
            await self._finish(s, task, TaskStatus.FAILED, FailureReason.INTERNAL, str(exc))
            return
        if chosen is None:
            await self._finish(s, task, TaskStatus.FAILED, FailureReason.NO_TOKEN,
                               "The submitting user has no Claude token saved")
            return
        account, claude_token = chosen
        task.claude_slot = account.slot
        try:
            if missing := await self._missing_rulesets(task.repo):
                self._git_retries.pop(key, None)
                await self._finish(s, task, TaskStatus.FAILED, FailureReason.INTERNAL, (
                    f"{task.repo} lacks the rulesets that keep tasks on claude/** branches: {'; '.join(missing)}. "
                    "git.requireRulesets is on, so no task starts there. An admin can download the rulesets on the "
                    "admin page (Repositories) and import them on GitHub; then run the task again."))
                return
            git_token = await self.git.sandbox_token(task.repo)
        except GitHostError as exc:
            if await self._retry_git(s, task, exc):
                return
            await self._finish(s, task, TaskStatus.FAILED, FailureReason.INTERNAL, str(exc))
            return
        self._sandbox_tokens.setdefault(task.job_name, []).append(git_token)

        self._git_retries.pop((task.id, task.attempt), None)

        prompt = repo.compose_prompt(task.prompt, await repo.question_rounds(s, task.id))
        if task.merge_state == MergeState.FIXING:  # merges the base branch into the PR branch
            await self._note_test_merge(task)  # again: the base may have moved while the attempt waited
            prompt = merging.fix_prompt(task, prompt, task.merge_detail or "The pull request cannot be merged")
        elif partial.has_partial_work(task):  # continues on the partial work of an earlier run
            prompt += partial.continue_note(task)
        elif task.continue_branch:  # a revision: the request is the last part of the prompt
            prompt = revise.compose(prompt, await repo.latest_event(s, task.id, revise.STAGE))
        shots = await attachments.live_for_task(s, task.id)
        if shots:  # screenshots from the scoping chat (BUILD_SPEC 15.2)
            shots, omitted = attachments.fit(shots, prompt)
            texts = dict((await s.execute(select(ScopeMessage.id, ScopeMessage.text).where(
                ScopeMessage.id.in_([m.message_id for m in shots])))).all())
            prompt += attachments.task_section(shots, texts, omitted)
        secret = jobs.task_secret(task, settings, claude_token=claude_token, git_token=git_token,
                                  prompt=prompt, minted_at=now().isoformat(), attachments=shots)
        manifest = jobs.job_manifest(task, settings, runtime_class=isolation.runtime_class, attachments=shots)
        del claude_token, git_token

        try:
            await self._create_sandbox(secret, manifest)
        except ApiException as exc:
            if _kube_refused(exc):
                self._kube_retries.pop(key, None)
                await self._finish(s, task, TaskStatus.FAILED, FailureReason.INTERNAL,
                                   f"Kubernetes refused the task's sandbox ({_kube_message(exc)})")
            elif self._retry_kube(key, exc).tries == 1:
                await repo.add_event(s, task.id, STAGE_ORCHESTRATOR,
                                     f"Kubernetes did not create the sandbox, trying again until it does "
                                     f"({_kube_message(exc)})", Redactor())
            return
        self._kube_retries.pop(key, None)
        job = await self.cluster.get_job(task.job_name)
        if job is not None:
            await self.cluster.set_secret_owner(task.job_name, job)
        task.isolation = isolation.mode
        on = f", on Claude account {account.label}" if account.slot != 1 else ""
        await repo.add_event(s, task.id, STAGE_ORCHESTRATOR,
                             f"job {task.job_name} created, isolation {isolation.mode}{on}", Redactor())
        audit(log, "job_created", task_id=str(task.id), user_id=str(task.user_id),
              repo=task.repo, isolation=isolation.mode)

    async def _missing_rulesets(self, repo_name: str) -> list[str]:
        """What git.requireRulesets misses in a repository; [] when it is off. A complete answer is
        reused for RULESETS_SECONDS, a missing ruleset is looked up again for the next task."""
        if not self.settings.require_rulesets or time.monotonic() < self._rulesets_ok.get(repo_name.lower(), 0):
            return []
        release = self.settings.release_for(repo_name)
        # Tag creation may be open for a `tag` release, also before the merge App's rulesets are imported.
        missing = preflight.unrestricted(await self.git.push_rules(repo_name),
                                         tag_release=bool(release and release.type == "tag"))
        if not missing:
            self._rulesets_ok[repo_name.lower()] = time.monotonic() + RULESETS_SECONDS
        return missing

    async def _isolation(self) -> Isolation:
        cached = self._isolation_cache
        if cached is None or time.monotonic() - cached[0] > ISOLATION_TTL_SECONDS:
            cached = (time.monotonic(), await self.cluster.runtime_classes())
            self._isolation_cache = cached
        return select_isolation(self.settings.runtime_class, cached[1])

    async def _pod_logs(self, pod_name: str, since: datetime | None = None) -> list | None:
        """The pod's log lines, or None when they cannot be read, e.g. because its node is down. That
        must not stop the task's other steps."""
        try:
            return await self.cluster.pod_logs(pod_name, since=since)
        except Exception as exc:
            log.warning("reading a pod log failed",
                        extra={"pod": pod_name, "error": f"{type(exc).__name__}: {exc}"[:500]})
            return None

    def _log_may_return(self, pod) -> bool:
        """Whether an ended pod's unreadable log is worth waiting for a little longer."""
        return (pod.terminated and pod.finished_at is not None
                and now() < pod.finished_at + timedelta(seconds=LOG_RETRY_SECONDS))

    async def _stream_logs(self, s: AsyncSession, task: Task, pod_name: str) -> bool:
        """Stores the runner's new log lines; False when the log cannot be read. Reads only from the
        last stored line of this Job on; lines at exactly that time may be new too (several lines
        share a timestamp at microsecond precision), so the first as many of them as are stored
        already are skipped."""
        job_event = await repo.job_created_event(s, task) or 0
        last, stored_at_last = await repo.last_event_time(s, task.id, STAGE_RUNNER, job_event)
        lines = await self._pod_logs(pod_name, since=last)
        if lines is None:
            return False
        redactor = Redactor()
        for line in lines:
            if last is not None:
                if line.at < last:
                    continue
                if line.at == last and stored_at_last > 0:
                    stored_at_last -= 1
                    continue
            text = line.text if len(line.text) <= MAX_LOG_LINE else line.text[:MAX_LOG_LINE] + " [cut]"
            await repo.add_event(s, task.id, STAGE_RUNNER, text, redactor, at=line.at)
        return True

    async def _handle_result(self, s: AsyncSession, task: Task, pod, *, timed_out: bool = False) -> None:
        result = parse_termination_message(pod.termination_message)
        if result is None:
            job = await self.cluster.get_job(task.job_name)
            if job is not None and not job.failed_reason and not job.succeeded:
                # A pod killed by the deadline can terminate before the Job is marked
                # DeadlineExceeded. Wait for the Job condition so a timeout is reported as one.
                return
            if await self._restart_early_death(s, task, pod, None):
                return
            if await self._check_partial_branch(s, task) is None:
                return
            reason = pod.terminated_reason or "no result"
            await self._finish(s, task, TaskStatus.FAILED, FailureReason.POD_ERROR,
                               f"The runner ended without a result ({reason}, exit code {pod.exit_code})."
                               f"{pod.pod_note()}")
            return
        if not timed_out and await self._restart_early_death(s, task, pod, result):
            return
        task.summary = result.summary
        # Without new commits the pull request's head is still the commit of the attempt before.
        task.commit_sha = result.commit or (task.commit_sha if task.pr_url else None)
        await usage.end_attempt(s, task, "timeout" if timed_out and result.result != "ok" else result.result,
                                pod.finished_at or now(), result.usage, pod_started_at=pod.started_at)
        saved = result.result != "ok" and partial.accept_partial_branch(task, result.partial_branch)
        if saved:
            await repo.add_event(s, task.id, STAGE_ORCHESTRATOR,
                                 f"partial work saved on {task.work_branch} ({result.commit or 'no commit'})", Redactor())
        if timed_out and result.result != "ok":
            timeout = self.settings.timeout_for(task.pipeline)
            await self._time_limit(s, task, saved, f"The task ran longer than {timeout} seconds")
        elif result.result == "ok":
            if task.merge_state != MergeState.FIXING:  # a merge fix only merges the base branch
                task.gate_failed = False
            await repo.add_event(s, task.id, STAGE_ORCHESTRATOR,
                                 f"runner finished, commit {result.commit}", Redactor())
            await self._to_pushing(s, task)
        elif result.result == "no_changes" and (head := await self._unmerged_earlier_work(task)):
            # A continued run that added nothing on top of earlier attempts' commits: those still
            # need their pull request (the runner only compares with where this attempt started).
            task.commit_sha = head
            await repo.add_event(
                s, task.id, STAGE_ORCHESTRATOR,
                f"runner finished without new commits, but {task.work_branch} holds earlier attempts' "
                f"commits that are not on {task.base_branch} (head {head}): opening a pull request for them",
                Redactor())
            await self._to_pushing(s, task)
        elif result.result == "no_changes" and task.pr_url and task.merge_state != MergeState.FIXING:
            # A revision that found nothing to change: the pull request is as good as before. Say so
            # there, and keep watching it.
            await repo.add_event(s, task.id, STAGE_ORCHESTRATOR,
                                 f"{NO_NEW_COMMITS}: the pull request stays as it is", Redactor())
            await self._to_pushing(s, task)
        elif result.result == "stopped" and result.implemented and partial.has_partial_work(task):
            # Everything is committed and only the final checks are open: a person can judge that on
            # a draft pull request, where the repository's own CI also runs.
            task.gate_failed = True
            await repo.add_event(
                s, task.id, STAGE_ORCHESTRATOR,
                f"the agent stopped at its final checks with all of the work on {task.work_branch}: "
                "opening a draft pull request", Redactor())
            await self._to_pushing(s, task)
        elif result.result == "needs_input":
            questions = await self._read_questions(task.id, pod)
            task.questions = questions
            await repo.add_event(s, task.id, "questions", questions or "", Redactor())
            await self._finish(s, task, TaskStatus.NEEDS_INPUT, None, None)
        elif result.result == "plan_limit" and await self._switch_account(s, task, result):
            pass
        elif result.result == "plan_limit" and task.plan_limit_resumes < self.settings.plan_limit_max_resumes:
            await self._pause_for_plan_limit(s, task, result)
        elif result.result == "plan_limit" and task.plan_limit_resumes:
            await self._finish(s, task, TaskStatus.FAILED, FailureReason.PLAN_LIMIT,
                               f"{result.summary or 'The plan limit was reached.'} "
                               f"Gave up after {task.plan_limit_resumes} automatic resumes.")
        elif result.result == "timeout":
            timeout = self.settings.timeout_for(task.pipeline)
            await self._time_limit(s, task, saved, f"The task reached its time limit of {timeout} seconds")
        elif result.result in RESULT_FAILURES:
            await self._finish(s, task, TaskStatus.FAILED, RESULT_FAILURES[result.result],
                               result.needs or result.summary)
        else:
            await self._finish(s, task, TaskStatus.FAILED, FailureReason.POD_ERROR,
                               (result.summary or f"The runner reported {result.result!r}") + pod.pod_note())

    async def _to_pushing(self, s: AsyncSession, task: Task) -> None:
        """running -> pushing: the commits are on the work branch, the pull request comes next."""
        task.status = TaskStatus.PUSHING
        # The task page shows the rest as its own step (BUILD_SPEC 10.6).
        step = "Update pull request" if task.pr_url else "Open pull request"
        await repo.add_event(s, task.id, STAGE_ORCHESTRATOR, f"TASKPOD_STEP pr {step}", Redactor())

    async def _unmerged_earlier_work(self, task: Task) -> str | None:
        """For a run that continued the task's own partial work (no pull request yet): the head of
        the work branch when it has commits the base branch lacks, else None. A revision is left
        out: its commits are on its pull request already, so no new commits there is no_changes."""
        if not partial.has_partial_work(task):
            return None
        try:
            cmp = await self.git.compare(task.repo, task.base_branch, task.work_branch)
        except GitHostError as exc:
            log.warning("comparing the work branch with the base failed",
                        extra={"task_id": str(task.id), "error": str(exc)})
            return None
        return cmp.head_sha if cmp.ahead_by > 0 and cmp.head_sha else None

    async def _noted(self, s: AsyncSession, task: Task, start: str) -> bool:
        """Whether an orchestrator event since the last revision request starts like this."""
        request = select(func.max(TaskEvent.id)).where(TaskEvent.task_id == task.id, TaskEvent.stage == revise.STAGE)
        return await s.scalar(select(func.count()).select_from(TaskEvent).where(
            TaskEvent.task_id == task.id, TaskEvent.stage == STAGE_ORCHESTRATOR,
            TaskEvent.id > request.scalar_subquery(),
            TaskEvent.line.startswith(start))) > 0

    # Early sandbox death (BUILD_SPEC 9): a pod killed right after it started, before the agent
    # did anything, gets a new pod for the same attempt. The restart count is the job name's
    # suffix (`…-r<n>`), so the attempt number and the task page's attempts stay as they were.

    async def _early_death(self, pod, result: RunnerResult | None) -> str | None:
        if result is not None and result.result != "error" and pod.terminated_reason not in early_death.START_FAILURES:
            return None  # a real result: no need to read the log
        log_lines = await self._pod_logs(pod.name)
        if log_lines is None and pod.terminated_reason not in early_death.START_FAILURES:
            return None  # the agent may have started, and pushed
        lines = [line.text for line in log_lines or []]
        return early_death.early_death(pod, result and result.result, result and result.summary,
                                       result and result.partial_branch, lines)

    async def _restart_early_death(self, s: AsyncSession, task: Task, pod, result: RunnerResult | None) -> bool:
        why = await self._early_death(pod, result)
        if why is None:
            return False
        base = jobs.job_name(task)
        done = _restarts(task.job_name, base)
        if done >= early_death.MAX_RESTARTS:
            await repo.add_event(s, task.id, STAGE_ORCHESTRATOR,
                                 f"the sandbox died at start again ({why}); no restart after {done}", Redactor())
            return False
        n = done + 1
        task.job_name = f"{base}-r{n}"
        task.status = TaskStatus.STARTING
        await repo.add_event(
            s, task.id, STAGE_ORCHESTRATOR,
            f"{early_death.RESTART_EVENT}: {why}. Nothing to save, the agent had not started. "
            f"New pod in {early_death.backoff(n)} s (restart {n} of {early_death.MAX_RESTARTS})", Redactor())
        audit(log, "sandbox_restarted", task_id=str(task.id), user_id=str(task.user_id), restart=n,
              exit_code=pod.exit_code, reason=pod.terminated_reason)
        return True

    async def _restart_backoff(self, s: AsyncSession, task: Task) -> bool:
        """Whether a restarted sandbox still waits for its backoff."""
        n = _restarts(task.job_name, jobs.job_name(task))
        if not n:
            return False
        at = await s.scalar(select(TaskEvent.at).where(
            TaskEvent.task_id == task.id, TaskEvent.stage == STAGE_ORCHESTRATOR,
            TaskEvent.line.startswith(early_death.RESTART_EVENT)).order_by(TaskEvent.id.desc()).limit(1))
        return at is not None and now() < at + timedelta(seconds=early_death.backoff(n))

    async def _switch_account(self, s: AsyncSession, task: Task, result: RunnerResult) -> bool:
        """Marks the account of the run as limited until its reset. When another account of the user
        is free, queues the task again on it at once (not counted as an automatic resume)."""
        at = now()
        until = plan_limit_resume_at(result.resets_at, at, self.settings.plan_limit_retry_seconds)
        await accounts.mark_limited(s, task.user_id, task.claude_slot, until)
        pool = await accounts.pool(s, task.user_id)
        free = next((a for a in pool if a.slot != task.claude_slot and a.free(at)), None)
        if free is None or await self._switches_since_pause(s, task) >= len(pool) - 1:
            return False  # pause; at most one round through the accounts between pauses
        task.summary = None
        message = (result.summary or "").strip()[:300]
        detail = f" ({message})" if message else ""
        await repo.add_event(
            s, task.id, STAGE_ORCHESTRATOR,
            f"{SWITCH_EVENT} {accounts.label_of(pool, task.claude_slot)} reached{detail}, "
            f"it is free again at {format_utc(until)}; continuing on Claude account {free.label}", Redactor())
        await self._finish(s, task, TaskStatus.WAITING, None, None)
        await repo.resume_task(s, task, "switched Claude account")
        audit(log, "claude_account_switched", task_id=str(task.id), user_id=str(task.user_id),
              from_slot=task.claude_slot, to_slot=free.slot)
        return True

    async def _switches_since_pause(self, s: AsyncSession, task: Task) -> int:
        last_pause = await s.scalar(select(func.max(TaskEvent.id)).where(
            TaskEvent.task_id == task.id, TaskEvent.stage == STAGE_ORCHESTRATOR,
            TaskEvent.line.startswith("paused: plan limit reached")))
        return await s.scalar(select(func.count()).select_from(TaskEvent).where(
            TaskEvent.task_id == task.id, TaskEvent.stage == STAGE_ORCHESTRATOR,
            TaskEvent.id > (last_pause or 0), TaskEvent.line.startswith(SWITCH_EVENT)))

    async def _pause_for_plan_limit(self, s: AsyncSession, task: Task, result: RunnerResult) -> None:
        """running -> waiting until the plan limit resets; the worker queues it again then. With
        several accounts (all limited, see _switch_account): until the first of them resets."""
        at, retry = now(), self.settings.plan_limit_retry_seconds
        task.resume_at = plan_limit_resume_at(result.resets_at, at, retry)
        resets = [a.limited_until for a in await accounts.pool(s, task.user_id) if not a.free(at)]
        if len(resets) > 1:
            task.resume_at = max(at, min(resets))
        task.plan_limit_resumes += 1
        task.summary = None
        source = ("no reset time reported, retry delay" if task.resume_at == at + timedelta(seconds=retry)
                  else "first reset of your Claude accounts" if len(resets) > 1 else "reported reset")
        message = (result.summary or "").strip()[:300]
        detail = f" ({message})" if message else ""
        await repo.add_event(
            s, task.id, STAGE_ORCHESTRATOR,
            f"paused: plan limit reached{detail}, resumes at {format_utc(task.resume_at)} ({source}); "
            f"automatic resume {task.plan_limit_resumes} of {self.settings.plan_limit_max_resumes}", Redactor())
        await self._finish(s, task, TaskStatus.WAITING, None, None)

    async def _time_limit(self, s: AsyncSession, task: Task, saved: bool, detail: str) -> None:
        """The run hit its time limit. When it saved work, the task continues on it by itself, at
        most `timeout_max_resumes` times in a row; a run that saved nothing would only repeat itself."""
        cap = self.settings.timeout_max_resumes
        done = await usage.timeout_resumes(s, task)
        if not saved or done >= cap:
            if done:
                detail += f". Gave up after {done} automatic continuation{'s' if done != 1 else ''}"
            await self._finish(s, task, TaskStatus.FAILED, FailureReason.TIMEOUT, detail)
            return
        await repo.add_event(s, task.id, STAGE_ORCHESTRATOR,
                             f"{detail}; continuing on its saved work ({done + 1} of {cap})", Redactor())
        await usage.end_attempt(s, task, "timeout", now())
        task.summary = None
        await self._finish(s, task, TaskStatus.WAITING, None, None)
        await repo.resume_task(s, task, "time limit reached", "timeout_resume")
        audit(log, "task_timeout_resumed", task_id=str(task.id), user_id=str(task.user_id), resume=done + 1)

    async def _check_partial_branch(self, s: AsyncSession, task: Task) -> bool | None:
        """A pod that ended without a readable result may still have pushed its work. Returns
        whether it did; False too when the branch already held an earlier run's work. None: the Git
        host does not work right now, so the caller leaves the task as it is and asks again later."""
        if partial.has_partial_work(task) or task.pr_url:
            return False
        if self._waits_for_git(task):
            return None
        try:
            exists = await self.git.branch_exists(task.repo, task.work_branch)
            self._git_retries.pop((task.id, task.attempt), None)
        except GitHostError as exc:
            if await self._retry_git(s, task, exc):
                return None
            log.warning("checking the work branch failed", extra={"task_id": str(task.id), "error": str(exc)})
            return False
        if not exists or not partial.accept_partial_branch(task, task.work_branch):
            return False
        await repo.add_event(s, task.id, STAGE_ORCHESTRATOR, f"partial work found on {task.work_branch}", Redactor())
        return True

    async def _read_questions(self, task_id: uuid.UUID, pod) -> str | None:
        lines = await self._pod_logs(pod.name)
        if lines is None and self._log_may_return(pod):
            raise RuntimeError("the questions cannot be read right now")  # the next tick tries again
        for line in reversed(lines or []):
            if line.text.startswith(QUESTIONS_MARKER):
                return clean_text(line.text[len(QUESTIONS_MARKER):])[:MAX_QUESTIONS_LINE]
        log.warning("needs_input without a questions marker", extra={"task_id": str(task_id)})
        return None

    async def _refresh_git_token(self, task: Task) -> None:
        annotations = await self.cluster.get_secret_annotations(task.job_name)
        if annotations is None:
            return
        minted = annotations.get(jobs.ANNOTATION_GIT_TOKEN_MINTED)
        try:
            age = (now() - datetime.fromisoformat(minted)).total_seconds() if minted else None
        except ValueError:
            age = None
        if age is not None and age < self.settings.git_token_refresh_seconds:
            return
        token = await self.git.sandbox_token(task.repo)
        # The token before it stays valid until the sandbox is gone: a git call may be using it.
        self._sandbox_tokens.setdefault(task.job_name, []).append(token)
        await self.cluster.update_git_token(task.job_name, token, now().isoformat())
        log.info("git token refreshed", extra={"task_id": str(task.id)})

    # Step 5: pushing -> done

    async def open_pull_request(self, task_id: uuid.UUID) -> None:
        async with self.sessions() as s, s.begin():
            task = await s.get(Task, task_id, with_for_update=True)
            if task is None or task.status != TaskStatus.PUSHING or self._waits_for_git(task):
                return
            user = await s.get(User, task.user_id)
            if task.pr_url:
                await self._update_pull_request(s, task, user)
                return
            spec = PullRequestSpec(repo=task.repo, title=pr_title(task), body=pr_body(task, user),
                                   base=task.base_branch, head=task.work_branch, draft=task.gate_failed)
            try:
                task.pr_url = await self.git.open_pull_request(spec)
                task.pr_opened_at = now()
            except GitHostError as exc:
                if await self._retry_git(s, task, exc):
                    return
                # The finished work is on the branch: "Continue" only opens the pull request again.
                task.continue_branch = task.work_branch
                await self._finish(s, task, TaskStatus.FAILED, FailureReason.PR_FAILED, str(exc))
                return
            self._git_retries.pop((task.id, task.attempt), None)
            await repo.add_event(s, task.id, STAGE_ORCHESTRATOR, f"pull request {task.pr_url}", Redactor())
            await self._finish(s, task, TaskStatus.DONE, None, None)

    async def _update_pull_request(self, s: AsyncSession, task: Task, user: User) -> None:
        """A revision: its commits are on the PR's branch already; say what changed on the PR."""
        number = pr_number(task.pr_url)
        try:
            if number is None:
                raise GitHostError(f"{task.pr_url} is not a pull request URL")
            heading = (f"**Taskpod merged `{task.base_branch}` into this branch**"
                       if task.merge_state == MergeState.FIXING else None)
            unchanged = await self._noted(s, task, NO_NEW_COMMITS)
            await self.git.comment_on_pull_request(task.repo, number,
                                                   revise.comment_body(task, user, heading, unchanged=unchanged),
                                                   revise.comment_marker(task))
        except GitHostError as exc:
            if await self._retry_git(s, task, exc):
                return
            await self._finish(s, task, TaskStatus.FAILED, FailureReason.PR_FAILED,
                               f"The commits are on the pull request, but commenting failed: {exc}")
            return
        self._git_retries.pop((task.id, task.attempt), None)
        await repo.add_event(s, task.id, STAGE_ORCHESTRATOR, f"pull request {task.pr_url} updated", Redactor())
        await self._finish(s, task, TaskStatus.DONE, None, None)

    # Scoping chats (BUILD_SPEC 15.1): each agent turn is one short Job.

    async def reconcile_scopes(self) -> None:
        async with self.sessions() as s:
            ids = (await s.execute(select(ScopeSession.id).where(ScopeSession.status.in_(ScopeStatus.BUSY))
                                   .order_by(ScopeSession.updated_at))).scalars().all()
        for sid in ids:
            await self._guard(sid, self.reconcile_scope)

    async def reconcile_scope(self, sid: uuid.UUID) -> None:
        async with self.sessions() as s, s.begin():
            sc = await s.get(ScopeSession, sid, with_for_update=True)
            if sc is None or sc.status not in ScopeStatus.BUSY:
                return
            if sc.status == ScopeStatus.QUEUED:
                if (await s.get(User, sc.user_id)).disabled_at is not None:
                    return
                if await self._scope_restart_backoff(s, sc):
                    return
                running = await s.scalar(select(func.count()).select_from(ScopeSession).where(
                    ScopeSession.user_id == sc.user_id, ScopeSession.status == ScopeStatus.RUNNING))
                if running < self.settings.scope_max_parallel_per_user and not self._waits_for_kube((sc.id, sc.turn)):
                    await self._start_scope_turn(s, sc)
                return
            job = await self.cluster.get_job(sc.job_name)
            if job is None:
                await self._end_scope_turn(s, sc, error="The agent's sandbox disappeared. Send your message again.")
                return
            pod = await self.cluster.get_pod(sc.job_name)
            if job.failed_reason == "DeadlineExceeded":
                await self._end_scope_turn(s, sc, error=(
                    f"The agent took longer than {self.settings.scope_timeout_seconds} seconds and was stopped."))
                return
            if pod is not None and pod.terminated:
                await self._scope_result(s, sc, pod)
                return
            if job.failed_reason:
                await self._end_scope_turn(s, sc, error=f"The agent's sandbox failed: {job.failed_reason}")
            elif pod is not None and pod.waiting_reason in IMAGE_ERRORS:
                await self._end_scope_turn(s, sc, error=f"The runner image could not be pulled: {pod.waiting_reason}")
            elif why := self._not_started(job, pod):
                await self._end_scope_turn(s, sc, error=why)
            else:
                await self._set_deadline(job, pod)

    async def _start_scope_turn(self, s: AsyncSession, sc: ScopeSession) -> None:
        if not self.settings.repo_allowed(sc.repo):
            await self._end_scope_turn(s, sc, error=f"{sc.repo} is no longer an allowed repository.")
            return
        if jobs.proxy_unresolved(self.settings):
            return  # as for tasks: stays queued, tried again next tick
        try:
            isolation = await self._isolation()
        except RuntimeClassMissing as exc:
            await self._end_scope_turn(s, sc, error=str(exc))
            return
        try:
            chosen = await accounts.read_token(s, self.cluster, self.master_key, sc.user_id, now())
            if chosen is None:
                await self._end_scope_turn(s, sc, error="You have no Claude token saved. Save it under My token.")
                return
            git_token = await self.git.read_token(sc.repo)
        except (vault.VaultError, GitHostError) as exc:
            await self._end_scope_turn(s, sc, error=str(exc))
            return
        account, claude_token = chosen
        sc.claude_slot = account.slot
        messages = (await s.execute(select(ScopeMessage.id, ScopeMessage.role, ScopeMessage.text)
                                    .where(ScopeMessage.session_id == sc.id).order_by(ScopeMessage.id))).all()
        draft = scope.load_draft(sc.draft)
        shots = await attachments.live_for_session(s, sc.id)
        # Screenshots that do not fit next to the prompt are left out, oldest first. fit() keeps
        # room for the few lines that name them.
        shots, _ = attachments.fit(shots, scope.compose_prompt(sc.repo, sc.base_branch,
                                                               [(r, t) for _, r, t in messages], draft))
        paths: dict[int, list[str]] = {}
        for m in shots:
            paths.setdefault(m.message_id, []).append(m.path)
        prompt = scope.compose_prompt(sc.repo, sc.base_branch,
                                      [(r, t, paths.get(i, [])) for i, r, t in messages], draft)
        key = (sc.id, sc.turn)
        sc.turn += 1
        run = scope.ScopeRun(id=sc.id, user_id=sc.user_id, repo=sc.repo, base_branch=sc.base_branch, attempt=sc.turn)
        secret = jobs.task_secret(run, self.settings, claude_token=claude_token, git_token=git_token,
                                  prompt=prompt, minted_at=now().isoformat(), attachments=shots)
        manifest = jobs.job_manifest(run, self.settings, runtime_class=isolation.runtime_class, attachments=shots)
        sc.job_name = jobs.job_name(run)
        self._sandbox_tokens.setdefault(sc.job_name, []).append(git_token)
        del claude_token, git_token
        try:
            await self._create_sandbox(secret, manifest)
        except ApiException as exc:
            if _kube_refused(exc) or time.monotonic() - self._retry_kube(key, exc).since >= GIT_RETRY_SECONDS:
                self._kube_retries.pop(key, None)
                await self._end_scope_turn(s, sc, error=(
                    f"Kubernetes did not create the agent's sandbox ({_kube_message(exc)})."))
            else:
                sc.turn -= 1  # still queued: the same turn again later
            return
        self._kube_retries.pop(key, None)
        job = await self.cluster.get_job(sc.job_name)
        if job is not None:
            await self.cluster.set_secret_owner(sc.job_name, job)
        sc.status = ScopeStatus.RUNNING
        sc.isolation = isolation.mode
        sc.updated_at = now()
        audit(log, "scope_turn_started", scope_id=str(sc.id), user_id=str(sc.user_id), repo=sc.repo, turn=sc.turn)

    async def _scope_result(self, s: AsyncSession, sc: ScopeSession, pod) -> None:
        result = parse_termination_message(pod.termination_message)
        if result is None:
            job = await self.cluster.get_job(sc.job_name)
            if job is not None and not job.failed_reason and not job.succeeded:
                return  # wait for the Job condition, as for tasks
        if await self._restart_scope(s, sc, pod, result):
            return
        if result is None:
            await self._end_scope_turn(s, sc, error=(
                f"The agent's sandbox ended without a result ({pod.terminated_reason or 'no result'}, "
                f"exit code {pod.exit_code}).{pod.pod_note()}"))
            return
        if result.result == "plan_limit":
            await accounts.mark_limited(s, sc.user_id, sc.claude_slot, plan_limit_resume_at(
                result.resets_at, now(), self.settings.plan_limit_retry_seconds))
            if any(a.free(now()) for a in await accounts.pool(s, sc.user_id)):
                await self._end_scope_turn(s, sc, error=(
                    "The usage limit of this Claude account is reached. Send your message again: "
                    "it runs on your next account."))
                return
        if result.result != "ok":
            reasons = {"token_rejected": "Your Claude token was rejected. Save a new one under My token.",
                       "plan_limit": "Your Claude plan's usage limit is reached. Try again later.",
                       "clone_failed": f"The repository {sc.repo} ({sc.base_branch}) could not be cloned.",
                       "max_turns": "The agent used up its turns before answering. Ask a narrower question."}
            await self._end_scope_turn(s, sc, error=reasons.get(result.result) or (result.summary or result.result))
            return
        log_lines = await self._pod_logs(pod.name)
        if log_lines is None:
            if not self._log_may_return(pod):
                await self._end_scope_turn(s, sc, error="The agent's answer could not be read. Send your message again.")
            return
        lines = [clean_text(line.text) for line in log_lines]
        turn = scope.parse_turn(lines, result.summary)
        tools = [line[len("tool: "):] for line in lines if line.startswith("tool: ")][-40:]
        redact = Redactor()
        s.add(ScopeMessage(session_id=sc.id, role="agent", text=redact(turn.reply),
                           options=json.dumps(turn.options) if turn.options else None,
                           tools=json.dumps([redact(t) for t in tools]) if tools else None))
        if turn.draft is not None:
            sc.draft = redact(json.dumps(turn.draft, ensure_ascii=False))
        if turn.cut:
            s.add(ScopeMessage(session_id=sc.id, role="error", text=(
                f"The agent's draft was too long and was cut: {', '.join(turn.cut)}. Check it before you create "
                "the task, or ask the agent to shorten it.")))
        await self._end_scope_turn(s, sc)

    async def _scope_restarts(self, s: AsyncSession, sc: ScopeSession) -> list[datetime]:
        """When the sandbox of the current turn was restarted (chat messages since the user's last)."""
        rows = (await s.execute(select(ScopeMessage.role, ScopeMessage.at).where(ScopeMessage.session_id == sc.id)
                                .order_by(ScopeMessage.id.desc()).limit(20))).all()
        restarts = []
        for role, at in rows:
            if role == "user":
                break
            if role == "restart":
                restarts.append(at)
        return restarts

    async def _restart_scope(self, s: AsyncSession, sc: ScopeSession, pod, result: RunnerResult | None) -> bool:
        """Early sandbox death of a chat turn: start the same turn again in a new pod."""
        why = await self._early_death(pod, result)
        if why is None:
            return False
        done = len(await self._scope_restarts(s, sc))
        if done >= early_death.MAX_RESTARTS:
            return False
        n = done + 1
        s.add(ScopeMessage(session_id=sc.id, role="restart", at=now(), text=(
            f"Sandbox restarted: {why}. Starting a new one in {early_death.backoff(n)} s "
            f"(restart {n} of {early_death.MAX_RESTARTS}).")))
        sc.status = ScopeStatus.QUEUED
        sc.updated_at = now()
        audit(log, "scope_sandbox_restarted", scope_id=str(sc.id), user_id=str(sc.user_id), restart=n,
              exit_code=pod.exit_code, reason=pod.terminated_reason)
        return True

    async def _scope_restart_backoff(self, s: AsyncSession, sc: ScopeSession) -> bool:
        restarts = await self._scope_restarts(s, sc)
        return bool(restarts) and now() < restarts[0] + timedelta(seconds=early_death.backoff(len(restarts)))

    async def _end_scope_turn(self, s: AsyncSession, sc: ScopeSession, *, error: str | None = None) -> None:
        if error:
            s.add(ScopeMessage(session_id=sc.id, role="error", text=Redactor()(error)[:4000]))
        sc.status = ScopeStatus.IDLE
        sc.updated_at = now()
        audit(log, "scope_turn_ended", scope_id=str(sc.id), user_id=str(sc.user_id), error=bool(error))

    # Step 6: clean up. The steps above never delete a sandbox themselves: it holds the only copy of
    # the result until their transaction is committed. sweep() deletes it later in the same tick.

    async def _finish(self, s: AsyncSession, task: Task, status: str, reason: str | None,
                      detail: str | None) -> None:
        task.status = status
        task.failure_reason = reason
        task.failure_detail = Redactor()(detail)[:4000] if detail else None
        if status in TaskStatus.TERMINAL:
            task.finished_at = now()
            metrics.observe_finished(task)
        if status == TaskStatus.DONE:  # the PR is open: the scoping screenshots are no longer needed
            deleted = await attachments.delete_for_task(s, task.id, now())
            if deleted:
                await repo.add_event(s, task.id, STAGE_ORCHESTRATOR,
                                     f"deleted {deleted} screenshot{'s' if deleted != 1 else ''} from the scoping chat",
                                     Redactor())
        # Ends the attempt unless its result already did (then the reason is the runner's code).
        await usage.end_attempt(s, task, reason or status, now())
        line = status if reason is None else f"{status}: {reason}"
        await repo.add_event(s, task.id, STAGE_ORCHESTRATOR, line, Redactor())
        audit(log, "task_" + status, task_id=str(task.id), user_id=str(task.user_id), reason=reason)

    async def sweep(self) -> None:
        """Delete Jobs and Secrets that no task in `starting` or `running` owns.

        This is how every ended sandbox is removed, once its result is committed. It also covers
        cancelled tasks, crashes, and per-task Secrets left behind for any other reason. A Secret
        of a task that is still `starting` or `running` is never deleted, whatever its age
        (BUILD_SPEC section 11).
        """
        async with self.sessions() as s:
            live = {t.job_name for t in await repo.tasks_in(s, TaskStatus.WITH_POD)}
            live |= set((await s.execute(select(ScopeSession.job_name).where(
                ScopeSession.status == ScopeStatus.RUNNING))).scalars())
        stale = [(self.cluster.delete_job, name) for name, _ in await self.cluster.list_task_jobs() if name not in live]
        stale += [(self.cluster.delete_secret, secret.name) for secret in await self.cluster.list_task_secrets()
                  if secret.name not in live]
        for remove, name in stale:
            try:
                await remove(name)
                self._progress()
            except Exception:  # the next tick tries again; the others must not wait for it
                log.exception("deleting a finished sandbox failed", extra={"job": name})
        for name in [n for n in self._sandbox_tokens if n not in live]:
            await self._revoke_tokens(name)

    async def _revoke_tokens(self, job_name: str) -> None:
        """Ends the Git tokens of a sandbox once its pod is gone: a stopping runner still pushes its
        partial work. Best effort, one try: a token that stays expires within the hour."""
        try:
            if await self.cluster.get_pod(job_name) is not None:
                return
            for token in self._sandbox_tokens.pop(job_name):
                await self.git.revoke_token(token)
        except Exception as exc:
            log.warning("revoking a sandbox's Git tokens failed", extra={"job": job_name, "error": str(exc)})

    # Housekeeping (BUILD_SPEC 9): expire unanswered questions, delete stale work branches and
    # old log lines.

    async def housekeeping(self) -> None:
        for step in (self.expire_needs_input, self.delete_stale_screenshots, self.delete_old_events,
                     self.delete_old_notifications, self.delete_stale_branches):
            try:
                await step()
            except Exception:
                log.exception("housekeeping failed", extra={"step": step.__name__})

    # Notifications (BUILD_SPEC 15.3): recorded after every step that changes tasks, in the same
    # tick; webhooks are sent from their own loop.

    async def notify(self) -> None:
        try:
            async with self.sessions() as s, s.begin():
                await notifications.scan(s, now())
        except Exception:
            log.exception("notifications failed")

    async def deliver_webhooks(self) -> int:
        return await notifications.deliver_due(self.sessions, self.notify_transport, self.master_key,
                                               self.settings.public_url, now(),
                                               allow_private=self.settings.notify_allow_private_hosts)

    async def delete_old_notifications(self) -> int:
        days = self.settings.event_retention_days or 30
        async with self.sessions() as s, s.begin():
            return await notifications.delete_old(s, now() - timedelta(days=days))

    async def expire_needs_input(self) -> None:
        cutoff = now() - timedelta(days=self.settings.needs_input_days)
        async with self.sessions() as s, s.begin():
            last_event = (select(TaskEvent.task_id, func.max(TaskEvent.at).label("at"))
                          .group_by(TaskEvent.task_id).subquery())
            rows = await s.execute(
                select(Task).join(last_event, last_event.c.task_id == Task.id)
                .where(Task.status == TaskStatus.NEEDS_INPUT, last_event.c.at < cutoff)
                .with_for_update(of=Task, skip_locked=True))
            for task in rows.scalars():
                task.status = TaskStatus.CANCELLED
                task.finished_at = now()
                await repo.add_event(s, task.id, STAGE_ORCHESTRATOR,
                                     f"cancelled: no answers within {self.settings.needs_input_days} days", Redactor())
                audit(log, "task_cancelled", task_id=str(task.id), reason="needs_input_expired")

    async def delete_stale_screenshots(self) -> int:
        async with self.sessions() as s, s.begin():
            return await attachments.delete_stale(s, now(), failed_days=self.settings.branch_retention_days,
                                                  idle_days=self.settings.needs_input_days)

    def _stale_branches(self):
        """The tasks whose work branch may be deleted, longest ended first."""
        cutoff = now() - timedelta(days=self.settings.branch_retention_days)
        ended = func.coalesce(Task.dismissed_at, Task.finished_at)
        return select(Task).where(Task.status.in_((TaskStatus.FAILED, TaskStatus.CANCELLED)),
                                  Task.pr_url.is_(None), Task.branch_deleted_at.is_(None),
                                  ended < cutoff).order_by(ended)

    async def delete_stale_branches(self) -> None:
        """Only branches recorded in `tasks`, of failed or cancelled tasks without a PR. A failed
        task's branch with commits its base lacks is kept until the task is dismissed."""
        async with self.sessions() as s:
            tasks = (await s.execute(self._stale_branches())).scalars().all()
        at = time.monotonic()
        self._branch_rechecks = {k: due for k, due in self._branch_rechecks.items() if due > at}
        tried = 0
        for task in tasks:
            self._progress()
            key = (task.id, task.attempt, task.dismissed)
            if key in self._branch_rechecks:
                continue
            if tried >= BRANCH_LOOKUPS:
                break
            tried += 1
            try:
                keep_open = task.status == TaskStatus.FAILED and not task.dismissed
                if keep_open and await self._keeps_unmerged_work(task):
                    self._branch_rechecks[key] = at + BRANCH_KEPT_RECHECK_SECONDS
                    continue
                await self._delete_stale_branch(task)
            except GitHostError as exc:
                self._branch_rechecks[key] = at + BRANCH_ERROR_RECHECK_SECONDS
                log.warning("deleting a work branch failed", extra={"task_id": str(task.id), "error": str(exc)})

    async def _delete_stale_branch(self, seen: Task) -> None:
        """Deletes the branch under the task's row lock: the user may have continued or restored the
        task since the list was read, and must not do so while the branch goes away."""
        async with self.sessions() as s, s.begin():
            task = (await s.execute(self._stale_branches().where(Task.id == seen.id)
                                    .with_for_update(skip_locked=True))).scalar_one_or_none()
            if task is None or (task.status, task.dismissed, task.work_branch) != (
                    seen.status, seen.dismissed, seen.work_branch):
                return
            deleted = await self.git.delete_branch(task.repo, task.work_branch)
            task.branch_deleted_at = now()
            if deleted:
                await repo.add_event(s, task.id, STAGE_ORCHESTRATOR,
                                     f"deleted work branch {task.work_branch}", Redactor())
                audit(log, "branch_deleted", task_id=str(task.id), branch=task.work_branch)

    async def _keeps_unmerged_work(self, task: Task) -> bool:
        """Whether the failed task's branch holds commits that are nowhere else. The task then offers
        them ("Continue"), which keeps it in the inbox until its submitter decides."""
        if not await self.git.branch_exists(task.repo, task.work_branch):
            return False
        if (await self.git.compare(task.repo, task.base_branch, task.work_branch)).ahead_by <= 0:
            return False
        async with self.sessions() as s, s.begin():
            t = await s.get(Task, task.id, with_for_update=True)
            if t.status == TaskStatus.FAILED and t.continue_branch != t.work_branch:
                t.continue_branch = t.work_branch
                await repo.add_event(s, t.id, STAGE_ORCHESTRATOR,
                                     f"kept {t.work_branch}: it has commits that are not on {t.base_branch}. "
                                     "Dismiss the task to let it be deleted", Redactor())
        return True

    async def delete_old_events(self, batch: int = 10_000) -> int:
        """Log lines of tasks that finished more than `event_retention_days` ago; 0 keeps them.

        The task row (status, failure, PR link, last questions and answers) stays, and so do the
        events a later attempt's prompt is rebuilt from (KEPT_STAGES: every round of questions and
        answers, the revision requests), since a finished task can still be revised or merged. Deletes in
        batches so one run never writes a large burst of WAL on a nearly full volume.
        """
        if self.settings.event_retention_days <= 0:
            return 0
        cutoff = now() - timedelta(days=self.settings.event_retention_days)
        old = (select(TaskEvent.id).join(Task, Task.id == TaskEvent.task_id)
               .where(Task.status.in_(TaskStatus.TERMINAL), Task.finished_at < cutoff,
                      TaskEvent.stage.not_in(KEPT_STAGES)).limit(batch))
        total = 0
        while True:
            async with self.sessions() as s, s.begin():
                deleted = (await s.execute(delete(TaskEvent).where(TaskEvent.id.in_(old))
                                           .execution_options(synchronize_session=False))).rowcount
            total += deleted
            self._progress()
            if deleted < batch:
                break
        if total:
            log.info("deleted old task log lines", extra={"rows": total})
        return total
