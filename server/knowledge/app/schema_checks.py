"""knowledge.schema_checks.set, knowledge.schema_checks.get and
knowledge.schema_checks.list.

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

Whoever reads the namespace reads its checks. `get` answers one target's check and
`list` every attached check of the namespace, each with a state derived from the
target's live head on that read and stored nowhere. Neither reads the registration, so
its name is all of it an answer can carry, and no answer carries a content hash. A
check's state changes no read, rank, approval or review of its target.

Every statement on the table runs under `own_write_reads()`: a call that lands on
another replica than the last write still reads it.
"""

from __future__ import annotations

import json
import time
import uuid
from collections import Counter
from datetime import datetime
from typing import Any

from server.auth.context import current_auth
from server.core import lease_writes, leases
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import as_aware_utc, naive_utc_now, to_naive_utc
from server.core.errors import (
    LoomServerError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_schema_checks import (
    SchemaCheckCounts,
    SchemaCheckGetInput,
    SchemaCheckGetOutput,
    SchemaCheckItem,
    SchemaCheckListInput,
    SchemaCheckListOutput,
    SchemaCheckObject,
    SchemaCheckSetInput,
    SchemaCheckSetOutput,
    SchemaCheckSummary,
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


def _target(input: SchemaCheckSetInput | SchemaCheckGetInput) -> _Target:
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


async def handle_schema_checks_get(input: SchemaCheckGetInput) -> SchemaCheckGetOutput:
    """The target's attached check and its state. A target with no check, or whose
    check was detached, is `found: false`, and its head is not read."""
    target = _target(input)
    org, ns = input.org, input.namespace
    with own_write_reads():
        newest = await store.newest_definition_event(org, ns, *target)
    if newest is None or newest["event"] != rules.DEFINE:
        return SchemaCheckGetOutput(found=False)
    head = (await _heads(org, ns, [target]))[target]
    return SchemaCheckGetOutput(
        found=True,
        item=_item(
            target,
            str(newest["source_name"]),
            [rules.DeclaredObject(**o) for o in json.loads(newest["objects"])],
            definition_id=str(newest["definition_id"]),
            defined_by=str(newest["actor"]),
            defined_at=to_naive_utc(newest["at"]),
            state=rules.state_of(head, str(newest["target_sha256"])),
        ),
    )


async def handle_schema_checks_list(input: SchemaCheckListInput) -> SchemaCheckListOutput:
    """Every attached check of the namespace in the statement's order (target_kind,
    target_key, agent), each with its state. The counts cover every attached check;
    `state` filters the items alone. A result that reaches the read's bound fails the
    call: a cut list is never served as the whole."""
    org, ns = input.org, input.namespace
    with own_write_reads():
        rows = await store.attached(org, ns, rules.MAX_CHECKS + 1)
    if len(rows) > rules.MAX_CHECKS:
        raise LoomServerError(f"{ns} holds more schema checks than one list reads")
    # A kind a newer build wrote is no target this build can read a head of.
    rows = [r for r in rows if r["target_kind"] in rules.TARGET_KINDS]
    heads = await _heads(org, ns, [_row_target(r) for r in rows])
    items = [_summary(r, heads[_row_target(r)]) for r in rows]
    keep = set(input.state)
    return SchemaCheckListOutput(
        items=[i for i in items if not keep or i.state in keep],
        counts=SchemaCheckCounts(total=len(items), by_state=dict(Counter(i.state for i in items))),
    )


def _row_target(row: dict[str, Any]) -> _Target:
    return (row["target_kind"], str(row["target_key"]), str(row["agent"]))


def _summary(row: dict[str, Any], head: Head) -> SchemaCheckSummary:
    """A list item from one row of the namespace statement, whose `d` is the target's
    newest definition: (event, event_id, at, target_sha256, target_version,
    source_name). A `define` row is its own event, so its `event_id` is the
    definition's id."""
    _event, definition_id, at, target_sha256, _version, source = row["d"]
    kind, key, agent = _row_target(row)
    state = rules.state_of(head, str(target_sha256))
    return SchemaCheckSummary(
        target_kind=kind,
        target_key=key,
        agent=agent,
        source=str(source),
        definition_id=str(definition_id),
        defined_at=as_aware_utc(to_naive_utc(at)),
        of_current_content=state == "never_run",
        state=state,
    )


async def _heads(org: str, ns: str, targets: list[_Target]) -> dict[_Target, Head]:
    """The live head of each target: the memories in one read, the documents in
    another, and no read for a kind with no target. A memory revised while it is read,
    or one ClickHouse does not hold yet, raises the 503 of `stewardship_heads`."""
    memories = [(agent, key) for kind, key, agent in targets if kind == "memory"]
    uris = [key for kind, key, _ in targets if kind == "document"]
    by_key = await stewardship_heads(org, ns, memories) if memories else {}
    by_uri = await document_reads.document_heads(org, ns, uris) if uris else {}
    return {
        (kind, key, agent): (
            by_key[(agent, key)] if kind == "memory" else document_head_of(by_uri.get(key))
        )
        for kind, key, agent in targets
    }


async def _reviewable_head(org: str, ns: str, target: _Target) -> Head:
    """The target's live head, or the refusal of a target that has no hash to bind: the
    same heads and the same refusals as putting an item under stewardship."""
    kind, key, _ = target
    head = (await _heads(org, ns, [target]))[target]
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
    state: rules.State = "never_run",
) -> SchemaCheckItem:
    """The check as an answer serves it. A set leaves `state` out: its definition was
    written for, or equals one written for, the content the call just read."""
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
        of_current_content=state == "never_run",
        state=state,
    )


def _now_ms() -> datetime:
    """The clock at the precision the table stores, so a comparison with a stored `at`
    is the comparison ClickHouse makes."""
    now = naive_utc_now()
    return now.replace(microsecond=now.microsecond // 1000 * 1000)
