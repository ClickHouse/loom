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

from server.knowledge.domain.schema_checks import MAX_OBJECTS, TargetKind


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
    # Whether the definition was written for the content the target holds now.
    of_current_content: bool


class SchemaCheckSetOutput(BaseModel):
    # False when the stored check already says what was sent, or a detach found no
    # check: nothing was written.
    changed: bool
    # The attached check; null after a detach.
    item: SchemaCheckItem | None = None
