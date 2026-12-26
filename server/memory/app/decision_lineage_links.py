"""A mined decision's lineage links (docs/architecture/decision-lineage.md, Lineage links),
written through the link writer's lineage door (`item_links_write.assert_lineage_links`).

Each lineage event sends the decision's whole set (`assert_set`): a `decided_in` from each
source item lineage keeps, a `supersedes` from each version to the one said before it,
and the `restates` and `revises` links it holds to decisions of other scopes, which live
only as its links and are read back from them, with the one the event adds. The link
writer writes what is new and tombstones what the set leaves out, so a partial set would
retract every link it omits. A set is sent under the decision's review lease, the lease a
review, a placement and the retire step hold while they change its lineage; a busy lease
leaves it to the decision's next lineage event, which sends the whole set again. A privacy
removal and a purge send theirs with `erase`, which deletes every row of a link the set
leaves out, so no link row names a removed item (`erase`).

Links are written once every live server keeps one record per mined decision
(`decision_gates.versions_ready`) and runs the link writers (`links_open`)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection, Iterable, Sequence
from typing import Final

from server.core.errors import OverloadedError
from server.knowledge.domain.addresses import decision_address, parse_decision_address
from server.knowledge.domain.item_links import LINEAGE_ASSERTER, ItemRef, LineageLink, Writer
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.memory.app import decision_current, decision_gates
from server.memory.app.decision_lineage import memory_key_of, served
from server.memory.domain import decision_lineage_links as lineage_links
from server.memory.domain.decision_lineage_links import ScopeLink
from server.memory.domain.decision_versions import stamp_of
from server.memory.domain.lineage import EXTRACTOR_WRITER
from server.memory.store import MemoryRow, memory_rows_by_identity_keys
from server.observability.metrics import record_decision_lineage

log = logging.getLogger(__name__)

# not a setting: how long a lineage event waits for the decision's review lease before it
# leaves the set to the decision's next lineage event
LEASE_WAIT_S: Final = 5.0


async def ready() -> bool:
    """Whether lineage links are written: every live server keeps one record per mined
    decision and runs the link writers. An unread fleet answers no."""
    from server.knowledge.app.item_links_write import links_open

    return await decision_gates.versions_ready() and await links_open()


def owner(org: str, namespace: str, memory_key: str, revision: int = 0) -> ItemRef:
    """The item that owns a decision's lineage links: its address, in the namespace that
    stores it."""
    return ItemRef(org, namespace, decision_address(namespace, memory_key), revision)


def _writer(row: MemoryRow | None) -> Writer:
    """The decision row's identity tuple, with the actor of its last write."""
    agent, user_id, session_id = EXTRACTOR_WRITER
    actor = (row.actor if row is not None else "") or SYNC_WORKER_ACTOR
    return Writer(actor, "derived", agent=agent, user_id=user_id, session_id=session_id)


async def _head(org: str, namespace: str, memory_key: str) -> MemoryRow | None:
    """The extractor's newest row of the decision, a tombstone too."""
    ident = (org, namespace, *EXTRACTOR_WRITER, memory_key)
    rows = await memory_rows_by_identity_keys([ident], sequential=True, include_tombstoned=True)
    return rows.get(ident)


async def scope_links(org: str, namespace: str, memory_key: str) -> list[ScopeLink]:
    """The `restates` and `revises` links the decision holds, read back from its own live
    lineage rows: the one place they are kept."""
    from server.knowledge.app.item_links_read import owned_ends

    address = decision_address(namespace, memory_key)
    got = await asyncio.gather(
        *(
            owned_ends(
                org,
                namespace,
                [address],
                relation=relation,
                direction="out",
                asserters=LINEAGE_ASSERTER,
            )
            for relation in lineage_links.SCOPE_RELATIONS
        )
    )
    return [
        ScopeLink(relation, end.other_address)
        for relation, ends in zip(lineage_links.SCOPE_RELATIONS, got, strict=True)
        for end in ends.get(address, ())
        if end.owner_uri == address
    ]


async def link_set(
    org: str, row: MemoryRow, *, add: Iterable[ScopeLink] = (), drop: Collection[str] = ()
) -> list[LineageLink]:
    """The whole lineage link set of the decision `row` heads: none for a row that is no
    longer served (deleted, tombstoned or marked wrong). Its scope links are those it
    holds with `add`, less those to a decision of `drop`."""
    if not served(row):
        return []
    namespace, memory_key = row.namespace, row.memory_key
    edges, held, stored = await asyncio.gather(
        decision_current.key_edges(org, memory_key_of(row), row.memory_id),
        decision_current.held_versions(org, namespace, memory_key),
        scope_links(org, namespace, memory_key),
    )
    return lineage_links.link_set(
        namespace,
        memory_key,
        edges=edges,
        versions=[stamp_of(r) for r in held],
        active_id=next((r.record_id for r in held if r.status == "active"), None),
        scope=lineage_links.merged(stored, add, drop),
    )


async def _send(
    org: str,
    namespace: str,
    memory_key: str,
    links: Sequence[LineageLink],
    row: MemoryRow | None,
    *,
    erase: bool,
) -> None:
    from server.knowledge.app.item_links_write import assert_lineage_links

    revision = int(row.version) if row is not None else 0
    await assert_lineage_links(
        owner(org, namespace, memory_key, revision), links, writer=_writer(row), erase=erase
    )


async def assert_set(
    org: str,
    namespace: str,
    memory_key: str,
    *,
    add: Iterable[ScopeLink] = (),
    drop: Collection[str] = (),
    erase: bool = False,
) -> bool:
    """Send the whole lineage link set of the extractor's decision `memory_key` of
    `namespace` (`link_set`, with the scope links `add` and without those to `drop`),
    under the decision's review lease, which the caller does not hold; with `erase`, every
    row of a lineage link the set leaves out is deleted. Whether it was sent: not before
    the gates open (`ready`), nor while another holds the lease past `LEASE_WAIT_S`.
    Raises what the reads and the write raise."""
    from server.memory.app.decision_review import review_lease

    if not await ready():
        return False
    row = await _head(org, namespace, memory_key)
    if row is None:
        # No row ever held the key here: nothing to serialise with, and nothing to keep.
        await _send(org, namespace, memory_key, [], None, erase=erase)
        return True
    try:
        async with review_lease(org, str(row.memory_id), wait_s=LEASE_WAIT_S):
            row = await _head(org, namespace, memory_key) or row
            links = await link_set(org, row, add=add, drop=drop)
            await _send(org, namespace, memory_key, links, row, erase=erase)
    except OverloadedError:
        log.info("decision %s/%s: lineage links left to its next event", namespace, memory_key)
        return False
    return True


async def link_scope(org: str, namespace: str, memory_key: str, link: ScopeLink) -> bool:
    """Join the decision `memory_key` of `namespace`, the later-said, to an earlier-said
    decision of another scope by `link`, sent with its whole set (`assert_set`)."""
    sent = await assert_set(org, namespace, memory_key, add=[link])
    if sent:
        record_decision_lineage("linked")
    return sent


async def erase_purged(org: str, namespace: str, memory_keys: Sequence[str]) -> list[str]:
    """Delete every lineage link row of each purged decision of `memory_keys`, then send
    the set of every decision whose `restates` or `revises` link names one of them,
    without that link. The keys whose rows are gone, each with no rows to delete before
    the link writers ran; a key whose delete failed is left out, so the purge reads it
    again. A holder's set that could not be sent is logged: its link names only a key
    with no text, and its next lineage event sends its set again."""
    from server.knowledge.app import item_links_read
    from server.knowledge.app.item_links_write import may_hold_rows

    if not await may_hold_rows():
        return list(memory_keys)
    erased: list[str] = []
    for memory_key in memory_keys:
        try:
            await _send(org, namespace, memory_key, [], None, erase=True)
        except Exception as e:  # noqa: BLE001 — one key's links must not stop the group's purge
            log.warning("decision purge: lineage links of %s kept: %s", memory_key, e)
            continue
        erased.append(memory_key)
        address = decision_address(namespace, memory_key)
        try:
            for holder_ns, holder_uri in await item_links_read.lineage_holders(org, address):
                ref = parse_decision_address(holder_uri)
                # A holder stored apart from its address's namespace is no namespace-scope
                # decision: none is written yet.
                if ref is not None and not ref.version and ref.namespace == holder_ns:
                    await assert_set(org, holder_ns, ref.memory_key, drop={address})
        except Exception as e:  # noqa: BLE001 — a holder's set must not stop the purge
            log.warning("decision purge: links to %s left to their holders: %s", address, e)
    return erased


__all__ = [
    "LEASE_WAIT_S",
    "assert_set",
    "erase_purged",
    "link_scope",
    "link_set",
    "owner",
    "ready",
    "scope_links",
]
