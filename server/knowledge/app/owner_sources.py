"""The table and push sources an erasure reaches, as the notices to their owners need them.

A table or push source's copies come from records its owner keeps in its own system
(`holds_owner_data`); an erasure that removes or rewrites them tells the owner
(`server/erasure/app/owner_notices.py`). This reads, for those sources, what the notice
names and where it goes: the source, its own namespace, the owner webhook its card names
and the account that assigned it.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass

from server.knowledge.domain.assigned_source import holds_owner_data
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import sources as store


@dataclass(frozen=True)
class OwnerSource:
    source_id: str
    # The source's own namespace, where its card and owner webhook live.
    namespace: str
    name: str
    # The subject that assigned the source.
    registrant: str
    # The webhook id the source's card names, '' for none.
    owner_webhook: str


async def _with_webhooks(org: str, srcs: Sequence[KnowledgeSource]) -> list[OwnerSource]:
    """`srcs` as owner sources, each with the owner webhook its card names: one read."""
    if not srcs:
        return []
    hooks = await catalog_store.owner_webhooks(
        org, [(s.namespace, s.name, s.source_id) for s in srcs]
    )
    return [
        OwnerSource(
            source_id=s.source_id,
            namespace=s.namespace,
            name=s.name,
            registrant=s.registrant_subject,
            owner_webhook=hooks.get((s.namespace, s.name, s.source_id), ""),
        )
        for s in srcs
    ]


async def active_in(org: str, namespaces: Sequence[str]) -> list[OwnerSource]:
    """The active table and push sources of `namespaces`, by namespace and name."""
    found = await store.active_sources_in(org, list(namespaces))
    return await _with_webhooks(org, [s for s in found if holds_owner_data(s)])


async def by_ids(org: str, source_ids: Collection[str]) -> list[OwnerSource]:
    """The table and push sources among `source_ids`, active or retired, as the latest row
    of each one's name records it: a source whose name was assigned again since is
    another source, and left out."""
    out: list[KnowledgeSource] = []
    for source_id, namespace, name in await store.names_by_id(org, sorted(source_ids)):
        src = await store.latest_source(org, namespace, name)
        if src is not None and src.source_id == source_id and holds_owner_data(src):
            out.append(src)
    return await _with_webhooks(org, out)


async def copies_in(org: str, namespaces: Sequence[str], source_ids: Sequence[str]) -> Counter[str]:
    """How many live copies each of `source_ids` owns across `namespaces`, by source id;
    a source that owns none is absent. One count a namespace."""
    counts: Counter[str] = Counter()
    if not source_ids:
        return counts
    for namespace in namespaces:
        counts.update(await store.count_copies_by_source(org, namespace, source_ids))
    return counts


async def registrant_of(org: str, namespace: str, name: str, source_id: str) -> str:
    """The subject that assigned the source, from the latest row of its name; '' when the
    name now holds another source or none."""
    src = await store.latest_source(org, namespace, name)
    return src.registrant_subject if src is not None and src.source_id == source_id else ""
