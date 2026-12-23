"""Planning questions and their answers (BUILD_SPEC 10.5).

A wavework run that needs input ends with `TASKPOD_QUESTIONS <json>`: a JSON array of question
objects (`id`, `question`, `context`, `options` with `label`, `detail`, `recommended`). Older
runner images send an array of plain strings; those become questions without options.

Answers to structured questions are stored as JSON, one entry per question id, so an answer can
never end up under the wrong question. Plain-text answers (older clients, `taskpod answer`) are
still accepted and stored as they are.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from taskpod.redact import clean_text

MAX_QUESTIONS = 20
MAX_OPTIONS = 8
MAX_LABEL = 300
MAX_TEXT = 2000
MAX_NOTE = 5000

_ID_CHARS = re.compile(r"[^a-z0-9-]+")


@dataclass(frozen=True)
class Option:
    label: str
    detail: str = ""
    recommended: bool = False


@dataclass(frozen=True)
class Question:
    id: str
    question: str
    context: str = ""
    options: tuple[Option, ...] = field(default_factory=tuple)

    @property
    def has_recommended(self) -> bool:
        return any(o.recommended for o in self.options)


class InvalidAnswers(ValueError):
    """The answers do not fit the questions; the message says why."""


def _text(value: object, limit: int = MAX_TEXT) -> str:
    if value is None or isinstance(value, (dict, list)):
        return ""
    return clean_text(str(value)).strip()[:limit]


def _options(raw: object) -> tuple[Option, ...]:
    if not isinstance(raw, list):
        return ()
    options: list[Option] = []
    for item in raw[:MAX_OPTIONS]:
        if isinstance(item, dict):
            label = _text(item.get("label"), MAX_LABEL)
            if label and all(o.label != label for o in options):
                options.append(Option(label, _text(item.get("detail")), item.get("recommended") is True))
        elif isinstance(item, str) and item.strip() and all(o.label != item.strip() for o in options):
            options.append(Option(_text(item, MAX_LABEL)))
    # At most one recommended option: the first one marked.
    seen = False
    for i, o in enumerate(options):
        if o.recommended:
            if seen:
                options[i] = Option(o.label, o.detail, False)
            seen = True
    return tuple(options)


def parse_questions(raw: str | None) -> list[Question]:
    """The questions of one round, from the stored marker JSON. Lenient: never raises."""
    if not raw or not raw.strip():
        return []
    try:
        items = json.loads(raw)
    except (ValueError, RecursionError):  # also a number with too many digits, or too deep nesting
        items = [raw]
    if not isinstance(items, list):
        items = [items]
    questions: list[Question] = []
    used: set[str] = set()
    for number, item in enumerate(items[:MAX_QUESTIONS], 1):
        if isinstance(item, dict):
            text = _text(item.get("question") or item.get("title"))
            context = _text(item.get("context"))
            options = _options(item.get("options"))
            qid = _ID_CHARS.sub("-", _text(item.get("id") or "").lower()).strip("-")[:40]
        else:
            text, context, options, qid = _text(item), "", (), ""
        if not text:
            continue
        if not qid or qid in used:
            qid = f"q{number}"
        while qid in used:
            qid += "x"
        used.add(qid)
        questions.append(Question(qid, text, context, options))
    return questions


def encode_answers(questions: list[Question], answers: list[dict]) -> str:
    """Validates structured answers against the questions and returns them as stored JSON.

    Each answer is `{"id", "choice", "note"}`: `choice` is one option's label, or empty for an
    own answer, which then needs a `note`. Every question needs an answer.
    """
    if not questions:
        raise InvalidAnswers("This task has no questions to answer.")
    by_id = {q.id: q for q in questions}
    given: dict[str, dict] = {}
    for a in answers:
        qid = str(a.get("id") or "")
        if qid not in by_id:
            raise InvalidAnswers(f"There is no question '{qid}'.")
        if qid in given:
            raise InvalidAnswers(f"Question '{qid}' is answered twice.")
        given[qid] = a
    stored = []
    for q in questions:
        a = given.get(q.id)
        if a is None:
            raise InvalidAnswers(f"Question '{q.id}' has no answer.")
        choice = (a.get("choice") or "").strip()
        note = (a.get("note") or "").strip()[:MAX_NOTE]
        if choice and all(o.label != choice for o in q.options):
            raise InvalidAnswers(f"'{choice}' is not an option of question '{q.id}'.")
        if not choice and not note:
            raise InvalidAnswers(f"Question '{q.id}' needs an option or your own answer.")
        stored.append({"id": q.id, "choice": choice or None, "note": note})
    return json.dumps(stored, ensure_ascii=False)


def answers_from_form(questions: list[Question], form) -> list[dict]:
    """Structured answers from the task page's form fields `choice-<id>` and `note-<id>`."""
    answers = []
    for q in questions:
        raw = str(form.get(f"choice-{q.id}") or "")
        choice = None
        if raw.isdigit() and int(raw) < len(q.options):
            choice = q.options[int(raw)].label
        answers.append({"id": q.id, "choice": choice, "note": str(form.get(f"note-{q.id}") or "")})
    return answers


def _structured(raw: str) -> list[dict] | None:
    """The answers as encode_answers stores them, or None: then they are plain text."""
    try:
        items = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if isinstance(items, list) and items and all(
            isinstance(i, dict) and isinstance(i.get("id"), str)
            and all(isinstance(i.get(k), (str, type(None))) for k in ("choice", "note")) for i in items):
        return items
    return None


def format_round(questions_raw: str, answers_raw: str) -> list[str]:
    """One round of questions and answers as prompt lines (compose_prompt)."""
    questions = parse_questions(questions_raw)
    answers = _structured(answers_raw)
    if answers is None:
        listed = [f"- {q.question}" for q in questions] or [questions_raw]
        return ["Questions:", *listed, "", "Answers:", answers_raw.strip()]
    by_id = {a["id"]: a for a in answers}
    lines: list[str] = []
    for number, q in enumerate(questions, 1):
        a = by_id.get(q.id, {})
        choice, note = a.get("choice"), (a.get("note") or "").strip()
        if choice:
            answer = choice + (f". Note: {note}" if note else "")
        else:
            answer = note or "(no answer)"
        lines += [f"{number}. {q.question}", f"   Answer: {answer}"]
    return lines
