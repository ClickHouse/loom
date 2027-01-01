"""memory.search_trace (the per-candidate scoring breakdown) and
memory.search_trace_log (the recorded per-query telemetry)."""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any

from server.core import label_scope, pg, request_work, tenant_slots
from server.core.ch import get_client, op_named, sequential_reads
from server.core.diagnostics import private_work
from server.core.errors import (
    PastTimeUnsupportedError,
    ValidationError,
    VectorInputTooLargeError,
)
from server.core.naming import named
from server.embedding import get_embedder
from server.embedding.bound import bounded_embed
from server.llm.embedding_route import Reads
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
from server.memory.app import key_holders, scan_ceiling
from server.memory.app.search import pg_validation
from server.memory.app.search.filters import read_filters
from server.memory.app.search.query_spelling import embed_query
from server.memory.app.search.shared_definitions import without_withheld_definitions
from server.memory.app.search.vector_legs import _plane_fields, _stamp_row_fields
from server.memory.domain.provenance import copied_of
from server.memory.domain.search_sql import reads_whole_namespace
from server.memory.domain.search_types import hit_row, trace_hits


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
        await scan_ceiling.refuse_search(input.org, input.namespace)
    # The org's scan share is checked before the query embedding.
    tenant_slots.check_vector_scan(input.org)
    embedder = get_embedder()
    with traced("embed.compute.query", model=embedder.model_name):
        # The trace reads the addressed namespace alone.
        reads = Reads.of(input.org, (input.namespace,))
        query_vec, spellings = await embed_query(
            lambda text: bounded_embed(embedder, text, reads=reads),
            input.query,
            input,
            embedder.model_name,
        )

    entity_filter_lower = [t.lower() for t in (input.entity_filter or [])]

    # At the barrier, read sequentially when the barrier says so, and name a parked
    # write, as a search does, of the revisions the caller's label scope admits.
    scope = await pg_validation.caller_scope(input.org, [input.namespace])
    sequential = await pg_validation.admit(
        input.org, [input.namespace], parked="heads", scope=scope
    )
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

    fresh, stale = await _served(input, hits)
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
        stale_dropped=stale,
    )


async def _served(input: MemorySearchTraceInput, hits: list[Any]) -> tuple[list[Any], int]:
    """The hits the Postgres authority still serves, checked as memory.search checks its
    own (`pg_validation`); all of them under the ClickHouse authority. The probes carry
    only what the check reads: source, namespace, key, type, version, identity and the
    row's content hash."""
    if not pg.enabled():
        return hits, 0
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
    verdicts = await pg_validation.stale_flags(input.org, input.namespace, probes)
    fresh = [h for h, v in zip(hits, verdicts, strict=True) if not v]
    return fresh, sum(v == pg_validation.Verdict.STALE for v in verdicts)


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
    """`rows` with only the keys the request is served now, each judged by the row its hit
    came from where the row names it (`key_holders.trace_hits_read`), each with its score,
    and their counts less the keys left out: one judgment of every hit the page lists,
    which for a page that lists none waits for Postgres alone, so a refusal while
    ClickHouse lags does not tell a page of hidden keys from an empty one. A read that
    fails raises: no row is served from one."""
    listed = [trace_hits(r.get("returned_keys") or (), r.get("returned_rows") or ()) for r in rows]
    asked = {h for hits in listed for h in hits}
    read = await key_holders.trace_hits_read(org, namespace, asked)
    out = []
    for r, hits in zip(rows, listed, strict=True):
        scores = list(r.get("returned_scores") or ())
        kept = [i for i, h in enumerate(hits) if h in read]
        if len(kept) == len(hits):
            out.append(r)
            continue
        out.append(
            {
                **r,
                "returned_keys": [hits[i].memory_key for i in kept],
                "returned_scores": [scores[i] for i in kept if i < len(scores)],
                "result_count": max(int(r.get("result_count") or 0) - (len(hits) - len(kept)), 0),
            }
        )
    return out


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
    row's too, whoever asked, and the row each came from: each row lists only the keys
    whose hits the reader's label scope serves now, a hit by the row it came from where
    the row names it, else only to a reader whose labels hide no row of the namespace
    (`key_holders.trace_hits_read`), so neither an admin reading another principal's
    searches nor a reader whose label lapsed is served a key, or a score, its labels hide,
    nor told of a hidden row by a key left out, and a key no row holds now is not listed.
    The page is ordered and cut before the keys are judged, by the columns other than the
    keys, their scores, their rows and their count, then by a hash of the keys, scores and
    rows, which orders only rows equal in every other column. The label scope is read on
    the request; the page read and the keys' judgment run as private work (`private_work`,
    with `ch.op_named` and the log records kept), since the bytes the read takes include
    those of keys hidden from the reader."""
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
    # Rows of one second are ordered by every column but the keys, their scores, their rows
    # and their count, which may tell of rows the reader's labels hide, then by a hash of
    # the keys, scores and rows: the table holds no row id, and only rows equal in every
    # other column fall to the hash, whose order names no key. A `cut.next` that replays
    # the call serves the rows in the order the first page did.
    await label_scope.scope(input.org, [input.namespace])
    with private_work(logs_after=True), op_named():
        rows = await get_client().query_all(
            f"""
            SELECT ts, agent, query, returned_keys, returned_scores, returned_rows, top_k,
                   result_count, abstain, retrieval_risk, embedding_model,
                   latency_ms, run_id, operation, source_class
            FROM loom.search_trace_log
            WHERE {" AND ".join(where)}
            ORDER BY ts DESC, agent, actor, query, top_k, abstain, retrieval_risk,
                     embedding_model, latency_ms, loop_lag_ms, mapKeys(stage_ms),
                     mapValues(stage_ms), shape_sha256, run_id, operation, source_class,
                     cityHash64(returned_keys, returned_scores, returned_rows)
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
