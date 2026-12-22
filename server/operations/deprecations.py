"""The wire fields an op is retiring or changing, each with the op contract that does it
and what to read instead.

Each row is a call with literal arguments, so a check can read this module at a release
tag with `ast` and never import an older build.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Side = Literal["input", "output"]
# deprecated: still served, and going; removed: gone (an input is still accepted and named
# in `ignored_args`); changed: its meaning or type changes.
Status = Literal["deprecated", "removed", "changed"]


@dataclass(frozen=True)
class Deprecation:
    op: str
    # A top-level field of the op's input or output; '' for the whole op.
    field: str
    side: Side
    status: Status
    # The op contract that removes or changes the field.
    contract: int
    # What to use instead, in one present-tense sentence.
    instead: str


DEPRECATIONS: tuple[Deprecation, ...] = (
    Deprecation(
        "knowledge.get",
        "coverage",
        "output",
        "changed",
        2,
        "`extraction` holds the extraction report; `coverage` becomes the shared coverage block.",
    ),
    Deprecation(
        "memory.search",
        "explain",
        "input",
        "changed",
        1,
        "`explain: true` keeps each hit's explanation; an unset `explain` is off at every `top_k`.",
    ),
    Deprecation(
        "memory.search",
        "bodies",
        "input",
        "changed",
        1,
        '`bodies: "excerpt"` keeps the excerpt tier; an unset `bodies` serves the write-time '
        "clip at every `top_k`.",
    ),
)


__all__ = ["DEPRECATIONS", "Deprecation", "Side", "Status"]
