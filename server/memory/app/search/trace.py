"""memory.search_trace (the per-candidate scoring breakdown) and
memory.search_trace_log (the recorded per-query telemetry)."""

from __future__ import annotations

from collections.abc import Awaitable
from contextlib import nullcontext
from typing import Any

import server.memory.store as memory_repo
from server.core import pg, request_work, tenant_slots
from server.core.background import gather_or_cancel
from server.core.ch import get_client, sequential_reads
from server.core.errors import (
    PastTimeUnsupportedError,
    ValidationError,
    VectorInputTooLargeError,
)
from server.core.naming import named
from server.embedding import get_embedder
from server.embedding.bound import bounded_embed
from server.memory.api.models_search import (
    SEARCH_ENTITY_FILTER_MAX,
    MemorySearchTraceInput,
    MemorySearchTraceOutput,
    SearchTraceLogInput,
    SearchTraceLogOutput,
    _MemorySearchHit,
    _SearchTraceHit,
    _SearchTraceLogRow,
)
from server.memory.app import scan_ceiling
from server.memory.app.search import pg_validation
from server.memory.app.search.filters import read_filters
from server.memory.app.search.query_spelling import embed_query
from server.memory.app.search.shared_definitions import without_withheld_definitions
from server.memory.app.search.vector_legs import _plane_fields, _stamp_row_fields
from server.memory.domain.provenance import copied_of
from server.memory.domain.search_sql import reads_whole_namespace
from server.memory.domain.search_types import hit_row, split_chunk_key


async def handle_memory_search_trace(input: MemorySearchTraceInput) -> Any:
    """Same shape as memory.search; returns the vector leg's per-candidate scoring
    breakdown (entity_boost + rank_score as separate columns; no fusion, assembly or
    reranker).
    """
    from server.auth.context import current_auth
    from server.identity.domain.read_scope import pin_read_filters
    from server.memory.app.retrieval import SearchQuery, vector_search_trace
    from server.observability.otel import traced

    sent = [
        name
        for name in ("known_as_of", "as_of", "stated_dates_only")
        if getattr(input, name) not in (None, False)
    ]
    if sent:
        raise PastTimeUnsupportedError(
            f"memory.search_trace does not take {', '.join(sent)}: it scores the vector leg "
            "over today's rows. Send memory.search with the time field for the hits of "
            "another time, or trace today's search without it."
        )
    if input.reviewed_only:
        # The trace scores the vector leg alone and runs no review check.
        raise ValidationError("reviewed_only is not served by memory.search_trace")
    if input.since is not None or input.until is not None:
        # Nor the date check, which dates a row by its head: the copies the leg reads would
        # trace rows memory.search drops, and leave out rows it serves.
        raise ValidationError("since and until are not served by memory.search_trace")
    if input.entity_type is not None:
        # Nor the type check, which alone makes a typed search's rows exact.
        raise ValidationError(
            "entity_type is not served by memory.search_trace: it scores the vector leg and "
            "runs no type check"
        )
    if len(input.entity_filter) > SEARCH_ENTITY_FILTER_MAX:
        raise VectorInputTooLargeError("entity_filter accepts at most 64 raw names")
    input, _ = pin_read_filters(input, current_auth())
    input = input.model_copy(update={"run_id": named(input.run_id)})
    if reads_whole_namespace(input):
        scan_ceiling.refuse_search(input.org, input.namespace)
    # The org's scan share is checked before the query embedding.
    tenant_slots.check_vector_scan(input.org)
    embedder = get_embedder()
    with traced("embed.compute.query", model=embedder.model_name):
        query_vec, spellings = await embed_query(
            lambda text: bounded_embed(embedder, text),
            input.query,
            input,
            embedder.model_name,
        )

    entity_filter_lower = [t.lower() for t in (input.entity_filter or [])]

    # At the barrier, read sequentially when the barrier says so, and name a parked
    # write, as a search does.
    sequential = await pg_validation.admit(input.org, [input.namespace], parked="heads")
    with (
        traced("ch.query.memory_embeddings", op="search_trace"),
        sequential_reads() if sequential else nullcontext(),
    ):
        hits = await vector_search_trace(
            SearchQuery(
                org=input.org,
                namespace=input.namespace,
                **read_filters(input),
                embedding_model=embedder.model_name,
                query_vec=query_vec,
                top_k=input.top_k,
                entity_filter=list(input.entity_filter or []),
            )
        )

    fresh = await _served(input, hits)
    # The check memory.search makes, so a trace serves no withheld definition either.
    served = await without_withheld_definitions(input.org, input.namespace, fresh)
    for h in served:
        # The namespace the row is in: a labelled row's shadow, whose sets the run takes.
        request_work.note_served(hit_row(h, input.namespace)[0])
    results: list[_SearchTraceHit] = []
    for i, h in enumerate(served, start=1):
        results.append(
            _SearchTraceHit(
                memory_key=h.memory_key,
                memory_type=h.memory_type,
                content_excerpt=h.content_excerpt,
                distance=h.distance,
                similarity=1.0 - h.distance,
                entity_boost=h.entity_boost,
                rank_score=h.rank_score,
                rank=i,
                source_class=copied_of(h.source_class),
                **_plane_fields(h),
            )
        )
    return MemorySearchTraceOutput(
        results=results,
        embedding_model=embedder.model_name,
        entity_filter=entity_filter_lower,
        query_spellings=spellings or {},
        query_spellings_skipped=spellings is None,
        stale_dropped=len(hits) - len(fresh),
    )


async def _served(input: MemorySearchTraceInput, hits: list[Any]) -> list[Any]:
    """The hits the Postgres authority still serves, checked as memory.search checks its
    own (`pg_validation`); all of them under the ClickHouse authority. The probes carry
    only what the check reads: source, namespace, key, type, version, identity and the
    row's content hash."""
    if not pg.enabled():
        return hits
    probes = [
        _stamp_row_fields(
            h,
            _MemorySearchHit(
                memory_key=h.memory_key,
                memory_type=h.memory_type,
                content_excerpt="",
                distance=h.distance,
                similarity=1.0 - h.distance,
                version=h.version,
            ),
        )
        for h in hits
    ]
    stale = await pg_validation.stale_flags(input.org, input.namespace, probes)
    return [h for h, s in zip(hits, stale, strict=True) if not s]


async def reader_actors(org: str, me: str) -> list[str]:
    """Every actor spelling of the caller's principal in `org`: `me`, plus the same kind
    over each spelling the directory ties to its subject there (`subject_in`: login handle
    and verified email, auth.aliases — the rule grants fold by), so one person reads one
    history. A platform admin in another org is `platform:<subject>` there alone, which no
    member's spelling ties to."""
    if not me:
        return []
    from server.auth.aliases import subject_aliases
    from server.auth.context import current_auth
    from server.core.principals import actor_for, is_platform, process_caller, subject_in

    auth = current_auth()
    if auth is None or not auth.subject:
        return [me]
    subject = subject_in(auth, org)
    if is_platform(subject):
        return list(dict.fromkeys([me, subject]))
    sa = process_caller(auth)
    spellings = await subject_aliases(org, subject)
    return list(dict.fromkeys([me, *(actor_for(s, is_service_account=sa) for s in spellings)]))


async def _served_keys(org: str, namespace: str, rows: list[Any]) -> list[Any]:
    """`rows` with only the keys the request is served now (`_keys_read`), each with its
    score, and their counts less the keys left out: one judgment of every key the page
    lists, none for a page that lists none. A read that fails raises: no row is served
    from one."""
    keys = {str(k) for r in rows for k in r.get("returned_keys") or ()}
    if not keys:
        return rows
    read = await _keys_read(org, namespace, keys)
    out = []
    for r in rows:
        listed = list(r.get("returned_keys") or ())
        scores = list(r.get("returned_scores") or ())
        kept = [i for i, k in enumerate(listed) if str(k) in read]
        if len(kept) == len(listed):
            out.append(r)
            continue
        out.append(
            {
                **r,
                "returned_keys": [listed[i] for i in kept],
                "returned_scores": [scores[i] for i in kept if i < len(scores)],
                "result_count": max(int(r.get("result_count") or 0) - (len(listed) - len(kept)), 0),
            }
        )
    return out


async def _keys_read(org: str, namespace: str, keys: set[str]) -> set[str]:
    """Of `keys`, those the request's label scope serves: a memory key at which it reads a
    row in `namespace` or its derived shadow (`HiddenKeys.read`), and a chunk's id
    (`chunk:<session>:<index>`) at which it reads a live chunk there (`read_chunks`) that
    follows the row it was cut from, as an evidence export judges a chunk: that row's key
    is not hidden from the request (`HiddenKeys.hidden`), and the request reads each row of
    the chunk's writer at the key (`withheld_writer_keys`). A chunk cut from no memory row,
    a transcript's, is judged by its own labels. It fails closed: a key no row holds, or an
    id at which the request reads no live chunk, is not served. The chunks are read first,
    then the keys and the chunks' rows together."""
    at = {k: split_chunk_key(k) for k in keys if k.startswith("chunk:")}
    pairs = {(sid, idx) for sid, idx in at.values() if idx is not None}
    found = await memory_repo.read_chunks(org, namespace, pairs)
    parents = {c.parent for c in found if c.parent.memory_key}
    named = (keys - at.keys()) | {p.memory_key for p in parents}
    # `gather_or_cancel` takes awaitables of one type: the results are typed here instead.
    reads: tuple[Awaitable[Any], ...] = (
        memory_repo.hidden_keys(org, namespace, named),
        memory_repo.withheld_writer_keys(org, namespace, parents),
    )
    held: memory_repo.HiddenKeys
    withheld: set[memory_repo.WriterKey]
    held, withheld = await gather_or_cancel(*reads)
    chunks = {
        (c.session_id, c.chunk_index)
        for c in found
        if not c.parent.memory_key
        or (c.parent.memory_key not in held.hidden and c.parent not in withheld)
    }
    return {k for k in keys - at.keys() if k in held.read} | {
        k for k, pair in at.items() if pair in chunks
    }


def _empty_reason(*, admin: bool) -> str:
    """Why an answer holds no rows. It reads the deployment's setting and the caller's
    own role, never the table: a reader gets the same reason whether or not other
    principals searched. The setting is checked first, as the cause whoever asks."""
    from server.settings import settings

    if not settings.search_trace_log_enabled:
        return "log_off"
    return "" if admin else "own_rows_only"


async def handle_memory_search_trace_log(input: SearchTraceLogInput) -> SearchTraceLogOutput:
    """Read the per-query recall telemetry (loom.search_trace_log) for a
    namespace: query text, returned keys+scores, abstain/risk, latency. Lets a
    caller correlate recalled memories to downstream outcomes over the wire,
    without direct ClickHouse access. Rows are recorded only under
    LOOM_SEARCH_TRACE_LOG_ENABLED; an empty answer says why in `empty_reason`.

    A row records the keys its search served under the namespace searched, a labelled
    row's too, whoever asked: each row lists only the keys at which the reader's label
    scope reads a row now, or, for a chunk's id, a live chunk that follows a row it reads
    (`_served_keys`), so neither an admin reading another principal's searches nor a
    reader whose label lapsed is served a key its labels hide, and a key no row it reads
    holds is not listed. The page is ordered and cut before the keys are judged, by
    columns other than the keys and their scores."""
    where = [
        "org = {org:String}",
        "namespace = {ns:String}",
        "ts > now() - toIntervalHour({h:UInt32})",
    ]
    params: dict[str, Any] = {
        "org": input.org,
        "ns": input.namespace,
        "h": int(input.since_hours),
        "lim": int(input.limit),
    }
    # A namespace admin reads every row; anyone else only the rows recorded for its own
    # server-stamped principal (the body's `agent` is a label anyone can name). Rows
    # written before the actor was stamped carry '' and are an admin's only.
    from server.auth.authz import row_in_scope
    from server.memory.app.provenance import writer_actor
    from server.operations.base import Role

    admin = await row_in_scope(input.org, input.namespace, Role.ADMIN)
    if not admin:
        actors = await reader_actors(input.org, writer_actor())
        if not actors:
            return SearchTraceLogOutput(rows=[], empty_reason=_empty_reason(admin=False))
        where.append("actor IN {actors:Array(String)}")
        params["actors"] = actors
    if named(input.agent, wildcard=True):
        where.append("agent = {agent:String}")
        params["agent"] = input.agent
    if named(input.run_id):
        where.append("run_id = {rid:String}")
        params["rid"] = input.run_id
    # `ts` counts whole seconds, and searches often share one, as the legs of one call do.
    # Rows of one second are ordered by every column served but the keys and their scores,
    # which may name rows the reader's labels hide, so a `cut.next` that replays the call
    # serves them in the order the first page did.
    rows = await get_client().query_all(
        f"""
        SELECT ts, agent, query, returned_keys, returned_scores, top_k,
               result_count, abstain, retrieval_risk, embedding_model,
               latency_ms, run_id, operation, source_class
        FROM loom.search_trace_log
        WHERE {" AND ".join(where)}
        ORDER BY ts DESC, agent, query, top_k, result_count, abstain, retrieval_risk,
                 embedding_model, latency_ms, run_id, operation, source_class
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    rows = await _served_keys(input.org, input.namespace, rows)
    return SearchTraceLogOutput(
        rows=[
            _SearchTraceLogRow(
                ts=r["ts"],
                agent=str(r.get("agent") or ""),
                query=str(r.get("query") or ""),
                # A row logged before searches stored a class names none: read as copied.
                source_class=copied_of(str(r.get("source_class") or "")),
                returned_keys=list(r.get("returned_keys") or []),
                returned_scores=[float(x) for x in (r.get("returned_scores") or [])],
                top_k=int(r.get("top_k") or 0),
                result_count=int(r.get("result_count") or 0),
                abstain=bool(r.get("abstain")),
                retrieval_risk=str(r.get("retrieval_risk") or ""),
                embedding_model=str(r.get("embedding_model") or ""),
                latency_ms=int(r.get("latency_ms") or 0),
                run_id=str(r.get("run_id") or "-"),
                operation=str(r.get("operation") or ""),
            )
            for r in rows
        ],
        empty_reason="" if rows else _empty_reason(admin=admin),
    )
