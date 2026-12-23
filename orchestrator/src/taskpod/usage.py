"""Time and usage of each attempt of a task (BUILD_SPEC sections 7, 15 and 17).

One `task_attempts` row per attempt: why it started, when it was queued, got its slot, its pod
started and it ended, why it ended, and what the runner reported for it: Claude Code sessions,
turns, tokens, models and the API-equivalent cost (Claude Code's own estimate at API list prices;
on a subscription nothing is billed per token). An attempt whose pod ended without a result has
no figures (unknown); one whose runner had to estimate them is `usage_partial`.

The rows serve the task page, the task JSON, the admin summary and the Prometheus metrics, so
`max_turns` and the timeouts can be tuned from data.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from taskpod.db.models import Task, TaskAttempt
from taskpod.redact import clean_text

# Why an attempt started.
TRIGGERS = {
    "submitted": "Submitted",
    "answers": "Answered questions",
    "run_again": "Run again (fresh)",
    "continue": "Continue partial work",
    "revise": "Revise from review",
    "plan_limit_resume": "Plan limit resume",
    "timeout_resume": "Continue after time limit",
    "merge_fix": "Merge base branch",
    "unknown": "Earlier attempt",
}
# Why an attempt ended: the runner's result codes (BUILD_SPEC 10.3), and what the orchestrator
# ends an attempt with when there is no result.
END_REASONS = {
    "ok": "Finished",
    "no_changes": "No changes",
    "needs_input": "Asked questions",
    "max_turns": "Hit max turns",
    "timeout": "Hit time limit",
    "disk_limit": "Hit disk limit",
    "plan_limit": "Plan limit",
    "token_rejected": "Token rejected",
    "clone_failed": "Clone failed",
    "push_failed": "Push failed",
    "pipeline_not_installed": "Pipeline not installed",
    "merge_conflicts": "Conflicts left",
    "stopped": "Stopped by the agent",
    "error": "Runner error",
    "pod_error": "Pod ended without a result",
    "cancelled": "Cancelled",
}
WINDOW = timedelta(days=30)
HINT_SHARE = 0.10  # a limit hit in at least this share of runs gets a tuning hint
_MAX_INT = 2**62  # the token columns are 64 bits wide
_MAX_COUNT = 2**31 - 1  # the columns of sessions and turns 32


@dataclass(frozen=True)
class Usage:
    """The `usage` object of a termination message, checked."""
    sessions: int | None = None
    turns: int | None = None
    peak_turns: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_creation_tokens: int | None = None
    cost_usd: float | None = None
    models: tuple[str, ...] = ()
    partial: bool = False


def _finite(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an integer too large for a float
        return False


def _count(value: Any, limit: int = _MAX_INT) -> int | None:
    return min(max(int(value), 0), limit) if _finite(value) else None


def parse_usage(data: Any) -> Usage | None:
    """The runner's `usage` (BUILD_SPEC 10.3), or None. Unknown or malformed fields are dropped."""
    if not isinstance(data, dict):
        return None
    cost = data.get("cost_usd")
    cost = float(cost) if _finite(cost) and cost >= 0 else None
    models = data.get("models")
    models = tuple(clean_text(m)[:80] for m in models[:8] if isinstance(m, str)) if isinstance(models, list) else ()
    return Usage(
        sessions=_count(data.get("sessions"), _MAX_COUNT), turns=_count(data.get("turns"), _MAX_COUNT),
        peak_turns=_count(data.get("peak_turns"), _MAX_COUNT), input_tokens=_count(data.get("input_tokens")),
        output_tokens=_count(data.get("output_tokens")), cache_read_tokens=_count(data.get("cache_read_tokens")),
        cache_creation_tokens=_count(data.get("cache_creation_tokens")), cost_usd=cost, models=models,
        partial=data.get("partial") is True or cost is None,
    )


# Recording, called where a task moves (repo.py, worker.py, service.py)

async def _row(s: AsyncSession, task: Task, *, create: bool = True) -> TaskAttempt | None:
    row = (await s.execute(select(TaskAttempt).where(
        TaskAttempt.task_id == task.id, TaskAttempt.attempt == task.attempt))).scalar_one_or_none()
    if row is None and create:
        row = TaskAttempt(task_id=task.id, attempt=task.attempt, trigger="unknown")
        s.add(row)
    return row


async def open_attempt(s: AsyncSession, task: Task, trigger: str, at: datetime) -> None:
    """A new attempt (task created or requeued). `queued_at` is set once the task is queued."""
    row = await _row(s, task)
    row.trigger = trigger
    if task.status == "queued" and row.queued_at is None:
        row.queued_at = at


async def timeout_resumes(s: AsyncSession, task: Task) -> int:
    """Automatic continuations after the time limit since a person last started the task. A plan
    limit resume in between neither counts nor resets the count."""
    count = 0
    for trigger in (await s.execute(select(TaskAttempt.trigger).where(TaskAttempt.task_id == task.id)
                                    .order_by(TaskAttempt.attempt.desc()))).scalars():
        if trigger == "timeout_resume":
            count += 1
        elif trigger != "plan_limit_resume":
            break
    return count


async def mark_queued(s: AsyncSession, task: Task, at: datetime) -> None:
    """A held or dependent task moved from waiting to queued: its queue wait starts now."""
    row = await _row(s, task)
    if row.started_at is None:
        row.queued_at = at


async def start_attempt(s: AsyncSession, task: Task, at: datetime, max_turns: int) -> None:
    """The attempt got a slot (queued -> starting)."""
    row = await _row(s, task)
    if row.queued_at is None:
        row.queued_at = at
    row.started_at = row.started_at or at
    row.max_turns = max_turns


async def pod_started(s: AsyncSession, task: Task, at: datetime) -> None:
    row = await _row(s, task)
    row.pod_started_at = row.pod_started_at or at


async def end_attempt(s: AsyncSession, task: Task, reason: str, at: datetime, usage: Usage | None = None,
                      pod_started_at: datetime | None = None) -> TaskAttempt | None:
    """Ends the current attempt once; later calls (e.g. the PR step after `ok`) change nothing."""
    from taskpod import metrics

    row = await _row(s, task)
    if row.ended_at is not None:
        return None
    row.ended_at = at
    row.end_reason = reason
    if pod_started_at and row.pod_started_at is None:
        row.pod_started_at = pod_started_at
    if usage is not None:
        for field in ("sessions", "turns", "peak_turns", "input_tokens", "output_tokens", "cache_read_tokens",
                      "cache_creation_tokens", "cost_usd"):
            setattr(row, field, getattr(usage, field))
        row.models = ",".join(usage.models) or None
        row.usage_partial = usage.partial
    metrics.observe_attempt(task.pipeline, row)
    return row


# Reading

def run_seconds(row: TaskAttempt) -> float | None:
    """Pod start (or, without one, the slot) to the end of the attempt."""
    begin = row.pod_started_at or row.started_at
    if begin is None or row.ended_at is None:
        return None
    return max((row.ended_at - begin).total_seconds(), 0.0)


def queue_seconds(row: TaskAttempt) -> float | None:
    if row.queued_at is None or row.started_at is None:
        return None
    return max((row.started_at - row.queued_at).total_seconds(), 0.0)


def tokens(row: TaskAttempt) -> int | None:
    parts = (row.input_tokens, row.output_tokens, row.cache_read_tokens, row.cache_creation_tokens)
    return None if all(p is None for p in parts) else sum(p or 0 for p in parts)


def attempt_json(row: TaskAttempt, now: datetime | None = None) -> dict:
    running = row.ended_at is None and now is not None and (row.pod_started_at or row.started_at)
    seconds = run_seconds(row)
    if running:
        seconds = max((now - (row.pod_started_at or row.started_at)).total_seconds(), 0.0)
    return {
        "attempt": row.attempt,
        "trigger": row.trigger,
        "queued_at": row.queued_at.isoformat() if row.queued_at else None,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "pod_started_at": row.pod_started_at.isoformat() if row.pod_started_at else None,
        "ended_at": row.ended_at.isoformat() if row.ended_at else None,
        "end_reason": row.end_reason,
        "queue_seconds": _round(queue_seconds(row)),
        "run_seconds": _round(seconds),
        "max_turns": row.max_turns,
        "sessions": row.sessions,
        "turns": row.turns,
        "peak_turns": row.peak_turns,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "cache_read_tokens": row.cache_read_tokens,
        "cache_creation_tokens": row.cache_creation_tokens,
        "api_equivalent_cost_usd": row.cost_usd,
        "models": row.models.split(",") if row.models else [],
        "usage_partial": row.usage_partial,
        # Ended without figures from the runner (pod killed, never started): unknown, not zero.
        "usage_known": row.turns is not None,
    }


def _round(value: float | None) -> int | None:
    return None if value is None else int(round(value))


def totals(rows: list[TaskAttempt]) -> dict:
    """Sums over a task's attempts. Unknown figures count as missing; `complete` says if any were."""
    def total(values):
        known = [v for v in values if v is not None]
        return sum(known) if known else None
    ran = [r for r in rows if r.started_at is not None]
    return {
        "attempts": len(rows),
        "run_seconds": _round(total(run_seconds(r) for r in ran)),
        "queue_seconds": _round(total(queue_seconds(r) for r in ran)),
        "turns": total(r.turns for r in ran),
        "tokens": total(tokens(r) for r in ran),
        "input_tokens": total(r.input_tokens for r in ran),
        "output_tokens": total(r.output_tokens for r in ran),
        "cache_read_tokens": total(r.cache_read_tokens for r in ran),
        "cache_creation_tokens": total(r.cache_creation_tokens for r in ran),
        "api_equivalent_cost_usd": (round(c, 4) if (c := total(r.cost_usd for r in ran)) is not None else None),
        "complete": all(r.turns is not None and not r.usage_partial for r in ran if r.ended_at is not None),
    }


async def attempts_of(s: AsyncSession, task_id: uuid.UUID) -> list[TaskAttempt]:
    return list((await s.execute(select(TaskAttempt).where(TaskAttempt.task_id == task_id)
                                 .order_by(TaskAttempt.attempt))).scalars())


async def task_usage(s: AsyncSession, task: Task, now: datetime) -> dict:
    """The `usage` block of the task JSON and the task page."""
    rows = await attempts_of(s, task.id)
    return {"totals": totals(rows), "attempts": [attempt_json(r, now) for r in rows]}


async def list_figures(s: AsyncSession, task_ids: list[uuid.UUID]) -> dict[uuid.UUID, dict]:
    """Run time and turns per task, summed over its attempts, for the task list."""
    if not task_ids:
        return {}
    rows = (await s.execute(select(TaskAttempt).where(TaskAttempt.task_id.in_(task_ids)))).scalars()
    by_task: dict[uuid.UUID, list[TaskAttempt]] = {}
    for row in rows:
        by_task.setdefault(row.task_id, []).append(row)
    result = {}
    for task_id, attempts in by_task.items():
        t = totals(attempts)
        if t["run_seconds"] is not None or t["turns"] is not None:
            result[task_id] = t
    return result


# Admin summary (BUILD_SPEC 15) and tuning hints

def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile; None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(math.ceil(p / 100 * len(ordered)), 1)
    return ordered[rank - 1]


async def summary(s: AsyncSession, now: datetime, settings) -> list[dict]:
    """Attempts that ran and ended in the last 30 days, per pipeline."""
    rows = (await s.execute(
        select(TaskAttempt, Task.pipeline).join(Task, Task.id == TaskAttempt.task_id)
        .where(TaskAttempt.ended_at >= now - WINDOW, TaskAttempt.started_at.is_not(None)))).all()
    by_pipeline: dict[str, list[TaskAttempt]] = {}
    for row, pipeline in rows:
        by_pipeline.setdefault(pipeline, []).append(row)
    result = []
    for pipeline, attempts in sorted(by_pipeline.items()):
        durations = [d for d in (run_seconds(r) for r in attempts) if d is not None]
        turns = [r.turns for r in attempts if r.turns is not None]
        costs = [r.cost_usd for r in attempts if r.cost_usd is not None]
        n = len(attempts)
        max_turns_hits = sum(r.end_reason == "max_turns" for r in attempts)
        timeouts = sum(r.end_reason == "timeout" for r in attempts)
        item = {
            "pipeline": pipeline,
            "tasks": len({r.task_id for r in attempts}),
            "runs": n,
            "median_seconds": percentile(durations, 50),
            "p90_seconds": percentile(durations, 90),
            "median_turns": percentile(turns, 50),
            "p90_turns": percentile(turns, 90),
            "max_turns_share": max_turns_hits / n,
            "timeout_share": timeouts / n,
            "cost_usd": round(sum(costs), 2) if costs else None,
            "unknown_usage": n - len(turns),
            "max_turns": settings.max_turns,
            "timeout_seconds": settings.timeout_for(pipeline),
        }
        item["hints"] = hints(item)
        result.append(item)
    return result


def _pct(share: float) -> str:
    return f"{share * 100:.0f}%"


def hints(item: dict) -> list[str]:
    """Short tuning hints from one pipeline's summary."""
    out = []
    name, runs = item["pipeline"], item["runs"]
    if item["max_turns_share"] >= HINT_SHARE:
        out.append(f"{_pct(item['max_turns_share'])} of {name} runs hit max_turns ({item['max_turns']}): "
                   "raise TASKPOD_MAX_TURNS, or split such tasks.")
    if item["timeout_share"] >= HINT_SHARE:
        out.append(f"{_pct(item['timeout_share'])} of {name} runs hit the time limit "
                   f"({format_duration(item['timeout_seconds'])}): raise the {name} timeout, or split such tasks.")
    p90_turns, p90_seconds = item["p90_turns"], item["p90_seconds"]
    if runs >= 10 and not item["max_turns_share"] and p90_turns is not None and p90_turns < item["max_turns"] / 2:
        out.append(f"No {name} run hit max_turns; 90% used at most {p90_turns} of {item['max_turns']} turns.")
    if runs >= 10 and not item["timeout_share"] and p90_seconds is not None \
            and p90_seconds < item["timeout_seconds"] / 2:
        out.append(f"No {name} run hit the time limit; 90% took at most {format_duration(p90_seconds)} "
                   f"of {format_duration(item['timeout_seconds'])}.")
    return out


# Formatting for the pages

def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "–"
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m {seconds % 60:02d}s" if minutes < 10 else f"{minutes}m"
    return f"{minutes // 60}h {minutes % 60:02d}m"


def format_tokens(value: int | None) -> str:
    if value is None:
        return "–"
    if value < 1000:
        return str(value)
    if value < 1_000_000:
        return f"{value / 1000:.1f}k".replace(".0k", "k")
    return f"{value / 1_000_000:.1f}M".replace(".0M", "M")


def format_cost(value: float | None) -> str:
    if value is None:
        return "–"
    return f"${value:,.2f}" if value >= 0.01 or value == 0 else "<$0.01"
