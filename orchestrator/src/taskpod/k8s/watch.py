"""Job and Pod state as the reconcile loop needs it, decoupled from the client objects."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from taskpod.k8s.jobs import ANNOTATION_TIME_LIMIT
from taskpod.redact import clean_text


@dataclass(frozen=True)
class JobState:
    name: str
    uid: str
    failed_reason: str | None = None  # e.g. "DeadlineExceeded", "BackoffLimitExceeded"
    succeeded: bool = False
    failed_at: datetime | None = None  # when it got its failed_reason
    started_at: datetime | None = None  # when the Job controller took it up: its deadline counts from here
    deadline_seconds: int | None = None  # spec.activeDeadlineSeconds
    time_limit_seconds: int | None = None  # from the container's start; None: a Job of an older release


@dataclass(frozen=True)
class PodState:
    name: str
    phase: str  # Pending, Running, Succeeded, Failed, Unknown
    started: bool = False
    terminated: bool = False
    exit_code: int | None = None
    termination_message: str | None = None
    terminated_reason: str | None = None  # e.g. "Error", "OOMKilled"
    waiting_reason: str | None = None  # e.g. "ImagePullBackOff", "CreateContainerConfigError"
    ran_seconds: float | None = None  # terminated: how long the container ran, if Kubernetes says
    started_at: datetime | None = None  # when the runner container started
    finished_at: datetime | None = None  # when it terminated
    # Pod-level status.reason and status.message, e.g. "Evicted" and "The node was low on resource:
    # ephemeral-storage." Set when the kubelet ended the whole pod, not just the container.
    reason: str | None = None
    message: str | None = None
    created_at: datetime | None = None
    pending_message: str | None = None  # not scheduled: the scheduler's message; waiting_reason has its reason

    def pod_note(self) -> str:
        """" Pod <reason>: <message>." for failure details, "" when Kubernetes gave no reason."""
        if not self.reason:
            return ""
        message = (self.message or "").strip().rstrip(".")
        return f" Pod {self.reason}" + (f": {message}." if message else ".")


@dataclass(frozen=True)
class LogLine:
    at: datetime
    text: str


def job_state_from(obj) -> JobState:
    failed_reason = failed_at = None
    succeeded = False
    for cond in (obj.status.conditions or []) if obj.status else []:
        if cond.status != "True":
            continue
        if cond.type == "Failed":
            failed_reason = cond.reason or "Failed"
            failed_at = getattr(cond, "last_transition_time", None)
        elif cond.type == "Complete":
            succeeded = True
    limit = (obj.metadata.annotations or {}).get(ANNOTATION_TIME_LIMIT, "")
    return JobState(name=obj.metadata.name, uid=obj.metadata.uid, failed_reason=failed_reason,
                    succeeded=succeeded, failed_at=failed_at,
                    started_at=(obj.status.start_time if obj.status else None) or obj.metadata.creation_timestamp,
                    deadline_seconds=obj.spec.active_deadline_seconds,
                    time_limit_seconds=int(limit) if limit.isdigit() else None)


def pod_state_from(obj, container: str) -> PodState:
    status = obj.status
    pod = {"reason": getattr(status, "reason", None) or None, "message": getattr(status, "message", None) or None,
           "created_at": getattr(obj.metadata, "creation_timestamp", None)}
    for cs in status.container_statuses or []:
        if cs.name != container:
            continue
        state = cs.state
        if state and state.terminated:
            t = state.terminated
            ran = None
            if t.started_at is not None and t.finished_at is not None:
                ran = max((t.finished_at - t.started_at).total_seconds(), 0.0)
            return PodState(
                name=obj.metadata.name, phase=status.phase, started=True, terminated=True,
                exit_code=t.exit_code, termination_message=t.message, terminated_reason=t.reason,
                ran_seconds=ran,
                started_at=t.started_at, finished_at=t.finished_at, **pod,
            )
        if state and state.running:
            return PodState(name=obj.metadata.name, phase=status.phase, started=True,
                            started_at=state.running.started_at, **pod)
        if state and state.waiting:
            return PodState(name=obj.metadata.name, phase=status.phase, waiting_reason=state.waiting.reason,
                            **pod)
    for cond in getattr(status, "conditions", None) or []:
        if cond.type == "PodScheduled" and cond.status == "False":
            return PodState(name=obj.metadata.name, phase=status.phase or "Pending",
                            waiting_reason=cond.reason or "Unschedulable", pending_message=cond.message, **pod)
    return PodState(name=obj.metadata.name, phase=status.phase or "Pending", **pod)


def parse_log(raw: str) -> list[LogLine]:
    """Parse `kubectl logs --timestamps` style output: `<RFC3339Nano> <text>` per line.

    Only a line feed ends a line, as for Kubernetes: a carriage return, U+2028 or another separator
    inside the text must not start a line with a time of the sandbox's choice."""
    lines = []
    for row in raw.split("\n"):
        row = row.removesuffix("\r")
        stamp, _, text = row.partition(" ")
        try:
            at = _parse_rfc3339(stamp)
        except ValueError:
            continue
        lines.append(LogLine(at=at, text=clean_text(text.rstrip("\r"))))
    return lines


def _parse_rfc3339(stamp: str) -> datetime:
    # Kubernetes uses nanoseconds; Python keeps microseconds.
    if stamp.endswith("Z"):
        stamp = stamp[:-1] + "+00:00"
    main, _, rest = stamp.partition(".")
    if rest:
        frac, sign, tz = rest.partition("+") if "+" in rest else rest.partition("-")
        stamp = f"{main}.{frac[:6].ljust(6, '0')}{sign}{tz}"
    return datetime.fromisoformat(stamp)
