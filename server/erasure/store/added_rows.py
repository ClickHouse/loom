"""The memories a person erasure's requester added from the identifier search, read by id
(docs/architecture/speaker-erasure.md#rows-added-from-the-identifier-search): the newest
version of each key whose head carries one of the ids, with its value and sensitivity, as
the preview judges its current text and the confirmation erases it. Reads only; every
statement binds the org."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from server.core.ch import sequential_reads
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.memory.domain.lineage import MemoryKey

_HEADS_BY_ID = """
    SELECT namespace, agent, user_id, session_id, memory_key,
           toString(argMax(memory_id, version)) AS memory_id, max(version) AS top,
           argMax(if(length(toString(value_json)) > 2, toString(value_json), value), version)
               AS value,
           argMax(sensitivity, version) AS sensitivity,
           argMax(tombstoned_at IS NOT NULL OR status = 'tombstoned'
                  OR redacted_at IS NOT NULL, version) AS gone
    FROM loom.memory
    WHERE org = {org:String}
      AND (namespace, agent, user_id, session_id, memory_key) IN (
          SELECT namespace, agent, user_id, session_id, memory_key FROM loom.memory
          WHERE org = {org:String} AND memory_id IN {ids:Array(UUID)}
            AND namespace IN {nss:Array(String)})
    GROUP BY namespace, agent, user_id, session_id, memory_key
"""


@dataclass(frozen=True, slots=True)
class AddedMemory:
    """The newest version of the key an added memory id names."""

    namespace: str
    agent: str
    user_id: str
    session_id: str
    memory_key: str
    memory_id: str  # the head's id
    version: int
    value: str
    high: bool  # sensitivity high: matched and listed by its key alone
    gone: bool  # a tombstone or a redacted head

    @property
    def key(self) -> MemoryKey:
        return (self.namespace, self.agent, self.user_id, self.session_id, self.memory_key)


async def memory_heads(
    org: str, pairs: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], AddedMemory]:
    """(namespace, memory id) -> the newest version of the key each pair's id names in
    that namespace, read with sequential consistency; a pair whose id the head no longer
    carries (written again under another id), or that is no UUID in its canonical form, is
    absent."""
    wanted = sorted({(ns, i) for ns, i in pairs if _is_uuid(i)})
    if not wanted:
        return {}
    params = {
        "org": org,
        "ids": sorted({memory_id for _ns, memory_id in wanted}),
        "nss": sorted({ns for ns, _id in wanted}),
    }
    with sequential_reads():
        rows = await query_all_sliced(ch or _default_client(), _HEADS_BY_ID, params, "ids")
    heads = (_head(r) for r in rows)
    keyed = set(wanted)
    return {(h.namespace, h.memory_id): h for h in heads if (h.namespace, h.memory_id) in keyed}


def _is_uuid(value: str) -> bool:
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _head(r: Mapping[str, Any]) -> AddedMemory:
    return AddedMemory(
        namespace=str(r["namespace"]),
        agent=str(r["agent"]),
        user_id=str(r["user_id"]),
        session_id=str(r["session_id"]),
        memory_key=str(r["memory_key"]),
        memory_id=str(r["memory_id"]),
        version=int(r["top"]),
        value=str(r["value"] or ""),
        high=str(r["sensitivity"] or "") == "high",
        gone=bool(r["gone"]),
    )


__all__ = ["AddedMemory", "memory_heads"]
