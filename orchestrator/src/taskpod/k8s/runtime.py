"""Isolation auto-detect (BUILD_SPEC section 12)."""

from __future__ import annotations

from dataclasses import dataclass


class RuntimeClassMissing(Exception):
    pass


@dataclass(frozen=True)
class Isolation:
    runtime_class: str | None  # value for runtimeClassName, None for no RuntimeClass
    mode: str  # stored in tasks.isolation: kata, gvisor or plain


def _mode_for_handler(handler: str) -> str:
    if "kata" in handler:
        return "kata"
    if handler in ("gvisor", "runsc"):
        return "gvisor"
    return "plain"


def select_isolation(setting: str, classes: list[tuple[str, str]]) -> Isolation:
    """`classes` is a list of (RuntimeClass name, handler)."""
    if setting == "none":
        return Isolation(None, "plain")
    if setting != "auto":
        for name, handler in classes:
            if name == setting:
                return Isolation(name, _mode_for_handler(handler))
        raise RuntimeClassMissing(f"RuntimeClass {setting!r} does not exist")
    for wanted in ("kata", "gvisor"):
        for name, handler in sorted(classes):
            if _mode_for_handler(handler) == wanted:
                return Isolation(name, wanted)
    return Isolation(None, "plain")
