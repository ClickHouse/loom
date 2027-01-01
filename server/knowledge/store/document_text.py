"""A document's text under the Postgres authority, read by key at the version its head
names (storage-authority.md, "Knowledge documents"): the one read path of Postgres-mode text.

A head holds no text (`server/knowledge/domain/document_heads.py`). Until its commit is
published the text is in the commit's own delivery, sealed; once published, in ClickHouse's
`loom.documents` row of that version, which every copy of the version holds alike (a change
made in place touches only names, tombstones and blob fields). `text_at` reads the delivery
for a head its caller read as owed, ClickHouse for any other or for one whose delivery was
published since, and reads a miss again with sequential consistency. It reads no published
copy (`loom.knowledge_published`, a restore's alone) and writes nothing: a caller says what
a key it leaves out means.

`shard_text_at` answers the same columns for a content namespace, whose text its shard's
segments hold (docs/architecture/content-shards.md#segments), for the content tier's cutover
to point `text_at`'s readers at.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.core import pg
from server.core.ch import sequential_reads
from server.core.repo_base import _CHClient, _default_client
from server.core.seal import SEALED
from server.knowledge.domain import hidden_text, segments
from server.knowledge.domain.document_heads import TEXT_FIELDS
from server.knowledge.domain.sealed_documents import (
    LISTED,
    PREVIEW_BYTES,
    key_sql,
    open_document,
    open_listed,
    preview,
)
from server.knowledge.store import shard_segments
from server.knowledge.store.pg_documents import decode_row

# The text a reader asks for: the text columns, and the list's preview of the text.
TEXT_COLUMNS = (*TEXT_FIELDS, "content_preview")
# The text columns a delivery keeps plain beside its sealed `content` and `description`.
_PLAIN = frozenset(TEXT_FIELDS) - {"content", "description"}


async def text_at(
    org: str,
    namespace: str,
    at: Mapping[str, tuple[int, bool]],
    *,
    columns: tuple[str, ...] = TEXT_COLUMNS,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, Any]]:
    """The `columns` (of `TEXT_COLUMNS`) of each source of `at` at exactly the version `at`
    gives it, beside whether its caller's head read found that version owed. Only under the
    Postgres authority.

    - A key read as owed is read from its version's delivery, in one Postgres statement for
      them all; a key read as not owed sends none.
    - Every other key, and an owed one whose delivery was published or taken back since,
      is read from ClickHouse at that version, in one statement without FINAL.
    - A miss is read again with sequential consistency.
    - A key still missing is left out.
    """
    unknown = set(columns) - set(TEXT_COLUMNS)
    if unknown:
        raise ValueError(f"not a text column: {sorted(unknown)}")
    rows: dict[str, dict[str, Any]] = {}
    owed = {u: v for u, (v, o) in at.items() if o and not pg.unstorable(u)}
    if owed and not pg.unstorable([org, namespace]):
        rows.update(await _delivered(org, namespace, owed, columns))
    rest = {u: v for u, (v, _) in at.items() if u not in rows}
    if not rest:
        return rows
    client = ch or _default_client()
    rows.update(await _published(client, org, namespace, rest, columns))
    missed = {u: v for u, v in rest.items() if u not in rows}
    if missed:
        with sequential_reads():
            rows.update(await _published(client, org, namespace, missed, columns))
    return rows


async def _delivered(
    org: str, namespace: str, at: Mapping[str, int], columns: tuple[str, ...]
) -> dict[str, dict[str, Any]]:
    """The text of each source's delivery of the version `at` gives it, owed or settled:
    the sealed text opened only when `content` is asked, the list fields (`LISTED`) when
    the description or the preview alone is."""
    asked = set(columns)
    listed = asked & {"description", "content_preview"}
    sealed = SEALED if "content" in asked else LISTED if listed else None
    keys = [c for c in columns if c in _PLAIN] + ([sealed] if sealed else [])
    uris = sorted(at)
    got = await pg.fetch(
        "SELECT d.source_uri, (SELECT jsonb_object_agg(k, d.row -> k) "
        "FROM unnest($5::text[]) AS f(k) WHERE d.row ? k) AS row, "
        f"{key_sql('d') if sealed else 'NULL'} AS content_key "
        "FROM unnest($3::text[], $4::bigint[]) AS a(source_uri, version) "
        "JOIN loom.knowledge_deliveries d ON d.org = (SELECT $1::text) AND d.namespace = $2 "
        "AND (d.source_uri, d.version) = (a.source_uri, a.version)",
        org,
        namespace,
        uris,
        [int(at[u]) for u in uris],
        keys,
    )
    out = {}
    for r in got:
        row = dict(r["row"] or {})
        key = None if r["content_key"] is None else bytes(r["content_key"])
        if sealed == SEALED:
            row = open_document(row, key)
            if "content_preview" in asked:
                row["content_preview"] = preview(row.get("content"))
        elif sealed == LISTED:
            row = open_listed(row, key)
        row = decode_row(row)
        out[str(r["source_uri"])] = {c: row.get(c, _EMPTY.get(c)) for c in columns}
    return out


# What ClickHouse answers for a text column a stored row lacks.
_EMPTY: dict[str, Any] = {"hidden_visible": [], "hidden_reviewed": []}


async def _published(
    ch: _CHClient, org: str, namespace: str, at: Mapping[str, int], columns: tuple[str, ...]
) -> dict[str, dict[str, Any]]:
    """The text of each source's ClickHouse row of the version `at` gives it, without
    FINAL: every copy of one version holds the same text."""
    pairs = sorted(at.items())
    rows = await ch.query_all(
        f"SELECT source_uri, {', '.join(columns)} FROM loom.documents "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND source_uri IN {uris:Array(String)} "
        "AND (source_uri, version) IN {at:Array(Tuple(String, UInt64))} "
        "LIMIT 1 BY source_uri",
        params={"org": org, "ns": namespace, "uris": [u for u, _ in pairs], "at": pairs},
    )
    return {str(r["source_uri"]): {c: r[c] for c in columns} for r in rows}


# The columns only a version's whole set of segments answers: its text, and the hidden
# passages, each kept by the segment it starts in.
_WHOLE = frozenset({"content", "hidden_json", "hidden_visible", "hidden_reviewed"})
# The columns its head's sealed metadata holds.
_SEALED = frozenset({"description", "change_note"})


async def shard_text_at(
    org: str,
    namespace: str,
    at: Mapping[str, tuple[int, bool]],
    *,
    columns: tuple[str, ...] = TEXT_COLUMNS,
    metadata: bool = False,
) -> dict[str, dict[str, Any]]:
    """`text_at` for a content namespace: the `columns` (of `TEXT_COLUMNS`) of each source
    of `at` at exactly the version `at` gives it, the owed flag meaning nothing on a shard,
    read from its segments and its newest head row (`shard_segments.versions_at`). With
    `metadata`, beside them the fields of main's row that the head's sealed metadata holds
    (`content_cutover.sealed_fields`), as `pg_documents.decode_row` reads them.

    - `content` is its segments joined, `content_preview` the first `PREVIEW_BYTES` bytes of
      that; a read of the preview alone opens only the segments those bytes are in.
    - `description` and `change_note` are in the head's sealed metadata, '' when it holds
      none.
    - `hidden_json` lists the hidden passages its segments carry, as a write stores them
      (`hidden_text.spans_json`), and `hidden_visible` and `hidden_reviewed` name the head's
      passages by hash, as main's rows do: a passage the text does not hold is left out.
    - A source left out is missing.
    """
    unknown = set(columns) - set(TEXT_COLUMNS)
    if unknown:
        raise ValueError(f"not a text column: {sorted(unknown)}")
    asked = set(columns)
    chars = None if asked & _WHOLE else PREVIEW_BYTES if "content_preview" in asked else 0
    found = await shard_segments.versions_at(
        org, namespace, at, chars=chars, sealed=metadata or bool(asked & _SEALED)
    )
    out = {}
    for uri, version in found.items():
        row = _shard_row(version, columns)
        if metadata:
            sealed = {k: v for k, v in version.sealed.items() if k not in TEXT_COLUMNS}
            row = {**decode_row(sealed), **row}
        out[uri] = row
    return out


def _shard_row(version: shard_segments.Version, columns: tuple[str, ...]) -> dict[str, Any]:
    text = segments.join(version.segments)
    spans = [span for s in version.segments for span in s.spans]
    by_id = {segments.passage_id(s.passage_sha256): s.passage_sha256 for s in spans}
    row: dict[str, Any] = {}
    for c in columns:
        if c == "content":
            row[c] = text
        elif c == "content_preview":
            # As `sealed_documents.preview` cuts text kept in base64: a lone surrogate the
            # text may hold is encoded, not refused, and a character cut at the end reads
            # as U+FFFD.
            row[c] = text.encode("utf-8", "surrogatepass")[:PREVIEW_BYTES].decode(
                "utf-8", "replace"
            )
        elif c in _SEALED:
            row[c] = str(version.sealed.get(c) or "")
        elif c == "hidden_json":
            row[c] = hidden_text.spans_json(spans, checked=version.hidden_checked)
        else:
            ids = version.visible if c == "hidden_visible" else version.reviewed
            row[c] = [by_id[p] for p in ids if p in by_id]
    return row
