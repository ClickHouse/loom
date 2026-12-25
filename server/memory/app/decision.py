"""Decision handlers: record, precedents, outcome.

Composition over new storage: a decision is a typed record (schema
`decision`, registered on first use per namespace) plus a searchable memory
row under the same key plus authored edges. Precedents = memory.search over
memory_type="decision"; the outcome = a record revision that also credits the
deciding run's memories. `memory.chain` serves a seed's record (`seed_decision`).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime
from typing import Any, NamedTuple

from fastapi import HTTPException

from server.auth import machines
from server.auth.context import current_auth
from server.auth.sessions import is_primary_session
from server.core import pg, pg_lease, scan_slots
from server.core.ch import get_client, own_write_reads, sequential_reads
from server.core.datetimes import as_aware_utc, to_naive_utc, utc_now
from server.core.datetimes import naive_utc_now as _now
from server.core.errors import (
    BackendUnavailableError,
    LoomServerError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.naming import SENTINEL, named
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import row_in_read_scope
from server.knowledge.app.readable import readable_namespaces
from server.knowledge.app.resting_documents import (
    NONE_RESTING,
    RestingDocuments,
    resting_documents,
)
from server.memory.api.models_crud import MemorySetInput
from server.memory.api.models_decision import (
    DecisionOutcomeInput,
    DecisionOutcomeOutput,
    DecisionPrecedentsInput,
    DecisionPrecedentsOutput,
    DecisionRecordInput,
    DecisionRecordOutput,
    DecisionRow,
)
from server.memory.api.models_records import MemoryRecordWriteInput
from server.memory.api.models_search import MemorySearchInput
from server.memory.api.models_trust import DecisionPeopleOut
from server.memory.app import decision_evidence, decision_gates, upstream_settle
from server.memory.app import decisions as svc
from server.memory.app.answer_provenance import record_provenance
from server.memory.app.auto_resolution import Follow, follow_beside_response
from server.memory.app.decision_filters import resolve_filters
from server.memory.app.decision_supersede import (
    SupersedeResult,
    Supersession,
    named_keys,
    supersede_keys,
)
from server.memory.app.kind_edges import (
    edge_input,
    edge_keys,
    link_structural,
    not_linked,
    write_status,
)
from server.memory.app.kind_records import (
    checked_text,
    ensure_kind_schema,
    set_kind_row,
    writer_heads,
)
from server.memory.app.provenance import writer_actor
from server.memory.app.set_commit import count_attribute_tags
from server.memory.app.upstream import RowRef
from server.memory.domain.decision_digest import NO_OUTCOME, claims_digest, outcome_digest
from server.memory.domain.decision_filters import DecisionFilter
from server.memory.domain.decision_people import (
    NAME_CHARS,
    People,
    PersonRef,
    people_tags,
    read_people,
    record_basis,
    to_record,
)
from server.memory.domain.decision_provenance import DecisionProvenance, known_answered_via
from server.memory.domain.decision_schema import (
    DECISION_TAG,
    FAILURE_TAG,
    OUTCOME_KNOWN_TAG,
    PEOPLE_FAMILY,
    PROPOSED_TAG,
    SCHEMA_NAME,
    SUCCESS_TAG,
    Basis,
)
from server.memory.domain.decision_statement import alternatives, memory_value
from server.memory.domain.provenance import DeclaredSourceClass, is_declarable
from server.memory.domain.record_kinds import KINDS, state_writer
from server.memory.domain.sensitivity import (
    ATTRIBUTE_TAG_PREFIX,
    SENSITIVITY_TAG_PREFIX,
)
from server.memory.domain.upstream import watches_upstream
from server.memory.store import (
    Identity,
    MemoryRow,
    WriterRecord,
    active_decision_records,
    active_record,
    decision_filters,
    decision_record_versions,
    get_by_key,
    live_writer_record,
    memory_rows_by_identity_keys,
    next_version,
    records,
    run_decision_records,
    tombstone_kind_records,
)
from server.observability import degradations
from server.observability.budget_shape import note_budget_shape

log = logging.getLogger(__name__)


# -------------------------------------------------------------------- reads


async def _decision_records(
    ch: Any, org: str, namespace: str, keys: list[str]
) -> dict[str, dict[str, Any]]:
    """Active decision records by key: {memory_key: record_json + made_at + stage}.
    `made_at` is when the decision was made (`DecisionRecord.made_at`), an ISO string."""
    if not keys:
        return {}
    rows = await active_decision_records(org, namespace, keys, ch=ch)
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        rec = svc.parse_record_json(r.record_json)
        rec["made_at"] = r.made_at.isoformat()
        rec["stage"] = svc.stage_of(r.proposed, rec)
        rec["record_id"] = r.record_id
        # The writer's, read by `_row`, `_decision_rows` and `decisions_at_keys`.
        rec["_identity"] = r.identity
        out[r.memory_key] = rec
    return out


async def _decision_rows(
    org: str,
    namespace: str,
    recs: Mapping[str, dict[str, Any]],
    sims: Mapping[str, float],
    heads: Mapping[str, MemoryRow] | None = None,
) -> dict[str, DecisionRow]:
    """The decisions read from `recs` with their writers' live rows' ids and trust fields:
    one `trust_fields` call for the page, over `heads` (`writer_heads` of `recs`, read
    here when None). A record with no head serves `memory_id` '', and its origin from its
    edges when the extractor wrote it."""
    from server.memory.app.decision_trust import apply_trust, trust_fields, unread_row_origins
    from server.memory.app.write import served_sha256

    if heads is None:
        heads = await writer_heads(org, namespace, recs)
    headless = {k: (namespace, *rec["_identity"], k) for k, rec in recs.items() if k not in heads}
    trust, unread = await asyncio.gather(
        trust_fields(org, [heads[key] for key in recs if key in heads], with_links=True),
        unread_row_origins(org, list(headless.values())),
    )
    rows: dict[str, DecisionRow] = {}
    for key, rec in recs.items():
        rows[key] = row = _row(key, rec, sims.get(key, 0.0), namespace=namespace)
        head = heads.get(key)
        if head is None:
            apply_trust(row, unread.get(headless[key]))
            continue
        row.memory_id, row.version = str(head.memory_id), head.version
        row.content_sha256 = served_sha256(head)
        apply_trust(row, trust.get(row.memory_id))
    return rows


def _row(key: str, rec: dict[str, Any], similarity: float = 0.0, *, namespace: str) -> DecisionRow:
    """The decision read from `rec`, a record read in `namespace` with its writer's
    identity, its people fields as `read_people` serves them."""
    conf = rec.get("confidence")
    succ = rec.get("success")
    row = DecisionRow(
        memory_key=key,
        namespace=namespace,
        category=str(rec.get("category") or ""),
        scenario=str(rec.get("scenario") or ""),
        reasoning=str(rec.get("reasoning") or ""),
        outcome=str(rec.get("outcome") or ""),
        alternatives=alternatives(rec),
        confidence=float(conf) if isinstance(conf, (int, float)) else None,
        run_id=str(rec.get("run_id") or ""),
        realized_outcome=str(rec.get("realized_outcome") or ""),
        success=bool(succ) if isinstance(succ, bool) else None,
        made_at=str(rec.get("made_at") or ""),
        stage=rec["stage"],
        similarity=float(similarity),
        answered_via=known_answered_via(rec.get("answered_via")),
        addressed_to=str(rec.get("addressed_to") or ""),
        question_id=str(rec.get("question_id") or ""),
        record_id=str(rec.get("record_id") or ""),
    )
    row.set_people(read_people(rec, writer_agent=rec["_identity"][0]))
    return row


async def decisions_for_runs(
    org: str, namespace: str, run_ids: Sequence[str], *, per_run: int = 50
) -> dict[str, list[DecisionRow]]:
    """The decisions recorded under each of `run_ids` in the namespace, the `per_run` made
    last a run, newest made first (`made_at`, as the key read caps them); a run with none
    has no entry. Call this once per namespace with all of its runs, never once per run."""
    if not run_ids:
        return {}
    ch = get_client()
    keys = await run_decision_records(org, namespace, run_ids, per_run=per_run, ch=ch)
    records = await _decision_records(
        ch, org, namespace, list(dict.fromkeys(k for _, k, _ in keys))
    )
    decisions = await _decision_rows(org, namespace, records, {})
    found: dict[str, list[DecisionRow]] = {}
    for run_id, key, ids in keys:
        # The key's record is the run's only while it is one the run wrote: a revision
        # between the two reads would credit the run with another run's record.
        if key in decisions and decisions[key].record_id in ids:
            found.setdefault(run_id, []).append(decisions[key])
    for rows in found.values():
        rows.sort(key=lambda row: row.made_at, reverse=True)
    return found


class AtKey(NamedTuple):
    row: DecisionRow  # the key's current decision, read from its active record
    writer: tuple[str, str, str]  # (agent, user_id, session_id) that wrote that record


async def decisions_at_keys(org: str, namespace: str, keys: Sequence[str]) -> dict[str, AtKey]:
    """The current decision at each of `keys` in the namespace (its active record) with the
    identity that wrote it, from one record read; a key with none has no entry. No writer
    head and no trust field is read (`decisions_for_runs` reads both)."""
    records = await _decision_records(get_client(), org, namespace, sorted(set(keys)))
    return {
        key: AtKey(_row(key, rec, namespace=namespace), rec["_identity"])
        for key, rec in records.items()
    }


async def decision_versions(
    org: str, namespace: str, refs: Sequence[tuple[str, str]]
) -> dict[str, DecisionRow]:
    """The decision record versions `refs` name as `(memory_key, record_id)` pairs, by
    record id as `refs` spell it: active or superseded, never tombstoned. Each is the
    version one answer wrote, which a later answer to the same question text supersedes
    but leaves readable. A plain read first; the ids it missed are read once more with
    sequential consistency, for a version written a moment ago on another replica."""
    wanted = {(k, r) for k, r in refs if k and r}
    if not wanted:
        return {}
    found = await decision_record_versions(org, namespace, sorted(wanted))
    found_ids = {v.record_id for v in found}
    missed = sorted((k, r) for k, r in wanted if r not in found_ids)
    if missed:
        with sequential_reads():
            found += await decision_record_versions(org, namespace, missed, heads=False)
    out: dict[str, DecisionRow] = {}
    for v in found:
        rec = svc.parse_record_json(v.record_json)
        rec["made_at"] = v.made_at.isoformat()
        rec["stage"] = "decided"
        rec["record_id"] = v.record_id
        rec["_identity"] = v.identity
        out[v.record_id] = _row(v.memory_key, rec, namespace=namespace)
    return out


# ------------------------------------------------------------------ tags


# The server-set tags an outcome's rewrite drops from the row before rebuilding: those of
# `_decision_tags`, and the stage tag, since an outcome records that the decision was acted
# on. The caller's tags are kept as the row carries them.
_OUTCOME_DROPPED_TAGS = (DECISION_TAG, OUTCOME_KNOWN_TAG, SUCCESS_TAG, FAILURE_TAG, PROPOSED_TAG)


def _category_tag(category: str) -> str:
    return f"decision:category:{category.strip().lower()}"


def _decision_tags(
    category: str, *, outcome_known: bool = False, success: bool | None = None
) -> list[str]:
    """The `decision` tags of a decision's memory row: the marker and the category, and
    after `decision.outcome` the outcome-known mark and its success or failure."""
    tags = [DECISION_TAG, _category_tag(category)]
    if outcome_known:
        tags.append(OUTCOME_KNOWN_TAG)
        if success is not None:
            tags.append(SUCCESS_TAG if success else FAILURE_TAG)
    return tags


# ------------------------------------------------------------------ handlers


def _pin_refusal(e: HTTPException) -> dict[str, Any] | None:
    """The refusal's detail when memory.set refused because the writer's row is pinned. A
    decision's conflict check never refuses for a pinned peer, so it is always that row."""
    detail: dict[str, Any] = e.detail if isinstance(e.detail, dict) else {}
    return detail if detail.get("code") == "PINNED_CONFLICT" else None


class WrittenDecision(NamedTuple):
    """The record and the memory row a decision write left."""

    record_id: str
    # The memory row as stored, never empty: a decision never merges into a row under
    # another key (`KEY_IDENTIFIED_TYPES`), so memory.set always stores it. With `pending`,
    # the row as Postgres holds it.
    row: Mapping[str, Any]
    # Under Postgres, a 'high' row memory.set committed but did not publish: the
    # PUBLICATION_PENDING naming the key and the record, which the op raises once its own
    # writes are done.
    pending: pg_lease.PublicationPending | None = None


async def _write_decision(
    *,
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    session_id: str,
    run_id: str,
    key: str,
    payload: dict[str, Any],
    tags: list[str],
    valid_at: datetime | None,
    files: list[str] | None,
    source_class: DeclaredSourceClass | None,
    source_resource_id: str,
    if_match_sha256: str = "",
    pinned: bool = False,
    revises: WriterRecord | None = None,
) -> WrittenDecision:
    """Memory row + record under one key; returns the record's id and the row as stored.
    The row goes first: a delete keeps the record only while its writer's row is live, so
    that row must exist before the record does. `if_match_sha256` makes the row write
    conditional on the live row's hash (memory.set answers 409 PRECONDITION_FAILED
    otherwise); `pinned` keeps a pinned row's pin. `revises` is the record an outcome
    read: a re-record since then may leave the row's hash as it was, so the record is
    checked again before the row and before the record are written. A row whose publication
    is pending (`set_kind_row`) still gets its record and is returned as Postgres holds it,
    with `WrittenDecision.pending`. Under Postgres a row deleted before the record write,
    which retires the record, refuses with 409 once the record is written, and so does a
    pending row deleted before its head is read.

    The record holds every SCHEMA_FIELDS name, so the schema gains the fields it lacks
    first, for an outcome as for a record. The schema reads, there and in the record
    write, are sequential: the record write validates against the field rows a moment's
    evolution inserted, in this process or another.

    The one writer of the row's people tags: whatever `tags` holds under their prefixes
    gives way to `people_tags` of the record written, which replace the stored row's. Once
    every live server keeps the lineage keys, the record carries `revision`, the key's
    revision before it plus one, read just before the record write with the write's own
    consistency, whatever the payload carried."""
    from server.memory.app.records import write_record

    with own_write_reads():
        await ensure_kind_schema(org, namespace, KINDS[SCHEMA_NAME])

    async def check_revised() -> None:
        if revises is None:
            return
        live = await live_writer_record(org, namespace, key, ch=get_client())
        if live is None:
            raise _no_active_decision(org, namespace, key)
        if live != revises:
            raise _decision_changed()

    stored = await set_decision_row(
        org=org,
        namespace=namespace,
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        run_id=run_id,
        key=key,
        payload=payload,
        tags=tags,
        valid_at=valid_at,
        files=files,
        source_class=source_class,
        source_resource_id=source_resource_id,
        if_match_sha256=if_match_sha256,
        pinned=pinned,
        before=check_revised,
    )
    await check_revised()
    with own_write_reads():
        if await decision_gates.lineage_ready():
            payload = {**payload, "revision": await _revision(org, namespace, key) + 1}
        rec_out = await write_record(
            MemoryRecordWriteInput(
                org=org,
                namespace=namespace,
                schema_name=SCHEMA_NAME,
                memory_key=key,
                agent=agent,
                user_id=user_id or "-",
                session_id=session_id or "-",
                fields=svc.record_fields(payload),  # type: ignore[arg-type]
                valid_at=valid_at,
            ),
            # Under Postgres the write retires the record when the writer's row was deleted
            # before it, and a failed send is the publish loop's: the edges still follow.
            retire_unless_live=True,
            raise_pending=False,
        )
    record_id = str(rec_out.record_id)
    if rec_out._retired:
        raise _deleted_meanwhile(key)
    if stored is None:
        # The row as Postgres holds it: ClickHouse does not yet.
        ident = (org, namespace, agent, user_id or "-", session_id or "-", key)
        head = (await memory_rows_by_identity_keys([ident])).get(ident)
        if head is None:
            raise _deleted_meanwhile(key)  # the delete retired the record
        # What the call made, as memory.record.write's pending names its record.
        pending = pg_lease.PublicationPending(memory_key=key, record_id=record_id)
        return WrittenDecision(record_id, head.model_dump(), pending)
    if not pg.enabled():
        # Retire the record if the writer's row was deleted before the record landed.
        try:
            await tombstone_kind_records(
                org, namespace, [key], schema=SCHEMA_NAME, version=next_version()
            )
        except Exception as e:  # noqa: BLE001 — the decision is written
            log.warning("decision: closing record check failed for %s: %s", key, e)
    return WrittenDecision(record_id, stored._row)


async def set_decision_row(
    *,
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    session_id: str,
    run_id: str,
    key: str,
    payload: Mapping[str, Any],
    tags: list[str],
    valid_at: datetime | None,
    files: list[str] | None,
    source_class: DeclaredSourceClass | None,
    source_resource_id: str,
    if_match_sha256: str = "",
    pinned: bool = False,
    before: Callable[[], Awaitable[None]] | None = None,
) -> Any:
    """The memory row of a decision whose record is `payload`, written through memory.set
    (`set_kind_row`, so under Postgres its authority first) and answered as it stores it:
    its statement, its sensitivity and attribute labels, and the people tags of `payload`
    in place of any `tags` holds under their prefixes, written as their one writer.
    `before` runs once the text is checked, right before the write."""
    people = people_tags(read_people(dict(payload), writer_agent=agent))
    tags = [*(t for t in tags if not t.lower().startswith(PEOPLE_FAMILY)), *people]
    # The stage rides the row's tag, not the record.
    statement = memory_value(dict(payload), proposed=PROPOSED_TAG in tags)
    sensitivity, added = await checked_text(
        org,
        namespace,
        statement,
        # Every field: the statement leaves out the category, maker and run.
        blacklist_text="\n".join(svc.blacklist_fields(dict(payload))),
        labels=svc.label_fields(dict(payload)),
        tags=tags,
    )
    if before is not None:
        await before()
    conf = payload.get("confidence")
    with state_writer(PEOPLE_FAMILY):
        stored = await set_kind_row(
            MemorySetInput(
                org=org,
                namespace=namespace,
                agent=agent,
                user_id=user_id or "-",
                session_id=session_id or "-",
                run_id=run_id or "-",
                memory_key=key,
                memory_type="decision",
                value=statement,
                tags=[*tags, *added],
                confidence=float(conf) if isinstance(conf, (int, float)) and conf > 0 else 1.0,
                source_trace=f"run:{run_id}" if named(run_id) else "decision",
                valid_at=valid_at,
                files=files,
                source_class=source_class,
                source_resource_id=source_resource_id,
                sensitivity=sensitivity,
                if_match_sha256=if_match_sha256,
                pinned=pinned,
            )
        )
    count_attribute_tags(added)
    return stored


def version_payload(
    inp: DecisionRecordInput,
    people: People | None,
    target: Mapping[str, Any],
    *,
    said_at: datetime,
) -> dict[str, Any]:
    """The record of a version a source stated of the decision `target` (its current
    record): the target's category and scenario, which name the key, the input's other
    fields and the `people` the extractor checked, and the target's scope and item."""
    payload: dict[str, Any] = {
        "category": str(target.get("category") or inp.category).strip(),
        "scenario": str(target.get("scenario") or inp.scenario).strip(),
        "reasoning": inp.reasoning.strip(),
        "outcome": inp.outcome.strip(),
        "alternatives": svc.clean_alternatives(inp.alternatives),
        "confidence": float(inp.confidence) if inp.confidence > 0 else None,
        "decision_maker": (people.decision_maker.name if people and people.decision_maker else ""),
        "run_id": None,
        "made_at": said_at.isoformat(),
        "scope": target.get("scope") or None,
        "origin_item": target.get("origin_item") or None,
    }
    if people is not None:
        payload |= to_record(people)
    return payload


async def write_version(
    row: MemoryRow,
    writer: WriterRecord,
    inp: DecisionRecordInput,
    people: People | None,
    *,
    said_at: datetime,
    history: bool,
) -> str:
    """Write a version of the decision `row`, whose live record is `writer`, as a source
    stated it at `said_at`; its record id. The current version (`history` False) is a
    decision write: the row takes the version's statement and people tags with `valid_at`
    = `said_at`, conditional on the hash of `row`, and the record supersedes `writer`'s at
    that time; a moved row or record refuses as `rewrite_decision` does. A history version
    (said before the current one) writes no memory row: a closed record whose interval
    runs to the next version by said time, the one before it closed at `said_at`, and the
    key's revision kept, read inside the write's own consistency."""
    from server.memory.app.write import served_sha256

    target = svc.parse_record_json(writer.record_json)
    payload = version_payload(inp, people, target, said_at=said_at)
    if history:
        return await _write_history(row, writer, payload, said_at)
    caller_tags = [t for t in inp.tags if t and t.strip().lower() != PROPOSED_TAG]
    repo_tags = [t for t in row.tags if t.startswith("repo:") and t not in caller_tags]
    stage_tags = [PROPOSED_TAG] if inp.stage == "proposed" else []
    written = await _write_decision(
        org=row.org,
        namespace=row.namespace,
        agent=writer.agent,
        user_id=writer.user_id,
        session_id=writer.session_id,
        run_id="-",
        key=row.memory_key,
        payload=payload,
        tags=[*_decision_tags(payload["category"]), *caller_tags, *repo_tags, *stage_tags],
        valid_at=said_at,
        files=inp.files if inp.files is not None else svc.decision_files(payload),
        source_class=inp.source_class,
        source_resource_id=inp.source_resource_id,
        if_match_sha256=served_sha256(row),
        revises=writer,
    )
    if written.pending is not None:
        log.warning(
            "decision: a version of %s is written; its publication is pending", row.memory_key
        )
    return written.record_id


async def _write_history(
    row: MemoryRow, writer: WriterRecord, payload: dict[str, Any], said_at: datetime
) -> str:
    """The closed record of a version said before the key's current one (`write_version`)."""
    from server.memory.app.records import RecordChange, restamp_records, write_closed_record
    from server.memory.domain.decision_versions import VersionStamp, place_between, start

    org, namespace, key = row.org, row.namespace, row.memory_key
    ident = (key, writer.agent, writer.user_id, writer.session_id)
    with own_write_reads():
        await ensure_kind_schema(org, namespace, KINDS[SCHEMA_NAME])
        held = await records.kind_record_history(org, namespace, SCHEMA_NAME, [ident])
        payload = {**payload, "revision": await _revision(org, namespace, key)}
        stamps = [
            VersionStamp(r.record_id, as_aware_utc(r.valid_at), as_aware_utc(r.created_at))
            for r in held
            if r.identity == ident[1:]
        ]
        before, after = place_between(stamps, VersionStamp("", said_at, utc_now()))
        record_id = await write_closed_record(
            MemoryRecordWriteInput(
                org=org,
                namespace=namespace,
                schema_name=SCHEMA_NAME,
                memory_key=key,
                memory_id=str(row.memory_id),
                agent=writer.agent,
                user_id=writer.user_id,
                session_id=writer.session_id,
                fields=svc.record_fields(payload),  # type: ignore[arg-type]
                valid_at=said_at,
                valid_to=start(after) if after else None,
            )
        )
    prior = next((r for r in held if before and r.record_id == before.record_id), None)
    if prior is not None:
        await restamp_records(
            org,
            namespace,
            SCHEMA_NAME,
            key,
            {
                prior.record_id: RecordChange(
                    svc.parse_record_json(prior.record_json),
                    read_version=prior.version,
                    valid_to=to_naive_utc(said_at),
                )
            },
        )
    return record_id


async def _revision(org: str, namespace: str, key: str) -> int:
    """The key's revision: the highest one its records store, else how many records it
    holds; 0 for a key with none. Every record counts, whatever the request may see."""
    history = await records.held_decision_record_history(org, namespace, [key])
    return history[key].ordinal if key in history else 0


def _deleted_meanwhile(key: str) -> HTTPException:
    """The refusal of a decision whose row was deleted while the call wrote it, its record
    retired (under Postgres). It has the shape of memory.set's fence refusal for a delete,
    so callers handle both alike."""
    return HTTPException(
        status_code=409,
        detail={
            "code": "PRECONDITION_FAILED",
            "message": f"decision {key!r} was deleted while this call recorded it, "
            "and its record was retired; send the call again",
        },
    )


def _edge_options(input: DecisionRecordInput) -> dict[str, Any]:
    """The confidence and run of a decision's edges: the call's."""
    return {
        "confidence": float(input.confidence) if input.confidence > 0 else 1.0,
        "run_id": named(input.run_id) or SENTINEL,
    }


async def _link_causes(
    input: DecisionRecordInput, key: str, outcome: str, evidence: list[str]
) -> int:
    """Write the `caused` and `influenced` edges into the decision; how many were written.
    A failed one is logged and skipped."""
    from server.memory.app.ops import handle_memory_link

    edges = 0
    for rel, keys in (("caused", input.caused_by), ("influenced", input.influenced_by)):
        for src in dict.fromkeys(k.strip() for k in keys if k and k.strip()):
            if src == key:
                continue
            why = f"{src} {rel} the decision {outcome[:120]!r}"
            link = edge_input(
                input.org,
                input.namespace,
                from_key=src,
                to_key=key,
                relation=rel,
                explanation=why,
                evidence=evidence,
                **_edge_options(input),
            )
            try:
                await handle_memory_link(link)
                edges += 1
            except Exception as e:  # noqa: BLE001 — an edge never fails the record
                log.warning("decision.record: edge %s -%s-> %s failed: %s", src, rel, key, e)
    return edges


def _resting_detail(key: str, resting: RestingDocuments) -> tuple[str, dict[str, Any]]:
    """What a failure after the write says of the documents resting on `key`, whose
    claims the call revised: the same call sent again finds those claims stored and names
    none. The message's last sentence ('' for none) and the answer's two fields."""
    fields = {
        "resting_documents": [d.model_dump() for d in resting.listed],
        "resting_documents_total": resting.total,
    }
    return (f". {resting.sentence([key])}" if resting.total else ""), fields


async def handle_decision_record(
    input: DecisionRecordInput,
    *,
    provenance: DecisionProvenance | None = None,
    people: People | None = None,
) -> DecisionRecordOutput:
    """Record a decision. The transport passes `input` alone, and the server works out how
    the answer came from the call (`record_provenance`) and how each people field it
    sends is known (`_people`); a handler that answers a question in process passes the
    `provenance` it proved. The decision extractor passes the `people` it checked
    against its quotes, stored as given once every live server keeps them (none before):
    its decision maker is the one a quote names, never the extractor itself."""
    if input.supersedes and input.stage == "proposed":
        # An undecided row retires nothing (`key_supersession.same_key_victims`).
        raise ValidationError(_SUPERSEDES_PROPOSED, reason="supersedes_proposed")
    empty = svc.fields_without_key_text(input.category, input.scenario)
    if empty:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "MISSING_IDENTITY_FIELD",
                "message": f"category and scenario need a letter or digit to key on: {empty}",
                "fields": empty,
            },
        )
    key = svc.decision_key(input.category, input.scenario)
    depends_on = edge_keys(input.depends_on, key, field="depends_on")
    not_applied: list[str] = []
    if provenance is None:
        provenance, not_applied = await record_provenance(
            input.org, input.namespace, input.run_id, input.answered_via
        )
    unread = False
    if people is None:
        maker = provenance.decision_maker or input.decision_maker.strip() or input.agent
        people, unread = await _people(input, maker)
    elif await decision_gates.people_ready():
        maker = people.decision_maker.name if people.decision_maker is not None else ""
    else:
        # A live server would drop the people keys: none is stored, and no maker either.
        people, maker = None, ""
    ch = get_client()
    # superseded_prior needs only whether an active record exists; a revision of its claims
    # names the documents resting on it.
    prior = await active_record(input.org, input.namespace, SCHEMA_NAME, key, ch=ch)
    prior_claims = claims_digest(svc.parse_record_json(prior.record_json)) if prior else ""
    made_at = (input.valid_at or _now()).isoformat()
    payload: dict[str, Any] = {
        "category": input.category.strip(),
        "scenario": input.scenario.strip(),
        "reasoning": input.reasoning.strip(),
        "outcome": input.outcome.strip(),
        "alternatives": svc.clean_alternatives(input.alternatives),
        "confidence": float(input.confidence) if input.confidence > 0 else None,
        "decision_maker": maker,
        "run_id": named(input.run_id),
        "made_at": made_at,
        # Absent from the record when not known (`record_fields`).
        "answered_via": provenance.answered_via or None,
        "addressed_to": provenance.addressed_to or None,
        "question_id": provenance.question_id or None,
    }
    if people is not None:
        payload |= to_record(people)
    # A caller's own decision:proposed tag never stands in for the stage.
    # Compared as a later tags-only write stores it: in lower case.
    caller_tags = [t for t in input.tags if t and t.strip().lower() != PROPOSED_TAG]
    stage_tags = [PROPOSED_TAG] if input.stage == "proposed" else []
    tags = [*_decision_tags(payload["category"]), *caller_tags, *stage_tags]
    writer = RowRef(
        input.namespace, input.agent, input.user_id or "-", input.session_id or "-", key
    )
    statement = memory_value(payload, proposed=PROPOSED_TAG in tags)
    check = await upstream_settle.check_edges(
        input.org,
        writer,
        [(k, "depends_on") for k in depends_on],
        statement,
        op="decision.record",
    )
    written = await _record(input, key, payload, tags)
    # Decided before a step that can fail: the same call sent again finds these claims stored.
    revised = [key] if prior is not None and prior_claims != claims_digest(payload) else []
    evidence = [f"decision.record: {payload['scenario'][:200]}"]
    outcome = payload["outcome"][:120]
    failed = await link_structural(
        input.org,
        input.namespace,
        key,
        depends_on,
        "depends_on",
        op="decision.record",
        explanation=lambda dep: f"the decision {outcome!r} rests on {dep}",
        evidence=evidence,
        live=check.live,
        **_edge_options(input),
    )
    edges = await _link_causes(input, key, payload["outcome"], evidence)
    if failed:
        resting = await _resting(input.org, input.namespace, revised)
        sentence, fields = _resting_detail(key, resting)
        raise not_linked(
            failed,
            key,
            written.record_id,
            kind="decision",
            op="decision.record",
            sentence=sentence,
            **fields,
        )
    supersede = await _supersede(input, key, written, revised)
    if written.pending is not None:
        raise written.pending  # committed, with its record, edges and supersedes
    changed = [*supersede.superseded_keys, *revised]
    resting = await _resting(input.org, input.namespace, changed)
    served = DecisionPeopleOut()
    served.set_people(read_people(payload, writer_agent=input.agent))
    return DecisionRecordOutput(
        memory_key=key,
        record_id=written.record_id,
        superseded_prior=prior is not None,
        edges_written=edges,
        depends_on_linked=depends_on,
        depends_on_unknown=list(check.unknown),
        upstream_not_live=list(check.not_live),
        watches_upstream=bool(depends_on)
        and watches_upstream("depends_on", key, named(input.run_id) or SENTINEL),
        notes_settled=check.settled(),
        answered_via=provenance.answered_via,
        addressed_to=provenance.addressed_to,
        superseded_keys=supersede.superseded_keys,
        supersedes_skipped=supersede.skipped,
        resting_documents=resting.listed,
        resting_documents_total=resting.total,
        people=served,
        ignored_args=not_applied,
        next=" ".join(
            [
                f"decision {key} recorded. When the outcome is known, call "
                "decision.outcome(memory_key, realized_outcome, success) — it also credits "
                "the memories the run relied on. Before a similar decision, call "
                "decision.precedents.",
                *([resting.sentence(changed)] if resting.total else []),
                *([_EVIDENCE_UNREAD] if unread else []),
            ]
        ),
    )


_EVIDENCE_UNREAD = (
    "The evidence could not be checked, so no people field was stored as stated: send "
    "`evidence` again to have them checked."
)


async def _people(input: DecisionRecordInput, maker: str) -> tuple[People | None, bool]:
    """The people fields the decision records, each with the basis the server sets, and
    whether its evidence went unread; None while a live server would drop them, when the
    call sends none (503 `rollout_incomplete` for one that sends `owner`, `due` or
    `evidence`). `maker` is the decision maker the record stores: one equal to the calling
    agent or the writing principal is `self`."""
    owner, sent_maker = input.owner.strip(), input.decision_maker.strip()
    if not await decision_gates.people_ready():
        if owner or input.due is not None or input.evidence:
            raise OverloadedError(
                machines.ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete"
            )
        return None, False
    person = is_primary_session(current_auth())
    writer = maker in (input.agent, writer_actor())
    # A decision maker stored as sent and not the writer; the writer is `self` however sent.
    sent: dict[str, str | date] = {
        "decision_maker": sent_maker if maker == sent_maker and not writer else "",
        "owner": owner,
    }
    if input.due is not None:
        sent["due"] = input.due
    asked = {name: value for name, value in sent.items() if value}
    verdicts = (
        await decision_evidence.check(input.org, input.namespace, input.evidence, asked)
        if input.evidence and asked and not person
        else decision_evidence.EvidenceVerdicts()
    )

    def basis(field: str) -> Basis | None:
        return record_basis(
            field=field,
            sent=field in asked,
            person_session=person,
            supported=verdicts.supports(field),
            maker_is_writer=writer,
        )

    people = People(
        decision_maker=PersonRef(maker[:NAME_CHARS]),
        decision_maker_basis=basis("decision_maker"),
        owner=PersonRef(owner) if owner else None,
        owner_basis=basis("owner"),
        due=input.due,
        due_basis=basis("due"),
    )
    return people, verdicts.unread


_SUPERSEDES_PROPOSED = (
    "supersedes needs a decided decision: a proposed one supersedes nothing. Record it "
    "with stage decided, or leave supersedes out."
)


async def _supersede(
    input: DecisionRecordInput, key: str, written: WrittenDecision, revised: list[str]
) -> SupersedeResult:
    """The keys of `input.supersedes` the decision `key` superseded, and why each other
    was not. The rows it retired are followed beside the response. A failure names the
    documents resting on `revised`, the call's own key when it revised its claims."""
    if not input.supersedes:
        return SupersedeResult([], [])
    follows: list[Follow] = []
    try:
        return await supersede_keys(
            Supersession(
                org=input.org,
                namespace=input.namespace,
                agent=input.agent,
                user_id=input.user_id,
                session_id=input.session_id,
                supersedes=input.supersedes,
            ),
            new_key=key,
            new_row=written.row,
            follows=follows,
        )
    except Exception as e:  # re-raised: the decision is recorded, and the answer names it
        named = named_keys(input.supersedes, key)
        log.warning("decision.record: superseding %s failed for %s: %s", named, key, e)
        resting = await _resting(input.org, input.namespace, revised)
        raise _supersede_failed(e, key, named, resting) from e
    finally:
        follow_beside_response(
            org=input.org,
            namespace=input.namespace,
            pairs=follows,
            op="decision.record",
            agent=input.agent,
            user_id=input.user_id,
        )


def _supersede_failed(
    e: BaseException, key: str, keys: list[str], resting: RestingDocuments
) -> LoomServerError:
    """The answer to a supersede of `keys` that failed once the decision `key` was
    recorded, naming it, the op and the documents `resting` on its revised claims: a
    server error's own code, status and detail (a retry hint, a timeout's bound), 503
    BACKEND_UNAVAILABLE when the store did not answer, else 500 (`write_status`)."""
    sentence, fields = _resting_detail(key, resting)
    message = (
        f"decision {key} is recorded; superseding {', '.join(keys)} failed: call "
        f"decision.record again with the same fields{sentence}"
    )
    status = write_status(e)
    if isinstance(e, LoomServerError) and e.status_code == status:
        cause = e
    else:
        cause = BackendUnavailableError() if status == 503 else LoomServerError()
    failed = LoomServerError(message, **{**cause.extra, "operation": "decision.record", **fields})
    # The cause's class contract on this message: the transports answer the instance's.
    failed.code, failed.status_code = cause.code, cause.status_code
    return failed


async def _resting(org: str, namespace: str, keys: list[str]) -> RestingDocuments:
    """The documents the caller can read that rest on `keys`, which this call changed;
    none when no key changed or the read failed."""
    if not keys:
        return NONE_RESTING
    try:
        return await resting_documents(org, namespace, keys)
    except Exception as e:  # noqa: BLE001 — the decision is recorded; this only lists documents
        log.warning("decision: resting documents of %s not read: %s", keys, e)
        degradations.partial("decision", "resting_documents_unread", e)
        return NONE_RESTING


async def _record(
    input: DecisionRecordInput, key: str, payload: dict[str, Any], tags: list[str]
) -> WrittenDecision:
    """The decision's row and record, written; their ids. A pinned row refuses with the
    advice to unpin it."""
    try:
        return await _write_decision(
            org=input.org,
            namespace=input.namespace,
            agent=input.agent,
            user_id=input.user_id,
            session_id=input.session_id,
            run_id=input.run_id,
            key=key,
            payload=payload,
            tags=tags,
            valid_at=input.valid_at,
            # Unset: the files the decision's text names, never its realized outcome's.
            files=input.files if input.files is not None else svc.decision_files(payload),
            source_class=input.source_class,
            source_resource_id=input.source_resource_id,
        )
    except HTTPException as e:
        refusal = _pin_refusal(e)
        if refusal is None:
            raise
        # memory.set's advice (memory.update, a pinned memory.set) would change the row,
        # not the record.
        raise HTTPException(
            status_code=409,
            detail={
                **refusal,
                "message": f"decision {key!r} is pinned; an admin unpins it with memory.unpin "
                "before it can be recorded again",
            },
        ) from None


async def handle_decision_precedents(input: DecisionPrecedentsInput) -> DecisionPrecedentsOutput:
    """The decisions of `namespace` and of each readable namespace `namespaces` names most
    like the query, searched side by side and merged by similarity; a tie keeps the
    namespace order, then each search's rank. The decision filters (`owner`,
    `decision_maker`, `origin`, `since`, `until`) apply inside each search, before its
    `top_k`, and once more on the decisions it found. A person filter of another form is
    refused before anything is read (`person_filter_format`). AuthInsufficientError for
    the first named namespace the caller may not read."""
    decision_filter = await resolve_filters(input.org, input)
    names = await readable_namespaces(input.org, input.namespace, input.namespaces)
    if len(names) > 1:
        note_budget_shape("namespaces")
    # Under the Postgres authority every namespace's search counts on one scan slot claim.
    with scan_slots.counting(input.org):
        found = await asyncio.gather(*(_precedents_in(input, ns, decision_filter) for ns in names))
    rows = sorted((r for rs, _ in found for r in rs), key=lambda r: -r.similarity)
    return DecisionPrecedentsOutput(precedents=rows[: input.top_k], embedding_model=found[0][1])


async def _precedents_in(
    input: DecisionPrecedentsInput, namespace: str, decision_filter: DecisionFilter | None
) -> tuple[list[DecisionRow], str]:
    """The `top_k` precedents of one namespace that pass `decision_filter`, most similar
    first, and the embedder its search used. The search takes the filter's window as its
    own `since` and `until`, and the rest as its decision filter, so `top_k` counts the
    decisions that pass; the heads found are judged by the whole filter again
    (`decision_filters.passing`), since a search leg may add a row its statement did not
    filter."""
    from server.memory.app.search import handle_memory_search
    from server.memory.app.search.scoring import one_per_key, per_key_fetch

    ch = get_client()
    tags = [_category_tag(input.category)] if input.category.strip() else []
    want = max(input.top_k * 2, 10)  # room for records without an outcome
    search = MemorySearchInput(
        org=input.org,
        namespace=namespace,
        agent=input.agent or "*",
        query=input.query,
        top_k=per_key_fetch(want),
        memory_type="decision",
        tags=tags,
        namespace_scope="this",
        auto_touch=False,
        since=input.since,
        until=input.until,
    )
    if decision_filter is not None:
        search._decision_filter = replace(decision_filter, window=None)
    res = await handle_memory_search(search)
    best = one_per_key(res.results, namespace, want)
    sims = {h.memory_key: float(getattr(h, "similarity", 0.0) or 0.0) for h in best}
    records = await _decision_records(ch, input.org, namespace, list(sims))
    kept = {
        key: records[key]
        for key in sims
        if key in records and (records[key].get("realized_outcome") or not input.with_outcome_only)
    }
    heads = await writer_heads(input.org, namespace, kept)
    if decision_filter is not None:
        passed = await decision_filters.passing(
            input.org, namespace, decision_filter, [_row_key(h) for h in heads.values()]
        )
        heads = {k: h for k, h in heads.items() if _row_key(h) in passed}
    # A record whose writer's row is gone is no precedent to act on. The trust read, with
    # its links, is made for the served `top_k` alone.
    served = [key for key in kept if key in heads][: input.top_k]
    rows = await _decision_rows(input.org, namespace, {k: kept[k] for k in served}, sims, heads)
    return list(rows.values()), res.embedding_model


def _row_key(head: MemoryRow) -> decision_filters.RowKey:
    """The writer's identity and key of `head`, as `decision_filters.passing` takes it."""
    return (head.agent, head.user_id, head.session_id, head.memory_key)


async def seed_decision(org: str, namespace: str, key: str) -> DecisionRow | None:
    """The decision recorded at `key`, as `memory.chain` serves its seed's: None when the key
    holds no active decision record, or when its writer lies outside the caller's read
    scope."""
    scope = request_scope()
    records = {
        k: rec
        for k, rec in (await _decision_records(get_client(), org, namespace, [key])).items()
        if row_in_read_scope(scope, *rec["_identity"][1:])
    }
    return (await _decision_rows(org, namespace, records, {})).get(key)


def _outcome_payload(input: DecisionOutcomeInput, writer: WriterRecord) -> dict[str, Any]:
    """The writer's record with the outcome applied."""
    payload = svc.parse_record_json(writer.record_json)
    payload["realized_outcome"] = input.realized_outcome.strip()
    if input.success is not None:
        payload["success"] = input.success
    payload["made_at"] = writer.created_at.isoformat()
    return payload


def _outcome_tags(row: MemoryRow, payload: dict[str, Any]) -> list[str]:
    """The decision tags rebuilt for the outcome, then the caller's tags the row carries,
    without the stage tag (an outcome means the decision was acted on); the server's
    sensitivity and attribute labels are worked out again on the write."""
    category = str(payload.get("category") or "")
    rebuilt = {*_OUTCOME_DROPPED_TAGS, _category_tag(category)}
    server_labels = (SENSITIVITY_TAG_PREFIX, ATTRIBUTE_TAG_PREFIX)
    kept = [t for t in row.tags if t not in rebuilt and not t.startswith(server_labels)]
    success = payload.get("success")
    return [*_decision_tags(category, outcome_known=True, success=success), *kept]


async def rewrite_decision(
    row: MemoryRow,
    writer: WriterRecord,
    payload: dict[str, Any],
    *,
    tags: list[str],
    if_match_sha256: str,
    valid_at: datetime | None = None,
) -> WrittenDecision:
    """Write `payload` as a new version of the decision `row`, under the identity of its
    live record `writer`, committed only over the hash `if_match_sha256` of `row`.
    When the decision took effect (a mined meeting decision: when it was said) stays
    unless `valid_at` names another time, and so do its files, source and pin: the record
    holds none of them, so a rewrite of its text cannot swap them. decision.outcome and a
    reviewer's correction (decision.review) write through it. Returns what it wrote, a
    pending publication included. A record retired or replaced since `writer` was read,
    found before the row write or the record write, refuses with NoActiveDecisionError
    or DecisionChangedError; memory.set's hash check or fence, or a row found deleted once
    the record is written, refuses with HTTPException 409 PRECONDITION_FAILED. Each caller
    answers them in its own terms."""
    return await _write_decision(
        org=row.org,
        namespace=row.namespace,
        agent=writer.agent,
        user_id=writer.user_id,
        session_id=writer.session_id,
        run_id=str(payload.get("run_id") or "-"),
        key=row.memory_key,
        payload=payload,
        tags=tags,
        valid_at=row.valid_at if valid_at is None else valid_at,
        files=row.files,
        source_class=row.source_class if is_declarable(row.source_class) else None,
        source_resource_id=row.source_resource_id,
        if_match_sha256=if_match_sha256,
        pinned=row.pinned,
        revises=writer,
    )


class DecisionChangedError(PreconditionFailedError):
    """The decision's live record is another than the one the caller read."""


class NoActiveDecisionError(NotFoundError):
    """The decision has no live record."""


def _decision_changed() -> DecisionChangedError:
    return DecisionChangedError(
        "the decision changed while its outcome was being written; call decision.outcome again"
    )


def _no_active_decision(org: str, namespace: str, key: str) -> NoActiveDecisionError:
    return NoActiveDecisionError(f"no active decision {key!r} in {org}/{namespace}", memory_key=key)


async def handle_decision_outcome(input: DecisionOutcomeInput) -> DecisionOutcomeOutput:
    from server.memory.app.write import served_sha256

    ch = get_client()

    # Only the record's live writer revises it; record and writer come from one read.
    writer = await live_writer_record(input.org, input.namespace, input.memory_key, ch=ch)
    if writer is None:
        raise _no_active_decision(input.org, input.namespace, input.memory_key)
    payload = _outcome_payload(input, writer)
    identity = Identity(
        org=input.org,
        namespace=input.namespace,
        agent=writer.agent,
        user_id=writer.user_id,
        session_id=writer.session_id,
    )

    async def read_row() -> Any:
        row = await get_by_key(
            identity, input.memory_key, fresh=True, strong=True, scope=request_scope()
        )
        # A superseded row keeps its record but is out of service: a write over it would
        # serve it again and undo the resolution that kept another row.
        return None if row is None or row.status == "superseded" else row

    row = await read_row()
    if row is None:
        raise _no_active_decision(input.org, input.namespace, input.memory_key)
    # Conditional on the row read with the record, so a delete since then is not written back.
    try:
        written = await rewrite_decision(
            row,
            writer,
            payload,
            tags=_outcome_tags(row, payload),
            if_match_sha256=served_sha256(row),
        )
    except HTTPException as e:
        # memory.set's hash mismatch, its write fence finding the key deleted since the
        # check, a pin since the read, or a row found deleted once its record was written;
        # the lease's busy PreconditionFailedError passes.
        mismatch = isinstance(e.detail, dict) and e.detail.get("code") == "PRECONDITION_FAILED"
        if not mismatch and _pin_refusal(e) is None:
            raise
        if await read_row() is None:
            raise _no_active_decision(input.org, input.namespace, input.memory_key) from None
        raise _decision_changed() from None

    # Close the loop: the memories the deciding run relied on earn (or lose)
    # credit from the realized outcome — the feedback every decision log lacks.
    credited = 0
    run_id = str(payload.get("run_id") or "")
    if input.success is not None and named(run_id):
        try:
            from server.memory.api.models_temporal import MemoryOutcomeRunInput
            from server.memory.app.ops import handle_memory_outcome_run

            run_row = await ch.query_one(
                """
                SELECT memories_used FROM loom.agent_runs FINAL
                WHERE org = {org:String} AND namespace = {ns:String} AND run_id = {rid:String}
                LIMIT 1
                """,
                params={"org": input.org, "ns": input.namespace, "rid": run_id},
            )
            used = [str(k) for k in ((run_row or {}).get("memories_used") or [])]
            if used:
                out = await handle_memory_outcome_run(
                    MemoryOutcomeRunInput(
                        org=input.org,
                        namespace=input.namespace,
                        outcome="positive" if input.success else "negative",
                        memory_keys=used,
                        run_id=run_id,
                        source=f"decision:{input.memory_key}",
                    )
                )
                credited = int(getattr(out, "applied", 0) or 0) if input.success else len(used)
        except Exception as e:  # noqa: BLE001 — credit is additive
            log.warning("decision.outcome: run credit skipped for %s: %s", run_id, e)
    if written.pending is not None:
        raise written.pending  # committed, with its record and the run's credit
    # A new outcome changes what the documents resting on the decision rest on.
    after = outcome_digest(payload)
    before = outcome_digest(svc.parse_record_json(writer.record_json))
    moved = [input.memory_key] if after not in (before, NO_OUTCOME) else []
    resting = await _resting(input.org, input.namespace, moved)
    return DecisionOutcomeOutput(
        memory_key=input.memory_key,
        updated=True,
        memories_credited=credited,
        resting_documents=resting.listed,
        resting_documents_total=resting.total,
        next=resting.sentence(moved) if resting.total else "",
    )
