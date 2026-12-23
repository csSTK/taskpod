"""Wave and sub-agent progress of a wavework run, for the task page (BUILD_SPEC 10.6).

The runner prints `TASKPOD_WAVEWORK <json>` lines (runner/waves.jq, runner/wavework.sh): the epic
and its child beads before and after `next-task`, and, from the session's stream, each sub-agent
call and its result, each child commit, bead closes and blocks, and the push. They are stored as
ordinary events, so the view survives the pod. This module derives the view from them: waves,
the beads in each wave with their sub-agents, states and durations, and an estimate of the waves
still to come.

wavework itself has no machine-readable run log in a pod (its dashboard is off), so the waves are
inferred the way `next-task` runs them: an implementer for a child that is in no wave yet starts a
new wave once every child of the current wave is committed, blocked or failed.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from taskpod.db.models import Task, TaskEvent, TaskStatus
from taskpod.redact import clean_text

log = logging.getLogger("taskpod.wavework")

MARKER = "TASKPOD_WAVEWORK "
ATTEMPT = re.compile(r"^starting attempt (\d+)")
# While the task is in one of these, an agent without a result is still running.
LIVE = (TaskStatus.STARTING, TaskStatus.RUNNING)

BEAD_TEXT = {"queued": "Not started", "running": "Implementing", "review": "In review", "done": "Committed",
             "closed": "Done", "blocked": "Blocked", "failed": "Failed", "stopped": "Stopped"}
AGENT_TEXT = {"running": "Running", "done": "Done", "blocked": "Blocked", "failed": "Failed", "stopped": "Stopped"}
WAVE_TEXT = {"running": "Running", "done": "Done", "blocked": "Blocked", "failed": "Failed", "stopped": "Stopped"}
ROLE_TEXT = {"implement": "Implementer", "review": "Reviewer", "other": "Sub-agent"}
# Status -> icon kind of _macros.html.
ICON = {"queued": "queued", "running": "running", "review": "running", "done": "done", "closed": "done",
        "blocked": "failed", "failed": "failed", "stopped": "cancelled"}


@dataclass
class Agent:
    id: str
    ev: int
    desc: str
    role: str
    type: str | None
    bead: str | None
    start: datetime
    end: datetime | None = None
    status: str = "running"
    agent_id: str | None = None


@dataclass
class Bead:
    id: str
    title: str = ""
    bd_status: str | None = None
    first_bd_status: str | None = None
    deps: list[str] = field(default_factory=list)
    wave: int | None = None
    agents: list[Agent] = field(default_factory=list)
    committed: datetime | None = None
    closed: datetime | None = None
    blocked: datetime | None = None


def parse(line: str) -> dict | None:
    """The JSON of one `TASKPOD_WAVEWORK` line, or None."""
    if not line.startswith(MARKER):
        return None
    try:
        data = json.loads(line[len(MARKER):])
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("k"), str) else None


def is_progress_event(stage: str, line: str) -> bool:
    """Events that change the view: progress lines and the start of an attempt."""
    return (stage == "runner" and line.startswith(MARKER)) or (stage == "orchestrator" and bool(ATTEMPT.match(line)))


def _id_key(bead_id: str):
    """Natural order of child ids: e2e-x1.2 before e2e-x1.10."""
    return [int(p) if p.isdecimal() else p for p in re.split(r"(\d+)", bead_id)]


def _str(value: Any, limit: int = 200) -> str | None:
    return (clean_text(str(value))[:limit] or None) if isinstance(value, (str, int)) else None


class _Run:
    """Replays the progress lines of one attempt."""

    def __init__(self) -> None:
        self.epic: dict | None = None
        self.beads: dict[str, Bead] = {}
        self.agents: dict[str, Agent] = {}
        self.by_agent_id: dict[str, Agent] = {}
        self.by_call: dict[str, Agent] = {}  # SendMessage call id -> the agent it resumed
        self.waves: list[list[str]] = []
        self.pushed: datetime | None = None
        self.last_at: datetime | None = None

    def bead(self, bead_id: str) -> Bead:
        if bead_id not in self.beads:
            self.beads[bead_id] = Bead(id=bead_id)
        return self.beads[bead_id]

    def settled(self, b: Bead) -> bool:
        if b.committed or b.closed or b.blocked or b.bd_status == "closed":
            return True
        impl = [a for a in b.agents if a.role == "implement"]
        return bool(impl) and impl[-1].status in ("blocked", "failed")

    def apply(self, ev: int, at: datetime, d: dict) -> None:
        self.last_at = at
        k = d["k"]
        if k == "epic" and _str(d.get("id")):
            self.epic = {"id": _str(d["id"]), "title": _str(d.get("title")) or ""}
        elif k == "bead" and _str(d.get("id")):
            b = self.bead(_str(d["id"]))
            b.title = _str(d.get("title")) or b.title
            b.bd_status = _str(d.get("status"))
            if b.first_bd_status is None:
                b.first_bd_status = b.bd_status
            deps = d.get("deps")
            if isinstance(deps, list):
                b.deps = [x for x in (_str(v) for v in deps) if x]
        elif k == "agent" and _str(d.get("id")):
            role = _str(d.get("role"))
            role = role if role in ROLE_TEXT else "other"
            bead_id = _str(d.get("bead"))
            a = Agent(id=_str(d["id"]), ev=ev, desc=_str(d.get("desc")) or "", role=role,
                      type=_str(d.get("type")), bead=bead_id, start=at)
            self.agents[a.id] = a
            if bead_id and (self.epic is None or bead_id != self.epic["id"]):
                b = self.bead(bead_id)
                if role == "implement" and b.wave is None:
                    if not self.waves or all(self.settled(self.beads[x]) for x in self.waves[-1]):
                        self.waves.append([])
                    self.waves[-1].append(b.id)
                    b.wave = len(self.waves)
                b.agents.append(a)
            else:
                a.bead = None
        elif k == "agent_end":
            call = _str(d.get("id"))
            agent_id = _str(d.get("agent"))
            a = self.agents.get(call) or self.by_call.get(call) or self.by_agent_id.get(agent_id or "")
            if a is None:
                return
            if agent_id:
                a.agent_id = agent_id
                self.by_agent_id[agent_id] = a
            status = d.get("status")
            if status in ("done", "blocked", "failed", "stopped"):
                a.status, a.end = status, at
        elif k == "resume":
            a = self.by_agent_id.get(_str(d.get("agent")) or "")
            if a is not None:
                a.status, a.end = "running", None
                if _str(d.get("id")):
                    self.by_call[_str(d["id"])] = a
        elif k == "commit" and isinstance(d.get("beads"), list):
            for bead_id in filter(None, (_str(v) for v in d["beads"])):
                b = self.bead(bead_id)
                b.committed = b.committed or at
        elif k == "bead_status" and isinstance(d.get("beads"), list):
            for bead_id in filter(None, (_str(v) for v in d["beads"])):
                b = self.bead(bead_id)
                if d.get("status") == "closed":
                    b.closed = b.closed or at
                elif d.get("status") == "blocked":
                    b.blocked = b.blocked or at
        elif k == "push":
            self.pushed = at


def _seconds(start: datetime | None, end: datetime | None) -> float | None:
    return (end - start).total_seconds() if start and end else None


def _agent_view(a: Agent, live: bool) -> dict:
    status = a.status if a.status != "running" or live else "stopped"
    return {"id": a.id, "ev": a.ev, "desc": a.desc, "role": a.role, "role_text": ROLE_TEXT[a.role], "type": a.type,
            "status": status, "status_text": AGENT_TEXT[status], "icon": ICON[status],
            "start": a.start.isoformat(), "seconds": _seconds(a.start, a.end),
            "running": status == "running"}


def _bead_state(b: Bead, live: bool) -> str:
    if b.closed or b.bd_status == "closed":
        return "closed"
    if b.committed:
        return "done"
    if b.blocked or b.bd_status == "blocked":
        return "blocked"
    impl = [a for a in b.agents if a.role == "implement"]
    if not impl:
        return "queued"
    last = impl[-1].status
    if last == "running" or any(a.status == "running" for a in b.agents):
        return "running" if last == "running" and live else ("review" if live else "stopped")
    if last in ("blocked", "failed", "stopped"):
        return last
    return "review" if live else "stopped"


def _bead_end(b: Bead) -> datetime | None:
    ends = [t for t in (b.closed, b.committed, b.blocked) if t]
    if ends:
        return min(ends)
    done = [a.end for a in b.agents if a.end]
    return max(done) if done and all(a.end for a in b.agents) else None


def _remaining_waves(beads: list[Bead]) -> int:
    """How many more waves the beads not started yet need at least, by their blocking dependencies."""
    todo = {b.id: b for b in beads}
    memo: dict[str, int] = {}

    def level(bead_id: str, seen: frozenset) -> int:
        if bead_id in memo:
            return memo[bead_id]
        deps = [d for d in todo[bead_id].deps if d in todo and d not in seen]
        memo[bead_id] = 1 + max((level(d, seen | {bead_id}) for d in deps), default=0)
        return memo[bead_id]

    return max((level(b, frozenset()) for b in todo), default=0)


def derive(events: list[tuple[int, datetime, str, str]], task_status: str) -> dict | None:
    """The view for the latest attempt with progress lines, from (id, at, stage, line) events in
    order. None when there is nothing to show yet."""
    attempts: dict[int, list[tuple[int, datetime, dict]]] = {}
    attempt = latest = 1
    for ev, at, stage, line in events:
        started = ATTEMPT.match(line) if stage == "orchestrator" else None
        if started:
            attempt = latest = int(started.group(1))
            continue
        data = parse(line) if stage == "runner" else None
        if data is not None:
            attempts.setdefault(attempt, []).append((ev, at, data))
    if not attempts:
        return None
    shown = max(attempts)
    run = _Run()
    for ev, at, data in attempts[shown]:
        run.apply(ev, at, data)
    if not run.beads and not run.agents:
        return None
    live = shown == latest and task_status in LIVE

    def bead_view(b: Bead) -> dict:
        state = _bead_state(b, live)
        first = next((a for a in b.agents if a.role == "implement"), b.agents[0] if b.agents else None)
        start = first.start if first else None
        return {"id": b.id, "title": b.title, "status": state, "status_text": BEAD_TEXT[state], "icon": ICON[state],
                "ev": first.ev if first else None, "start": start.isoformat() if start else None,
                "seconds": _seconds(start, _bead_end(b)), "running": state in ("running", "review"),
                "agents": [_agent_view(a, live) for a in b.agents]}

    waves = []
    for n, ids in enumerate(run.waves, start=1):
        beads = [bead_view(run.beads[i]) for i in ids]
        states = {b["status"] for b in beads}
        if states <= {"done", "closed"}:
            status = "done"
        elif states & {"running", "review"}:
            status = "running"
        elif "failed" in states:
            status = "failed"
        elif "blocked" in states and states <= {"done", "closed", "blocked"}:
            status = "blocked"
        else:
            status = "stopped"
        starts = [run.beads[i].agents[0].start for i in ids if run.beads[i].agents]
        ends = [_bead_end(run.beads[i]) for i in ids]
        end = max(ends) if ends and all(ends) and status != "running" else None
        start = min(starts) if starts else None
        waves.append({"n": n, "status": status, "status_text": WAVE_TEXT[status], "icon": ICON[status],
                      "beads": beads, "ev": beads[0]["ev"] if beads else None,
                      "commits": sum(1 for i in ids if run.beads[i].committed),
                      "start": start.isoformat() if start else None, "seconds": _seconds(start, end),
                      "running": status == "running"})

    epic_id = run.epic["id"] if run.epic else None
    children = [b for b in run.beads.values() if b.id != epic_id]
    earlier = [b for b in children if b.wave is None and b.first_bd_status == "closed"]
    pending = sorted((b for b in children if b.wave is None and b not in earlier), key=lambda b: _id_key(b.id))
    unfinished = [b for b in pending if _bead_state(b, live) not in ("done", "closed")]
    estimate = len(waves) + _remaining_waves(unfinished)
    done = sum(1 for b in children if _bead_state(b, live) in ("done", "closed"))
    others = [_agent_view(a, live) for a in run.agents.values() if a.bead is None]
    return {
        "epic": run.epic,
        "attempt": shown,
        "live": live,
        "waves": waves,
        "current_wave": len(waves),
        "total_waves": max(estimate, len(waves)),
        "estimated": bool(unfinished),
        "pending": [bead_view(b) for b in pending],
        "earlier": [bead_view(b) for b in sorted(earlier, key=lambda b: _id_key(b.id))],
        "others": others,
        "done": done,
        "total": len(children),
        "pushed": run.pushed.isoformat() if run.pushed else None,
    }


def headline(p: dict) -> str:
    """`Wave 2 of ~3 · 5/9 beads done`."""
    total = p["total_waves"]
    of = f"{'~' if p['estimated'] else ''}{total}"
    if p["current_wave"] == 0:
        waves = f"Not started, ~{total} wave{'s' if total != 1 else ''}" if total else "Not started"
    elif p["live"]:
        waves = f"Wave {p['current_wave']} of {of}"
    else:
        waves = f"{p['current_wave']} wave{'s' if p['current_wave'] != 1 else ''}" \
            + (f" of {of}" if p["estimated"] else "")
    return f"{waves} · {p['done']}/{p['total']} beads done"


def duration(seconds: float | None) -> str:
    """Like the steps view: 45s, 3m 5s, 1h 2m."""
    if seconds is None or seconds < 0:
        return ""
    s = round(seconds)
    if s < 60:
        return f"{s}s"
    m = s // 60
    return f"{m}m {s % 60}s" if m < 60 else f"{m // 60}h {m % 60}m"


async def load(session: AsyncSession, task: Task) -> dict | None:
    """The view of a wavework task from its stored events; None for other pipelines."""
    if task.pipeline != "wavework":
        return None
    rows = await session.execute(
        select(TaskEvent.id, TaskEvent.at, TaskEvent.stage, TaskEvent.line)
        .where(TaskEvent.task_id == task.id, or_(
            and_(TaskEvent.stage == "runner", TaskEvent.line.startswith(MARKER)),
            and_(TaskEvent.stage == "orchestrator", TaskEvent.line.startswith("starting attempt "))))
        .order_by(TaskEvent.id))
    try:
        return derive([tuple(r) for r in rows.all()], task.status)
    except Exception:  # the lines come from the sandbox: without the panel the page still works
        log.exception("wavework progress could not be read", extra={"task_id": str(task.id)})
        return None


def render(progress: dict | None) -> str:
    """The panel's HTML (templates/_waves.html), for the page and for live updates."""
    from taskpod.ui.routes import templates  # the page's Jinja environment, filters included

    return templates.env.get_template("_waves.html").render(waves=progress)
