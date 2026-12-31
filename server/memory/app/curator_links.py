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
    whether they were too many to judge: more than `cap` pairs of keys, or more than `cap`
    facts at those keys. None is listed then. Raises what a read raises."""
    pairs = await integrity.dangling_link_ends(
        org, namespace, statuses=SERVED_STATUSES, limit=cap + 1
    )
    if len(pairs) > cap:
        return [], True
    if not pairs:
        return [], False
    unserved = await unserved_ends(org, namespace, {key for pair in pairs for key in pair})
    gone: dict[str, list[str]] = {}
    for held_key, gone_key in pairs:
        if held_key not in unserved and gone_key not in unserved:
            gone.setdefault(held_key, []).append(gone_key)
    # Every identity that holds the key: a link names a key, not one writer's row of it. A key
    # one writer still holds can also have another's expired row, which is no fact to list.
    rows = await store.rows_by_key(
        org, namespace, list(gone), statuses=SERVED_STATUSES, limit=cap + 1, present=True
    )
    if len(rows) > cap:
        return [], True
    # A person's kept version holds the shared row's identity and id under the shadow: the
    # two rows are one fact.
    held = {(str(r["id"]), key_in_namespace(r)): r for r in rows}
    findings = [
        LinkFinding(
            str(r["id"]),
            key_in_namespace(r),
            gone[str(r["memory_key"])][0],
            len(gone[str(r["memory_key"])]),
        )
        for r in held.values()
    ]
    return sorted(findings, key=lambda f: (f.at_key[-1], f.at_key, f.memory_id)), False
