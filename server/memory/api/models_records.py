"""Schema-grounded memory records.

These ops sit beside free-form `memory.*`: schemas define flat, agent-facing
record contracts; records store exact fields with explicit value/unknown/
rejected/absent states so reads can answer predicate/state questions without
re-parsing prose. Handlers live in `server/memory/app/records.py`.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, PrivateAttr, field_validator, model_validator

from server.core.content_tag import CONTENT
from server.core.input_bounds import ClosedModel
from server.core.read_envelope import AudienceEcho, AudienceInput, Coverage
from server.memory.api.models_common import IdentityName, RecordTime
from server.memory.api.models_labels import LabelFields, LabelReply
from server.memory.domain.labels import LabelSet
from server.memory.domain.provenance import DeclaredSourceClass
from server.operations.arguments import PerItemInput
from server.operations.base import MCP_HIDDEN
from server.operations.reply_shape import ReplyResume

SchemaFieldType = Literal["string", "number", "integer", "boolean"]


def schema_field_type(name: str) -> SchemaFieldType:
    """`name` as the field type the schema ops accept; ValueError for any other."""
    match name:
        case "string" | "number" | "integer" | "boolean":
            return name
    raise ValueError(f"unsupported schema field type {name!r}")


class SchemaFieldInput(BaseModel):
    name: str
    type: SchemaFieldType = "string"
    required: bool = False
    # Identity fields derive the record's memory_key when the caller supplies
    # none: blake2b over their canonicalised values, per field kind
    # (memory/domain/record_identity.py). An identity field is implicitly
    # required with a concrete value; a record missing one is rejected, never
    # repaired.
    identity: bool = False
    enum_values: list[str] = Field(default_factory=list, fail_fast=True)
    # Constraints enforced at memory.record.write. Strings: `pattern` (RE2
    # syntax, which has no backreference or lookaround; searched anywhere in
    # the value, so `^...$` holds it to the whole value), `min_length` /
    # `max_length`. Numbers and integers: `min_value` / `max_value`
    # (inclusive). A declaration on the wrong type, a pattern RE2 refuses,
    # or inverted bounds is rejected at register.
    pattern: str = ""
    min_length: int | None = Field(default=None, ge=0)
    max_length: int | None = Field(default=None, ge=0)
    min_value: float | None = None
    max_value: float | None = None
    description: str = ""


class SchemaLinkInput(ClosedModel):
    # The relation from the item a record names to the record: a relation this namespace
    # has registered (an inverse spelling or an alias is accepted), never a derived one.
    relation: str = Field(min_length=1, max_length=64)
    # The string identity field that holds the item's address (scheme:rest), such as
    # issue://example/app/2.
    address_field: str = Field(min_length=1, max_length=64)
    # The string field whose value titles the finding where its link is read; default: the
    # first required string field that is not an identity field.
    title_field: str | None = Field(default=None, min_length=1, max_length=64)


class MemorySchemaRegisterInput(BaseModel):
    org: str
    namespace: str
    # The schema's name; memory.record.write and queries address it by this name.
    name: str
    # Free text stored with the schema and returned by memory_schema.list.
    description: str = ""
    # The field contracts (1–64); a bad type, constraint or pattern is rejected at register.
    fields: list[SchemaFieldInput] = Field(min_length=1, max_length=64)
    # Author fallback, stored only when the request has no principal to stamp.
    created_by: str = ""
    # For `memory_schema.register`, `active` is writable at once and `proposed` waits
    # for approval; `memory_schema.propose` always stores `proposed`, regardless of this field.
    status: Literal["active", "proposed"] = "active"
    # Each record of the schema reads as a lead link from the item its address_field names
    # to the record, attributed to the writing agent; a namespace admin confirms it with
    # knowledge.links.confirm. Not on a built-in record kind's schema. Default: none.
    link: SchemaLinkInput | None = None


class MemorySchemaRegisterOutput(BaseModel):
    # The new schema's id; every register call mints a fresh one.
    schema_id: str
    # The schema name, echoed.
    name: str
    # How many fields the schema declares.
    field_count: int
    # The stored status: `active` or `proposed` for `memory_schema.register`,
    # always `proposed` for `memory_schema.propose`.
    status: str


class MemorySchemaListInput(ReplyResume, PerItemInput, AudienceInput):
    org: str
    namespace: str
    # False lists `active` schemas only; True lists every non-tombstoned status.
    include_proposed: bool = False
    # At most this many schemas (1–500), ordered by name.
    limit: int = Field(default=100, ge=1, le=500)


class SchemaFieldOutput(BaseModel):
    name: str
    type: str
    required: bool
    identity: bool = False
    enum_values: list[str] = Field(default_factory=list)
    # The stored constraints object; {} when the field declares none.
    constraints: dict[str, Any] = Field(default_factory=dict)
    description: Annotated[str, CONTENT] = ""


class MemorySchemaSummary(BaseModel):
    schema_id: str
    name: str
    description: Annotated[str, CONTENT] = ""
    status: str = "active"
    fields: list[SchemaFieldOutput] = Field(default_factory=list)
    # The declared link, with the title field register chose; null for none, or for one
    # this build cannot read.
    link: SchemaLinkInput | None = None


class MemorySchemaListOutput(AudienceEcho):
    # The namespace's schemas with their fields, ordered by name.
    schemas: list[MemorySchemaSummary]


class MemorySchemaDecisionInput(BaseModel):
    org: str
    namespace: str
    # The schema to decide on, by name.
    name: str
    # `approve` makes the schema `active`; `reject` marks it `rejected`.
    decision: Literal["approve", "reject"]
    # Reviewer fallback, stored only when the request has no principal to stamp.
    reviewed_by: str = ""


class MemorySchemaDecisionOutput(BaseModel):
    # The schema name, echoed.
    name: str
    # The status now stored (`active` or `rejected`); empty when no schema has the name.
    status: str
    # False when no schema has the name and nothing was written.
    updated: bool


def _uuid_or_none(v: object, message: str) -> str | None:
    """`v` as a UUID's text, None when empty; ValueError(`message`) for any other text."""
    text = "" if v is None else str(v).strip()
    if not text:
        return None
    try:
        return str(uuid.UUID(text))
    except ValueError as e:
        raise ValueError(message) from e


class RecordFieldInput(BaseModel):
    value: str | int | float | bool | None = None
    state: Literal["value", "unknown", "rejected", "absent"] = "value"
    # A memory.evidence id (UUID). The column is Nullable(UUID), so an empty
    # or free-text id would fail the whole write in ClickHouse. Empty means
    # none; anything else must parse as a UUID and is refused at the wire.
    evidence_id: str | None = None

    @field_validator("evidence_id", mode="before")
    @classmethod
    def _evidence_id_is_uuid_or_none(cls, v: object) -> str | None:
        return _uuid_or_none(
            v, "evidence_id must be a UUID returned by memory.evidence, or omitted"
        )


class MemoryRecordWriteInput(LabelFields, PerItemInput, AudienceInput):
    org: str
    namespace: str
    # An `active` schema of the namespace, else 404 SCHEMA_NOT_FOUND.
    schema_name: str
    # The logical key; empty derives it from identity fields, or leaves the record anonymous.
    memory_key: str = ""
    # The id (UUID) of the memory row this record cites, empty for none; stored on the
    # record and on its conflict rows.
    memory_id: str | None = None
    agent: str = ""
    user_id: IdentityName = "-"
    session_id: IdentityName = "-"
    # Field name → value and state; names outside the schema or missing required ones are 400,
    # and a field the server sets 422: a hypothesis record's stated_status, stated_at and
    # stated_by, which a write keeps, or an experiment's assessment_id.
    fields: dict[str, RecordFieldInput] = Field(fail_fast=True)
    # When the fact became true in the world, between 1970 and 2106; closes the superseded
    # record's `valid_to`.
    valid_at: RecordTime | None = None
    # When the fact stops being true, between 1970 and 2106; None = open-ended.
    valid_to: RecordTime | None = None
    # Seconds from the write until the record ends, 60 to ten years, sent instead of
    # `valid_to` and refused for a requirement, hypothesis, experiment or decision record:
    # the server stores `valid_to` as the write time plus this. None = no end.
    ttl_seconds: int | None = Field(default=None, ge=60, le=3650 * 86_400)
    # The `version` memory.record.query served for the key's active record, or "absent"
    # for a key it served none: the write is refused 409 PRECONDITION_FAILED when the
    # active record the caller is served differs. None writes unconditionally.
    if_record_version: str | None = Field(
        default=None, max_length=24, pattern=r"^(absent|[0-9]{1,20})$"
    )
    # Declare that this record was derived from other content (`derived`) or came from
    # outside Loom (`external`, `imported`), whose text is then fenced as data where a
    # model reads it. The server stores `asserted` otherwise; a body may only downgrade.
    # Default none.
    source_class: DeclaredSourceClass | None = Field(default=None, json_schema_extra=MCP_HIDDEN)

    # Refused at the wire, as in both modes the record's Nullable(UUID) column cannot hold
    # it: no statement is sent for a write that would fail.
    # The label the wire handler computed for the write, and the removal entries the
    # stored record carries: not on the wire, read by the op's audit row.
    _label: LabelSet | None = PrivateAttr(default=None)
    _stored_removals: tuple[str, ...] = PrivateAttr(default=())

    @field_validator("memory_id", mode="before")
    @classmethod
    def _memory_id_is_uuid_or_none(cls, v: object) -> str | None:
        return _uuid_or_none(v, "memory_id must be a memory id (a UUID), or omitted")

    @model_validator(mode="after")
    def _one_end(self) -> MemoryRecordWriteInput:
        if self.valid_to is not None and self.ttl_seconds is not None:
            raise ValueError("send valid_to or ttl_seconds, not both")
        return self


class FindingLink(BaseModel):
    # The relation as the namespace stores it.
    relation: str
    # The link's start, canonical: the item the record names, or the record itself when
    # the schema's relation is an inverse spelling, whose ends are stored swapped.
    from_address: str
    # The link's end, canonical: the record itself, record:<namespace>/<schema>/<memory_key>
    # with each part percent-encoded, or the item for an inverse spelling.
    to_address: str


class MemoryRecordWriteOutput(LabelReply, AudienceEcho):
    # The new record's id; every write mints a fresh one.
    record_id: str
    # Typed field rows written, including fields kept from the record this write folded
    # onto; over the writer's own record of a memory whose row is `high` in any version,
    # the fields the write states.
    field_count: int
    # The logical key the record landed on: the caller's, or one derived from
    # the schema's identity fields, or "" (anonymous — no supersession).
    memory_key: str = ""
    # Where `memory_key` came from: the caller, the identity fields, or none.
    key_source: Literal["caller", "identity", "anonymous"] = "anonymous"
    # What the write changed against the record it folded onto: {agreed,
    # filled_from_prior, added, unioned, changed:[{field, prior, incoming}]};
    # empty when there was none. `filled_from_prior` names the fields the write
    # left empty that the stored record kept, and `unioned` the lists it joined;
    # a write stored whole names neither: a decision, requirement, hypothesis or
    # experiment record, one over another user's record, and under Postgres one
    # over another writer's labelled head. `changed` are the real
    # disagreements, also written to loom.memory_record_conflicts
    # (memory.record.conflicts lists them). Over the record of a memory whose
    # row is `high` in any version, which memory.record.query,
    # memory.record.history, memory.record.conflicts and the search records
    # leg leave out, `fold` is empty and no conflict row is written.
    fold: Annotated[dict[str, Any], CONTENT] = Field(default_factory=dict)
    # The record this write folded onto, now `superseded`; empty when there was none, as
    # when the key's active record had passed its `valid_to`, and over another writer's
    # record of a memory whose row is `high` in any version.
    superseded_record_id: str = ""
    # Field disagreements with the record this write folded onto, written to the conflicts
    # table; 0 over the record of a memory whose row is `high` in any version.
    conflicts: int = 0
    # The lead link the record asserts when its schema declares `link`; left out otherwise,
    # and when a later write of the key stored its record first, which links the key.
    finding: FindingLink | None = Field(default=None, exclude_if=lambda value: value is None)
    # `imported` or `external` when `fold` can hold text copied from outside Loom: the
    # record written or the one it folded onto was copied, or names no class; '' otherwise.
    source_class: str = ""
    # The fields of the record written, and of the record this write folded onto (None for
    # none): not on the wire.
    _fields: dict[str, Any] = PrivateAttr(default_factory=dict)
    _prior_fields: dict[str, Any] | None = PrivateAttr(default=None)
    # Under Postgres with `retire_unless_live`, the record was written retired: its writer
    # had no live row at the key. Not on the wire.
    _retired: bool = PrivateAttr(default=False)
    # The removal entries the record written and its field rows carry. Not on the wire.
    _reach_removed: tuple[str, ...] = PrivateAttr(default=())


class RecordPredicate(BaseModel):
    """Typed predicate over one record field, additive to `filters` (which
    stays exact string-equality). Comparison basis is chosen in priority
    order: number, then bool, then string; if none is set, `value_state`
    selects a state / negative query (e.g. the field is 'unknown' / 'absent').
    `op` applies to the value comparison and defaults to equality."""

    field: str
    op: Literal["eq", "ne", "gt", "gte", "lt", "lte"] = "eq"
    number: float | None = None
    boolean: bool | None = None
    string: str | None = None
    value_state: Literal["value", "unknown", "rejected", "absent"] | None = None


class MemoryRecordQueryInput(ReplyResume, PerItemInput, AudienceInput):
    org: str
    namespace: str
    # The schema whose active records are read.
    schema_name: str
    # Field name → exact string value (state `value`); all must match.
    filters: dict[str, str] = Field(default_factory=dict, fail_fast=True)
    # Typed comparisons or state checks, AND-composed with `filters`.
    predicates: list[RecordPredicate] = Field(default_factory=list, fail_fast=True)
    # A world time: for each logical key, the record that applied then, read from the
    # records' version history; a record whose `valid_to` equals it is outside. None =
    # no bound.
    as_of: datetime | None = None
    # A record time: the records as the query returned them then, read from the records'
    # version history. With `as_of`, what was recorded by then about that world time.
    # None = what is held now.
    known_as_of: datetime | None = None
    # At most this many records (1–1000), most recently recorded first.
    limit: int = Field(default=100, ge=1, le=1000)


class MemoryRecordRow(BaseModel):
    record_id: str
    # The schema the record is written under.
    schema_name: str = ""
    memory_key: str = ""
    memory_id: str = ""
    record: Annotated[dict[str, Any], CONTENT] = Field(default_factory=dict)
    field_states: dict[str, str] = Field(default_factory=dict)
    # The version's lifecycle state; memory.record.query selects active rows, or under
    # `as_of` the record that applied then; history also shows superseded versions and the
    # tombstoned one a decision retirement wrote.
    status: Literal["active", "superseded", "rejected", "tombstoned"] = "active"
    valid_at: datetime | None = None
    valid_to: datetime | None = None
    # The stamp of the version row served, as a decimal string: the `if_record_version`
    # a write over the key's active record sends. The four fields below it are set only
    # by memory.record.query with a time field.
    version: str | None = None
    # When that version was recorded.
    recorded_at: datetime | None = None
    # Under `as_of`, where the record's world start came from: its `valid_at`, or the
    # time it was first written.
    valid_basis: Literal["stated", "first_write"] | None = None
    # `current`: the record has no later version. `changed`: it has one. `deleted`:
    # its newest version is tombstoned.
    since: Literal["current", "changed", "deleted"] | None = None
    # When the record's next version was recorded; None while it has none.
    superseded_at: datetime | None = None
    # `imported` or `external` for a record copied from outside Loom, or one that names no
    # class; '' for any other.
    source_class: str = ""


class MemoryRecordQueryOutput(AudienceEcho):
    # The matching records, most recently recorded first: active ones whose `valid_to` has
    # not passed, or under `as_of` the record that applied then, which may be `superseded`.
    rows: list[MemoryRecordRow]
    # True when more records matched than `limit`.
    truncated: bool = False
    # What the answer covers: the past-time block when `known_as_of` or `as_of` was sent,
    # else the records read and what the request's audience withheld.
    coverage: Coverage | None = None


class MemoryRecordHistoryInput(ReplyResume, PerItemInput, AudienceInput):
    org: str
    namespace: str
    # The record whose stored versions are listed.
    record_id: str
    # Accepted and bounded (1–500), but the handler does not apply it.
    limit: int = Field(default=50, ge=1, le=500)


class MemoryRecordHistoryOutput(AudienceEcho):
    # One row per stored version of the record, newest first.
    rows: list[MemoryRecordRow]
    # What the answer covers: the versions read and what the request's audience withheld.
    coverage: Coverage | None = None


class MemoryRecordConflictsInput(ReplyResume, PerItemInput, AudienceInput):
    """Field-level disagreements recorded when a typed record superseded the
    active record for its logical key: which field, both
    values, both record ids and both citing memories. Filter by schema
    and/or key; open_only hides rows a later write resolved."""

    org: str
    namespace: str
    # Only this schema's conflicts; empty = every schema.
    schema_name: str = ""
    # Only this logical key's conflicts; empty = every key.
    memory_key: str = ""
    # True hides conflicts with a `resolved_at`.
    open_only: bool = True
    # At most this many rows (1–1000), newest detection first.
    limit: int = Field(default=100, ge=1, le=1000)


class MemoryRecordConflictRow(BaseModel):
    schema_name: str
    memory_key: str
    field_name: str
    prior_value: Annotated[Any, CONTENT] = None
    incoming_value: Annotated[Any, CONTENT] = None
    prior_record_id: str
    incoming_record_id: str
    prior_memory_id: str = ""
    incoming_memory_id: str = ""
    detected_at: datetime | None = None
    resolved_at: datetime | None = None
    # `imported` or `external` when either record was copied from outside Loom, or names
    # no class; '' otherwise.
    source_class: str = ""


class MemoryRecordConflictsOutput(AudienceEcho):
    # Field-level disagreements, newest detection first.
    rows: list[MemoryRecordConflictRow]
    # True when more rows matched than `limit`.
    truncated: bool = False
