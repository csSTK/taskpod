"""Scoping chats (BUILD_SPEC 15.1): talk with an agent about the next task before it exists.

Each agent turn is one short Job, run like a task with pipeline `scope`: it clones the base
branch with a read-only Git token, gets the whole conversation and the current draft as its
prompt, and ends its final message with one line

    TASKPOD_SCOPE {"reply": "...", "options": [...], "draft": {...}}

The orchestrator stores the reply as a chat message and replaces the draft. No state lives in
the sandbox between turns.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass

from taskpod import attachments
from taskpod.questions import MAX_LABEL, MAX_TEXT
from taskpod.redact import clean_text

MARKER = "TASKPOD_SCOPE "
MAX_ITEMS = 12
MAX_TASK_TEXT = 20_000
MAX_MESSAGE = 10_000
DRAFT_LISTS = ("scope", "out_of_scope", "decisions", "open_questions")


@dataclass(frozen=True)
class ScopeRun:
    """What the Job code needs from a task, for one agent turn of a scoping chat."""
    id: uuid.UUID
    user_id: uuid.UUID
    repo: str
    base_branch: str
    attempt: int
    pipeline: str = "scope"
    title: str = "Scoping chat"

    @property
    def short_id(self) -> str:
        return self.id.hex[:8]

    @property
    def work_branch(self) -> str:
        # Never pushed: the turn's Git token can only read. The runner needs a value.
        return f"scope/{self.short_id}"


def _text(value: object, limit: int = MAX_TEXT) -> str:
    if value is None or isinstance(value, (dict, list)):
        return ""
    return clean_text(str(value)).strip()[:limit]


def _list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [t for t in (_text(v) for v in value[:MAX_ITEMS]) if t]


def normalize_draft(raw: object) -> dict:
    """A draft as the page shows it. Lenient: unknown keys are dropped, wrong types emptied."""
    d = raw if isinstance(raw, dict) else {}
    draft = {"title": _text(d.get("title"), MAX_LABEL), "summary": _text(d.get("summary"))}
    for key in DRAFT_LISTS:
        draft[key] = _list(d.get(key))
    draft["task_text"] = _text(d.get("task_text"), MAX_TASK_TEXT)
    return draft


def load_draft(stored: str | None) -> dict:
    try:
        return normalize_draft(json.loads(stored)) if stored else normalize_draft(None)
    except json.JSONDecodeError:
        return normalize_draft(None)


def normalize_options(raw: object) -> list[dict]:
    options: list[dict] = []
    for item in (raw if isinstance(raw, list) else [])[:6]:
        label = _text(item.get("label") if isinstance(item, dict) else item, MAX_LABEL)
        if label and all(o["label"] != label for o in options):
            rec = isinstance(item, dict) and item.get("recommended") is True and not any(o["recommended"] for o in options)
            options.append({"label": label, "recommended": rec})
    return options


@dataclass(frozen=True)
class AgentTurn:
    reply: str
    options: list[dict]
    draft: dict | None  # None: the agent sent no draft; keep the old one


def parse_turn(lines: list[str], summary: str | None) -> AgentTurn:
    """The agent's answer from the pod log (last marker line), else its plain final message."""
    for line in reversed(lines):
        if line.startswith(MARKER):
            try:
                data = json.loads(line[len(MARKER):])
            except (ValueError, RecursionError):
                break
            if isinstance(data, dict):
                reply = _text(data.get("reply"), MAX_MESSAGE) or "(no reply text)"
                draft = normalize_draft(data["draft"]) if isinstance(data.get("draft"), dict) else None
                return AgentTurn(reply, normalize_options(data.get("options")), draft)
            break
    text = clean_text(summary or "").strip()
    # A summary still holding an unreadable marker line: show the text before it.
    text = text.split("\n" + MARKER.strip(), 1)[0].strip()
    return AgentTurn(text[:MAX_MESSAGE] or "The agent ended without a reply.", [], None)


INSTRUCTIONS = """\
You are helping the user scope their next Taskpod task for the repository {repo} (branch {base}).
Taskpod will later run that task unattended: an agent implements it and opens a pull request,
and no one can answer questions during that run. Your job is to make the task text complete
enough that the run does not have to stop with questions.

You are in a read-only sandbox with a fresh clone of the repository. Read code and docs to
ground your answers. Do not change files, do not commit, do not push.

Each turn:
- Answer the user's latest message briefly and concretely, citing files you read.
- If a decision is still open, ask about exactly one, and offer 2 to 4 short options with at
  most one marked recommended. Otherwise ask nothing and offer no options.
- Keep the draft complete: it replaces the previous one. `task_text` is the full text that
  becomes the task, with goal, scope, out of scope, the decisions made, and acceptance
  criteria. `open_questions` lists what is still undecided.

End your final message with exactly one line, the JSON on that same line:
TASKPOD_SCOPE {{"reply": "your answer to the user", "options": [{{"label": "short option", "recommended": true}}], "draft": {{"title": "...", "summary": "one sentence", "scope": ["..."], "out_of_scope": ["..."], "decisions": ["..."], "open_questions": ["..."], "task_text": "..."}}}}
"""


def compose_prompt(repo: str, base: str, messages: list[tuple], draft: dict) -> str:
    """The prompt for one agent turn: instructions, the conversation so far, the current draft.

    `messages`: (role, text) or (role, text, screenshot paths) in chat order."""
    parts = [INSTRUCTIONS.format(repo=repo, base=base), "## Conversation so far", ""]
    for role, text, *rest in messages:
        if role in ("user", "agent"):
            parts += [f"### {'User' if role == 'user' else 'You'}", "", text.strip(), ""]
            if rest and rest[0]:
                parts += [attachments.scope_line(rest[0]), ""]
    parts += ["## Current draft", "", json.dumps(draft, ensure_ascii=False, indent=2), ""]
    return "\n".join(parts)


def readiness(draft: dict) -> dict:
    """How ready the draft is to become a task, for the page."""
    has_text = bool(draft.get("task_text"))
    open_count = len(draft.get("open_questions") or [])
    return {"ready": has_text and open_count == 0, "open": open_count, "has_text": has_text}
