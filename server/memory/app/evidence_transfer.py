"""Handlers for memory.export_evidence / memory.import_evidence.

Export pages `loom.memory_chunks` (with the chunk provenance links per chunk, in either
link layout: per chunk, or compact per session), `loom.session_summaries` or
`loom.operator_edges` for one whole namespace without embeddings: a request bound below
the namespace is refused. A chunk, a digest or a typed link follows the rows it names: one
of a row the caller does not read is left out, and so is a chunk's link to such a row
(`hidden_keys`, `withheld_writer_keys`) and a typed link to a session digest the export
leaves out.
Import re-embeds with the server's embedder and inserts the rows under the
importing identity, so the chunk leg — which filters on `embedding_model` —
sees them on the next search. Same row shapes as the extraction pipeline's
own writers (`write_memory_chunks`, `_insert_session_summary`).
Each exported item names the class of its text (`okf_evidence.evidence_class`), and the
bundle carries no fence marker. An import ignores the class an item names: it stores every
chunk under a source that reads as imported (`okf_evidence.imported_trace`), and writes a
digest only where it repeats its source rows exactly (`summary_sources`)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
from collections.abc import Callable, Coroutine, Iterable
from datetime import datetime
from typing import Any, Literal

from server.core import label_scope
from server.core.background import gather_or_cancel
from server.core.ch import decision_reads, get_client
from server.core.ch_writes import committed_insert_settings
from server.core.datetimes import naive_utc_now, parse_iso_dt
from server.core.errors import AuthInsufficientError
from server.core.naming import named
from server.embedding.documents import document_vectors
from server.identity.app.request_scope import request_narrowed
from server.memory.api.models_evidence_transfer import (
    EvidenceChunk,
    EvidenceDigest,
    EvidenceEdge,
    MemoryExportEvidenceInput,
    MemoryExportEvidenceOutput,
    MemoryImportEvidenceInput,
    MemoryImportEvidenceOutput,
)
from server.memory.app.digest_chain import DIGEST_KEY_PREFIX, digest_key
from server.memory.app.provenance import writer_actor
from server.memory.app.sensitive_passages import embed_plain
from server.memory.domain.okf_evidence import (
    COPIED_EVIDENCE,
    evidence_class,
    evidence_is_high,
    evidence_keys,
    imported_trace,
)
from server.memory.domain.sensitivity import joined_overlaps_high
from server.memory.store.reads import HiddenKeys, WriterKey
from server.observability import audit as _audit
from server.observability import degradations

log = logging.getLogger(__name__)


def _encode_cursor(session_id: str, chunk_index: int) -> str:
    raw = json.dumps([session_id, int(chunk_index)]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[str, int] | None:
    if not cursor:
        return None
    try:
        pad = "=" * (-len(cursor) % 4)
        sid, idx = json.loads(base64.urlsafe_b64decode(cursor + pad).decode())
        return str(sid), int(idx)
    except Exception as exc:  # noqa: BLE001 — a bad cursor restarts the page, not the request
        degradations.partial("memory.export_evidence", "cursor_reset", exc)
        return None


def _text(v: Any) -> str:
    """FixedString columns (content_sha256) arrive as bytes from the driver."""
    if v is None:
        return ""
    if isinstance(v, bytes | bytearray):
        return bytes(v).decode("utf-8", "replace").rstrip("\x00")
    return str(v)


async def _embed_all(embedder: Any, texts: list[str]) -> list[list[float]]:
    """One validated document vector for each imported text."""
    return await document_vectors(embedder, texts, path="memory")


def _iso(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.replace(microsecond=0).isoformat()
    return str(v)


def _encode_edge_cursor(from_key: str, to_key: str, relation: str) -> str:
    raw = json.dumps([from_key, to_key, relation]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_edge_cursor(cursor: str) -> tuple[str, str, str] | None:
    if not cursor:
        return None
    try:
        pad = "=" * (-len(cursor) % 4)
        a, b, c = json.loads(base64.urlsafe_b64decode(cursor + pad).decode())
        return str(a), str(b), str(c)
    except Exception as exc:  # noqa: BLE001 — a bad cursor restarts the page, not the request
        degradations.partial("memory.export_evidence", "cursor_reset", exc)
        return None


async def _export_edges(input: MemoryExportEvidenceInput) -> MemoryExportEvidenceOutput:
    """`kind: edges`: the namespace's live typed links, one per edge whatever its authors,
    paged by edge `(from_key, to_key, relation)`. With `own`, the links the caller's own
    author row holds live, which the answer says it lists."""
    from server.memory.app.ops import edge_author
    from server.memory.store import operator_edges as operator_edges_repo

    rows = await operator_edges_repo.list_live(
        input.org,
        input.namespace,
        limit=int(input.limit) + 1,
        after=_decode_edge_cursor(input.cursor),
        author=edge_author() if input.own else None,
    )
    has_more = len(rows) > input.limit
    rows = rows[: input.limit]
    # A link follows the items at its ends: one that names a row the caller does not read, or
    # a session digest the export leaves out, is left out, with nothing that says so.
    ends = {str(k) for r in rows for k in (r["from_key"], r["to_key"])}
    # `gather_or_cancel` takes awaitables of one type: the results are typed here instead.
    reads: tuple[Coroutine[Any, Any, Any], ...] = (
        _hidden_keys(input, ends),
        _withheld_digests(input, ends),
    )
    keys: HiddenKeys
    digests: set[str]
    keys, digests = await gather_or_cancel(*reads)
    # A `summary:` key names a session's digest only when no live row holds it.
    hidden = keys.hidden | (digests - keys.held)
    edges = [
        EvidenceEdge(
            from_key=str(r["from_key"]),
            to_key=str(r["to_key"]),
            relation=str(r["relation"]),
            confidence=float(r.get("confidence") or 1.0),
            explanation=str(r.get("explanation") or ""),
            created_at=_iso(r.get("created_at")),
            # The table keeps no class of the text a link's writer gave it.
            source_class=COPIED_EVIDENCE,
        )
        for r in rows
        if str(r["from_key"]) not in hidden and str(r["to_key"]) not in hidden
    ]
    next_cursor = ""
    if has_more:
        # After the last link read, kept or not, so a page whose links are all left out
        # still moves on.
        last = rows[-1]
        next_cursor = _encode_edge_cursor(
            str(last["from_key"]), str(last["to_key"]), str(last["relation"])
        )
    return MemoryExportEvidenceOutput(
        edges=edges, has_more=has_more, next_cursor=next_cursor, own=input.own
    )


async def handle_memory_export_evidence(
    input: MemoryExportEvidenceInput,
) -> MemoryExportEvidenceOutput:
    if request_narrowed():
        # The transports refuse it first (`read_scope.honours_read_scope`): none of its reads
        # keeps its answer inside a scope bound below the namespace.
        raise AuthInsufficientError(
            "memory.export_evidence reads the whole namespace; call it with a "
            "namespace-scoped token"
        )
    if input.kind == "edges":
        return await _export_edges(input)
    ch = get_client()
    params: dict[str, Any] = {"org": input.org, "lim": int(input.limit) + 1}
    names, key, where = await _terms(input, params)
    if named(input.session_id):
        where.append("session_id = {sid:String}")
        params["sid"] = input.session_id

    if input.kind == "digests":
        rows = await _digest_page(input, [key, *where], params, input.limit)
        digests = [
            EvidenceDigest(
                session_id=str(r["session_id"]),
                summary_text=str(r.get("summary_text") or ""),
                agent=str(r.get("agent") or "-"),
                user_id=str(r.get("user_id") or "-"),
                key_facts=[str(k) for k in (r.get("key_facts") or [])],
                derived_from=[str(k) for k in (r.get("derived_from") or [])],
                valid_at=_iso(r.get("valid_at")),
                created_at=_iso(r.get("created_at")),
            )
            for r in rows[: input.limit]
        ]
        kept = await _exported(input, digests)
        return MemoryExportEvidenceOutput(
            digests=kept, has_more=len(rows) > input.limit, held_high=len(digests) - len(kept)
        )

    after = _decode_cursor(input.cursor)
    if after is not None:
        where.append("(session_id, chunk_index) > ({c_sid:String}, {c_idx:UInt32})")
        params["c_sid"], params["c_idx"] = after
    rows = await ch.query_all(
        f"""
        SELECT session_id, chunk_index, content_sha256, content, agent, user_id,
               parent_memory_key, line_start, line_end, created_at, source_url, embedding_dim
        FROM loom.memory_chunks FINAL
        WHERE {" AND ".join([names, *where])}
        ORDER BY session_id ASC, chunk_index ASC
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    has_more = len(rows) > input.limit
    rows = rows[: input.limit]
    from server.memory.app.chunk_links import chunk_memory_keys

    links = await chunk_memory_keys(
        ch,
        org=input.org,
        namespace=input.namespace,
        chunks=[(str(r["session_id"]), int(r["chunk_index"])) for r in rows],
    )
    # A chunk follows the row it was cut from, its parent key at its writer: it is left out
    # when the caller reads no row of that key or does not read one of its writer's rows of
    # it, and its link to a key the caller reads no row of is dropped, with nothing that
    # says so.
    parents = [_parent(r) for r in rows]
    named_keys = [*(p.memory_key for p in parents), *(k for v in links.values() for k in v)]
    # `gather_or_cancel` takes awaitables of one type: the results are typed here instead.
    reads: tuple[Coroutine[Any, Any, Any], ...] = (
        _hidden_keys(input, named_keys),
        _withheld_parents(input, parents),
    )
    keys: HiddenKeys
    withheld: set[WriterKey]
    keys, withheld = await gather_or_cancel(*reads)
    hidden = keys.hidden
    shown = [
        r
        for r, parent in zip(rows, parents, strict=True)
        if parent.memory_key not in hidden and parent not in withheld
    ]
    chunks = [
        EvidenceChunk(
            session_id=str(r["session_id"]),
            chunk_index=int(r["chunk_index"]),
            content=_text(r.get("content")),
            content_sha256=_text(r.get("content_sha256")),
            agent=str(r.get("agent") or ""),
            user_id=str(r.get("user_id") or "-"),
            parent_memory_key=str(r.get("parent_memory_key") or ""),
            memory_keys=links.get((str(r["session_id"]), int(r["chunk_index"])), []),
            line_start=int(r.get("line_start") or 0),
            line_end=int(r.get("line_end") or 0),
            created_at=_iso(r.get("created_at")),
            source_url=str(r.get("source_url") or ""),
        )
        for r in shown
    ]
    # After the last chunk read, kept or not.
    next_cursor = (
        _encode_cursor(str(rows[-1]["session_id"]), int(rows[-1]["chunk_index"]))
        if has_more
        else ""
    )
    # A chunk stored without a vector holds a high shape, or the head or tail of one cut at
    # a chunk boundary, which its own text does not show.
    kept = await _exported(input, chunks, [int(r.get("embedding_dim") or 0) == 0 for r in shown])
    # Held back by every row it is linked to, and named with the rows the caller reads.
    for chunk in kept:
        chunk.memory_keys = [k for k in chunk.memory_keys if k not in hidden]
    return MemoryExportEvidenceOutput(
        chunks=kept, has_more=has_more, next_cursor=next_cursor, held_high=len(chunks) - len(kept)
    )


async def _terms(
    input: MemoryExportEvidenceInput, params: dict[str, Any]
) -> tuple[str, str, list[str]]:
    """The terms of the export's chunk and digest statements, their params added to
    `params`: the request's label condition the chunks take (after FINAL), the namespace's
    names alone the digests take (they hold no label column, and follow the rows they
    repeat: `_digest_page`), and the terms both take: the org and live rows."""
    names, key = await label_scope.terms(params, org=input.org, targets=[input.namespace])
    params["org"] = input.org
    return names, key, ["org = {org:String}", "tombstoned_at IS NULL"]


async def _digest_page(
    input: MemoryExportEvidenceInput, where: list[str], params: dict[str, Any], limit: int
) -> list[dict[str, Any]]:
    """Up to `limit` + 1 of the digests `where` names, the latest of each session in session
    order, each one whose text its source rows prove and every one of whose source rows the
    request's label scope admits (`verified_summary_page`)."""
    from server.memory.store.summary_pages import verified_summary_page

    return await verified_summary_page(
        get_client(),
        org=input.org,
        namespace=input.namespace,
        where=" AND ".join(where),
        params=params,
        limit=limit,
        order="session",
        label=await label_scope.scope(input.org, [input.namespace]),
    )


async def _withheld_digests(input: MemoryExportEvidenceInput, keys: Iterable[str]) -> set[str]:
    """Of `keys`, the session digest keys (`digest_chain.digest_key`) of the sessions whose
    latest digest is not proved from rows the caller reads (`_digest_page`): a link names a
    session's digest only beside it. The answer decides which links the caller sees, so the
    reads run as decision reads."""
    sessions = {k.removeprefix(DIGEST_KEY_PREFIX) for k in keys if k.startswith(DIGEST_KEY_PREFIX)}
    if not sessions:
        return set()
    params: dict[str, Any] = {"sessions": sorted(sessions)}
    _, key, where = await _terms(input, params)
    where = [key, *where, "session_id IN {sessions:Array(String)}"]
    with decision_reads():
        served = await _digest_page(input, where, params, len(sessions))
    return {digest_key(s) for s in sessions - {str(r["session_id"]) for r in served}}


async def _hidden_keys(input: MemoryExportEvidenceInput, keys: Iterable[str]) -> HiddenKeys:
    """Of `keys`, those a live row of the namespace holds, and those of them whose live rows
    the caller's label scope admits none of, which an export names nowhere (`hidden_keys`)."""
    import server.memory.store as memory_repo

    return await memory_repo.hidden_keys(input.org, input.namespace, {k for k in keys if k})


def _parent(row: dict[str, Any]) -> WriterKey:
    """The row a chunk was cut from: its parent key at its writer, '' when it names none."""
    return WriterKey(
        str(row.get("agent") or ""),
        str(row.get("user_id") or "-"),
        str(row.get("parent_memory_key") or ""),
    )


async def _withheld_parents(
    input: MemoryExportEvidenceInput, parents: Iterable[WriterKey]
) -> set[WriterKey]:
    """Of `parents` (`_parent`), those a row of which the caller does not read
    (`withheld_writer_keys`): a chunk does not always name the session of the row it was cut
    from, so any of its writer's rows of the key may be that row."""
    import server.memory.store as memory_repo

    asked = {p for p in parents if p.memory_key}
    return await memory_repo.withheld_writer_keys(input.org, input.namespace, asked)


def _trace(item: Any) -> str:
    """The source trace an item's class reads: a chunk's `source_url`; a digest has none."""
    return item.source_url if isinstance(item, EvidenceChunk) else ""


async def _exported(
    input: MemoryExportEvidenceInput, items: list[Any], stored_held: list[bool] | None = None
) -> list[Any]:
    """The `items` that are exported, each naming its class (`okf_evidence.evidence_class`):
    all but those `okf_evidence.evidence_is_high` keeps back, given which of their linked
    keys were ever 'high', and those `stored_held` marks (a chunk stored without a vector),
    from one read of their linked keys (`evidence_marks`). With `include_high` every item is
    exported, and each one that would have been kept back is audited as a key read of a
    'high' row is."""
    if not items:
        return items
    import server.memory.store as memory_repo

    linked = [k for item in items for k in evidence_keys(item) if k]
    marks = await memory_repo.evidence_marks(input.org, input.namespace, linked)
    for item in items:
        item.source_class = evidence_class(item, marks.own, _trace(item))
    marked = stored_held or [False] * len(items)
    held = [h or evidence_is_high(item, marks.high) for item, h in zip(items, marked, strict=True)]
    if not input.include_high:
        return [item for item, h in zip(items, held, strict=True) if not h]
    await _audit.emit_many(
        "memory.sensitive_read",
        org=input.org,
        namespace=input.namespace,
        actor=writer_actor("-"),
        subjects=[
            {
                "kind": input.kind,
                "session_id": item.session_id,
                **({"chunk_index": item.chunk_index} if input.kind == "chunks" else {}),
                "memory_keys": [k for k in evidence_keys(item) if k],
            }
            for item, h in zip(items, held, strict=True)
            if h
        ],
    )
    return items


def _importer_user(input: MemoryImportEvidenceInput) -> str | None:
    """The user an import stamps on every chunk, or None to keep each exported
    chunk's own: the request's user when it names one, else the user its token
    is pinned to (read_user_id) — a pinned token never writes another user's
    rows. A request naming a user other than its token's pin is refused, as a
    read under that token is."""
    from server.auth.context import current_auth
    from server.identity.domain.read_scope import resolve_read_filters

    return resolve_read_filters(
        requested="namespace", user_id=input.user_id, session_id=None, auth=current_auth()
    ).user_id


async def _refused(
    input: MemoryImportEvidenceInput,
    kind: str,
    session_id: str,
    texts: list[str],
    out: MemoryImportEvidenceOutput,
) -> bool:
    """Refuse (blacklist), as memory.bulk_set: a matching item is dropped, its pattern's hit
    counted and logged, and the rest of the batch is written. Every text the row stores is
    checked, so a pattern cannot ride in through an imported chunk or digest."""
    from server.memory.app.blacklist_guard import find_match, note_hit

    for text in texts:
        hit = await find_match(org=input.org, namespace=input.namespace, value=text)
        if hit is not None:
            if not hit.pattern_id:  # too long for this request's regexes, not a match
                out.unchecked += 1
            await note_hit(hit.pattern_id)
            log.warning(
                "import_evidence dropped %s %s session=%r pattern=%s scope=%s",
                "blacklisted" if hit.pattern_id else "unchecked",
                kind,
                session_id,
                hit.pattern_id,
                hit.scope,
            )
            return True
    return False


async def _without_forgotten[T](
    input: MemoryImportEvidenceInput,
    kind: Literal["chunks", "digests"],
    items: list[T],
    policy: list[dict[str, Any]],
    name: Callable[[T], str],
    out: MemoryImportEvidenceOutput,
) -> list[T]:
    """The `items` whose row in `policy` holds no text a previous deletion refuses
    (`refusals.without_forgotten`). A deletion is a decision, as a blacklist pattern is:
    an item that holds one is dropped, counted in `skipped` and named by `name` in
    `forgotten_chunks` or `forgotten_digests`, as `kind` says, and the rest of the call
    is written. The insert's fence still checks what is written. An unfinished erasure
    that may reach the call fails it here, whatever the items: the insert reads the
    policy only for a chunk and for a digest with complete source proof."""
    from server.memory.store import refusals

    kept, gone = await refusals.without_forgotten(get_client(), items, policy)
    if gone:
        names = [name(item) for item in gone]
        out.skipped += len(gone)
        (out.forgotten_chunks if kind == "chunks" else out.forgotten_digests).extend(names)
        # The ids of the items, never their text.
        log.info(
            "memory.import_evidence: %d %s refused by a previous deletion left out for %s/%s: %s",
            len(gone),
            kind,
            input.org,
            input.namespace,
            names,
        )
    return kept


def _chunk_row(
    input: MemoryImportEvidenceInput, c: EvidenceChunk, user: str | None, model: str, now: datetime
) -> dict[str, Any]:
    """The `loom.memory_chunks` row of an imported chunk, before its vector."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "agent": input.agent,
        "user_id": user or c.user_id or "-",
        "session_id": c.session_id,
        "chunk_index": int(c.chunk_index),
        "content_sha256": hashlib.sha256(c.content.encode("utf-8")).hexdigest(),
        "content": c.content,
        "embedding": [],
        "embedding_model": model,
        "embedding_dim": 0,
        "parent_memory_key": c.parent_memory_key or (c.memory_keys[0] if c.memory_keys else ""),
        "line_start": int(c.line_start or 0),
        "line_end": int(c.line_end or 0),
        "source_url": imported_trace(c.source_url or input.source_trace),
        "created_at": now,
        "tombstoned_at": None,
    }


async def _read_hold(chunks: list[EvidenceChunk]) -> list[bool]:
    """For each chunk, whether it is written without a vector: it reads as high, or holds
    part of a key cut at its boundary with the next chunk of its session
    (`joined_overlaps_high`)."""
    if not chunks:
        return []
    return await asyncio.to_thread(
        joined_overlaps_high, [(c.session_id, c.chunk_index, c.content) for c in chunks]
    )


async def _held_by_either(
    chunks: list[tuple[EvidenceChunk, bool]],
) -> list[tuple[EvidenceChunk, bool]]:
    """`chunks`, what is left of the call after a drop, each with its hold from before the
    drop or its hold in the text the chunks that are left make, whichever holds it. The
    read before the drop alone misses a key when the dropped chunk shared its index with
    another text: a session with two texts at one index is read in pairs, and a pair with
    no overlap is not joined. The read after the drop alone misses a key the dropped
    chunk shared with its neighbour: the gap it leaves ends the rebuilt text."""
    again = await _read_hold([c for c, _ in chunks])
    return [(c, held or held_after) for (c, held), held_after in zip(chunks, again, strict=True)]


async def _chunks_with_hold(
    input: MemoryImportEvidenceInput, out: MemoryImportEvidenceOutput
) -> list[tuple[EvidenceChunk, bool]]:
    """The chunks of the call that may be written, each with whether it is written
    without a vector (`_read_hold`). Each session's text is rebuilt from every chunk of
    the call that has content and a session, before a chunk is dropped for a blacklist
    pattern, so the chunk beside a dropped one keeps the hold for the key they share;
    after a drop the hold is read again over the chunks that are left
    (`_held_by_either`)."""
    sent = [c for c in input.chunks if c.content.strip() and c.session_id]
    held = await _read_hold(sent)
    kept = [
        (c, h)
        for c, h in zip(sent, held, strict=True)
        if not await _refused(input, "chunk", c.session_id, [c.content], out)
    ]
    out.skipped += len(input.chunks) - len(kept)
    return await _held_by_either(kept) if len(kept) < len(sent) else kept


async def _write_chunks(
    input: MemoryImportEvidenceInput,
    chunks: list[tuple[EvidenceChunk, bool]],
    user: str | None,
    embedder: Any,
    now: datetime,
    out: MemoryImportEvidenceOutput,
) -> None:
    """Embed and insert `chunks`, each with its hold (`_chunks_with_hold`), and their
    links, less the chunks that hold a text a previous deletion refuses: those get no
    vector, no row and no link, and the hold of the others is read again without them
    (`_held_by_either`)."""
    from server.memory.app.chunk_links import SOURCES_TABLE, import_link_rows
    from server.memory.store import refusals

    ch = get_client()
    rows = [_chunk_row(input, c, user, embedder.model_name, now) for c, _ in chunks]
    # Before the embedding: an import sends the same chunks on every run.
    kept = await _without_forgotten(
        input,
        "chunks",
        [(c, row, held) for (c, held), row in zip(chunks, rows, strict=True)],
        [refusals.raw_content_policy_row(row) for row in rows],
        lambda item: f"{item[0].session_id}:{item[0].chunk_index}",
        out,
    )
    holds = [(c, held) for c, _, held in kept]
    if len(kept) < len(chunks):
        holds = await _held_by_either(holds)
    embedded = await embed_plain(
        [c.content for c, _ in holds],
        lambda texts: _embed_all(embedder, texts),
        held=[held for _, held in holds],
    )
    without_vector = sum(1 for e in embedded if e.held)
    if without_vector:
        log.info(
            "memory.import_evidence: %d chunks written without a vector for %s/%s",
            without_vector,
            input.org,
            input.namespace,
        )
    written: list[dict[str, Any]] = []
    link_specs: list[tuple[str, int, str, int, int, list[str]]] = []
    for (c, row, _), e in zip(kept, embedded, strict=True):
        if not e.written:
            out.skipped += 1
            continue
        if c.content_sha256 and c.content_sha256 != row["content_sha256"]:
            out.edited.append(f"{c.session_id}:{c.chunk_index}")
        if e.vector:
            out.embedding_dim = len(e.vector)
        row.update(embedding=e.vector, embedding_dim=len(e.vector))
        written.append(row)
        link_specs.append(
            (
                c.session_id,
                int(c.chunk_index),
                row["content_sha256"],
                int(c.line_start or 0),
                int(c.line_end or 0),
                [k for k in c.memory_keys if k],
            )
        )
    if written:
        await refusals.insert_content_rows(ch, "loom.memory_chunks", written)
        out.chunks_written = len(written)
    link_rows = import_link_rows(
        org=input.org, namespace=input.namespace, agent=input.agent, chunks=link_specs, now=now
    )
    if link_rows:
        await ch.insert(
            SOURCES_TABLE,
            link_rows,
            settings=committed_insert_settings(),
        )
        out.links_written = len(link_rows)


async def handle_memory_import_evidence(
    input: MemoryImportEvidenceInput,
) -> MemoryImportEvidenceOutput:
    from server.embedding import get_embedder
    from server.memory.store import build_session_summary_row, summary_sources

    embedder = get_embedder()
    ch = get_client()
    now = naive_utc_now()
    out = MemoryImportEvidenceOutput(embedding_model=embedder.model_name)

    chunks = await _chunks_with_hold(input, out)
    importer_user = _importer_user(input)
    if chunks:
        await _write_chunks(input, chunks, importer_user, embedder, now, out)

    digests = [
        d
        for d in input.digests
        if d.summary_text.strip()
        and d.session_id
        and not await _refused(input, "digest", d.session_id, [d.summary_text, *d.key_facts], out)
    ]
    out.skipped += len(input.digests) - len(digests)
    if digests:
        drows = [
            build_session_summary_row(
                org=input.org,
                namespace=input.namespace,
                agent=input.agent,
                user_id=importer_user or d.user_id or "-",
                session_id=d.session_id,
                run_id=str(getattr(input, "run_id", "") or "-"),
                summary_text=d.summary_text,
                embedding_model=embedder.model_name,
                key_facts=list(d.key_facts or []),
                derived_from=list(d.derived_from or []),
                valid_at=parse_iso_dt(d.valid_at) if d.valid_at else None,
                created_at=now,
            )
            for d in digests
        ]
        # Left out here: the insert's check refuses the whole call for a proven digest.
        drows = await _without_forgotten(
            input,
            "digests",
            drows,
            [summary_sources.policy_row(row) for row in drows],
            lambda row: str(row["session_id"]),
            out,
        )
        embedded = await embed_plain(
            [row["summary_text"] for row in drows], lambda texts: _embed_all(embedder, texts)
        )
        embedded_rows: list[dict[str, Any]] = []
        for row, e in zip(drows, embedded, strict=True):
            if not e.written:
                out.skipped += 1
                continue
            if e.vector:
                out.embedding_dim = len(e.vector)
            row.update(summary_embedding=e.vector, embedding_dim=len(e.vector))
            embedded_rows.append(row)
        if embedded_rows:
            # The insert writes the digests whose source proof is complete.
            out.digests_written = await summary_sources.insert_verified_summaries(ch, embedded_rows)
            out.skipped += len(embedded_rows) - out.digests_written
    return out
