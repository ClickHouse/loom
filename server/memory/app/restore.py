"""memory.restore: bring a tombstoned or superseded row back as a new live
version, with its search document."""

from __future__ import annotations

import asyncio
import functools
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from server.core import audit_label, label_scope, naming, pg
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.core.error_summary import error_summary
from server.core.errors import (
    BackendUnavailableError,
    ChecksRequiredError,
    LoomServerError,
    ValidationError,
)
from server.core.hashing import served_content_sha256
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_crud import (
    MemoryRestoreInput,
    MemoryRestoreOutput,
)
from server.memory.app import blacklist_guard, graph_write_marks, pin_guard, webhooks
from server.memory.app.provenance import writer_actor
from server.memory.domain import labels as label_rules
from server.memory.domain import review_policy
from server.memory.domain.embed_text import embedding_texts
from server.memory.domain.excerpt import readable_excerpt
from server.memory.domain.lineage import EXTRACTOR_WRITER, extractor_key
from server.memory.domain.temporal_sql import PROPOSED_STATUS
from server.memory.store import key_write_lock, pg_memory, protection_gate
from server.memory.store.rows import (
    Identity,
    build_memory_version_row,
    identity_key,
    next_version,
    served_now,
    version_over,
    version_time,
)
from server.observability import degradations
from server.observability.budget_shape import note_budget_shape

if TYPE_CHECKING:
    from server.memory.store import MemoryRow

log = logging.getLogger(__name__)


def _identity(input: MemoryRestoreInput) -> Identity:
    return Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )


async def _read_restorable(input: MemoryRestoreInput) -> MemoryRow | None:
    """The key's head, deleted or not, every persisted column of it (the restore copies
    them all), read strong: it follows the delete or retirement it undoes, so it must not
    miss it. Read under the target and its shadow as the request's label scope serves the
    key (`get_by_key`), so a key stored in the shadow is restored there, and a head the
    caller is not served is restored as none."""
    import server.memory.store as memory_repo

    return await memory_repo.get_by_key(
        _identity(input),
        input.memory_key,
        include_tombstoned=True,
        fresh=True,
        strong=True,
        scope=WHOLE_NAMESPACE,
    )


class _DocumentFailed(Exception):
    """A committed restore's search document failed: the commit owes it only for an
    embedded row, which the delivery worker then builds."""


async def _mirror_landed(what: str, memory_key: str, mirror: Callable[[], Awaitable[None]]) -> None:
    """A landed restore's search document, mirrored once its row is in."""
    try:
        await mirror()
    except Exception as e:  # the row is in: raised to its commit under Postgres, else logged
        if pg.enabled():
            raise _DocumentFailed(error_summary(e)) from e
        log.warning(
            "memory.restore: %s's search document failed for %s: %s",
            what,
            memory_key,
            error_summary(e),
        )


async def _insert_restore(
    input: MemoryRestoreInput,
    row: dict[str, Any],
    existing: MemoryRow,
    *,
    ch: Any,
    what: str,
    mirror: Callable[[], Awaitable[None]],
    landed: Callable[[], Awaitable[None]] | None = None,
    on_commit: Callable[[], None] | None = None,
    policy: Mapping[tuple[str, str], int] | None = None,
) -> None:
    """Write the restore's row over the head it was built from (`existing`), then its
    search document (`mirror`), under Postgres within the commit's lease; `landed` runs
    once the row is in. Under Postgres an embedded row owes its document until the
    mirror lands it, so the delivery worker builds one the mirror did not. A refusal, a
    contended head or Postgres down before the commit is final; any other failure may
    have landed, so the key is read again."""
    import server.memory.store as memory_repo

    if policy is None:
        policy = await blacklist_guard.enforce_rows([row])
    key = str(row["memory_key"])
    owes_document = pg_memory.embedded(row)
    mirrored = functools.partial(_mirror_landed, what, key, mirror)
    try:
        await memory_repo.insert_versions_over_heads(
            [row],
            [existing],
            ch=ch,
            then=mirrored,
            landed=landed,
            documented=[owes_document],
            policy=policy,
            on_commit=on_commit,
        )
        graph_write_marks.note_rows([row])  # the row holds its pairs again
    except ChecksRequiredError as e:
        # The key holds no live row to read the hash of a `high` row from: its history
        # serves the version this restore brings back.
        e.mark_hash_read(e.DELETED_ROW_READ)
        raise
    except _DocumentFailed as failed:  # it carries its cause's summary
        outcome = "is left owed" if owes_document else "failed"
        log.warning(
            "memory.restore: %s's search document %s for %s: %s", what, outcome, key, failed
        )
    except Exception as e:  # a lost answer is checked, not assumed
        refused = isinstance(e, LoomServerError) and (
            e.status_code < 500
            or isinstance(e, pg_memory.AdmissionContendedError | pg.PostgresRefusedError)
            or (isinstance(e, pg.PostgresUnavailableError) and not pg.may_have_committed(e))
        )
        if refused:
            raise
        try:
            landed_now = await _restore_landed(input, row)
        except asyncio.CancelledError as cancelled:
            # Its commit may have landed: `fenced_once_committed` reads the mark.
            pg.mark_commit_in_flight(cancelled)
            raise
        if landed_now is None:
            raise BackendUnavailableError(
                f"{what} may not have landed; retry {what}",
                operation="memory.restore",
                outcome_unknown=True,
            ) from e
        if not landed_now:  # settled: the authority's head never took it
            raise BackendUnavailableError(
                f"{what} did not land; retry {what}", operation="memory.restore"
            ) from e
        # Landed with the answer of its insert, commit or publish lost: `landed` has not
        # run, and under Postgres an embedded row's commit owes the document.
        log.warning(
            "memory.restore: %s of %s landed with its answer lost: %s",
            what,
            key,
            error_summary(e),
        )
        if on_commit is not None:
            on_commit()
        if landed is not None:
            await landed()
        if not pg.enabled():
            await mirrored()


def _key_lock(input: MemoryRestoreInput, what: str) -> AbstractAsyncContextManager[None]:
    """The key's write lock for a restore (`key_write_lock.key_lock_for`); `what` names it
    in the answer when the lock is busy."""
    return key_write_lock.key_lock_for(
        input.org,
        input.namespace,
        input.agent,
        input.user_id,
        input.session_id,
        input.memory_key,
        what=what,
        operation="memory.restore",
    )


async def _restore_superseded(input: MemoryRestoreInput, ch: Any) -> MemoryRestoreOutput:
    # A conditional revision holds the key's write lock from its read to its insert; the
    # Undo does too, or it could write the retired value back over that revision.
    async with _key_lock(input, "the Undo"):
        existing = await _read_restorable(input)
        if existing is None:
            return MemoryRestoreOutput(restored=False)
        if await _landed_late(input, existing):
            # A retry of an Undo whose restore landed after its 503: finish that one.
            version, status = int(existing.version), str(existing.status)
            if not pg.enabled():  # under Postgres the commit owes an embedded row's document
                await blacklist_guard.enforce_rows([build_memory_version_row(existing)])
                await _mirror_landed(
                    "the Undo",
                    input.memory_key,
                    functools.partial(_unsupersede, input, existing.namespace, status, ch=ch),
                )
            await _supersede_other_name(input, existing, version, status)
        elif (
            existing.tombstoned_at is not None
            or str(existing.status) != "superseded"
            or (input.if_superseded_by and existing.superseded_by != input.if_superseded_by)
        ):
            return MemoryRestoreOutput(
                restored=False, memory_id=str(existing.memory_id), version=int(existing.version)
            )
        else:
            version, status = await _write_restore(input, existing, ch=ch)
    # The facts the retirement closed and the restored value still holds come back.
    await _reopen_facts(input, existing, version, ch=ch)
    return MemoryRestoreOutput(
        restored=True,
        memory_id=str(existing.memory_id),
        version=version,
        from_status="superseded",
    )


async def _landed_late(input: MemoryRestoreInput, head: MemoryRow) -> bool:
    """Whether the served `head` is an Undo's restore (behind `if_superseded_by` when
    given). A record that cannot be read is a 503: the Undo may have landed."""
    if head.tombstoned_at is not None or str(head.status) == "superseded":
        return False
    try:
        return await _an_undos_restore(
            input, str(head.memory_id), int(head.version), input.if_superseded_by
        )
    except Exception as e:  # unknown: neither a no-op nor a finish is the true answer
        raise BackendUnavailableError(
            "could not tell whether the Undo landed; retry it",
            operation="memory.restore",
            outcome_unknown=True,
        ) from e


async def _an_undos_restore(
    input: MemoryRestoreInput, memory_id: str, version: int, superseded_by: str = ""
) -> bool:
    """Whether the row at `version` is the restore an Undo record names (behind
    `superseded_by` when given): an Undo whose answer was lost, or one already finished."""
    from server.memory.store.conflict_resolver import undo_recorded

    return await undo_recorded(input.org, input.namespace, memory_id, version, superseded_by)


async def _plain_restore_finishes_an_undo(
    input: MemoryRestoreInput, memory_id: str, version: int
) -> bool:
    """`_an_undos_restore` for an unguarded restore of a live row, before any lock: a
    record that cannot be read leaves it a plain no-op."""
    try:
        return await _an_undos_restore(input, memory_id, version)
    except Exception as e:  # noqa: BLE001 — an unread record is no restore to finish
        degradations.partial("memory.restore", "undo_record_unread", e)
        log.warning(
            "memory.restore: Undo record read failed for %s: %s", memory_id, error_summary(e)
        )
        return False


async def _restore_live(
    input: MemoryRestoreInput, row: MemoryRow, *, ch: Any
) -> MemoryRestoreOutput:
    """A restore of a live row with no Undo to finish: a no-op, unless an undelete whose
    answer and re-read were both lost left its search row deleted, which comes back now
    as the undelete would have brought it (the mirror is idempotent). Under Postgres the
    commit of an embedded row's undelete owes its search document, so the delivery worker
    brings it back instead. Such a plain restore, which finds the key live with no Undo to
    finish, supersedes nothing under the other name: it cannot tell a restore's row whose
    answer was lost from a live head no restore wrote, such as one a `namespace.rollback`
    reinstated beside a version under the other name, and a call that stores no row
    deletes none. The retry of an Undo whose restore landed (`_landed_late`) stores no row
    either, but supersedes: the Undo's record names that row.

    The repair runs under the key's write lock and checks again there, so an undelete
    still between its row and its search row, which holds the lock, ends first and is not
    answered as this call's. A document's restore (`decision_lineage.restore_row`) wrote
    no undelete before this call, so the one it repairs is another call's, a person's
    perhaps: it answers the row found live."""
    memory_id, version = str(row.memory_id), int(row.version)
    if not pg.enabled() and await _undelete_left_unmirrored(input, row.namespace, ch=ch):
        from server.memory.app import decision_lineage

        async with _key_lock(input, "the restore"):
            if await _undelete_left_unmirrored(input, row.namespace, ch=ch):
                repaired = await _repair_search_row(input, row.memory_type, ch=ch)
                if repaired is not None and not decision_lineage.document_restore_call():
                    return MemoryRestoreOutput(
                        restored=True,
                        memory_id=memory_id,
                        version=repaired,
                        from_status="tombstoned",
                    )
    return MemoryRestoreOutput(restored=False, memory_id=memory_id, version=version)


async def _repair_search_row(input: MemoryRestoreInput, memory_type: str, *, ch: Any) -> int | None:
    """Bring back the search row of the key's live head as its undelete would have, under
    the key's lock: the head's version, or None when the head has no search row to bring
    back (gone, deleted, high or redacted)."""
    existing = await _read_restorable(input)
    if (
        existing is None
        or existing.tombstoned_at is not None
        or existing.sensitivity == "high"
        or existing.redacted_at is not None
    ):
        return None
    await blacklist_guard.enforce_rows([build_memory_version_row(existing)])
    await _restore_embedding_mirror(
        ch,
        input,
        existing,
        memory_type,
        version=existing.version,
        status=str(existing.status or "active"),
    )
    return int(existing.version)


async def _undelete_left_unmirrored(input: MemoryRestoreInput, namespace: str, *, ch: Any) -> bool:
    """Whether the key's newest version under `namespace`, the name its head is stored
    under, is an undelete (the one before it deleted) while its newest search row there is
    still deleted."""
    params = {
        "org": input.org,
        "ns": namespace,
        "a": input.agent,
        "u": input.user_id,
        "s": input.session_id,
        "k": input.memory_key,
    }
    identity = """org = {org:String} AND namespace = {ns:String} AND agent = {a:String}
          AND user_id = {u:String} AND session_id = {s:String} AND memory_key = {k:String}"""
    found = await ch.query_all(
        f"""
        SELECT
            (SELECT arraySort(x -> -x.1, groupArray((version, tombstoned_at IS NOT NULL)))
             FROM loom.memory_versions WHERE {identity}) AS history,
            (SELECT argMax(tombstoned_at IS NOT NULL, version)
             FROM loom.memory_embeddings WHERE {identity}) AS search_deleted
        SETTINGS select_sequential_consistency = 1
        """,
        params,
    )
    if not found:
        return False
    history = found[0]["history"] or []
    undeleted = len(history) >= 2 and not history[0][1] and bool(history[1][1])
    return undeleted and bool(found[0]["search_deleted"])


async def _write_restore(
    input: MemoryRestoreInput, existing: MemoryRow, *, ch: Any
) -> tuple[int, str]:
    """Write the Undo's record, then its restore version; (that version, the status it
    restores). Under the key's lock."""
    import server.memory.store as memory_repo
    from server.observability import audit

    new_version = version_over(existing)
    # The search row takes the same status: ranking reads its own copy.
    status = await _status_before_retirement(existing, ch=ch)
    restore_row = memory_repo.build_memory_version_row(
        existing,
        version=new_version,
        updated_at=memory_repo.written_now(),
        status=status,
        superseded_by="",
        invalid_at=None,
    )
    _refuse_kind_row_in_shadow(restore_row)
    await pin_guard.refuse_beside_pin(restore_row, ch=ch)
    policy = await blacklist_guard.enforce_rows([restore_row])
    # The conflict resolver honours the Undo by this record, so it is written first,
    # under the lock, and its failure fails the Undo: no restore it would not see. A
    # record whose restore then fails names a version no row holds.
    note_budget_shape("undo")
    try:
        await audit.emit_strict(
            "memory.unsupersede",
            org=input.org,
            namespace=input.namespace,
            actor=writer_actor() or "-",
            subject={
                "memory_key": input.memory_key,
                "memory_id": str(existing.memory_id),
                "superseded_by": str(existing.superseded_by or ""),
                # The value restored and the restore's version: the resolver honours
                # the Undo while the row holds that value, from that version on.
                "content_sha256": str(existing.content_sha256 or ""),
                "version": new_version,
                **audit_label.subject_field(restore_row),
            },
        )
    except Exception as e:  # the Undo must not land without its record
        raise BackendUnavailableError(
            "the Undo could not be recorded; nothing was restored, retry the Undo",
            operation="memory.restore",
        ) from e
    mirror = functools.partial(_unsupersede, input, existing.namespace, status, ch=ch)
    await _insert_restore(
        input, restore_row, existing, ch=ch, what="the Undo", mirror=mirror, policy=policy
    )
    await _supersede_other_name(input, existing, new_version, status)
    return new_version, status


def _refuse_kind_row_in_shadow(row: Mapping[str, Any]) -> None:
    """A restore of a kind's or a decision's row stored in a derived shadow, refused 422
    `label_too_wide`, cause `record`, before anything is written: one a previous build or a
    memory.consolidate summary stored there (`labels.refuse_kind_row_in_shadow`)."""
    from server.memory.app import labels

    tags = [str(t) for t in row.get("tags") or ()]
    labels.refuse_kind_row_in_shadow(
        "memory.restore", str(row["namespace"]), str(row["memory_type"]), tags
    )


async def _supersede_other_name(
    input: MemoryRestoreInput, restored: MemoryRow, version: int, status: str
) -> None:
    """Once the restore's row is in at `version` with `status`, under the name `restored` is
    stored under: the key's live versions under the other name below `version`, tombstoned
    with their vectors and chunks as a keyed write's are, so the key has one current
    version across both names, the restored one. They are read whatever the caller may
    read, as a keyed write reads them, and split by the request's label scope of the
    target, which is read whatever the key holds: those the caller is served are judged
    and tombstoned on the request (`labels.supersede_other_name`), and the rest are judged
    and tombstoned the same way as private work (`_supersede_unserved`), so the request
    sends and counts what the same restore of a key with none of them does. A plain
    `memory.set` takes no key lock, so one under the other name may land after the
    restore's row: a version above `version` is newer than the restore and stays. A kept
    version stays, as does a version only a person may change when the call is not a
    person's (`protection_gate.left_to`), which a delete leaves too. A kept restored row
    supersedes none, as it sits beside the shared one; nor does a row restored
    `superseded` (a retired row a by-id tombstone removed), which serves nothing, so the
    key keeps its current version; and a restored proposal retires no accepted fact, as a
    proposal's write retires none. A failure is logged, from no request for a version the
    caller is not served, and leaves the restored row: reads resolve the two names by the
    served version. Idempotent: a retry finds nothing left to supersede."""
    import server.memory.store as memory_repo
    from server.memory.app import labels

    if label_rules.holds_kept(restored) or status == "superseded":
        return
    try:
        heads = await memory_repo.live_heads_of_key(
            _identity(input), input.memory_key, scope=WHOLE_NAMESPACE, strong=True
        )
        current = await label_scope.scope(input.org, [naming.target_of(input.namespace)])
        others = [
            h
            for h in heads
            if h.namespace != restored.namespace
            and h.version < version
            and not label_rules.holds_kept(h)
            and not (status == PROPOSED_STATUS and review_policy.holds_fact(h))
        ]
        # As the key's own read judges a row: the caller's own version is served under the
        # per-item mode `own` too.
        served = [h for h in others if label_scope.admits(h, current, table="loom.memory")]
        hidden = [h for h in others if not label_scope.admits(h, current, table="loom.memory")]
        served = await protection_gate.left_to(served, "delete")
    except Exception as e:  # noqa: BLE001 — the restored row stands; reads resolve the pair
        log.warning(
            "memory.restore: the version under the other name was left: %s", error_summary(e)
        )
        return
    await labels.supersede_other_name(served, "memory.restore")
    await labels.remove_unserved(
        "memory.restore", len(hidden), functools.partial(_supersede_unserved, hidden)
    )


async def _supersede_unserved(rows: list[MemoryRow]) -> None:
    """Tombstone `rows`, versions under the other name the request is not served, as
    superseded, less those only a person may change when the call is not a person's
    (`protection_gate.left_to`). Run as private work (`labels.remove_unserved`), so the
    read of the protection rule, which only such a version takes, counts for no request
    either. Raises a failure, which the private work logs for the operator from no request."""
    from server.memory.app.handlers import tombstone_unannounced

    left = await protection_gate.left_to(rows, "delete")
    await tombstone_unannounced(
        left, trace=label_rules.SUPERSEDED_TRACE, op="memory.restore", superseded=True
    )


async def _unsupersede(input: MemoryRestoreInput, namespace: str, status: str, *, ch: Any) -> None:
    """Serve the key's search rows again, as `status`, under `namespace`, the name its
    restored row is stored under."""
    import server.memory.store as memory_repo

    await memory_repo.unsupersede_embeddings(
        input.org,
        namespace,
        input.agent,
        input.user_id,
        input.session_id,
        input.memory_key,
        status=status,
        ch=ch,
    )


async def _restore_landed(input: MemoryRestoreInput, row: dict[str, Any]) -> bool | None:
    """Whether the key's head is the restore's `row`, read again after its insert failed:
    the insert may have landed with its answer lost. None when that is unknown. Under
    Postgres the read waits for a commit still holding the head (`settled_head_versions`),
    and a head below the row settles that it did not land: heads only move up. One above
    it may be a later write over a restore that landed. ClickHouse never settles a miss."""
    version = int(row["version"])
    try:
        if pg.enabled():
            key = identity_key(row)
            head = (await pg_memory.settled_head_versions([key])).get(key)
            if head is None or head > version:
                return None
            return head == version
        found = await _read_restorable(input)
    except Exception as e:  # noqa: BLE001 — best effort: an unknown outcome answers the 503
        log.warning("memory.restore: re-read after a failed insert failed: %s", error_summary(e))
        return None
    if found is not None and int(found.version) == version:
        return True
    return None


async def _reopen_facts(
    input: MemoryRestoreInput, existing: MemoryRow, version: int, *, ch: Any
) -> None:
    """Open again the facts the restored row states, dated at the restore (`version`):
    while it was retired or deleted, another row's revision or delete may have closed
    them. Named by the restore, so finishing it again writes nothing new."""
    from server.memory.app.triple_projections import reconcile_row_facts

    restore = f"{existing.memory_id}:{version}"
    # No failure payload names a 'high' row's content: its reopen reads the row as it is.
    hashes = (
        {}
        if existing.sensitivity == "high"
        else {str(existing.memory_id): str(existing.content_sha256)}
    )
    await reconcile_row_facts(
        input,
        [str(existing.memory_id)],
        reopen=True,
        op="memory.restore",
        ch=ch,
        hashes=hashes,
        # Versions are time_ns: the restore's version is when it was made (or just above a
        # head from a clock ahead), the same on its first write and every retry.
        restored_at=version_time(version),
        restore_id=uuid.uuid5(uuid.NAMESPACE_OID, restore).hex,
    )


async def _status_before_retirement(row: MemoryRow, *, ch: Any) -> str:
    """`conflicted` for a row retired while under review when a peer is still
    conflicted and lists it back; `duplicate` for a retired duplicate whose
    original is still served; `active` otherwise."""
    import server.memory.store as memory_repo

    # A swept retirement restored retired holds the sweep's `tombstoned` below it.
    was = await memory_repo.status_before(row, skipping=("superseded", "tombstoned"), ch=ch)
    status = await _standing(row, was, ch=ch)
    return status if status in ("duplicate", "conflicted") else "active"


async def _status_before_delete(row: MemoryRow, *, ch: Any) -> str:
    """The status a restore of the deleted `row` brings back: the one it held before its
    delete, as it stands now (`_standing`). memory.delete leaves it on the tombstone; a
    by-id tombstone (memory.dedup_resolve, a blacklist sweep, a resolve's `contract`)
    stamps `tombstoned` instead, so it is read from the version below."""
    import server.memory.store as memory_repo

    was = str(row.status or "active")
    if was == "tombstoned":
        was = await memory_repo.status_before(row, skipping=("tombstoned",), ch=ch) or "active"
    return await _standing(row, was, ch=ch)


async def _standing(row: MemoryRow, was: str, *, ch: Any) -> str:
    """`was`, a status `row` held before it was deleted or retired, as reads can serve it
    now: a duplicate whose original is no longer served, and a conflicted row no peer
    still in conflict lists back, come back `active`. The original and the peers are read
    as the request reads them, under the row's target and its shadow through the label
    scope, and as no principal reads them for a restore with no caller that judges its
    peers so (`label_scope.peers_judged_as`): a row its caller is not served decides
    nothing, and a row of the other name counts as one of its own."""
    import server.memory.store as memory_repo

    target = naming.target_of(row.namespace)

    async def peer(memory_id: str) -> MemoryRow | None:
        with label_scope.judging_peers():
            return await memory_repo.get_by_id(
                memory_id,
                org=row.org,
                namespace=target,
                ch=ch,
                scope=WHOLE_NAMESPACE,
                fresh=True,
                strong=True,
            )

    if was == "duplicate":
        if not row.duplicate_of:
            return "active"
        # Still hidden behind the row it repeats, unless that one is gone.
        original = await peer(row.duplicate_of)
        # Reads only stand the original in for it while it is served and not ended.
        return "duplicate" if original is not None and served_now(original) else "active"
    if was != "conflicted":
        return was
    # A peer deleted or resolved while this row was away leaves nothing to review.
    for peer_id in row.conflict_with:
        other = await peer(peer_id)
        if other is None or other.status != "conflicted":
            continue
        if str(row.memory_id) in other.conflict_with:
            return "conflicted"
    return "active"


def _attested(row: MemoryRow) -> bool:
    """The row's attestation still covers its content (the embeddings `verified` flag)."""
    from server.memory.domain.trust import verification_state

    state = verification_state(row.verified_by, row.verified_sha256, row.content_sha256)
    return state in ("human", "process")


def _invalid_at_after_restore(existing: MemoryRow, status: str) -> datetime | None:
    """A tombstone that also stamped invalid_at (a summary that lost its last source)
    stamped both at once: undoing it clears both. A retirement (restored as `status`
    `superseded`) keeps its stamp, even one deleted in the same second."""
    if status != "superseded" and existing.invalid_at == existing.tombstoned_at:
        return None
    return existing.invalid_at


async def _restore_embedding_mirror(
    ch: Any, input: Any, existing: MemoryRow, memory_type: str, *, version: int, status: str
) -> None:
    """Propagate a restore to memory_embeddings, for every memory type (delete's mirror),
    at the restore's `version`, which is above the delete's search tombstone, as `status`,
    under the name `existing` is stored under: a key stored in the shadow keeps its search
    row there. A 'high' row gets none: its key's last rows are a retired vector or a fence,
    and reviving either would serve it."""
    import server.memory.store as memory_repo

    if existing.sensitivity == "high":
        return

    # Vectors live only on the embeddings table (re-read here);
    # other columns mirror from `existing`. argMax keys on version
    # (the RMT merge key). `key_embedding_dim` is not named after its column: that
    # alias would be substituted into the argMaxIf conditions and nest an aggregate
    # (ILLEGAL_AGGREGATION, every restore). The key-vector pair uses argMaxIf to skip
    # rows holding the schema default ([], dim 0), which would
    # otherwise win as the latest version.
    existing_emb_rows = await ch.query_all(
        """
        SELECT
            argMax(embedding_model, version) AS embedding_model,
            argMax(embedding_dim, version)   AS embedding_dim,
            argMax(embedding, version)       AS embedding,
            argMax(content_excerpt, version) AS content_excerpt,
            argMax(content_sha256, version)  AS content_sha256,
            argMax(applies_when, version)    AS applies_when,
            argMaxIf(memory_key_embedding, version,
                     memory_key_embedding_dim != 0)
                AS memory_key_embedding,
            argMaxIf(memory_key_embedding_dim, version,
                     memory_key_embedding_dim != 0)
                AS key_embedding_dim
        FROM loom.memory_embeddings
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND agent = {agent:String}
          AND user_id = {uid:String}
          AND session_id = {sid:String}
          AND memory_key = {k:String}
        """,
        params={
            "org": input.org,
            "ns": existing.namespace,
            "agent": input.agent,
            "uid": input.user_id,
            "sid": input.session_id,
            "k": input.memory_key,
        },
    )
    if existing_emb_rows:  # a dim-0 stub is restored like a vector
        emb = existing_emb_rows[0]
        sha = served_content_sha256(existing.value)
        cues = list(existing.applies_when)
        rebuilt = embedding_texts(
            memory_type, existing.value, memory_repo.stored_value_text(existing), input.memory_key
        )[0]
        restored_excerpt = str(emb.get("content_excerpt") or "") or rebuilt
        embedding, dim = list(emb["embedding"]), int(emb["embedding_dim"] or 0)
        readable = readable_excerpt(
            restored_excerpt, memory_type=memory_type, memory_key=input.memory_key
        )
        if (
            readable != restored_excerpt
            or not sha
            or emb.get("content_sha256") != sha
            or (emb.get("applies_when") or []) != cues
        ):
            # The worker must embed the restored text before search can serve it.
            restored_excerpt, embedding, dim = rebuilt, [], 0
        # This row wins FINAL, so it must carry every persisted
        # column or the schema default shadows the prior value.
        restore_emb_row = memory_repo.build_embedding_row(
            org=input.org,
            namespace=existing.namespace,
            agent=input.agent,
            user_id=input.user_id,
            session_id=input.session_id,
            run_id=existing.run_id,
            memory_key=input.memory_key,
            memory_type=memory_type,
            scope="private",
            content_excerpt=restored_excerpt,
            embedding_model=emb["embedding_model"],
            embedding_dim=dim,
            embedding=embedding,
            memory_key_embedding=list(emb.get("memory_key_embedding") or []),
            memory_key_embedding_dim=int(emb.get("key_embedding_dim") or 0),
            confidence=float(existing.confidence),
            tombstoned_at=None,
            created_at=naive_utc_now(),
            version=version,
            tags=list(existing.tags or []),
            entities=list(existing.entities or []),
            # Carried forward so restore doesn't zero them under FINAL.
            files=list(getattr(existing, "files", None) or []),
            content_sha256=sha,
            concepts=list(getattr(existing, "concepts", None) or []),
            applies_when=cues,
            status=status,
            temporal_anchor=existing.temporal_anchor,
            temporal_confidence=getattr(existing, "temporal_confidence", 0.0),
            valid_at=existing.valid_at,
            valid_to=existing.valid_to,
            invalid_at=_invalid_at_after_restore(existing, status),
            source_class=existing.source_class,
            verified=1 if _attested(existing) else 0,
            # Must match the loom.memory restore row's cleared
            # expiry or the row vanishes from search at the stale one.
            expires_at=None,
            reinforcement_count=existing.reinforcement_count,
            last_reinforced_at=existing.last_reinforced_at,
            mentioned_at=existing.mentioned_at,
            source_resource_id=existing.source_resource_id or "",
            **label_scope.carried(existing, label_scope.DEPENDENT_COLUMNS),
        )
        from server.memory.store import insert_embedding_rows

        await insert_embedding_rows([restore_emb_row], ch=ch)


def _deleted(tombstoned_at: Any, status: Any) -> bool:
    """Whether a head is a tombstone to restore: one with a delete time, or a live head
    still at the `tombstoned` status a by-id tombstone records, which no read serves
    (rolling-upgrades rule 438)."""
    return tombstoned_at is not None or str(status or "") == "tombstoned"


async def _record_erasure_reversal(
    input: MemoryRestoreInput, memory_id: str, tombstoned_at: datetime, ch: Any
) -> None:
    """The audit rows of a restore that reverses an erasure: one per erasure request of the
    namespace or the user, requested before the row was tombstoned and not completed an hour
    before it. A failed insert leaves the restore standing."""
    try:
        scope_match = (
            "(scope_type = 'namespace' AND scope_value = {ns:String})"
            " OR (scope_type = 'user_id' AND scope_value = {uid:String})"
        )
        matching = await ch.query_all(
            f"""
            SELECT id AS erasure_id, scope_type, scope_value
            FROM loom.erasure_requests FINAL
            WHERE org = {{org:String}}
              AND ({scope_match})
              AND requested_at <= {{tombstoned_at:DateTime}}
              AND (completed_at IS NULL
                   OR completed_at >= {{tombstoned_at:DateTime}} - INTERVAL 1 HOUR)
            ORDER BY requested_at DESC
            LIMIT 5
            """,
            params={
                "org": input.org,
                "ns": input.namespace,
                "uid": input.user_id,
                "tombstoned_at": tombstoned_at.replace(tzinfo=None),
            },
        )
        if matching:
            await ch.insert(
                "loom.erasure_reversals",
                [
                    {
                        "erasure_id": str(m["erasure_id"]),
                        "org": input.org,
                        "scope_type": str(m["scope_type"]),
                        "scope_value": str(m["scope_value"]),
                        "memory_id": memory_id,
                        "memory_key": input.memory_key,
                        "restored_by": writer_actor(),
                    }
                    for m in matching
                ],
            )
    except Exception as e:  # noqa: BLE001 — audit insert failure must not undo the restore
        log.warning("erasure-reversal audit insert failed (non-fatal): %s", error_summary(e))


async def handle_memory_restore(input: MemoryRestoreInput) -> MemoryRestoreOutput:
    """Reverse an automatic tombstone, a withdrawal or a supersession when consent permits
    it.

    Within the 14-day grace window, a restorable tombstone is copied forward with
    a higher version and tombstoned_at=NULL on memory and its search mirror, at the
    status it held before its delete (`_status_before_delete`); so is a live head still
    at `tombstoned` (`_deleted`), at any age.
    An older tombstone answers expired=True. Explicit deletion or clearing leaves
    permanent refusal, so its content cannot be republished; a version withdrawn by
    memory.delete_version (`withdraw_version`) left none, and comes back as an
    automatic tombstone does.


    A retired (`superseded`) row is served again by `_restore_superseded`, whose two
    preconditions hold it to the retirement on screen: `if_superseded_by` (still
    retired behind that memory) and `only_if_superseded` (still retired, never a delete
    since). Either one routes here.

    Idempotent: an already-live row returns restored=False, unless it is an Undo's restore
    (whose answer may have been lost): the call finishes it, again if need be, and answers
    restored.

    An undelete of the decision extractor's row, other than a document restore's own
    (`decision_lineage.restore_row`), first clears a document restore's stamp on the row's
    edges under the key's lock (`decision_lineage.clear_person_restore`), so they mark a
    person's restore; a failed read or write of the edges refuses it with nothing written.
    """
    import server.memory.store as memory_repo

    if input.agent == "*":
        raise ValidationError("memory.restore needs a concrete agent, not '*'")
    ch = get_client()
    # The head that routes the restore, from the authority, so under Postgres a delete not
    # yet delivered to ClickHouse is restored.
    row = await _read_restorable(input)
    if row is None:
        return MemoryRestoreOutput(restored=False)
    live = not _deleted(row.tombstoned_at, row.status)
    memory_id, version = str(row.memory_id), int(row.version)
    guarded = input.if_superseded_by or input.only_if_superseded
    retired = live and str(row.status or "") == "superseded"
    if (
        guarded
        or retired
        or (live and await _plain_restore_finishes_an_undo(input, memory_id, version))
    ):
        # Undo of an automatic retirement, or the finish of one whose answer was lost:
        # `_restore_superseded` rechecks on the strong head, under the key's lock.
        return await _restore_superseded(input, ch)
    if live:
        return await _restore_live(input, row, ch=ch)

    # Past the retention TTL the data is gone — report expired explicitly
    # so the UI shows "outside the grace window" not a generic 404.
    tombstoned_at = row.tombstoned_at
    if tombstoned_at is not None and tombstoned_at.tzinfo is None:
        tombstoned_at = tombstoned_at.replace(tzinfo=UTC)
    if tombstoned_at is not None:
        age = datetime.now(UTC) - tombstoned_at
        if age.days >= 14:
            return MemoryRestoreOutput(restored=False, expired=True)

    # The key's write lock, as the Undo of a retirement takes it: a conditional revision
    # holds it from its read to its insert, and this must not write over that revision.
    async with _key_lock(input, "the restore"):
        # Drawn before the read and lifted above the head read below (`version_over`): a
        # write drawing a version above the restore's outranks it.
        drawn = next_version()
        existing = await _read_restorable(input)
        if existing is None or not _deleted(existing.tombstoned_at, existing.status):
            # Race: tombstone vanished between the SELECT above and here.
            return MemoryRestoreOutput(restored=False, memory_id=memory_id, version=version)
        if existing.redacted_at is not None:
            # Deleted, then redacted: a restore would bring back only the placeholder.
            return MemoryRestoreOutput(
                restored=False,
                memory_id=str(existing.memory_id),
                version=int(existing.version),
                redacted=True,
            )
        status = await _status_before_delete(existing, ch=ch)
        new_version = version_over(existing, drawn)
        restore_row = memory_repo.build_memory_version_row(
            existing,
            version=new_version,
            updated_at=memory_repo.written_now(),
            status=status,
            tombstoned_at=None,
            invalid_at=_invalid_at_after_restore(existing, status),
            expires_at=None,
            on_expire="",
            expire_reason="",
            # A move's tombstone names the row it moved to; the restored row stays at its
            # key. A restored duplicate keeps naming its original, and so does a retired
            # row a by-id tombstone removed, which keeps the row's own for an Undo.
            duplicate_of=(
                existing.duplicate_of
                if status == "duplicate"
                or (status == "superseded" and existing.status == "tombstoned")
                else ""
            ),
        )
        _refuse_kind_row_in_shadow(restore_row)
        await pin_guard.refuse_beside_pin(restore_row, ch=ch)
        if (input.agent, input.user_id, input.session_id) == EXTRACTOR_WRITER:
            # A decision's row: `clear_person_restore` clears a document restore's stamp.
            from server.memory.app import decision_lineage

            await decision_lineage.clear_person_restore(
                input.org, extractor_key(input.namespace, input.memory_key), str(existing.memory_id)
            )
        await _write_undeleted(
            input, restore_row, existing, row.memory_type, version=new_version, status=status, ch=ch
        )
        await _supersede_other_name(input, existing, new_version, status)

    # A fact the row states may have closed while it was deleted.
    await _reopen_facts(input, existing, new_version, ch=ch)

    # If this row was tombstoned inside an erasure's scope + time window,
    # record the restore as a reversal so the audit log stops claiming
    # "completed". Match is generous (scope overlap) — better to over-count
    # than to silently lie in the audit trail. A head with no delete time had its
    # delete undone, and recorded, by the restore that left it `tombstoned`.
    if tombstoned_at is not None:
        await _record_erasure_reversal(input, memory_id, tombstoned_at, ch)

    return MemoryRestoreOutput(
        restored=True,
        from_status="tombstoned",
        memory_id=memory_id,
        version=new_version,
    )


async def _write_undeleted(
    input: MemoryRestoreInput,
    restore_row: dict[str, Any],
    existing: MemoryRow,
    memory_type: str,
    *,
    version: int,
    status: str,
    ch: Any,
) -> None:
    """Insert the undelete's row `restore_row` at `version` with its search document and its
    `memory.restored` announcement, under the key's high fence when `existing` is high."""
    # Its search document mirrors the delete's logic, for every memory type.
    mirror = functools.partial(
        _restore_embedding_mirror,
        ch,
        input,
        existing,
        memory_type,
        version=version,
        status=status,
    )

    # Announced once the row is live, before anything else can fail: a retry finds
    # the key live and restores (and announces) nothing.
    async def _announce() -> None:
        if await webhooks.announce([("memory.restored", restore_row)]):
            note_budget_shape("webhook")

    from server.memory.app.high_fence import fence_high, fenced_once_committed

    # The key is high again: a plain write still embedding lands below the fence.
    fence = [(identity_key(existing), version)] if existing.sensitivity == "high" else []
    async with fenced_once_committed(lambda: fence, op="memory.restore", ch=ch) as answer:
        try:
            await _insert_restore(
                input,
                restore_row,
                existing,
                ch=ch,
                what="the restore",
                mirror=mirror,
                landed=_announce,
                on_commit=answer.mark_committed,
            )
        finally:
            if fence and not pg.enabled() and answer.committed:
                await fence_high(fence, ch=ch)
