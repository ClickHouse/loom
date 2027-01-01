"""memory.set_from_messages + memory.bulk_set + entity-write helpers.

Public surface re-exported from server.memory.app.handlers. Shared helpers
are imported lazily inside function bodies to dodge a circular import.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any

from fastapi import HTTPException

from server.core import instances, label_scope, pg_lease
from server.core.background import create_deferred_task
from server.core.ch import get_client
from server.core.datetimes import parse_iso_dt
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    OverloadedError,
    ValidationError,
)
from server.core.naming import SENTINEL
from server.embedding import get_embedder
from server.memory.api.models_bulk import (
    MemoryBulkSetInput,
    MemoryBulkSetOutput,
    MemoryExtractionRetryMineInput,
    MemoryExtractionRetryMineOutput,
    MemoryExtractionStatusInput,
    MemoryExtractionStatusMineInput,
    MemoryExtractionStatusMineOutput,
    MemoryExtractionStatusOutput,
    MemorySetFromMessagesInput,
    MemorySetFromMessagesOutput,
    _BulkSetEntry,
    _BulkSetResult,
    _ExtractionQueueRow,
    _RefusedFact,
    is_refused,
    refused_facts,
)
from server.memory.api.models_labels import Withheld
from server.memory.app import labels, private_echo, private_notes, user_corrections, write_notes
from server.memory.app.agent_rules import request_rule_agent
from server.memory.app.bulk_labels import MEMORY_SET_FROM_MESSAGES, write_extracted
from server.memory.app.bulk_set import (
    detect_updates_override,
    handle_memory_bulk_set,
    last_value_updates_linked,
)

# The projection writers are module globals here on purpose: the handlers in
# this module call them through these names, so tests monkeypatch them on
# THIS module.
from server.memory.app.chunk_projection import write_memory_chunks
from server.memory.app.projection_errors import (
    record_input_projection_failure,
)
from server.memory.app.projection_failures import CHUNKS_APART
from server.memory.domain import review_policy
from server.memory.store import review_gate
from server.observability import degradations as _degradations
from server.observability.otel import traced

log = logging.getLogger(__name__)

_OP = MEMORY_SET_FROM_MESSAGES

# The refusal of a call sent to the queue that per-item reads attribute while a window its
# caller queued for the session still waits there (`_after_queued_windows`).
WINDOWS_QUEUED_TEXT = (
    "This capture draws on restricted items read for it, so it is extracted in the request, "
    "and an earlier window you queued for its session still waits in the extraction queue: "
    "send it again once that window is extracted, so its facts land after that window's."
)


def _message_dict(m: Any) -> dict[str, Any]:
    """The wire message as the extractor and evidence writer see it. A per-message
    `timestamp` rides along as an ISO string with minute precision, and a `msg_id` for the
    evidence row only; absent ones leave the dict at {role, content}."""
    d: dict[str, Any] = {"role": m.role, "content": m.content}
    ts = getattr(m, "timestamp", None)
    if ts is not None:
        d["timestamp"] = ts.replace(tzinfo=None).isoformat(timespec="minutes")
    name = str(getattr(m, "name", "") or "").strip()
    if name:
        d["name"] = name
    if getattr(m, "msg_id", ""):
        d["msg_id"] = m.msg_id
    return d


def _deferred_by_allowlist(input: MemorySetFromMessagesInput) -> bool:
    """An operator names the agents whose extraction runs off the request. Never when the
    caller set `record_schema` (it reads `written` back) and never when the caller said
    defer=false explicitly."""
    from server.settings import settings

    raw = str(settings.extraction_defer_agents).strip()
    if not raw:
        return False
    if input.record_schema:
        return False
    if "defer" in getattr(input, "model_fields_set", set()):
        return False  # the caller decided; the list is for callers who did not
    names = {n.strip() for n in raw.split(",") if n.strip()}
    if "*" in names:
        from server.auth.context import current_auth

        auth = current_auth()
        if auth is None or not getattr(auth, "is_service_account", False):
            return False
        return True
    return str(input.agent or "") in names


async def _enqueue_deferred(
    input: MemorySetFromMessagesInput, rule_agent: str
) -> MemorySetFromMessagesOutput:
    """defer=true: persist the request, return the queue handle.

    Nothing is validated here beyond the input model — the replay runs the
    full inline path, so a batch the extractor rejects is reported on the
    queue row (`failed` + `last_error`) rather than here. Fail-closed: a
    queue insert that fails is a 503, never a silent 200. A request the queue
    refuses (its content refused, or a name the store cannot hold) is answered
    as that refusal: sent again, it is refused again.
    """
    from server.identity.app.request_scope import request_scope
    from server.memory.app import extraction_queue

    # Resolved before the insert: a scope that does not resolve is refused as the
    # inline call would refuse it, not reported as a queue outage.
    scope = request_scope()
    try:
        with traced("extract.defer_enqueue", messages=len(input.messages)):
            queue_id = await extraction_queue.enqueue(input, scope=scope, rule_agent=rule_agent)
    except ValidationError:
        raise
    except Exception as e:
        log.warning("memory_extraction_queue enqueue failed: %s", e)
        raise HTTPException(
            status_code=503,
            detail={
                "code": "EXTRACTION_QUEUE_UNAVAILABLE",
                "message": (
                    "deferred extraction could not be confirmed as queued; it may still run, "
                    "so resending can extract the messages twice"
                ),
            },
        ) from e
    return MemorySetFromMessagesOutput(deferred=True, queue_id=queue_id, deferred_by="flag")


async def handle_memory_extraction_status(
    input: MemoryExtractionStatusInput,
) -> MemoryExtractionStatusOutput:
    """memory.extraction_status — lifecycle of deferred batches in scope."""
    from server.identity.app.request_scope import request_scope
    from server.memory.app import extraction_queue

    rows = await extraction_queue.list_status(
        org=input.org,
        namespace=input.namespace,
        scope=request_scope(),
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
        queue_id=input.queue_id or None,
        status=input.status or None,
        limit=input.limit,
    )
    pending, failed = _counts(rows)
    return MemoryExtractionStatusOutput(
        batches=[_ExtractionQueueRow.model_validate(r) for r in rows],
        pending=pending,
        failed=failed,
    )


def _counts(rows: list[dict[str, Any]]) -> tuple[int, int]:
    """How many of `rows` still wait (pending, running or held) and how many failed."""
    from server.memory.app import extraction_queue as q

    waiting = (*q.WAITING, q.STATUS_HELD)
    return (
        sum(1 for r in rows if r.get("status") in waiting),
        sum(1 for r in rows if r.get("status") == q.STATUS_FAILED),
    )


def _own_enqueuer() -> str | None:
    """The caller's enqueuer, or None when a token names no principal."""
    from server.auth.context import current_auth
    from server.memory.app.provenance import writer_actor

    actor = writer_actor()
    if not actor and current_auth() is not None:
        return None
    return actor


async def handle_memory_extraction_status_mine(
    input: MemoryExtractionStatusMineInput,
) -> MemoryExtractionStatusMineOutput:
    """Report the caller's batches; foreign and missing ids both read as unknown."""
    from server.identity.app.request_scope import request_scope
    from server.memory.app import extraction_queue

    asked = list(dict.fromkeys(input.queue_ids))
    enqueuer = _own_enqueuer()
    if enqueuer is None:
        return MemoryExtractionStatusMineOutput(unknown=asked)
    rows = await extraction_queue.list_own_status(
        org=input.org,
        namespace=input.namespace,
        queue_ids=asked,
        enqueued_by=enqueuer,
        scope=request_scope(),
    )
    found = {str(r.get("queue_id") or "") for r in rows}
    pending, failed = _counts(rows)
    return MemoryExtractionStatusMineOutput(
        batches=[_ExtractionQueueRow.model_validate(r) for r in rows],
        unknown=[qid for qid in asked if qid not in found],
        pending=pending,
        failed=failed,
    )


async def handle_memory_extraction_retry_mine(
    input: MemoryExtractionRetryMineInput,
) -> MemoryExtractionRetryMineOutput:
    """Requeue the caller's failed batches for one more extraction attempt."""
    from server.identity.app.request_scope import request_scope
    from server.memory.app import extraction_queue
    from server.settings import settings

    asked = list(dict.fromkeys(input.queue_ids))
    enqueuer = _own_enqueuer()
    if enqueuer is None:
        return MemoryExtractionRetryMineOutput(unknown=asked)
    outcome = await extraction_queue.requeue_own_failed(
        org=input.org,
        namespace=input.namespace,
        queue_ids=asked,
        enqueued_by=enqueuer,
        scope=request_scope(),
        max_attempts=settings.extraction_queue_max_attempts,
    )
    known = {*outcome.requeued, *outcome.not_failed, *outcome.model_calls_off, *outcome.expired}
    return MemoryExtractionRetryMineOutput(
        requeued=outcome.requeued,
        not_failed=outcome.not_failed,
        model_calls_off=outcome.model_calls_off,
        expired=outcome.expired,
        unknown=[qid for qid in asked if qid not in known],
    )


async def _source_evidence_ids(
    input: MemorySetFromMessagesInput, msgs: list[dict[str, Any]], observation_date: str | None
) -> list[str]:
    """The transcript's evidence rows, fail-open: a failed write is recorded as a projection
    failure and links nothing."""
    try:
        with traced("extract.evidence_write", messages=len(msgs)):
            return await _write_source_evidence(input, msgs, observation_date=observation_date)
    except Exception as e:  # noqa: BLE001 — a projection; the write stands
        log.warning("memory_evidence write failed (non-fatal): %s", e)
        await record_input_projection_failure(
            input,
            projection="memory_evidence",
            error=e,
            payload={"message_count": len(msgs)},
        )
        return []


async def _set_record_from_messages(
    input: MemorySetFromMessagesInput,
    msgs: list[dict[str, Any]],
    observation_date: str | None,
    evidence: _EvidenceWrite,
    record_schema: dict[str, str | list[str]],
    *,
    operator_policy: str,
    attributed: bool,
) -> MemorySetFromMessagesOutput:
    """Schema mode: ONE typed record matching the caller's schema, written
    through memory.bulk_set with its evidence links and inline record
    projection. A record that per-item reads attribute (`attributed`) is settled by them
    (`bulk_labels.write_extracted`); one stored apart for them gets no typed record, which
    `memory_records` would serve to every reader of the namespace."""
    from server.memory.app.extract import ExtractionError, extract_typed_record_iterative

    belief_source_links = 0
    try:
        with traced("extract.typed_record", messages=len(msgs)):
            record, llm = await extract_typed_record_iterative(
                msgs,
                record_schema,
                max_tokens=input.max_tokens,
                observation_date=observation_date,
                operator_policy=operator_policy,
            )
    except ExtractionError as e:
        raise HTTPException(
            status_code=502,
            detail={"code": "EXTRACTION_FAILED", "message": str(e)},
        ) from e
    stubbed_fields = list(getattr(record, "stubbed_fields", None) or [])
    if stubbed_fields:
        from server.memory.app.drops import record_drop

        for field_name in stubbed_fields:
            record_drop(
                input.org,
                input.namespace,
                "records.field",
                "stubbed",
                item=f"{input.memory_key}.{field_name}",
            )

    bulk_input = MemoryBulkSetInput(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
        run_id=input.run_id,
        per_item_outcome=input.per_item_outcome,
        entries=[
            _BulkSetEntry(
                memory_key=input.memory_key or "",  # checked above, before the evidence write
                value=record.record,
                memory_type="semantic",
                source_trace="extract:messages+schema",
                source_class=input.source_class,
                tags=list(input.extra_tags or []),
                entities=list(record.entities or []),
                relations=list(record.relations or []),
                # Valid-time defaults to the conversation date so
                # point-extracted records stay chronologically groupable.
                valid_at=input.valid_at or parse_iso_dt(observation_date),
            )
        ],
    )
    bulk_input._states_scope = bulk_input._extracted = True
    from server.memory.app.pipeline import drop_deleted_values

    identity = input.model_dump(include={"org", "namespace", "agent", "user_id", "session_id"})
    kept, forgotten = await drop_deleted_values(get_client(), identity, bulk_input.entries)
    # The fields together: a field alone is a name the record and the note may share.
    text = " ".join(f"{name} {value}" for name, value in record.record.items())
    [private] = await private_echo.repeated(input.org, input.namespace, [text])
    bulk_out: MemoryBulkSetOutput | None = None
    apart: frozenset[str] = frozenset()
    unpublished: pg_lease.PublicationPending | None = None
    if kept and not private:
        bulk_out, apart, unpublished = await write_extracted(bulk_input, attributed=attributed)
    results = bulk_out.written if bulk_out is not None else []
    # A refused record (a value its writer deleted, a blacklisted value, a pinned or
    # locked key, a label refused) gets no evidence, typed record or count: the message did
    # not produce the stored row. A restatement of the stored value keeps its evidence.
    written = [r for r in results if not is_refused(r)]
    apart_links = _apart_links(written, apart, input.user_id)
    evidence_ids = await evidence.ids(fact_stored_apart=bool(apart_links))
    own_keys = [r.memory_key for r in written if r.memory_key not in apart]
    read, by_id = _links_to_make(written, own_keys, published=unpublished is None)
    try:
        belief_source_links = await _link_written_memories_to_evidence(
            input,
            read,
            evidence_ids,
            known_links=by_id,
            apart_links=apart_links,
            unpublished=unpublished,
        )
    except Exception as e:  # noqa: BLE001 — a projection; the write stands
        log.warning("memory_belief_sources link failed (non-fatal): %s", e)
        await record_input_projection_failure(
            input,
            projection="memory_belief_sources",
            error=e,
            # The retry links these keys' rows under the call's identity.
            memory_keys=own_keys,
            payload=_link_retry(input, evidence_ids, by_id),
        )
    # The typed record follows the row: none for an unchanged entry (version 0), and none
    # for a row stored apart, which `memory_records`, keyed by namespace alone, would serve
    # to every reader.
    if any(r.version > 0 and r.memory_key in apart for r in written):
        _degradations.partial("records", "projection_skipped", "record stored apart for its label")
    elif any(r.version > 0 for r in written):
        try:
            projected = await _write_inline_record_projection(
                input,
                record.record,
                record_schema,
                evidence_ids=evidence_ids,
            )
            if not projected:
                # A scope skip, not a provider failure: kept off /v1/health.
                _degradations.partial(
                    "records", "projection_skipped", "read scope below the namespace"
                )
        except pg_lease.PublicationPending:
            # Under Postgres the record is committed and the publish loop sends it: written.
            pass
        except Exception as e:  # noqa: BLE001 — a projection; the write stands
            log.warning("memory_records inline projection failed (non-fatal): %s", e)
            await record_input_projection_failure(
                input,
                projection="memory_records",
                error=e,
                memory_keys=[r.memory_key for r in written],
                payload={
                    "record_schema_fields": sorted(str(k) for k in (record_schema or {}).keys())
                },
            )
    _account_build(llm.tokens_in, llm.tokens_out, len(written), len(msgs))
    out = MemorySetFromMessagesOutput(
        written=[r.model_copy() for r in written],
        refused=[*forgotten, *refused_facts(results)],
        applied=bulk_out.applied if bulk_out is not None else None,
        proposed=list(getattr(bulk_out, "proposed", None) or []),
        skipped_protected=list(getattr(bulk_out, "skipped_protected", None) or []),
        tokens_in=llm.tokens_in,
        tokens_out=llm.tokens_out,
        llm_provider=llm.provider,
        llm_model=llm.model,
        evidence_ids=evidence_ids,
        belief_source_links=belief_source_links,
        stubbed_fields=stubbed_fields,
        dropped_private=int(private),
        value_updates_linked=last_value_updates_linked.get(),
        degraded=_degradations.current(),
        under_operator_policy=bool(operator_policy),
    )
    return pg_lease.answered(out, unpublished)


async def _record_unextracted(
    evidence: _EvidenceWrite,
    *,
    operator_policy: str,
) -> MemorySetFromMessagesOutput:
    """Schema mode under LOOM_LLM_PROVIDER=none: only a model writes the record, so the
    turns are kept as evidence (none stored apart, which no fact links) and nothing else is
    written. Record mode never runs the pipeline, whose forget step would retire memories a
    record request does not name."""
    from server.memory.app.pipeline import note_extraction_skipped

    note_extraction_skipped()
    return MemorySetFromMessagesOutput(
        evidence_ids=await evidence.ids(fact_stored_apart=False),
        degraded=_degradations.current(),
        under_operator_policy=bool(operator_policy),
    )


def _pipeline_steps(input: MemorySetFromMessagesInput) -> list[Any]:
    """The caller's `pipeline_steps`, else the default pipeline (its extract
    step judged when the request asks)."""
    from server.memory.app.pipeline import DEFAULT_PIPELINE
    from server.memory.app.pipeline_state import PipelineStep

    if input.pipeline_steps:
        steps = [
            PipelineStep(step_id=str(s.get("step_id", "")), config=dict(s))
            for s in input.pipeline_steps
            if isinstance(s, dict) and s.get("step_id")
        ]
    else:
        if input.judge_extraction:
            steps = [
                PipelineStep(
                    step_id=step.step_id,
                    config={
                        **dict(step.config or {}),
                        **({"judge": True} if step.step_id == "loom.llm_extract" else {}),
                    },
                )
                for step in DEFAULT_PIPELINE
            ]
        else:
            steps = DEFAULT_PIPELINE

    return steps


async def _project_extraction(
    input: MemorySetFromMessagesInput,
    msgs: list[dict[str, Any]],
    state: Any,
    evidence_ids: list[str],
    turns: _Turns,
    *,
    written: list[_BulkSetResult],
    apart_links: list[ApartLink],
) -> int:
    """The projections of a pipeline write — evidence links, verbatim chunks,
    the session summary, user corrections — run together; returns the belief-source
    links made. A memory the capture adopted is linked to the turns that decided it. The
    chunks are stored where `turns` says. `written` is the write's result rows and
    `apart_links` the links of those stored apart (`_apart_links`), which decided whether
    the evidence was written."""
    # An adopted memory keeps its key: its fact's refs are filed under it.
    adopted_facts = [dict(f, key=k) for k, _, f in state.adopted_links]
    linked_facts = [*state.extracted_facts, *adopted_facts]
    evidence_ids_by_memory_key = _evidence_ids_by_memory_key(msgs, linked_facts, evidence_ids)
    # Cited indices first, then the lexical fallback, then the whole window. The extractor
    # omits `source_message_indices` for most facts (0 of 27 on one session), and a
    # whole-window link under a (0,0) span makes a fact's evidence ~100x its own length. The
    # scope split is counted in the drop ledger so the fallback rate stays visible.
    evidence_refs_by_memory_key, evidence_scope_by_memory_key = _scoped_evidence_refs(
        msgs, linked_facts, evidence_ids
    )
    written_keys = {r.memory_key for r in written}
    apart = state.apart
    scope_counts: dict[str, int] = {}
    for key, scope in evidence_scope_by_memory_key.items():
        if key in written_keys and scope != SCOPE_CITED:
            scope_counts[scope] = scope_counts.get(scope, 0) + 1
    if scope_counts:
        from server.memory.app.drops import record_drop

        for scope, n in scope_counts.items():
            record_drop(input.org, input.namespace, "evidence.link", f"{scope}_fallback", n=n)
    # A row stored apart for its label is under the target's derived shadow and maybe its
    # person's user: its evidence is linked there by the id its result names, and a failed
    # link is recorded there under those ids (`_link_apart`).
    own_keys = [r.memory_key for r in written if r.memory_key not in apart]
    # A raw-turn chunk names only a memory served to its readers as its parent: a chunk hit
    # folds onto its parent's key, which must not reach a reader for a memory still waiting
    # for review, nor, from a chunk of the namespace, for one stored apart. Turns stored
    # apart take the label of the rows stored apart, so their chunks name those rows, whose
    # erasure purges them, and are chunked only beside their evidence rows, which those
    # rows link (`_EvidenceWrite`). The chunk itself is written: raw turns are searchable
    # whatever was kept. Under `proposed` every row written waits, and a result that wrote
    # no row (an exact repeat folded into a waiting capture) may name a waiting one, so none
    # is a parent.
    parents = [r.memory_key for r in written if r.memory_key in apart] if turns.apart else own_keys
    waiting = set(state.proposed)
    served_memory_keys = [] if state.propose else [k for k in parents if k not in waiting]

    read, by_id = _links_to_make(written, own_keys, published=state.unpublished is None)

    async def _project_evidence_links() -> int:
        try:
            with traced("extract.evidence_link", written=len(written)):
                return int(
                    await _link_written_memories_to_evidence(
                        input,
                        read,
                        evidence_ids,
                        evidence_ids_by_memory_key=evidence_ids_by_memory_key,
                        evidence_refs_by_memory_key=evidence_refs_by_memory_key,
                        evidence_scope_by_memory_key=evidence_scope_by_memory_key,
                        known_links=[*by_id, *((k, mid) for k, mid, _ in state.adopted_links)],
                        apart_links=apart_links,
                        unpublished=state.unpublished,
                    )
                    or 0
                )
        except Exception as e:  # noqa: BLE001 — a projection; the write stands
            log.warning("memory_belief_sources link failed (non-fatal): %s", e)
            payload = _link_retry(input, evidence_ids, by_id)
            if state.adopted_links:
                # An adopted row keeps its own session, which the retry's read of `own_keys`
                # does not reach: it is linked again by the key and id named here.
                payload["adopted"] = [[k, mid] for k, mid, _ in state.adopted_links]
            await record_input_projection_failure(
                input,
                projection="memory_belief_sources",
                error=e,
                memory_keys=own_keys,  # linked again under the call's identity alone
                payload=payload,
            )
            return 0

    # Verbatim chunk layer — raw text alongside extracted facts. Awaited
    # before the response: chunks are read on the default bm25_hybrid path,
    # so backgrounding risks a query landing before they embed (read-your-
    # write gap). Fail-open.
    async def _project_chunks() -> None:
        if turns.apart and not evidence_ids:
            return
        try:
            with traced("extract.chunks_write", messages=len(msgs)):
                await write_memory_chunks(
                    turns.input,
                    msgs,
                    parent_memory_keys=served_memory_keys,
                    evidence_ids=evidence_ids,
                    label=turns.label,
                )
        except labels.LabelErased:
            # Stored by no retry: no reader holds the label.
            _degradations.partial(
                "memory_chunks",
                "projection_skipped",
                "an erasure replaced a namespace the label names",
            )
        except Exception as e:  # noqa: BLE001 — a projection; the write stands
            log.warning("memory_chunks write failed (non-fatal): %s", e)
            # The retry stores the chunks under this session (`_failure_session`).
            payload: dict[str, Any] = {
                "message_count": len(msgs),
                "session_id": turns.input.session_id,
            }
            if turns.apart:
                # The shadow holds other captures' turns of the session under other labels:
                # the retry chunks this call's turns alone, by their ids.
                payload |= {**(turns.label or {}), "evidence_ids": evidence_ids}
            await record_input_projection_failure(
                turns.input,
                projection=CHUNKS_APART if turns.apart else "memory_chunks",
                error=e,
                memory_keys=parents,
                payload=payload,
            )

    # The committed facts, rather than the raw transcript, determine the digest.
    async def _project_session_summary() -> None:
        try:
            with traced("extract.session_summary", messages=len(msgs)):
                await _write_session_summary(input, state)
        except Exception as e:  # noqa: BLE001 — a projection; the write stands
            log.warning("session_summaries write failed (non-fatal): %s", e)
            await record_input_projection_failure(
                input,
                projection="session_summaries",
                error=e,
                memory_keys=own_keys,
                payload={"message_count": len(msgs)},
            )

    # The projections read the pipeline result and write different tables; none reads
    # another's output, so they run together (each handles its own failure, so one cannot
    # cancel the rest; run back to back they took ~2.1 s of an ~8.4 s p50 ingest).
    links, _, _, _ = await asyncio.gather(
        _project_evidence_links(),
        _project_chunks(),
        _project_session_summary(),
        user_corrections.record(state, msgs, evidence_ids),
    )
    return int(links)


async def handle_memory_set_from_messages(
    input: MemorySetFromMessagesInput,
    *,
    rule_agent: str | None = None,
    replayed: bool = False,
) -> MemorySetFromMessagesOutput:
    """The op: settle the request's learnings switch, capture review and rule agent,
    then extract.

    Only the deployment setting turns assistant-turn learnings on; a request can
    only turn them off, so its `agent_learnings=true` while the setting is off, or
    while it declares a `source_class`, is dropped and named in `ignored_args`. The
    setting is read once here, so the extraction and `ignored_args` agree even when it
    changes mid-call; a deferred replay reads it again. Capture review is settled on
    the request path alone (`_without_capture_review`); a deferred replay (`replayed`)
    has no token and carries what was settled when it was queued. `rule_agent` is the
    agent a filed rule is for: None resolves it from the request's token, a deferred
    replay passes the one stored when it was queued ('' files nothing). A declared
    `source_class` is refused on the request path while
    memory_extract_declared_source_class is off: a build without the field would
    extract the request, or replay its queued payload, as `extracted`. A replay runs
    with the class it was queued with. A request that declares one extracts no turn
    its caller removed from its session's thread (`_without_removed_turns`). One that
    declares `imported` is refused on the request path while its namespace does not
    record conversations: the importer that sends it stops before it writes the
    window's turns, which would be refused too, so a later run sends the window again."""
    from server.settings import settings as _settings

    if (
        input.source_class is not None
        and not replayed
        and not _settings.memory_extract_declared_source_class
    ):
        raise ValidationError(
            "source_class is refused while memory_extract_declared_source_class is off; an "
            "operator turns it on once every replica and extraction worker runs a build that "
            "takes it",
            field="source_class",
            reason="declared_source_class_off",
        )
    if input.source_class == "imported" and not replayed:
        from server.knowledge.app.conversations import namespace_recording_enabled

        # A replay still runs: its window's turns may be stored.
        if not await namespace_recording_enabled(input.org, input.namespace):
            raise ValidationError(
                "source_class imported is refused while the namespace does not record "
                "conversations, since the imported turns would be refused too; "
                "conversation.set_logging turns recording on (a namespace admin, or a writer "
                "in their own namespace)",
                field="source_class",
                reason="logging_disabled",
            )
    ignored: list[str] = []
    # A declared class turns learnings off: an approved rule is stored `extracted`, a
    # promotion over the class the request declared.
    allowed = _settings.memory_extract_agent_learnings and input.source_class is None
    learnings_on = allowed and input.agent_learnings is not False
    if input.agent_learnings and not allowed:
        # Dropped, so a deferred replay does not carry the ask either.
        input = input.model_copy(update={"agent_learnings": None})
        ignored.append("agent_learnings")
    if not replayed:
        input, dropped = await _without_capture_review(input)
        ignored.extend(dropped)
    if rule_agent is None:
        rule_agent = request_rule_agent(input.agent)
    kept = await _without_removed_turns(input) if input.source_class is not None else input
    kept = kept and await _without_private_echoes(kept)
    if kept is None:
        return MemorySetFromMessagesOutput(ignored_args=ignored)
    with labels.one_call():  # one read of the run evidence for the queue and every fact
        out = await _set_from_messages(kept, rule_agent, learnings_on, replayed)
    out.ignored_args = [*out.ignored_args, *ignored]
    if out.dropped_private:
        # Told to a caller who reads the notes, as every count of them is.
        reach = partial(private_notes.reach, input.org, input.namespace)
        if await private_notes.beside(_OP, reach, None) is None:
            out.dropped_private = 0
    return out


async def replay_extraction(
    input: MemorySetFromMessagesInput, **options: Any
) -> MemorySetFromMessagesOutput:
    """`handle_memory_set_from_messages` for a replay, which no client waits for: rows
    committed but not yet published are written, with all that follows them, so its answer
    stands. Run again, the replay would ask the model again and store what it worded anew
    beside the first. A refusal that does not know what was stored is raised."""
    try:
        return await handle_memory_set_from_messages(input, **options)
    except pg_lease.PublicationPending as e:
        if isinstance(e.answer, MemorySetFromMessagesOutput):
            return e.answer
        raise


async def _without_removed_turns(
    input: MemorySetFromMessagesInput,
) -> MemorySetFromMessagesInput | None:
    """`input` without the messages, and the earlier turns riding as context, whose
    `msg_id` names a turn the caller wrote and removed from the session's thread under
    the request's agent (its tombstone stays); None when no message is left, so nothing
    is queued or extracted. An importer queues a window before it writes the window's
    turns, and a turn its undo removed reads to it as one not stored yet: a later import
    of the session sends that turn again, and the person's removal holds. Another
    writer's removed turn is not read: the answer would tell whether that writer's turn
    held a given text. Read on the request path and again on a replay, for a turn
    removed in between."""
    if input.session_id in ("", SENTINEL):
        return input
    ids = [m.msg_id for m in (*input.messages, *input.last_messages) if m.msg_id]
    if not ids:
        return input
    from server.knowledge.app.conversations import removed_turns

    gone = await removed_turns(input.org, input.namespace, input.agent, input.session_id, ids)
    if not gone:
        return input
    kept = [m for m in input.messages if m.msg_id not in gone]
    if not kept:
        return None
    context = [m for m in input.last_messages if m.msg_id not in gone]
    return input.model_copy(update={"messages": kept, "last_messages": context})


async def _without_private_echoes(
    input: MemorySetFromMessagesInput,
) -> MemorySetFromMessagesInput | None:
    """`input` without what its turns, and the texts of the session's Loom calls, repeat of
    the private notes of the session's person, and without the keys the team does not
    hold; None when no message is left. Before anything is stored or queued, and again on a
    replay, for a note saved in between."""
    org, team = input.org, input.namespace
    # The keys too: the notes of a caller they are not shown to are not split from the team's.
    texts = (input.messages, input.last_messages, input.session_values, input.served_keys)
    cut = await private_echo.unechoed(org, team, texts)
    if cut is texts:
        return input
    messages, context, values, served = cut
    messages = [m for m in messages if m.content]
    if not messages:
        return None
    keys = await private_notes.split_keys(_OP, org, team, served)
    return input.model_copy(
        update={
            "messages": messages,
            "last_messages": [m for m in context if m.content],
            "session_values": values,
            "served_keys": keys.team,
        }
    )


async def _without_capture_review(
    input: MemorySetFromMessagesInput,
) -> tuple[MemorySetFromMessagesInput, list[str]]:
    """The request as capture review applies to it, and the fields it dropped. Capture
    review holds a session's facts for their writer's review, and expires the writer's
    waiting ones, only in a namespace that is the caller's own (`capture_review.own`,
    read for the bound token): elsewhere `proposed` and `expire_offered_before` are
    dropped, so the capture is served as before and a deferred replay does not carry
    them either."""
    from server.memory.app import capture_review

    reviewed = input.proposed or input.expire_offered_before is not None
    if not reviewed or await capture_review.own(input.org, input.namespace):
        return input, []
    dropped = ["proposed"] if input.proposed else []
    if input.expire_offered_before is not None:
        dropped.append("expire_offered_before")
    return input.model_copy(update={"proposed": False, "expire_offered_before": None}), dropped


async def _set_from_messages(
    input: MemorySetFromMessagesInput,
    rule_agent: str,
    learnings_on: bool,
    replayed: bool,
) -> MemorySetFromMessagesOutput:
    """Extract memorable facts from raw messages and bulk-write them (or queue them).

    Extractor errors surface as 502 — silently writing zero memories is
    worse than telling the caller the extractor is broken. Under LOOM_LLM_PROVIDER=none
    there is no extractor: the pipeline runs with an extract step that asks no model
    (`pipeline._step_llm_extract`), a record request keeps its turns and writes nothing
    else (`_record_unextracted`), and a deferred request is queued and replayed the same
    way. `replayed` marks the queue's replay of a window for the pipeline
    (`WorkflowState.queued`).
    """
    detect_updates_override.set(input.detect_updates)
    last_value_updates_linked.set(0)
    from server.memory.app.extract import ExtractionError
    from server.memory.domain.refusals import transcript_content
    from server.memory.store.refusals import check_intake

    await check_intake(
        get_client(),
        input.model_dump(),
        transcript_content(input.model_dump()),
    )
    queued_by = _queued_by(input)
    attribution = await _attribution(input, queued_by)
    if queued_by and not attribution.apart:
        return await _deferred(input, rule_agent, queued_by)
    from server.memory.app import extraction_policy

    # The operator's policy, never the request's. Read before anything is
    # written: a policy this process cannot read refuses the request, no rows left.
    operator_policy = await extraction_policy.effective(input.org, input.namespace)
    msgs = [_message_dict(m) for m in input.messages]
    last_msgs = [_message_dict(m) for m in (input.last_messages or [])]
    from server.memory.domain.observation_date import resolve_observation_date
    from server.settings import settings

    observation_date, observation_date_source = resolve_observation_date(
        input.observation_date,
        default=str(settings.memory_extract_observation_date_default),
    )
    evidence_ids: list[str] = []
    belief_source_links = 0
    # The ingest names its stages on the response.
    from server.memory.app.search.clock import StageClock

    _ing_work: dict[str, Any] = {}
    _ing_clock = StageClock(_ing_work)

    # Refused before the evidence write starts: a rejected request leaves no rows.
    if input.record_schema is not None and not input.memory_key:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "SCHEMA_REQUIRES_KEY",
                "message": "memory_key is required when record_schema is set",
            },
        )
    turns = await _turns(input, attribution)
    evidence = _EvidenceWrite.start(turns, msgs, observation_date)

    # Schema mode: ONE typed record matching the caller's schema, which only a model
    # writes, so under LOOM_LLM_PROVIDER=none the request keeps its evidence alone.
    if input.record_schema is not None:
        if settings.llm_disabled():
            return await _record_unextracted(evidence, operator_policy=operator_policy)
        return await _set_record_from_messages(
            input,
            msgs,
            observation_date,
            evidence,
            input.record_schema,
            operator_policy=operator_policy,
            attributed=attribution.apart,
        )

    # Pipeline DAG: each step mutates a shared WorkflowState. Default is
    # fetch_existing → llm_extract → hash_dedup → bulk_write; callers can
    # override `pipeline_steps` to reorder or skip steps.
    from server.memory.app.pipeline import run_pipeline
    from server.memory.app.pipeline_state import WorkflowState

    steps = _pipeline_steps(input)

    state = WorkflowState(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
        run_id=input.run_id,
        messages=msgs,
        last_messages=last_msgs,
        observation_date=observation_date,
        extraction_instructions=input.extraction_instructions,
        operator_policy=operator_policy,
        max_tokens=input.max_tokens,
        extra_tags=list(input.extra_tags or []),
        source_class=input.source_class,
        queued=replayed,
        valid_at=input.valid_at,
        rule_agent=rule_agent,
        agent_learnings=learnings_on,
        propose=input.proposed,
        expire_before=input.expire_offered_before,
        per_item_outcome=input.per_item_outcome,
        attributed=attribution.apart,
        **_extract_request_pins(input),
    )
    try:
        with traced("extract.pipeline", steps=len(steps)):
            state = await run_pipeline(steps, state)
    except ExtractionError as e:
        raise HTTPException(
            status_code=502,
            detail={"code": "EXTRACTION_FAILED", "message": str(e)},
        ) from e
    _ing_clock.mark("pipeline")

    if state.skipped_dedup:
        log.info(
            "set_from_messages: hash-deduped %d facts (already in namespace)",
            state.skipped_dedup,
        )
    written = [_BulkSetResult.model_validate(w) for w in state.written]
    apart_links = _apart_links(written, state.apart, input.user_id, state.stored_labels)
    evidence_ids = await evidence.ids(fact_stored_apart=bool(apart_links))
    _ing_clock.mark("evidence_write")  # only what the pipeline did not cover
    belief_source_links = await _project_extraction(
        input, msgs, state, evidence_ids, turns, written=written, apart_links=apart_links
    )
    _ing_clock.mark("projections")

    _ing_clock.finish()

    _account_build(state.tokens_in, state.tokens_out, len(state.written), len(msgs))
    out = MemorySetFromMessagesOutput(
        written=written,
        refused=[_RefusedFact.model_validate(r) for r in state.refused],
        applied=state.applied,
        proposed=list(state.proposed),
        tokens_in=state.tokens_in,
        tokens_out=state.tokens_out,
        llm_provider=state.llm_provider,
        llm_model=state.llm_model,
        segments=int(getattr(state, "segments", 1) or 1),
        foresight=int(getattr(state, "foresight", 0) or 0),
        forgotten=int(getattr(state, "forgotten", 0) or 0),
        forgotten_keys=list(getattr(state, "forgotten_keys", []) or []),
        # Once a key: a forget request names one the batch then writes a replacement under.
        skipped_protected=list(dict.fromkeys(state.skipped_protected)),
        forget_requests=int(getattr(state, "forget_requests", 0) or 0),
        about_other=int(getattr(state, "about_other", 0) or 0),
        premise_facts=int(getattr(state, "premise_facts", 0) or 0),
        learning_candidates=state.learning_candidates,
        adopted=state.adopted,
        dropped_private=state.dropped_private,
        segmenter=str(getattr(state, "segmenter", "") or "whole"),
        cached_tokens_in=int(getattr(state, "cached_tokens_in", 0) or 0),
        ontology_notes=write_notes.wire(state.ontology_notes),
        ontology_warnings=write_notes.warning_texts(state.ontology_notes),
        evidence_ids=evidence_ids,
        belief_source_links=belief_source_links,
        pipeline_errors=list(state.errors),
        value_updates_linked=last_value_updates_linked.get(),
        stage_ms={**dict(state.stage_ms), **dict(_ing_work.get("stage_ms", {}))},
        observation_date_source=observation_date_source,
        under_operator_policy=bool(operator_policy),
        **_extract_cache_fields(state),
    )
    return pg_lease.answered(out, state.unpublished)


@dataclass(frozen=True, slots=True)
class _Turns:
    """Where a call stores what it stores from its turns, their evidence rows and raw-turn
    chunks: under `input`'s namespace and user, a chunk with the label columns `label`
    (`label_scope.DEPENDENT_COLUMNS`; None for a chunk of the namespace itself); nowhere
    when `held`."""

    input: MemorySetFromMessagesInput
    label: dict[str, Any] | None = None
    held: bool = False
    # The label's entries and removal entries, checked again right before the turns are
    # written (`_EvidenceWrite.ids`).
    entries: tuple[str, ...] = ()

    @property
    def apart(self) -> bool:
        """Whether the turns are kept from the target's readers: stored in its derived
        shadow, or held, which stores no evidence row of them and so no chunk
        (`_EvidenceWrite.ids`)."""
        return self.label is not None or self.held


@dataclass(frozen=True, slots=True)
class _EvidenceWrite:
    """The call's evidence write, as its `turns` say where (`start`), read where the ids are
    first used, once the facts are written (`ids`). The write of turns stored in the target
    runs beside the pipeline, which never reads the ids (`begun`); turns kept apart wait for
    the facts."""

    turns: _Turns
    write: Callable[[], Awaitable[list[str]]]
    begun: asyncio.Task[list[str]] | None

    @classmethod
    def start(
        cls, turns: _Turns, msgs: list[dict[str, Any]], observation_date: str | None
    ) -> _EvidenceWrite:
        write = partial(_source_evidence_ids, turns.input, msgs, observation_date)
        return cls(turns, write, None if turns.apart else create_deferred_task(write()))

    async def ids(self, *, fact_stored_apart: bool) -> list[str]:
        """The call's evidence ids. Turns stored apart are written only once a fact is stored
        apart beside them, which links them; with none, the call notes
        `memory_evidence: projection_skipped`. Held turns are written nowhere, as `_turns`
        noted. A person erasure of a fact takes the turns it links
        (`derived_erasure.purge_turns`), those another fact of the call links too: that fact
        keeps its links, with no turn text."""
        if self.begun is not None:
            return await self.begun
        if self.turns.held:
            return []
        if not fact_stored_apart:
            _degradations.partial("memory_evidence", "projection_skipped", "no fact stored apart")
            return []
        if skipped := await self._label_left():
            _degradations.partial("memory_evidence", "projection_skipped", skipped)
            return []
        return await self.write()

    async def _label_left(self) -> str:
        """Why the turns stored apart are not written, '' to write them: their label was
        checked before the model call (`_turns`), and a namespace erasure may since have
        given a namespace it names a new incarnation, so no reader would hold them. Their
        label state unread stores none."""
        try:
            erased = await labels.erased_since(self.turns.input.org, self.turns.entries)
        except BackendUnavailableError:
            return "label state unread"
        return "an erasure replaced a namespace the label names" if erased else ""


async def _turns(input: MemorySetFromMessagesInput, attribution: labels.Attribution) -> _Turns:
    """Where the call stores its turns (`_Turns`). A call per-item reads attribute stores
    them in the target's derived shadow (`labels.store_namespace`), as its label stores a
    fact: under its user (`attribution.user_id`), a chunk with its label. A fact whose own
    label settles otherwise can be stored under another user, so a person erasure binds a
    chunk to its turn's evidence row (`apart_turns`). That label set is stored first
    (`labels.record_write`), so no chunk is stored without it, whatever the facts' writes
    store; its 503 is `retryable`, since nothing is stored yet. Until every live replica
    erases such turns (`label_scope.CAPTURE_TURNS_MIGRATION`), the call holds them, stores
    none and notes `memory_evidence: projection_skipped`: an older replica's session or
    person erasure would leave them behind and pass its census. Any other call stores them
    in the target under the request's identity."""
    if not attribution.apart:
        return _Turns(input)
    if not await instances.fleet_at_cached(label_scope.CAPTURE_TURNS_MIGRATION):
        _degradations.partial("memory_evidence", "projection_skipped", "a live replica is older")
        return _Turns(input, held=True)
    from server.memory.app.provenance import writer_actor

    label = attribution.label
    try:
        await labels.record_write(input.org, input.namespace, label, actor=writer_actor())
    except BackendUnavailableError as e:
        e.extra.setdefault("retryable", True)
        raise
    where = {"namespace": labels.store_namespace(input.namespace, label)}
    stored = input.model_copy(update={**where, "user_id": attribution.user_id})
    columns = label_scope.carried(labels.label_columns(label), label_scope.DEPENDENT_COLUMNS)
    return _Turns(stored, columns, entries=(*label.entries, *label.reach_removed))


async def _attribution(input: MemorySetFromMessagesInput, queued_by: str) -> labels.Attribution:
    """What the request's per-item reads make of its facts (`labels.attribution_of`), read
    before the queue and anything stored: the queue's replay runs without the request's
    token, so it could neither attribute a write to those reads nor answer it, and an
    outcome that refuses every fact refuses the call before a model call or an evidence row.
    The facts' labels reuse this read and outcome (`one_call`). A capture they attribute is
    refused there too where a review would hold its facts (`_refuse_held_apart`) and, sent
    to the queue (`queued_by`), while a window its caller queued for the session waits there
    (`_after_queued_windows`). Their 503s (`derivation_pending`, `rollout_incomplete`, an
    unread review rule or queue) are `retryable`, though the op is not idempotent, since
    nothing is stored yet; one held for good by reads a run lost (`run_incomplete`) keeps
    its `retryable: false`."""
    ctx = labels.WriteContext.current(
        input.org,
        input.namespace,
        _OP,
        user_id=input.user_id,
        requested=input.per_item_outcome,
    )
    try:
        attribution = await labels.attribution_of(ctx)
        if attribution.apart:
            await _refuse_held_apart(input, attribution.user_id)
            if queued_by:
                await _after_queued_windows(input)
    except (BackendUnavailableError, OverloadedError) as e:
        e.extra.setdefault("retryable", True)
        raise
    return attribution


async def _refuse_held_apart(input: MemorySetFromMessagesInput, user_id: str) -> None:
    """403 `review_required` for a capture whose facts are stored apart, under `user_id`,
    where a review would hold them: one sent with `proposed`, and one the target's review
    rule holds for its writer. No reviewer of the target may read what such a fact was
    drawn from, so none is held, and every resend would pay for the model and store the
    turns again to store no fact. A fact kept under its person is outside the rule.
    `memory.set` refuses fact by fact under the rule and lets a restatement of the fact its
    key holds through (`write._review_outcome`); this refuses the whole capture before the
    model is asked, so a restatement is refused with the rest, though it would add no
    content."""
    if input.proposed:
        raise AuthInsufficientError(review_policy.CAPTURE_HELD_APART, reason="review_required")
    rule = await review_gate.writer_rule(
        get_client(), input.org, input.namespace, user_id, input.session_id
    )
    if review_policy.rule_on(rule):
        raise AuthInsufficientError(review_policy.CAPTURE_UNDER_RULE, reason="review_required")


async def _deferred(
    input: MemorySetFromMessagesInput, rule_agent: str, queued_by: str
) -> MemorySetFromMessagesOutput:
    """The queue's answer to a call that `defer` or the operator's allowlist sends to the
    queue (`queued_by`, `_queued_by`). A call that per-item reads attribute is never
    queued: it is extracted in the request, after the windows its caller already queued
    for the session (`_attribution`)."""
    out = await _enqueue_deferred(input, rule_agent)
    out.deferred_by = queued_by
    return out


def _queued_by(input: MemorySetFromMessagesInput) -> str:
    """What sends a call to the queue: `flag` for `defer`, `allowlist` for the operator's
    deferral list (`_deferred_by_allowlist`), '' for neither."""
    return "flag" if input.defer else "allowlist" if _deferred_by_allowlist(input) else ""


async def _after_queued_windows(input: MemorySetFromMessagesInput) -> None:
    """503 `OVERLOADED` (`windows_queued`) for a call sent to the queue that per-item reads
    attribute, which is extracted in the request, while a window its caller queued for the
    session still waits in the queue: a later window's facts are compared against the
    earlier ones', so they land after them, as a queued call's would. Only the caller's own
    windows count, so the answer reveals no other principal's. Nothing is stored before
    it, so it is retryable after the queue's cadence."""
    from server.memory.app import extraction_queue
    from server.memory.app.provenance import writer_actor
    from server.settings import settings

    if await extraction_queue.session_waiting(
        input.org,
        input.namespace,
        input.agent,
        input.user_id,
        input.session_id,
        enqueued_by=writer_actor(),
    ):
        raise OverloadedError(
            WINDOWS_QUEUED_TEXT,
            reason="windows_queued",
            retry_after_s=settings.extraction_queue_interval_seconds,
            retryable=True,
        )


def _apart_links(
    written: Iterable[_BulkSetResult],
    apart: frozenset[str],
    user_id: str,
    stored_labels: Mapping[str, tuple[int, tuple[str, ...]]] | None = None,
) -> list[ApartLink]:
    """Each written row stored apart with a memory id, linked by that id (`ApartLink`): its
    user is its kept user, else `user_id`; its version the one the write answered and its
    label columns those of the row stored (`_BulkSetResult._stored_label`, or by id in
    `stored_labels` for results read back from the pipeline's state), by which a failed
    link's repair tells whether a later version still stands for it."""
    labels_by_id = stored_labels or {}
    return [
        ApartLink(
            memory_key=r.memory_key,
            memory_id=r.memory_id,
            user_id=_kept_user(r.withheld) or user_id,
            version=r.version,
            label=r._stored_label or labels_by_id.get(r.memory_id),
        )
        for r in written
        if r.memory_key in apart and r.memory_id
    ]


def _links_to_make(
    written: Iterable[_BulkSetResult], keys: list[str], *, published: bool
) -> tuple[list[str], list[tuple[str, str]]]:
    """Of `keys`, those whose memory id the evidence link reads in ClickHouse, and the
    `(memory_key, memory_id)` of those it links as they are: the rows of a batch not yet
    published, which that read would not find."""
    if published:
        return keys, []
    stored = {r.memory_key: r.memory_id for r in written if r.version > 0 and r.memory_id}
    return [k for k in keys if k not in stored], [(k, stored[k]) for k in keys if k in stored]


def _link_retry(
    input: Any, evidence_ids: list[str], by_id: list[tuple[str, str]]
) -> dict[str, Any]:
    """The payload of a failed evidence link: its evidence, the call's session, named since a
    session id may hold the `:` that separates the source name, and, for rows not yet
    published, their ids, which the retry waits for."""
    waiting = {"memory_ids": [mid for _, mid in by_id]} if by_id else {}
    return {"evidence_ids": evidence_ids, "session_id": input.session_id, **waiting}


def _kept_user(withheld: Withheld | None) -> str:
    """The user a result row's answer keeps it for (`withheld.kept_in`); '' for none."""
    return withheld.kept_in.user_id if withheld is not None and withheld.kept_in else ""


def _observe_task_result(task: asyncio.Task[Any]) -> None:
    """Done-callback that marks a background draft's outcome as observed, so a
    draft whose request unwound early never logs "exception was never
    retrieved" at GC time. The projection stage re-awaits the task itself."""
    if not task.cancelled():
        task.exception()


# Helper clusters live in sibling modules but are re-imported here so that:
#   1. handle_memory_set_from_messages (which lives in THIS module) keeps
#      resolving them as module globals — tests monkeypatch them on THIS
#      module, and that patch point must stay live;
#   2. every name other modules / tests import from
#      server.memory.app.extract.handler (and the re-export through
#      server.memory.app.handlers) keeps resolving.
# The sibling modules never import this module at module scope, so importing
# them at the bottom here does not cycle.
from server.memory.app.extract.evidence import (  # noqa: E402  (re-export)
    SCOPE_CITED,
    ApartLink,
    _best_support_span,
    _evidence_ids_by_memory_key,
    _evidence_refs_by_memory_key,
    _lexical_support_scores,
    _link_written_memories_to_evidence,
    _scoped_evidence_refs,
    _write_source_evidence,
)
from server.memory.app.inline_records import (  # noqa: E402  (re-export)
    _write_inline_record_projection,
)
from server.memory.app.session_summary import _write_session_summary  # noqa: E402 (re-export)

__all__ = [
    "handle_memory_bulk_set",
    "handle_memory_set_from_messages",
    "replay_extraction",
    "_best_support_span",
    "_evidence_ids_by_memory_key",
    "_evidence_refs_by_memory_key",
    "_lexical_support_scores",
    "_scoped_evidence_refs",
    "_link_written_memories_to_evidence",
    "_write_source_evidence",
    "_write_inline_record_projection",
    "_write_session_summary",
    # Patch points: the session-summary helpers read these through this module.
    "get_client",
    "get_embedder",
]


def _extract_request_pins(input: Any) -> dict[str, Any]:
    """The per-call request fields the pipeline state carries: the A/B pins of the coverage
    sweep and the extractor's response cache (None = the namespace's or the deployment's
    setting), what the session's Loom calls carried, its changed files, and whether it
    counts user corrections with the keys it was served."""
    declared = bool(getattr(input, "count_user_corrections", False))
    return {
        "coverage_sweep": getattr(input, "coverage_sweep", None),
        "llm_cache": getattr(input, "llm_cache", None),
        "extract_profile": getattr(input, "extract_profile", None),
        # What the session's Loom calls carried, clipped.
        "session_values": [
            str(v)[:8000] for v in (getattr(input, "session_values", None) or []) if v
        ][:100],
        "changed_files": _changed_files(input),
        # The served keys only for a capture that counts user corrections.
        "count_user_corrections": declared,
        "served_keys": list(getattr(input, "served_keys", [])) if declared else [],
    }


def _changed_files(input: Any) -> list[tuple[str, str, tuple[str, ...]]] | None:
    """The checkout's changed files a session capture reports, each with the time it was
    last written and the definitions it names there; None when the request names none."""
    files = getattr(input, "changed_files", None)
    if files is None:
        return None
    return [(f.path, f.modified_at, tuple(f.definitions)) for f in files]


def _extract_cache_fields(state: Any) -> dict[str, Any]:
    """The rendered prompts' cache keys (no text) and the response cache's hit / miss counts,
    for the wire and the ledger."""
    return {
        "extract_prompt_keys": list(getattr(state, "extract_prompt_keys", []) or []),
        "llm_cache_hits": int(getattr(state, "llm_cache_hits", 0) or 0),
        "llm_cache_misses": int(getattr(state, "llm_cache_misses", 0) or 0),
    }


def _account_build(tokens_in: int, tokens_out: int, written: int, messages: int) -> None:
    """Build-side cost accounting; telemetry never fails a write."""
    try:
        from server.observability.metrics import record_extraction_build

        record_extraction_build(
            tokens_in=int(tokens_in or 0),
            tokens_out=int(tokens_out or 0),
            written=int(written),
            messages=int(messages),
        )
    except Exception:  # noqa: BLE001 — metrics never fail a write
        pass
    # The marginal cost of construction: the request's provider dollars (the cost
    # accumulator's tally; a response-cache hit reports nothing there) per row written,
    # labelled by the request's traffic class (the namespace's registered kind).
    try:
        from server.observability.cost_accumulator import current as _acc_current
        from server.observability.metrics import record_extract_cost_per_row
        from server.observability.traffic_class import current_traffic_class

        acc = _acc_current()
        if acc is not None:
            record_extract_cost_per_row(
                namespace_kind=current_traffic_class() or "unclassified",
                cost_usd=float(getattr(acc, "cost_usd", 0.0) or 0.0),
                rows=int(written),
            )
    except Exception:  # noqa: BLE001 — metrics never fail a write
        pass
