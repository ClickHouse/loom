"""A content namespace's source document reads under the Postgres authority
(docs/architecture/content-shards.md#heads-by-address): the listing, the title projection,
the key listings and the text read of `source_documents`, answered as its Postgres reads
answer them, over the namespace's shards' heads (`shard_heads`) and text
(`shard_segments.text_at`), for the content tier's cutover to point their readers at.
ClickHouse-only and Loom Lite never call this module.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing, asynccontextmanager
from typing import Any

from server.core.ch import set_query_tag
from server.knowledge.domain.document_heads import TEXT_FIELDS
from server.knowledge.domain.sources import json_object
from server.knowledge.store import shard_heads, shard_segments
from server.knowledge.store.document_text import TEXT_COLUMNS
from server.knowledge.store.documents import DocumentRow, _hydrate
from server.knowledge.store.source_documents import (
    _LIST_COLUMNS,
    _TITLE_COLUMNS,
    _metadata_fields,
)


async def _row(
    org: str,
    namespace: str,
    source_uri: str,
    version: int,
    revision: int,
    texts: tuple[str, ...],
) -> dict[str, Any] | None:
    """The live head of `source_uri` at exactly `version` and `revision` as main's row holds
    it: the head's plain columns, its sealed metadata and its `texts` columns. None when its
    head is another version or revision, or deleted, or its text reads as missing."""
    found = (await shard_heads.heads(org, namespace, [source_uri])).get(source_uri)
    if found is None:
        return None
    head = found.row
    if head["deleted"] or head["version"] != version or head["revision"] != revision:
        return None
    got = await shard_segments.text_at(
        org, namespace, {source_uri: (version, False)}, columns=texts, metadata=True
    )
    text = got.get(source_uri)
    if text is None:
        return None
    plain = {k: v for k, v in head.items() if k != "deleted"}
    return {**text, **plain, "org": org, "namespace": namespace}


# A URI's scheme, and the path a file extension is read from, as `SCHEME_SQL` and
# `format_sql` read them.
_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://")
_HOST = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://[^/]*")
_TAIL = re.compile(r"[?#].*$")
_EXTENSION = re.compile(r"[.]([A-Za-z0-9]{1,10})$")


def _scheme(source_uri: str) -> str:
    found = _SCHEME.match(source_uri)
    return found.group(1).lower() if found else "(none)"


def _doc_format(row: dict[str, Any], meta: dict[str, Any]) -> str:
    """The format a row records, else the one a sync converted it from, else its content
    type, else its file extension, as `format_sql` reads them."""
    synced = meta.get("ingested_format")
    path = str(row.get("original_filename") or "") or _TAIL.sub(
        "", _HOST.sub("", row["source_uri"])
    )
    ext = _EXTENSION.search(path)
    return (
        str(row.get("format") or "")
        or (synced if isinstance(synced, str) else "")
        or str(row.get("blob_content_type") or "")
        or (f".{ext.group(1).lower()}" if ext else "(none)")
    )


async def title_projection(
    org: str, namespace: str, source_uri: str, version: int, revision: int
) -> dict[str, Any] | None:
    """`source_documents.title_projection` of a content namespace's document: its
    inspection scalars at one admitted live identity, from its head and its sealed
    metadata."""
    row = await _row(org, namespace, source_uri, version, revision, ())
    if row is None:
        return None
    meta = json_object(str(row.get("metadata") or ""))
    revised = meta.get("source_revision")
    return {
        **{c: row.get(c) for c in _TITLE_COLUMNS},
        "doc_format": _doc_format(row, meta),
        "source_scheme": _scheme(source_uri),
        "source_revision": revised if isinstance(revised, str) else "",
    }


async def list_projection(
    org: str, namespace: str, source_uri: str, version: int, revision: int
) -> dict[str, Any] | None:
    """`source_documents.list_projection` of a content namespace's document: its list
    fields at the admitted live version, the text ones from its segments and its head
    (`shard_segments.text_at`)."""
    texts = tuple(c for c in (*_LIST_COLUMNS, "content_preview") if c in TEXT_COLUMNS)
    row = await _row(org, namespace, source_uri, version, revision, texts)
    if row is None:
        return None
    out = {c: row.get(c) for c in (*_LIST_COLUMNS, "content_preview")}
    out["tags"] = list(out["tags"] or ())
    out.update(_metadata_fields(row.get("metadata")))
    return out


async def contents(
    org: str, namespace: str, source_uri: str, version: int, revision: int
) -> DocumentRow | None:
    """`source_documents.contents` of a content namespace's document: its row at the
    admitted live version, its text from its segments and its permission list from its
    group's stored list."""
    row, lists = await asyncio.gather(
        _row(org, namespace, source_uri, version, revision, TEXT_FIELDS),
        shard_heads.head_lists(org, namespace, [source_uri]),
    )
    if row is None or row.get("superseded_at") is not None:
        return None
    return _hydrate({**row, "access_json": lists.get(source_uri, "")})


async def ordinary_families(
    org: str, pairs: list[tuple[str, str]], *, include_superseded: bool = False
) -> set[tuple[str, str]]:
    """`source_documents.ordinary_families` over content namespaces: which of `pairs` have a
    live head, or any head with `include_superseded`."""
    if len(pairs) > 64:
        raise ValueError("ordinary shadow batch exceeds bound")
    served = await shard_heads.serving(org, pairs)
    return {key for key, head in served.items() if include_superseded or not head.deleted}


@asynccontextmanager
async def list_candidates(
    org: str, sources: dict[tuple[str, str], str]
) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
    """`source_documents.list_candidates`' Postgres listing over content namespaces: the
    live mirrored copies of the selected sources, each `sources` key a (mirror namespace,
    source id) and its value the public namespace, grouped by public family, a page of 64
    a read (`shard_heads.mirror_copies`)."""
    if not sources:
        raise ValueError("list discovery requires selected sources")
    bindings = sorted(sources)
    originals = [sources[key] for key in bindings]

    async def rows() -> AsyncGenerator[dict[str, Any], None]:
        position = ("", "", "", "")
        set_query_tag("knowledge.mirror.list_candidates")
        while True:
            page = await shard_heads.mirror_copies(org, bindings, originals, position, 64)
            for row in page:
                yield row
            if len(page) < 64:
                return
            last = page[-1]
            position = (
                last["public_namespace"],
                last["public_uri"],
                last["namespace"],
                last["source_uri"],
            )

    async with aclosing(rows()) as stream:
        yield stream


__all__ = [
    "contents",
    "list_candidates",
    "list_projection",
    "ordinary_families",
    "title_projection",
]
