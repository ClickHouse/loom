"""Namespace snapshot and restore: a namespace's memories, types, grants and
audit rows as one payload, and that payload written back into a namespace."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple

from server.auth import field_access, identity_index, namespace_rows
from server.auth.grant_claims import account_change
from server.core import grant_cache, org_quota, pg, pg_namespace_types, pg_registry
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now_seconds, to_naive_utc, to_naive_utc_second
from server.core.field_classes import check_defined
from server.core.grant_sql import LIVE_GRANT
from server.core.label_scope import ItemRef
from server.core.principals import is_platform, is_public
from server.erasure.domain.failure_reason import caller_audit_subject
from server.identity.api.models import (
    NamespaceRestoreInput,
    NamespaceRestoreOutput,
    NamespaceSnapshotInput,
    NamespaceSnapshotOutput,
    _SnapshotAuditRow,
    _SnapshotGrantRow,
    _SnapshotItem,
    _SnapshotLabelledRow,
    _SnapshotMemoryRow,
    _SnapshotTypeRow,
)
from server.identity.app import namespace as _registry
from server.identity.app import namespace_kinds, registration
from server.identity.app.restricted_access import named_namespaces
from server.identity.store import grants as grants_repo
from server.identity.store import namespaces as namespaces_repo
from server.memory.app import blacklist_guard
from server.memory.app import snapshot_rows as memory_snapshot
from server.memory.app.copy_rule_audit import (
    audit_names,
    counted_sources,
    held_names_shown,
)
from server.memory.app.namespace_types import declared_row
from server.memory.app.provenance import writer_actor
from server.memory.app.review_routes import refuse_non_person
from server.observability import audit


def snapshot_memory_row(r: Mapping[str, Any]) -> _SnapshotMemoryRow:
    """One loom.memory row (as the memory plane reads it for a snapshot) → the payload model."""
    return _SnapshotMemoryRow(**memory_snapshot.snapshot_fields(r, _SnapshotMemoryRow.model_fields))


def snapshot_labelled_row(r: Mapping[str, Any], items: Sequence[ItemRef]) -> _SnapshotLabelledRow:
    """One per-item row and the items its label carries → the payload model."""
    fields = memory_snapshot.snapshot_fields(r, _SnapshotLabelledRow.model_fields)
    carried = [_SnapshotItem(mirror=i.mirror, source_uri=i.source_uri) for i in items]
    return _SnapshotLabelledRow(**fields, items=carried)


async def handle_namespace_snapshot(
    input: NamespaceSnapshotInput,
) -> NamespaceSnapshotOutput:
    """Read every curated row for one namespace and pack it into a
    portable payload. ADMIN-on-namespace; one row written to
    `loom.namespace_snapshots` for the audit trail. A bulk read: the rows whose label
    carries items or a person's kept entry are the caller's own unless `include_per_item`
    asks for none or for every one its check admits (`snapshot_rows.read_namespace`), and
    every row carries the deployment's seal."""
    import uuid as _uuid

    from server.insights.app.audit import namespace_tail
    from server.memory.app.namespace_types import list_type_configs

    ch = get_client()
    snapshot_id = str(_uuid.uuid4())
    created_at = naive_utc_now_seconds()

    # Memories — active, non-tombstoned; the per-item rows the request's scope serves apart.
    read = await memory_snapshot.read_namespace(ch, org=input.org, namespace=input.namespace)
    memories = [snapshot_memory_row(r) for r in read.rows]
    labelled = [snapshot_labelled_row(r, items) for r, items in read.labelled]
    memory_rows = [*read.rows, *(r for r, _ in read.labelled)]
    # Per-type configs.
    type_dicts = await list_type_configs(input.org, input.namespace)
    types = [_SnapshotTypeRow(**t) for t in type_dicts]

    # Live grants only: the payload row has no status, and a restore writes
    # each one active, so a pending join request would come back as a grant.
    if pg.enabled():
        grant_rows = await pg.fetch_rows(
            "SELECT subject, role, granted_by, field_classes, expires_at, reason"
            " FROM loom.namespace_grants"
            f" WHERE org = $1 AND namespace = $2 AND {LIVE_GRANT}",
            input.org,
            input.namespace,
        )
    else:
        grant_rows = await ch.query_all(
            """
            SELECT subject, role, granted_by, field_classes, expires_at, reason
            FROM loom.namespace_grants FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND {live}
            """.replace("{live}", LIVE_GRANT),
            params={"org": input.org, "ns": input.namespace},
        )
    grants = [
        _SnapshotGrantRow(
            subject=g["subject"],
            role=g["role"],
            granted_by=g.get("granted_by") or "",
            field_classes=list(g.get("field_classes") or []),
            expires_at=g.get("expires_at"),
            reason=g.get("reason") or "",
        )
        for g in grant_rows
    ]

    # Audit tail: the newest include_audit_tail_n rows whose labels the caller's label scope
    # admits, as the memories hold only the rows it admits, read on past those it does not
    # so the count tells nothing of them.
    audit_rows: list[dict[str, Any]] = []
    if input.include_audit_tail_n > 0:
        tail = await namespace_tail(input.org, input.namespace, input.include_audit_tail_n, ch=ch)
        audit_rows = [
            {"ts": a.ts, "event_type": a.event_type, "actor": a.actor, "subject_json": a.subject}
            for a in tail
        ]
    events = [(str(a["event_type"]), str(a.get("subject_json") or "")) for a in audit_rows]
    # A copy's source is named only to a reader of it, in a row's lineage and in the audit
    # tail alike, with one check per source: for any other caller the row carries no
    # lineage, and a restore stores it as an uncopied row. The same check decides which
    # namespaces of a changed default label the tail names, whether it names the other
    # end of a document move, the namespace an earlier restore's snapshot was taken from
    # or the namespace of a forked procedure's original, and which namespaces a
    # declassification dropped. A restricted namespace the caller reads is recorded as
    # one the op named, as `audit.list` and `erasure.export` record it: a lineage or any
    # of those rows can name it.
    named = await named_namespaces(
        input.org,
        [
            *(m.cross_promoted_from_namespace for m in [*memories, *labelled]),
            *(name for event, subject in events for name in audit_names(event, subject, input.org)),
        ],
        op="namespace.snapshot",
        transport="op",
    )
    # The namespaces an account's, a token's or a consent's row lists as held are answered
    # by the caller's read of the whole org, as `audit.list` and `erasure.export` answer
    # them, beside the snapshot's own namespace, which its caller reads and the scope is
    # not asked about: for the tail alone, since a lineage is named by the viewer check.
    held = await held_names_shown(
        input.org, events, op="namespace.snapshot", filed_under=[input.namespace] * len(events)
    )
    told = named | held | {input.namespace}
    # A run's counts over its source, only where the caller holds every removal entry of
    # the source.
    counted = await counted_sources(input.org, events, told, op="namespace.snapshot")
    for m in [*memories, *labelled]:
        if m.cross_promoted_from_namespace and m.cross_promoted_from_namespace not in named:
            m.cross_promoted_from_namespace = m.cross_promoted_from_memory_id = ""
    # Seal each row as the payload serves it, after the lineage cut above.
    memory_snapshot.seal_rows(input.org, input.namespace, [*memories, *labelled])
    audit_tail = [
        _SnapshotAuditRow(
            ts=a["ts"],
            event_type=event,
            actor=a.get("actor") or "",
            # An erasure failure an older build wrote with the driver's text is cut. A
            # repository group edit's member names, the branches a trunk access change
            # wrote, the admins a label settings change names (counted, as for any reader
            # but an admin), an erasure's counts, a source purge's counts, a legal hold op's
            # counts, a source removal's, a retention change's and an exclusion rule's
            # counts, a source exclusion's `retired`, a retirement page's or a released
            # hold's count and address hashes and the documents a write cited are withheld
            # for every caller: the tail leaves the server inside the snapshot, a file read
            # later by people no scope check saw.
            subject_json=caller_audit_subject(
                event,
                subject,
                org=input.org,
                readable_names=told,
                counted_sources=counted,
                withhold_items=True,
            ),
        )
        for a, (event, subject) in zip(audit_rows, events, strict=True)
    ]

    caller = _registry.resolve_subject(input.org)
    await ch.insert(
        "loom.namespace_snapshots",
        [
            {
                "snapshot_id": snapshot_id,
                "org": input.org,
                "source_namespace": input.namespace,
                "created_at": created_at,
                "created_by": caller,
                "include_embeddings": input.include_embeddings,
                "memory_count": len(memories) + len(labelled),
                "type_count": len(types),
                "grant_count": len(grants),
                "audit_tail_count": len(audit_tail),
            }
        ],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )

    # The snapshot carries high rows on purpose, for a restore; each one is audited once the
    # payload is built, so a failed snapshot records no read.
    await audit.emit_many(
        "memory.sensitive_read",
        org=input.org,
        namespace=input.namespace,
        actor=writer_actor("-"),
        subjects=[
            {"memory_key": r["memory_key"], "memory_id": r["memory_id"]}
            for r in memory_rows
            if r["sensitivity"] == "high"
        ],
    )

    return NamespaceSnapshotOutput(
        snapshot_id=snapshot_id,
        org=input.org,
        source_namespace=input.namespace,
        created_at=created_at,
        memory_count=len(memories),
        type_count=len(types),
        grant_count=len(grants),
        audit_tail_count=len(audit_tail),
        include_embeddings=input.include_embeddings,
        memories=memories,
        labelled_memories=labelled,
        labelled_memory_count=len(labelled),
        kept_left_out=read.kept_left_out,
        types=types,
        grants=grants,
        audit_tail=audit_tail,
    )


def restore_audit_namespace(input: NamespaceRestoreInput, _response: Any) -> str:
    """A restore's own audit row is filed under the target: a row is listed to the
    readers of the namespace it is filed under, and the target is the one namespace the
    gate admits the call in."""
    return input.target_namespace


def restore_audit_subject(input: NamespaceRestoreInput, _response: Any) -> dict[str, Any]:
    """What a restore's own audit row records: the call as `audit.input_subject` shapes
    it, less the org and the namespace its payload says it was taken from. The row the
    handler writes under the target holds those two, in the fields a reader is answered
    by who reads the namespace (`audit_naming.RESTORE_EVENT`)."""
    subject = audit.input_subject(input)
    kept = {k: v for k, v in subject["payload"].items() if k not in ("org", "source_namespace")}
    return {**subject, "payload": kept}


class _Restored(NamedTuple):
    """The rows a restore writes, the planned row of each (`restore_plan`), how many it
    leaves out as erased and as protected, and the counts of the payload rows it could not
    verify that it does not write."""

    rows: list[dict[str, Any]]
    planned: list[memory_snapshot.RestoredRow]
    erased: int
    protected: int
    counts: memory_snapshot.RestoreCounts


async def _restore_payload(input: NamespaceRestoreInput, version_base: int) -> _Restored:
    """Check the restored rows before the namespace or its grants change: the label each
    is stored with (`memory_snapshot.restore_plan`), what the columns can hold, the
    blacklist, the org's memories limit and the required suites. The texts the target's
    writers deleted are read after both are written (`memory_snapshot.refuse_forgotten`)."""
    payload = input.payload
    memories, erased = await memory_snapshot.without_erased(
        input.org, input.target_namespace, [*payload.memories, *payload.labelled_memories]
    )
    planned, counted = await memory_snapshot.restore_plan(
        memories,
        org=input.org,
        target=input.target_namespace,
        payload_org=payload.org,
        source_namespace=payload.source_namespace,
        snapshot_id=payload.snapshot_id,
        ch=get_client(),
    )
    built = memory_snapshot.checked_rows(
        memory_snapshot.restore_rows(
            planned,
            org=input.org,
            target_namespace=input.target_namespace,
            rebind_agent=input.rebind_agent,
            version_base=version_base,
            actor=writer_actor(),
        )
    )
    # Each built row matches the planned row at the same position.
    plan_of = {memory_snapshot.row_key(r): p for r, p in zip(built, planned, strict=True)}
    rows, protected = await memory_snapshot.without_protected(built, ch=get_client())
    await memory_snapshot.require_restore_support(rows)
    await blacklist_guard.enforce_named(rows)
    # Its batches commit one by one: a restore past the org's memories limit is refused
    # whole here, counting each key whose last restored row is live as a new head.
    last: dict[tuple[str, ...], dict[str, Any]] = {}
    for r in rows:
        key = tuple(str(r[c]) for c in ("agent", "user_id", "session_id", "memory_key"))
        if key not in last or int(r["version"]) > int(last[key]["version"]):
            last[key] = r
    live = sum(1 for r in last.values() if r.get("tombstoned_at") is None)
    await org_quota.refuse(input.org, org_quota.MEMORIES, live, read=True)
    # Last: a refused restore leaves the target's namespace row, its grants and its
    # memory as they were, and writes no audit row, so the same snapshot restores later.
    await memory_snapshot.refuse_held(rows, ch=get_client())
    # The rows' item sets, label sets and removal entries, before any row: each refuses
    # alone.
    written = [plan_of[memory_snapshot.row_key(r)] for r in rows]
    await memory_snapshot.record_labels(
        input.org,
        input.target_namespace,
        [row.label for row in written],
        new_items={row.label.item_set_id for row in written if row.new_items},
        actor=writer_actor(),
    )
    return _Restored(rows, written, erased, protected, counted)


async def _write_target_row(
    input: NamespaceRestoreInput, existing: dict[str, Any] | None, caller: str, now: datetime
) -> None:
    """The restore's namespace row: a soft-deleted target reactivated, a missing one created
    for `caller`."""
    ch = get_client()
    if existing is not None and not bool(existing.get("active", False)):
        # A reactivated account's row of the router's email-to-org index, before it.
        reactivated = {**existing, "active": True, "updated_at": now}
        async with identity_index.bounded():
            await identity_index.account_reactivated(existing, input.org)
            # The claim cap reads account ties from this row.
            await namespace_rows.write(
                input.org,
                [reactivated],
                edit=lambda held: held and {**held, "active": True},
                grants=True,
                ch=ch,
            )
        if not pg.enabled():
            # The claim cap reads account ties from this table.
            await grant_cache.changed(input.org)
            # Brought back: an op by memory id here counts it a holder of its ids at once.
            namespace_kinds.forget(input.org)
        return
    if existing is not None:
        return
    created = {
        "org": input.org,
        "namespace": input.target_namespace,
        "owner_email": caller,
        # Every member of the target reads it, so it says nothing of where the payload
        # was taken: the restore's audit row names that, to a reader of it.
        "description": "Restored from a snapshot",
        "tags": [],
        "active": True,
        "conflict_threshold": None,
        "retention_days": 0,
        "warm_days": 0,
        "visibility": "private",
        "created_at": now,
        "updated_at": now,
    }
    await namespace_rows.write(input.org, [created], ch=ch)


async def _restore_types(ch: Any, input: NamespaceRestoreInput, now: datetime) -> None:
    """Write the payload's per-type configs on the target, each replacing the type's row."""
    types = [declared_row(input.org, input.target_namespace, t, now) for t in input.payload.types]
    if not types:
        return
    if pg.enabled():
        await pg_namespace_types.write(types)
        return
    await ch.insert(
        "loom.namespace_types",
        types,
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def _checked_target(
    input: NamespaceRestoreInput, caller: str, ch: Any
) -> dict[str, Any] | None:
    """The target's namespace row, active or soft-deleted (namespace.delete leaves its data
    in place), once `caller` may restore into it, before anything about the target is
    answered: the admin and restricted check of namespace.register, less its pass for the
    auto-registered owner (a restore writes grants), and the namespace's rule on who
    writes. None for a fresh target, which holds no row and so no rule, checked as a new
    name: its caller (a delegated token: its creator) becomes its admin through the
    restore's own grant."""
    existing = await namespaces_repo.fetch_row(input.org, input.target_namespace, ch=ch)
    if existing is None:
        await _registry.refuse_taken_name(input.org, input.target_namespace, caller, ch)
        return None
    await _registry.require_admin_of_existing(
        existing,
        input.org,
        input.target_namespace,
        caller,
        visibility=None,
        owner_may_complete=False,
    )
    await refuse_non_person(input.org, input.target_namespace)
    return existing


async def _write_memories(
    rows: list[dict[str, Any]], planned: list[memory_snapshot.RestoredRow], *, ch: Any
) -> tuple[bool, list[Mapping[str, Any]], list[memory_snapshot.RestoredRow]]:
    """Write a restore's checked `rows`, `planned` holding the planned row of each, once the
    target's row and its admin grant are in, and supersede what they restore. Returns
    whether some are not yet published, the rows the insert left out because their memory
    turned protected after the plan was checked, and the planned row of each row written."""
    # The read grows with the payload and with what the target's writers deleted.
    await memory_snapshot.refuse_forgotten(rows, ch=ch)
    # Our namespace/grant writes move policy too: the insert rechecks all values and
    # captures admission after them, so concurrent blacklist changes still refuse.
    pending, late = await memory_snapshot.insert_version_rows(rows, ch=ch) if rows else (False, [])
    left = {memory_snapshot.row_key(r) for r in late}
    written = [
        (r, p) for r, p in zip(rows, planned, strict=True) if memory_snapshot.row_key(r) not in left
    ]
    # A restored key's version under the other name (target or its derived shadow) goes once
    # the restored one is in: a crash between the two leaves two live versions, which reads
    # resolve by the served one. A row left out restored nothing, so it supersedes nothing.
    await memory_snapshot.supersede_other_names([r for r, _ in written], ch=ch)
    return pending, late, [p for _, p in written]


@pg_registry.landing()
async def handle_namespace_restore(
    input: NamespaceRestoreInput,
) -> NamespaceRestoreOutput:
    """Apply a snapshot's payload to a target namespace. The target is
    auto-created if missing and the caller (a delegated token: the account
    that created it) becomes its admin; a collection is refused. One
    provenance audit row records the source snapshot_id + namespace, which its readers
    get by who reads that namespace (`audit_naming.NAMING_EVENTS`)."""
    import time as _time

    from server.knowledge.app import collection_wide_ack  # it reads the source registry
    from server.observability import audit as _audit

    _registry.refuse_unwritable_name(input.target_namespace)
    ch = get_client()
    caller = _registry.resolve_subject(input.org)
    # A restore writes its caller's admin grant on the target, new or not.
    registration.refuse_platform_creator(caller)
    payload = input.payload

    # Before the target's claim and any write: the checks of the target and of the grants,
    # then the stamp of each source read by every reader of the target that the restored
    # grants widen, so a restore they refuse stamps nothing and one the stamp refuses writes
    # nothing. The claim checks the target again on the row it reads, and a second stamp
    # after the grants counts a grant that landed in between.
    await _checked_target(input, caller, ch)
    # None is restored under the reserved subject `public` (a snapshot an older build
    # took may hold one), no platform grant (the org's admins give an operator access
    # again themselves), nor one past its expiry. The grants' classes are written as
    # grants.create writes them: each defined, once every live replica reads them.
    platform = sum(1 for g in payload.grants if is_platform(g.subject))
    named = [g for g in payload.grants if not is_public(g.subject) and not is_platform(g.subject)]
    started = naive_utc_now_seconds()
    grants = [g for g in named if g.expires_at is None or to_naive_utc(g.expires_at) > started]
    if classes := [c for g in grants for c in g.field_classes]:
        check_defined(classes, field="payload.grants")
        await field_access.require_rollout()
    subjects = [caller, *(g.subject for g in grants)]
    found = await collection_wide_ack.stamp_widened(input.org, input.target_namespace, subjects)

    # Held from the read to the namespace row's write: a release landing between
    # them must not be written back over.
    async with account_change(input.org, input.target_namespace):
        # A restore's audit row implies its namespace row (rewritten, never deleted), so a
        # replay below is answered only past this check.
        target_existing = await _checked_target(input, caller, ch)

        # Idempotency: if this snapshot_id already appears as a restore
        # event on the target namespace's audit log, skip, answering its counts.
        existing = await ch.query_one(
            """
            SELECT subject FROM loom.audit_log
            WHERE org = {org:String} AND namespace = {ns:String}
              AND event_type = 'namespace.restore'
              AND lower(JSONExtractString(subject, 'snapshot_id')) = {sid:String}
            ORDER BY ts
            LIMIT 1
            SETTINGS select_sequential_consistency = 1
            """,
            params={
                "org": input.org,
                "ns": input.target_namespace,
                "sid": payload.snapshot_id,
            },
        )
        if existing is not None:
            # Counts the first restore recorded; erased_skipped defaults to 0.
            done = json.loads(existing["subject"]).get("counts", {})
            return NamespaceRestoreOutput(
                restored=False,
                target_namespace=input.target_namespace,
                snapshot_id=payload.snapshot_id,
                counts={"erased_skipped": 0, **done},
            )

        version_base = _time.time_ns()
        restored = await _restore_payload(input, version_base)
        rows = restored.rows
        now = naive_utc_now_seconds()

        # Only CREATE the namespace row when absent — an RMT insert over an
        # existing namespace would reset its config to defaults. Restoring
        # into an existing namespace touches only the rows below, except a
        # soft-deleted one, which is reactivated with every other column
        # carried forward. Reuses the probe above.
        await _write_target_row(input, target_existing, caller, now)
    await _registry.insert_admin_grant(ch, input.org, input.target_namespace, caller)

    # Outside the claim on the target, which bounds a change to seconds.
    pending, late, written = await _write_memories(rows, restored.planned, ch=ch)

    await _restore_types(ch, input, now)

    # Grants. granted_by = caller so the restore is traceable; the
    # original granted_by stays in the snapshot payload. Each keeps its expiry and reason.
    if grants:
        await grants_repo.insert_rows(
            [
                {
                    "org": input.org,
                    "namespace": input.target_namespace,
                    "subject": g.subject,
                    "role": g.role,
                    "granted_at": now,
                    "granted_by": caller,
                    "revoked_at": None,
                    "expires_at": to_naive_utc_second(g.expires_at) if g.expires_at else None,
                    "reason": g.reason,
                    "version": version_base + i,
                    # As the snapshot recorded them: none for one an older build took.
                    "field_classes": list(g.field_classes),
                }
                for i, g in enumerate(grants)
            ],
            ch=ch,
        )
    await collection_wide_ack.stamp_written(input.org, found)
    # Count only the rows written.
    counted = restored.counts
    for planned in written:
        counted.count(planned)
    counts = {
        "memories": payload.memory_count + payload.labelled_memory_count,
        "types": payload.type_count,
        "grants": payload.grant_count,
        "erased_skipped": restored.erased,
        **counted.nonzero(),
    }
    if protected := restored.protected + len(late):
        counts["skipped_protected"] = protected
    if reserved := len(payload.grants) - len(named) - platform:
        counts["grants_public_reserved"] = reserved
    if expired := len(named) - len(grants):
        counts["grants_expired"] = expired
    if platform:
        counts["grants_platform_dropped"] = platform

    # The replay check reads this row: written strictly, so a restore that fails here is
    # retried, not taken for done. The payload is its caller's, and so is what it says of
    # where it was taken: a reader of the row is answered the namespace only when it
    # reads it, and one of another org never (`audit_naming.RESTORE_EVENT`).
    await _audit.emit_strict(
        event_type="namespace.restore",
        org=input.org,
        namespace=input.target_namespace,
        actor=caller,
        subject={
            "snapshot_id": payload.snapshot_id,
            "source_org": payload.org,
            "source_namespace": payload.source_namespace,
            "snapshot_created_at": payload.created_at.isoformat(),
            "counts": counts,
        },
        request_id=payload.snapshot_id,
    )

    return NamespaceRestoreOutput(
        restored=True,
        publication_pending=pending,
        target_namespace=input.target_namespace,
        snapshot_id=payload.snapshot_id,
        counts=counts,
    )
