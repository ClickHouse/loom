"""How a refusal quotes what a caller sent: a bounded part of it, so a message never grows
with the request. Pure: no I/O."""

from __future__ import annotations

from typing import Any


def shown(value: Any) -> str:
    """A refused value as a message quotes it: at most 40 characters of it, quoted, a cut
    one marked, so a refusal never grows with what a caller sent."""
    if isinstance(value, str):
        return repr(value) if len(value) <= 40 else f"{value[:40]!r}…"
    text = repr(value)
    return text if len(text) <= 40 else f"{text[:40]}…"


def unknown_keys(keys: list[str]) -> str:
    """Unknown keys as a refusal names them: the first, quoted, and how many more."""
    more = f" and {len(keys) - 1} more" if len(keys) > 1 else ""
    return f"key {shown(keys[0])}{more}"


__all__ = ["shown", "unknown_keys"]
