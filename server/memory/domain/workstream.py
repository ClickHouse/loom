"""The workstream a memory was written in: the plugins tag every memory hand-off of a
session bound to a workstream `work:<name>`. Not a scope tag, so it hides nothing; the
suggestion pass reads it to rank and group. Pure."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

WORK_TAG_PREFIX: Final = "work:"


def workstream_of(tags: Iterable[str]) -> str:
    """The value of the first `work:` tag; "" when there is none."""
    return next((t[len(WORK_TAG_PREFIX) :] for t in tags if t.startswith(WORK_TAG_PREFIX)), "")
