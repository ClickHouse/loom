"""The wire fields an op is retiring or changing, each with the op contract that does it
and what to read instead.

A row is written a release before the change it announces: the gate on pinned contracts
(`scripts/gates/stable_contract_changelog.py`) refuses a contract rise whose breaking
fields have no row in the newest release. Each row is a call with literal arguments, so
the gate reads this module at a release tag with `ast` and never imports an older build.
The operations reference renders the rows (`scripts/codegen/docs_reference.py`).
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
    # A top-level field of the op's input or output; '' for the whole op. For a route, a
    # whole side that comes or goes is named as the side, such as `event:<name>`.
    field: str
    side: Side
    status: Status
    # The op contract that removes or changes the field.
    contract: int
    # What to use instead, in one present-tense sentence.
    instead: str
    # On a `changed` output field: True when its own type changes, so a value of the
    # contract before does not read as the new type, and the Rust SDK decodes the field
    # leniently. False for a change inside it that a decoder reads past, such as a key its
    # items no longer carry.
    retyped: bool = False


DEPRECATIONS: tuple[Deprecation, ...] = (
    Deprecation(
        "knowledge.get",
        "coverage",
        "output",
        "changed",
        2,
        "`extraction` holds the extraction report; `coverage` is the shared coverage block.",
        retyped=True,
    ),
    Deprecation(
        "knowledge.get",
        "items",
        "output",
        "changed",
        2,
        "Each item's extraction report is under `extraction`; the answer's `coverage` "
        "describes the whole read.",
    ),
    Deprecation(
        "knowledge.get",
        "history_coverage",
        "output",
        "deprecated",
        3,
        "`coverage` holds the past-time block when the request names a time.",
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
