"""Sandbox pods that die right after they start (BUILD_SPEC 9, "Early sandbox death").

Seen on k3s with gVisor: a sandbox container killed with exit 143 milliseconds after it
started, before the runner did anything. That is not the agent's fault, so the worker starts the
sandbox again (a new pod with the same task or chat state) a few times with a backoff, instead of
failing the task or the chat turn.

Only this early case is retried. Once the agent has started, a death is a real failure, handled
as before (and its partial work is kept, section 10.3).
"""

from __future__ import annotations

from taskpod.k8s.watch import PodState

MAX_RESTARTS = 2
BACKOFF_SECONDS = (10, 30)  # before restart 1, 2, ...
EARLY_SECONDS = 60  # a container that ran longer than this did not die "at start"
# The container never ran: docker's and containerd's terminated reasons for a failed start.
START_FAILURES = frozenset({"ContainerCannotRun", "StartError", "RunContainerError", "CreateContainerError"})
KILLED_EXIT_CODES = frozenset({128, 137, 143})  # runtime failure, SIGKILL, SIGTERM
# The runner's SIGTERM handler writes this summary (runner/entrypoint.sh, on_term).
SIGTERM_SUMMARY = "The runner was stopped (SIGTERM)"
# Runner steps before the agent starts (BUILD_SPEC 10.6); any other step means it started.
SETUP_STEPS = frozenset({"clone"})
STEP_MARKER = "TASKPOD_STEP "
RESTART_EVENT = "sandbox restarted"  # task_events line prefix, and the chat message's role is "restart"


def backoff(restart: int) -> int:
    """Seconds to wait before restart number `restart` (1-based)."""
    return BACKOFF_SECONDS[min(restart, len(BACKOFF_SECONDS)) - 1]


def agent_started(lines: list[str]) -> bool:
    """Whether the runner got past its setup steps, judged by its step lines."""
    for line in lines:
        if line.startswith(STEP_MARKER):
            step = line[len(STEP_MARKER):].split(" ", 1)[0]
            if step not in SETUP_STEPS:
                return True
    return False


def early_death(pod: PodState, result: str | None, summary: str | None, partial_branch: str | None,
                lines: list[str]) -> str | None:
    """Why the terminated pod counts as an early death (to be restarted), or None.

    `result`, `summary` and `partial_branch` come from the termination message (None without
    one); `lines` is the pod's log text.
    """
    if not pod.terminated:
        return None
    if pod.terminated_reason in START_FAILURES:
        return f"the container could not start ({pod.terminated_reason})"
    if agent_started(lines) or partial_branch:
        return None
    if pod.ran_seconds is not None and pod.ran_seconds > EARLY_SECONDS:
        return None
    ran = f" after {pod.ran_seconds:.0f} s" if pod.ran_seconds is not None else ""
    if result is None and pod.exit_code in KILLED_EXIT_CODES:
        return f"the pod was killed right after it started (exit code {pod.exit_code}{ran})"
    if result == "error" and (summary or "").startswith(SIGTERM_SUMMARY):
        return f"the pod was stopped (SIGTERM) before the agent started{ran}"
    return None
