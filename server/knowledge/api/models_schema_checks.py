"""Wire models of the schema-check ops: what a shared memory or a document of the
namespace declares about a registered source.

A target is `target_kind`, `target_key` and `agent`. It addresses only content the
namespace shares: a target has no `user_id` or `session_id`, so one user's or one
session's memory, and one user's document, is not found. No 2xx answer carries content
or a content hash; an admin reads the hash from `memory.get` or `knowledge.get`, the
reads that enforce access to content, and sends it back as `if_match_sha256`.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from server.knowledge.domain.schema_checks import MAX_OBJECTS, State, TargetKind


class SchemaCheckObject(BaseModel):
    """One column the content depends on."""

    database: str
    table: str
    column: str
    # '' (the column must exist), a type family (`String`, `UInt`, `Int`, `Float`,
    # `DateTime`, `UUID`, `JSON`, `Array(X)`) or an exact type. A `Nullable` or
    # `LowCardinality` wrapper is removed before it is stored.
    type: str = ""


class SchemaCheckSetInput(BaseModel):
    """Attach a schema check to a shared memory or a document: the tables and columns of
    a registered source its content depends on. An empty `objects` detaches the check."""

    org: str
    namespace: str
    # 'memory': a shared memory of the namespace. 'document': a document of the
    # namespace that belongs to no one user.
    target_kind: TargetKind
    # The memory key, or the document's `source_uri`.
    target_key: str
    # The agent of the memory row, part of its address; not read for a document, which
    # is one row whatever agent the call carries.
    agent: str = "-"
    # The `content_sha256` served with the content that was read (memory.get's for a
    # memory, knowledge.get's for a document), required with a non-empty `objects`.
    # Other live content answers 409 with the current hash and writes nothing.
    if_match_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # The name of a source registered for the namespace with knowledge.query_history.add,
    # of either form; required with a non-empty `objects`.
    source: str = Field(default="", max_length=100)
    # The columns the content depends on, at most 200 in at most 20 tables, each in a
    # database of the source; an empty list detaches the check.
    objects: list[SchemaCheckObject] = Field(max_length=MAX_OBJECTS)


class SchemaCheckItem(BaseModel):
    target_kind: TargetKind
    target_key: str
    agent: str = "-"
    # The registration the check names. The check stores the name alone.
    source: str
    # The declaration as it is stored: sorted by database, table and column.
    objects: list[SchemaCheckObject]
    definition_id: str
    # The principal that wrote the definition; '<erased>' after its user was erased.
    defined_by: str
    defined_at: datetime
    # Whether the definition was written for the content the target holds now; false
    # for a `missing` target.
    of_current_content: bool
    # 'missing': the target holds no content a check can bind (it was deleted or
    # superseded, it is one user's, it is a document stored without a content hash, or
    # it is a memory whose hash is withheld). 'out_of_date': the content changed since
    # the definition was written. 'never_run': neither.
    state: State


class SchemaCheckSummary(BaseModel):
    """An attached check as the list serves it: the item without `objects` and
    `defined_by`, which knowledge.schema_checks.get serves."""

    target_kind: TargetKind
    target_key: str
    agent: str = "-"
    source: str
    definition_id: str
    defined_at: datetime
    of_current_content: bool
    state: State


class SchemaCheckSetOutput(BaseModel):
    # False when the stored check already says what was sent, or a detach found no
    # check: nothing was written.
    changed: bool
    # The attached check; null after a detach.
    item: SchemaCheckItem | None = None


class SchemaCheckGetInput(BaseModel):
    """The schema check attached to a shared memory or a document, with its state."""

    org: str
    namespace: str
    # 'memory': a shared memory of the namespace. 'document': a document of the
    # namespace that belongs to no one user.
    target_kind: TargetKind
    # The memory key, or the document's `source_uri`.
    target_key: str
    # The agent of the memory row; not read for a document.
    agent: str = "-"


class SchemaCheckGetOutput(BaseModel):
    # False for a target with no attached check, a detached one included.
    found: bool
    # The attached check with its declared objects and its state; null when `found`
    # is false.
    item: SchemaCheckItem | None = None


class SchemaCheckListInput(BaseModel):
    """Every schema check attached in the namespace, ordered by target, each with its
    state. The list is whole: a namespace holds at most 500 checks."""

    org: str
    namespace: str
    # Only checks in one of these states; empty lists every state.
    state: list[State] = Field(default_factory=list)


class SchemaCheckCounts(BaseModel):
    """Counts over every attached check of the namespace, whatever the `state` filter."""

    total: int = 0
    # Checks per state; a state with no check is left out.
    by_state: dict[str, int] = Field(default_factory=dict)


class SchemaCheckListOutput(BaseModel):
    # The attached checks whose state is in `state`, ordered by target kind, key and
    # agent.
    items: list[SchemaCheckSummary] = Field(default_factory=list)
    # How many checks are attached and how many are in each state, whatever `state`
    # keeps.
    counts: SchemaCheckCounts = Field(default_factory=SchemaCheckCounts)
