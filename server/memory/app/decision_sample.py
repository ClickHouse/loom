"""What a deployment decision stratum reads of mined decisions when it draws
(`server.knowledge.app.decision_strata`): each origin's sampled decisions, and which people
fields each mined version states."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from typing import Final

from server.memory.app.decisions import parse_record_json
from server.memory.domain.decision_people import read_people
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store import records
from server.memory.store.decision_sample import mined_candidates as mined_candidates

# The bases under which the miner states a people field itself: said in the item, or read
# from an upstream field. An asserted, reviewed or self basis is no statement of the miner.
STATED_BASES: Final = frozenset({"stated", "field"})


async def people_stated(
    org: str, refs: Iterable[tuple[str, str]]
) -> dict[tuple[str, str], dict[str, bool]]:
    """For each `(namespace, memory_key)` of `refs`, whether the extractor's active record
    states its decision maker, owner and due date (`maker`, `owner`, `due`). A field a
    record does not hold, or holds under another basis, reads False; so does every field
    of a key whose active record another writer holds."""
    by_namespace: dict[str, list[str]] = defaultdict(list)
    for namespace, key in refs:
        by_namespace[namespace].append(key)
    out: dict[tuple[str, str], dict[str, bool]] = {}
    for namespace, keys in by_namespace.items():
        for r in await records.active_decision_records(org, namespace, keys):
            if r.identity[0] != EXTRACTOR_AGENT:
                continue
            people = read_people(parse_record_json(r.record_json), writer_agent=EXTRACTOR_AGENT)
            out[(namespace, r.memory_key)] = {
                "maker": people.decision_maker_basis in STATED_BASES,
                "owner": people.owner_basis in STATED_BASES,
                "due": people.due_basis in STATED_BASES,
            }
    return out


__all__ = ["STATED_BASES", "mined_candidates", "people_stated"]
