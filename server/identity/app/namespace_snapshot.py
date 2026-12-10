"""Namespace snapshot and restore: a namespace's memories, types, grants and
audit rows as one payload, and that payload written back into a namespace."""

from __future__ import annotations

import hmac
import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from server.auth.context import creator_grant_memo, current_auth
from server.auth.delegation import write_ceiling
from server.auth.grant_claims import account_change, grant_change, to_its_end_within_claims
from server.core import grant_cache, instances, org_quota, pg
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import naive_utc_now_seconds
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.grant_sql import LIVE_GRANT
from server.erasure.app import ledger_reads as erasure_ledger
from server.erasure.domain.failure_reason import caller_audit_subject
from server.erasure.domain.scopes import may_cover
from server.identity.api.models import (
    NamespaceRestoreInput,
    NamespaceRestoreOutput,
    NamespaceSnapshotInput,
    NamespaceSnapshotOutput,
    _SnapshotAuditRow,
    _SnapshotGrantRow,
    _SnapshotMemoryRow,
    _SnapshotTypeRow,
)
from server.identity.app import namespace as _registry
from server.identity.app import registration
from server.identity.store import grants as grants_repo
from server.identity.store import namespaces as namespaces_repo
from server.identity.store import restore_progress as journal
from server.identity.store import retention as retention_repo
from server.memory.app import blacklist_guard
from server.memory.app import snapshot_rows as memory_snapshot
from server.memory.app.provenance import require_capture_resolver_support, writer_actor
from server.memory.store.write_fence import live_heads_added
from server.observability import audit
from server.operations.base import Role
from server.settings import settings

_CAPTURE_FIELDS = {
    "memory_id",
    "version",
    "agent",
    "user_id",
    "session_id",
    "memory_key",
    "capture_origin",
    "content_sha256",
    "value",
    "value_json",
}


def snapshot_memory_row(r: Mapping[str, Any]) -> _SnapshotMemoryRow:
    """One loom.memory row (as the memory plane reads it for a snapshot) → the payload model."""
    return _SnapshotMemoryRow(**memory_snapshot.snapshot_fields(r, _SnapshotMemoryRow.model_fields))


def _captured_proof(
    org: str,
    namespace: str,
    snapshot_id: str,
    memories: list[_SnapshotMemoryRow],
    secret: str,
) -> str:
    captured = [
        memory_snapshot.capture_snapshot_hash(row.model_dump(include=_CAPTURE_FIELDS))
        for row in memories
        if row.capture_origin
    ]
    if not captured:
        return ""
    manifest = json.dumps([org, namespace, snapshot_id, captured], separators=(",", ":"))
    return hmac.digest(
        secret.encode(), b"loom.namespace.snapshot.capture\x00" + manifest.encode(), "sha256"
    ).hex()


async def handle_namespace_snapshot(
    input: NamespaceSnapshotInput,
) -> NamespaceSnapshotOutput:
    """Read every curated row for one namespace and pack it into a
    portable payload. ADMIN-on-namespace; one row written to
    `loom.namespace_snapshots` for the audit trail."""
    import uuid as _uuid

    from server.memory.app.namespace_types import list_type_configs

    ch = get_client()
    snapshot_id = str(_uuid.uuid4())
    created_at = naive_utc_now_seconds()

    # Memories — active, non-tombstoned.
    memory_rows = await memory_snapshot.read_namespace(ch, org=input.org, namespace=input.namespace)
    memories = [snapshot_memory_row(r) for r in memory_rows]
    # Per-type configs.
    type_dicts = await list_type_configs(input.org, input.namespace)
    types = [_SnapshotTypeRow(**t) for t in type_dicts]

    # Live grants only: the payload row has no status, and a restore writes
    # each one active, so a pending join request would come back as a grant.
    grant_rows = await ch.query_all(
        """
        SELECT subject, role, granted_by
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
        )
        for g in grant_rows
    ]

    # Audit tail. Bounded by include_audit_tail_n.
    audit_tail: list[_SnapshotAuditRow] = []
    if input.include_audit_tail_n > 0:
        audit_rows = await ch.query_all(
            """
            SELECT ts, event_type, actor, subject AS subject_json
            FROM loom.audit_log
            WHERE org = {org:String} AND namespace = {ns:String}
            ORDER BY ts DESC
            LIMIT {n:UInt32}
            """,
            params={
                "org": input.org,
                "ns": input.namespace,
                "n": input.include_audit_tail_n,
            },
        )
        audit_tail = [
            _SnapshotAuditRow(
                ts=a["ts"],
                event_type=a["event_type"],
                actor=a.get("actor") or "",
                # An erasure failure an older build wrote with the driver's text is cut.
                # A copy rule run's source counts are withheld for every caller: the
                # tail leaves the server inside the snapshot, a file read later by
                # people no scope check saw.
                subject_json=caller_audit_subject(
                    str(a["event_type"]), str(a.get("subject_json") or "")
                ),
            )
            for a in audit_rows
        ]

    caller = _registry.resolve_subject()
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
                "memory_count": len(memories),
                "type_count": len(types),
                "grant_count": len(grants),
                "audit_tail_count": len(audit_tail),
                "captured_count": sum(bool(m.capture_origin) for m in memories),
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
        capture_proof=_captured_proof(
            input.org, input.namespace, snapshot_id, memories, str(settings.jwt_secret)
        ),
        memories=memories,
        types=types,
        grants=grants,
        audit_tail=audit_tail,
    )


async def _authenticate_capture(input: NamespaceRestoreInput, ch: Any) -> None:
    """Authenticate a captured snapshot without retaining its per-memory proof on the server."""
    payload = input.payload
    if payload.capture_proof or any(row.capture_origin for row in payload.memories):
        if (
            input.org == payload.org
            and payload.capture_proof
            and any(
                hmac.compare_digest(
                    _captured_proof(
                        payload.org,
                        payload.source_namespace,
                        payload.snapshot_id,
                        payload.memories,
                        secret,
                    ).encode(),
                    payload.capture_proof.encode(),
                )
                for secret in _signing_secrets()
            )
        ):
            return
        raise PreconditionFailedError(
            "The snapshot's captured memory provenance cannot be verified"
        )

    # A known captured snapshot cannot shed the proof and its marks to bypass admission.
    if await journal.captured_count(ch, input.org, payload.snapshot_id):
        raise PreconditionFailedError(
            "The snapshot's captured memory provenance cannot be verified"
        )


async def _restore_payload(
    input: NamespaceRestoreInput, version_base: int, *, start: int = 0, stop: int | None = None
) -> tuple[list[dict[str, Any]], int]:
    """Build and validate a slice of the authenticated payload."""
    memories = input.payload.memories[start:stop]
    kept, erased = await memory_snapshot.without_erased(input.org, input.target_namespace, memories)
    kept_ids = {str(memory.memory_id) for memory in kept}
    rows = memory_snapshot.checked_rows(
        [
            row
            for row in memory_snapshot.restore_rows(
                memories,
                org=input.org,
                target_namespace=input.target_namespace,
                rebind_agent=input.rebind_agent,
                version_base=version_base + start,
                actor=writer_actor(),
            )
            if str(row["memory_id"]) in kept_ids
        ]
    )
    return rows, erased


@dataclass
class _RestoreRun:
    input: NamespaceRestoreInput
    ch: Any
    caller: str
    bindings: tuple[str, ...]

    @property
    def scope(self) -> tuple[str, str]:
        return self.input.org, self.input.target_namespace

    async def read(self, event: str, batch: int = 0) -> dict[str, Any] | None:
        return await journal.read(
            self.ch, *self.scope, self.input.payload.snapshot_id, event, batch
        )

    async def write(self, event: str, details: dict[str, Any], *, batch: int = 0) -> None:
        await to_its_end_within_claims(
            journal.write(
                self.ch, *self.scope, self.input.payload.snapshot_id, event, details, batch=batch
            ),
            name="namespace.restore.checkpoint",
        )

    async def target(
        self,
        plan: dict[str, Any] | None,
        *,
        allow_create: bool = False,
        setup_done: bool = True,
    ) -> dict[str, Any] | None:
        org, namespace = self.scope
        auth = current_auth()
        if auth is not None and (
            (
                (auth.has_ns_roles() or auth.creator)
                and write_ceiling(auth, org, namespace) != Role.ADMIN
            )
            or (auth.write_namespaces and not auth.can_write(org, namespace))
        ):
            raise AuthInsufficientError("Restore requires administrator write access to the target")
        with own_write_reads():
            target = await namespaces_repo.fetch_row(org, namespace, ch=self.ch)
        if target is not None:
            if not setup_done and plan and _owns_restore_setup(self, target, plan):
                return target
            # Each batch needs the creator's current grant, including after a mid-restore revoke.
            memo = creator_grant_memo.set(None)
            try:
                with own_write_reads():
                    await _registry.require_admin_of_existing(
                        target,
                        org,
                        namespace,
                        self.caller,
                        visibility=None,
                        owner_may_complete=False,
                    )
            finally:
                creator_grant_memo.reset(memo)
        elif not allow_create:
            raise PreconditionFailedError("The restore target is no longer registered")
        else:
            _registry.refuse_sso_name(namespace)
            if await registration.refused_as_in_use(org, namespace, ch=self.ch):
                raise await registration.not_admin_error(org, namespace, self.caller)
        return target


def _signing_secrets() -> list[str]:
    secrets = [str(settings.jwt_secret)]
    if settings.jwt_secret_previous:
        secrets.append(str(settings.jwt_secret_previous))
    return secrets


def _bindings(input: NamespaceRestoreInput) -> tuple[str, ...]:
    # Keep the request binding stable when a payload has no capture proof.
    omit = {"audit_tail"} if input.payload.capture_proof else {"audit_tail", "capture_proof"}
    body = input.model_dump_json(exclude={"payload": omit}).encode()
    authenticated = b"loom.namespace.restore\x00" + body
    return tuple(
        hmac.digest(secret.encode(), authenticated, "sha256").hex() for secret in _signing_secrets()
    )


def _check_plan(run: _RestoreRun, plan: dict[str, Any]) -> None:
    if not any(hmac.compare_digest(str(plan["binding"]), binding) for binding in run.bindings):
        raise PreconditionFailedError(
            "This snapshot ID is already bound to a different restore payload"
        )
    if bool(plan["postgres"]) != pg.enabled():
        raise PreconditionFailedError("The storage authority changed during this restore")


def _setup_owner(binding: str, caller: str) -> str:
    return hmac.digest(
        bytes.fromhex(binding), b"namespace.restore.setup\x00" + caller.encode(), "sha256"
    ).hex()


def _owns_restore_setup(run: _RestoreRun, target: dict[str, Any], plan: dict[str, Any]) -> bool:
    return bool(
        plan.get("setup_owner")
        and run.caller
        and target.get("active")
        and target.get("classification", "standard") == "standard"
        and target.get("restore_setup_id") == plan["mutation"]
        and target.get("owner_email") == run.caller
        and any(
            hmac.compare_digest(plan["setup_owner"], _setup_owner(binding, run.caller))
            for binding in run.bindings
        )
    )


async def _done_counts(run: _RestoreRun) -> dict[str, int] | None:
    completed = await run.read("complete")
    if completed is not None:
        return dict(completed["counts"])
    # Existing restores and a failure after the final audit but before its checkpoint
    # are both recognizable through the existing completion record.
    recorded = await run.ch.query_one(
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
            "org": run.scope[0],
            "ns": run.scope[1],
            "sid": run.input.payload.snapshot_id,
        },
    )
    if recorded is None:
        return None
    return {"erased_skipped": 0, **json.loads(recorded["subject"]).get("counts", {})}


def _check_capture_policy(target: dict[str, Any] | None) -> None:
    if target is not None and target.get("default_conflict_policy") != "manual_review":
        raise ValidationError(
            "Restoring captured rows requires default_conflict_policy=manual_review"
        )


async def _require_recoverable_restore_fleet(ch: Any) -> None:
    if not settings.deployment:
        return
    try:
        live = await instances.read_live(ch)
    except Exception as exc:  # Unknown replica support refuses new batches.
        raise BackendUnavailableError(
            "Could not verify namespace restore support", retry_after_s=5
        ) from exc
    if not live or any(
        not str(row.get("instance_id") or "").startswith(
            instances.NAMESPACE_RESTORE_PROGRESS_MARKER
        )
        for row in live
    ):
        raise BackendUnavailableError(
            "Namespace restore is paused while an unsupported replica is live", retry_after_s=5
        )


async def _setup_target(
    run: _RestoreRun,
    target: dict[str, Any] | None,
    plan: dict[str, Any],
    *,
    captured: bool,
    now: datetime,
) -> None:
    from server.auth.authz import identity_write

    org, namespace = run.scope
    if target is None:
        payload = run.input.payload
        with identity_write(org):
            await run.ch.insert(
                "loom.namespaces",
                [
                    {
                        "org": org,
                        "namespace": namespace,
                        "owner_email": run.caller,
                        "restore_setup_id": plan["mutation"],
                        "description": f"Restored from {payload.org}/{payload.source_namespace}",
                        "tags": [],
                        "active": True,
                        "conflict_threshold": None,
                        "retention_days": 0,
                        "warm_days": 0,
                        "visibility": "private",
                        **({"default_conflict_policy": "manual_review"} if captured else {}),
                        "created_at": now,
                        "updated_at": now,
                    }
                ],
            )
    elif not bool(target.get("active", False)):
        with identity_write(org):
            await run.ch.insert("loom.namespaces", [{**target, "active": True, "updated_at": now}])
        await grant_cache.changed(org)
    if target is None or _owns_restore_setup(run, target, plan):
        grantee = registration.admin_grantee(namespace, run.caller)
        async with grant_change(org, namespace, grantee):
            prior = await grants_repo.newest_row(org, namespace, grantee, ch=run.ch)
            if prior is not None:
                if (
                    prior.get("role") != "admin"
                    or prior.get("revoked_at")
                    or prior.get("status", "active") not in {"", "active"}
                ):
                    raise PreconditionFailedError("The restore owner's administrator grant changed")
                return
            await _registry.insert_admin_grant(run.ch, org, namespace, run.caller)


async def _prepare_restore(
    run: _RestoreRun,
) -> tuple[dict[str, Any] | None, dict[str, int] | None]:
    async with account_change(*run.scope):
        plan = await run.read("plan")
        setup_done = plan is not None and await run.read("setup") is not None
        await run.target(plan, allow_create=True, setup_done=setup_done)
        if plan is not None:
            _check_plan(run, plan)
        if (done := await _done_counts(run)) is not None:
            return plan, done

    await _authenticate_capture(run.input, run.ch)
    if setup_done:
        return plan, None

    # Validate the full payload before touching the target. This can span many batches
    # and does not hold a namespace claim. Each batch repeats write admission.
    candidate_base = time.time_ns()
    rows, _ = await _restore_payload(run.input, candidate_base)
    captured = any(row["capture_origin"] for row in rows)
    if captured:
        await require_capture_resolver_support()
    await blacklist_guard.enforce_rows(rows)
    org = run.scope[0]
    if org_quota.counted() and org_quota.limit(org, org_quota.MEMORIES) > 0:
        # Check the whole restore before setup. Each batch checks its actual additions
        # again under the memory write fences, including on resume.
        org_quota.check(org, org_quota.MEMORIES, live_heads_added(rows, {}).get(org, 0))
    await memory_snapshot.refuse_held(rows, ch=run.ch)

    async with account_change(*run.scope):
        plan = await run.read("plan")
        setup_done = plan is not None and await run.read("setup") is not None
        target = await run.target(plan, allow_create=True, setup_done=setup_done)
        if plan is not None:
            _check_plan(run, plan)
            if setup_done:
                return plan, await _done_counts(run)
        if captured:
            _check_capture_policy(target)
        await _require_recoverable_restore_fleet(run.ch)
        if plan is None:
            plan = {
                "binding": run.bindings[0],
                "mutation": uuid4().hex,
                "version_base": candidate_base,
                "batch_size": memory_snapshot.restore_batch_size(),
                "postgres": pg.enabled(),
                "setup_owner": _setup_owner(run.bindings[0], run.caller) if target is None else "",
            }
            await run.write("plan", plan)
        await to_its_end_within_claims(
            _setup_target(run, target, plan, captured=captured, now=naive_utc_now_seconds()),
            name="namespace.restore.setup",
        )
        await run.write("setup", {})
        return plan, None


async def _refuse_ambiguous_recovery(
    run: _RestoreRun,
    target: dict[str, Any],
    attempt: dict[str, Any],
    batch: int,
    rows: Sequence[Mapping[str, Any]],
) -> None:
    org, namespace = run.scope
    started_s = int(attempt["started_s"])
    erasures = await erasure_ledger.unfinished_reaching(
        org,
        namespace,
        None,
        started_s,
        erasure_ledger.LEDGER_CLOCK_MARGIN_S,
        ch=run.ch,
    )
    # In either case the absent version may have committed and then been removed.
    # Retaining this decision prevents a later retry from recreating it.
    if any(may_cover(e["scope_type"], e["scope_value"], namespace) for e in erasures):
        reason = "erasure"
    elif (
        not pg.enabled()
        and _history_may_expire(rows)
        and (attempt["retention"] or await _retention_may_remove(run, target, started_s))
    ):
        reason = "retention"
    else:
        return
    await run.write("blocked", {"reason": reason}, batch=batch)
    raise PreconditionFailedError(
        "Erasure or retention may have removed a restore batch's commit evidence", reason=reason
    )


def _history_may_expire(rows: Sequence[Mapping[str, Any]]) -> bool:
    # Use the shortest history TTL because a policy reduction may be in flight.
    # A due explicit expiry can also remove the raw witness before history lands.
    now = datetime.fromtimestamp(time.time() + erasure_ledger.LEDGER_CLOCK_MARGIN_S, UTC)
    cutoff = now - timedelta(days=1)
    return any(
        row["created_at"].replace(tzinfo=UTC) <= cutoff
        or (
            (expires_at := row.get("expires_at")) is not None
            and expires_at.replace(tzinfo=UTC) <= now
        )
        for row in rows
    )


async def _retention_may_remove(run: _RestoreRun, target: dict[str, Any], since_s: int) -> bool:
    if target.get("retention_days") or settings.retention_memory_days:
        return True
    since_s -= erasure_ledger.LEDGER_CLOCK_MARGIN_S
    lowered = target.get("retention_lowered_at")
    if lowered is not None and lowered.replace(tzinfo=UTC).timestamp() >= since_s:
        return True
    return await retention_repo.org_retention_may_have_run(run.scope[0], since_s, ch=run.ch)


async def _commit_restore_slice(
    run: _RestoreRun, plan: dict[str, Any], batch: int, start: int, stop: int
) -> tuple[int, Any]:
    async with account_change(*run.scope):
        target = await run.target(plan)
        assert target is not None
        if not target.get("active"):
            raise PreconditionFailedError("The restore target is no longer active")
        if (checkpoint := await run.read("batch", batch)) is not None:
            return int(checkpoint["erased_skipped"]), None
        if (blocked := await run.read("blocked", batch)) is not None:
            raise PreconditionFailedError(
                "A restore batch's commit evidence was removed", reason=blocked.get("reason", "")
            )
        if bool(plan["postgres"]) != pg.enabled():
            raise PreconditionFailedError("The storage authority changed during this restore")
        rows, erased = await _restore_payload(
            run.input, plan["version_base"], start=start, stop=stop
        )
        attempt = await run.read("attempt", batch)
        if attempt is not None:
            present = await memory_snapshot.committed_versions(
                run.ch,
                *run.scope,
                plan["mutation"],
                [(str(row["memory_id"]), int(row["version"])) for row in rows],
            )
            rows = [row for row in rows if row["version"] not in present]
            if rows:
                await _refuse_ambiguous_recovery(run, target, attempt, batch, rows)
        if rows:
            await _require_recoverable_restore_fleet(run.ch)
            if any(row["capture_origin"] for row in rows):
                _check_capture_policy(target)
            await blacklist_guard.enforce_rows(rows)
            await memory_snapshot.refuse_held(rows, ch=run.ch)
            for row in rows:
                row["restore_mutation_id"] = plan["mutation"]
            expected = [(str(row["memory_id"]), int(row["version"])) for row in rows]
            started_s = int(time.time())
            retention = not plan["postgres"] and await _retention_may_remove(run, target, started_s)
            payload = run.input.payload
            versions = {int(row["version"]) for row in rows}
            capture_sources = [
                {
                    **memory.model_dump(include=_CAPTURE_FIELDS),
                    "org": payload.org,
                    "namespace": payload.source_namespace,
                }
                for i, memory in enumerate(payload.memories[start:stop], start=start)
                if memory.capture_origin and plan["version_base"] + i in versions
            ]

            async def admitted(conn: Any = None) -> None:
                if attempt is None:
                    await run.write(
                        "attempt",
                        {
                            "started_s": started_s,
                            "retention": retention,
                        },
                        batch=batch,
                    )
                elif await memory_snapshot.committed_versions(
                    run.ch, *run.scope, plan["mutation"], expected, conn=conn
                ):
                    raise BackendUnavailableError(
                        "An earlier restore attempt just committed; retry the restore"
                    )

            committed = await to_its_end_within_claims(
                memory_snapshot.commit_restore_batch(
                    rows, ch=run.ch, before_write=admitted, capture_sources=capture_sources
                ),
                name="namespace.restore.commit_batch",
            )
        else:
            committed = None
        await run.write("batch", {"erased_skipped": erased}, batch=batch)
    return erased, committed


async def _restore_batch(
    run: _RestoreRun, plan: dict[str, Any], batch: int, start: int, stop: int
) -> int:
    erased, committed = await _commit_restore_slice(run, plan, batch, start, stop)
    if plan["postgres"]:
        if committed is not None:
            await memory_snapshot.publish_restore_batch(committed, ch=run.ch)
        return erased
    if await run.read("embedding", batch) is None:
        targets = [
            {
                "org": run.scope[0],
                "namespace": run.scope[1],
                "agent": run.input.rebind_agent or memory.agent,
                "user_id": memory.user_id,
                "session_id": memory.session_id,
                "memory_key": memory.memory_key,
                "version": int(plan["version_base"]) + index,
            }
            for index, memory in enumerate(run.input.payload.memories[start:stop], start=start)
        ]
        await memory_snapshot.queue_restore_embeddings(targets, plan["mutation"], ch=run.ch)
        async with account_change(*run.scope):
            await run.target(plan)
            if await run.read("embedding", batch) is None:
                await run.write("embedding", {}, batch=batch)
    return erased


async def _restore_metadata(run: _RestoreRun, version_base: int) -> None:
    payload = run.input.payload
    now = datetime.fromtimestamp(version_base // 1_000_000_000, tz=UTC).replace(tzinfo=None)
    org, namespace = run.scope
    if payload.types:
        await run.ch.insert(
            "loom.namespace_types",
            [
                {
                    "org": org,
                    "namespace": namespace,
                    "memory_type": t.memory_type,
                    "retention_days": t.retention_days,
                    "dedup_threshold": t.dedup_threshold,
                    "hot_quota": t.hot_quota,
                    "conflict_policy": t.conflict_policy or "",
                    "created_at": now,
                    "updated_at": now,
                }
                for t in payload.types
            ],
            settings={"async_insert": 0, "wait_for_async_insert": 1},
        )
    if payload.grants:
        await grants_repo.insert_rows(
            [
                {
                    "org": org,
                    "namespace": namespace,
                    "subject": g.subject,
                    "role": g.role,
                    "granted_at": now,
                    "granted_by": run.caller,
                    "revoked_at": None,
                    "version": version_base + i,
                }
                for i, g in enumerate(payload.grants)
            ],
            ch=run.ch,
        )


async def _finish_restore(
    run: _RestoreRun, plan: dict[str, Any], erased: int
) -> tuple[bool, dict[str, int]]:
    async with account_change(*run.scope):
        target = await run.target(plan)
        if target is None or not target.get("active"):
            raise PreconditionFailedError("The restore target is no longer active")
        if (done := await _done_counts(run)) is not None:
            return False, done
        await to_its_end_within_claims(
            _restore_metadata(run, plan["version_base"]), name="namespace.restore.metadata"
        )
        payload = run.input.payload
        counts = {
            "memories": len(payload.memories),
            "types": len(payload.types),
            "grants": len(payload.grants),
            "erased_skipped": erased,
        }
        await audit.emit_strict(
            event_type="namespace.restore",
            org=run.scope[0],
            namespace=run.scope[1],
            actor=run.caller,
            subject={
                "snapshot_id": payload.snapshot_id,
                "source_org": payload.org,
                "source_namespace": payload.source_namespace,
                "snapshot_created_at": payload.created_at.isoformat(),
                "counts": counts,
            },
            request_id=payload.snapshot_id,
        )
        await run.write("complete", {"counts": counts})
        return True, counts


async def handle_namespace_restore(input: NamespaceRestoreInput) -> NamespaceRestoreOutput:
    """Apply a snapshot in independently admitted, recoverable batches."""
    _registry.refuse_unwritable_name(input.target_namespace)
    run = _RestoreRun(input, get_client(), _registry.resolve_subject(), _bindings(input))
    plan, done = await _prepare_restore(run)
    if done is None:
        assert plan is not None
        erased = 0
        step = int(plan["batch_size"])
        for batch, start in enumerate(range(0, len(input.payload.memories), step)):
            erased += await _restore_batch(run, plan, batch, start, start + step)
        restored, counts = await _finish_restore(run, plan, erased)
    else:
        restored, counts = False, done
    return NamespaceRestoreOutput(
        target_namespace=input.target_namespace,
        snapshot_id=input.payload.snapshot_id,
        restored=restored,
        publication_pending=plan is not None
        and await memory_snapshot.publication_pending(*run.scope, plan["mutation"]),
        counts=counts,
    )
