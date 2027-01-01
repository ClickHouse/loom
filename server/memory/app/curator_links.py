"""The facts of a namespace with a link to a memory that is gone.

A link of `loom.operator_edges` stays when the memory at one of its ends is deleted or
expires. The fact at the other end is listed when it is served; which end counts as gone is
the rule of `integrity.dangling_links`. A link is judged only when the request is served the
keys at both its ends (`link_ends.unserved_ends`), so a finding never names a deleted memory
to a caller who could not read it.

Three reads, one after the other: the pairs of keys, the keys the request is not served, and
the facts that hold the others. A namespace with no such link issues the first alone.
Nothing is written, and a failed read is raised: the caller decides what to show.
"""

from __future__ import annotations

from dataclasses import dataclass

from server.memory.app.link_ends import unserved_ends
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.store import curator as store
from server.memory.store import integrity
from server.memory.store.rows import KeyInNamespace, key_in_namespace

# not a setting: ten scan caps of pairs, so that pairs the judge drops leave room for a full list
PAIRS_READ_MAX = 20_000


@dataclass(frozen=True, slots=True)
class LinkFinding:
    """A served fact, the first in key order of the gone memories its links name, and how
    many they name."""

    memory_id: str
    at_key: KeyInNamespace
    gone_key: str
    count: int


async def dangling(org: str, namespace: str, cap: int) -> tuple[list[LinkFinding], bool]:
    """The namespace's served facts with a link to a memory that is gone, in key order, and
    whether they were too many to judge: more than `cap` pairs of keys the request is served,
    more than `PAIRS_READ_MAX` pairs to judge, or more than `cap` facts at those keys. None is
    listed then. Raises what a read raises."""
    pairs = await integrity.dangling_link_ends(
        org, namespace, statuses=SERVED_STATUSES, limit=PAIRS_READ_MAX + 1
    )
    if len(pairs) > PAIRS_READ_MAX:
        return [], True
    if not pairs:
        return [], False
    # A scan cap of pairs at a time: a list that is already too long stops the judging.
    served: list[tuple[str, str]] = []
    for start in range(0, len(pairs), store.SCAN_CAP):
        part = pairs[start : start + store.SCAN_CAP]
        unserved = await unserved_ends(org, namespace, {key for pair in part for key in pair})
        served += [pair for pair in part if unserved.isdisjoint(pair)]
        if len(served) > cap:
            return [], True
    gone: dict[str, list[str]] = {}
    for held_key, gone_key in served:
        gone.setdefault(held_key, []).append(gone_key)
    # Every identity that holds the key: a link names a key, not one writer's row of it. A key
    # one writer still holds can also have another's expired row, which is no fact to list.
    rows = await store.rows_by_key(
        org, namespace, list(gone), statuses=SERVED_STATUSES, limit=cap + 1, present=True
    )
    if len(rows) > cap:
        return [], True
    findings = [
        LinkFinding(
            str(r["id"]),
            key_in_namespace(r),
            gone[str(r["memory_key"])][0],
            len(gone[str(r["memory_key"])]),
        )
        for r in rows
    ]
    return sorted(findings, key=lambda f: (f.at_key[-1], f.at_key, f.memory_id)), False
