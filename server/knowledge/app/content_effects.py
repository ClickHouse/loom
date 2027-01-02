"""The shard writes of the effects that write a content document's per-document tables, under
the Postgres authority (docs/architecture/content-writers.md#shard-writes). Postgres mode
only: ClickHouse-only and Loom Lite never import this module, and no op, worker, boot step or
CLI command calls it yet.

Each function takes what the store write it replaces takes. Its rows go as carries of the
namespace's writers (`content_documents.carry_many`), each in the shape the cutover hands
main's row to a shard, onto the version the cutover would place it on. A carry onto an ended
version, or of a document with no version, is refused before any row is written. A rewrite
reads the stored rows off the document's shard and carries them again; a delete is a
statement on the shard, as main's is on the cell.
"""

from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Collection, Mapping, Sequence
from typing import Any, Final

from server.core import ch, content_directory, pg
from server.core.datetimes import naive_utc_now_ms
from server.knowledge.app import content_documents
from server.knowledge.app.content_documents import Readable, Stored
from server.knowledge.domain import content_cutover as cc
from server.knowledge.domain import content_seal
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.domain.discussion import TurnMap
from server.knowledge.domain.item_links import first_page
from server.knowledge.store import held_items, item_links, pg_jobs, shard_carried, source_keys
from server.knowledge.store.discussion_turns import MapOwner, turn_row
from server.knowledge.store.document_marks import EPISODES, EVENTS, OPEN
from server.knowledge.store.pg_datasets import JobErased
from server.knowledge.store.pg_documents import DocumentErased, HeadMoved

# not a setting: the records one batch of a source's retraction carries again at most
RECORD_PAGE: Final = 1_000
# not a setting: the rows of a snapshot one batch carries at most, as an ingest inserts them
# a statement (`app.datasets._BATCH`)
SNAPSHOT_PAGE: Final = 5_000

# The columns main's views copy into a table a shard write writes itself: a link's
# reverse row (`document_link_targets_mv`) and a facet's item-keyed copy
# (`document_facet_items_mv`).
_LINK_TARGET_COLUMNS: Final = (
    "org",
    "target_namespace",
    "target_key",
    "kind",
    "namespace",
    "source_uri",
    "edge_id",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "target_user_id",
    "tombstoned_at",
    "version",
)
_FACET_ITEM_COLUMNS: Final = (
    "org",
    "namespace",
    "source_uri",
    "field",
    "value",
    "value_type",
    "value_number",
    "value_time",
    "value_version",
    "source_name",
    "rule_id",
    "revision",
    "explain",
    "removed",
    "removed_at",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "source_class",
    "version",
)
# The tables whose rows hold a speaker key or a text value a shard keeps as a keyed HMAC.
_HMACED: Final = frozenset({"discussion_turns", "document_facets", "document_facet_items"})
# The sealed columns of named tuples, with their elements' names: the cutover seals an
# element as a cell read answers it, a mapping of those names.
_NAMED_TUPLES: Final = {
    ("document_parses", "sections"): (
        "key",
        "path",
        "ordinal",
        "depth",
        "start",
        "end",
        "body_sha256",
        "anchor_id",
        "subtree_sha256",
        "token_sha256",
    ),
    ("document_parses", "fm_links"): ("kind", "address"),
    ("document_parses", "md_links"): (
        "section_key",
        "line",
        "raw",
        "target_namespace",
        "target_uri",
        "alt_uri",
    ),
}
# Each of main's mark tables, as `document_marks.insert` names it, and its shard table.
_MARKS: Final = {
    EPISODES: "document_marks",
    OPEN: "document_open_marks",
    EVENTS: "document_mark_events",
}

Hmacs = Callable[[Sequence[str]], list[str]]


def _as_read(table: str, row: Mapping[str, Any]) -> Mapping[str, Any]:
    """`row` with each element of a named-tuple column as a mapping of its names."""
    named = {c: names for (t, c), names in _NAMED_TUPLES.items() if t == table and c in row}
    if not named:
        return row
    read = {
        c: [e if isinstance(e, Mapping) else dict(zip(names, e, strict=True)) for e in row[c]]
        for c, names in named.items()
    }
    return {**row, **read}


def _first(refused: Mapping[str, Exception]) -> None:
    if refused:
        raise next(iter(refused.values()))


async def _hmacs(org: str) -> Hmacs:
    """The keyed HMAC a shard keeps of a speaker key or a text facet's value, under the
    org's speaker key."""
    async with pg.connection() as conn:
        key = await source_keys.speaker_key(conn, org)
    if key is None:
        raise RuntimeError("an org with content namespaces has no speaker key")
    return lambda values: content_seal.speaker_hmacs(key, values)


def _unkeyed(values: Sequence[str]) -> list[str]:
    # Only the tables of `_HMACED` key a value, and the org's key is read for those alone.
    raise AssertionError("no table of these rows keeps a keyed HMAC")


def _by_namespace(
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[tuple[str, str], dict[str, list[Mapping[str, Any]]]]:
    out: dict[tuple[str, str], dict[str, list[Mapping[str, Any]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for table, rows in tables.items():
        for r in rows:
            out[str(r["org"]), str(r["namespace"])][table].append(r)
    return out


async def _carry(tables: Mapping[str, Sequence[Mapping[str, Any]]]) -> None:
    """Write `tables`, cell rows of per-document tables of any namespaces: each row as the
    cutover hands main's row to its shard (`content_cutover.carried_row`), onto the version
    it names or the one the cutover picks (`Versions.place`), one batch per namespace. A row
    with no such version refuses the call before any batch is sent; a refusal of the
    writers is raised once every batch answered."""
    plans = []
    refused: dict[str, Exception] = {}
    for (org, namespace), found in _by_namespace(tables).items():
        hmacs = await _hmacs(org) if _HMACED & set(found) else _unkeyed
        uris = sorted({str(r["source_uri"]) for rows in found.values() for r in rows})
        versions = await content_documents.versions(org, namespace, uris)
        placed: dict[tuple[str, int], dict[str, list[Mapping[str, Any]]]] = defaultdict(
            lambda: defaultdict(list)
        )
        for table, rows in found.items():
            for row in rows:
                uri = str(row["source_uri"])
                try:
                    version = versions.place(uri, row)
                except (HeadMoved, DocumentErased) as e:
                    refused.setdefault(uri, e)
                    continue
                placed[uri, version][table].append(
                    cc.carried_row(table, _as_read(table, row), hmacs)
                )
        plans.append((org, namespace, placed))
    _first(refused)
    for org, namespace, placed in plans:
        refused |= await content_documents.carry_many(org, namespace, placed)
    _first(refused)


async def _carry_again(org: str, namespace: str, tables: Mapping[str, Sequence[Stored]]) -> int:
    """Write stored rows again at the versions they are carried under, in one batch; the
    rows written. Raises the first refusal."""
    placed: dict[tuple[str, int], dict[str, list[Mapping[str, Any]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for table, rows in tables.items():
        for s in rows:
            placed[s.source_uri, s.content_version][table].append(s.row)
    if not placed:
        return 0
    _first(await content_documents.carry_many(org, namespace, placed))
    return sum(len(rows) for rows in tables.values())


async def _held_version(org: str, namespace: str) -> int:
    """A version past every held row the namespace's shards hold, and one more: a relabel
    stores a row at its version + 1, so a decision that read the row stays above it."""
    entry = await content_documents.entry_of(org, namespace)
    newest = 0
    for shard in entry.shard_ids():
        client = await content_directory.writer_client(shard)
        newest = max(
            newest, await shard_carried.newest_held_version(client, entry.org_id, entry.ns_id)
        )
    return max(time.time_ns(), newest + 1) + 1


# -- the inserts ----------------------------------------------------------------------------


async def insert_parses(rows: Sequence[Mapping[str, Any]]) -> None:
    """`document_parses.insert`."""
    await _carry({"document_parses": rows})


async def insert_anchors(rows: Sequence[Mapping[str, Any]]) -> None:
    """`document_anchors.insert`."""
    await _carry({"document_anchors": rows})


def _link_targets(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The reverse row of each edge that names a target."""
    return [{c: r[c] for c in _LINK_TARGET_COLUMNS if c in r} for r in rows if int(r["target_key"])]


async def insert_links(rows: Sequence[Mapping[str, Any]]) -> None:
    """`document_links.insert`, with each edge's reverse row."""
    await _carry({"document_links": rows, "document_link_targets": _link_targets(rows)})


async def insert_marks(table: str, rows: Sequence[Mapping[str, Any]]) -> None:
    """`document_marks.insert` into one of the mark tables."""
    await _carry({_MARKS[table]: rows})


def _facet_items(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [{c: r[c] for c in _FACET_ITEM_COLUMNS if c in r} for r in rows]


async def insert_facets(rows: Sequence[Mapping[str, Any]]) -> None:
    """`document_facets.insert_facets`, with each row's item-keyed copy."""
    await _carry({"document_facets": rows, "document_facet_items": _facet_items(rows)})


async def insert_derivations(rows: Sequence[Mapping[str, Any]]) -> None:
    """`item_links.insert_derivations`."""
    await _carry({"item_derivations": rows})


async def write_turn_maps(items: Sequence[tuple[MapOwner, TurnMap]]) -> None:
    """`discussion_turns.write_turn_maps`: every map at one version."""
    if not items:
        return
    version = time.time_ns()
    await _carry({"discussion_turns": [turn_row(doc, tm, version=version) for doc, tm in items]})


async def insert_dataset_rows(rows: Sequence[Mapping[str, Any]]) -> None:
    """`datasets.insert_rows`: a page of a snapshot's rows, at most `SNAPSHOT_PAGE`, onto
    the version they name. A snapshot's rows land after their document's write, a page a
    batch, and before the catalog rows that name them, never in a commit
    (`carried_rows`)."""
    if len(rows) > SNAPSHOT_PAGE:
        raise ValueError(f"a carry takes at most {SNAPSHOT_PAGE} rows of a snapshot")
    await _carry({"dataset_rows": rows})


async def insert_catalog(
    rows: Sequence[Mapping[str, Any]], *, job: tuple[str, str, str] | None = None
) -> None:
    """`datasets.insert_catalog`: a shard's `datasets` rows are the catalog. JobErased, with
    nothing written, when the ingest `job` (org, namespace, ingestion_id) was deleted. Main
    reads the job in the catalog's transaction; here an erasure after the read erases the
    version, and the writer refuses the rows."""
    if job is not None and await pg_jobs.get(*job) is None:
        raise JobErased(job[2])
    await _carry({"datasets": rows})


async def insert_held(rows: Sequence[Mapping[str, Any]]) -> int:
    """`held_items.insert_held`: one namespace's held rows at one version past every held
    row its shards hold (`_held_version`); the version, 0 for none."""
    if not rows:
        return 0
    version = await _held_version(str(rows[0]["org"]), str(rows[0]["namespace"]))
    await _carry({"knowledge_held_items": [{**r, "version": version} for r in rows]})
    return version


async def carried_rows(
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """The rows `content_documents.commit` carries with their documents' new text
    (`carried`), by source_uri and table, of cell rows of one namespace by shard table:
    each in the shape `_carry` sends, a held row at `insert_held`'s version. For a writer
    main runs before its document's row, whose version does not exist yet. ValueError for
    a snapshot's rows, which land after the commit a page at a time
    (`insert_dataset_rows`), so no batch holds a whole snapshot."""
    if "dataset_rows" in tables:
        raise ValueError("a snapshot's rows land after their document's write")
    found = _by_namespace(tables)
    if not found:
        return {}
    if len(found) > 1:
        raise ValueError("one commit carries one namespace's rows")
    [((org, namespace), rows)] = found.items()
    hmacs = await _hmacs(org) if _HMACED & set(rows) else _unkeyed
    held = await _held_version(org, namespace) if "knowledge_held_items" in rows else 0
    out: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for table, kept in rows.items():
        for row in kept:
            carried = cc.carried_row(table, _as_read(table, row), hmacs)
            if table == "knowledge_held_items":
                carried["version"] = held
            out[str(row["source_uri"])][table].append(carried)
    return {uri: dict(t) for uri, t in out.items()}


# -- the rewrites -----------------------------------------------------------------------------


async def _relink(
    org: str, namespace: str, keys: Sequence[tuple[str, int]], link: str, version: int
) -> None:
    """A new version, at `version`, of each map at `keys` (source_uri, revision) holding
    `link`; nothing for a key with no map."""
    if not keys:
        return
    uris = sorted({uri for uri, _ in keys})
    found = await content_documents.readable(org, namespace, uris)
    org_id, ns_id = found.entry.org_id, found.entry.ns_id
    wanted = {(doc_address(uri), int(revision)) for uri, revision in keys}

    async def read(c: ch.ContentShardClient, doc_keys: list[bytes]) -> list[dict[str, Any]]:
        mine = set(doc_keys)
        return await shard_carried.turn_maps(c, org_id, ns_id, [k for k in wanted if k[0] in mine])

    maps = [
        Stored(
            s.source_uri,
            s.content_version,
            {**s.row, "recording_link_enc": link, "version": version},
        )
        for s in await found.read("discussion_turns", uris, read)
    ]
    await _carry_again(org, namespace, {"discussion_turns": maps})


async def set_link(
    org: str, namespace: str, uri: str, revision: int, link: str, *, version: int
) -> None:
    """`discussion_turns.set_link`."""
    await _relink(org, namespace, [(uri, revision)], link, version)


async def blank_links(
    org: str, namespace: str, keys: Sequence[tuple[str, int]], *, version: int
) -> None:
    """`discussion_turns.blank_links`: the maps at `keys` in one batch."""
    await _relink(org, namespace, keys, "", version)


async def relabel_held(
    org: str, namespace: str, source_uri: str, *, was: object, label: Mapping[str, Any]
) -> None:
    """`held_items.relabel`: the live held rows that describe `was` (`held_items.describes`)
    stored again one version past themselves with `label`'s columns."""
    after = held_items.label_of(label)
    stored = await content_documents.stored_rows(
        org, namespace, "knowledge_held_items", [source_uri]
    )
    moved = [
        Stored(
            s.source_uri,
            s.content_version,
            {**s.row, **after, "version": int(s.row["version"]) + 1},
        )
        for s in stored
        if not s.row["removed"] and held_items.describes(s.row, was)
    ]
    await _carry_again(org, namespace, {"knowledge_held_items": moved})


async def carry_decisions(org: str, namespace: str, floors: Mapping[str, int]) -> None:
    """`held_items.carry_decisions`: each live released or purged row below its address's
    floor (`floors`: source_uri -> revision) stored again at the floor, onto the floor's
    version, with no placeholders, preview or sealed value. It takes that version's writer
    (`content_documents.WRITER`), as every row of the version names it, so an erasure of
    the floor's writer reaches it and one of the row's earlier writer finds none of theirs
    there."""
    uris = sorted(floors)
    stored = await content_documents.stored_rows(org, namespace, "knowledge_held_items", uris)
    decided = [
        s
        for s in stored
        if s.row["state"] != "held"
        and not s.row["removed"]
        and int(s.row["revision"]) < floors[s.source_uri]
    ]
    if not decided:
        return
    versions = await content_documents.versions(org, namespace, uris)
    now_ns = time.time_ns()
    carried = []
    for s in decided:
        floor = floors[s.source_uri]
        onto = versions.place(s.source_uri, {"revision": floor})
        row = {
            **s.row,
            **versions.writers[s.source_uri, onto],
            "revision": floor,
            "char_starts": [],
            "preview_enc": "",
            "sealed_span": "",
            "version": max(int(s.row["version"]) + 1, now_ns),
        }
        carried.append(Stored(s.source_uri, onto, row))
    await _carry_again(org, namespace, {"knowledge_held_items": carried})


async def _client(org: str, namespace: str, uri: str) -> tuple[ch.ContentShardClient, int, int]:
    """The writer client of the shard that holds `uri`, and the namespace's ids."""
    entry = await content_documents.entry_of(org, namespace)
    client = await content_directory.writer_client(entry.shard_of(doc_address(uri)))
    return client, entry.org_id, entry.ns_id


async def retire_absent(org: str, namespace: str, kept: Mapping[str, Collection[str]]) -> None:
    """`held_items.retire_absent`: delete each document's held rows whose value its new text
    holds no placeholder of (`kept`: by source_uri, the references it holds)."""
    if not kept:
        return
    entry = await content_documents.entry_of(org, namespace)
    by_shard: dict[int, dict[bytes, Collection[str]]] = defaultdict(dict)
    for uri, refs in kept.items():
        by_shard[entry.shard_of(doc_address(uri))][doc_address(uri)] = refs
    for shard, docs in sorted(by_shard.items()):
        client = await content_directory.writer_client(shard)
        await shard_carried.drop_absent(client, entry.org_id, entry.ns_id, docs)


async def drop_superseded(
    org: str, namespace: str, source_uri: str, match_hmac: str, version: int
) -> None:
    """`held_items.drop_superseded`: delete one value's row versions older than `version`,
    its purge's decision, which still hold the sealed value."""
    client, org_id, ns_id = await _client(org, namespace, source_uri)
    await shard_carried.drop_superseded(
        client, org_id, ns_id, doc_address(source_uri), match_hmac, version
    )


async def copy_snapshot(
    catalog: Mapping[str, Any], *, namespace: str, snapshot_id: int, doc_version: int, actor: str
) -> bool:
    """`datasets.copy_snapshot`: the rows of `catalog`'s snapshot, read off its document's
    shard `SNAPSHOT_PAGE` at a time, carried into `namespace` as `snapshot_id` at
    `doc_version` by `actor`, onto the moved document's copy there. Whether every row
    landed."""
    org, source, uri = str(catalog["org"]), str(catalog["namespace"]), str(catalog["source_uri"])
    snapshot = (str(catalog["dataset_id"]), int(catalog["snapshot_id"]))
    found = await content_documents.readable(org, source, [uri])
    client, org_id, ns_id = await _client(org, source, uri)
    moved = {
        "org": org,
        "namespace": namespace,
        "snapshot_id": snapshot_id,
        "doc_version": doc_version,
        "actor": actor,
    }
    after = (0, 0)
    while True:
        page = await shard_carried.snapshot_rows(
            client, org_id, ns_id, doc_address(uri), snapshot, after=after, limit=SNAPSHOT_PAGE
        )
        rows = [{**s.row, **moved} for s in found.opened("dataset_rows", page)]
        try:
            await _carry({"dataset_rows": rows})
        except (HeadMoved, DocumentErased):
            return False
        if len(page) < SNAPSHOT_PAGE:
            return True
        after = (int(page[-1]["content_version"]), int(page[-1]["row_id"]))


async def forget_snapshot(catalog: Mapping[str, Any]) -> None:
    """`datasets.forget_snapshot`: delete the rows of `catalog`'s snapshot."""
    org, namespace, uri = (
        str(catalog["org"]),
        str(catalog["namespace"]),
        str(catalog["source_uri"]),
    )
    client, org_id, ns_id = await _client(org, namespace, uri)
    snapshot = (str(catalog["dataset_id"]), int(catalog["snapshot_id"]))
    await shard_carried.drop_snapshot(client, org_id, ns_id, doc_address(uri), snapshot)


# -- a source's retraction ------------------------------------------------------------------


async def _source_pages(
    org: str, namespace: str, source_name: str, states: Sequence[str], size: int
) -> AsyncIterator[tuple[Readable, list[Stored]]]:
    """The derivation records `source_name` wrote that read one of `states`, a page of up
    to `size` records at a time, each shard's in document key order, with the page's
    readable versions: a record of another version is left out. Each page is read once the
    one before it was handled."""
    entry = await content_documents.entry_of(org, namespace)
    for shard in entry.shard_ids():
        client = await content_directory.writer_client(shard)
        after = b""
        while True:
            page = await shard_carried.source_records(
                client, entry.org_id, entry.ns_id, source_name, states, after=after, limit=size
            )
            if page:
                found = await content_documents.readable(
                    org, namespace, sorted({str(r["source_uri"]) for r in page})
                )
                yield found, found.opened("item_derivations", page)
            if len(page) < size:
                break
            after = bytes(page[-1]["doc_key"])


def _marked(s: Stored, state: str, actor: str, now_ns: int) -> Stored:
    row = {**s.row, "state": state, "actor": actor}
    row["version"] = max(int(s.row["version"]) + 1, now_ns)
    return Stored(s.source_uri, s.content_version, row)


async def mark_source_pending(
    org: str, namespace: str, source_name: str, *, actor: str, now_ns: int
) -> int:
    """`item_links.mark_source_pending`: every `current` record `source_name` wrote stored
    again `pending`, a page at a time. The rows written."""
    written = 0
    async for _, page in _source_pages(org, namespace, source_name, ("current",), RECORD_PAGE):
        pending = [_marked(s, "pending", actor, now_ns) for s in page]
        written += await _carry_again(org, namespace, {"item_derivations": pending})
    return written


async def retract_source_rows(
    org: str,
    namespace: str,
    source_name: str,
    prefixes: Sequence[str],
    *,
    actor: str,
    now_ns: int,
    links_per_item: int,
) -> int:
    """`item_links.retract_source_rows`, its records and facets on the shards: the `current`
    records marked `pending`, then, a page of items at a time (main's `first_page`, at most
    `RECORD_PAGE`), the page's link and alias tombstones on the cell
    (`item_links.retract_owned`), a tombstone of each live facet and its copy, and its
    records still `pending` marked `retracted`. A failure leaves the rest `pending` for a
    retry. The rows written, facet copies included."""
    written = await mark_source_pending(org, namespace, source_name, actor=actor, now_ns=now_ns)
    size = min(first_page(links_per_item), RECORD_PAGE)
    pages = _source_pages(org, namespace, source_name, ("pending", "current"), size)
    async for found, page in pages:
        owners = {s.source_uri: int(s.row["version"]) for s in page}
        cell = await item_links.retract_owned(
            org, namespace, owners, prefixes, actor=actor, now_ns=now_ns
        )
        uris = sorted(owners)
        removed_at = naive_utc_now_ms()
        facets = [
            Stored(
                s.source_uri,
                s.content_version,
                {
                    **s.row,
                    "removed": 1,
                    "removed_at": removed_at,
                    "actor": actor,
                    "version": max(int(s.row["version"]) + 1, now_ns),
                },
            )
            for s in await found.rows("document_facet_items", uris)
            if not s.row["removed"]
        ]
        retracted = [
            _marked(s, "retracted", actor, now_ns)
            for s in await found.rows("item_derivations", uris)
            if s.row["state"] == "pending" and s.row["source_name"] == source_name
        ]
        carried = await _carry_again(
            org,
            namespace,
            {
                "document_facets": facets,
                "document_facet_items": facets,
                "item_derivations": retracted,
            },
        )
        written += cell + carried
    return written


__all__ = [
    "RECORD_PAGE",
    "SNAPSHOT_PAGE",
    "blank_links",
    "carried_rows",
    "carry_decisions",
    "copy_snapshot",
    "drop_superseded",
    "forget_snapshot",
    "insert_anchors",
    "insert_catalog",
    "insert_dataset_rows",
    "insert_derivations",
    "insert_facets",
    "insert_held",
    "insert_links",
    "insert_marks",
    "insert_parses",
    "mark_source_pending",
    "relabel_held",
    "retire_absent",
    "retract_source_rows",
    "set_link",
    "write_turn_maps",
]
