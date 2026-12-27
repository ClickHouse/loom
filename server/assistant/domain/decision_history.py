"""The change histories of an answer's decision citations: the verified citations of one
decision's versions, grouped and put in the order their quotes were said, each with the
line every client shows. Two citations name one decision when they cite the same memory
key, or keys a decision link of this answer's `memory.chain` reads joins. A link the reader
cannot read both ends of is never served, so it joins nothing. Pure, over plain values: the
app builds the wire models."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Final, Literal, NamedTuple

from server.core.evidence import clean_datetime

HISTORY_GROUPS_MAX: Final = 20  # not a setting: the wire's bound on an answer's histories
HISTORY_VERSIONS_MAX: Final = 50  # not a setting: the wire's bound on one history's versions
# Whether a decision's version is its current one or a later one superseded it; '' when the
# read does not say.
VersionState = Literal["current", "superseded", ""]
# The said time of a version whose said time is not a time, which sorts last anyway.
_UNSAID: Final = datetime.min.replace(tzinfo=UTC)


class CitedVersion(NamedTuple):
    """One verified decision citation: `number` is its 1-based place among the answer's
    citations, `version` its memory version as a decimal string, `said_at` when its quote
    was said, else when its version was, else when its decision was made (ISO 8601, ''
    when unknown), `state` current, superseded or '' as its read gave it, and `line` its
    decision's line."""

    number: int
    memory_key: str
    namespace: str
    version: str
    said_at: str
    state: VersionState
    line: str


def history_groups(
    cited: Sequence[CitedVersion], chain_edges: Iterable[tuple[str, str]]
) -> list[tuple[CitedVersion, ...]]:
    """The change histories among `cited`: each group of two or more distinct versions,
    by namespace, memory key and version, whose keys are one or are joined by
    `chain_edges`, the `(from_key, to_key)` of each decision link the answer read; a
    decision revised in another scope keeps its key there. Groups go in the order of their
    first citation, the first HISTORY_GROUPS_MAX of them; a version cited twice keeps its
    first citation. Each group's versions go in the order they were said, by said time,
    version and citation, one whose said time is not a time last, the first
    HISTORY_VERSIONS_MAX of them."""
    firsts = {(c.namespace, c.memory_key, c.version): c for c in reversed(cited)}
    versions = sorted(firsts.values(), key=lambda c: c.number)
    parent = {c.memory_key: c.memory_key for c in versions}

    def root(key: str) -> str:
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    for a, b in chain_edges:
        if a in parent and b in parent:
            parent[root(a)] = root(b)
    groups: dict[str, list[CitedVersion]] = {}
    for c in versions:
        groups.setdefault(root(c.memory_key), []).append(c)
    histories = [group for group in groups.values() if len(group) > 1][:HISTORY_GROUPS_MAX]
    return [tuple(sorted(group, key=_said_order)[:HISTORY_VERSIONS_MAX]) for group in histories]


def version_line(position: int, state: VersionState, line: str) -> str:
    """The line every client shows for the version at `position` (1-based) of a history:
    `Version 2, superseded: <its decision's line>`; a version whose read states no state
    drops `, <state>`."""
    return f"Version {position}{f', {state}' if state else ''}: {line}"


def _said_order(c: CitedVersion) -> tuple[bool, datetime, int, int]:
    said = clean_datetime(c.said_at)
    version = int(c.version) if c.version.isascii() and c.version.isdecimal() else 0
    return said is None, said or _UNSAID, version, c.number


__all__ = [
    "HISTORY_GROUPS_MAX",
    "HISTORY_VERSIONS_MAX",
    "CitedVersion",
    "VersionState",
    "history_groups",
    "version_line",
]
