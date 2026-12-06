"""Team dashboard (BUILD_SPEC 15, "Dashboard"): what Taskpod did for the team in a period.

Everything is computed from `tasks` and `task_attempts` of the tasks submitted in the period:
outcomes, pull requests opened, merged and closed (the PR watcher records merges done on GitHub,
taskpod.prwatch.refresh_states), the time from submission to the first pull request and to the
merge, Claude Code's API-equivalent cost estimate, per repository and per week. The per-user table
is for admins only.
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from taskpod import usage
from taskpod.db.models import MergeState, Task, TaskAttempt, TaskStatus, User

PERIODS = (7, 30, 90)
SOURCES = {None: "Task form or API", "github_issue": "GitHub issues", "jira_issue": "Jira issues"}


def merged(t: Task) -> bool:
    return t.pr_state == "merged" or t.merge_state == MergeState.MERGED or t.merged_at is not None


def _hours(values: list[float]) -> float | None:
    v = usage.percentile(values, 50)
    return round(v / 3600, 1) if v is not None else None


def _figures(tasks: list[Task], first_pr: dict[uuid.UUID, datetime], cost: dict[uuid.UUID, float]) -> dict:
    prs = [t for t in tasks if t.pr_url]
    done_merged = [t for t in prs if merged(t)]
    closed = [t for t in prs if not merged(t) and t.pr_state == "closed"]
    decided = len(done_merged) + len(closed)
    to_pr = [(first_pr[t.id] - t.created_at).total_seconds() for t in prs if t.id in first_pr]
    to_merge = [(t.merged_at - t.created_at).total_seconds() for t in done_merged if t.merged_at]
    costs = [cost[t.id] for t in tasks if t.id in cost]
    return {
        "tasks": len(tasks),
        "done": sum(t.status == TaskStatus.DONE for t in tasks),
        "failed": sum(t.status == TaskStatus.FAILED for t in tasks),
        "cancelled": sum(t.status == TaskStatus.CANCELLED for t in tasks),
        "active": sum(t.status not in TaskStatus.TERMINAL for t in tasks),
        "prs": len(prs),
        "merged": len(done_merged),
        "closed": len(closed),
        "open_prs": len(prs) - decided,
        "merge_rate": round(len(done_merged) / decided, 3) if decided else None,
        "median_hours_to_pr": _hours(to_pr),
        "median_hours_to_merge": _hours(to_merge),
        "cost_usd": round(sum(costs), 2) if costs else None,
    }


async def build(s: AsyncSession, user: User, now: datetime, days: int) -> dict:
    days = days if days in PERIODS else 30
    since = now - timedelta(days=days)
    tasks = list((await s.execute(select(Task).where(Task.created_at >= since)
                                  .order_by(Task.created_at))).scalars())
    ids = [t.id for t in tasks]
    attempts = list((await s.execute(select(TaskAttempt).where(TaskAttempt.task_id.in_(ids))))
                    .scalars()) if ids else []
    first_pr: dict[uuid.UUID, datetime] = {}
    cost: dict[uuid.UUID, float] = {}
    for a in attempts:
        if a.end_reason == "ok" and a.ended_at and (a.task_id not in first_pr or a.ended_at < first_pr[a.task_id]):
            first_pr[a.task_id] = a.ended_at
        if a.cost_usd is not None:
            cost[a.task_id] = cost.get(a.task_id, 0.0) + a.cost_usd

    by_repo: dict[str, list[Task]] = {}
    for t in tasks:
        by_repo.setdefault(t.repo, []).append(t)
    repos = sorted(({"repo": r, **_figures(ts, first_pr, cost)} for r, ts in by_repo.items()),
                   key=lambda x: (-x["tasks"], x["repo"]))

    weeks = []
    start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    for i in range(min(days // 7, 13), -1, -1):
        lo, hi = start - timedelta(weeks=i), start - timedelta(weeks=i - 1)
        weeks.append({
            "week": lo.date().isoformat(),
            "tasks": sum(lo <= t.created_at < hi for t in tasks),
            "prs": sum(lo <= d < hi for d in first_pr.values()),
            "merged": sum(1 for t in tasks if t.merged_at and lo <= t.merged_at < hi),
            "cost_usd": round(sum(a.cost_usd for a in attempts
                                  if a.cost_usd is not None and a.ended_at and lo <= a.ended_at < hi), 2),
        })

    result = {
        "days": days,
        "since": since.isoformat(),
        "totals": _figures(tasks, first_pr, cost),
        "sources": [{"source": SOURCES.get(k, k), "tasks": n}
                    for k, n in Counter(t.source for t in tasks).most_common()],
        "batches": len({t.batch_id for t in tasks if t.batch_id}),
        "automatic": {"revisions": sum(t.auto_revisions for t in tasks), "ci_fixes": sum(t.ci_fixes for t in tasks)},
        "failures": [{"reason": usage.END_REASONS.get(k or "", k or "unknown"), "code": k, "tasks": n}
                     for k, n in Counter(t.failure_reason for t in tasks
                                         if t.status == TaskStatus.FAILED).most_common()],
        "repos": repos,
        "weeks": weeks,
        "users": None,
    }
    if user.is_admin:
        by_user: dict[uuid.UUID, list[Task]] = {}
        for t in tasks:
            by_user.setdefault(t.user_id, []).append(t)
        names = {u.id: u.display_name or u.subject for u in (await s.execute(
            select(User).where(User.id.in_(list(by_user))))).scalars()} if by_user else {}
        result["users"] = sorted(({"user": names.get(uid, "?"), **_figures(ts, first_pr, cost)}
                                  for uid, ts in by_user.items()), key=lambda x: (-x["tasks"], x["user"]))
    return result
