"""knowledge.schema_checks.set.

A namespace admin attaches a schema check to a shared memory or a document of the
namespace: the databases, tables, columns and types of a registered source the content
depends on. A definition is one appended `define` row of the schema-check table
that binds the content hash the admin read, the registration's name and the declared
objects; an empty `objects` appends a `remove` row that ends it. The credential stays
in the registration: a check stores its name and nothing else of it.

A call runs in this order: the request's own shape; the fleet; the namespace's lease;
for a declaration the registration, its database allowlist, the target's head and the
hash; the target's newest `define` or `remove` row; the ceiling; the fenced write. The
answer is built from what the call read and the row it writes, so no read follows the
insert.

The target's head is read by the readers stewardship uses, so a check and a review
bind the same hash and refuse the same targets. Only a head is read: no stewardship
state is derived here.

Every statement on the table runs under `own_write_reads()`: a call that lands on
another replica than the last write still reads it.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime
from typing import Any

from server.auth.context import current_auth
from server.core import lease_writes, leases
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import as_aware_utc, naive_utc_now, to_naive_utc
from server.core.errors import (
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_schema_checks import (
    SchemaCheckItem,
    SchemaCheckObject,
    SchemaCheckSetInput,
    SchemaCheckSetOutput,
)
from server.knowledge.app import document_reads
from server.knowledge.app.gaps import erasure_since
from server.knowledge.domain import schema_checks as rules
from server.knowledge.store import query_history as registrations
from server.knowledge.store import schema_checks as store
from server.memory.app.provenance import label_actor
from server.memory.app.stewardship import stewardship_heads
from server.memory.domain.provenance import source_class_for
from server.memory.domain.stewardship import (
    REVIEWED_VALUE_MAX_BYTES,
    Head,
    document_head_of,
    next_at,
)

# The first build whose erasure has a step for the schema-check table: the number
# of the migration that makes it (tests/unit/test_schema_check_set.py ties it to
# the file).
SCHEMA_CHECKS_MIGRATION = 157
# A target as the table keys it: (target_kind, target_key, agent). A document's key is
# its `source_uri` and its agent is '-': the address of a document names no agent.
_Target = tuple[rules.TargetKind, str, str]


async def require_fleet() -> None:
    """Refuse a write while a live replica predates the table: its erasure has no step
    for the rows, and an unread fleet refuses."""
    from server.auth.machines import fleet_at

    if not await fleet_at(get_client(), SCHEMA_CHECKS_MIGRATION):
        raise OverloadedError(
            "not every replica records schema checks; retry after the rollout", retry_after_s=30
        )


def _target(input: SchemaCheckSetInput) -> _Target:
    """The target a call addresses. A document is addressed by its `source_uri` alone,
    whatever `agent` the call carries: the SDK, the CLI and MCP put the caller's agent
    on a call that leaves it out."""
    if not input.target_key:
        raise ValidationError(
            "target_key: a document target names its source_uri"
            if input.target_kind == "document"
            else "target_key: a memory target names its key"
        )
    if input.target_kind == "document":
        return ("document", input.target_key, "-")
    return ("memory", input.target_key, input.agent)


def _refuse_malformed(input: SchemaCheckSetInput) -> None:
    """The rules a request breaks whatever is stored. In the handler, not a model
    validator: the transport validates a body before it authorizes the caller."""
    if not input.objects:
        return
    if input.if_match_sha256 is None:
        raise ValidationError(
            "if_match_sha256: a check binds the content_sha256 served with the content"
        )
    if not input.source:
        raise ValidationError("source: a check names a registered source of the namespace")


async def handle_schema_checks_set(input: SchemaCheckSetInput) -> SchemaCheckSetOutput:
    """Attach, change or detach the target's check. One call at a time in a namespace:
    the reads and the write run under the namespace's lease, so the equal-definition
    answer and the ceiling are exact."""
    started = int(time.time())
    target = _target(input)
    _refuse_malformed(input)
    await require_fleet()
    org, ns = input.org, input.namespace
    async with leases.holding(f"schema_checks.set/{org}/{ns}", ttl_s=30) as held:
        if not held:
            raise OverloadedError(
                "schema checks of this namespace are being changed", retry_after_s=1
            )
        await require_fleet()
        if not input.objects:
            return await _detach(org, ns, target, started)
        return await _attach(input, target, started)


async def _attach(
    input: SchemaCheckSetInput, target: _Target, started: int
) -> SchemaCheckSetOutput:
    org, ns, source = input.org, input.namespace, input.source
    registration = await registrations.find(org, ns, source)
    if registration is None or registration["tombstoned_at"] is not None:
        raise ValidationError(f"source: {source} is not a registered source of {ns}")
    declared = rules.canonical(
        [(o.database, o.table, o.column, o.type) for o in input.objects],
        registration["databases"],
    )
    head = await _reviewable_head(org, ns, target)
    if head.content_sha256 != input.if_match_sha256:
        raise PreconditionFailedError(
            "the content changed since it was read; read it again and attach the check to "
            "what it says",
            current_sha256=head.content_sha256,
        )
    with own_write_reads():
        newest = await store.newest_definition_event(org, ns, *target)
    objects = rules.encode(declared)
    attached = newest is not None and newest["event"] == rules.DEFINE
    if (
        newest is not None
        and attached
        and (newest["objects"], newest["source_name"], newest["target_sha256"])
        == (objects, source, head.content_sha256)
    ):
        return SchemaCheckSetOutput(
            changed=False,
            item=_item(
                target,
                source,
                declared,
                definition_id=str(newest["definition_id"]),
                defined_by=str(newest["actor"]),
                defined_at=to_naive_utc(newest["at"]),
            ),
        )
    if not attached:
        await _admit(org, ns)
    definition_id, actor = str(uuid.uuid4()), label_actor()
    at = next_at(_now_ms(), to_naive_utc(newest["at"]) if newest is not None else None)
    await _write(
        store.define_row(
            org,
            ns,
            target,
            at=at,
            definition_id=definition_id,
            target_sha256=head.content_sha256,
            target_version=head.version,
            source_name=source,
            objects=objects,
            actor=actor,
            source_class=source_class_for(default="asserted"),
        ),
        started,
    )
    return SchemaCheckSetOutput(
        changed=True,
        item=_item(
            target, source, declared, definition_id=definition_id, defined_by=actor, defined_at=at
        ),
    )


async def _detach(org: str, ns: str, target: _Target, started: int) -> SchemaCheckSetOutput:
    """End the target's check. No head is read, so a check whose target is gone can be
    detached; with no check attached nothing is written."""
    with own_write_reads():
        newest = await store.newest_definition_event(org, ns, *target)
    if newest is None or newest["event"] != rules.DEFINE:
        return SchemaCheckSetOutput(changed=False)
    await _write(
        store.remove_row(
            org,
            ns,
            target,
            at=next_at(_now_ms(), to_naive_utc(newest["at"])),
            definition_id=str(newest["definition_id"]),
            actor=label_actor(),
            source_class=source_class_for(default="asserted"),
        ),
        started,
    )
    return SchemaCheckSetOutput(changed=True)


async def _reviewable_head(org: str, ns: str, target: _Target) -> Head:
    """The target's live head, or the refusal of a target that has no hash to bind: the
    same heads and the same refusals as putting an item under stewardship."""
    kind, key, agent = target
    if kind == "memory":
        head = (await stewardship_heads(org, ns, [(agent, key)]))[(agent, key)]
    else:
        head = document_head_of((await document_reads.document_heads(org, ns, [key])).get(key))
    if head.unavailable == "absent":
        raise NotFoundError(f"no live {kind} {key} in {ns}")
    if head.unavailable == "unhashed":
        raise ValidationError(
            "a document stored without a content hash takes no check; write it again"
        )
    if head.unavailable == "high":
        raise ValidationError("a sensitive memory takes no check")
    if head.unavailable == "size":
        raise ValidationError(
            f"a memory over {REVIEWED_VALUE_MAX_BYTES} bytes takes no check; store it as a document"
        )
    return head


async def _admit(org: str, ns: str) -> None:
    """A target that has no check fits under the namespace's ceiling. Read under the
    namespace's lease, so concurrent calls cannot pass it."""
    with own_write_reads():
        rows = await store.attached(org, ns, rules.MAX_CHECKS + 1)
    if len(rows) >= rules.MAX_CHECKS:
        raise ValidationError(f"{ns} has {rules.MAX_CHECKS} schema checks; detach one first")


async def _write(row: dict[str, Any], started: int) -> None:
    """Insert the row behind the erasure fence: the namespace's and the caller's
    erasures take the same lease, so a row is never written into a scope an erasure
    reached since the call began."""
    org, ns = row["org"], row["namespace"]
    auth = current_auth()
    caller = {auth.subject} if auth is not None and auth.subject else set()
    async with lease_writes.fenced(rules.writer_lease_name(org)) as uncertain:
        if await erasure_since(org, ns, started, caller):
            raise ValidationError(
                "an erasure reached this namespace or the caller; retry the change"
            )
        uncertain(True)
        await store.insert_event(row)
        uncertain(False)


def _item(
    target: _Target,
    source: str,
    declared: list[rules.DeclaredObject],
    *,
    definition_id: str,
    defined_by: str,
    defined_at: datetime,
) -> SchemaCheckItem:
    """The check a set answers: it was written for, or equals one written for, the
    content the call just read, so it is of the current content."""
    kind, key, agent = target
    return SchemaCheckItem(
        target_kind=kind,
        target_key=key,
        agent=agent,
        source=source,
        objects=[
            SchemaCheckObject(database=o.database, table=o.table, column=o.column, type=o.type)
            for o in declared
        ],
        definition_id=definition_id,
        defined_by=defined_by,
        defined_at=as_aware_utc(defined_at),
        of_current_content=True,
    )


def _now_ms() -> datetime:
    """The clock at the precision the table stores, so a comparison with a stored `at`
    is the comparison ClickHouse makes."""
    now = naive_utc_now()
    return now.replace(microsecond=now.microsecond // 1000 * 1000)
