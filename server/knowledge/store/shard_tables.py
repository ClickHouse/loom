"""Main's per-document tables read on content shards with each row's document head joined
(docs/architecture/content-shards.md#the-twins-of-mains-other-reads): the rows of a
namespace's documents whose newest landed head is live, each beside that head, with its
sealed columns opened under its own version's document key, for the twins of main's joined
reads (`shard_turns`, `shard_parses`, `shard_links`), and the live heads alone with their
sealed fields. Postgres mode only; no op, worker, boot step or CLI command calls it until
the content tier's switch routes those reads here.

A row opens under the key of the version it was written or carried for, read off that
version's newest landed head row while that row serves the version (live, superseded or
deleted): a version an erasure or a takeback ended is not read, so none of its rows is
returned, and neither is a row whose document has no live head. The heads read are those of
the documents the table's kept rows name, or of the addresses asked for. Each statement
reads the key range each shard owns of a spread namespace (`vector_codes.owned_term`), and
refuses a namespace it left out as its writer refuses it (`Read.refuse_left_out`), or, for
a read by target over the whole org, only one the caller's scope reads.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final

from server.core import ch, content_directory, pg
from server.core.content_directory import Entry, Resolution
from server.knowledge.domain import content_batch, content_seal
from server.knowledge.domain.content_seal import DocumentKey
from server.knowledge.store import shard_holds, shard_reads, source_keys, vector_codes
from server.knowledge.store.content_postings import DOC_KEY8
from server.knowledge.store.shard_reads import KEPT_STATES, Read, ShardRows, newest_heads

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


def owned_sql(sql: str, params: dict[str, Any], owned: Mapping[int, tuple[int, int]]) -> str:
    """`sql` with the term that keeps a row of a spread namespace of `owned` only in the key
    range the shard owns of it (`vector_codes.owned_term`) in place of `{owned}`, over a
    table's `doc_key`, and of `{owned8}`, over a posting's `doc_key8`; values bound in
    `params`."""
    by_key = vector_codes.owned_term(params, owned, DOC_KEY8.format("doc_key"))
    by_key8 = vector_codes.owned_term(params, owned, "doc_key8")
    return sql.replace("{owned}", by_key).replace("{owned8}", by_key8)


async def read(
    org: str,
    namespaces: Sequence[str],
    sql: str,
    params: Mapping[str, Any],
    *,
    needed: Collection[str] | None = None,
    resolution: Resolution | None = None,
) -> Read:
    """`sql` (built with `shard_reads.placed`'s `data` in mind, `{owned}` and `{owned8}`
    where `owned_sql` puts the key range term of a spread namespace) on each shard holding
    one of `namespaces`, over the namespaces it holds there; a namespace left out refuses
    the read, or, with `needed`, only one of those, the others answering nothing.
    `resolution` is the directory's answer for `namespaces` when the caller bound their ids
    in `sql`."""

    async def statement(shard: int, held: Sequence[Entry]) -> ShardRows:
        bound = {**params, "org_id": held[0].org_id, "ns": [e.ns_id for e in held]}
        data = owned_sql(sql, bound, content_directory.owned_keys(held, shard))
        client = await content_directory.search_client(shard)
        with ch.namespaces_tag([e.ns_id for e in held]):
            return await shard_reads.run(
                client, shard_reads.placed(data), bound, shard_reads.keyed()
            )

    if resolution is None:
        resolution = await content_directory.resolve(org, list(dict.fromkeys(namespaces)))
    found = await shard_reads.read_shards(org, resolution, statement)
    if needed is not None:
        found = replace(
            found,
            left_out=tuple(n for n in found.left_out if n in needed),
            dropping=tuple(n for n in found.dropping if n in needed),
        )
    found.refuse_left_out()
    return found


def addressed(params: dict[str, Any], uris: Iterable[str]) -> str:
    """The term that keeps the rows of the documents at `uris`, by their shard key
    (`content_seal.doc_address`), values bound in `params`."""
    params["d_keys"] = sorted({content_seal.doc_address(u) for u in uris})
    return " AND doc_key IN {d_keys:Array(FixedString(16))}"


def at_keys(params: dict[str, Any], keys: Iterable[tuple[str, str]]) -> tuple[str, str]:
    """The terms that keep the rows of the documents `keys` name, (namespace, source_uri)
    each: the row term, by their shard key, and the head term (over `h`), by name; values
    bound in `params`."""
    wanted = sorted(set(keys))
    params["d_pairs"] = wanted
    rows = addressed(params, [uri for _, uri in wanted])
    return rows, " AND (h.namespace, h.source_uri) IN {d_pairs:Array(Tuple(String, String))}"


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
    one opened under its plain name, its document's newest landed head's columns
    (`JOINED_HEAD`) and, when asked, the fields that head seals (`LiveHead.sealed`)."""

    entry: Entry
    row: dict[str, Any]
    head: dict[str, Any]
    sealed: dict[str, Any] = field(default_factory=dict)


# The kept key columns of a head `h` a read returns, as `h_<column>`, to open its `enc`.
_HEAD_KEY = (
    "hex(h.wrapped_key) AS h_wrapped_key, h.key_no AS h_key_no, h.source_id AS h_source_id, "
    "h.enc AS h_enc"
)


def joined_sql(
    table: str,
    columns: Sequence[str],
    *,
    where: str = "",
    head_where: str = "",
    matched: str = "",
    tail: str = "",
    final: bool = True,
    deleted: bool = False,
    head_sealed: bool = False,
) -> str:
    """The rows of `table` (`FINAL` with `final`) in the shard's namespaces `ns` that
    `where` keeps, of documents whose newest landed head is live (or deleted, with
    `deleted`) and kept by `head_where` (over `h`), that `matched` keeps (over the row `t`
    and its head `h`), each with `columns`, its document key as hex, its version, that
    head's columns as `h_<column>` (with its key columns and `enc`, `head_sealed`) and the
    key columns of its own version's newest landed head row, which serves that version
    (`KEPT_STATES`) and holds a key: a row of any other version is not returned. `tail`
    orders and cuts the rows. The heads read are those of the documents the rows `where`
    keeps name.

    The fragments differ in what they may name: `where` names `table`'s own columns
    unqualified, and also narrows, without `FINAL`, the documents whose heads are read;
    `head_where` names `h.` columns; `matched` and `tail` name `t.` and `h.` columns."""
    rows = f"org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}}{where}{{owned}}"
    docs = f" AND (ns_id, doc_key) IN (SELECT ns_id, doc_key FROM {table} WHERE {rows})"
    cols = "".join(f", t.{c} AS {c}" for c in columns)
    head = "".join(f", h.{c} AS h_{c}" for c in JOINED_HEAD)
    if head_sealed:
        head += f", {_HEAD_KEY}"
    states = "'live', 'deleted'" if deleted else "'live'"
    kept = ", ".join(f"'{s}'" for s in KEPT_STATES)
    extra = ("enc",) if head_sealed else ()
    return f"""
WITH {newest_heads("{owned}" + docs, extra=extra)},
k AS (
    SELECT ns_id, doc_key, content_version,
        argMax(hex(wrapped_key), head_version) AS wrapped_key,
        argMax(key_no, head_version) AS key_no, argMax(source_id, head_version) AS source_id,
        toString(argMax(heads.state, heads.head_version)) AS version_state
    FROM heads PREWHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}}{{owned}}{docs}
    WHERE heads.state != 'withdrawn'
    GROUP BY ns_id, doc_key, content_version
    HAVING version_state IN ({kept})
)
SELECT 1 AS found, t.ns_id AS ns_id, hex(t.doc_key) AS doc_key_hex,
    t.content_version AS content_version{cols}{head}, k.wrapped_key AS wrapped_key,
    k.key_no AS key_no, k.source_id AS source_id
FROM (SELECT * FROM {table}{" FINAL" if final else ""} WHERE {rows}) AS t
INNER JOIN (SELECT * FROM h WHERE state IN ({states}){head_where}) AS h
    ON h.ns_id = t.ns_id AND h.doc_key = t.doc_key
INNER JOIN k ON k.ns_id = t.ns_id AND k.doc_key = t.doc_key
    AND k.content_version = t.content_version
WHERE k.wrapped_key != ''{matched}
{tail}
"""


def _head_version(r: Mapping[str, Any]) -> dict[str, Any]:
    """The key columns of a joined row's head, as `version_keys` reads a version's."""
    return {
        "ns_id": r["ns_id"],
        "doc_key_hex": r["doc_key_hex"],
        "content_version": r["h_content_version"],
        "wrapped_key": r["h_wrapped_key"],
        "key_no": r["h_key_no"],
        "source_id": r["h_source_id"],
    }


def _open_head(entry: Entry, doc_key: bytes, version: int, enc: str, key: DocumentKey) -> Any:
    """What a head's `enc` holds, opened under its version's document key; {} for none."""
    if not enc:
        return {}
    at = content_seal.place("heads", "enc", entry.org_id, entry.ns_id, doc_key, version)
    return dict(content_seal.unseal(enc, key, at))


async def joined(
    org: str,
    namespaces: Sequence[str],
    table: str,
    columns: Sequence[str],
    *,
    where: str = "",
    head_where: str = "",
    matched: str = "",
    tail: str = "",
    params: Mapping[str, Any] | None = None,
    final: bool = True,
    deleted: bool = False,
    head_sealed: bool = False,
    needed: Collection[str] | None = None,
) -> list[Joined]:
    """The rows `joined_sql` reads of `namespaces` (a namespace left out refuses as `read`
    decides with `needed`), each sealed column of `columns` opened under its version's
    document key, and with `head_sealed` its head's sealed fields under the head's; a row
    whose key neither its source nor a hold opens is left out. `columns` names a sealed
    column by its stored `_enc` name, and must hold the sort key columns its place takes
    (`content_batch.PER_DOCUMENT`)."""
    sql = joined_sql(
        table,
        columns,
        where=where,
        head_where=head_where,
        matched=matched,
        tail=tail,
        final=final,
        deleted=deleted,
        head_sealed=head_sealed,
    )
    found = await read(org, namespaces, f"{TABLES} {sql}", params or {}, needed=needed)
    rows = found.all_rows()
    entries = by_id(found)
    sealed = any(c.endswith(content_batch.SEALED_SUFFIX) for c in columns)
    versions = [*(rows if sealed else ()), *(map(_head_version, rows) if head_sealed else ())]
    keys = await version_keys(org, entries, versions) if versions else {}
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
        opened: dict[str, Any] = {}
        if head_sealed:
            head_version = int(r["h_content_version"])
            head_key = keys.get((entry.ns_id, doc_key, head_version))
            if head_key is None:
                continue
            opened = _open_head(entry, doc_key, head_version, str(r["h_enc"]), head_key)
        out.append(Joined(entry, row, {c: r[f"h_{c}"] for c in JOINED_HEAD}, opened))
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


def live_heads_sql(where: str = "", keys: str = "") -> str:
    """The newest landed head of each document of the shard's namespaces `ns` whose heads
    the key term `keys` selects, that is live and that `where` keeps (over `h`), with its
    key columns and its sealed fields."""
    cols = ", ".join(f"h.{c} AS {c}" for c in LIVE_HEAD if c != "content_version")
    return f"""
WITH {newest_heads("{owned}" + keys, extra=("enc",))}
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
    addresses: Collection[str] | None = None,
    params: Mapping[str, Any] | None = None,
    sealed: bool = False,
) -> list[LiveHead]:
    """The live documents of `namespaces` (those at `addresses` alone when given, read by
    key) whose newest landed head `where` keeps, with their sealed fields opened when
    `sealed`; a document whose key neither its source nor a hold opens is left out then."""
    bound = dict(params or {})
    keys = "" if addresses is None else addressed(bound, addresses)
    found = await read(org, namespaces, f"{HEADS} {live_heads_sql(where, keys)}", bound)
    rows = found.all_rows()
    entries = by_id(found)
    keys_of = await version_keys(org, entries, rows) if sealed else {}
    out: list[LiveHead] = []
    for r in rows:
        entry = entries[int(r["ns_id"])]
        head = {c: r[c] for c in LIVE_HEAD}
        opened: dict[str, Any] = {}
        if sealed:
            doc_key, version = bytes.fromhex(str(r["doc_key_hex"])), int(r["content_version"])
            key = keys_of.get((entry.ns_id, doc_key, version))
            if key is None:
                continue
            opened = _open_head(entry, doc_key, version, str(r["enc"]), key)
        out.append(LiveHead(entry, head, opened))
    return out


__all__ = [
    "HEADS",
    "JOINED_HEAD",
    "LIVE_HEAD",
    "TABLES",
    "Joined",
    "LiveHead",
    "addressed",
    "at_keys",
    "by_id",
    "joined",
    "joined_sql",
    "live_heads",
    "live_heads_sql",
    "owned_sql",
    "read",
    "version_keys",
]
