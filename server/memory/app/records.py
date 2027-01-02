"""Schema-grounded memory-record handlers — memory_schema.* + memory.record.*."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import math
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple

from fastapi import HTTPException
from pydantic import ValidationError as PydanticValidationError

from server.auth import reach
from server.core import audit_label, label_scope, pg, pg_lease, request_work
from server.core.ch import (
    caller_shaped,
    decision_reads,
    get_client,
    own_write_reads,
    uncounted_in_request,
)
from server.core.datetimes import naive_utc_now, utc_now
from server.core.errors import (
    AuthInsufficientError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.ifc import copied_class
from server.core.listed_names import quoted_name
from server.core.naming import SENTINEL, target_of
from server.core.past_time import resolve_instants
from server.knowledge.app import coverage_tally
from server.knowledge.domain.findings import loads_link
from server.memory.api.models_records import (
    MemoryRecordConflictRow,
    MemoryRecordConflictsInput,
    MemoryRecordConflictsOutput,
    MemoryRecordHistoryInput,
    MemoryRecordHistoryOutput,
    MemoryRecordQueryInput,
    MemoryRecordQueryOutput,
    MemoryRecordRow,
    MemoryRecordWriteInput,
    MemoryRecordWriteOutput,
    MemorySchemaDecisionInput,
    MemorySchemaDecisionOutput,
    MemorySchemaListInput,
    MemorySchemaListOutput,
    MemorySchemaRegisterInput,
    MemorySchemaRegisterOutput,
    MemorySchemaSummary,
    RecordFieldInput,
    SchemaFieldInput,
    SchemaFieldOutput,
    SchemaLinkInput,
)
from server.memory.app import labels, past_time, record_publish
from server.memory.app.decisions import parse_record_json
from server.memory.app.past_time_records import query_at
from server.memory.app.read_coverage import present_read_coverage
from server.memory.app.record_admission import admit_record_read
from server.memory.domain import decision_schema, record_constraints
from server.memory.domain.decision_people import served_conflicts, served_record
from server.memory.domain.labels import LabelSet, Pair, column, labelled, row_label
from server.memory.domain.lineage import EXTRACTOR_WRITER
from server.memory.domain.provenance import fenced_class, source_class_for, strictest_of
from server.memory.domain.record_kinds import (
    ASSESSED_FIELDS,
    ASSESSMENT,
    KINDS,
    NON_DECISION_KINDS,
    STATED_FIELDS,
    ends_at_valid_to,
    writer_assessment,
)
from server.memory.domain.record_values import (
    FIELD_RE,
    _check_record_fields,
    coerce_record_value,
    same_value,
)
from server.memory.domain.temporal_sql import past_end
from server.memory.store import (
    ActiveRecord,
    high_identity_keys,
    key_write_lock,
    label_heads_by_identity_keys,
    next_version,
    pg_records,
    record_query,
    record_rewrites,
    record_schemas,
    supersede_active_record,
)
from server.memory.store import records as record_store
from server.memory.store.record_query import _build_record_query, active_record_tally
from server.observability import audit
from server.observability.otel import traced

if TYPE_CHECKING:
    from server.knowledge.app.findings import Finding

log = logging.getLogger(__name__)

_FIELD_TYPES = {"string", "number", "integer", "boolean"}

MEMORY_RECORD_WRITE: Final = "memory.record.write"
# A record is stored in its namespace, never in a derived shadow, and every reader there is
# served it (`_write_label`).
RECORD_LABEL_TEXT: Final = (
    "A record is stored in its namespace and served to every reader there, and this "
    "write's label names namespaces or a person that not every reader of it reads: "
    "{names}. Nothing was written. Save the content with memory.set, which serves it only "
    "to the readers its label admits, or write the record from a run that read none of them."
)
# Under the Postgres authority a record is read as its writer's memory row at the key
# (`_refuse_unheld_removals`).
RECORD_REMOVALS_TEXT: Final = (
    "A record is read with its writer's memory row at its key, and this write's label "
    "carries the removal of namespaces that row does not carry: {names}. Nothing was "
    "written. Save the content with memory.set, or write the record from a run that read "
    "none of them."
)
# Record text drawn from per-item reads (`labels.refuse_drawn_from_items`).
RECORD_FROM_ITEMS_TEXT: Final = (
    "This record draws on restricted documents this writer read, each served through its "
    "own access list, and a record is served to every reader of its namespace; nothing was "
    "written. Save it with memory.set, which serves it only to readers those documents "
    "admit, or send it from a run that read none once this writer's reads of them have left "
    "labels_token_run_window_s."
)


def _validate_schema_fields(fields: list[SchemaFieldInput]) -> None:
    seen: set[str] = set()
    for field in fields:
        if not FIELD_RE.fullmatch(field.name):
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "BAD_FIELD_NAME",
                    "message": f"invalid field name {quoted_name(field.name)}",
                },
            )
        if field.name in seen:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "DUPLICATE_FIELD",
                    "message": f"duplicate field {field.name!r}",
                },
            )
        seen.add(field.name)
        if field.enum_values and field.type != "string":
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "BAD_ENUM_FIELD",
                    "message": "enum_values are supported only for string fields",
                },
            )
        reason = record_constraints.validate_shape(
            field.name, field.type, record_constraints.from_field(field)
        )
        if reason:
            raise HTTPException(
                status_code=400,
                detail={"code": "BAD_CONSTRAINT", "message": reason, "field": field.name},
            )


async def _schema_by_name(org: str, namespace: str, name: str) -> dict[str, Any] | None:
    return await record_schemas.by_name(org, namespace, name)


async def _schema_fields(org: str, namespace: str, schema: dict[str, Any]) -> list[dict[str, Any]]:
    """The fields of `schema`, a row `_schema_by_name` returned."""
    return await record_schemas.fields(org, namespace, schema)


def _stamped_author(body_value: str) -> str:
    """Who wrote the schema: the writing principal as `writer_actor` stamps
    every memory row (`human:` / `process:` + subject). The body's value
    counts only with no principal and no pipeline stage to stamp."""
    from server.memory.app.provenance import writer_actor

    return writer_actor(fallback=body_value)


async def schema_row(org: str, namespace: str, name: str) -> dict[str, Any] | None:
    """The name's schema unless tombstoned, with its status and its declared link
    (`link_json`), from whichever store holds record schemas."""
    return await _schema_by_name(org, namespace, name)


class RecordHead(NamedTuple):
    """A key's newest active record in its namespace, with its writer and removal entries,
    as a finding reads it."""

    namespace: str
    schema_name: str
    memory_key: str
    record_id: str
    agent: str
    user_id: str
    session_id: str
    record_json: str
    # The class the record stores; '' for one written before records stored a class.
    source_class: str = ""
    # The removal entries a read judges the record by, which a link it asserts carries.
    reach_removed: tuple[str, ...] = ()


async def target_records(
    org: str, refs: Collection[tuple[str, str, str]], *, for_write: bool = False
) -> dict[tuple[str, str, str], RecordHead]:
    """The newest active record of each (namespace, schema_name, memory_key) of `refs`
    that the namespace itself holds and the request's label scope admits, with its writer,
    from whichever store holds record heads (`record_store.scoped_record_rows`). A key
    with none is absent, and so is one whose record the scope hides, whose record is past
    its end (`record_kinds.current_record_sql`), or that only the namespace's derived
    shadow holds. With `for_write`, the namespaces' own records whatever the request's
    label scope hides or their `valid_to`."""
    return {
        (r["namespace"], r["schema_name"], r["memory_key"]): RecordHead(
            r["namespace"],
            r["schema_name"],
            r["memory_key"],
            r["rid"],
            r["identity_agent"],
            r["user_id"],
            r["session_id"],
            r["record_json"],
            str(r.get("source_class") or ""),
            tuple(str(e) for e in r.get("reach_removed") or ()),
        )
        for r in await record_store.scoped_record_rows(org, refs, for_write=for_write)
    }


async def handle_memory_schema_register(
    input: MemorySchemaRegisterInput,
) -> MemorySchemaRegisterOutput:
    schema, field_rows = await _schema_rows(input)
    await record_schemas.register(schema, field_rows)
    return _registered(input, schema)


async def _link_json(input: MemorySchemaRegisterInput) -> str:
    """The stored form of the schema's declared link, its title field chosen; '' for none.
    The link is checked (422), then that every live replica stores it (503); the caller
    checks the fields first (`_validate_schema_fields`)."""
    if input.link is None:
        return ""
    # Imported here: the findings module reads record heads and schemas through this one.
    from server.knowledge.app import findings

    link = await findings.check_link(
        input.org, input.namespace, input.name, input.link, input.fields
    )
    return link.json()


async def _schema_rows(input: MemorySchemaRegisterInput) -> record_schemas.SchemaRows:
    """The schema's `loom.memory_schemas` row under a new schema id, with its declared link
    (`_link_json`), and its field rows; 400 on a field it cannot have. The fields are
    checked on a worker thread, before the link: the patterns of one declaration can take
    seconds to compile, and the event loop serves other requests between two of them."""
    await asyncio.to_thread(_validate_schema_fields, input.fields)
    link_json = await _link_json(input)
    now = naive_utc_now()
    schema_id = str(uuid.uuid4())
    version = next_version()
    schema = {
        "schema_id": schema_id,
        "org": input.org,
        "namespace": input.namespace,
        "name": input.name,
        "description": input.description,
        "status": input.status,
        "link_json": link_json,
        "version": version,
        "created_at": now,
        "created_by": _stamped_author(input.created_by),
        "tombstoned_at": None,
    }
    fields = _field_rows(
        input.org, input.namespace, schema_id, input.fields, version=version, now=now
    )
    return schema, fields


def _registered(
    input: MemorySchemaRegisterInput, schema: dict[str, Any]
) -> MemorySchemaRegisterOutput:
    return MemorySchemaRegisterOutput(
        schema_id=str(schema["schema_id"]),
        name=input.name,
        field_count=len(input.fields),
        status=str(schema["status"]),
    )


def _field_rows(
    org: str,
    namespace: str,
    schema_id: str,
    fields: list[SchemaFieldInput],
    *,
    version: int,
    now: datetime,
) -> list[dict[str, Any]]:
    """One `loom.memory_schema_fields` row per field of the schema `schema_id`."""
    return [
        {
            "org": org,
            "namespace": namespace,
            "schema_id": schema_id,
            "field_name": field.name,
            "field_type": field.type,
            "required": field.required,
            "identity": field.identity,
            "enum_values": list(field.enum_values),
            "constraints": record_constraints.dumps(record_constraints.from_field(field)),
            "description": field.description,
            "version": version,
            "created_at": now,
            "tombstoned_at": None,
        }
        for field in fields
    ]


async def add_schema_fields(
    org: str, namespace: str, schema: dict[str, Any], fields: list[SchemaFieldInput]
) -> int:
    """Add `fields` to `schema`, a row `_schema_by_name` returned; how many were written.
    A schema in use only gains optional fields, since a writer of a build that predates
    them leaves them out: ValueError for a required or identity field. Two concurrent calls
    keep both: ClickHouse folds a field name written twice, and Postgres appends under the
    schema row's lock."""
    refused = [f.name for f in fields if f.required or f.identity]
    if refused:
        raise ValueError(f"a schema in use gains optional fields only: {refused}")
    if not fields:
        return 0
    schema_id = str(schema["schema_id"])
    rows = _field_rows(
        org, namespace, schema_id, fields, version=next_version(), now=naive_utc_now()
    )
    return await record_schemas.add_fields(org, namespace, schema, rows)


async def handle_memory_schema_list(
    input: MemorySchemaListInput,
) -> MemorySchemaListOutput:
    """List a namespace's record schemas, active ones only unless `include_proposed`."""

    rows = await record_schemas.namespace_schemas(
        input.org, input.namespace, include_proposed=input.include_proposed, limit=input.limit
    )
    schemas: list[MemorySchemaSummary] = []
    for row in rows:
        schemas.append(
            MemorySchemaSummary(
                schema_id=str(row["schema_id"]),
                name=str(row["name"]),
                description=str(row.get("description") or ""),
                status=str(row.get("status") or "active"),
                fields=[
                    SchemaFieldOutput(
                        name=str(f["field_name"]),
                        type=str(f["field_type"]),
                        required=bool(f.get("required")),
                        identity=bool(f.get("identity")),
                        enum_values=list(f.get("enum_values") or []),
                        constraints=record_constraints.loads(f.get("constraints")),
                        description=str(f.get("description") or ""),
                    )
                    for f in row["fields"]
                ],
                link=_link_view(str(row.get("link_json") or "")),
            )
        )
    return MemorySchemaListOutput(schemas=schemas)


def _link_view(link_json: str) -> SchemaLinkInput | None:
    """A stored link as `memory_schema.list` serves it; None for none, or for one this
    build cannot read or whose names exceed this build's bounds."""
    link = loads_link(link_json)
    if link is None:
        return None
    try:
        return SchemaLinkInput(
            relation=link.relation,
            address_field=link.address_field,
            title_field=link.title_field or None,
        )
    except PydanticValidationError:
        return None


async def handle_memory_schema_propose(
    input: MemorySchemaRegisterInput,
) -> MemorySchemaRegisterOutput:
    """Register a record schema as `proposed`, for an admin to approve or reject.

    memory_schemas is keyed by (org, namespace, name) under ReplacingMergeTree(version),
    so a proposal under the name of an active schema would replace it: a writer's
    proposal would demote an admin-registered schema (record writes then answer
    SCHEMA_NOT_FOUND) and approving it would activate the writer's fields. Refused (409);
    an admin changes an active schema with memory_schema.register."""
    proposal = input.model_copy(update={"status": "proposed"})
    written = await record_schemas.propose(
        input.org, input.namespace, input.name, lambda: _schema_rows(proposal)
    )
    if written is None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "SCHEMA_ACTIVE",
                "message": (
                    f"record schema {quoted_name(input.name)} is active in "
                    f"{quoted_name(input.namespace)}; propose under another name, or ask an "
                    "admin to register the change"
                ),
            },
        )
    return _registered(proposal, written[0])


async def handle_memory_schema_approve(
    input: MemorySchemaDecisionInput,
) -> MemorySchemaDecisionOutput:
    """Approve (make active) or reject a proposed record schema."""

    status = "active" if input.decision == "approve" else "rejected"
    updated = await record_schemas.approve(
        input.org,
        input.namespace,
        input.name,
        status=status,
        version=next_version(),
        created_by=_stamped_author(input.reviewed_by),
        now=naive_utc_now(),
    )
    if not updated:
        return MemorySchemaDecisionOutput(name=input.name, status="", updated=False)
    return MemorySchemaDecisionOutput(name=input.name, status=status, updated=True)


def _own(input: MemoryRecordWriteInput) -> tuple[str, str, str] | None:
    """The writer whose records alone a write reads and supersedes: the caller, for a
    requirement, hypothesis or experiment record, each its writer's own. None for any other
    schema, a decision's included, which keeps one record a key."""
    if input.schema_name not in NON_DECISION_KINDS:
        return None
    return (input.agent, input.user_id, input.session_id)


@dataclass(frozen=True)
class _RecordFold:
    """What folding an incoming record onto the key's active record produced."""

    record_json: dict[str, Any]
    fold_out: dict[str, Any]
    superseded_id: str
    conflict_rows: list[dict[str, Any]]
    filled_fields: list[str]
    # The class the record written stores: its writer's (`_record_class`), or the strictest
    # of its writer's and the superseded record's when the fold keeps values of that record
    # (`provenance.strictest_of`).
    source_class: str
    # The class of the text `fold_out` and the conflict rows hold, which quote both
    # records: the strictest of the two classes, the writer's when nothing was superseded.
    fold_class: str
    # The superseded record's fields; None when there was none.
    prior_json: dict[str, Any] | None = None
    # Whether the record written keeps values of the superseded one: a field it left
    # empty, or a list it unions.
    kept_prior: bool = False
    # How many fields the write states (`_stated`), where the superseded record is its
    # writer's own and that writer's memory row at the key is `high` in any version:
    # the field count it answers, which counts no field kept from that record. None where
    # the write answers the rows it wrote.
    stated: int | None = None


def _record_key(
    input: MemoryRecordWriteInput, field_defs: list[dict[str, Any]]
) -> tuple[str, Literal["caller", "identity", "anonymous"]]:
    """The record's logical key and where it came from."""
    # Logical key: the caller's, else derived from the schema's identity fields. An identity
    # field without a concrete value is a rejection, never a repair: an invented key would
    # match nothing later.
    memory_key = input.memory_key
    key_source: Literal["caller", "identity", "anonymous"] = "caller" if memory_key else "anonymous"
    identity_names = [str(f["field_name"]) for f in field_defs if bool(f.get("identity"))]
    if not memory_key and identity_names:
        from server.memory.domain.record_identity import canonical_record_key, canonical_value

        # A value that canonicalises to "" (for a non-name field: punctuation, symbols or
        # marks alone) has nothing to key on.
        missing_identity = [
            n
            for n in identity_names
            if n not in input.fields
            or input.fields[n].state != "value"
            or not canonical_value(n, input.fields[n].value)
        ]
        if missing_identity:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "MISSING_IDENTITY_FIELD",
                    "message": (
                        f"identity fields need a concrete value for "
                        f"{quoted_name(input.schema_name)}: {missing_identity}"
                    ),
                    "fields": missing_identity,
                },
            )
        memory_key = canonical_record_key(
            input.schema_name, {n: input.fields[n].value for n in identity_names}
        )
        key_source = "identity"
    return memory_key, key_source


def _keeping_stated(
    input: MemoryRecordWriteInput, prior: ActiveRecord, field_map: dict[str, dict[str, Any]]
) -> MemoryRecordWriteInput:
    """`input` with the status its writer stated in `prior` when it names none: only
    `hypothesis.record` states one, and a revision through either op keeps it. The stated
    time is the one a status read takes (`record_kinds.writer_assessment`), so keeping it
    never moves it later."""
    if not input.fields.keys().isdisjoint(STATED_FIELDS):
        return input
    told = writer_assessment(prior.record_json, prior.created_at)
    if told is None:
        return input
    kept = {"stated_status": told.outcome, "stated_at": told.at.isoformat(), "stated_by": told.by}
    # A schema registered by hand under the name may lack a field the prior record holds.
    fields = {n: RecordFieldInput(value=v) for n, v in kept.items() if v and n in field_map}
    return input.model_copy(update={"fields": {**input.fields, **fields}})


def _with_assessment(
    input: MemoryRecordWriteInput, prior: ActiveRecord | None
) -> MemoryRecordWriteInput:
    """`input`, an experiment record, with its assessment id: the one its writer's active
    record (`prior`) holds while the result and evidence references are unchanged, else a
    new one. The evidence edges `experiment.record` writes name it, so they tell which
    result they assert without holding it."""
    try:
        before = json.loads(prior.record_json or "{}") if prior else {}
    except json.JSONDecodeError:
        before = {}
    given = {name: input.fields.get(name) for name in ASSESSED_FIELDS}
    unchanged = all(
        ((f.value if f else None) or "") == (before.get(name) or "") for name, f in given.items()
    )
    kept = before.get(ASSESSMENT) if unchanged else None
    assessed = RecordFieldInput(value=kept or uuid.uuid4().hex)
    return input.model_copy(update={"fields": {**input.fields, ASSESSMENT: assessed}})


def _record_class(input: MemoryRecordWriteInput) -> str:
    """The class a record of `input` stores, as memory.set decides a row's: the downgrade
    its writer declared, else `asserted`."""
    return source_class_for(default="asserted", requested=input.source_class)


def _fold_onto_active_record(
    input: MemoryRecordWriteInput,
    memory_key: str,
    prior_row: ActiveRecord | None,
    record_json: dict[str, Any],
    *,
    record_id: str,
    version: int,
    now: datetime,
    label: Mapping[str, Any] | None = None,
    restated: bool = False,
    stated: int | None = None,
) -> _RecordFold:
    """Field-level fold onto `prior_row`, the active record for this key: an empty incoming
    field keeps the survivor's value, spelling variants are agreement, lists union, and a
    real disagreement is recorded with both values before the incoming one wins. A record
    of a kind (decision, requirement, hypothesis, experiment) keeps nothing of the
    survivor, which for a requirement, hypothesis or experiment is its own writer's
    record, and neither does one written `restated` (`_foreign_label`) or over a survivor
    filed under another user (`_kept_from`). A record that keeps a value of the survivor,
    and each conflict row, which quotes both, take the strictest of the two records'
    classes. A conflict row has no label columns and is read namespace-wide
    (`memory.record.conflicts`), so a fold where either record carries a label, `label`
    for the incoming one, records none.

    `stated` is given where the survivor is the write's own writer's record and that
    writer's memory row at the key is `high` in any version, so the reads that take
    `record_writers.writer_high` leave out the survivor and the record written over it:
    how many fields the write states (`_stated`). The record keeps what the fold keeps,
    and the write answers the fold of a first write, empty and in the record's own class,
    with that count (`_RecordFold.stated`), and records no conflict: the answer sorts no
    field by how it compares with the survivor and counts none kept from it, whatever the
    write sent. Another writer's write is given no such survivor: it reads the key as
    holding no record (`_survivor`)."""
    own = _record_class(input)
    if prior_row is None:
        return _RecordFold(record_json, {}, "", [], [], source_class=own, fold_class=own)
    from server.memory.domain.record_fold import fold, restate

    try:
        prior_json = json.loads(prior_row.record_json or "{}")
    except json.JSONDecodeError:
        prior_json = {}
    # A kind's record is one writer's statement, and a decision's survivor may be another
    # writer's: keeping its fields would serve them past their writer's delete, and an
    # emptied field could never clear.
    keeps = not restated and input.schema_name not in KINDS and _kept_from(input, prior_row)
    combine = fold if keeps else restate
    result = combine(prior_json, record_json)
    # Text from both records: the strictest of the two classes (`strictest_of`).
    both = strictest_of(own, prior_row.source_class)
    unserved = stated is not None
    quoted = not (unserved or _carries_label(label or {}) or _carries_label(prior_row))
    conflict_rows = [
        {
            "org": input.org,
            "namespace": input.namespace,
            "schema_name": input.schema_name,
            "memory_key": memory_key,
            "field_name": str(c["field"]),
            "prior_value": json.dumps(c["prior"], default=str),
            "incoming_value": json.dumps(c["incoming"], default=str),
            "prior_record_id": prior_row.record_id,
            "incoming_record_id": record_id,
            "prior_memory_id": prior_row.memory_id,
            "incoming_memory_id": input.memory_id,
            "detected_at": now,
            "resolved_at": None,
            "version": version,
            "tombstoned_at": None,
            "source_class": both,
        }
        for c in result.changed
        if quoted
    ]
    kept = bool(result.filled_from_prior or result.unioned)
    return _RecordFold(
        result.merged,
        {} if unserved else result.as_dict(),
        prior_row.record_id,
        conflict_rows,
        list(result.filled_from_prior),
        source_class=both if kept else own,
        fold_class=own if unserved else both,
        prior_json=prior_json,
        kept_prior=kept,
        stated=stated,
    )


def _kept_from(input: MemoryRecordWriteInput, prior: ActiveRecord) -> bool:
    """Whether a write of `input` may keep values of `prior`: a record filed under the
    write's own user. A user erasure deletes the records filed under the user
    (`delete_records_by_user`), so a value of theirs kept in a record filed under another
    user would outlive it. A survivor whose writer was not read (its `user_id` is '') is
    another user's."""
    return prior.user_id == input.user_id


def _carries_label(row: Any) -> bool:
    """Whether a stored row (a mapping or an object with the columns as attributes)
    carries a label entry, a removal or a label set."""
    return labelled(row_label(row)) or bool(column(row, "label_set_id"))


def _record_field_rows(
    input: MemoryRecordWriteInput,
    field_map: dict[str, dict[str, Any]],
    *,
    record_id: str,
    version: int,
    now: datetime,
    record: Mapping[str, Any] | None = None,
    kept: Mapping[str, record_rewrites.StoredField] | None = None,
) -> list[dict[str, Any]]:
    """One typed memory_record_fields row per incoming field, with the label set and
    removals of `record`, the stored record row they are written again for (none for a new
    record: the defaults). A field of `kept` is written from its stored row, the type and
    the three values as stored, as a fold carries a superseded record's row
    (`_with_carried`)."""
    label = label_scope.carried(record, label_scope.DEPENDENT_COLUMNS) if record else {}
    rows: list[dict[str, Any]] = []
    for field_name, field in input.fields.items():
        field_def = field_map[field_name]
        field_type = str(field_def.get("field_type") or "string")
        if field_type not in _FIELD_TYPES:
            field_type = "string"
        if held := (kept or {}).get(field_name):
            field_type = held.field_type
            value_string, value_number, value_bool = (
                held.value_string,
                held.value_number,
                held.value_bool,
            )
        else:
            value_string, value_number, value_bool = coerce_record_value(
                field.value,
                field_type,
                field_name=field_name,
                enum_values=list(field_def.get("enum_values") or []),
                state=field.state,
                constraints=record_constraints.loads(field_def.get("constraints")),
            )
        rows.append(
            {
                "org": input.org,
                "namespace": input.namespace,
                "schema_name": input.schema_name,
                "record_id": record_id,
                "field_name": field_name,
                "field_type": field_type,
                "value_string": value_string,
                "value_number": value_number,
                "value_bool": value_bool,
                "value_state": field.state,
                "evidence_id": field.evidence_id,
                "version": version,
                "created_at": now,
                "tombstoned_at": None,
                **label,
            }
        )
    return rows


async def _carry_folded_fields(
    input: MemoryRecordWriteInput,
    rows: list[dict[str, Any]],
    fold: _RecordFold,
    *,
    record_id: str,
    version: int,
    now: datetime,
) -> list[dict[str, Any]]:
    """`rows` plus the field rows the fold kept from the superseded record."""
    filled_fields, superseded_id = fold.filled_fields, fold.superseded_id
    # Fields the fold kept from the predecessor need field rows under the
    # new record_id too, or a predicate on them would miss this record.
    if filled_fields and superseded_id:
        carried = await get_client().query_all(
            """
            SELECT field_name, field_type, value_string, value_number, value_bool,
                   value_state, evidence_id
            FROM loom.memory_record_fields FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND record_id = {rid:UUID} AND field_name IN {names:Array(String)}
              AND tombstoned_at IS NULL
            """,
            {"org": input.org, "ns": input.namespace, "rid": superseded_id, "names": filled_fields},
        )
        rows = _with_carried(input, rows, carried, record_id=record_id, version=version, now=now)
    return rows


def _with_carried(
    input: MemoryRecordWriteInput,
    rows: list[dict[str, Any]],
    carried: Iterable[Mapping[str, Any]],
    *,
    record_id: str,
    version: int,
    now: datetime,
) -> list[dict[str, Any]]:
    """`rows` with the `carried` field rows of the superseded record under `record_id`."""
    present = {str(r["field_name"]) for r in rows}
    for c in carried:
        if str(c["field_name"]) in present:
            # the incoming row exists but is empty: replace it with the kept value
            rows = [r for r in rows if r["field_name"] != str(c["field_name"])]
        rows.append(
            {
                "org": input.org,
                "namespace": input.namespace,
                "schema_name": input.schema_name,
                "record_id": record_id,
                "field_name": str(c["field_name"]),
                "field_type": str(c["field_type"]),
                "value_string": c.get("value_string"),
                "value_number": c.get("value_number"),
                "value_bool": c.get("value_bool"),
                "value_state": str(c.get("value_state") or "value"),
                "evidence_id": c.get("evidence_id"),
                "version": version,
                "created_at": now,
                "tombstoned_at": None,
            }
        )
    return rows


async def handle_memory_record_write_op(
    input: MemoryRecordWriteInput,
) -> MemoryRecordWriteOutput:
    """`memory.record.write` over the wire: the write's label is computed first, before any
    lock (`_write_label`), then the record is written (`write_record`) with the label's
    removal entries, and the answer says the label was computed. A stored write is counted
    by what its label rests on (`labels.count_stored`), and the record's removals are noted
    for the request's audit rows that name its key (`audit_label.note`)."""
    _refuse_kind_fields(input)
    input._label = label = await _write_label(input)
    out = await write_record(input, label_removals=label.reach_removed)
    labels.count_stored(MEMORY_RECORD_WRITE, label)
    input._stored_removals = out._reach_removed
    audit_label.note(_stored_label(input, out))
    return out.model_copy(update=labels.reply_fields(label, stored=True))


async def handle_memory_record_write(
    input: MemoryRecordWriteInput,
) -> MemoryRecordWriteOutput:
    """`memory.record.write` for a write the server makes with no label of its own (the
    record a memory.set_from_messages extraction projects): `write_record`, after the
    refusals of what a kind's record does not take (`_refuse_kind_fields`)."""
    _refuse_kind_fields(input)
    return await write_record(input)


def _refuse_kind_fields(input: MemoryRecordWriteInput) -> None:
    """Refuse what memory.record.write does not take for a record of a kind: `ttl_seconds`,
    since every read serves such a record whatever its end (`record_kinds.ends_at_valid_to`);
    a hypothesis record's stated status, which is `hypothesis.record`'s alone, stamped with
    the server's time and the caller's actor from its token, and which outranks every
    earlier experiment (the record keeps the one its writer stated); and an experiment
    record's assessment id, which the server sets."""
    if input.ttl_seconds is not None and not ends_at_valid_to(input.schema_name):
        raise ValidationError(
            f"a {input.schema_name} record takes no ttl_seconds: its reads serve it "
            "whatever its end",
            reason="field_not_allowed",
            field="ttl_seconds",
        )
    if input.schema_name == KINDS["hypothesis"].schema and (
        named := [f for f in STATED_FIELDS if f in input.fields]
    ):
        raise ValidationError(
            "stated_status, stated_at and stated_by are set by hypothesis.record",
            reason="field_not_allowed",
            field=named[0],
        )
    if input.schema_name == KINDS["experiment"].schema and ASSESSMENT in input.fields:
        raise ValidationError(
            f"{ASSESSMENT} is set by the server", reason="field_not_allowed", field=ASSESSMENT
        )


async def _write_label(input: MemoryRecordWriteInput) -> LabelSet:
    """The label of a memory.record.write, computed as memory.set computes a write's
    (`labels.label_for_write`): from the request's run, its token's run, the run it cites
    and the namespaces it declares. A record is stored in its namespace, never in a derived
    shadow, and every reader there is served it, so text per-item reads attribute is
    refused 422 `derived_from_mirror` (`labels.refuse_drawn_from_items`), and a label that
    names a namespace or a person 422 `label_too_wide`, cause `record` and limit 0: such a
    label is carried only by a row of the derived shadow. What is left is the removal
    entries of the namespaces every reader of the target reaches, which the record carries;
    they are stored in the target's summary first (`labels.record_write`), so no record is
    stored without them."""
    from server.memory.app.provenance import writer_actor

    ctx = labels.WriteContext.current(input.org, input.namespace, MEMORY_RECORD_WRITE)
    await labels.refuse_drawn_from_items(ctx, RECORD_FROM_ITEMS_TEXT)
    label = await labels.label_for_write(ctx, labels.Declared.of(input, ()))
    if label.stored_apart:
        raise labels.not_carried(RECORD_LABEL_TEXT, label.names, cause="record")
    await labels.record_write(input.org, input.namespace, label, actor=writer_actor() or "")
    return label


def _stored_label(input: MemoryRecordWriteInput, out: MemoryRecordWriteOutput) -> dict[str, Any]:
    """The record a write stored as an audit row names it: its key and the removal entries
    it carries, in its namespace."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "memory_key": out.memory_key,
        "reach_removed": list(out._reach_removed),
    }


def record_write_audit_subject(input: MemoryRecordWriteInput, response: Any) -> dict[str, Any]:
    """The subject of memory.record.write's audit row: its input as `audit.input_subject`
    shapes it, the label fields of the write (`labels.audit_fields`), among them the
    namespaces only a bot's token run read (`token_run_excluded`), and the label of the
    record it stored, which keeps the row from a reader that label leaves out
    (`audit_label.subject_field`)."""
    stored = {"namespace": input.namespace, "reach_removed": input._stored_removals}
    return {
        **audit.input_subject(input),
        **labels.audit_fields(input._label),
        **audit_label.subject_field(stored),
    }


async def write_record(
    input: MemoryRecordWriteInput,
    *,
    retire_unless_live: bool = False,
    raise_pending: bool = True,
    removals: Sequence[str] | None = None,
    label_removals: Sequence[str] = (),
    decision_locked: bool = False,
) -> MemoryRecordWriteOutput:
    """Write a record of an active schema over the key's active record (its writer's own,
    for a requirement, hypothesis or experiment), any field the schema holds. A hypothesis
    record that names no stated field keeps its writer's stated status. `removals`: those
    its writer's row at the key carries (`reach_removed`), stored on the record and its
    field rows, so a read that leaves the row out leaves the record out too; such a record
    writes no conflict row, which every reader of the namespace reads. With None, which
    memory.record.write passes since it writes no row, a keyed write on ClickHouse reads
    them from that row (`_writer_removals`). `label_removals`: those of the label
    memory.record.write computed for the write itself (`_write_label`). On ClickHouse the
    record carries them beside the row's, and a record that keeps values of the record it
    folds onto carries that record's removals too, as a revision keeps the label of the
    version it replaces. Under Postgres a record is read as its writer's row, so a write
    whose label carries a removal that row does not is refused in its transaction
    (`_refuse_unheld_removals`).

    Under Postgres the write is one transaction on the key's head (`_write_in_postgres`),
    and both flags apply there alone. A Postgres head's reads judge a record by its
    writer's row (`pg_records`), so the write judges the head it folds onto by that row
    too, keeps no value of another writer's head that row labels, and publishes the head's
    closed version with the label the head was published with. The record and its field
    rows it publishes carry the label of the writer's own row at the key, with `removals`
    added, whichever op writes them, and the new head stores it; a record that carries a
    label writes no conflict row in either mode. In either mode a record whose writer's
    memory row at the key is `high` in any version reads as no record to another
    writer's write (`_survivor`): the write checks `if_record_version` against none,
    folds as a first write and names no superseded record. Its own writer's write over
    it answers the empty fold of a first write with the count of the fields it states,
    and stores no conflict row (`_fold_onto_active_record`, `stated`).
    `retire_unless_live` retires the record in that transaction when its writer has no
    live row of the kind at the key, which the output's `_retired` says; the decision and
    kind record ops set it, since they write the record after their row. A send that fails
    after the commit raises PublicationPending, unless `raise_pending` is False: then the
    write answers its record and the publish loop sends the job. On ClickHouse a write
    that sends `if_record_version` holds the key's record lock from its read of the active
    record to its insert, so two writers that sent the same version cannot both pass the
    check. A direct write of a decision takes the reviewer's record lock on either
    store. A decision writer already holds it across both writes (`decision_locked`).
    """
    schema_id, field_defs, field_map, link_json = await _active_schema(
        input.org, input.namespace, input.schema_name
    )
    _check_record_fields(input, field_defs, field_map)

    memory_key, key_source = _record_key(input, field_defs)
    finding = None
    if link_json:
        # Imported here: the findings module reads record heads and schemas through this one.
        from server.knowledge.app import findings

        # Every check of the link runs before the write: a refusal stores nothing.
        finding = await findings.prepare(input, link_json, memory_key)
    postgres = pg.enabled()
    write: Callable[[], Awaitable[MemoryRecordWriteOutput]]
    if postgres:
        write = functools.partial(
            _write_in_postgres,
            input,
            schema_id=schema_id,
            field_map=field_map,
            memory_key=memory_key,
            key_source=key_source,
            retire_unless_live=retire_unless_live,
            raise_pending=raise_pending,
            removals=removals or (),
            label_removals=label_removals,
        )
    else:
        write = functools.partial(
            _write_in_clickhouse,
            input,
            schema_id=schema_id,
            field_map=field_map,
            memory_key=memory_key,
            key_source=key_source,
            removals=removals,
            label_removals=label_removals,
        )
    guard: AbstractAsyncContextManager[None] = nullcontext()
    if memory_key and input.schema_name == decision_schema.SCHEMA_NAME:
        if not decision_locked:
            guard = record_store.decision_record_lock(input.org, input.namespace, memory_key)
    elif not postgres and input.if_record_version is not None and memory_key:
        name = key_write_lock.record_lock_name(
            input.org, input.namespace, input.schema_name, memory_key
        )
        guard = key_write_lock.key_write_locks.hold_name(name)
    async with guard:
        out = await write()
    return await _linked(out, finding)


async def _write_in_clickhouse(
    input: MemoryRecordWriteInput,
    *,
    schema_id: str,
    field_map: dict[str, dict[str, Any]],
    memory_key: str,
    key_source: Literal["caller", "identity", "anonymous"],
    removals: Sequence[str] | None,
    label_removals: Sequence[str] = (),
) -> MemoryRecordWriteOutput:
    """`write_record` on ClickHouse: the record folded onto the key's active record it is
    served, and every active record of the key under its target and the target's derived
    shadow superseded; the record and its field rows carry `removals`, those of the
    writer's row at the key when None, with `label_removals` and, when the fold keeps
    values of the record it folds onto, that record's removals."""
    ch = get_client()
    pair: Pair[ActiveRecord] | None = None
    if removals is None:
        removals = await _writer_removals(input, memory_key, ch)
    removals = _joined(removals, label_removals)
    if memory_key:
        with traced("records.prior"):
            pair = await labels.record_pair(
                input.org,
                input.namespace,
                input.schema_name,
                memory_key,
                identity=_own(input),
                ch=ch,
            )
    served = None if pair is None else _current(input, pair.served)
    # Asked of every record the write is served, whatever the write sent: the statements
    # a write sends do not follow how its fields compare with that record.
    unserved = served is not None and await _unserved(input, served, memory_key, ch)
    served = _survivor(input, served, unserved)
    _check_record_version(input, None if served is None else served.version)
    # The write folds onto the record it is served under the namespace itself. One
    # served under the derived shadow is superseded unfolded, so none of its fields
    # reaches a record the shadow's label does not cover.
    prior = served if served is not None and served.namespace == input.namespace else None
    # Counted before the write takes what its writer's record keeps.
    stated = _stated(input, field_map) if unserved and prior is not None else None
    input = _over_prior(input, prior, field_map)
    record_id = str(uuid.uuid4())
    now = naive_utc_now()
    version = next_version()
    # Built before the first statement that changes a row: a value its field refuses
    # raises here, so a refused write supersedes nothing and stores nothing.
    rows = _record_field_rows(input, field_map, record_id=record_id, version=version, now=now)

    fold = _fold_onto_active_record(
        input,
        memory_key,
        prior,
        _record_json(input),
        record_id=record_id,
        version=version,
        now=now,
        label={"reach_removed": list(removals)},
        stated=stated,
    )
    if prior is not None and fold.kept_prior:
        removals = _joined(removals, prior.reach_removed)
    record_json = fold.record_json
    # Read before the first statement that changes a row, as the field rows are built: a
    # read that fails writes nothing. The supersede writes no field row, so the rows of
    # the record it closes read the same on either side of it. Over its writer's own
    # record of a `high` memory the read is private work: whether it is sent follows that
    # record's fields.
    with uncounted_in_request(when=stated is not None):
        rows = await _carry_folded_fields(
            input, rows, fold, record_id=record_id, version=version, now=now
        )
    # Supersede prior active state for this logical key before inserting: every
    # write mints a fresh record_id, so without this two writes for the same
    # memory_key both stay 'active'. Close the prior validity interval
    # (valid_to := new fact's valid_at, or now() when world-time is unknown) so
    # as-of reads still see it. `pair` is read for every keyed write.
    if pair is not None:
        with traced("records.supersede"):
            await _close_active(input, input.namespace, memory_key, version=version, now=now, ch=ch)
            # The key's active records under the derived shadow go too: the key has one
            # active record across both names. Those under a name that holds none the caller
            # is served are closed as private work, so the write sends and counts what it
            # does with none there.
            others = pair.others(input.namespace)
            served_in = {r.namespace for r in pair.admitted(others)}
            for name in sorted(served_in):
                await _close_active(input, name, memory_key, version=version, now=now, ch=ch)
            hidden = [r for r in pair.hidden_of(others) if r.namespace not in served_in]
            await labels.remove_unserved(
                MEMORY_RECORD_WRITE,
                len(hidden),
                functools.partial(
                    _close_unserved, input, hidden, memory_key, version=version, now=now, ch=ch
                ),
            )

    removed = {"reach_removed": list(removals)} if removals else {}
    with traced("records.insert"):
        await get_client().insert(
            "loom.memory_records",
            [
                _record_row(
                    input,
                    schema_id=schema_id,
                    memory_key=memory_key,
                    record_id=record_id,
                    record_json=record_json,
                    status="active",
                    version=version,
                    now=now,
                    source_class=fold.source_class,
                )
                | removed
            ],
        )
    request_work.note_accepted()
    with traced("records.fields"):
        await get_client().insert("loom.memory_record_fields", [r | removed for r in rows])
    if fold.conflict_rows:
        with traced("records.conflicts"):
            await get_client().insert("loom.memory_record_conflicts", fold.conflict_rows)
    return _write_output(
        fold,
        record_id=record_id,
        field_count=len(rows),
        memory_key=memory_key,
        key_source=key_source,
        reach_removed=removals,
    )


async def _close_active(
    input: MemoryRecordWriteInput,
    namespace: str,
    memory_key: str,
    *,
    version: int,
    now: datetime,
    ch: Any,
) -> None:
    """Close the writer's active records of `memory_key` under `namespace` ahead of the
    record the write stores at `version` (`supersede_active_record`)."""
    await supersede_active_record(
        input.org,
        namespace,
        input.schema_name,
        memory_key,
        close_at=input.valid_at or now,
        version=version,
        now=now,
        identity=_own(input),
        ch=ch,
    )


async def _close_unserved(
    input: MemoryRecordWriteInput,
    records: Sequence[Any],
    memory_key: str,
    *,
    version: int,
    now: datetime,
    ch: Any,
) -> None:
    """`_close_active` under each namespace of `records`, active records of the key the
    caller is not served (`labels.remove_unserved` runs it as private work)."""
    for name in sorted({r.namespace for r in records}):
        await _close_active(input, name, memory_key, version=version, now=now, ch=ch)


def _joined(held: Sequence[str], more: Sequence[str]) -> tuple[str, ...]:
    """The removal entries `held`, with each of `more` they lack added after them."""
    return (*held, *(e for e in dict.fromkeys(more) if e not in held))


def _writer_of(input: MemoryRecordWriteInput) -> tuple[str, str, str]:
    """The writer of a record write: its agent, user and session."""
    return (input.agent, input.user_id, input.session_id)


async def _writer_removals(
    input: MemoryRecordWriteInput, memory_key: str, ch: Any
) -> Sequence[str]:
    """The removals of the writer's memory row at `memory_key`, deleted or not, as a
    Postgres record write reads that row's label (`pg_records._WRITER_LABEL`): the record
    is served to no reader the row is not. Read from the row's label head alone, as a
    decision statement, since it decides which readers the record reaches. Empty for a
    record with no key, or for a writer with no row there."""
    if not memory_key:
        return ()
    ident = (input.org, input.namespace, *_writer_of(input), memory_key)
    with traced("records.writer_row"):
        found = await label_heads_by_identity_keys([ident], include_tombstoned=True, ch=ch)
    head = found.get(ident)
    return () if head is None else tuple(head["reach_removed"] or ())


async def _unserved(
    input: MemoryRecordWriteInput, record: ActiveRecord, memory_key: str, ch: Any
) -> bool:
    """Whether `record`, the active record a ClickHouse write is served at `memory_key`,
    is one the reads that take `record_writers.writer_high` leave out: its writer's
    memory row there is `high` in any version (`high_identity_keys`), as their
    statements judge it. A record read without its writer is taken as one: no row says a
    read serves it."""
    if record.writer is None:
        return True
    ident = (*record.writer, memory_key)
    with traced("records.writer_versions"):
        return ident in await high_identity_keys(input.org, input.namespace, [ident], ch=ch)


def _survivor(
    input: MemoryRecordWriteInput, record: ActiveRecord | None, unserved: bool
) -> ActiveRecord | None:
    """The key's active record the write `input` is served, `record`, as the write reads
    it: None where it is another writer's and its writer's memory row at the key is
    `high` in any version (`unserved`). The write then reads the key as holding no
    record, as it reads one its label scope leaves out: `if_record_version` is checked
    against none, the fold is a first write's and the answer names no superseded record;
    the write still supersedes it. A record of the write's own writer stays."""
    if record is not None and unserved and record.writer != _writer_of(input):
        return None
    return record


async def _linked(out: MemoryRecordWriteOutput, finding: Finding | None) -> MemoryRecordWriteOutput:
    """`out` with the link its stored record asserts (`finding`, from `findings.prepare`).
    The record stands whatever the link write answers, so each of its refusals says the
    record is stored and that writing it again links it."""
    if finding is None:
        return out
    from server.knowledge.app import findings

    try:
        out.finding = await findings.record_written(finding, record_id=out.record_id)
    except Exception as e:  # the record is stored: every refusal must say so
        raise findings.unlinked(e) from e
    return out


def _check_record_version(input: MemoryRecordWriteInput, served: int | None) -> None:
    """Refuse the write, 409 PRECONDITION_FAILED, when it sent `if_record_version` and the
    version of the key's active record it is served (`served`, None for none) is another.
    A record the caller is not served reads as no record, so the refusal names nothing it
    could not read."""
    if input.if_record_version is None:
        return
    current = "absent" if served is None else str(served)
    if current != input.if_record_version:
        raise PreconditionFailedError(
            "if_record_version does not match the key's active record "
            f"(current_version={current!r})",
            current_version="" if served is None else current,
        )


def _write_output(
    fold: _RecordFold,
    *,
    record_id: str,
    field_count: int,
    memory_key: str,
    key_source: Literal["caller", "identity", "anonymous"],
    reach_removed: Sequence[str],
) -> MemoryRecordWriteOutput:
    """What a record write answers, in either mode: `field_count` field rows written, or
    over its writer's own record of a memory whose row is `high` in any version the
    fields the write states (`_RecordFold.stated`); `reach_removed`, the removal entries
    the record carries, rides it off the wire."""
    out = MemoryRecordWriteOutput(
        record_id=record_id,
        field_count=field_count if fold.stated is None else fold.stated,
        memory_key=memory_key,
        key_source=key_source,
        fold=fold.fold_out,
        superseded_record_id=fold.superseded_id,
        conflicts=len(fold.conflict_rows),
        source_class=copied_class(fenced_class(fold.fold_class)),
    )
    out._fields, out._prior_fields = fold.record_json, fold.prior_json
    out._reach_removed = tuple(reach_removed)
    return out


def _over_prior(
    input: MemoryRecordWriteInput, prior: ActiveRecord | None, field_map: dict[str, dict[str, Any]]
) -> MemoryRecordWriteInput:
    """`input` with what its writer's `prior` record keeps: a hypothesis's stated status,
    and an experiment's assessment id."""
    if prior is not None and input.schema_name == KINDS["hypothesis"].schema:
        input = _keeping_stated(input, prior, field_map)
    # A schema registered by hand under the name may lack the field, which a record op
    # adds first (`kind_records.ensure_kind_schema`) but memory.record.write does not.
    if input.schema_name == KINDS["experiment"].schema and ASSESSMENT in field_map:
        input = _with_assessment(input, prior)
    return input


def _stated(input: MemoryRecordWriteInput, field_map: dict[str, dict[str, Any]]) -> int:
    """How many fields the write `input` states: those of the record a first write of it
    builds (`_over_prior` with no record), which holds none kept from a record."""
    return len(_over_prior(input, None, field_map).fields)


def _record_json(input: MemoryRecordWriteInput) -> dict[str, Any]:
    return {
        name: (field.value if isinstance(field, RecordFieldInput) else field)
        for name, field in input.fields.items()
    }


async def _write_in_postgres(
    input: MemoryRecordWriteInput,
    *,
    schema_id: str,
    field_map: dict[str, dict[str, Any]],
    memory_key: str,
    key_source: Literal["caller", "identity", "anonymous"],
    retire_unless_live: bool,
    raise_pending: bool,
    removals: Sequence[str],
    label_removals: Sequence[str] = (),
) -> MemoryRecordWriteOutput:
    """The record write under Postgres. A keyed record is one transaction under the key's
    record lock (`pg_records.write`): the head it replaces read (its writer's own, for a
    requirement, hypothesis or experiment), what that head keeps (`_over_prior`) and the
    fold, in Python, over the head only when the request is served it (`_served_head`)
    and keeping none of its values when it is filed under another user (`_kept_from`) or
    is another writer's whose row carries a label (`_foreign_label`), and not at all over
    another writer's head whose row is `high` in any version, which the write reads
    as no head (`pg_records.Prior.high`, `_survivor`), then the head replaced; a record
    with no key commits its rows alone. The rows the commit owes ClickHouse carry their
    labels: the head's closed version the one the head was published with, the record
    and its field rows the label of the writer's own row at the key, read in that
    transaction, with `removals` added, which the new head stores. A write whose own
    label carries a removal that label lacks (`label_removals`) is refused there
    (`_refuse_unheld_removals`).
    Then the writer sends what the commit owes ClickHouse (`record_publish.send_held`). Once
    that send is in, the next memory.record.query sees the record; a write with
    `raise_pending` False also answers when the send failed, and the query finds the record
    once the publish loop has sent the job. A keyed write's statements follow the head it
    reads whatever the caller reads (with a head, the transaction reads its fields and
    deletes it), and in any org that head may be one a read leaves out by
    `record_writers.writer_high`, so every keyed write holds the request's store figures
    back (`request_work.withhold_store_parts`), as the read of the key's active records
    does on ClickHouse (`active_records_of_key`)."""
    pg.refuse_unstorable(
        {
            "org": input.org,
            "namespace": input.namespace,
            "schema_name": input.schema_name,
            "memory_key": memory_key,
            "agent": input.agent,
            "user_id": input.user_id,
            "session_id": input.session_id,
        }
    )
    record_id = str(uuid.uuid4())
    now = naive_utc_now()
    # The head is folded onto only when the request is served it, as on ClickHouse
    # (`labels.record_pair`).
    scope = await label_scope.scope(input.org, [target_of(input.namespace)]) if memory_key else None

    def build(
        prior: pg_records.Prior | None, version: int, own: Mapping[str, Any]
    ) -> pg_records.Written:
        high = prior is not None and prior.high
        survivor = _survivor(input, _current(input, _served_head(prior, scope)), high)
        _check_record_version(input, None if survivor is None else survivor.version)
        given = _over_prior(input, survivor, field_map)
        # The record is read as its writer's row at the key is (`own`), whatever op wrote
        # it, with the removals the caller adds.
        label = _with_removals(own, removals)
        _refuse_unheld_removals(label, label_removals)
        # Built before the fold, as on ClickHouse: a value its field refuses raises here,
        # before the fold reads it.
        rows = _record_field_rows(given, field_map, record_id=record_id, version=version, now=now)
        fold = _fold_onto_active_record(
            given,
            memory_key,
            survivor,
            _record_json(given),
            record_id=record_id,
            version=version,
            now=now,
            label=label,
            restated=_foreign_label(prior, input),
            stated=_stated(input, field_map) if high and survivor is not None else None,
        )
        if prior is not None and fold.filled_fields:
            carried = [f for f in prior.fields if f["field_name"] in fold.filled_fields]
            rows = _with_carried(
                given, rows, carried, record_id=record_id, version=version, now=now
            )
        row = _record_row(
            given,
            schema_id=schema_id,
            memory_key=memory_key,
            record_id=record_id,
            record_json=fold.record_json,
            status="active",
            version=version,
            now=now,
            source_class=fold.source_class,
        )
        return pg_records.Written(row, rows, fold.conflict_rows, fold, label)

    retired = False
    with traced("records.commit"):
        if memory_key:
            # A keyed record write reports no store figures.
            request_work.withhold_store_parts()
            job, written, retired = await pg_records.write(
                build,
                org=input.org,
                namespace=input.namespace,
                schema_name=input.schema_name,
                memory_key=memory_key,
                writer=_writer_of(input),
                close_at=input.valid_at or now,
                now=now,
                retire_unless_live=retire_unless_live,
            )
        else:
            written = build(None, next_version(), label_scope.head_defaults())
            job = await pg_records.write_anonymous(written)
    request_work.note_accepted()
    try:
        with traced("records.publish"):
            await record_publish.send_held(job, record_id=record_id)
    except pg_lease.PublicationPending:
        if raise_pending:
            raise
    out = _write_output(
        written.made,
        record_id=record_id,
        field_count=len(written.fields),
        memory_key=memory_key,
        key_source=key_source,
        reach_removed=(written.label or {}).get("reach_removed") or (),
    )
    out._retired = retired
    return out


def _refuse_unheld_removals(label: Mapping[str, Any], wanted: Sequence[str]) -> None:
    """Refuse a Postgres record write whose own label carries a removal entry of `wanted`
    that `label`, the one its record is stored with, lacks: 422 `label_too_wide`, cause
    `record` and limit 0, naming their namespaces. Every read of a Postgres head judges it
    by its writer's memory row at the key, and the record relabel and `loom reconcile`
    send a head again with that row's label, so a removal the row does not carry would not
    stay with the record."""
    held = set(label.get("reach_removed") or ())
    missing = sorted({label_scope.removal_parts(e)[0] for e in wanted if e not in held})
    if missing:
        raise labels.not_carried(RECORD_REMOVALS_TEXT, missing, cause="record")


def _with_removals(label: Mapping[str, Any], removals: Sequence[str]) -> dict[str, Any]:
    """`label` (`label_scope.HEAD_COLUMNS`) with each of `removals` it lacks added."""
    held = list(label.get("reach_removed") or ())
    return {**label, "reach_removed": [*held, *(r for r in removals if r not in held)]}


def _served_head(
    prior: pg_records.Prior | None, scope: label_scope.LabelScope | None
) -> ActiveRecord | None:
    """The head a Postgres record write read under the key's lock, as its fold reads it:
    with the label of its writer's memory row (`pg_records.Prior.label`), which reads judge
    the head by, whatever label it was published with. None for none, and for one the
    request's label `scope` leaves out, which the write supersedes unfolded."""
    if prior is None or scope is None:
        return None
    held, label = prior.record, prior.label or {}
    # Of the label, the columns a read judges a row by: `derived_from_run` is none of them.
    head = ActiveRecord(
        held["record_id"],
        held["memory_id"],
        held["record_json"],
        held["created_at"],
        namespace=held["namespace"],
        version=int(held["version"]),
        source_class=held["source_class"],
        valid_to=held["valid_to"],
        writer=(held["identity_agent"], held["user_id"], held["session_id"]),
        **{c: v for c, v in label.items() if c in ActiveRecord._fields},
    )
    return head if label_scope.admits(head, scope) else None


def _current(input: MemoryRecordWriteInput, record: ActiveRecord | None) -> ActiveRecord | None:
    """The key's active record the write `input` is served, `record`, while its `valid_to`
    has not passed; None once it has, as a read with no time field serves it no more. The
    write folds nothing of it and `if_record_version` reads the key as holding none, but
    still supersedes it. A record of a kind stays current whatever its `valid_to`, as every
    read serves it (`record_kinds.ends_at_valid_to`)."""
    if record is None or not ends_at_valid_to(input.schema_name):
        return record
    return None if past_end(None, record.valid_to) else record


def _foreign_label(prior: pg_records.Prior | None, input: MemoryRecordWriteInput) -> bool:
    """Whether the head a Postgres write replaces is another writer's whose memory row
    carries a label (`pg_records.Prior.label`). Reads judge the new record by its own
    writer's row, so a value it kept of that head would reach the readers the head's label
    leaves out: it keeps none (`restate`), as a kind's record does."""
    if prior is None or not _carries_label(prior.label or {}):
        return False
    held = prior.record
    theirs = (held["identity_agent"], held["user_id"], held["session_id"])
    return theirs != _writer_of(input)


def _record_row(
    input: MemoryRecordWriteInput,
    *,
    schema_id: str,
    memory_key: str,
    record_id: str,
    record_json: Mapping[str, Any],
    status: Literal["active", "superseded"],
    version: int,
    now: datetime,
    source_class: str,
) -> dict[str, Any]:
    """The `memory_records` row of a new record of `input`, with its validity, which ends
    `ttl_seconds` after `now` when the input sends it, and the class its text takes
    (`_RecordFold.source_class`)."""
    ttl = input.ttl_seconds
    return {
        "record_id": record_id,
        "org": input.org,
        "namespace": input.namespace,
        "schema_id": schema_id,
        "schema_name": input.schema_name,
        "memory_key": memory_key,
        "memory_id": input.memory_id,
        "identity_agent": input.agent,
        "user_id": input.user_id,
        "session_id": input.session_id,
        "record_json": stored_record_json(record_json),
        "status": status,
        "valid_at": input.valid_at,
        "valid_to": input.valid_to if ttl is None else now + timedelta(seconds=ttl),
        "version": version,
        "created_at": now,
        "updated_at": now,
        "tombstoned_at": None,
        "source_class": source_class,
    }


async def write_closed_record(
    input: MemoryRecordWriteInput,
    removals: Sequence[str] = (),
    *,
    before: Callable[[], Awaitable[None]] | None = None,
) -> str:
    """Insert a `superseded` record version beside the key's active one, with the input's
    validity and its field rows, at `next_version()`; it supersedes nothing. Its fields are
    checked as `write_record` checks them, and the record and its field rows carry
    `removals`, as `write_record`'s do. `before` runs once the fields are checked, right
    before the insert, so a caller's write that the version depends on is not made for a
    version a field refuses. A closed version lives in ClickHouse under either memory
    authority. Answers the record id."""
    schema_id, field_defs, field_map, _link = await _active_schema(
        input.org, input.namespace, input.schema_name
    )
    _check_record_fields(input, field_defs, field_map)
    memory_key, _source = _record_key(input, field_defs)
    record_id = str(uuid.uuid4())
    now = naive_utc_now()
    version = next_version()
    # Built before the record's row and its insert: a value its field refuses raises
    # here, before the row's text is written from it, so a refused version stores nothing.
    rows = _record_field_rows(input, field_map, record_id=record_id, version=version, now=now)
    record_json = {name: field.value for name, field in input.fields.items()}
    row = _record_row(
        input,
        schema_id=schema_id,
        memory_key=memory_key,
        record_id=record_id,
        record_json=record_json,
        status="superseded",
        version=version,
        now=now,
        source_class=_record_class(input),
    )
    if before is not None:
        await before()
    removed = {"reach_removed": list(removals)} if removals else {}
    await get_client().insert("loom.memory_records", [row | removed])
    await get_client().insert("loom.memory_record_fields", [r | removed for r in rows])
    return record_id


async def _active_schema(
    org: str, namespace: str, name: str
) -> tuple[str, list[dict[str, Any]], dict[str, dict[str, Any]], str]:
    """The active schema `name`: its id, its fields, the fields by name and its declared
    link ('' for none); 404 when the namespace holds no active schema of that name."""
    schema = await _schema_by_name(org, namespace, name)
    if not schema or str(schema.get("status")) != "active":
        raise HTTPException(
            status_code=404,
            detail={
                "code": "SCHEMA_NOT_FOUND",
                "message": f"schema {quoted_name(name)} not active",
            },
        )
    field_defs = await _schema_fields(org, namespace, schema)
    by_name = {str(f["field_name"]): f for f in field_defs}
    return str(schema["schema_id"]), field_defs, by_name, str(schema.get("link_json") or "")


class Unset(Enum):
    """A `RecordChange` value not given: the stored one is kept."""

    UNSET = "unset"


UNSET: Final = Unset.UNSET


@dataclass(frozen=True, slots=True)
class RecordChange:
    """One record rewritten in place by `restamp_records`: its whole new JSON, and the
    stored version the change was built from (None: the version the call reads). Unset,
    `valid_at`, `valid_to` and `status` keep the stored values, `tombstoned_at` included;
    status `tombstoned` stamps `tombstoned_at`."""

    record_json: Mapping[str, Any]
    read_version: int | None = None
    valid_to: datetime | None | Unset = UNSET
    status: Literal["active", "superseded", "tombstoned"] | Unset = UNSET
    valid_at: datetime | None | Unset = UNSET


class SecondActiveRecordError(ValueError):
    """A rewrite would leave a key two active records."""


def _empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


class _Rewritten(NamedTuple):
    """A record as a rewrite writes it: its JSON, its field inputs, and the stored field
    rows it writes again as stored (`_restamped_fields`)."""

    record_json: dict[str, Any]
    fields: dict[str, RecordFieldInput]
    kept: dict[str, record_rewrites.StoredField]


def _as_stated(held: record_rewrites.StoredField | None) -> RecordFieldInput | None:
    """The input that writes a field row stored `unknown` or `rejected` again as stored:
    that state and its evidence id, with no value. None for any other row."""
    # An `absent` row is not kept beside a value in the record's JSON: it is what a rewrite
    # leaves when its record row is written and its field rows are not (every decision
    # record stores one for each empty field), and the next rewrite writes the value's row.
    if held is None or held.value_state not in ("unknown", "rejected"):
        return None
    state: Literal["unknown", "rejected"] = (
        "unknown" if held.value_state == "unknown" else "rejected"
    )
    return RecordFieldInput(state=state, evidence_id=held.evidence_id)


def _restamped_fields(
    record_json: Mapping[str, Any],
    stored: Mapping[str, record_rewrites.StoredField],
    field_map: Mapping[str, dict[str, Any]],
    *,
    scrub: bool,
    was: Mapping[str, Any],
) -> _Rewritten:
    """A rewritten record: its JSON and one field input for each schema field the new JSON
    or the stored rows hold. An empty value is `absent`, with the evidence id of a row
    stored `absent`. A field stored `unknown` or `rejected` keeps that state and its
    evidence id (`_as_stated`) while its value is empty or the one the JSON `was` holds,
    which its writer sent beside the state; a value the change brings to it is a value. A
    value whose stored row holds it keeps its evidence id; a value that is not a scalar,
    as no record stores one, is refused. Without `scrub`, emptying a required field is
    refused beside a stored `value` row while the JSON `was` holds a value of it, or holds
    no member, as a stored text that does not parse or is no object reads: the row is then
    the value's only copy. Such a row beside no value of the field in a `was` that holds
    members is written `absent`, as any empty value is: a rewrite whose field rows are not
    written leaves one, and so does a record write of an empty text. A value its field
    refuses is refused as a write's when the change brings it. One the stored record's
    JSON `was` holds is not the change's to refuse: the field's stored `value` row is
    written again as stored (`kept`), and with no such row, which a stored write leaves
    for every value it takes, the value is written `absent` and null in the JSON."""
    written = dict(record_json)
    fields: dict[str, RecordFieldInput] = {}
    kept: dict[str, record_rewrites.StoredField] = {}
    for name in sorted((set(record_json) | set(stored)) & set(field_map)):
        value, held, spec = record_json.get(name), stored.get(name), field_map[name]
        valued = held if held is not None and held.value_state == "value" else None
        stated = _as_stated(held)
        stored_as = ""
        if not _empty(value):
            if not isinstance(value, (str, int, float)):
                raise TypeError(f"field {name!r} of a rewritten record is a {type(value).__name__}")
            try:
                stored_as, _n, _b = coerce_record_value(
                    value,
                    str(spec.get("field_type") or "string"),
                    field_name=name,
                    enum_values=list(spec.get("enum_values") or []),
                    constraints=record_constraints.loads(spec.get("constraints")),
                )
            except HTTPException:
                if name not in was or not same_value(value, was[name]):
                    raise
                if valued is not None:
                    kept[name] = valued
                    fields[name] = RecordFieldInput(value=value, evidence_id=valued.evidence_id)
                    continue
                written[name] = value = None
        if _empty(value):
            # The stored JSON says whether the record holds a value; one with no member cannot.
            emptied = valued is not None and (not was or not _empty(was.get(name)))
            if not scrub and spec.get("required") and emptied:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "MISSING_REQUIRED_FIELD",
                        "message": f"required field {name!r} emptied",
                        "fields": [name],
                    },
                )
            # A stored `absent` row's id was stated for the absence, which stays.
            evidence = (
                held.evidence_id if held is not None and held.value_state == "absent" else None
            )
            fields[name] = stated or RecordFieldInput(state="absent", evidence_id=evidence)
            continue
        if stated is not None and name in was and same_value(value, was[name]):
            fields[name] = stated
            continue
        evidence = valued.evidence_id if valued and valued.value_string == stored_as else None
        fields[name] = RecordFieldInput(value=value, evidence_id=evidence)
    return _Rewritten(written, fields, kept)


def _restamped(
    held: record_rewrites.StoredRecord,
    change: RecordChange,
    record_json: Mapping[str, Any],
    now: datetime,
) -> record_rewrites.Restamp:
    """The values a rewrite of `held` writes: the rewritten `record_json`
    (`_restamped_fields`), and the status and times of `change`, or those stored."""
    status, tombstoned_at = held.status, held.row["tombstoned_at"]
    if change.status is not UNSET:
        status = change.status
        tombstoned_at = now if change.status == "tombstoned" else None
    return record_rewrites.Restamp(
        record_json=stored_record_json(record_json),
        status=status,
        valid_to=held.row["valid_to"] if change.valid_to is UNSET else change.valid_to,
        tombstoned_at=tombstoned_at,
        valid_at=held.row["valid_at"] if change.valid_at is UNSET else change.valid_at,
    )


async def restamp_records(
    org: str,
    namespace: str,
    schema: str,
    memory_key: str,
    changes: Mapping[str, RecordChange],
    *,
    scrub: bool = False,
    conflict_keys: Collection[str] | None = None,
) -> int:
    """Rewrite records of one key in place: each record id of `changes` is read (any
    status) and written again with the same id at a version above the one read, with every
    field row at that version. Without `scrub` that insert is the whole write: both record
    tables serve the new row under FINAL and the record-time history keeps the earlier ones.
    With `scrub`, the erasure form, each record's new row is also written at the version
    the record was first written at, kept in the record-time history, so the record keeps
    the stamp by which it is paired with a memory version (`redaction.kind_records`); the
    other rows of those records below the new version in the three record tables and the
    conflict rows naming them (with `conflict_keys`, the person keys the changes remove
    from the records' owner and decision maker refs, those of a ref whose side naming one
    holds one of the keys: the only ones that hold what the changes remove) are then
    deleted, one statement per table for the call (`record_rewrites.delete_below`), and an
    emptied required field is written `absent`; without it, the write is checked as
    `write_record`'s, and a change that empties a required field beside a stored `value`
    row of the field is refused, with nothing of the call written, while the stored
    record's JSON holds a value of the field, or reads as no object with a member;
    beside a JSON with members that holds no value of the field, the field is written
    `absent`. In either form a value a change brings is judged as a write's, and one the
    stored record already holds that its field refuses is carried, not refused: a field
    row that holds it is written again as stored, and with no field row the value is
    written `absent` and null in the JSON (`_restamped_fields`), so one such value never
    leaves a key unwritten. A field stored `unknown` or `rejected` is written again in
    that state, with its evidence id, while the change leaves its value, and one stored
    `absent` with its evidence id while its value is empty. A change that makes a record
    active while another record of the key stays active is refused
    (`SecondActiveRecordError`). Under the Postgres authority the key's held head and
    the pending `record.publish` rows of the records are rewritten first, under the
    key's record lock, and a record the authority holds at another version than the one
    read, or made active while the head is a record the call leaves, is left
    (`pg_records.restamp_heads`). In the erasure form a pending publish of a
    rewritten record loses the conflict rows the ClickHouse deletes remove, so no resend
    inserts them again. Answers the records rewritten: one stored at a version other than
    its change's `read_version`, or moved during the call, is left and logged, so its
    caller reads again. A call any of whose changes sets a status leaves every record when
    it leaves one: its insert lands only while every record still stands at the version
    read, judged in the one statement, so a swap of the active record never lands half
    over a write that landed before that statement. The restamp itself takes no key lock.
    A caller that changes a status serialises its writes of the key. Another writer
    that takes no lock can still write during the statement.
    `conflict_keys` matches the decision schema's ref
    fields, so a call of another schema with it is refused (ValueError)."""
    if conflict_keys is not None and schema != decision_schema.SCHEMA_NAME:
        raise ValueError(f"conflict_keys rewrites decision records, not {schema!r} ones")
    if not changes:
        return 0
    _schema_id, field_defs, field_map, _link = await _active_schema(org, namespace, schema)
    stored, active, fields = await record_rewrites.stored(
        org, namespace, schema, memory_key, changes, field_map
    )
    todo = {
        rid: c
        for rid, c in changes.items()
        if rid in stored and c.read_version in (None, stored[rid].version)
    }
    swaps = any(c.status is not UNSET for c in changes.values())
    if swaps and len(todo) < len(changes):
        todo = {}  # a status change lands with the rest of its call or not at all
    now = naive_utc_now()
    rewrites = {
        rid: _restamped_fields(
            c.record_json,
            fields.get(rid, {}),
            field_map,
            scrub=scrub,
            was=parse_record_json(stored[rid].row["record_json"]),
        )
        for rid, c in todo.items()
    }
    values = {
        rid: _restamped(stored[rid], c, rewrites[rid].record_json, now) for rid, c in todo.items()
    }
    live = (active - set(values)) | {
        rid for rid, v in values.items() if v.status == "active" and v.tombstoned_at is None
    }
    if len(live) > 1 and any(c.status == "active" for c in todo.values()):
        raise SecondActiveRecordError(f"the key would hold {len(live)} active records")
    inputs = {
        rid: MemoryRecordWriteInput(
            org=org,
            namespace=namespace,
            schema_name=schema,
            memory_key=memory_key,
            fields=rewrite.fields,
        )
        for rid, rewrite in rewrites.items()
    }
    if not scrub:
        for rid, put in inputs.items():
            named = {n: RecordFieldInput() for n in todo[rid].record_json} | put.fields
            _check_record_fields(put.model_copy(update={"fields": named}), field_defs, field_map)
    read_versions = {rid: stored[rid].version for rid in values}
    version = max([next_version(), *(v + 1 for v in read_versions.values())])
    field_rows = {
        rid: _record_field_rows(
            put,
            field_map,
            record_id=rid,
            version=version,
            now=now,
            record=stored[rid].row,
            kept=rewrites[rid].kept,
        )
        for rid, put in inputs.items()
    }
    written = {
        rid: {**stored[rid].row, **v._asdict(), "version": version, "updated_at": now}
        for rid, v in values.items()
    }
    if values and pg.enabled():
        held = await pg_records.restamp_heads(
            org,
            namespace,
            schema,
            memory_key,
            list(written.values()),
            field_rows,
            read_versions,
            scrub=scrub,
            whole=swaps,
            conflict_keys=conflict_keys,
        )
        values = {rid: v for rid, v in values.items() if rid not in held.left}
        if scrub:
            await pg.wait_out(held.leases)
    landed = (
        await record_rewrites.restamp(
            org,
            namespace,
            schema,
            memory_key,
            values,
            read_versions,
            version=version,
            now=now,
            whole=swaps,
        )
        if values
        else set()
    )
    if landed:
        await get_client().insert(
            "loom.memory_record_fields", [r for rid in sorted(landed) for r in field_rows[rid]]
        )
    if scrub:
        await record_rewrites.delete_below(
            org,
            namespace,
            schema,
            memory_key,
            {rid: written[rid] for rid in landed},
            _named_fields(field_map, (stored[rid].row["record_json"] for rid in landed)),
            version=version,
            conflict_keys=conflict_keys,
        )
    if left := len(changes) - len(landed):
        log.warning(
            "record rewrite left %d of %d records of key %s in namespace %s",
            left,
            len(changes),
            memory_key,
            namespace,
        )
    return len(landed)


class CopyRefused(ValueError):
    """A key's records cannot be copied: the target namespace holds another active record
    at the key."""


def restamped_record(record_json: Any, set_keys: Mapping[str, Any]) -> dict[str, Any]:
    """A stored record JSON with every key of `set_keys` set, held or not: the one rule a
    decision's records and proposals are restamped by when it moves between the two
    stores of its collection."""
    return {**parse_record_json(record_json), **set_keys}


def _json_held(value: Any) -> Any:
    """`value` with each number JSON has no token for, an infinity or a NaN, as its text,
    at any depth."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, Mapping):
        return {k: _json_held(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_held(v) for v in value]
    return value


def stored_record_json(record: Mapping[str, Any]) -> str:
    """A record JSON as the records store it: keys sorted, any value JSON cannot hold as
    its text. An infinity and a NaN are such values: `json.dumps` writes a token for one
    that JSON does not have, and ClickHouse reads no field of a text that holds it."""
    return json.dumps(_json_held(record), sort_keys=True, default=str, allow_nan=False)


async def copy_records(
    org: str,
    memory_key: str,
    *,
    from_namespace: str,
    to_namespace: str,
    to_key: str,
    set_keys: Mapping[str, Any],
    drop: Collection[str] = (),
) -> int:
    """Copy every decision record the extractor holds at `memory_key` of `from_namespace`
    into `to_namespace` at `to_key`, each with its record id, status, validity and label,
    and its field rows, at one version drawn now, the record JSON restamped with `set_keys`
    (`restamped_record`: a decision's `scope` and `origin_item` when it moves between the
    two stores of its collection), a stored value its field refuses carried as a rewrite
    carries one (`_restamped_fields`). A record the target holds at a version above the
    source's, a copy drawn after the source's last write of it, is left as it is, so a
    repeat copies only what an earlier call did not and what the source wrote since. The
    records of `drop` are not copied: those of the versions a redaction of an earlier copy
    in the target scrubbed, which it deleted there. Under the Postgres authority the record
    locks of the key in the source and of `to_key` in the target are taken and the source's
    head copied as the target's in that transaction, and the copies go to ClickHouse
    through a held `record.publish` job
    (`pg_records.copy_heads`). OverloadedError while ClickHouse lacks a record of the
    source's key the authority holds (a job still owes it a row, or the authority's head is
    a record it does not hold) or the head moved since the read; CopyRefused when the target
    holds another active record at the key. The target's schema must be active. Answers the
    records copied."""
    schema = decision_schema.SCHEMA_NAME
    read = await _copy_read(
        org, memory_key, from_namespace=from_namespace, to_namespace=to_namespace, to_key=to_key
    )
    if read is None:
        return 0
    ids, schema_id, field_map, there = read
    with decision_reads(), own_write_reads():
        stored, _active, fields = await record_rewrites.stored(
            org, from_namespace, schema, memory_key, ids, field_map
        )
    todo = {
        rid: held
        for rid, held in stored.items()
        if there.get(rid, 0) < held.version and rid not in drop
    }
    if not todo:
        return 0
    version, now = next_version(), naive_utc_now()
    rows: dict[str, dict[str, Any]] = {}
    field_rows: dict[str, list[dict[str, Any]]] = {}
    for rid, held in sorted(todo.items()):
        rewrite = _restamped_fields(
            restamped_record(held.row["record_json"], set_keys),
            fields.get(rid, {}),
            field_map,
            scrub=True,
            was=parse_record_json(held.row["record_json"]),
        )
        rows[rid] = {
            **held.row,
            "namespace": to_namespace,
            "memory_key": to_key,
            "schema_id": schema_id,
            "record_json": stored_record_json(rewrite.record_json),
            "version": version,
            "updated_at": now,
        }
        put = MemoryRecordWriteInput(
            org=org,
            namespace=to_namespace,
            schema_name=schema,
            memory_key=to_key,
            fields=rewrite.fields,
        )
        field_rows[rid] = _record_field_rows(
            put,
            field_map,
            record_id=rid,
            version=version,
            now=now,
            record=held.row,
            kept=rewrite.kept,
        )
    if pg.enabled():
        job = await pg_records.copy_heads(
            org,
            schema,
            memory_key,
            from_namespace=from_namespace,
            to_namespace=to_namespace,
            to_key=to_key,
            writer=EXTRACTOR_WRITER,
            rows=list(rows.values()),
            fields=field_rows,
            read_versions={rid: held.version for rid, held in stored.items()},
        )
        if job is None:
            raise OverloadedError("the decision's records changed while they were read")
        await record_publish.send_held(job)
    else:
        await record_store.insert_copies(
            list(rows.values()), [f for rid in sorted(field_rows) for f in field_rows[rid]]
        )
    return len(rows)


async def check_copy(
    org: str, memory_key: str, *, from_namespace: str, to_namespace: str, to_key: str
) -> None:
    """The checks `copy_records` runs before it writes, alone, for a caller that copies the
    records last: OverloadedError while ClickHouse lacks a record of the source's key the
    authority holds, CopyRefused while the target holds another active record at
    `to_key`, and HTTPException 404 (`SCHEMA_NOT_FOUND`) when the source's key holds a
    record and the target namespace holds no active decision schema."""
    await _copy_read(
        org, memory_key, from_namespace=from_namespace, to_namespace=to_namespace, to_key=to_key
    )


async def records_held(
    org: str, namespace: str, memory_key: str, record_ids: Collection[str]
) -> set[str]:
    """The records of `record_ids` the extractor's decision key `memory_key` of `namespace`
    holds where a purge of records deletes them first (`redaction.purge_kind_records`), so
    no purge of records has reached them yet. In ClickHouse alone that is
    `loom.memory_records`, which goes before the version mirror. Under the Postgres
    authority a purge first deletes, in one transaction, the heads of the records it takes
    and the rows pending `record.publish` jobs carry of them (`pg_records.record_ids_of`
    reads both), and only then the ClickHouse rows. A key's head is its active record
    alone, so a record `loom.memory_records` holds at another status, superseded as most
    records a move copies are, is held too: of it that step deletes at most a row a pending
    job carries, and its row there stands until the purge reaches it. An active one there
    that is not the key's head is taken for one a purge stopped partway through. Reads
    nothing for no ids."""
    if not record_ids:
        return set()
    schema = decision_schema.SCHEMA_NAME
    with decision_reads(), own_write_reads():
        states = await record_rewrites.record_states(org, namespace, schema, memory_key, record_ids)
    if not pg.enabled():
        return set(states)
    in_authority = await pg_records.record_ids_of(
        org, namespace, [memory_key], writer=EXTRACTOR_WRITER, schemas=[schema]
    )
    closed = {r for r, state in states.items() if state != "active"}
    return (in_authority.get(memory_key, set()) | closed) & set(record_ids)


async def _copy_read(
    org: str, memory_key: str, *, from_namespace: str, to_namespace: str, to_key: str
) -> tuple[list[str], str, dict[str, dict[str, Any]], dict[str, int]] | None:
    """What `copy_records` reads before it writes: the source's record ids, the target's
    active schema id and field map, and the version the target holds of each record. None
    for a key with no record; raises as `copy_records` does."""
    schema = decision_schema.SCHEMA_NAME
    # Decision reads on this replica's writes: what they find is what moves, and a schema
    # the caller just registered is found.
    with decision_reads(), own_write_reads():
        ids = await record_store.writer_record_ids(
            org, from_namespace, schema, memory_key, EXTRACTOR_WRITER
        )
        if pg.enabled():
            await _all_delivered(org, from_namespace, schema, memory_key, ids)
        if not ids:
            return None
        schema_id, _defs, field_map, _link = await _active_schema(org, to_namespace, schema)
        there, active_there = await record_rewrites.versions(org, to_namespace, schema, to_key, ids)
    if active_there - set(ids):
        raise CopyRefused(f"another active record holds the key in {quoted_name(to_namespace)}")
    return ids, schema_id, field_map, there


async def _all_delivered(
    org: str, namespace: str, schema: str, memory_key: str, ids: Collection[str]
) -> None:
    """OverloadedError while ClickHouse, which `ids` were read from, lacks a record of the
    extractor's key the Postgres authority holds: a `record.publish` job still owes it a
    row, or the authority's head is a record it does not hold."""
    owed = await pg_records.pending_records(
        org, namespace, [memory_key], [schema], EXTRACTOR_WRITER
    )
    heads = await pg_records.writer_heads(org, namespace, [memory_key], [schema], EXTRACTOR_WRITER)
    if owed or any(h.record_id not in ids for h in heads):
        raise OverloadedError("a record of the decision is not in ClickHouse yet")


def _named_fields(field_map: Mapping[str, Any], held: Iterable[str]) -> list[str]:
    """The field names records may hold rows of: the schema's, and every key of the
    records' stored JSON, which names a field a schema registered again under the name no
    longer holds."""
    names = set(field_map)
    for text in held:
        names.update(str(k) for k in parse_record_json(text))
    return sorted(names)


async def _records_by_ids(
    org: str,
    namespace: str,
    record_ids: list[str],
    *,
    schema_name: str = "",
) -> list[MemoryRecordRow]:
    """The active records of `record_ids`, a memory.record.query page, whose statement
    served only records the request reads: their Postgres heads under that authority
    (`_heads_by_ids`), else their rows in ClickHouse (`_record_rows`)."""
    if not record_ids:
        return []
    if pg.enabled():
        return await _heads_by_ids(org, namespace, record_ids, schema_name)
    rows, states = await _record_rows(
        org,
        namespace,
        record_ids,
        history=False,
        schema_name=schema_name,
    )
    return [_record_out(row, states) for row in rows]


async def _record_rows(
    org: str,
    namespace: str,
    record_ids: list[str],
    *,
    history: bool,
    schema_name: str = "",
    shared: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
    """The rows of `record_ids` the request reads, from ClickHouse, and their field states
    by record id: each record's active row, or with `history` every version, which then
    names its writer (`identity_agent`, `user_id`, `session_id`). A history serves no
    version of the record of a memory whose row is `high` in any version: its
    statement leaves them out (`record_query.not_high_versions`), sent as a decision
    statement, and under Postgres the versions it answered are judged by their writers'
    memory heads there (`record_query.served_by_authority`), a record that is its key's
    head and a superseded one alike."""
    if history:
        # No version of the key's active record whose writer's row the request may not
        # read. A query's page left those records out in its statement.
        hidden = await record_query.hidden_records(org, namespace, record_ids)
        record_ids = [r for r in record_ids if r not in hidden]
        if not record_ids:
            return [], {}
    final = "" if history else "FINAL"
    # History reads the mirror of every version: loom.memory_records is a
    # ReplacingMergeTree(version), so once a merge runs it keeps only a
    # record's superseded row and the version that was active is gone. The
    # mirror keeps one row of each version, the last inserted, under FINAL: an
    # exact replay (its seed overlapping a write), or the same version sent again
    # with its writer's label (`records_copy.republish`), which the label
    # condition then judges.
    if history:
        source = "loom.memory_record_versions FINAL"
        order = "ORDER BY updated_at DESC, version DESC"
        visible = f"AND {record_query.SERVED_VERSIONS}"
        writer = ", identity_agent, user_id, session_id"
    else:
        # In no order: memory.record.query serves them in its page's (`_served_page`).
        source, order = "loom.memory_records FINAL", ""
        visible = "AND tombstoned_at IS NULL"
        writer = ""
    if shared:
        # A read for an audience serves the rows written for no one user alone.
        visible += " AND user_id = '-'"
    params: dict[str, Any] = {"org": org, "ids": record_ids}
    if history:
        # The statement tests the versions' writers' memory rows, under their settings.
        not_high, settings = record_query.not_high_versions(namespace, params)
        visible += not_high
        order += settings
    # `AS rid`/`AS mid`, never `AS record_id`/`AS memory_id`: a same-name
    # alias SHADOWS the column, so `record_id IN {ids:Array(UUID)}` would
    # compare the String alias against UUIDs and match nothing, so every hydration would
    # return [] (see server/code/store/index/edges.py live_edges_for_path).
    # The label condition applies to each served row: after FINAL, or to each version of
    # the history, so a hidden version is absent from it. The field rows are looked up for
    # the served records alone, by the namespace's names.
    names, key = await label_scope.terms(params, org=org, targets=[namespace])
    with decision_reads() if history else nullcontext():
        rec_rows = await get_client().query_all(
            f"""
            SELECT toString(record_id) AS rid, schema_name, memory_key,
                   toString(memory_id) AS mid, record_json, status, valid_at, valid_to,
                   toString(version) AS version, source_class{writer}
            FROM {source}
            WHERE org = {{org:String}}
              AND {names}
              AND record_id IN {{ids:Array(UUID)}}
              {visible}
            {order}
            """,
            params=params,
        )
    if history:
        rec_rows = await record_query.served_by_authority(org, namespace, rec_rows)
    field_rows = await get_client().query_all(
        f"""
        SELECT toString(record_id) AS rid, field_name, value_state
        FROM loom.memory_record_fields {final}
        WHERE org = {{org:String}}
          AND {key}
          AND record_id IN {{ids:Array(UUID)}}
          AND tombstoned_at IS NULL
        """,
        params=params,
    )
    states: dict[str, dict[str, str]] = {}
    for row in field_rows:
        rec_id = str(row["rid"])
        states.setdefault(rec_id, {})[str(row["field_name"])] = str(row["value_state"])
    return rec_rows, states


# The records with no key among ids no head holds: one version each, which nothing
# supersedes or folds and an erasure deletes, so no FINAL; the sort-key prefix (org,
# namespace, schema_name, '') bounds the read.
# `/*key*/` names the namespace alone before each record's newest row is taken, and
# `/*label*/`, the whole label condition, applies to that row, whose label columns the
# inner read selects while the condition reads them (`/*label_columns*/`):
# `label_scope.fill` renders all three.
_ANONYMOUS_RECORDS = """
SELECT rid, memory_key, mid, record_json, status, valid_at, valid_to, version, source_class
FROM (
    SELECT toString(record_id) AS rid, memory_key, toString(memory_id) AS mid, record_json,
           status, valid_at, valid_to, updated_at, toString(version) AS version,
           source_class, namespace/*label_columns*/
    FROM loom.memory_records
    WHERE org = {org:String} AND /*key*/ AND schema_name = {schema:String}
      AND memory_key = '' AND record_id IN {ids:Array(UUID)}
      AND status = 'active' AND tombstoned_at IS NULL
    ORDER BY updated_at DESC
    LIMIT 1 BY record_id
)
WHERE /*label*/"""
_ANONYMOUS_FIELD_STATES = """
SELECT toString(record_id) AS rid, field_name, value_state
FROM loom.memory_record_fields
WHERE org = {org:String} AND /*key*/ AND schema_name = {schema:String}
  AND record_id IN {ids:Array(UUID)} AND tombstoned_at IS NULL
LIMIT 1 BY record_id, field_name"""


async def _heads_by_ids(
    org: str, namespace: str, record_ids: list[str], schema_name: str
) -> list[MemoryRecordRow]:
    """Under Postgres, the active records of `record_ids`: their heads, and the records of
    the schema with no key, which have none and are read from ClickHouse under the
    request's label scope (a Postgres head is judged by its writer's memory row, not by the
    label it stores). An id the scan found active that Postgres has since superseded has no
    head and is left out, as the next scan leaves it out."""
    heads, states = await pg_records.heads_by_ids(org, namespace, record_ids)
    held = {str(h["rid"]) for h in heads}
    missing = sorted({r for r in record_ids if r not in held})
    rows: list[dict[str, Any]] = [{**h, "status": "active"} for h in heads]
    if missing and schema_name:
        params: dict[str, Any] = {"org": org, "schema": schema_name, "ids": missing}
        label = await label_scope.scope(org, [namespace])
        anonymous = await get_client().query_all(
            label_scope.fill(_ANONYMOUS_RECORDS, label, params), params=params
        )
        if anonymous:
            params["ids"] = [str(r["rid"]) for r in anonymous]
            states_sql = label_scope.fill(_ANONYMOUS_FIELD_STATES, label, params)
            for f in await get_client().query_all(states_sql, params=params):
                states.setdefault(str(f["rid"]), {})[str(f["field_name"])] = str(f["value_state"])
            # The read names no schema column: each record is of the schema it was read by.
            rows += [{**r, "schema_name": schema_name} for r in anonymous]
    return [_record_out(r, states) for r in rows]


def _record_out(row: Mapping[str, Any], states: Mapping[str, dict[str, str]]) -> MemoryRecordRow:
    """A record as its reads serve it, named by its schema and by the class it stores
    (`fenced_class`: a record written before records stored one is copied), with a
    decision's maker as every decision read serves it (`served_record`)."""
    try:
        record = json.loads(str(row.get("record_json") or "{}"))
    except json.JSONDecodeError:
        record = {}
    rid, schema = str(row["rid"]), str(row.get("schema_name") or "")
    record, field_states = served_record(schema, record, states.get(rid, {}))
    return MemoryRecordRow(
        record_id=rid,
        schema_name=schema,
        memory_key=str(row.get("memory_key") or ""),
        memory_id=str(row.get("mid") or ""),
        record=record,
        field_states=field_states,
        status=row["status"],
        valid_at=row.get("valid_at"),
        valid_to=row.get("valid_to"),
        version=None if row.get("version") is None else str(row["version"]),
        source_class=copied_class(fenced_class(str(row.get("source_class") or ""))),
    )


async def handle_memory_record_query(
    input: MemoryRecordQueryInput,
) -> MemoryRecordQueryOutput:
    instants = resolve_instants(known_as_of=input.known_as_of, as_of=input.as_of, now=utc_now())
    if instants is not None:
        if reach.narrowed():
            # The past-time block says nothing of what an audience withheld.
            raise AuthInsufficientError(
                "memory.record.query with known_as_of or as_of cannot keep its answer to an "
                "audience; call it without the time field or without the audience",
                reason="audience_unsupported",
            )
        return await query_at(input, instants)
    if reach.narrowed():
        return await _query_for_audience(input)
    label = await label_scope.scope(input.org, [input.namespace])
    rows = await _matching(input, label)
    served = await _served_page(input, rows)
    return MemoryRecordQueryOutput(
        rows=served, truncated=len(rows) > input.limit, coverage=present_read_coverage(len(served))
    )


async def _query_for_audience(input: MemoryRecordQueryInput) -> MemoryRecordQueryOutput:
    """memory.record.query for an audience that narrows the read: the records written for
    no one user that the request's label scope, what both the caller and the audience
    read, admits, with what that cost the page counted beside it (`_beside_audience_cost`)
    among the rows the page would have held (`_near_page`)."""
    with coverage_tally.collect() as tally:
        label = await label_scope.scope(input.org, [input.namespace])
        rows, cost = await _beside_audience_cost(
            label,
            _matching(input, label, shared=True),
            functools.partial(record_query.audience_cost, input, label),
            "memory.record.query",
        )
        page = rows[: input.limit]
        served = await _served_page(input, rows)
        lost = cost is not None and _count_audience_cost(
            input.namespace, label, _near_page(page, cost, input.limit), "record_id"
        )
    return MemoryRecordQueryOutput(
        rows=served,
        truncated=len(rows) > input.limit,
        coverage=present_read_coverage(len(served), tally=tally, lost=lost),
    )


async def _matching(
    input: MemoryRecordQueryInput, label: label_scope.LabelScope, *, shared: bool = False
) -> list[dict[str, Any]]:
    """The records the query matches under `label`, `input.limit` + 1 at most
    (`_build_record_query`): a decision statement, since it judges the records by their
    writers' memory rows. The read is admitted (`admit_record_read`) once the statement
    is built, so a malformed query answers its 400 before any wait."""
    sql, params = _build_record_query(input, label, shared=shared)
    await admit_record_read(input.org, input.namespace, label)
    # the caller's filters shape the statement: the caller-shaped ceilings apply
    with caller_shaped(), decision_reads():
        return await get_client().query_all(sql, params=params)


async def _served_page(
    input: MemoryRecordQueryInput, rows: Sequence[Mapping[str, Any]]
) -> list[MemoryRecordRow]:
    """The records of the first `input.limit` of `rows`, whole, in the order of `rows`,
    which bounded the page (`_build_record_query`) and holds only records the request
    reads: records updated in one second come back from their read by id in any order, and
    a cut reply's replay serves from a position in this one."""
    page = rows[: input.limit]
    at = {str(r["record_id"]): n for n, r in enumerate(page)}
    served = await _records_by_ids(
        input.org,
        input.namespace,
        list(at),
        schema_name=input.schema_name,
    )
    return sorted(served, key=lambda r: at[r.record_id])


async def handle_memory_record_history(
    input: MemoryRecordHistoryInput,
) -> MemoryRecordHistoryOutput:
    """The versions of the record the request reads, newest first. The erasure fence is
    read after the statements (`past_time._fence`), so an erasure that started while they
    ran is seen. A record whose writer the fence holds answers as one never written, with
    no version served or counted, as memory.history drops a fenced key. That covers the
    erased user's records, the decision extractor's under a speaker erasure whose
    decisions reach the namespace, and every record under an erasure of the namespace
    (`past_time.Fence.drops_writer`). A ledger that fails fails the request. The store
    figures are held back for every request, before the first statement
    (`request_work.withhold_store_parts`): the versions are read by the namespace's name
    and the record's id, whose granule can hold versions of the derived shadow beside
    them, the statement reads the versions of the record's writer's memory row, and a
    scope that leaves out rows first reads the record and its writer's row, where an
    unknown id finds neither and reads the versions. No read waits at a delivery barrier:
    under the Postgres authority the record is judged by its head there
    (`pg_records.hidden_heads`), by the versions of its writer's memory row ClickHouse
    holds and by that row's head there (`record_query.served_by_authority`)."""
    started_s = int(time.time())
    ids = [input.record_id]
    # A read of a record's history reports no store figures.
    request_work.withhold_store_parts()
    if not reach.narrowed():
        rows, states = await _record_rows(input.org, input.namespace, ids, history=True)
        fence = await past_time._fence(input.org, input.namespace, started_s)
        served = [_record_out(r, states) for r in _unfenced_versions(rows, fence)]
        return MemoryRecordHistoryOutput(rows=served, coverage=present_read_coverage(len(served)))
    # For an audience that narrows the read: the versions written for no one user that
    # the request's label scope admits, with what that cost the history counted beside them.
    with coverage_tally.collect() as tally:
        label = await label_scope.scope(input.org, [input.namespace])
        (rows, states), cost = await _beside_audience_cost(
            label,
            _record_rows(input.org, input.namespace, ids, history=True, shared=True),
            functools.partial(
                record_query.history_audience_cost,
                input.org,
                input.namespace,
                input.record_id,
                label,
            ),
            "memory.record.history",
        )
        fence = await past_time._fence(input.org, input.namespace, started_s)
        served = [_record_out(r, states) for r in _unfenced_versions(rows, fence)]
        lost = cost is not None and _count_audience_cost(
            input.namespace, label, _unfenced_versions(cost, fence), "version"
        )
    return MemoryRecordHistoryOutput(
        rows=served, coverage=present_read_coverage(len(served), tally=tally, lost=lost)
    )


def _unfenced_versions(
    rows: Iterable[Mapping[str, Any]], fence: past_time.Fence
) -> list[Mapping[str, Any]]:
    """The record versions of `rows` whose writer `fence` does not hold."""
    return [
        r
        for r in rows
        if not fence.drops_writer(str(r["identity_agent"]), str(r["user_id"]), str(r["session_id"]))
    ]


async def _beside_audience_cost[T](
    label: label_scope.LabelScope,
    read: Awaitable[T],
    cost: Callable[[], Awaitable[list[dict[str, Any]]]],
    provider: str,
) -> tuple[T, list[dict[str, Any]] | None]:
    """`read`, and beside it `cost()`, the rows a read for an audience left out of it
    (`coverage_tally.count_beside`): None when that count failed or was not sent, which
    marks the open tally. A scope that leaves out rows by their removals
    (`LabelScope.narrows`) also judges a record by the label of its writer's memory row
    (`record_query.hidden_records`), which no count reads, so none is sent under it and
    the tally is marked. A count sent leaves out the record of a memory whose row is
    `high` in any version, as the read does (`record_query.audience_cost`,
    `history_audience_cost`)."""
    if label.narrows:
        coverage_tally.note_audience_uncounted()
        return await read, None
    return await coverage_tally.count_beside(read, cost, provider=provider, slots=1)


def _near_page(
    page: Sequence[Mapping[str, Any]], cost: Sequence[Mapping[str, Any]], limit: int
) -> Sequence[Mapping[str, Any]]:
    """The rows of `cost`, ordered as the query's page, that the page would have held: of
    its first `limit`, those updated no earlier than the last row of a full `page`, every
    one when the page is shorter."""
    if len(page) < limit:
        return cost[:limit]
    floor = page[-1]["updated_at"]
    return [r for r in cost[:limit] if r["updated_at"] >= floor]


def _count_audience_cost(
    namespace: str, scope: label_scope.LabelScope, cost: Iterable[Mapping[str, Any]], key: str
) -> bool:
    """Count under `withheld.label` in the open tally, by their `key`, the rows of `cost`
    written for no one user, which are of the label sets `scope` withheld for the request's
    audience, and settle the shadows of those sets (`LabelScope.withhold`). Returns whether
    any row of `cost` is written for one user, which no count covers."""
    rows = list(cost)
    shared = {(namespace, str(r[key])) for r in rows if r["user_id"] == SENTINEL}
    coverage_tally.add_withheld("label", shared)
    coverage_tally.labels_counted(scope.withhold)
    return any(r["user_id"] != SENTINEL for r in rows)


async def handle_memory_record_conflicts(
    input: MemoryRecordConflictsInput,
) -> MemoryRecordConflictsOutput:
    """The namespace's record conflicts the request reads both records of
    (`record_query.record_conflicts`), under the erasure fence (`_unfenced_conflicts`), the
    read admitted under the request's label scope before its statement
    (`admit_record_read`: the store figures held back, and under the Postgres authority
    the wait at the namespace's delivery barrier). Under that authority the page is then
    judged by the memory heads there of the writers of the records it quotes
    (`record_query.quoting_served`)."""
    started_s = int(time.time())
    label = await label_scope.scope(input.org, [input.namespace])
    await admit_record_read(input.org, input.namespace, label)
    rows = await _unfenced_conflicts(input, label, started_s)
    # Under the Postgres authority the page is judged by its records' writers' heads there.
    page = await record_query.quoting_served(
        input.org, input.namespace, rows[: input.limit], get_client()
    )

    def _val(raw: Any) -> Any:
        try:
            return json.loads(str(raw)) if raw not in (None, "") else None
        except json.JSONDecodeError:
            return str(raw)

    out = [
        MemoryRecordConflictRow(
            schema_name=str(r["schema_name"]),
            memory_key=str(r["memory_key"]),
            field_name=str(r["field_name"]),
            prior_value=_val(r.get("prior_value")),
            incoming_value=_val(r.get("incoming_value")),
            prior_record_id=str(r["prid"]),
            incoming_record_id=str(r["irid"]),
            prior_memory_id=str(r.get("pmid") or ""),
            incoming_memory_id=str(r.get("imid") or ""),
            detected_at=r.get("detected_at"),
            resolved_at=r.get("resolved_at"),
            source_class=copied_class(fenced_class(str(r.get("source_class") or ""))),
        )
        for r in page
    ]
    return MemoryRecordConflictsOutput(
        rows=served_conflicts(out), truncated=len(rows) > input.limit
    )


async def _unfenced_conflicts(
    input: MemoryRecordConflictsInput, label: label_scope.LabelScope, started_s: int
) -> list[dict[str, Any]]:
    """The conflict rows of the request (`record_query.record_conflicts`) with no record an
    erasure's fence holds, as memory.record.query at a past time drops one
    (`past_time.Fence.drops_writer`): a record of a user a user erasure names, and under
    an erasure of a person's words whose decisions reach the namespace a record the
    decision extractor wrote, which that erasure purges where its decision quotes the
    person. The statement leaves them out before its `LIMIT`, sent again while the ledger
    read after it holds one it did not leave out (`past_time.unfenced_read`, from
    `started_s`, the request's start), so the page and its `truncated` are those of a
    namespace that never held them. Each statement reads the namespace's records, and the
    read was admitted before its first one (`admit_record_read`, which holds the store
    figures back). A fence over the namespace answers as an erased namespace, with no
    row."""

    async def read(users: list[str], extractor: bool) -> list[dict[str, Any]]:
        return await record_query.record_conflicts(
            input, label, users, fenced_extractor=extractor, ch=get_client()
        )

    rows, _ = await past_time.unfenced_read(
        input.org, input.namespace, started_s, read, what="the record conflicts"
    )
    return rows or []


async def record_tally(org: str, namespace: str) -> tuple[int, datetime | None]:
    """How many active records the namespace holds under the request's label scope, and
    the newest write."""
    return await active_record_tally(org, namespace)


async def shared_record_count(org: str, namespace: str) -> int:
    """How many active records of the namespace are written for no one user."""
    return await record_query.shared_record_count(org, namespace)
