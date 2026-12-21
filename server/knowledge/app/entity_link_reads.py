"""The link-store reads that resolve entity addresses (`server.memory.app.entity_read`).
It imports no link reader, so a link reader may import the entity reads."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from server.knowledge.store import item_links as store
from server.observability import degradations


@dataclass(frozen=True, slots=True)
class AliasRow:
    alias_key: int
    namespace: str
    alias_address: str
    canonical_address: str
    owner_uri: str
    reason: str


async def entity_alias_rows(
    org: str, alias_keys: Sequence[int], readable: Sequence[str]
) -> list[AliasRow]:
    """The live aliases of entity addresses under `alias_keys`, in the `readable`
    namespaces only, bound into the read: a row of a namespace the caller cannot read is
    never read, counted or able to fill a key's bound. At most ENTITY_ALIASES_PER_KEY of
    each key, the first by namespace and canonical address; a key past it is cut there
    and noted (`identity: entity_aliases_capped`). No read for an empty set."""
    rows = await store.entity_aliases_by_key(org, alias_keys, readable)
    held: Counter[int] = Counter()
    out: list[AliasRow] = []
    for r in rows:
        k = int(r["alias_key"])
        held[k] += 1
        if held[k] > store.ENTITY_ALIASES_PER_KEY:
            continue
        out.append(
            AliasRow(
                k,
                str(r["namespace"]),
                str(r["alias_address"]),
                str(r["canonical_address"]),
                str(r["owner_uri"]),
                str(r["reason"]),
            )
        )
    if len(out) < len(rows):
        degradations.partial("identity", "entity_aliases_capped")
    return out
