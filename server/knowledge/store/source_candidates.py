"""Metadata discovery streams; content is fetched only at admitted chunk keys."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing, asynccontextmanager
from typing import Any, Literal, Protocol

from server.core import bm25
from server.core.ch import CHClient, get_client, set_query_tag
from server.knowledge.domain.live_chunks import live_chunk_sql

# `recent` is the lexical leg of a search ordered by date (`recent_statement`).
Leg = Literal["semantic", "lexical", "keys", "recent"]
ChunkKey = tuple[str, str, int, int, int]


def chunk_key(row: dict[str, Any]) -> ChunkKey:
    """The exact key a chunk row is read at: its address, version and revision."""
    return (
        row["namespace"],
        row["source_uri"],
        int(row["chunk_idx"]),
        int(row["doc_version"]),
        int(row["revision"]),
    )


class _Reader(Protocol):
    async def query_all(
        self, sql: str, params: dict[str, Any] | None = ...
    ) -> list[dict[str, Any]]: ...


async def chunks(
    org: str,
    model: str,
    keys: list[ChunkKey],
    *,
    ch: _Reader | None = None,
    embedded_only: bool = True,
    mirrored: bool = True,
) -> list[dict[str, Any]]:
    """Fetch one bounded batch at its admitted key, never a replacement version.
    `mirrored=False` is the ordinary pass of a search ordered by date reading its page's
    hit columns: the statement keeps the request's query tag."""
    if keys and mirrored:
        set_query_tag("knowledge.mirror.hydrate")
    return await _read_chunks(
        org,
        model,
        keys,
        "content, context, tags, chunk_metadata, ingested_at, agent, session_id, "
        "toString(source_class) AS source_class",
        ch=ch,
        embedded_only=embedded_only,
    )


async def chunk_keys(
    org: str, model: str, keys: list[ChunkKey], *, embedded_only: bool = True
) -> list[ChunkKey]:
    """Probe exact live keys without transferring content or context."""
    if keys:
        set_query_tag("knowledge.mirror.search_proof")
    rows = await _read_chunks(org, model, keys, "", embedded_only=embedded_only)
    return [chunk_key(row) for row in rows]


async def _read_chunks(
    org: str,
    model: str,
    keys: list[ChunkKey],
    fields: str,
    *,
    ch: _Reader | None = None,
    embedded_only: bool = True,
) -> list[dict[str, Any]]:
    if not keys:
        return []
    if len(keys) > 64:
        raise ValueError("chunk hydration batch exceeds bound")
    keys = sorted(set(keys))
    return await (ch or get_client()).query_all(
        "SELECT namespace, source_uri, chunk_idx, doc_version, "
        "JSONExtractUInt(chunk_metadata, 'revision') AS revision"
        + (", " + fields if fields else "")
        + " FROM loom.chunks WHERE org = {org:String} "
        "AND namespace IN {nss:Array(String)} AND embedding_model = {model:String} "
        + ("AND embedding_dim > 0 " if embedded_only else "")
        + "AND "
        + live_chunk_sql(namespaces="nss", model="model")
        + " "
        "AND (namespace, source_uri, chunk_idx, doc_version, "
        "JSONExtractUInt(chunk_metadata, 'revision')) "
        "IN {keys:Array(Tuple(String, String, UInt32, UInt64, UInt64))} "
        "LIMIT {limit:UInt32}",
        params={
            "org": org,
            "nss": sorted({key[0] for key in keys}),
            "model": model,
            "keys": keys,
            "limit": len(keys) + 1,
        },
    )


def recent_statement(
    where: list[str], params: dict[str, Any], *, page_k: int | None
) -> tuple[str, dict[str, Any]]:
    """The order statement of a search by date: the chunks under `where` whose text or
    context holds one of `params["toks"]`, newest document first by `dated_at`, one row
    per document version (its first matching chunk). The order, the one-per-version cut
    and the page limit are the statement's. It reads the two lower-case text columns,
    the key columns, the chunk's revision and `dated_at`, plus what `where` filters on:
    no vector and no `content`, which the keyed read (`chunks`) fetches for the rows
    kept. `page_k` rows for the ordinary pass; None streams every row, with the constant
    columns a mirrored candidate carries, for the pass over a mirror's copies."""
    params = {name: value for name, value in params.items() if name not in ("q", "top_k")}
    constants, limit, tail = "", "LIMIT {page_k:UInt32}", ""
    if page_k is None:
        constants = ", 1.0 AS distance, 0.0 AS lexical, [] AS matched"
        limit, tail = "", "FORMAT JSONEachRow"
    else:
        params["page_k"] = int(page_k)
    # A chunk with no text is no lexical candidate, whatever its context. Direct read
    # is off, as every text-index leg sets it: it can drop rows under ORDER BY ... LIMIT.
    return (
        f"""
        SELECT namespace, source_uri, chunk_idx, doc_version,
            JSONExtractUInt(chunk_metadata, 'revision') AS revision, dated_at{constants}
        FROM loom.chunks
        PREWHERE (hasAnyTokens(content_lc, {{toks:Array(String)}})
            OR hasAnyTokens(context_lc, {{toks:Array(String)}})) AND content_lc != ''
        WHERE {" AND ".join(where)}
        ORDER BY dated_at DESC, namespace DESC, source_uri DESC, doc_version DESC, chunk_idx ASC
        LIMIT 1 BY namespace, source_uri, doc_version
        {limit}
        SETTINGS query_plan_direct_read_from_text_index = 0
        {tail}""",
        params,
    )


def statement(
    where: list[str],
    params: dict[str, Any],
    *,
    leg: Leg,
    access_keys: list[str] | None,
) -> tuple[str, dict[str, Any]]:
    """Use trusted shared chunk filters; a Postgres head never depends on CH ACL keys."""
    where, params = list(where), dict(params)
    if access_keys is not None:
        params["acl_keys"] = access_keys
        where.append(
            "(namespace, source_uri) IN (SELECT namespace, source_uri "
            "FROM loom.documents FINAL WHERE org = {org:String} "
            "AND namespace IN {nss:Array(String)} AND superseded_at IS NULL "
            "AND hasAny(access_keys, {acl_keys:Array(String)}))"
        )
    if leg == "recent":
        return recent_statement(where, params, page_k=None)
    prelude, score, matched = "", "0.0", "[]"
    order = "distance ASC"
    if leg == "lexical":
        params["idfs"] = [1.0] * len(params["toks"])
        params["avgdl"] = 256.0
        prelude = (
            "WITH arrayConcat(splitByNonAlpha(context_lc), splitByNonAlpha(content_lc)) AS words"
        )
        score = bm25.bm25_sum_sql(
            bm25.tf_array_sql("countEqual(words, tok)", "{toks:Array(String)}"),
            "{idfs:Array(Float32)}",
            dl="length(words)",
            avgdl="{avgdl:Float32}",
        )
        where.extend(
            [
                "(hasAnyTokens(content_lc, {toks:Array(String)}) "
                "OR hasAnyTokens(context_lc, {toks:Array(String)}))",
                "content != ''",
            ]
        )
        order = "lexical DESC, distance ASC"
    elif leg == "keys":
        where.append("hasAny(keys, {keys:Array(String)})")
        matched = "arrayIntersect(keys, {keys:Array(String)})"
        order = "length(matched) DESC, distance ASC"
    elif leg != "semantic":
        raise ValueError("unknown candidate leg")
    return (
        f"""{prelude}
        SELECT namespace, source_uri, chunk_idx, doc_version,
            JSONExtractUInt(chunk_metadata, 'revision') AS revision,
            cosineDistance(embedding, {{q:Array(Float32)}}) AS distance,
            {score} AS lexical, {matched} AS matched
        FROM loom.chunks WHERE {" AND ".join(where)}
        ORDER BY {order}, namespace, source_uri, chunk_idx, doc_version DESC
        SETTINGS query_plan_direct_read_from_text_index = 0
        FORMAT JSONEachRow""",
        params,
    )


async def _rows(body: AsyncIterator[bytes]) -> AsyncGenerator[dict[str, Any], None]:
    pending = b""
    async for block in body:
        lines = (pending + block).split(b"\n")
        pending = lines.pop()
        for line in lines:
            if line:
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError("invalid candidate row")
                yield value
    if pending:
        value = json.loads(pending)
        if not isinstance(value, dict):
            raise ValueError("invalid candidate row")
        yield value


@asynccontextmanager
async def candidates(
    sql: str, params: dict[str, Any], *, ch: CHClient | None = None
) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
    set_query_tag("knowledge.mirror.candidates")
    async with (ch or get_client()).raw_stream(sql, params) as body:
        async with aclosing(_rows(body)) as rows:
            yield rows
