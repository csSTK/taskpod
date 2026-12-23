"""Redaction filter for everything written to task_events and logs (BUILD_SPEC section 7)."""

from __future__ import annotations

import re
from typing import Iterable

MASK = "[REDACTED]"

# Anthropic keys and OAuth tokens (spec), and GitHub tokens (ghs_ installation tokens, ghp_ etc.).
PATTERNS = (
    re.compile(r"sk-ant-[A-Za-z0-9_-]+"),
    # `.`, `_` and `-` too: an installation token may be `ghs_<app id>_<JWT>`.
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_.-]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
)


class Redactor:
    def __init__(self, secrets: Iterable[str] = ()):
        # Longest first, so a secret that contains another is masked whole.
        self._secrets = sorted({s for s in secrets if s and len(s) >= 8}, key=len, reverse=True)

    def __call__(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, MASK)
        for pattern in PATTERNS:
            text = pattern.sub(MASK, text)
        return text


redact = Redactor()

_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def clean_text(text: str) -> str:
    """Text from a sandbox without what Postgres and UTF-8 refuse: NUL and lone surrogates (JSON may
    hold both as escapes)."""
    return _UNSTORABLE.sub("", text)
