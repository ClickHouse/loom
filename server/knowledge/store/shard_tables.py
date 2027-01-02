"""Main's per-document tables read on content shards with each row's document head joined
(docs/architecture/content-shards.md#the-twins-of-mains-other-reads): the rows of a
namespace's documents whose newest landed head is live, each beside that head, with its
sealed columns opened under its own version's document key, for the twins of main's joined
reads (`shard_turns`, `shard_parses`, `shard_links`), and the live heads alone with their
sealed fields. Postgres mode only; no op, worker, boot step or CLI command calls it until
the content tier's switch routes those reads here.

A row opens under the key of the version it was written or carried for, read off that
version's newest landed head row: a version an erasure or a takeback ended holds no key, so
none of its rows is returned, and neither is a row whose document has no live head. Each
statement reads the key range each shard owns of a spread namespace
(`vector_codes.owned_term`), and refuses a namespace it left out as its writer refuses it
(`Read.refuse_left_out`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.core import ch, content_directory, pg
from server.core.content_directory import Entry
from server.knowledge.domain import content_batch, content_seal
from server.knowledge.domain.content_seal import DocumentKey
from server.knowledge.store import shard_holds, shard_reads, source_keys, vector_codes
from server.knowledge.store.content_postings import DOC_KEY8
from server.knowledge.store.shard_reads import Read, ShardRows, newest_heads

TABLES: Final = "/* content:tables */"
HEADS: Final = "/* content:table_heads */"

# The head columns a joined row carries, each as `h_<column>`.
JOINED_HEAD: Final = (
    "namespace",
    "source_uri",
    "tags",
    "revision",
    "content_version",
    "content_sha256",
    "user_id",
    "agent",
    "session_id",
    "actor",
)
# The head columns a read of live heads returns, beside the sealed fields it opens.
LIVE_HEAD: Final = (*JOINED_HEAD, "source_id", "key_no")


async def read(org: str, namespaces: Sequence[str], sql: str, params: Mapping[str, Any]) -> Read:
    """`sql` (built with `shard_reads.placed`'s `data` in mind, `{owned}` where the key
    range term of a spread namespace goes) on each shard holding one of `namespaces`, over
    the namespaces it holds there; a namespace left out refuses the read."""

    async def statement(shard: int, held: Sequence[Entry]) -> ShardRows:
        bound = {**params, "org_id": held[0].org_id, "ns": [e.ns_id for e in held]}
        owned = vector_codes.owned_term(
            bound, content_directory.owned_keys(held, shard), DOC_KEY8.format("doc_key")
        )
        client = await content_directory.search_client(shard)
        with ch.namespaces_tag([e.ns_id for e in held]):
            return await shard_reads.run(
                client,
                shard_reads.placed(sql.replace("{owned}", owned)),
                bound,
                shard_reads.keyed(),
            )

    resolution = await content_directory.resolve(org, list(dict.fromkeys(namespaces)))
    found = await shard_reads.read_shards(org, resolution, statement)
    found.refuse_left_out()
    return found


def by_id(found: Read) -> dict[int, Entry]:
    """The namespaces a read read, by id."""
    return {e.ns_id: e for e in found.entries.values()}


async def version_keys(
    org: str, entries: Mapping[int, Entry], versions: Sequence[Mapping[str, Any]]
) -> dict[tuple[int, bytes, int], DocumentKey]:
    """The document key of each version of `versions`, rows with its `ns_id`,
    `doc_key_hex`, `content_version` and the key columns of its head row (`wrapped_key`
    as hex, `key_no`, `source_id`), by (ns_id, doc_key, version): unwrapped under its
    source key, else the one a hold's `held_keys` row keeps; one neither opens is left
    out."""
    refs = {
        (entries[int(v["ns_id"])].namespace, v["source_id"], int(v["key_no"]))
        for v in versions
        if v["wrapped_key"]
    }
    keys: dict[source_keys.SourceKeyRef, Any] = {}
    if refs:
        async with pg.connection() as conn:
            keys = await source_keys.read_keys(conn, org, refs)
    out: dict[tuple[int, bytes, int], DocumentKey] = {}
    missing: dict[tuple[int, int], set[tuple[bytes, int]]] = {}
    for v in versions:
        if not v["wrapped_key"]:
            continue
        entry = entries[int(v["ns_id"])]
        doc_key, version = bytes.fromhex(str(v["doc_key_hex"])), int(v["content_version"])
        source = keys.get((entry.namespace, v["source_id"], int(v["key_no"])))
        if source is None:
            missing.setdefault((entry.ns_id, entry.shard_of(doc_key)), set()).add(
                (doc_key, version)
            )
            continue
        wrap_key, _ = content_seal.subkeys(source)
        out[entry.ns_id, doc_key, version] = content_seal.unwrap(
            wrap_key, bytes.fromhex(str(v["wrapped_key"]))
        )
    for (ns_id, shard), held in missing.items():
        client = await content_directory.search_client(shard)
        found = await shard_holds.held_document_keys(entries[ns_id], client, held)
        out |= {(ns_id, d, v): key for (d, v), key in found.items()}
    return out


# -- rows with their head -----------------------------------------------------------------


@dataclass(frozen=True)
class Joined:
    """A per-document row as a twin reads it: its namespace, its columns with each sealed
    one opened under its plain name, and its document's newest landed head's columns
    (`JOINED_HEAD`)."""

    entry: Entry
    row: dict[str, Any]
    head: dict[str, Any]


def joined_sql(
    table: str,
    columns: Sequence[str],
    *,
    where: str = "",
    head_where: str = "",
    final: bool = True,
    deleted: bool = False,
) -> str:
    """The rows of `table` (`FINAL` with `final`) in the shard's namespaces `ns` that
    `where` keeps, of documents whose newest landed head is live (or deleted, with
    `deleted`) and kept by `head_where` (over `h`), each with `columns`, its document key
    as hex, its version, that head's columns as `h_<column>` and the key columns of its own
    version's newest landed head row, which holds a key: a row of a version that holds none
    is not returned."""
    cols = "".join(f", t.{c} AS {c}" for c in columns)
    head = "".join(f", h.{c} AS h_{c}" for c in JOINED_HEAD)
    states = "'live', 'deleted'" if deleted else "'live'"
    return f"""
WITH {newest_heads("{owned}")},
k AS (
    SELECT ns_id, doc_key, content_version,
        argMax(hex(wrapped_key), head_version) AS wrapped_key,
        argMax(key_no, head_version) AS key_no, argMax(source_id, head_version) AS source_id
    FROM heads PREWHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}}{{owned}}
    WHERE heads.state != 'withdrawn'
    GROUP BY ns_id, doc_key, content_version
)
SELECT 1 AS found, t.ns_id AS ns_id, hex(t.doc_key) AS doc_key_hex,
    t.content_version AS content_version{cols}{head}, k.wrapped_key AS wrapped_key,
    k.key_no AS key_no, k.source_id AS source_id
FROM (
    SELECT * FROM {table}{" FINAL" if final else ""}
    WHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}}{where}{{owned}}
) AS t
INNER JOIN (SELECT * FROM h WHERE state IN ({states}){head_where}) AS h
    ON h.ns_id = t.ns_id AND h.doc_key = t.doc_key
INNER JOIN k ON k.ns_id = t.ns_id AND k.doc_key = t.doc_key
    AND k.content_version = t.content_version
WHERE k.wrapped_key != ''
"""


async def joined(
    org: str,
    namespaces: Sequence[str],
    table: str,
    columns: Sequence[str],
    *,
    where: str = "",
    head_where: str = "",
    params: Mapping[str, Any] | None = None,
    final: bool = True,
    deleted: bool = False,
) -> list[Joined]:
    """The rows `joined_sql` reads of `namespaces`, each sealed column of `columns` opened
    under its version's document key; a row whose key neither its source nor a hold opens
    is left out. `columns` names a sealed column by its stored `_enc` name, and must hold
    the sort key columns its place takes (`content_batch.PER_DOCUMENT`)."""
    sql = joined_sql(
        table, columns, where=where, head_where=head_where, final=final, deleted=deleted
    )
    found = await read(org, namespaces, f"{TABLES} {sql}", params or {})
    rows = found.all_rows()
    entries = by_id(found)
    sealed = any(c.endswith(content_batch.SEALED_SUFFIX) for c in columns)
    keys = await version_keys(org, entries, rows) if sealed else {}
    out: list[Joined] = []
    for r in rows:
        entry = entries[int(r["ns_id"])]
        doc_key, version = bytes.fromhex(str(r["doc_key_hex"])), int(r["content_version"])
        row = {c: r[c] for c in columns}
        if sealed:
            key = keys.get((entry.ns_id, doc_key, version))
            if key is None:
                continue
            row = content_batch.open_carried(
                table,
                {**row, "doc_key": doc_key, "content_version": version},
                key,
                entry.org_id,
                entry.ns_id,
            )
        out.append(Joined(entry, row, {c: r[f"h_{c}"] for c in JOINED_HEAD}))
    return out


# -- live heads ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LiveHead:
    """A live document as a twin reads it: its namespace, its newest landed head's plain
    columns (`LIVE_HEAD`) and, when asked, the fields its head seals (`enc`: the row's
    metadata, format, ingestion id, doc_id and the rest of `content_cutover.sealed_fields`),
    opened under its version's document key."""

    entry: Entry
    head: dict[str, Any]
    sealed: dict[str, Any]


def live_heads_sql(where: str = "") -> str:
    """The newest landed head of each document of the shard's namespaces `ns` that is live
    and that `where` keeps (over `h`), with its key columns and its sealed fields."""
    cols = ", ".join(f"h.{c} AS {c}" for c in LIVE_HEAD if c != "content_version")
    return f"""
WITH {newest_heads("{owned}", extra=("enc",))}
SELECT 1 AS found, h.ns_id AS ns_id, hex(h.doc_key) AS doc_key_hex,
    h.content_version AS content_version, {cols}, hex(h.wrapped_key) AS wrapped_key,
    h.enc AS enc
FROM h WHERE h.state = 'live'{where}
"""


async def live_heads(
    org: str,
    namespaces: Sequence[str],
    *,
    where: str = "",
    params: Mapping[str, Any] | None = None,
    sealed: bool = False,
) -> list[LiveHead]:
    """The live documents of `namespaces` whose newest landed head `where` keeps, with
    their sealed fields opened when `sealed`; a document whose key neither its source nor
    a hold opens is left out then."""
    found = await read(org, namespaces, f"{HEADS} {live_heads_sql(where)}", params or {})
    rows = found.all_rows()
    entries = by_id(found)
    keys = await version_keys(org, entries, rows) if sealed else {}
    out: list[LiveHead] = []
    for r in rows:
        entry = entries[int(r["ns_id"])]
        head = {c: r[c] for c in LIVE_HEAD}
        opened: dict[str, Any] = {}
        if sealed:
            doc_key, version = bytes.fromhex(str(r["doc_key_hex"])), int(r["content_version"])
            key = keys.get((entry.ns_id, doc_key, version))
            if key is None:
                continue
            if r["enc"]:
                at = content_seal.place("heads", "enc", entry.org_id, entry.ns_id, doc_key, version)
                opened = dict(content_seal.unseal(str(r["enc"]), key, at))
        out.append(LiveHead(entry, head, opened))
    return out


__all__ = [
    "HEADS",
    "JOINED_HEAD",
    "LIVE_HEAD",
    "TABLES",
    "Joined",
    "LiveHead",
    "by_id",
    "joined",
    "joined_sql",
    "live_heads",
    "live_heads_sql",
    "read",
    "version_keys",
]
