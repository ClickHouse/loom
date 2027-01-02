"""What a speaker erasure reads and writes of a content namespace
(docs/architecture/content-shards.md#erasure). Postgres mode only: a step reaches a shard
only through a namespace's directory row, which only the Postgres authority has, and
ClickHouse-only and Loom Lite never import this module.

The speaker saga decides; this module reads and writes. It finds the documents whose turn
maps, at any version, carry one of the person's speaker keys, by the HMACs a shard keeps of
them under the org's speaker key (`shard_keys`, `found`); loads each with the newest head
row of every stored version and its head's text, turn map and permission list (`load`);
writes a head's rewrite as the document's next version through the content writer
(`rewrite`); and ends the versions that held the person's words with `erased` heads (`end`),
which the masking pass takes with their rows. A document an active legal hold names is
found by `held`.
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
from server.knowledge.app import (
    content_documents,
    content_erasure,
    content_holds,
    removal_audit,
    speaker_documents,
    window_settings,
    writes,
)
from server.knowledge.app.speaker_documents import LoadedDoc, PlannedRewrite
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_cutover as cc
from server.knowledge.domain import content_seal, convert, segments
from server.knowledge.domain.access_groups import GROUP_ZERO, Group, copy_list
from server.knowledge.domain.chunking import turn_spans
from server.knowledge.domain.content_batch import StoredHead
from server.knowledge.domain.content_seal import SpeakerKey, doc_address
from server.knowledge.domain.discussion import TurnMap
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


async def placed(org: str, namespaces: Sequence[str]) -> list[Entry]:
    """The directory rows of `namespaces` on content shards, a namespace being dropped left
    to its own erasure. NamespaceRestoring while one is being restored: its leases would
    refuse the step's writes, and the step runs again once the restore ends."""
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


@dataclass(frozen=True)
class ShardDocument:
    """A document as a speaker step reads it: the newest head row of each stored version,
    its head (None when it has none: erased or taken back), live or deleted, and that head's
    text and turn map (None when the head holds no turn map, stored or read from a
    discussion's text)."""

    source_uri: str
    heads: tuple[StoredHead, ...]
    head: StoredHead | None
    loaded: LoadedDoc | None

    def ends(self, keep: int | None = None) -> list[tuple[str, int]]:
        """(source_uri, content_version) of each version no erasure ended, but `keep`."""
        return [
            (self.source_uri, h.content_version)
            for h in sorted(self.heads, key=lambda h: h.content_version)
            if h.state not in _ENDED and h.content_version != keep
        ]


async def load(entry: Entry, uris: Sequence[str]) -> dict[str, ShardDocument]:
    """Each of `uris` on `entry`'s shards: the newest head row of every version, read on the
    writer service of the document's shard, and the head's text, sealed metadata and turn
    map, and a live head's permission list. BackendUnavailableError when a live head's text
    does not read whole, as a search replica behind the writer answers, and the step runs
    again; a deleted head whose text no longer opens loads with no turn map."""
    keys = {doc_address(u): u for u in uris}
    by_shard: dict[int, list[bytes]] = defaultdict(list)
    for key in keys:
        by_shard[entry.shard_of(key)].append(key)
    heads: list[StoredHead] = []
    for shard_id, part in sorted(by_shard.items()):
        c = await content_directory.writer_client(shard_id)
        heads += await shard_writes.heads_of(c, entry.org_id, entry.ns_id, part)
    by_doc = cb.by_document(heads)
    current = {keys[k]: cb.current(by_doc.get(k, [])) for k in keys}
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
    out: dict[str, ShardDocument] = {}
    for key, uri in keys.items():
        head = current[uri]
        loaded = None
        if head is not None and uri in versions:
            row = _document_row(entry, uri, head, versions[uri], lists.get(uri, ""))
            loaded = speaker_documents.loaded_doc(row, maps.get(uri))
        out[uri] = ShardDocument(uri, tuple(by_doc.get(key, ())), head, loaded)
    return out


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
            opened = _opened(entry, doc_key, version, row, versions[uri].key)
            out[uri] = discussion_turns.turn_map_of(opened, with_turns=True)
    return out


# A sealed turn column's value in a row that stores none.
_UNSEALED: Mapping[str, Any] = {
    "recording_link": "",
    "topic": "",
    "participants": "[]",
    "participant_emails": [],
    "turn_speaker": [],
    "turn_permalink": [],
}


def _opened(
    entry: Entry,
    doc_key: bytes,
    version: int,
    row: Mapping[str, Any],
    key: content_seal.DocumentKey,
) -> dict[str, Any]:
    """`row` with each sealed column opened under its cell name, at the place its writer
    sealed it (`content_batch.seal_carried`)."""
    out = dict(row)
    for column in cc.SEALED_COLUMNS["discussion_turns"]:
        sealed = f"{column}{cb.SEALED_SUFFIX}"
        place = content_seal.place(
            "discussion_turns", sealed, entry.org_id, entry.ns_id, doc_key, version, row["revision"]
        )
        stored = out.pop(sealed)
        out[column] = content_seal.unseal(stored, key, place) if stored else _UNSEALED[column]
    return out


async def held(entry: Entry, docs: Collection[ShardDocument]) -> set[str]:
    """The addresses of `docs` an active legal hold of the namespace names.
    HoldsUnreadableError when the holds cannot be read: every document is held."""
    holds = await content_holds.read(entry)
    if not holds.any():
        return set()
    by_shard: dict[int, dict[bytes, str]] = defaultdict(dict)
    for d in docs:
        key = doc_address(d.source_uri)
        by_shard[entry.shard_of(key)][key] = d.source_uri
    found: set[str] = set()
    for shard_id, uris in sorted(by_shard.items()):
        c = await content_directory.writer_client(shard_id)
        named = await shard_holds.named(c, entry.org_id, entry.ns_id, holds.shard, uris)
        found |= {uris[k] for k in named}
    return found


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
    "ShardDocument",
    "end",
    "found",
    "held",
    "load",
    "placed",
    "rewrite",
    "shard_keys",
    "speaker_key",
]
