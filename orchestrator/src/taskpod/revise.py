"""Revising a done task from its pull request's review (BUILD_SPEC 9, "Revise").

The submitter asks for a revision on the task page or through the API. The orchestrator reads
the review feedback through the GitHub App at that moment, and the next attempt of the same
task continues the PR branch with a prompt built here. When it finishes, the new commits are on
the PR already, and the orchestrator adds one comment to the PR (also built here).
"""

from __future__ import annotations

from taskpod.db.models import Task, User
from taskpod.git.base import REVISION_MARKER, Feedback

STAGE = "revision"  # task_events stage of a revision request; its line is the prompt section
MAX_ITEM_CHARS = 5_000
MAX_FEEDBACK_CHARS = 60_000
MAX_INSTRUCTIONS_CHARS = 20_000
COMMAND = "/taskpod revise"  # a comment that starts with this asks for a revision (taskpod.prwatch)


def is_command(f: Feedback) -> bool:
    return (f.body or "").strip().lower().startswith(COMMAND)


def _quote(text: str, limit: int = MAX_ITEM_CHARS) -> list[str]:
    text = text.strip()
    if len(text) > limit:
        text = text[:limit] + " […]"
    return ["> " + line if line else ">" for line in text.splitlines()] or [">"]


def _when(f: Feedback) -> str:
    return f.at.strftime("%Y-%m-%d %H:%M UTC")


def format_feedback(feedback: list[Feedback]) -> list[str]:
    """Markdown sections for each kind of feedback, oldest first, cut at MAX_FEEDBACK_CHARS."""
    sections = (
        ("command", f"Requests for this revision (`{COMMAND}`)"),
        ("review", "Review summaries"),
        ("review_comment", "Review comments on the code"),
        ("comment", "Conversation comments"),
    )
    lines: list[str] = []
    size, dropped = 0, 0
    for kind, heading in sections:
        items = [f for f in feedback if ("command" if is_command(f) else f.kind) == kind]
        if not items:
            continue
        lines += ["", f"### {heading}"]
        for f in items:
            if f.kind == "review":
                state = (f.state or "commented").replace("_", " ")
                head = f"**{f.author}** ({state}, {_when(f)}):"
            elif f.kind == "review_comment":
                where = f"`{f.path}`" + (f" line {f.line}" if f.line else "")
                outdated = (" — outdated: the code has changed since this comment, check whether it still applies"
                            if f.outdated else "")
                head = f"{where}, **{f.author}** ({_when(f)}){outdated}:"
            else:
                head = f"**{f.author}** ({_when(f)}):"
            item = ["", head, *_quote(f.body or "(no text)",
                                      MAX_INSTRUCTIONS_CHARS if kind == "command" else MAX_ITEM_CHARS)]
            cost = sum(len(x) + 1 for x in item)
            if size + cost > MAX_FEEDBACK_CHARS:
                dropped += 1
                continue
            size += cost
            lines += item
    if dropped:
        lines += ["", f"({dropped} more item{'s were' if dropped != 1 else ' was'} left out because the "
                      "feedback is too long.)"]
    return lines


def revision_section(task: Task, feedback: list[Feedback], instructions: str, *, first: bool,
                     checks: str = "") -> str:
    """The part of the prompt that asks for the revision. Stored as a `revision` event. Only
    `instructions` are the submitter's own words; `checks` is prwatch.ci_section."""
    lines = [
        "## Revision requested",
        "",
        f"This task already produced a pull request: {task.pr_url}",
        f"You are on its branch `{task.work_branch}`, which holds the earlier work. Address the review "
        "feedback below with changes on top of it. Do not undo the earlier work unless the feedback asks "
        "for that. Your changes are committed and pushed to the same pull request for you.",
    ]
    if feedback:
        scope = "since the last revision" if not first else "so far"
        lines += ["", f"Feedback on the pull request {scope}, oldest first. Each item is quoted as written."]
        lines += format_feedback(feedback)
    elif not checks:
        lines += ["", "There is no new review feedback on the pull request; follow the instructions below."]
    if checks:
        lines += ["", checks]
    instructions = instructions.strip()
    if instructions:
        lines += ["", "### Instructions from the submitter", "", instructions]
    lines += ["", "In your final summary, say for each piece of feedback what you changed, or why you changed nothing."]
    return "\n".join(lines) + "\n"


def compose(prompt: str, revision: str | None) -> str:
    """The prompt of an attempt: the task prompt (with its clarifications), then the revision."""
    if not revision:
        return prompt
    return prompt.rstrip() + "\n\n" + revision


def comment_marker(task: Task) -> str:
    return f"{REVISION_MARKER} task={task.id} attempt={task.attempt} -->"


def comment_body(task: Task, user: User, heading: str | None = None, *, unchanged: bool = False) -> str:
    """The PR comment a finished revision (or merge fix) adds. Starts with the marker so it is
    never fed back."""
    who = user.display_name or user.subject
    summary = (task.summary or "").strip() or "_No summary was returned by the session._"
    commit = f" Head is now `{task.commit_sha[:12]}`." if task.commit_sha else ""
    if unchanged:
        commit = " It made no new commits."
    return (
        f"{comment_marker(task)}\n"
        f"{heading or '**Taskpod revision**'} (attempt {task.attempt}), requested by {who}.{commit}\n\n"
        f"{summary}\n\n---\n\n"
        f"Taskpod task `{task.id}` · pipeline `{task.pipeline}`\n\n"
        "This change was produced by an automated Claude Code session and needs human review."
    )
