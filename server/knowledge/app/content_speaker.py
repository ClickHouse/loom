"""What a speaker erasure reads and writes of a content namespace
(docs/architecture/content-shards.md#erasure). Postgres mode only: a step reaches a shard
only through a namespace's directory row, which only the Postgres authority has, and
ClickHouse-only and Loom Lite never import this module.

The speaker saga decides; this module reads and writes. It finds the documents whose turn
maps, at any version, carry one of the person's speaker keys, by the HMACs a shard keeps of
them under the org's speaker key (`shard_keys`, `found`); loads each with the newest head
row of every stored version and its head's text, turn map and permission list (`load`), or
those rows alone (`stored`, `heads`); writes a head's rewrite as the document's next version
through the content writer (`rewrite`); and ends the versions that held the person's words
with `erased` heads (`end`), which the masking pass takes with their rows. A document an
active legal hold names (`held`) keeps a wait per hold naming the step's scope (`wait`,
`waited`), which the release leg runs (`content_erasure.finish_waits`).
"""

from __future__ import annotations

import json
import time
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from server.core import content_directory, pg
from server.core.content_directory import Entry
from server.core.datetimes import naive_utc_now
from server.core.errors import BackendUnavailableError, HoldsUnreadableError, NamespaceRestoring
from server.core.listed_names import quoted_name
from server.erasure.domain.held_scope import SPEAKER_WAIT
from server.knowledge.app import (
    content_documents,
    content_erasure,
    content_holds,
    removal_audit,
    speaker_documents,
    window_settings,
    writes,
)
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.app.speaker_documents import LoadedDoc, PlannedRewrite
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_cutover as cc
from server.knowledge.domain import content_seal, convert, segments
from server.knowledge.domain.access_groups import GROUP_ZERO, Group, copy_list
from server.knowledge.domain.chunking import turn_spans
from server.knowledge.domain.content_batch import StoredHead
from server.knowledge.domain.content_seal import SpeakerKey, doc_address
from server.knowledge.domain.discussion import TurnMap
from server.knowledge.domain.document_links import target_key
from server.knowledge.domain.sources import SOURCE_METADATA_OWNERS
from server.knowledge.domain.speaker_text import SPEAKER_ERASURE_ACTOR
from server.knowledge.store import access_groups as group_store
from server.knowledge.store import (
    discussion_turns,
    shard_holds,
    shard_segments,
    shard_speaker,
    shard_writes,
    source_keys,
)
from server.knowledge.store.documents import DocumentRow, build_document_row
from server.knowledge.store.pg_documents import HeadMoved, decode_row

# Documents one key read finds on a shard.
FOUND_PAGE = 1_000  # not a setting: as the saga's reads past the preview

# The states whose version no erasure ends again: an ended one, and one whose batch did not
# land, which the masking pass takes.
_ENDED = frozenset({"erased", cb.WITHDRAWN})

# The head columns a document row takes from its version's newest head row.
_HEAD_FIELDS = (
    "title",
    "tags",
    "agent",
    "user_id",
    "session_id",
    "revision",
    "actor",
    "source_class",
    "author_kind",
    "hidden_checked",
    "hidden_visible_by",
    "hidden_visible_at",
    "published_by",
    "protected_by",
    "protected_at",
    "protected_channel",
    "input_namespaces",
    "label_set_id",
    "reach_removed",
    "derived_from_run",
)


async def speaker_key(org: str) -> SpeakerKey | None:
    """`org`'s speaker key; None when it has none, made with its first namespace placement,
    so no shard holds a turn of it."""
    async with pg.connection() as conn:
        return await source_keys.speaker_key(conn, org)


async def shard_keys(org: str, keys: Collection[str]) -> dict[str, str] | None:
    """Each of the speaker keys `keys` -> the HMAC content shards keep of it under `org`'s
    speaker key; None when the org has no speaker key."""
    key = await speaker_key(org)
    if key is None:
        return None
    ordered = sorted(set(keys))
    return dict(zip(ordered, content_seal.speaker_hmacs(key, ordered), strict=True))


async def placed(org: str, namespaces: Sequence[str] | None = None) -> list[Entry]:
    """The directory rows of `namespaces` (every one of `org`'s with None) on content shards,
    a namespace being dropped left to its own erasure. NamespaceRestoring while one is being
    restored: its leases would refuse the step's writes and its reads may miss a document,
    and the step or the preview runs again once the restore ends."""
    entries = await content_directory.org_entries(org, namespaces)
    for e in entries:
        if e.state == "restoring":
            raise NamespaceRestoring(
                f"content namespace {quoted_name(e.namespace)} is being restored: the "
                "erasure runs again once the restore ends"
            )
    return [e for e in entries if e.state != "dropping"]


async def found(
    entry: Entry, keys: Sequence[str], *, skip: Collection[str] = ()
) -> AsyncIterator[list[str]]:
    """The addresses of `entry`'s documents with a turn map, at any version, that carries
    one of `keys`, but those of `skip`, a key read at a time: on each shard of the namespace
    the documents it owns, FOUND_PAGE a read, in key order."""
    for shard_id in entry.shard_ids():
        c = await content_directory.writer_client(shard_id)
        owned = content_directory.owned_keys([entry], shard_id)
        after = None
        while True:
            named = await shard_speaker.naming(
                c, entry.org_id, entry.ns_id, keys, FOUND_PAGE, after=after, owned=owned
            )
            if uris := [uri for _key, uri in named if uri not in skip]:
                yield uris
            if len(named) < FOUND_PAGE:
                break
            after = named[-1][0]


async def names_any(entry: Entry, keys: Sequence[str]) -> bool:
    """Whether a turn map of one of `entry`'s documents, at any version, carries one of
    `keys`: one key read of at most one row a shard, the first shard that finds one
    ending it."""
    for shard_id in entry.shard_ids():
        c = await content_directory.writer_client(shard_id)
        owned = content_directory.owned_keys([entry], shard_id)
        if await shard_speaker.naming(c, entry.org_id, entry.ns_id, keys, 1, owned=owned):
            return True
    return False


@dataclass(frozen=True)
class ShardDocument:
    """A document as a speaker step reads it: the newest head row of each stored version,
    its head (None when it has none: erased or taken back), live or deleted, the document
    row main would hold of that head, with its text (`superseded_at` set for a deleted one;
    None when only the heads were read, or the text does not open), and its turn map (None
    too when the head holds no turn map, stored or read from a discussion's text)."""

    source_uri: str
    heads: tuple[StoredHead, ...]
    head: StoredHead | None
    loaded: LoadedDoc | None = None
    row: DocumentRow | None = None

    def open_versions(self) -> list[StoredHead]:
        """The versions no erasure ended, oldest first."""
        return sorted(
            (h for h in self.heads if h.state not in _ENDED), key=lambda h: h.content_version
        )

    def ends(self, keep: int | None = None) -> list[tuple[str, int]]:
        """(source_uri, content_version) of each version no erasure ended, but `keep`."""
        return [
            (self.source_uri, h.content_version)
            for h in self.open_versions()
            if h.content_version != keep
        ]

    def _head_version(self) -> int | None:
        return self.head.content_version if self.head is not None else None

    def ends_below(self) -> list[tuple[str, int]]:
        """`ends`, the head kept."""
        return self.ends(keep=self._head_version())

    def ends_through(self, revision: int) -> list[tuple[str, int]]:
        """`ends` of the versions at `revision` or below: one above it is a write the
        erasure never judged."""
        return [
            (self.source_uri, h.content_version)
            for h in self.open_versions()
            if h.revision <= revision
        ]

    def ends_at(self, revisions: Collection[int]) -> list[tuple[str, int]]:
        """`ends` of the versions at `revisions`, the head kept."""
        return [
            (self.source_uri, h.content_version)
            for h in self.open_versions()
            if h.revision in revisions and h.content_version != self._head_version()
        ]

    def ends_of(self, versions: Collection[int]) -> list[tuple[str, int]]:
        """`ends` of `versions`."""
        return [
            (self.source_uri, h.content_version)
            for h in self.open_versions()
            if h.content_version in versions
        ]

    def newest(self) -> int:
        """The newest version stored: the one a wait of the document is carried on."""
        return max(h.content_version for h in self.heads)


async def stored(entry: Entry, doc_keys: Collection[bytes]) -> dict[bytes, ShardDocument]:
    """Each of `doc_keys` that has a stored version on `entry`'s shards, by key, with no
    text: the newest head row of every version, read on the writer service of the
    document's shard."""
    found: list[StoredHead] = []
    for shard_id, by_key in sorted(_by_shard(entry, doc_keys).items()):
        c = await content_directory.writer_client(shard_id)
        found += await shard_writes.heads_of(c, entry.org_id, entry.ns_id, list(by_key))
    return {
        key: ShardDocument(str(hs[0].row["source_uri"]), tuple(hs), cb.current(hs))
        for key, hs in cb.by_document(found).items()
    }


def _by_shard(entry: Entry, doc_keys: Collection[bytes]) -> dict[int, list[bytes]]:
    by_shard: dict[int, list[bytes]] = defaultdict(list)
    for key in doc_keys:
        by_shard[entry.shard_of(key)].append(key)
    return by_shard


async def heads(entry: Entry, uris: Sequence[str]) -> dict[str, ShardDocument]:
    """`stored` of `uris`, by address."""
    docs = await stored(entry, [doc_address(u) for u in uris])
    return {d.source_uri: d for d in docs.values()}


async def load(entry: Entry, uris: Sequence[str]) -> dict[str, ShardDocument]:
    """`load_keys` of `uris`."""
    return await load_keys(entry, [doc_address(u) for u in uris])


async def load_keys(entry: Entry, doc_keys: Collection[bytes]) -> dict[str, ShardDocument]:
    """Each of `doc_keys` that has a stored version on `entry`'s shards, by address: its
    heads (`stored`) and its head's text, sealed metadata and turn map, and a live head's
    permission list. BackendUnavailableError when a live head's text does not read whole,
    as a search replica behind the writer answers, and the step runs again; a deleted head
    whose text no longer opens loads with no turn map."""
    docs = {d.source_uri: d for d in (await stored(entry, doc_keys)).values()}
    current = {uri: d.head for uri, d in docs.items()}
    at = {uri: (h.content_version, False) for uri, h in current.items() if h is not None}
    versions = await shard_segments.versions_at(entry.org, entry.namespace, at, sealed=True)
    unread = [u for u, h in current.items() if h and h.state == "live" and u not in versions]
    if unread:
        raise BackendUnavailableError(
            f"{len(unread)} documents of content namespace {quoted_name(entry.namespace)} "
            "did not read whole: the erasure runs again",
            retry_after_s=5,
        )
    read = {u: (doc_address(u), v) for u, (v, _) in at.items() if u in versions}
    maps = await _turn_maps(entry, read, versions)
    lists = await _access_lists(
        entry, {u: h for u, h in current.items() if h and h.state == "live"}
    )
    deleted = await _deleted_at(entry, [h for h in current.values() if h and h.state == "deleted"])
    out: dict[str, ShardDocument] = {}
    for uri, d in docs.items():
        if d.head is None or uri not in versions:
            out[uri] = d
            continue
        row = _document_row(entry, uri, d.head, versions[uri], lists.get(uri, ""))
        if d.head.state == "deleted":
            at_ = deleted.get((d.head.doc_key, d.head.content_version))
            row = row.model_copy(update={"superseded_at": at_ or naive_utc_now()})
        out[uri] = replace(d, loaded=speaker_documents.loaded_doc(row, maps.get(uri)), row=row)
    return out


async def _deleted_at(entry: Entry, heads: Sequence[StoredHead]) -> dict[tuple[bytes, int], Any]:
    """When each of the deleted `heads` was deleted, by (doc_key, content_version)."""
    by_shard: dict[int, list[tuple[bytes, int]]] = defaultdict(list)
    for h in heads:
        by_shard[entry.shard_of(h.doc_key)].append((h.doc_key, h.content_version))
    found: dict[tuple[bytes, int], Any] = {}
    for shard_id, versions in sorted(by_shard.items()):
        c = await content_directory.writer_client(shard_id)
        found |= await shard_speaker.deleted_at(c, entry.org_id, entry.ns_id, versions)
    return found


async def _access_lists(entry: Entry, heads: Mapping[str, StoredHead]) -> dict[str, str]:
    """The permission list of each of `heads` whose group holds one, a mirror's copy, as
    main stores it (`access_groups.copy_list`): its group's stored list with the time its
    source read it, the head's `access_checked_at`. A namespace-wide group holds none."""
    by_shard: dict[int, set[bytes]] = defaultdict(set)
    for h in heads.values():
        if (gid := bytes(h.row["access_group"])) != GROUP_ZERO:
            by_shard[entry.shard_of(h.doc_key)].add(gid)
    groups: dict[bytes, Group] = {}
    for shard_id, gids in sorted(by_shard.items()):
        c = await content_directory.writer_client(shard_id)
        groups |= await group_store.stored_groups(c, entry.org_id, entry.ns_id, gids)
    out: dict[str, str] = {}
    for uri, h in heads.items():
        gid = bytes(h.row["access_group"])
        if gid == GROUP_ZERO:
            continue
        group = groups.get(gid)
        if group is None:
            raise RuntimeError("a stored version's access group is not on its shard")
        if group.access_json:
            out[uri] = copy_list(group.access_json, str(h.row["access_checked_at"]))
    return out


def _document_row(
    entry: Entry, uri: str, head: StoredHead, version: shard_segments.Version, access_json: str
) -> DocumentRow:
    """The document row main would hold of `head`'s version: its sealed metadata, its head
    columns, its text and its permission list `access_json`."""
    fields = {c: head.row[c] for c in _HEAD_FIELDS if c in head.row}
    return DocumentRow.model_validate(
        {
            "doc_id": str(uuid.uuid4()),
            "ingested_at": naive_utc_now(),
            **decode_row(version.sealed),
            **fields,
            "tags": list(fields.get("tags") or ()),
            "org": entry.org,
            "namespace": entry.namespace,
            "source_uri": uri,
            "content": segments.join(version.segments),
            "content_sha256": head.content_sha256,
            "version": head.content_version,
            "superseded_at": None,
            "access_json": access_json,
        }
    )


async def _turn_maps(
    entry: Entry,
    at: Mapping[str, tuple[bytes, int]],
    versions: Mapping[str, shard_segments.Version],
) -> dict[str, TurnMap]:
    """The stored turn map of each version of `at` that has one, its sealed columns opened
    under the version's document key."""
    by_shard: dict[int, list[tuple[bytes, int]]] = defaultdict(list)
    for doc_key, version in at.values():
        by_shard[entry.shard_of(doc_key)].append((doc_key, version))
    rows: dict[tuple[bytes, int], dict[str, Any]] = {}
    for shard_id, part in sorted(by_shard.items()):
        c = await content_directory.writer_client(shard_id)
        rows |= await shard_speaker.turn_rows(c, entry.org_id, entry.ns_id, part)
    out = {}
    for uri, (doc_key, version) in at.items():
        row = rows.get((doc_key, version))
        if row is not None:
            opened = cb.open_carried(
                "discussion_turns",
                {**row, "doc_key": doc_key, "content_version": version},
                versions[uri].key,
                entry.org_id,
                entry.ns_id,
            )
            out[uri] = discussion_turns.turn_map_of(opened, with_turns=True)
    return out


async def documents_from(
    org: str, items: Sequence[tuple[str, str]]
) -> list[tuple[str, str, str, str]]:
    """(namespace, address, item namespace, item address) of each document of `org`'s
    namespaces on content shards with a live `derived_from` edge naming one of `items`
    ((namespace, address) of the person's items): every document built from an item there,
    as `derived_rows.documents_from` finds those of main. An edge whose key matches no item
    (a collision) names nothing. One key read a shard, FOUND_PAGE rows a statement."""
    keyed = {(ns, target_key(org, ns, uri)): (ns, uri) for ns, uri in items}
    entries = await placed(org) if keyed else []
    found: set[tuple[str, str, str, str]] = set()
    by_shard: dict[int, list[Entry]] = defaultdict(list)
    for e in entries:
        for shard_id in e.shard_ids():
            by_shard[shard_id].append(e)
    for shard_id, on in sorted(by_shard.items()):
        c = await content_directory.writer_client(shard_id)
        names = {e.ns_id: e.namespace for e in on}
        owned = content_directory.owned_keys(on, shard_id)
        links = await shard_speaker.derived_from(
            c, on[0].org_id, sorted(names), sorted(keyed), FOUND_PAGE, owned=owned
        )
        for ns_id, uri, target in links:
            if (item := keyed.get(target)) is not None:
                found.add((names[ns_id], uri, *item))
    return sorted(found)


async def revisions_below(
    entry: Entry, below: Mapping[str, int]
) -> AsyncIterator[list[tuple[str, int, tuple[str, str]]]]:
    """Each version of the documents of `below` (address -> the revision it is read below)
    that no erasure ended, (address, revision, (title, text)), by address and then oldest
    first, one version of each document a read: what a derived document its writer deleted,
    or a kept one's scrub, is judged by, as `derived_rows.revisions_below` reads main's. An
    address the caller drops from `below` between pages is read no further, and a version
    whose text no longer opens is left out."""
    docs = await heads(entry, sorted(below))
    todo = {
        uri: [h for h in d.open_versions() if h.revision < below[uri]]
        for uri, d in docs.items()
        if uri in below
    }
    while todo := {u: hs for u, hs in todo.items() if hs and u in below}:
        at = {u: (hs.pop(0).content_version, False) for u, hs in todo.items()}
        read = await shard_segments.versions_at(entry.org, entry.namespace, at)
        page = []
        for uri, (version, _) in sorted(at.items()):
            if (v := read.get(uri)) is None:
                continue
            h = next(h for h in docs[uri].heads if h.content_version == version)
            page.append(
                (uri, h.revision, (str(h.row.get("title") or ""), segments.join(v.segments)))
            )
        if page:
            yield page


async def head_facts(entry: Entry, uris: Sequence[str]) -> dict[str, HeadFacts]:
    """The facts of each head of `uris` on `entry`'s shards, live or deleted, as
    `document_state.head_facts` reads main's: its content version, whether it is deleted, its
    owner, revision and tags. A shard keeps no document id, nor the metadata's plain text
    beside its head."""
    return {
        uri: HeadFacts(
            version=d.head.content_version,
            deleted=d.head.state == "deleted",
            superseded_at=None,
            user_id=str(d.head.row.get("user_id") or "-"),
            doc_id="",
            revision=d.head.revision,
            metadata={},
            tags=d.head.tags,
        )
        for uri, d in (await heads(entry, uris)).items()
        if d.head is not None
    }


async def held(entry: Entry, uris: Collection[str]) -> dict[str, tuple[int, ...]]:
    """The numbers of the namespace's active legal holds that name each of `uris` one
    names. HoldsUnreadableError when the holds cannot be read: every document is held."""
    holds = await content_holds.read(entry)
    if not holds.any():
        return {}
    address = {doc_address(u): u for u in uris}
    found: dict[str, tuple[int, ...]] = {}
    for shard_id, keys in sorted(_by_shard(entry, address).items()):
        c = await content_directory.writer_client(shard_id)
        named = await shard_holds.named(c, entry.org_id, entry.ns_id, holds.shard, keys)
        found |= {address[k]: numbers for k, numbers in named.items()}
    return found


async def waited(entry: Entry, erasure_id: str, uris: Collection[str]) -> set[str]:
    """Those of `uris` that a wait of the erasure `erasure_id`, of any of its steps, keeps on
    `entry`'s shards for its hold's release."""
    erasure = uuid.UUID(erasure_id)
    address = {doc_address(u): u for u in uris}
    found: set[str] = set()
    for shard_id, keys in sorted(_by_shard(entry, address).items()):
        c = await content_directory.writer_client(shard_id)
        waits = await shard_holds.waited(c, entry.org_id, entry.ns_id, erasure, keys)
        found |= {address[k] for k in waits}
    return found


@dataclass(frozen=True)
class Wait:
    """A document an active legal hold keeps from a speaker erasure's step: the holds that
    name it, and the versions the release ends (none for a scope whose release reads the
    heads as they are then)."""

    doc: ShardDocument
    holds: tuple[int, ...]
    versions: tuple[int, ...] = ()


@dataclass(frozen=True)
class Freed:
    """A document whose `speaker` waits no hold names any more: the holds they named, and
    the decisions they record, which its release purges."""

    holds: tuple[int, ...]
    decision_keys: frozenset[str] = frozenset()


async def wait(entry: Entry, erasure_id: str, scope_type: str, waits: Sequence[Wait]) -> None:
    """A `hold_waits` row of scope `scope_type` per hold of each of `waits`, carried
    through the writer (`_carry_waits`). A row keeps the decision keys the row it replaces
    holds, whatever its scope, as the cell's `record_waits` keeps them. The release leg runs
    it once no hold names the document (`content_erasure.finish_waits`)."""
    if not waits:
        return
    erasure = uuid.UUID(erasure_id)
    kept = await _decision_keys(entry, erasure, [doc_address(w.doc.source_uri) for w in waits])
    docs = []
    for w in waits:
        key = doc_address(w.doc.source_uri)
        rows = [
            content_holds.wait_row(
                entry,
                hold,
                erasure,
                key,
                "-",
                done=False,
                scope_type=scope_type,
                versions=w.versions,
                decision_keys=kept.get((hold, key), ()),
            )
            for hold in w.holds
        ]
        docs.append((w.doc, rows))
    await _carry_waits(entry, docs)


async def _carry_waits(
    entry: Entry, docs: Sequence[tuple[ShardDocument, Sequence[dict[str, Any]]]]
) -> None:
    """The `hold_waits` rows of each document of `docs` carried through the writer on its
    newest version, so the batch log a restore replays holds them."""
    await content_erasure.write_waits(
        entry,
        [
            cb.Entry(
                d.source_uri,
                cb.Op.CARRY,
                content_version=d.newest(),
                rows={"hold_waits": tuple(rows)},
            )
            for d, rows in docs
        ],
    )


async def _decision_keys(
    entry: Entry, erasure: uuid.UUID, doc_keys: Collection[bytes]
) -> dict[tuple[int, bytes], tuple[str, ...]]:
    """The decision keys the rows of `erasure` of `doc_keys` hold on `entry`'s shards, by
    (hold, doc_key)."""
    found: dict[tuple[int, bytes], tuple[str, ...]] = {}
    for shard_id, keys in sorted(_by_shard(entry, doc_keys).items()):
        c = await content_directory.writer_client(shard_id)
        found |= await shard_holds.decision_keys(c, entry.org_id, entry.ns_id, erasure, keys)
    return found


async def note_decisions(
    entry: Entry, erasure_id: str, d: ShardDocument, freed: Freed, keys: Collection[str]
) -> None:
    """The `speaker` waits of `freed`, of the document `d`, written again naming `keys`
    too, through the writer as `wait` writes them, before the purge of those decisions,
    which deletes their heads first: a purge left unconfirmed is tried again by key, after
    a restore's replay too, as `hold_waits.note_decision_keys` does on the cell."""
    erasure = uuid.UUID(erasure_id)
    rows = [
        content_holds.wait_row(
            entry,
            hold,
            erasure,
            doc_address(d.source_uri),
            "-",
            done=False,
            scope_type=SPEAKER_WAIT,
            decision_keys=keys,
        )
        for hold in freed.holds
    ]
    await _carry_waits(entry, [(d, rows)])


async def rewrite(entry: Entry, key: SpeakerKey, d: LoadedDoc, planned: PlannedRewrite) -> bool:
    """`planned`, the rewrite of the live head `d` loaded, written through the content writer
    as the document's next version over that head, under its permission list, with the
    rewrite's turn map (its speaker keys as HMACs under `key`, the org's speaker key) and
    quoted sections, as a source owns it when one does (`SOURCE_METADATA_OWNERS`), else as
    the speaker erasure. The org's quotas never refuse it. The rows a write derives from a
    document's text other than its turn map are not carried: the old version's hold the
    person's words. False, having written nothing, when the head moved, or was deleted,
    ended or taken back, since it was loaded. MoveHoldsWriters while a move holds the
    writers, HoldsUnreadableError when the writer cannot read the holds, and
    BackendUnavailableError for any other refusal: the step runs again."""
    r = planned.rewrite
    actor = d.row.actor if d.row.actor in SOURCE_METADATA_OWNERS else SPEAKER_ERASURE_ACTOR
    row = dict(
        build_document_row(
            d.row,
            content=r.text,
            title=r.title,
            description=convert.description_of(r.text),
            tags=list(planned.tags),
            metadata=json.dumps(planned.metadata),
            revision=d.row.revision + 1,
            version=time.time_ns(),
            actor=actor,
            source_class=d.row.source_class or "asserted",
            change_note="",
            access_json=d.row.access_json,
        )
    )
    if r.unfurled is not None:
        row["unfurl_json"] = r.unfurled.json(row_sha256=str(row["content_sha256"]))
    shape = replace(window_settings.stored_shape(row), turns=turn_spans(r.turn_map))
    chunks = await writes.plan_text(r.text, shape=shape, unfurled=r.unfurled)
    owner = DocumentRow.model_validate(row)
    turns = {**discussion_turns.turn_row(owner, r.turn_map, version=time.time_ns())}
    turns["doc_id"] = uuid.UUID(owner.doc_id)
    uri = d.source_uri
    carried = cc.carried_row(
        "discussion_turns", turns, lambda keys: content_seal.speaker_hmacs(key, keys)
    )
    try:
        async with content_erasure.writers_moved(entry):
            refused = await content_documents.commit(
                [row],
                over={uri: d.row.version},
                texts={uri: content_documents.Text(chunks=chunks)},
                carried={uri: {"discussion_turns": [carried]}},
                rewrite=True,
            )
    except HeadMoved:
        return False
    error = refused.get(uri)
    if error is None:
        return True
    if isinstance(error, HeadMoved):
        return False
    if isinstance(error, HoldsUnreadableError):
        raise error
    raise BackendUnavailableError(
        "a content writer refused a speaker erasure's rewrite: the erasure runs again",
        retry_after_s=5,
    ) from error


async def end(
    entry: Entry,
    ends: Sequence[tuple[str, int]],
    *,
    kept: Collection[str],
    erasure_id: str,
    actor: str,
) -> None:
    """An `erased` head for each (source_uri, content_version) of `ends`
    (`content_erasure.end_versions`), and a `knowledge.document.purged` row naming the
    erasure for each document, with `older_versions` for one of `kept`, whose head stays."""
    if not ends:
        return
    await content_erasure.end_versions(entry, ends)
    await removal_audit.audit_removed(
        [
            speaker_documents.removed_row(
                entry.org, entry.namespace, uri, older_versions=uri in kept
            )
            for uri in sorted({uri for uri, _ in ends})
        ],
        event_type=removal_audit.PURGED,
        pass_id=erasure_id,
        actor=actor,
    )


__all__ = [
    "Freed",
    "ShardDocument",
    "Wait",
    "documents_from",
    "end",
    "found",
    "head_facts",
    "heads",
    "held",
    "load",
    "load_keys",
    "names_any",
    "note_decisions",
    "placed",
    "revisions_below",
    "rewrite",
    "shard_keys",
    "speaker_key",
    "stored",
    "wait",
    "waited",
]
