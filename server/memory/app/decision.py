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
import math
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from contextlib import nullcontext
from datetime import date, datetime
from typing import Any, Final, NamedTuple, Protocol

from fastapi import HTTPException

from server.auth import machines
from server.auth.context import current_auth
from server.auth.sessions import is_primary_session
from server.core import pg, pg_lease, request_work, scan_slots
from server.core.background import gather_or_cancel, read_beside
from server.core.ch import get_client, own_write_reads, sequential_reads
from server.core.datetimes import naive_utc_now as _now
from server.core.datetimes import to_naive_utc, utc_now
from server.core.errors import (
    BackendUnavailableError,
    LoomServerError,
    NotFoundError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.naming import SENTINEL, is_mirror_name, named
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import row_in_read_scope
from server.knowledge.app import source_access
from server.knowledge.app.readable import readable_namespaces, readable_subset
from server.knowledge.app.resting_documents import (
    NONE_RESTING,
    RestingDocuments,
    resting_documents,
)
from server.memory.api.models_crud import MemorySetInput, MemorySetOutput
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
from server.memory.app import (
    decision_evidence,
    decision_gates,
    decision_lineage_links,
    decision_mirror,
    decision_people_resolve,
    decision_review_rights,
    labels,
    upstream_settle,
)
from server.memory.app import decisions as svc
from server.memory.app import provenance as app_provenance
from server.memory.app.answer_provenance import record_provenance
from server.memory.app.auto_resolution import Follow, follow_beside_response
from server.memory.app.decision_filters import names_person, resolve_filters
from server.memory.app.decision_scope_keys import recorded_key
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
    admitted_heads,
    check_blacklist,
    checked_text,
    ensure_kind_schema,
    in_read_scope,
    set_kind_row,
    writer_heads,
    writer_rows,
)
from server.memory.app.provenance import writer_actor
from server.memory.app.set_commit import count_attribute_tags
from server.memory.app.upstream import RowRef
from server.memory.domain.decision_digest import NO_OUTCOME, claims_digest, outcome_digest
from server.memory.domain.decision_filters import DecisionFilter, passes
from server.memory.domain.decision_people import (
    FIELD_KEYS,
    MINING_PROCESS,
    NAME_CHARS,
    People,
    PeopleAddresses,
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
    without_people_tags,
)
from server.memory.domain.decision_scope import Scope, decision_key, scope_of
from server.memory.domain.decision_statement import alternatives, memory_value
from server.memory.domain.entity_kinds import names_entity_address
from server.memory.domain.graph_quality import MAX_ROW_ENTITIES, canonical_entities
from server.memory.domain.labels import LabelSet
from server.memory.domain.lineage import EXTRACTOR_WRITER
from server.memory.domain.provenance import (
    DeclaredSourceClass,
    copied_of,
    is_declarable,
    strictest_of,
)
from server.memory.domain.record_kinds import KINDS, owned, state_writer
from server.memory.domain.sensitivity import (
    ATTRIBUTE_TAG_PREFIX,
    SENSITIVITY_TAG_PREFIX,
)
from server.memory.domain.upstream import watches_upstream
from server.memory.store import (
    DecisionRecord,
    Identity,
    MemoryRow,
    WriterRecord,
    active_decision_records,
    active_record,
    decision_record_versions,
    decision_sources,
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
    """The active decision records of `keys`, by key (`_records_by_key`)."""
    if not keys:
        return {}
    return _records_by_key(await active_decision_records(org, namespace, keys, ch=ch))


def _records_by_key(rows: Iterable[DecisionRecord]) -> dict[str, dict[str, Any]]:
    """Active decision records by key: {memory_key: record_json + made_at + stage}.
    `made_at` is when the decision was made (`DecisionRecord.made_at`), an ISO string."""
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        rec = svc.parse_record_json(r.record_json)
        rec["made_at"] = r.made_at.isoformat()
        rec["stage"] = svc.stage_of(r.proposed, rec)
        rec["record_id"] = r.record_id
        # The writer's, read by `_row`, `_decision_rows` and `decisions_at_keys`.
        rec["_identity"] = r.identity
        # The class the record stores, which a read of its text names (`read_class`).
        rec["_source_class"] = r.source_class
        out[r.memory_key] = rec
    return out


class _Classed(Protocol):
    """What stores a class: a memory row, a kind's head, or a record as read."""

    @property
    def source_class(self) -> str: ...


def read_class(record_class: str, row: _Classed | None) -> str:
    """The class a decision's text is read by, the copied class only (`copied_of`), from
    the class its record stores (`record_class`) and its writer's live row at the key
    (`row`): the row's class and, where the record stores one, the record's too, so a
    record a copy wrote stays copied after a write in Loom replaced its row, and a record
    that stores none is read by the row alone. With no writer's row (a record written
    with none, or one a failed retire left behind its deleted row) the record's class
    alone, `imported` for a record that stores none."""
    if row is None:
        return copied_of(record_class)
    return copied_of(row.source_class, record_class or row.source_class)


def kept_class(
    own: DeclaredSourceClass | None, row: _Classed, record: _Classed
) -> DeclaredSourceClass | None:
    """The class a write stores text of the decision `row` with, when it keeps text of
    the decision's record `record` (the live one a version is written over, or the one a
    settle makes current): the strictest (`strictest_of`) of the row's class, the class
    the record stores, when it stores one, and the class the write declares for its own
    text (`own`, None for a write that adds no source's text). So text a copy wrote is
    not stored as written in Loom, nor a model's inference as a statement. None when that
    class is one no write may declare: the write then takes the class of its op."""
    stated = [c for c in (own, record.source_class) if c]
    kept = strictest_of(row.source_class, *stated)
    return kept if is_declarable(kept) else None


async def _decision_rows(
    org: str,
    namespace: str,
    recs: Mapping[str, dict[str, Any]],
    sims: Mapping[str, float],
    heads: Mapping[str, MemoryRow] | None = None,
    *,
    quoted_in: Mapping[str, tuple[str, str]] | None = None,
) -> dict[str, DecisionRow]:
    """The decisions read from `recs` with their writers' live rows' ids, the copied class
    their text is read by (`read_class`: the writer's row's and the record's own,
    `imported` for a row that stores no class or one Loom does not know), and trust
    fields: one `trust_fields` call for the page, over `heads` (`writer_heads` of `recs`,
    read here when None), which reads no record again: each row's people fields are its
    record's (`_row`), and its sources speak by that record (`decision_trust.own_edge`).
    A record with no head serves `memory_id` '', and its origin from its edges when the
    extractor wrote it. A record whose writer's row the read or label scope leaves out
    still takes that row's class, so a copied record's text is fenced, and the row's id
    is not served. With `quoted_in` (key -> a document), a row's outcome quote and check
    flags are served only when the quote was said in that document and its facts were
    read. Per-item decisions, read in a mirror, serve as a name alone an owner the list of
    their item no longer admits (`decision_review_rights.served_owners`)."""
    from server.memory.app.decision_trust import (
        PEOPLE_WIRE,
        TRUST_WIRE,
        apply_trust,
        trust_fields,
        unread_row_origins,
    )
    from server.memory.app.write import served_sha256

    writers: Mapping[str, MemoryRow]
    if heads is None:
        writers = await writer_rows(org, namespace, recs)
        heads = await admitted_heads(org, namespace, in_read_scope(writers))
    else:
        writers = heads
    active = {(namespace, *rec["_identity"], k): str(rec["record_id"]) for k, rec in recs.items()}
    headless = {k: (namespace, *rec["_identity"], k) for k, rec in recs.items() if k not in heads}
    people = [read_people(rec, writer_agent=rec["_identity"][0]) for rec in recs.values()]
    if is_mirror_name(namespace):
        held = {key: (rec, of_rec) for (key, rec), of_rec in zip(recs.items(), people, strict=True)}
        served, _ = await decision_review_rights.served_owners(org, namespace, held)
        people = [served[key] for key in recs]
    trust, unread, addresses = await asyncio.gather(
        trust_fields(
            org,
            [heads[key] for key in recs if key in heads],
            with_links=True,
            want=TRUST_WIRE - PEOPLE_WIRE,
            active=active,
        ),
        unread_row_origins(org, {k: active[k] for k in headless.values()}),
        decision_people_resolve.served_addresses(org, people),
    )
    rows: dict[str, DecisionRow] = {}
    for (key, rec), of_rec, found in zip(recs.items(), people, addresses, strict=True):
        rows[key] = row = _row(
            key, rec, sims.get(key, 0.0), namespace=namespace, people=of_rec, addresses=found
        )
        row.source_class = read_class(str(rec.get("_source_class") or ""), writers.get(key))
        head = heads.get(key)
        if head is None:
            apply_trust(row, unread.get(headless[key]))
            continue
        row.memory_id, row.version = str(head.memory_id), head.version
        row.content_sha256 = served_sha256(head)
        apply_trust(row, t := trust.get(row.memory_id))
        if quoted_in is not None and t is not None and t.quote_source != quoted_in.get(key):
            # Said in a document the caller was not checked for: its quote goes, and so do
            # the check flags, which carry that statement's words and its recording's times.
            row.quote, row.check_flags = None, []
    return rows


def _confidence(value: Any) -> float | None:
    """The confidence a read serves of the stored `value`: a finite number as a float, and
    none of any other value. A boolean, an integer past a float's range, an infinity and a
    NaN, each of which the `number` field refuses, read as no confidence."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _row(
    key: str,
    rec: dict[str, Any],
    similarity: float = 0.0,
    *,
    namespace: str,
    people: People | None = None,
    addresses: PeopleAddresses | None = None,
) -> DecisionRow:
    """The decision read from `rec`, a record read in `namespace` with its writer's
    identity, its people fields as `read_people` serves them (`people`, when the caller
    read them already) with the reader's `addresses` of its persons."""
    succ = rec.get("success")
    row = DecisionRow(
        memory_key=key,
        namespace=namespace,
        category=str(rec.get("category") or ""),
        scenario=str(rec.get("scenario") or ""),
        reasoning=str(rec.get("reasoning") or ""),
        outcome=str(rec.get("outcome") or ""),
        alternatives=alternatives(rec),
        confidence=_confidence(rec.get("confidence")),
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
    if people is None:
        people = read_people(rec, writer_agent=rec["_identity"][0])
    row.set_people(people, addresses)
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
    head and no trust field is read (`decisions_for_runs` reads both), and the row names
    no class: `decision.pr_block`, which reads it, serves no row and fences no line."""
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
    but leaves readable, and names the copied class its text is read by, from its own
    record and its writer's live row at the key (`_writer_classes`). A plain read first;
    the ids it missed are read once more with sequential consistency, for a version
    written a moment ago on another replica."""
    wanted = {(k, r) for k, r in refs if k and r}
    if not wanted:
        return {}
    found = await decision_record_versions(org, namespace, sorted(wanted))
    found_ids = {v.record_id for v in found}
    missed = sorted((k, r) for k, r in wanted if r not in found_ids)
    if missed:
        with sequential_reads():
            found += await decision_record_versions(org, namespace, missed, heads=False)
    classes = await _writer_classes(org, namespace, found)
    out: dict[str, DecisionRow] = {}
    for v in found:
        rec = svc.parse_record_json(v.record_json)
        rec["made_at"] = v.made_at.isoformat()
        rec["stage"] = "decided"
        rec["record_id"] = v.record_id
        rec["_identity"] = v.identity
        out[v.record_id] = row = _row(v.memory_key, rec, namespace=namespace)
        row.source_class = classes.get(v.record_id, "")
    return out


async def _writer_classes(
    org: str, namespace: str, found: Sequence[DecisionRecord]
) -> dict[str, str]:
    """record id -> the copied class the version's text is read by (`read_class`), from
    its own record and its writer's live row at its key, in one read, whatever the
    caller's scopes: the class alone, of a version whose text the read serves, as
    `_decision_rows` takes it. A version read by none (text written in Loom) has no
    entry."""
    if not found:
        return {}
    idents = {v.record_id: (org, namespace, *v.identity, v.memory_key) for v in found}
    rows = await memory_rows_by_identity_keys(sorted(set(idents.values())))
    classes: dict[str, str] = {}
    for v in found:
        if cls := read_class(v.source_class, rows.get(idents[v.record_id])):
            classes[v.record_id] = cls
    return classes


# ------------------------------------------------------------------ tags


# The server-set tags an outcome's rewrite drops from the row before rebuilding: those of
# `_decision_tags`, and the stage tag, since an outcome records that the decision was acted
# on. The caller's tags are kept as the row carries them.
_OUTCOME_DROPPED_TAGS = (DECISION_TAG, OUTCOME_KNOWN_TAG, SUCCESS_TAG, FAILURE_TAG, PROPOSED_TAG)


def _category_tag(category: str) -> str:
    return f"decision:category:{category.strip().lower()}"


def _decision_tags(
    category: str | None, *, outcome_known: bool = False, success: object = None
) -> list[str]:
    """The `decision` tags of a decision's memory row: the marker and the category its
    record stores (none for a record that stores none), and after `decision.outcome` the
    outcome-known mark and its success or failure. `success` is the record's value: a
    verdict is a boolean, as every read of a decision takes it, and any other value the
    record stores there tags neither."""
    tags = [DECISION_TAG]
    if category and category.strip():
        tags.append(_category_tag(category))
    if outcome_known:
        tags.append(OUTCOME_KNOWN_TAG)
        if isinstance(success, bool):
            tags.append(SUCCESS_TAG if success else FAILURE_TAG)
    return tags


# ------------------------------------------------------------------ handlers


class WrittenDecision(NamedTuple):
    """The record and the memory row a decision write left."""

    record_id: str
    # The memory row as stored, never empty: a decision never merges into a row under
    # another key (`KEY_IDENTIFIED_TYPES`), so memory.set always stores it. With `pending`,
    # the row as Postgres holds it.
    row: Mapping[str, Any]
    # The record's fields as stored: the payload with its revision, and in a mirror an
    # owner the list of the decision's item does not admit kept as a name alone.
    fields: Mapping[str, Any]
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
    reviewed_head: tuple[str, int] | None = None,
    carried_pin: str | None = None,
    revises: WriterRecord | None = None,
    prior: Mapping[str, Any] | None = None,
    entities: Sequence[str] = (),
    label: LabelSet | None = None,
) -> WrittenDecision:
    """Memory row + record under one key; returns the record's id and the row as stored.
    The row goes first: a delete keeps the record only while its writer's row is live, so
    that row must exist before the record does. `entities` go on the row as memory.set
    stores a writer's, but never on a 'high' row, as the entity extractor mines no 'high'
    text; with none, memory.set keeps the head's when the text is the head's, and the
    entity extractor reads the row otherwise. `if_match_sha256` makes the row write
    conditional on the live row's hash (memory.set answers 409 PRECONDITION_FAILED
    otherwise). A review that names a version also requires the same row id and version
    (`reviewed_head`) under the write lock. `carried_pin` keeps the pin and says who made it
    (`provenance.carried_pin`; None: the row is not pinned). `revises` is the record an outcome
    read: a re-record since then may leave the row's hash as it was, so the record is
    checked again before the row and before the record are written. `label` is the label
    a caller with no request derived for the row (`labels.derive_label`), which the row
    write stores with its removal entries as it stores a computed one; it drops namespaces
    and names none, since the record is kept only beside a row of the namespace itself,
    never its derived shadow. The record carries the removals of its row as stored
    (`write_record`), those the replaced version carried included, so a rewrite of a
    decision keeps them on its record too. A row whose publication is pending
    (`set_kind_row`) still gets its record, with the removals Postgres holds on it, and is
    returned as Postgres holds it, with `WrittenDecision.pending`. Under Postgres a row
    deleted before the record write, which retires the record, refuses with 409 once the
    record is written, and so does a pending row deleted before its head is read.

    The record holds every SCHEMA_FIELDS name, so the schema gains the fields it lacks
    first, for an outcome as for a record. The schema reads, there and in the record
    write, are sequential: the record write validates against the field rows a moment's
    evolution inserted, in this process or another.

    The one writer of the row's people tags: whatever `tags` holds under their prefixes
    gives way to `people_tags` of the record written, which replace the stored row's. Once
    every live server stamps it (`decision_gates.revision_ready`), the record carries
    `revision`, the key's revision before it plus one, whatever the payload carried. It is
    read with the reads of the caller's own writes before the row write, which adds no
    record, so a read that fails writes nothing. A per-item decision, written in a
    mirror, stores as a name alone an owner the write sets that the list of its item does
    not admit, or cannot be judged to (`decision_review_rights.owner_for_write`); one the
    write keeps from `prior`, the fields of the active record it replaces (None for a new
    decision), stays as stored. `payload` comes restated: its caller leaves out a value it
    keeps from a stored record that its field refuses (`svc.restated`) where it composes
    the record, before it builds a tag from it, so the write answers no refusal for a
    field its caller did not send. Every value is judged as the record write judges it
    before the row is written (`svc.check_values`): one a field refuses is its caller's,
    and stores neither row nor record."""
    from server.memory.app.records import write_record

    if label is not None and label.stored_apart:
        raise ValueError("a decision cannot carry a label that names a namespace")
    svc.check_values(payload)
    with own_write_reads():
        await ensure_kind_schema(org, namespace, KINDS[SCHEMA_NAME])
    if is_mirror_name(namespace):
        # A per-item decision's owner names only a person the list of its item admits.
        payload = await decision_review_rights.owner_for_write(org, namespace, payload, prior)

    async def check_revised() -> None:
        if revises is None:
            return
        live = await live_writer_record(org, namespace, key, ch=get_client())
        if live is None:
            raise _no_active_decision(org, namespace, key)
        if live != revises:
            raise _decision_changed()

    # A versioned review already holds this key through its confirmation.
    guard = (
        records.decision_record_lock(org, namespace, key)
        if reviewed_head is None
        else nullcontext()
    )
    async with guard:
        # Before the row write, which adds no record: a read that fails writes nothing.
        with own_write_reads():
            if await decision_gates.revision_ready():
                payload = {**payload, "revision": await _revision(org, namespace, key) + 1}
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
            reviewed_head=reviewed_head,
            carried_pin=carried_pin,
            entities=entities,
            label=label,
            before=check_revised,
        )
        if stored is not None:
            held: dict[str, Any] | None = stored._row
        else:
            # Pending: the row as Postgres holds it, ClickHouse not yet; None once deleted, and
            # the record write then retires its record.
            ident = (org, namespace, agent, user_id or "-", session_id or "-", key)
            head = (await memory_rows_by_identity_keys([ident])).get(ident)
            held = None if head is None else head.model_dump()
        await check_revised()
        with own_write_reads():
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
                    # The record stores the class its row does: the same downgrade, if any.
                    source_class=source_class,
                ),
                # Under Postgres the write retires the record when the writer's row was deleted
                # before it, and a failed send is the publish loop's: the edges still follow.
                retire_unless_live=True,
                raise_pending=False,
                decision_locked=True,
                # The record is read as its row is: with the removals the row was stored with.
                removals=(held or {}).get("reach_removed") or (),
            )
    record_id = str(rec_out.record_id)
    if rec_out._retired or held is None:
        raise _deleted_meanwhile(key)
    if stored is None:
        # What the call made, as memory.record.write's pending names its record.
        pending = pg_lease.PublicationPending(memory_key=key, record_id=record_id)
        return WrittenDecision(record_id, held, payload, pending)
    if not pg.enabled():
        # Retire the record if the writer's row was deleted before the record landed.
        try:
            await tombstone_kind_records(
                org, namespace, [key], schema=SCHEMA_NAME, version=next_version()
            )
        except Exception as e:  # noqa: BLE001 — the decision is written
            log.warning("decision: closing record check failed for %s: %s", key, e)
    return WrittenDecision(record_id, stored._row, payload)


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
    reviewed_head: tuple[str, int] | None = None,
    carried_pin: str | None = None,
    entities: Sequence[str] = (),
    label: LabelSet | None = None,
    before: Callable[[], Awaitable[None]] | None = None,
) -> MemorySetOutput | None:
    """The memory row of a decision whose record is `payload`, written through memory.set
    (`set_kind_row`, so under Postgres its authority first) and answered as it stores it
    (None while its publication is pending):
    its statement, its sensitivity and attribute labels, and the people tags of `payload`
    in place of any `tags` holds under their prefixes, written as their one writer. Its
    confidence is the record's as a decision read serves it (`_confidence`) when that is
    above zero, else 1.0. `carried_pin`, `entities` and `label` are `_write_decision`'s.
    `before` runs once the text is checked, right before the write. A reserved prefix
    the caller's own `state_writer` owns is written as `tags` holds it too."""
    people = people_tags(read_people(dict(payload), writer_agent=agent))
    tags = [*without_people_tags(tags), *people]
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
    conf = _confidence(payload.get("confidence"))
    row = MemorySetInput(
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
        confidence=conf if conf is not None and conf > 0 else 1.0,
        source_trace=f"run:{run_id}" if named(run_id) else "decision",
        valid_at=valid_at,
        files=files,
        source_class=source_class,
        source_resource_id=source_resource_id,
        sensitivity=sensitivity,
        if_match_sha256=if_match_sha256,
        pinned=carried_pin is not None,
        entities=[] if sensitivity == "high" else list(entities),
    )
    row._reviewed_head = reviewed_head
    row._carried_pin = carried_pin
    row._label = label
    # Beside the prefixes the caller's own state writer owns: the extractor's window tag.
    with state_writer({*PEOPLE_FAMILY, *owned()}):
        stored = await set_kind_row(row)
    count_attribute_tags(added)
    return stored


def _made_at(at: datetime | None) -> str:
    """A record's `made_at`: when the decision was made, now when unknown, in naive UTC as
    the record's own times read."""
    return (to_naive_utc(at) if at else _now()).isoformat()


def version_payload(
    inp: DecisionRecordInput,
    people: People | None,
    target: Mapping[str, Any],
    *,
    said_at: datetime,
) -> dict[str, Any]:
    """The record of a version a source stated of the decision `target` (its current
    record): the target's category and scenario, which name the key, the input's other
    fields and the `people` the extractor checked, and the target's scope and item. A
    value it keeps from the target that its field refuses is left out (`svc.restated`),
    so the row's tags and the proposal built from the record follow what it stores."""
    # What the version keeps from the target, None where the target holds none; every
    # other value is the statement's.
    kept = {n: target.get(n) or None for n in ("category", "scenario", "scope", "origin_item")}
    payload: dict[str, Any] = {
        "category": str(kept["category"] or inp.category).strip(),
        "scenario": str(kept["scenario"] or inp.scenario).strip(),
        "reasoning": inp.reasoning.strip(),
        "outcome": inp.outcome.strip(),
        "alternatives": svc.clean_alternatives(inp.alternatives),
        "confidence": float(inp.confidence) if inp.confidence > 0 else None,
        "decision_maker": (people.decision_maker.name if people and people.decision_maker else ""),
        "run_id": None,
        "made_at": _made_at(said_at),
        "scope": kept["scope"],
        "origin_item": kept["origin_item"],
    }
    if people is not None:
        payload |= to_record(people)
    return svc.restated(payload, sent=payload.keys() - {n for n, v in kept.items() if v})


async def check_version_blacklist(org: str, namespace: str, payload: Mapping[str, Any]) -> None:
    """The blacklist check `set_decision_row` runs on a current version's record, for the
    record `payload` of a version that writes no memory row (a history version or a
    proposal): a match raises 422 `BLACKLISTED` before anything is written. Its
    sensitivity level is a memory row's label, which neither writes."""
    await check_blacklist(org, namespace, "\n".join(svc.blacklist_fields(dict(payload))))


async def write_version(
    row: MemoryRow,
    writer: WriterRecord,
    inp: DecisionRecordInput,
    people: People | None,
    *,
    said_at: datetime,
    history: bool,
    names: Sequence[str] = (),
) -> str:
    """Write a version of the decision `row`, whose live record is `writer`, as a source
    stated it at `said_at`; its record id. The current version (`history` False) is a
    decision write: the row takes the version's statement and people tags with `valid_at`
    = `said_at`, conditional on the hash of `row`, and the record supersedes `writer`'s at
    that time; a moved row or record refuses as `rewrite_decision` does. The row's entities
    are the version's `names` (those its quotes name), then the row's names the new text
    keeps (`svc.kept_names`), at most MAX_ROW_ENTITIES. A history version (said before the
    current one) writes no memory row: a closed record whose interval runs to the next
    version by said time, the one before it closed at `said_at` (moved since its read, it
    refuses), and the key's revision kept, read inside the write's own consistency. Either
    version keeps the category and scenario of `writer`'s record (`version_payload`), so
    it is stored with the strictest of its source's class, the row's and that record's
    (`kept_class`), its row and its record alike."""
    from server.memory.app.write import served_sha256

    target = svc.parse_record_json(writer.record_json)
    payload = version_payload(inp, people, target, said_at=said_at)
    source_class = kept_class(inp.source_class, row, writer)
    if history:
        return await _write_history(row, writer, payload, said_at, source_class, target)
    kept = svc.kept_names(row.entities, svc.label_fields(target), svc.label_fields(payload))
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
        source_class=source_class,
        source_resource_id=inp.source_resource_id,
        if_match_sha256=served_sha256(row),
        revises=writer,
        prior=target,
        entities=canonical_entities([*names, *kept])[:MAX_ROW_ENTITIES],
    )
    if written.pending is not None:
        log.warning(
            "decision: a version of %s is written; its publication is pending", row.memory_key
        )
    return written.record_id


async def copy_version(
    org: str,
    namespace: str,
    key: str,
    record: Mapping[str, Any],
    *,
    sent: Collection[str],
    tags: Sequence[str],
    said_at: datetime | None,
    source_class: DeclaredSourceClass | None,
    source_resource_id: str,
    if_match_sha256: str,
    label: LabelSet | None,
    carried_pin: str | None,
) -> WrittenDecision:
    """One version of a mined decision written whole as the extractor's current version of
    the decision `key` of `namespace`, its record's fields kept but the revision, which the
    write stamps: how a narrowing copies a version of a collection's decision into a
    decision of its mirror (`decision_narrowing`). `if_match_sha256` is the served hash of
    the copy's row a later version is written over, which makes the write conditional, or
    `absent` for the copy's first; `label` the label the copied decision's row stored;
    `carried_pin` the copied decision's pin (`provenance.carried_pin`), None when it holds
    none. `sent` names the fields of `record` the caller set itself (a narrowing: the
    copy's `scope` and `origin_item`), which the write judges; any other value of `record`
    its field refuses is left out of the copy (`svc.restated`)."""
    payload = svc.restated({k: v for k, v in record.items() if k != "revision"}, sent=sent)
    agent, user_id, session_id = EXTRACTOR_WRITER
    return await _write_decision(
        org=org,
        namespace=namespace,
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        run_id="-",
        key=key,
        payload=payload,
        tags=list(tags),
        valid_at=said_at,
        files=svc.decision_files(payload),
        source_class=source_class,
        source_resource_id=source_resource_id,
        if_match_sha256=if_match_sha256,
        carried_pin=carried_pin,
        label=label,
    )


async def _write_history(
    row: MemoryRow,
    writer: WriterRecord,
    payload: dict[str, Any],
    said_at: datetime,
    source_class: DeclaredSourceClass | None,
    target: Mapping[str, Any],
) -> str:
    """The closed record of a version said before the key's current one (`write_version`),
    stored as a current version's record is: with its class (`source_class`, a declared
    downgrade, as `kept_class` names it), the removals the decision's `row` carries, no
    memory id, and in a mirror an owner other than the current record `target` stores
    that the list of its item does not admit kept as a name alone
    (`decision_review_rights.owner_for_write`). A record the blacklist refuses raises
    first, and one a field refuses before the version said just before it is touched. That
    version is closed at `said_at` first, over the version read, so the intervals never
    overlap; one that moved since its read refuses, writing nothing, and the caller reads
    the decision again. `payload` comes restated over `target` (`version_payload`)."""
    from server.memory.app.records import RecordChange, restamp_records, write_closed_record
    from server.memory.domain.decision_versions import (
        VersionStamp,
        place_between,
        stamp_of,
        start,
    )

    org, namespace, key = row.org, row.namespace, row.memory_key
    await check_version_blacklist(org, namespace, payload)
    if is_mirror_name(namespace):
        payload = await decision_review_rights.owner_for_write(org, namespace, payload, target)
    ident = (key, writer.agent, writer.user_id, writer.session_id)
    with own_write_reads():
        await ensure_kind_schema(org, namespace, KINDS[SCHEMA_NAME])
        held = await records.kind_record_history(org, namespace, SCHEMA_NAME, [ident])
        payload = {**payload, "revision": await _revision(org, namespace, key)}
        stamps = [stamp_of(r) for r in held if r.identity == ident[1:]]
        before, after = place_between(stamps, VersionStamp("", said_at, utc_now()))
        prior = next((r for r in held if before and r.record_id == before.record_id), None)

        async def close_prior() -> None:
            if prior is None:
                return
            closed = RecordChange(
                svc.parse_record_json(prior.record_json),
                read_version=prior.version,
                valid_to=to_naive_utc(said_at),
            )
            if not await restamp_records(
                org, namespace, SCHEMA_NAME, key, {prior.record_id: closed}
            ):
                raise PreconditionFailedError(
                    f"decision {key!r} changed while a version was placed in its history; "
                    "mine it again"
                )

        return await write_closed_record(
            MemoryRecordWriteInput(
                org=org,
                namespace=namespace,
                schema_name=SCHEMA_NAME,
                memory_key=key,
                agent=writer.agent,
                user_id=writer.user_id,
                session_id=writer.session_id,
                fields=svc.record_fields(payload),  # type: ignore[arg-type]
                valid_at=said_at,
                valid_to=start(after) if after else None,
                source_class=source_class,
            ),
            removals=row.reach_removed,
            before=close_prior,
        )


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


# The one evidence entry of a decision's edges, which carry no explanation, as a kind
# record's edges carry none: an edge names no class, so a copied decision's words there
# would be served unfenced on the memory at its other end, and an edge's text has no user
# to erase it by. The decision's text is read at its key.
_EDGE_EVIDENCE: Final = "decision.record"


def _edge_options(input: DecisionRecordInput) -> dict[str, Any]:
    """The confidence and run of a decision's edges: the call's."""
    return {
        "confidence": float(input.confidence) if input.confidence > 0 else 1.0,
        "run_id": named(input.run_id) or SENTINEL,
    }


async def _link_causes(input: DecisionRecordInput, key: str) -> int:
    """Write the `caused` and `influenced` edges into the decision; how many were written.
    A failed one is logged and skipped. No text of the decision on the edge
    (`_EDGE_EVIDENCE`)."""
    from server.memory.app.ops import handle_memory_link

    edges = 0
    for rel, keys in (("caused", input.caused_by), ("influenced", input.influenced_by)):
        for src in dict.fromkeys(k.strip() for k in keys if k and k.strip()):
            if src == key:
                continue
            link = edge_input(
                input.org,
                input.namespace,
                from_key=src,
                to_key=key,
                relation=rel,
                explanation="",
                evidence=[_EDGE_EVIDENCE],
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


def _key_of(input: DecisionRecordInput) -> str:
    """The decision's key, once the call is one that can be recorded: an undecided row
    supersedes nothing, and the category and scenario need a letter or digit to key on."""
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
    return decision_key(input.category, input.scenario)


async def handle_decision_record_op(input: DecisionRecordInput) -> DecisionRecordOutput:
    """decision.record over the wire: refused 422 `derived_from_mirror` when per-item reads
    attribute it (`labels.refuse_drawn_from_items`), since a decision is served to every
    reader of its namespace and rendered into pull requests, and its record lives beside
    its row in the namespace itself, where no item's list is checked; else recorded."""
    ctx = labels.WriteContext.current(input.org, input.namespace, "decision.record")
    await labels.refuse_drawn_from_items(ctx)
    return await handle_decision_record(input)


async def handle_decision_record(
    input: DecisionRecordInput,
    *,
    provenance: DecisionProvenance | None = None,
    entities: Sequence[str] = (),
    people: People | None = None,
    label: LabelSet | None = None,
    key: str | None = None,
    scope: Scope | None = None,
    origin_item: str = "",
    on_row: Callable[[Mapping[str, Any]], object] = lambda _row: None,
) -> DecisionRecordOutput:
    """Record a decision. The transport passes `input` alone, and the server works out how
    the answer came from the call (`record_provenance`) and how each people field it
    sends is known (`_people`); a handler that answers a question in process passes the
    `provenance` it proved. The decision extractor passes the `entities` its model read in
    the decision's quotes (`_write_decision`) and the `people` it checked against them,
    stored as given once every live server keeps them (none before): its decision maker is
    the one a quote names, never the extractor itself. A call under the extractor's own
    name, such as a body the extractor printed, stores no maker in its place. A handler
    that derived the decision from stored rows for no request passes the `label` it
    computed for them (`_write_decision`). The extractor passes the `key` it derived for
    the decision, its `scope` (a per-item document's list origin in the namespace's mirror)
    and, for a per-item decision, the item it was mined from (`origin_item`), and takes
    the memory row the write stored (`on_row`) for the audit row it writes itself; none is
    a wire field. A new per-item decision whose key the collection holds takes a
    disambiguated one, where a later record of it revises it (`recorded_key`); a decision
    of the whole collection, as every wire call's is, takes its key whatever a mirror
    holds."""
    scope = scope or scope_of(input.namespace)
    # superseded_prior needs only whether an active record exists; a revision of its claims
    # names the documents resting on it.
    key, prior = await _recorded_at(input, key, scope)
    depends_on = edge_keys(input.depends_on, key, field="depends_on")
    not_applied: list[str] = []
    if provenance is None:
        provenance, not_applied = await record_provenance(
            input.org, input.namespace, input.run_id, input.answered_via
        )
    # A mined decision's maker is the one its `people` name (`to_record`), never the caller.
    maker = ""
    if people is None:
        maker = provenance.decision_maker or input.decision_maker.strip() or input.agent
        if maker == MINING_PROCESS == input.agent:
            maker = ""  # the extractor is no person, so it never stands in for one
    made_at = _made_at(input.valid_at)
    kept = _kept_scope(prior)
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
        **_scope_fields(kept, scope, origin_item),
    }
    # Before anything is built from the record: the call set every field but those kept.
    payload = svc.restated(payload, sent=payload.keys() - kept.keys())
    hint = ""
    if people is None:
        # Before the people step, which can call a model: a value of a field that step
        # does not set ends the call here.
        svc.check_values({k: v for k, v in payload.items() if k not in _PEOPLE_KEYS})
        # The writer decided: the server proved the maker (an answer to a question, or one
        # in its person's session), or the maker is the calling agent or the writing
        # principal.
        maker_is_writer = bool(provenance.decision_maker) or maker in (input.agent, writer_actor())
        people, hint = await _people(input, payload, maker_is_writer=maker_is_writer)
    elif not await decision_gates.people_ready():
        # A live server would drop the people keys: none is stored, and no maker either.
        people = None
    if people is not None:
        payload |= to_record(people)
    prior_claims = claims_digest(prior) if prior is not None else ""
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
    written = await _record(input, key, payload, tags, entities, label, prior)
    on_row(written.row)
    # Decided before a step that can fail: the same call sent again finds these claims stored.
    revised = [key] if prior is not None and prior_claims != claims_digest(payload) else []
    failed = await link_structural(
        input.org,
        input.namespace,
        key,
        depends_on,
        "depends_on",
        op="decision.record",
        explanation=lambda _: "",
        evidence=[_EDGE_EVIDENCE],
        live=check.live,
        **_edge_options(input),
    )
    edges = await _link_causes(input, key)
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
    stored = read_people(written.fields, writer_agent=input.agent)
    (addresses,) = await decision_people_resolve.served_addresses(input.org, [stored])
    served = DecisionPeopleOut()
    served.set_people(stored, addresses)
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
                *([hint] if hint else []),
            ]
        ),
    )


async def _recorded_at(
    input: DecisionRecordInput, key: str | None, scope: Scope
) -> tuple[str, dict[str, Any] | None]:
    """The key the decision is recorded under and the active record there (None for a new
    decision): `key`, else the call's own (`_key_of`, which checks the call either way);
    with no active record there, the disambiguated one when a decision of the same scope
    stands under it or the collection's other store holds `key` (`recorded_key`)."""
    derived = _key_of(input)
    key = key or derived
    prior = await active_record(input.org, input.namespace, SCHEMA_NAME, key, ch=get_client())
    if prior is None:
        key, prior = await recorded_key(input.org, key, scope)
    return key, svc.parse_record_json(prior.record_json) if prior is not None else None


# The record keys the people step sets (`to_record`), judged once it has run.
_PEOPLE_KEYS: Final = frozenset(key for keys in FIELD_KEYS.values() for key in keys)


def _kept_scope(prior: Mapping[str, Any] | None) -> dict[str, str]:
    """The `scope` and `origin_item` the decision's active record `prior` names (None for
    a new decision): a decision keeps what it was first written with (`version_payload`),
    so a record written over it sets only the one `prior` names none of."""
    return {n: str(prior[n]) for n in ("scope", "origin_item") if prior and prior.get(n)}


def _scope_fields(kept: Mapping[str, str], scope: Scope, origin_item: str) -> dict[str, str | None]:
    """The record's `scope` and `origin_item`: those `kept` from the decision's active
    record (`_kept_scope`), else `scope`'s list origin and `origin_item`; None for none."""
    return {"scope": scope.value or None, "origin_item": origin_item or None, **kept}


_EVIDENCE_UNREAD = (
    "The evidence could not be checked, so no people field was stored as stated: send "
    "`evidence` again to have them checked."
)
_EVIDENCE_CALLS_OFF = (
    "The evidence was not checked: model calls are switched off for this org or the whole "
    "deployment, so no people field was stored as stated."
)


async def _people(
    input: DecisionRecordInput, payload: Mapping[str, Any], *, maker_is_writer: bool
) -> tuple[People | None, str]:
    """The people fields the decision records, each with the basis the server sets, and the
    `next` sentence for evidence that went unread ('' for none); None while a live server
    would drop them, when the call sends none (503 `rollout_incomplete` for one that sends
    `owner`, `due` or `evidence`). `payload` is the record before its people fields, its
    `decision_maker` the one stored, which is `self` when `maker_is_writer`. Before a model
    is sent the evidence, the record's fields with the owner pass the blacklist the row
    write applies, so a refused call pays for no model call; a person address is never
    sent, since no turn says one. A decision maker or owner the call sent is stored as
    sent, with the person keys of the person it names verifiably
    (`decision_people_resolve.identify_sent`, beside the model call); a `decision_maker`
    of '' stores none."""
    maker: str = payload["decision_maker"]
    owner = input.owner.strip()
    if not await decision_gates.people_ready():
        if owner or input.due is not None or input.evidence:
            raise machines.rollout_refusal()
        return None, ""
    person = is_primary_session(current_auth())
    # A decision maker not the writer is the one sent; the writer is `self` however sent.
    sent: dict[str, str | date] = {
        "decision_maker": "" if maker_is_writer else maker,
        "owner": owner,
    }
    if input.due is not None:
        sent["due"] = input.due
    asked = {name: value for name, value in sent.items() if value}
    quotable = {
        name: value
        for name, value in asked.items()
        if not (isinstance(value, str) and names_entity_address(value))
    }
    # The decision maker sent is not the one stored when the server proved another.
    named = [maker if maker == input.decision_maker.strip() else "", owner]
    verdicts = decision_evidence.EvidenceVerdicts()
    if input.evidence and quotable and not person:
        fields = svc.blacklist_fields({**payload, "owner": owner})
        await check_blacklist(input.org, input.namespace, "\n".join(fields))
        verdicts, refs = await asyncio.gather(
            decision_evidence.check(input.org, input.namespace, input.evidence, quotable),
            decision_people_resolve.identify_sent(input.org, named),
        )
    else:
        refs = await decision_people_resolve.identify_sent(input.org, named)

    def basis(field: str) -> Basis | None:
        return record_basis(
            field=field,
            sent=field in asked,
            person_session=person,
            supported=verdicts.supports(field),
            maker_is_writer=maker_is_writer,
        )

    people = People(
        decision_maker=(refs.get(maker) or PersonRef(maker[:NAME_CHARS])) if maker else None,
        decision_maker_basis=basis("decision_maker") if maker else None,
        owner=refs[owner] if owner else None,
        owner_basis=basis("owner"),
        due=input.due,
        due_basis=basis("due"),
    )
    hint = _EVIDENCE_CALLS_OFF if verdicts.calls_off else _EVIDENCE_UNREAD
    return people, hint if verdicts.unread else ""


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
    input: DecisionRecordInput,
    key: str,
    payload: dict[str, Any],
    tags: list[str],
    entities: Sequence[str],
    label: LabelSet | None,
    prior: Mapping[str, Any] | None,
) -> WrittenDecision:
    """The decision's row, with `entities` and `label`, and record, written over the
    active record `prior` (None for a new decision); their ids."""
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
        prior=prior,
        entities=entities,
        label=label,
    )


async def handle_decision_precedents(input: DecisionPrecedentsInput) -> DecisionPrecedentsOutput:
    """The decisions of `namespace` and of each readable namespace `namespaces` names most
    like the query, searched side by side and merged by similarity; a tie keeps the
    namespace order, then each search's rank. The decision filters (`owner`,
    `decision_maker`, `origin`, `since`, `until`) apply inside each search, before its
    `top_k`, and once more on the decisions it found. AuthInsufficientError for the first
    named namespace the caller may not read. A `page` serves the precedents a reply budget
    cut from an earlier answer, with no search (`_precedents_page`). Each namespace's
    per-item decisions join its own, searched in its mirror and served only when the list
    of the item each governs from admits the caller (`_admitted_precedents`), before the
    `top_k`, noted as read from that item once the answer is cut (`_note_served`) and
    recorded in no exposure row; a page serves none of them, as a later call of the same
    search does. A call that names a person (`owner`, `decision_maker`) withholds its store
    parts (`request_work.withhold_store_parts`), a page of it too."""
    if names_person(input):
        # A read that names a person reports no store figures.
        request_work.withhold_store_parts()
    decision_filter = await resolve_filters(input.org, input)
    if input.page:
        return await _precedents_page(input, decision_filter)
    names = await readable_namespaces(input.org, input.namespace, input.namespaces)
    if len(names) > 1:
        note_budget_shape("namespaces")
    # Under the Postgres authority every namespace's search counts on one scan slot claim.
    # A failed search of a namespace cancels the per-item read.
    with scan_slots.counting(input.org):
        found, admitted = await read_beside(
            asyncio.gather(*(_precedents_in(input, ns, decision_filter) for ns in names)),
            _admitted_precedents(input, names, decision_filter),
            name="decision.precedents.item_decisions.cleanup",
        )
    ranked = sorted(
        [*(r for rs, _ in found for r in rs), *(r for item in admitted for r in item.rows)],
        key=lambda r: -r[0].similarity,
    )[: input.top_k]
    _note_served(admitted, ranked)
    out = DecisionPrecedentsOutput(
        precedents=[row for row, _ in ranked], embedding_model=found[0][1]
    )
    out._hits = [hit for _, hit in ranked]
    return out


class _ItemPrecedents(NamedTuple):
    """A namespace's per-item precedents the caller is admitted to, each with its hit, and
    the admission that judged them, which names the item each governs from
    (`_note_served`)."""

    rows: list[tuple[DecisionRow, Any]]
    admission: decision_mirror.Admission


def _note_served(
    admitted: Sequence[_ItemPrecedents], served: Sequence[tuple[DecisionRow, Any]]
) -> None:
    """Note each per-item precedent of `admitted` the answer `served` holds, and no other,
    since one the cut left out was never seen, as read from the item it governs from
    (`decision_mirror.Admission.note_served`), so what the reader writes from it reaches
    only the people that item's list admits. None is recorded in an exposure row: the
    namespace's admins read the ledger's counts, and the item's list may leave them out. A
    namespace and a key name one decision across the namespace and its mirror
    (`decision_scope_keys.recorded_key`)."""
    kept = {(row.namespace, row.memory_key) for row, _hit in served}
    for item in admitted:
        item.admission.note_served(
            row.memory_key for row, _hit in item.rows if (row.namespace, row.memory_key) in kept
        )


def _precedent_search(
    input: DecisionPrecedentsInput,
    namespace: str,
    top_k: int,
    decision_filter: DecisionFilter | None,
) -> MemorySearchInput:
    """The memory search for the precedents of one namespace: its decisions, of the
    input's category when it names one, that pass `decision_filter`: its window as the
    search's own `since` and `until`, its people and origin as the search's decision
    filter, so the search's `top_k` counts the decisions that pass."""
    tags = [_category_tag(input.category)] if input.category.strip() else []
    search = MemorySearchInput(
        org=input.org,
        namespace=namespace,
        agent=input.agent or "*",
        query=input.query,
        top_k=top_k,
        memory_type="decision",
        tags=tags,
        namespace_scope="this",
        auto_touch=False,
        since=input.since,
        until=input.until,
    )
    search._decision_filter = decision_filter
    return search


def _searched(input: DecisionPrecedentsInput) -> int:
    """How many decisions a search reads for `top_k` precedents: room for records without
    an outcome."""
    return max(input.top_k * 2, 10)


async def _precedents_in(
    input: DecisionPrecedentsInput, namespace: str, decision_filter: DecisionFilter | None
) -> tuple[list[tuple[DecisionRow, Any]], str]:
    """The `top_k` precedents of one namespace that pass `decision_filter`, most similar
    first, each with the search hit it was read from, and the embedder its search used."""
    from server.memory.app.search import handle_memory_search
    from server.memory.app.search.scoring import one_per_key, per_key_fetch

    want = _searched(input)
    res = await handle_memory_search(
        _precedent_search(input, namespace, per_key_fetch(want), decision_filter)
    )
    best = one_per_key(res.results, namespace, want)
    for hit in best:
        # A page reads each parked hit again in the namespace it names.
        hit.namespace = getattr(hit, "namespace", "") or namespace
    rows = await _precedent_rows(input, namespace, best, input.top_k, decision_filter)
    return rows, res.embedding_model


async def _admitted_precedents(
    input: DecisionPrecedentsInput, names: Sequence[str], decision_filter: DecisionFilter | None
) -> list[_ItemPrecedents]:
    """The per-item precedents of each of `names` the caller is admitted to, searched in
    its one live mirror (`decision_mirror.item_mirrors`) for a request that may be served a
    mirrored copy (`_item_precedents`); none when any of their reads fails, noted
    `item_decisions_dropped`, so the namespaces' own precedents are served alone."""
    per_item = [ns for ns in names if source_access.serves_copies([ns])]
    try:
        held = await decision_mirror.item_mirrors(input.org, per_item)
        found = await gather_or_cancel(
            *(_item_precedents(input, ns, m, decision_filter) for ns, m in held.items())
        )
    except Exception as e:  # noqa: BLE001 — an additive leg never fails the caller
        degradations.partial("decision.precedents", decision_mirror.DROPPED, e)
        return []
    return list(found)


async def _item_precedents(
    input: DecisionPrecedentsInput,
    collection: str,
    mirror: str,
    decision_filter: DecisionFilter | None,
) -> _ItemPrecedents:
    """The `top_k` per-item precedents of `collection`, held in its `mirror`, that pass
    `decision_filter`, each with its hit: the first the mirror ranks that the caller is
    admitted to, admitted before the limit (`decision_mirror.first_admitted`) and read from
    the records their admission read, each served under the collection's name with
    `access: per_item`, and its outcome quote only when said in the item it governs from,
    whose copy the admission checked. The mirror's search is merged into this read, so it
    writes no trace or exposure row naming the decisions it ranked that the caller may not
    read; those the answer serves are noted as read from their items through the admission
    answered with them, once the answer is cut (`_note_served`)."""
    from server.memory.app.search import handle_memory_search
    from server.memory.app.search.scoring import one_per_key, per_key_fetch

    async def rank(pool: int) -> list[Any]:
        search = _precedent_search(input, mirror, per_key_fetch(pool), decision_filter)
        search._merged_into_parent, search._kept_hits = True, input.top_k
        res = await handle_memory_search(search)
        # A supplemental hit can still be private. It must not suppress the warning.
        if res._looked.failed:
            degradations.partial("decision.precedents", decision_mirror.DROPPED, "vector_leg_empty")
        return one_per_key(res.results, mirror, pool)

    admission = decision_mirror.Admission(input.org, collection, mirror)
    best = await decision_mirror.first_admitted(admission, rank, _searched(input))
    governed = {h.memory_key: (mirror, admission.item(h.memory_key)) for h in best}
    for hit in best:
        hit.namespace = collection  # a page reads it again there, and finds none
    rows = await _precedent_rows(
        input,
        mirror,
        best,
        input.top_k,
        decision_filter,
        records=_records_by_key(admission.records(governed)),
        quoted_in=governed,
    )
    for row, _hit in rows:
        row.namespace, row.access = collection, decision_mirror.PER_ITEM
    return _ItemPrecedents(rows, admission)


async def _precedent_rows(
    input: DecisionPrecedentsInput,
    namespace: str,
    hits: Sequence[Any],
    limit: int,
    decision_filter: DecisionFilter | None,
    *,
    records: Mapping[str, dict[str, Any]] | None = None,
    quoted_in: Mapping[str, tuple[str, str]] | None = None,
) -> list[tuple[DecisionRow, Any]]:
    """The precedents of `namespace` the search `hits` name, in their order, at most
    `limit`, each with its hit: an active record (with a known outcome under
    `with_outcome_only`) whose writer's row is live and passes `decision_filter`, judged
    on the heads as read (`_passing`), since a search leg may add a row its statements did
    not filter. The trust read, with its links, is made for those served alone. `records`
    holds the hits' active records when the caller read them (`_records_by_key`), and
    `quoted_in` the one document each row's quote may be served from (`_decision_rows`).
    In a mirror, under the `owner` filter, a decision whose owner a read serves as a name
    alone is left out."""
    by_key = {h.memory_key: h for h in hits}
    sims = {key: float(getattr(h, "similarity", 0.0) or 0.0) for key, h in by_key.items()}
    if records is None:
        records = await _decision_records(get_client(), input.org, namespace, list(sims))
    kept = {
        key: records[key]
        for key in sims
        if key in records and (records[key].get("realized_outcome") or not input.with_outcome_only)
    }
    if input.owner is not None and is_mirror_name(namespace):
        # An owner a read serves as a name alone is no owner the filter finds.
        refused = await decision_review_rights.owners_unserved(input.org, namespace, kept)
        kept = {key: record for key, record in kept.items() if key not in refused}
    heads = await writer_heads(input.org, namespace, kept)
    if decision_filter is not None:
        heads = await _passing(input.org, namespace, decision_filter, heads)
    # A record whose writer's row is gone is no precedent to act on.
    served = [key for key in kept if key in heads][:limit]
    rows = await _decision_rows(
        input.org, namespace, {k: kept[k] for k in served}, sims, heads, quoted_in=quoted_in
    )
    return [(rows[key], by_key[key]) for key in served if key in rows]


async def _precedents_page(
    input: DecisionPrecedentsInput, decision_filter: DecisionFilter | None
) -> DecisionPrecedentsOutput:
    """The precedents of the page `input.page` names, which a reply budget's cut parked:
    each parked hit the caller reads now (`search_pages.read_op_page`) read again as a
    precedent of the namespace it names that passes `decision_filter`, in parked order,
    with no search. A hit of a named namespace is read while the caller still reads that
    namespace, as the first call read it (`readable_subset`), not only one of the memory
    fan-out. An unknown or expired page answers none, and says so in `degraded`."""
    from server.auth.fanout import named_scope
    from server.memory.app import search_pages

    names = None
    if input.namespaces:
        names = await readable_subset(input.org, input.namespace, input.namespaces)
    with named_scope(input.org, names):
        page = await search_pages.read_op_page(
            "decision.precedents",
            input.org,
            input.namespace,
            input.page,
            _precedent_search(input, input.namespace, input.top_k, decision_filter),
        )
    if page is None:
        search_pages.note_page_expired("decision.precedents")
        return DecisionPrecedentsOutput(precedents=[])
    by_namespace: dict[str, list[Any]] = {}
    for hit in page.hits:
        by_namespace.setdefault(hit.namespace or input.namespace, []).append(hit)
    read = await asyncio.gather(
        *(
            _precedent_rows(input, ns, hits, len(hits), decision_filter)
            for ns, hits in by_namespace.items()
        )
    )
    found = {
        (ns, hit.memory_key): (row, hit)
        for ns, rows in zip(by_namespace, read, strict=True)
        for row, hit in rows
    }
    served = [
        found[place]
        for hit in page.hits
        if (place := (hit.namespace or input.namespace, hit.memory_key)) in found
    ]
    out = DecisionPrecedentsOutput(precedents=[row for row, _ in served])
    out._hits = [hit for _, hit in served]
    out._page_notes = page.notes
    return out


async def _passing(
    org: str, namespace: str, f: DecisionFilter, heads: Mapping[str, MemoryRow]
) -> dict[str, MemoryRow]:
    """The heads among `heads` that pass `f`, judged on the rows as read: their tags,
    dates and sensitivity here, and for an origin the edges of the extractor's among them,
    read in one statement. A head of any other writer has no edge, so it reads as
    `recorded`. A head that reads `high` passes no person filter."""
    from server.memory.app.decision_trust import is_mined

    mined = [k for k, h in heads.items() if is_mined(h)]
    of_origin = (
        await decision_sources.keys_of_origin(org, namespace, mined, f.origin)
        if f.origin and mined
        else set()
    )
    return {
        k: h
        for k, h in heads.items()
        if passes(
            f,
            h.valid_at or h.created_at,
            k in of_origin,
            h.tags or (),
            high=h.sensitivity == "high",
        )
    }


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
    """The writer's record with the outcome applied, as the version restates it
    (`svc.restated`): the realized outcome and a verdict sent are the caller's, and any
    other value the record stores that its field refuses is left out, before the row's
    tags are built from it."""
    held = svc.parse_record_json(writer.record_json)
    sent: dict[str, Any] = {"realized_outcome": input.realized_outcome.strip()}
    if input.success is not None:
        sent["success"] = input.success
    payload = {**held, **sent, "made_at": writer.created_at.isoformat()}
    return svc.restated(payload, sent=sent)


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
    reviewed_head: tuple[str, int] | None = None,
    valid_at: datetime | None = None,
    own_class: DeclaredSourceClass | None = None,
) -> WrittenDecision:
    """Write `payload` as a new version of the decision `row`, under the identity of its
    live record `writer`, committed only over the hash `if_match_sha256` of `row` and,
    when given, the id and version `reviewed_head`.
    When the decision took effect (a mined meeting decision: when it was said) stays
    unless `valid_at` names another time, and so do its files, source and pin: the record
    holds none of them, so a rewrite of its text cannot swap them. decision.outcome, and
    a reviewer's correction and accepted revision (decision.review), write through it,
    each with a `payload` it restated where it composed it (`svc.restated`).
    Returns what it wrote, a pending publication included. A record retired or replaced
    since `writer` was read, found before the row write or the record write, refuses with
    NoActiveDecisionError or DecisionChangedError; memory.set's hash check or fence, or a
    row found deleted once the record is written, refuses with HTTPException 409
    PRECONDITION_FAILED. Each caller answers them in its own terms.

    The row keeps its names but those the rewrite takes out of the record's text
    (`svc.kept_names`). A rewrite leaves the decision's quotes alone, so a name only a
    quote writes, such as a speaker's, stays; with none sent, the new text would store
    none and the entity extractor would tag it from the statement alone.

    The version keeps text of `writer`'s record, so it stores the stricter of the row's
    class and that record's (`kept_class`): the copied class the decision is read by,
    `imported` for a row that stores no class or one Loom does not know, else `derived`
    when either is a model's inference. A record that stores no class is read by the row
    alone. A rewrite that writes a source's statement (an accepted revision) names the
    class that statement declared as `own_class`, and the version stores the strictest
    of the three, as a version the statement writes itself does (`write_version`)."""
    held = svc.parse_record_json(writer.record_json)
    before = svc.label_fields(held)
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
        source_class=kept_class(own_class, row, writer),
        source_resource_id=row.source_resource_id,
        if_match_sha256=if_match_sha256,
        reviewed_head=reviewed_head,
        carried_pin=await app_provenance.carried_pin(row),
        revises=writer,
        prior=held,
        entities=svc.kept_names(row.entities, before, svc.label_fields(payload)),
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
    # The outcome is served with its decision to every reader of the namespace.
    ctx = labels.WriteContext.current(input.org, input.namespace, "decision.outcome")
    await labels.refuse_drawn_from_items(ctx)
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
        # check, a pin of the row since the read, or a row found deleted once its record was
        # written; the lease's busy PreconditionFailedError passes, and so does the refusal
        # another identity's pin gives.
        detail: dict[str, Any] = e.detail if isinstance(e.detail, dict) else {}
        repinned = (
            detail.get("code") == "PINNED_CONFLICT"
            and detail.get("pinned_blocker_id") == row.memory_id
        )
        if not repinned and detail.get("code") != "PRECONDITION_FAILED":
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
    await decision_lineage_links.after_rewrite(
        input.org,
        input.namespace,
        input.memory_key,
        (writer.agent, writer.user_id, writer.session_id),
    )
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
