"""Where a search hit's copy came from (`synced_from`): for a hit of a document a source
wrote, the source and its kind of origin, the document's id at the host, when the copy
was last confirmed current and who uploaded it. The same sync state says whether a
worker's copy's source is syncing, which the hit's use guidance serves.

A worker's copy is an assigned source's upload at an address `is_copy_address` accepts in
the hit's namespace, its state under the source's name there, or an MCP worker source's
copy in the namespace's mirror at an address `resource_address` parses, its state under
the mirror and the source's id; the sync's row of either names the host's document id. A
sync's copy at its item's own address (a native kind's item, a crawled page) is the
sync's row that names its source, whose state is under the source's name in the hit's
namespace, or for a mirrored source's copy under the source's id in the mirror: its time
is the kind's own clock (`KindSpec.synced_at`), else the source's last turn without an
error. A repository's file is the code index's row, whose time is unknown ('').

It is filled from the documents the page of hits already read (`hit_documents`), so it
costs no document read of its own, and one read of the sync state of the sources the
copies name per namespace, in the org and namespace that keep each state. A copy at its
item's own address finds its source's id in its namespace's live sources
(`coverage_sources.live_sources`): the read a search's coverage makes and keeps, made
here when no search kept it. A page with no such hit reads neither. A document another
writer wrote, at a copy's address or with the same metadata keys, is no copy: only the
writer's own row says where a copy came from, and no other writer may change what that
row says of its source. A search hit, a ranked chunk and a read of a document are worked
out alike, from what each says of its document (`_Read`).
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.code.domain.index.repo_documents import repo_document_of
from server.core.datetimes import utc_now
from server.core.evidence import SyncedFrom, clean_iso
from server.knowledge.api.models_knowledge import _SearchHit
from server.knowledge.app import coverage_sources
from server.knowledge.app.search import ChunkHit
from server.knowledge.domain import kinds, source_fields
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.assigned_source import copy_source_id, is_copy_address
from server.knowledge.domain.card_tags import REPO_PREFIX
from server.knowledge.domain.kinds.base import last_complete
from server.knowledge.domain.mcp_identity import resource_address
from server.knowledge.domain.mcp_worker_source import WORKER_COPIES, copied_at
from server.knowledge.domain.sources import REPO_DOCUMENTS_ACTOR, SYNC_WORKER_ACTOR, json_object
from server.knowledge.store import sources as store
from server.knowledge.store.documents import DocumentRow, PageDocument
from server.memory.domain.provenance import fenced_class
from server.observability import degradations

log = logging.getLogger(__name__)

# A hit as `knowledge.search` serves it, or a chunk as a search leg ranked it.
type Hit = _SearchHit | ChunkHit
# Each live document's writer and parsed metadata, by the `(namespace, source_uri)` that
# stores it: all of a document that says where a copy came from.
type Writers = Mapping[tuple[str, str], tuple[str, dict[str, Any]]]


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


@dataclass(frozen=True)
class _Read:
    """A document as a hit or a read serves it: the namespace and address it is read at,
    the mirror row that stores it (None for a document stored where it is read), its tags
    and its class. All that says where its copy came from, with its row's writer and
    metadata."""

    namespace: str
    source_uri: str
    stored_at: tuple[str, str] | None
    tags: tuple[str, ...]
    source_class: str

    @classmethod
    def of(cls, hit: Hit) -> _Read:
        """What `hit` reads: a search hit keeps its mirror row as `_stored_at`, a chunk as
        `stored_at`."""
        stored_at = hit._stored_at if isinstance(hit, _SearchHit) else hit.stored_at
        return cls(hit.namespace, hit.source_uri, stored_at, tuple(hit.tags), hit.source_class)


@dataclass(frozen=True)
class _Copy:
    """Where a read's document that may be a worker's copy is stored, and for an MCP
    worker source's copy the source id and resource digest its address names."""

    read: _Read
    namespace: str
    uri: str
    resource: tuple[str, str] | None = None

    def state_name(self, meta: dict[str, Any]) -> str:
        """The name the copy's sync state is kept under in `namespace`: an MCP worker
        source's id in its mirror, an assigned source's name in its namespace."""
        return self.resource[0] if self.resource else _text(meta.get("source_name"))

    def source_id(self) -> str:
        """The id of the source the copy's address names, which its sync state was
        written for."""
        return self.resource[0] if self.resource else copy_source_id(self.uri)

    def synced_at(self, detail: dict[str, Any] | None) -> str:
        """When the copy was last checked, from its source's sync state `detail`: for an
        MCP worker copy when its text last matched the worker's, for an assigned
        source's copy the source's last verified turn."""
        if detail is None:
            return ""
        if self.resource:
            return copied_at(detail, self.resource[1])
        return schedule.turn_state(detail).verified_at

    def synced_from(self, meta: dict[str, Any], detail: dict[str, Any] | None) -> SyncedFrom:
        """Where the copy came from, from its row's `meta` and its source's state."""
        return SyncedFrom(
            name=_text(meta.get("source_name")),
            kind=source_fields.origin_kind(
                meta, worker_copy=True, mcp_copy=self.resource is not None
            ),
            document_id=_text(meta.get(source_fields.DOCUMENT_ID_KEY)),
            synced_at=self.synced_at(detail),
            uploaded_by=_text(meta.get("source_worker_subject")),
        )


@dataclass(frozen=True)
class _Written:
    """A sync's copy at its item's own address: its read, the source's name and kind as
    the row records them, the host's document id and the `(namespace, name, source id)`
    its source's state is kept under (None when the source's id is not known)."""

    read: _Read
    name: str
    kind: str
    document_id: str
    state: tuple[str, str, str] | None

    def synced_from(self, detail: dict[str, Any] | None) -> SyncedFrom:
        """Where the copy came from, its time from its source's state `detail`: the kind's
        own clock for the copy's address, else the source's last turn without an error;
        '' with no state or when the clock does not say."""
        at = None
        if detail is not None:
            spec = kinds.spec(self.kind)
            clock = spec.synced_at if spec is not None else last_complete
            at = clock(detail, self.read.source_uri)
        return SyncedFrom(
            name=self.name,
            kind=self.kind,
            document_id=self.document_id,
            synced_at=clean_iso(at) or "",
        )


def _copy_of(read: _Read) -> _Copy | None:
    """A mirrored read's mirror row when its address is an MCP worker copy's, an assigned
    source's copy at the read's own namespace and address, else None."""
    if read.source_class != "imported":
        return None
    if read.stored_at is not None:
        namespace, uri = read.stored_at
        resource = resource_address(uri)
        return _Copy(read, namespace, uri, resource) if resource else None
    if is_copy_address(read.source_uri):
        return _Copy(read, read.namespace, read.source_uri)
    return None


async def _states(
    org: str, names: dict[str, set[tuple[str, str]]], digests: dict[str, dict[str, set[str]]]
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """The sync state detail of each `(namespace, name, source id)` that has one, `names`
    being each namespace's (name, source id) pairs; of an MCP worker source's copies map,
    only the entries of `digests` ({namespace: {name: digests}}). A state that cannot be
    read leaves its sources out, so their copies read as never checked."""
    found: dict[tuple[str, str, str], dict[str, Any]] = {}
    for namespace, wanted in names.items():
        entries = {name: {WORKER_COPIES: held} for name, held in digests.get(namespace, {}).items()}
        try:
            states = await store.read_states_by_id(org, namespace, wanted, entries=entries)
        except Exception as e:  # noqa: BLE001 — the hit is the answer; its age is left empty
            degradations.partial("knowledge", "synced_at_unread", e)
            log.warning("sync state unread: %s", type(e).__name__)
            continue
        for (name, source_id), state in states.items():
            found[namespace, name, source_id] = json_object(state["detail"])
    return found


def _worker_copies(reads: Iterable[_Read], writers: Writers) -> list[tuple[_Copy, dict[str, Any]]]:
    """Each of `reads` that reads a worker's copy, with its document's metadata: a live
    document of `writers` at the copy's address that the sync wrote and whose metadata
    names the host's document id."""
    out: list[tuple[_Copy, dict[str, Any]]] = []
    for r in reads:
        if (c := _copy_of(r)) is None:
            continue
        actor, meta = writers.get((c.namespace, c.uri), ("", {}))
        if actor == SYNC_WORKER_ACTOR and _text(meta.get(source_fields.DOCUMENT_ID_KEY)):
            out.append((c, meta))
    return out


def _wanted(
    copies: Sequence[tuple[_Copy, dict[str, Any]]],
) -> tuple[dict[str, set[tuple[str, str]]], dict[str, dict[str, set[str]]]]:
    """The (name, source id) pairs whose states `copies` read, per namespace, and the
    digests of the MCP worker copies among them ({namespace: {name: digests}})."""
    names: dict[str, set[tuple[str, str]]] = {}
    digests: dict[str, dict[str, set[str]]] = {}
    for c, meta in copies:
        if name := c.state_name(meta):
            names.setdefault(c.namespace, set()).add((name, c.source_id()))
            if c.resource:
                digests.setdefault(c.namespace, {}).setdefault(name, set()).add(c.resource[1])
    return names, digests


async def _named(
    org: str, reads: Iterable[_Read], writers: Writers
) -> list[tuple[_Copy, dict[str, Any], dict[str, Any] | None]]:
    """Each of `reads` that reads a worker's copy (`_worker_copies`), with its document's
    metadata and its source's sync state detail (None when the state has no row or was
    not read). The states are read once per namespace that stores such a copy (in
    Postgres mode once more for each further source id a name there has,
    `store.read_states_by_id`), and not at all when there is none."""
    named = _worker_copies(reads, writers)
    if not named:
        return []
    states = await _states(org, *_wanted(named))
    return [
        (c, meta, states.get((c.namespace, c.state_name(meta), c.source_id()))) for c, meta in named
    ]


def _own_rows(reads: Iterable[_Read], writers: Writers) -> list[tuple[_Read, str, dict[str, Any]]]:
    """Each imported read stored at no worker copy's address whose live row in `writers`
    a sync or the code index wrote, with the row's writer and metadata. A copy's address
    is a worker's alone: a row there that `_worker_copies` does not take is no copy."""
    out = []
    for r in reads:
        if r.source_class != "imported":
            continue
        at = r.stored_at or (r.namespace, r.source_uri)
        if is_copy_address(at[1]) or resource_address(at[1]):
            continue
        actor, meta = writers.get(at, ("", {}))
        if actor in (SYNC_WORKER_ACTOR, REPO_DOCUMENTS_ACTOR):
            out.append((r, actor, meta))
    return out


async def _source_ids(org: str, namespaces: set[str]) -> dict[tuple[str, str], str]:
    """{(namespace, name): source id} of the live sources of `namespaces`, from the read
    a search's coverage makes and keeps (`coverage_sources.live_sources`), made here when
    no search kept it; {} when it fails, noted, so the copies of those namespaces read no
    state."""
    if not namespaces:
        return {}
    try:
        return await coverage_sources.live_sources(org, sorted(namespaces))
    except Exception as e:  # noqa: BLE001 — the hit is the answer; its age is left empty
        degradations.partial("knowledge", "synced_at_unread", e)
        log.warning("source ids unread: %s", type(e).__name__)
        return {}


async def _written(org: str, rows: Sequence[tuple[_Read, str, dict[str, Any]]]) -> list[_Written]:
    """The sync's copies among `rows` (`_own_rows`): a row of the sync that names its
    source. A mirrored copy's state is its source's in the mirror, under the source id its
    stored address ends in; any other copy's is under its source's name in the read's
    namespace, for the id of the live source of that name."""
    synced = [
        (r, name, meta)
        for r, actor, meta in rows
        if actor == SYNC_WORKER_ACTOR and (name := _text(meta.get("source_name")))
    ]
    ids = await _source_ids(org, {r.namespace for r, _, _ in synced if r.stored_at is None})
    out = []
    for r, name, meta in synced:
        if r.stored_at is not None:
            mirror, uri = r.stored_at
            source_id = uri.rpartition("#")[2]
            state = (mirror, source_id, source_id) if source_id else None
        else:
            source_id = ids.get((r.namespace, name), "")
            state = (r.namespace, name, source_id) if source_id else None
        out.append(
            _Written(
                read=r,
                name=name,
                kind=source_fields.origin_kind(meta),
                document_id=_text(meta.get(source_fields.DOCUMENT_ID_KEY))
                or _text(meta.get("ingested_from")),
                state=state,
            )
        )
    return out


def _freshness(copy: _Copy, detail: dict[str, Any] | None, now: datetime) -> str:
    return schedule.source_freshness(
        detail, worker_copy_digest=copy.resource[1] if copy.resource else None, now=now
    )


async def _origins(
    org: str, reads: Collection[_Read], writers: Writers
) -> dict[_Read, tuple[SyncedFrom, str]]:
    """Where the copy each of `reads` reads came from, for each that reads a copy a source
    wrote: a worker's copy, a sync's copy at its item's own address, a repository's file.
    With it, whether a worker's copy's source is syncing: `unknown` when its state has no
    row or was not read, '' for any other copy. A document another actor wrote is no
    copy: only the writer's own row in `writers` says where a copy came from. The states
    of every copy are read together, once per namespace."""
    copies = _worker_copies(reads, writers)
    names, digests = _wanted(copies)
    taken = {c.read for c, _ in copies}
    rows = _own_rows([r for r in reads if r not in taken], writers)
    written = await _written(org, rows)
    for w in written:
        if w.state is not None:
            names.setdefault(w.state[0], set()).add(w.state[1:])
    states = await _states(org, names, digests) if names else {}
    now = utc_now()
    found: dict[_Read, tuple[SyncedFrom, str]] = {}
    for c, meta in copies:
        detail = states.get((c.namespace, c.state_name(meta), c.source_id()))
        found[c.read] = (c.synced_from(meta, detail), _freshness(c, detail, now))
    for w in written:
        found[w.read] = (w.synced_from(states.get(w.state) if w.state else None), "")
    for r, actor, _meta in rows:
        if actor == REPO_DOCUMENTS_ACTOR and (repo := repo_document_of(r.source_uri, r.tags)):
            repo_file = SyncedFrom(name=REPO_PREFIX + repo[0], kind=source_fields.REPO_FILE_KIND)
            found[r] = (repo_file, "")
    return found


async def fill(org: str, hits: list[_SearchHit], writers: Writers) -> None:
    """Set `synced_from` on each of `hits` that reads a copy a source wrote, and on each
    worker's copy whether its source is syncing (`_source_state`), by `_origins`.
    `writers` holds the writer and parsed metadata of the page's live documents. Several
    hits of one document are worked out once."""
    reads = [_Read.of(h) for h in hits]
    found = await _origins(org, dict.fromkeys(reads), writers)
    for h, r in zip(hits, reads, strict=True):
        if (origin := found.get(r)) is not None:
            h.synced_from, h._source_state = origin


async def source_states(
    org: str, hits: Sequence[Hit], documents: Mapping[tuple[str, str], PageDocument]
) -> dict[tuple[str, str], str]:
    """Whether the source of each of `hits` that may be a worker's copy is syncing, by
    the `(namespace, source_uri)` that stores the hit's document: what `fill` keeps as
    `_source_state` for a copy the sync wrote, and '' for a hit whose document in
    `documents` is no such copy. A hit that can be no copy has no entry."""
    reads = [_Read.of(h) for h in hits]
    found = {(c.namespace, c.uri): "" for r in reads if (c := _copy_of(r)) is not None}
    writers = {
        at: (row["actor"], json_object(row["metadata"]))
        for at in found
        if (row := documents.get(at)) is not None
    }
    now = utc_now()
    for c, _meta, detail in await _named(org, reads, writers):
        found[c.namespace, c.uri] = _freshness(c, detail, now)
    return found


async def of_document(
    org: str,
    namespace: str,
    source_uri: str,
    row: DocumentRow,
    metadata: dict[str, Any],
    *,
    mirrored: bool,
) -> SyncedFrom | None:
    """Where the document `row` holds came from, read in `namespace` at `source_uri` (for
    a mirrored copy, the reader's namespace and the item's address) with `metadata` its
    parsed metadata: what `fill` sets on a search hit of it, by the same rules from the
    same sync state, so the hit and the read of its document name the same origin. None
    for a document no source wrote, which reads nothing."""
    stored = (row.namespace, row.source_uri)
    # The class a hit of the document names (`search._provenance`), so both read one origin.
    named = fenced_class(row.source_class)
    read = _Read(namespace, source_uri, stored if mirrored else None, tuple(row.tags), named)
    origin = (await _origins(org, [read], {stored: (row.actor, metadata)})).get(read)
    return origin[0] if origin is not None else None


__all__ = ["Hit", "fill", "of_document", "source_states"]
