"""A mined decision's lineage links (docs/architecture/decision-lineage.md, Lineage links),
written through the link writer's lineage door (`item_links_write.assert_lineage_links`).

Each lineage event sends the decision's whole set (`assert_set`): a `decided_in` from each
source item lineage keeps, a `supersedes` from each version to the one said before it,
and the `restates` and `revises` links it holds to decisions of other scopes, which live
only as its links and are read back from them, with the one the event adds. The link
writer writes what is new and tombstones what the set leaves out, so a partial set would
retract every link it omits. A set is read and sent under the decision's review lease
(`holding`), the lease a review, a placement and the retire step hold while they change
its lineage, and only for the row whose lease is held; a busy lease leaves it to the
decision's next lineage event, which sends the whole set again. Every read a set is
built from is a decision statement: it chooses what is tombstoned and, with `erase`,
deleted. A decision no longer served keeps its scope links alone: they name no item, and
a decision served again sends them with the rest. A privacy removal and a purge send with
`erase`, which deletes every row of a link the set leaves out, so no link row names a
removed item; a decision whose row is gone sends `[]` with `erase`. A purge then sends the
set of each decision linking to a purged one without that link, or, when a move purges
the decision from the namespace it left, with the link naming it where it now is.

Links are written once every live server sends and deletes them
(`decision_gates.links_ready`) and runs the link writers (`links_open`)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from server.core.background import bounded_gather
from server.core.ch import decision_reads
from server.core.datetimes import as_aware_utc
from server.core.errors import OverloadedError
from server.knowledge.domain.addresses import decision_address, parse_decision_address
from server.knowledge.domain.item_links import LINEAGE_ASSERTER, ItemRef, LineageLink, Writer
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.memory.app import decision_current, decision_gates
from server.memory.app.decision_lineage import memory_key_of, served
from server.memory.app.provenance import writer_actor
from server.memory.domain import decision_lineage_links as lineage_links
from server.memory.domain.decision_lineage_links import NONE_MOVED, ScopeLink
from server.memory.domain.decision_versions import stamp_of
from server.memory.domain.lineage import EXTRACTOR_WRITER, LineageEdge
from server.memory.store import KindRecord, MemoryRow, memory_rows_by_identity_keys
from server.observability.metrics import record_decision_lineage

log = logging.getLogger(__name__)

# not a setting: how long a lineage event waits for the decision's review lease before it
# leaves the set to the decision's next lineage event
LEASE_WAIT_S: Final = 5.0
# not a setting: the sets one event sends at once
SENDS_AT_ONCE: Final = 8


async def ready() -> bool:
    """Whether lineage links are written: every live server keeps one record per mined
    decision, sends and deletes its lineage links, and runs the link writers. An unread
    fleet answers no."""
    from server.knowledge.app.item_links_write import links_open

    return await decision_gates.links_ready() and await links_open()


def owner(org: str, namespace: str, memory_key: str, revision: int = 0) -> ItemRef:
    """The item that owns a decision's lineage links: its address, in the namespace that
    stores it."""
    return ItemRef(org, namespace, decision_address(namespace, memory_key), revision)


def _writer() -> Writer:
    """The extractor's identity tuple, with the sending path's actor: the caller's, the
    enclosing stage's (`pipeline_actor`), else the source sync worker's."""
    agent, user_id, session_id = EXTRACTOR_WRITER
    return Writer(
        writer_actor(SYNC_WORKER_ACTOR),
        "derived",
        agent=agent,
        user_id=user_id,
        session_id=session_id,
    )


async def _head(org: str, namespace: str, memory_key: str) -> MemoryRow | None:
    """The extractor's newest row of the decision, a tombstone too."""
    ident = (org, namespace, *EXTRACTOR_WRITER, memory_key)
    with decision_reads():
        rows = await memory_rows_by_identity_keys([ident], sequential=True, include_tombstoned=True)
    return rows.get(ident)


async def scope_links(org: str, namespace: str, memory_key: str) -> list[ScopeLink]:
    """The `restates` and `revises` links the decision holds, read back from its own live
    lineage rows: the one place they are kept."""
    from server.knowledge.app.item_links_read import owned_ends

    address = decision_address(namespace, memory_key)
    with decision_reads():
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


def _active_id(held: Iterable[KindRecord]) -> str | None:
    return next((r.record_id for r in held if r.status == "active"), None)


async def link_set(
    org: str,
    row: MemoryRow,
    *,
    add: Iterable[ScopeLink] = (),
    drop: Collection[str] = (),
    moved: Mapping[str, str] = NONE_MOVED,
    without: Collection[str] = (),
) -> list[LineageLink]:
    """The whole lineage link set of the decision `row` heads. Its scope links are those
    it holds, a link to a decision of `moved` (its old address -> its new one) naming
    the new address, with `add`, less those to a decision of `drop`, served or not: they
    live only as its links, so a set that left them out would lose them for good, and a
    link to a decision no longer served resolves nothing. A row still served adds a
    `decided_in` from each source lineage keeps but those of `without`, and its version
    chain; one no longer served (deleted, tombstoned or marked wrong) adds none."""
    namespace, memory_key = row.namespace, row.memory_key
    if served(row):
        with decision_reads():
            edges, held, stored = await asyncio.gather(
                decision_current.key_edges(org, memory_key_of(row), row.memory_id),
                decision_current.held_versions(org, namespace, memory_key),
                scope_links(org, namespace, memory_key),
            )
    else:
        edges, held, stored = [], [], await scope_links(org, namespace, memory_key)
    return lineage_links.link_set(
        namespace,
        memory_key,
        edges=edges,
        versions=[stamp_of(r) for r in held],
        active_id=_active_id(held),
        scope=lineage_links.merged(stored, add, drop, moved),
        without=without,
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
        owner(org, namespace, memory_key, revision), links, writer=_writer(), erase=erase
    )


@dataclass(frozen=True, slots=True)
class Held:
    """The review lease of the extractor's decision `memory_key` of `namespace`, held for
    a block (`holding`): `memory_id` names the row it was taken for, None for a key with no
    row."""

    org: str
    namespace: str
    memory_key: str
    memory_id: str | None

    async def send(
        self,
        *,
        add: Iterable[ScopeLink] = (),
        drop: Collection[str] = (),
        moved: Mapping[str, str] = NONE_MOVED,
        without: Collection[str] = (),
        erase: bool = False,
    ) -> list[LineageLink]:
        """Send the decision's whole set as the stores hold it now (`_send_whole`); the
        links sent. A row other than the one whose lease is held raises OverloadedError:
        the decision changed since the lease was taken."""
        row = await _head(self.org, self.namespace, self.memory_key)
        if row is not None and str(row.memory_id) != self.memory_id:
            raise OverloadedError("the decision changed since its lease was taken", retry_after_s=1)
        return await _send_whole(
            self.org,
            self.namespace,
            self.memory_key,
            row,
            add=add,
            drop=drop,
            moved=moved,
            without=without,
            erase=erase,
        )


async def _send_whole(
    org: str,
    namespace: str,
    memory_key: str,
    row: MemoryRow | None,
    *,
    add: Iterable[ScopeLink] = (),
    drop: Collection[str] = (),
    moved: Mapping[str, str] = NONE_MOVED,
    without: Collection[str] = (),
    erase: bool = False,
) -> list[LineageLink]:
    """Send the whole set of the decision `row` heads, read under its review lease, which
    the caller holds (`link_set`), with `erase` every row of a lineage link it leaves out
    deleted; the links sent. A key whose row is gone (`row` None) sends `[]` with
    `erase`."""
    if row is None:
        await _send(org, namespace, memory_key, [], None, erase=True)
        return []
    links = await link_set(org, row, add=add, drop=drop, moved=moved, without=without)
    await _send(org, namespace, memory_key, links, row, erase=erase)
    return links


@contextlib.asynccontextmanager
async def holding(
    org: str,
    namespace: str,
    memory_key: str,
    memory_id: str | None = None,
    *,
    wait_s: float = LEASE_WAIT_S,
) -> AsyncIterator[Held]:
    """The review lease of the extractor's decision `memory_key` of `namespace` for the
    block: of the row `memory_id` names, else of the row read now; none for a key with no
    row. OverloadedError when another holds it past `wait_s`."""
    from server.memory.app.decision_review import review_lease

    if memory_id is None:
        row = await _head(org, namespace, memory_key)
        memory_id = str(row.memory_id) if row is not None else None
    lease = (
        contextlib.nullcontext()
        if memory_id is None
        else review_lease(org, memory_id, wait_s=wait_s)
    )
    async with lease:
        yield Held(org, namespace, memory_key, memory_id)


async def _assert(
    org: str,
    namespace: str,
    memory_key: str,
    *,
    add: Iterable[ScopeLink] = (),
    drop: Collection[str] = (),
    moved: Mapping[str, str] = NONE_MOVED,
    erase: bool = False,
    wait_s: float = LEASE_WAIT_S,
    memory_id: str | None = None,
) -> list[LineageLink] | None:
    """`Held.send` under the decision's lease, of the row `memory_id` names, else of the
    row read now (`holding`); None when not sent: before the gates open (`ready`), or
    while another holds the lease past `wait_s` or the decision changed under it."""
    if not await ready():
        return None
    try:
        async with holding(org, namespace, memory_key, memory_id, wait_s=wait_s) as held:
            return await held.send(add=add, drop=drop, moved=moved, erase=erase)
    except OverloadedError:
        log.info("decision %s/%s: lineage links left to its next event", namespace, memory_key)
        return None


async def assert_set(
    org: str,
    namespace: str,
    memory_key: str,
    *,
    add: Iterable[ScopeLink] = (),
    drop: Collection[str] = (),
    erase: bool = False,
    wait_s: float = LEASE_WAIT_S,
) -> bool:
    """Send the whole lineage link set of the extractor's decision `memory_key` of
    `namespace` (`link_set`, with the scope links `add` and without those to `drop`),
    under the decision's review lease, which the caller does not hold; with `erase`, every
    row of a lineage link the set leaves out is deleted. Whether it was sent: not before
    the gates open (`ready`), nor while another holds the lease past `wait_s`. Raises what
    the reads and the write raise."""
    sent = await _assert(org, namespace, memory_key, add=add, drop=drop, erase=erase, wait_s=wait_s)
    return sent is not None


async def after_rewrite(
    org: str, namespace: str, memory_key: str, writer: tuple[str, str, str]
) -> None:
    """Send the set of the decision `memory_key` of `namespace` once decision.outcome, or a
    reviewer's correction or accept of a proposed revision, wrote it a new version under
    `writer` (agent, user_id, session_id), so the version's `supersedes` link is not left
    to the decision's next lineage event (`assert_set`); nothing for a writer other than
    the extractor. The answer waits for no other holder of the review lease: a set not
    sent, the lease busy included, is logged and left to that event, and the version
    stands."""
    if writer != EXTRACTOR_WRITER:
        return
    try:
        await assert_set(org, namespace, memory_key, wait_s=0)
    except Exception as e:  # noqa: BLE001 — the version is written; its links can wait
        log.warning(
            "decision %s/%s: lineage links left to its next event: %s", namespace, memory_key, e
        )


async def link_scope(org: str, namespace: str, memory_key: str, link: ScopeLink) -> bool:
    """Join the decision `memory_key` of `namespace`, the later-said, to an earlier-said
    decision of another scope by `link`, sent with its whole set (`assert_set`); whether
    the set was sent. The link counts once it is in the set sent: not for a key whose row
    is gone, whose set is empty."""
    sent = await _assert(org, namespace, memory_key, add=[link])
    if sent is None:
        return False
    if LineageLink(link.relation, decision_address(namespace, memory_key), link.to_address) in sent:
        record_decision_lineage("linked")
    return True


async def unlinked(
    org: str, namespace: str, edges: Mapping[str, LineageEdge], *, also: Collection[str] = ()
) -> dict[str, datetime]:
    """The keys of `edges` (key -> the decision's edge from one source) whose source
    lineage keeps (`lineage_links.keeps`, as `link_set` does) and runs no `decided_in`
    link to the decision yet, as no set holding it was ever sent, or that `also` names (a
    decision another link scope asked to compare again), each with when the decision's
    current version was said (its ingest time when it stores none): its active version,
    else the newest held. One keyed read of the decisions' held versions, then one keyed
    read per source of the links its decisions in `namespace` own."""
    from server.knowledge.app.item_links_read import owned_ends

    linkable = {
        memory_key: (edge, address)
        for memory_key, edge in edges.items()
        if lineage_links.linkable(edge)
        and (address := lineage_links.source_address(edge)) is not None
    }
    if not linkable:
        return {}
    held = await decision_current.held_versions_by_key(org, namespace, list(linkable))
    by_source: dict[str, set[str]] = {}
    said: dict[str, datetime] = {}
    for memory_key, (edge, address) in linkable.items():
        versions = held.get(memory_key, [])
        active_id = _active_id(versions)
        if lineage_links.keeps(edge, [r.record_id for r in versions], active_id=active_id):
            by_source.setdefault(address, set()).add(memory_key)
            current = next((r for r in versions if r.record_id == active_id), versions[-1])
            said[memory_key] = as_aware_utc(current.valid_at or current.created_at)
    if not by_source:
        return {}
    with decision_reads():
        got = await asyncio.gather(
            *(
                owned_ends(
                    org,
                    namespace,
                    [address],
                    relation="decided_in",
                    direction="out",
                    asserters=LINEAGE_ASSERTER,
                )
                for address in by_source
            )
        )
    asked = frozenset(also)
    out: dict[str, datetime] = {}
    for (address, keys), ends in zip(by_source.items(), got, strict=True):
        linked = {
            ref.memory_key
            for end in ends.get(address, ())
            if (ref := parse_decision_address(end.owner_uri)) is not None
            and ref.namespace == namespace
        }
        out.update((k, said[k]) for k in (keys - linked) | (keys & asked))
    return out


async def _erase_own(
    org: str, namespace: str, memory_key: str, memory_id: str | None, *, leased: Collection[str]
) -> None:
    """Delete every lineage link row of the purged decision `memory_key`, under the lease
    of the row it held (`memory_id`), taken here unless the caller holds it (`leased`)."""
    if memory_id is not None and memory_id in leased:
        await Held(org, namespace, memory_key, memory_id).send(erase=True)
        return
    async with holding(org, namespace, memory_key, memory_id) as held:
        await held.send(erase=True)


async def _relink(
    org: str,
    namespace: str,
    memory_key: str,
    *,
    drop: Collection[str],
    moved: Mapping[str, str],
    leased: Collection[str],
) -> bool:
    """Send the set of the decision `memory_key` of `namespace`, a holder of links to
    purged decisions, without those to `drop` and with those to `moved` naming the new
    address, with `erase`, under the review lease of the row read here: one the caller
    holds (`leased`, memory ids) is not taken again. Whether it was sent (`_assert`)."""
    row = await _head(org, namespace, memory_key)
    memory_id = str(row.memory_id) if row is not None else None
    if memory_id is not None and memory_id in leased:
        await _send_whole(org, namespace, memory_key, row, drop=drop, moved=moved, erase=True)
        return True
    sent = await _assert(
        org, namespace, memory_key, drop=drop, moved=moved, erase=True, memory_id=memory_id
    )
    return sent is not None


async def _relink_holders(
    org: str,
    namespace: str,
    memory_keys: Sequence[str],
    *,
    moved_to: str | None,
    renamed: Mapping[str, str],
    leased: Collection[str],
) -> None:
    """Send the set of every decision whose `restates` or `revises` link names one of the
    purged decisions `memory_keys` of `namespace`, once for all its links to them
    (`_relink`): each such link names the decision in `moved_to` (a move), at the key
    `renamed` names for it there (its own for none), or, with none, is dropped. A
    holder's set that could not be sent is logged: its link names only a key with no text,
    which no read resolves, and its next lineage event sends its set again."""
    from server.knowledge.app import item_links_read

    gone = {decision_address(namespace, k): k for k in memory_keys}
    got = await bounded_gather(
        SENDS_AT_ONCE,
        (item_links_read.lineage_holders(org, address) for address in gone),
        return_exceptions=True,
    )
    holders: set[tuple[str, str]] = set()
    for address, of_address in zip(gone, got, strict=True):
        if isinstance(of_address, BaseException):
            log.warning(
                "decision purge: links to %s left to their holders: %s", address, of_address
            )
            continue
        holders.update(_holder_keys(of_address))
    drop: Collection[str] = gone.keys()
    moved: Mapping[str, str] = NONE_MOVED
    if moved_to:
        drop = ()
        moved = {a: decision_address(moved_to, renamed.get(k, k)) for a, k in gone.items()}
    ordered = sorted(holders)
    sent = await bounded_gather(
        SENDS_AT_ONCE,
        (_relink(org, ns, k, drop=drop, moved=moved, leased=leased) for ns, k in ordered),
        return_exceptions=True,
    )
    for (holder_ns, memory_key), ok in zip(ordered, sent, strict=True):
        if ok is not True:
            log.warning(
                "decision purge: links of %s to purged decisions left to its next event: %s",
                decision_address(holder_ns, memory_key),
                ok,
            )


def _holder_keys(found: Iterable[tuple[str, str]]) -> set[tuple[str, str]]:
    """The decisions among a lineage read's holders (`item_links_read.lineage_holders`):
    (namespace, key) of each. A holder stored apart from its address's namespace is no
    namespace-scope decision: none is written yet."""
    return {
        (holder_ns, ref.memory_key)
        for holder_ns, holder_uri in found
        if (ref := parse_decision_address(holder_uri)) is not None
        and not ref.version
        and ref.namespace == holder_ns
    }


async def key_named(org: str, namespace: str, memory_key: str) -> bool:
    """Whether a decision's `restates` or `revises` link names `memory_key` of `namespace`,
    read as a purge reads the holders whose sets it sends (`_relink_holders`), or those
    holders cannot be read (logged). A decision written at the key would be named by such
    a link, which it never stated, so True keeps the key from one: a purge confirmed while
    a holder's set was not sent (its lease busy, or the read failed) leaves such a link."""
    from server.knowledge.app import item_links_read

    address = decision_address(namespace, memory_key)
    try:
        return bool(_holder_keys(await item_links_read.lineage_holders(org, address)))
    except Exception as e:  # noqa: BLE001 — an unread holder keeps the key: a link left would name the decision written there
        log.warning("decision key %s: lineage link holders not read: %s", address, e)
        return True


async def erase_purged(
    org: str,
    namespace: str,
    memory_keys: Sequence[str],
    memory_ids: Mapping[str, str],
    *,
    leased: Collection[str] = (),
    moved_to: str | None = None,
    renamed: Mapping[str, str] = NONE_MOVED,
) -> list[str]:
    """Delete every lineage link row of each purged decision of `memory_keys`, under the
    lease of the row each held (`memory_ids`, read before its rows went), then send the
    set of every decision whose `restates` or `revises` link names one of them, with
    `erase`, under its lease (`_relink_holders`): without that link, or, with `moved_to`,
    the namespace that holds each purged decision once its rows here are gone, with the
    link naming it there, at the key `renamed` names for it (its own for none). The caller
    holds the leases whose memory ids `leased` names, and none of those is taken again.
    The keys whose rows are gone, each with no rows to delete before the link writers ran;
    a key whose delete failed (its lease busy, the gates closed, a write error) is left
    out, so the purge reads it again."""
    from server.knowledge.app.item_links_write import may_hold_rows

    if not await may_hold_rows():
        return list(memory_keys)
    got = await bounded_gather(
        SENDS_AT_ONCE,
        (_erase_own(org, namespace, k, memory_ids.get(k), leased=leased) for k in memory_keys),
        return_exceptions=True,
    )
    erased: list[str] = []
    for memory_key, outcome in zip(memory_keys, got, strict=True):
        if isinstance(outcome, BaseException):
            log.warning("decision purge: lineage links of %s kept: %s", memory_key, outcome)
        else:
            erased.append(memory_key)
    await _relink_holders(org, namespace, erased, moved_to=moved_to, renamed=renamed, leased=leased)
    return erased


__all__ = [
    "LEASE_WAIT_S",
    "SENDS_AT_ONCE",
    "Held",
    "after_rewrite",
    "assert_set",
    "erase_purged",
    "holding",
    "key_named",
    "link_scope",
    "link_set",
    "owner",
    "ready",
    "scope_links",
    "unlinked",
]
