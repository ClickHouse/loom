"""The org_delete job: it erases the rows of every org org.delete moved to `deleting`, then
moves the org to `deleted` (docs/architecture/cells.md, "Deleting an org"). One worker runs
it on each cell, and with no router on the deployment; a record per org (`org_deletions`)
keeps its place. A pass takes the steps in order:

0. Start what is due: each org of the cell (with no router, of the deployment) whose
   scheduled deletion's grace has ended moves to `deleting` through the directory.
1. Find work: a record for each org newly deleting in the deployment's own record of it.
2. Stop wait: nothing is erased before `stop_from + S + D` (tests/unit/test_org_stop_model.py);
   at its end the deletion's governance record is written (`governance_journal`).
3. Postgres, a cell only: the content key step (`org_delete_content.key_step`), whose
   commit leaves no sealed byte of the org's content readable; each worker account's token
   deleted at its source worker, the batch tables in key order; then the content shard step
   (`org_delete_content.shard_step`), which waits for the masking pass to drop the org's
   rows on pooled shards and drops its dedicated databases, then its directory rows; then
   the org's audit outbox.
4. ClickHouse: what no `org` column reaches (the control-state keys that name the org among
   them, under either authority), then one delete a table for every org due (a partition
   drop an org where `org_scope.delete_orgs` says so), the batch logs by the content id the
   record keeps. While a `loom authority migrate` pre-copy exists, the org's rows are then
   deleted from its Postgres too.
5. Count what is left, in the pre-copy too; rows found, or a failed step, send the org round
   again, ROUNDS times. A count that finds nothing is the deletion's receipt, kept on the
   record: each store it counted, at 0, and when it ran.
6. Close: the router, or the deployment's directory, moves the org to `deleted`.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Collection
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from server.auth import local_orgs, org_claims, tenancy
from server.core import (
    authority_copy,
    ch_errors,
    election_fence,
    governance_journal,
    object_store,
    org_admins,
    org_names,
    org_registry,
    pg,
)
from server.core.ch import decision_reads
from server.core.errors import GovernanceOutboxUnavailable, caller_text
from server.core.listed_names import quoted_name
from server.erasure.app import backends
from server.erasure.store import org_deletions as store
from server.erasure.store import org_scope
from server.erasure.store.mutations import MutationFailed, MutationStillRunning
from server.erasure.store.org_deletions import (
    CANCELLED,
    CLOSE,
    CONTENT_KEYS,
    CONTENT_SHARDS,
    COUNT,
    DELETE,
    DONE,
    ERASE,
    PG_BATCHES,
    STUCK,
    WAIT,
    Deletion,
)
from server.erasure.store.steps_item_links import delete_check_cursors_by_org
from server.erasure.store.steps_ledgers import drop_instance_transfers
from server.identity.api.models_org import OrgDeletion
from server.knowledge.app.mcp_worker_credentials import (
    REVOKE_WAIT_S,
    CleanupIncomplete,
    CleanupProgressed,
    revoke_for_org,
)
from server.observability import audit, metrics
from server.settings import settings

log = logging.getLogger(__name__)

ORGS_PER_DELETE = 1000  # not a setting: orgs one delete or count statement of a pass names
DUE_PAGE = 500  # not a setting: due orgs one directory list answers, the list's page
# A round is a count that found rows, or a failed or unconfirmed step.
ROUNDS = 3  # not a setting: rounds before a deletion stops
OUTBOX_PAGE = 500  # not a setting: audit rows one publish call takes
WORKER = "org_delete"


def serves() -> bool:
    """Whether this deployment deletes orgs: a Postgres cell, or a ClickHouse-only
    deployment with no router whose gate reads its own directory."""
    if org_admins.local():
        return org_registry.gates_locally()
    return bool(settings.cell) and pg.enabled()


async def worker_deadlines() -> dict[str, float]:
    """The enabled workers that can still write an org's rows (`registry.ORG_PICKS`; an
    `ORG_FREE_WORKERS` row writes no org's), each with its largest pass deadline, now or in
    its last passes. A pass reads it once for every org it bounds (`stop_bound_s`)."""
    from server.workers import registry, status_store

    deadlines = {
        n: registry.pass_deadline_seconds(n)
        for n in registry.enabled_worker_names()
        if n in registry.ORG_PICKS
    }
    for row in await status_store.latest_rows(strict=True):
        name = row.get("worker")
        if name in deadlines:
            deadlines[name] = max(deadlines[name], float(row.get("deadline_s") or 0.0))
    return deadlines


async def stop_bound_s(org: str, deadlines: dict[str, float]) -> float:
    """D for `org`: the largest of `deadlines` (`worker_deadlines`), where the workers that
    write only for a configured repository (`registry.REPOSITORY_WORKERS`) count only for
    an org that holds a repository registry row, active or removed, or that an operator
    entry names; where content writers run, D adds how long after such a pass's last write
    one may still append a batch log row (`content_writer.last_log_bound_s`)."""
    from server.code.domain.index import repos
    from server.workers import registry

    if org not in repos.operator_orgs() and not await store.held_repository(org):
        deadlines = {n: d for n, d in deadlines.items() if n not in registry.REPOSITORY_WORKERS}
    bound = max(deadlines.values(), default=0.0)
    if settings.content_writer_port:
        # Imported here alone: ClickHouse-only and Loom Lite never import it.
        from server.knowledge.app import content_writer

        bound += content_writer.last_log_bound_s()
    return bound


class _Pass:
    """One pass: its records, its clock and its time left."""

    def __init__(self, records: list[Deletion], budget_s: float, now: datetime) -> None:
        self.records = records
        self.budget_s = budget_s
        self.ends = time.monotonic() + budget_s
        self.now = now  # the store's clock; read again before the count
        self.led = False

    def left_s(self) -> float:
        return self.ends - time.monotonic()

    def lead(self) -> bool:
        """True at the first call only: the first namespace the content key step reaches in
        the pass leads it (`org_delete_content.key_step`)."""
        if self.led:
            return False
        self.led = True
        return True

    def due(self, step: str) -> list[Deletion]:
        return [
            r
            for r in self.records
            if r.step == step and (r.quiet_at is None or r.quiet_at <= self.now)
        ]


async def run(budget_s: float) -> dict[str, int]:
    """One pass of the job within `budget_s`; its counts."""
    if not serves():
        return {"orgs": 0}
    await _start_due()
    # not served: the deletions' own records, which hold no document text
    new, records, reactivated = await store.open_deletions()
    for record in reactivated:
        log.warning(
            "org_delete: org %r is no longer deleting: its deletion is cancelled", record.org
        )
        record.step, record.completed_at = CANCELLED, await store.clock()
        await store.save(record)
    if new and not await store.registry_required():
        # A deleted org has no live row, which only a required registry refuses.
        log.warning("org_delete: %d org(s) wait for this cell's registry to be required", len(new))
        new = []
    # A deletion that starts or waits needs D: the workers' part of it is read once a pass.
    bounded = bool(new) or any(r.step == WAIT for r in records)
    deadlines = await worker_deadlines() if bounded else {}
    for org in new:
        records.append(await store.start(org, await stop_bound_s(org, deadlines)))
    if not records:
        metrics.record_org_delete(waiting=0, stuck=0)
        return {"orgs": 0}
    work = _Pass(sorted(records, key=lambda r: r.org), budget_s, await store.clock())
    await _wait(work, deadlines)
    waiting = 0
    if not org_admins.local():
        waiting += await _content_keys(work)
        await _pg_batches(work)
        waiting += await _content_shards(work)
        await _publish(work)
    await _erase(work)
    waiting += await _delete(work)
    work.now = await store.clock()
    await _count(work)
    await _close(work)
    stuck = sum(r.step == STUCK for r in work.records)
    metrics.record_org_delete(waiting=waiting, stuck=stuck)
    return {"orgs": len(work.records), "closed": sum(r.step == DONE for r in work.records)}


async def _start_due() -> None:
    """Step 0: each org of this cell (with no router, of the deployment) whose scheduled
    deletion's `delete_after` has passed moves to `deleting`, through the directory's
    delete, which moves only an org still past it: one a platform admin reactivated since
    the list stays as it is. On a cell the deleting row reaches `loom.orgs` by the feed,
    and a later pass starts its deletion. A failed list or move waits for the next pass."""
    directory = org_claims.org_directory()
    actor = f"worker:{WORKER}"
    after = ""
    while True:
        try:
            rows = await directory.list_rows(
                after, DUE_PAGE, on_cell=settings.cell or None, due=True
            )
        except Exception as e:  # noqa: BLE001 — the rest of the pass runs without it
            log.warning("org_delete: the orgs whose deletion is due were not read: %s", e)
            return
        for row in rows:
            try:
                await directory.delete(row["org"], actor, grace_s=0, due=True)
            except Exception as e:  # noqa: BLE001 — one org's move must not stop the others
                log.warning("org_delete: org %r's due deletion did not start: %s", row["org"], e)
        if len(rows) < DUE_PAGE:
            return
        after = rows[-1]["org"]


async def _wait(work: _Pass, deadlines: dict[str, float]) -> None:
    s = float(settings.jwt_revocation_max_stale_seconds)
    for record in work.records:
        if record.step != WAIT:
            continue
        if work.now < record.stop_from + timedelta(seconds=s + record.d_s):
            continue
        d_s = await stop_bound_s(record.org, deadlines)
        if d_s > record.d_s:
            record.d_s = d_s  # a deadline raised during the wait extends it
        elif await _recorded(record):
            record.step = _first_step()
        else:
            continue
        await store.save(record)


def _first_step() -> str:
    """The step after the stop wait: on a cell the content key step, which an org with no
    content namespace passes at once, else the erase step."""
    return ERASE if org_admins.local() else CONTENT_KEYS


async def _content_keys(work: _Pass) -> int:
    """Step 3's content key step for each org due (`org_delete_content.key_step`), oldest
    deletion first, which moves it to its Postgres batches. Each org has an even share of
    the pass's time left (`_share`): one for each org from it on, and one for the orgs at
    the later steps, counting an org that finished its key step earlier in this pass. An org
    its share runs out on goes on at the next pass from where it stopped, and the orgs the
    pass ends before wait for the next, both logged with no round counted; a failure counts
    a round.

    A namespace's move abort or drop is bounded by the pass's time left, not the org's
    share: a share can be shorter than the abort's lease wait at every pass. The first
    namespace the step reaches in the pass, whichever org it belongs to, leads the step: its
    abort or drop is cut at that time rather than refused for its wait, and a cut counts a
    round (`org_delete_content._stop_move`). The orgs go oldest deletion first
    (`stop_from`), so an org deleted later never takes the lead from one deleted earlier.
    Returns the number of orgs left for the next pass."""
    from server.erasure.app import org_delete_content

    due = sorted(work.due(CONTENT_KEYS), key=lambda r: r.stop_from)
    steps = (PG_BATCHES, CONTENT_SHARDS, ERASE, DELETE, COUNT)
    waiting = 0
    for i, record in enumerate(due):
        if work.left_s() <= 0:
            log.info(
                "org_delete: the content key step of %d org(s) waits for the next pass: "
                "the pass's time ran out",
                len(due) - i,
            )
            waiting += len(due) - i
            break
        later = 1 if any(work.due(s) for s in steps) else 0
        share = _share(work, len(due) - i + later)
        try:
            done = await org_delete_content.key_step(
                record, share, abort_left_s=work.left_s, leads=work.lead
            )
            if not done:
                log.info(
                    "org_delete: the content key step of org %r goes on at the next pass: "
                    "its time in this pass ran out",
                    record.org,
                )
                waiting += 1
        except Exception as e:  # noqa: BLE001 — one org's failure must not stop the others
            log.warning(
                "org_delete: the content key step of org %r failed: %s", record.org, _with_cause(e)
            )
            why = caller_text(e)  # the log line above has the whole text
            _another_round(record, {"failed": why}, why)
            await store.save(record)
    return waiting


async def _content_shards(work: _Pass) -> int:
    """Step 3's content shard step for each org past its batches
    (`org_delete_content.shard_step`), which moves it to its erase step once done. Each org
    has an even share of the pass's time left (`_share`), as at the key step, which bounds
    its cache drops: a warehouse replica that is down holds its own org, not the orgs after
    it. An org the step waits for (the masking pass, a shard or service that cannot answer
    now, a backup, a cache, a Cloud configuration not read, its share run out) is left for a
    later pass with no round counted, and so are the orgs the pass ends before, logged; a
    failure counts a round. Returns the number of orgs left waiting."""
    from server.erasure.app import org_delete_content

    due = work.due(CONTENT_SHARDS)
    steps = (ERASE, DELETE, COUNT)
    waiting = 0
    for i, record in enumerate(due):
        if work.left_s() <= 0:
            log.info(
                "org_delete: the content shard step of %d org(s) waits for the next pass: "
                "the pass's time ran out",
                len(due) - i,
            )
            waiting += len(due) - i
            break
        later = 1 if any(work.due(s) for s in steps) else 0
        try:
            if not await org_delete_content.shard_step(record, _share(work, len(due) - i + later)):
                waiting += 1
                continue
            record.step = ERASE
        except Exception as e:  # noqa: BLE001 — one org's failure must not stop the others
            log.warning(
                "org_delete: the content shard step of org %r failed: %s",
                record.org,
                _with_cause(e),
            )
            why = caller_text(e)  # the log line above has the whole text
            _another_round(record, {"failed": why}, why)
        await store.save(record)
    return waiting


def _with_cause(e: Exception) -> str:
    """`e`'s text, then what failed under it where a content shard's client wrapped that
    (`ch_errors.shard_cause`), which the wrapper's own text does not name."""
    cause = ch_errors.shard_cause(e)
    return str(e) if cause is e else f"{e} ({cause})"


async def _recorded(record: Deletion) -> bool:
    """Whether the deletion's governance record is written, before its first erase step,
    so a restore to a point after it erases the org again. A refused write leaves the org
    waiting for the next pass. Every pass writes the same record id, from the deletion's
    start, so a pass that wrote it and then failed before the step moved on adds none."""
    org = record.org
    change = governance_journal.removal_change(
        "org.delete",
        org=org,
        namespace="",
        body={"org": org},
        actor=f"worker:{WORKER}",
        filed_on="org",
        record_id=governance_journal.stable_record_id(
            "org.delete", f"{org}:{record.stop_from.isoformat()}"
        ),
    )
    try:
        await governance_journal.record(change)
    except GovernanceOutboxUnavailable:
        return False
    return True


async def _pg_batches(work: _Pass) -> None:
    """Step 3 for each org in it, in bounded transactions, until the pass's time runs out.
    An org asks its workers for an even share of the time left, and at least REVOKE_WAIT_S:
    a share for each org from it on, and one for the orgs at the content shard, erase,
    delete and count steps, counting an org that finished its batches earlier in this
    pass."""
    limit = settings.org_delete_batch_rows
    due = work.due(PG_BATCHES)
    steps = (CONTENT_SHARDS, ERASE, DELETE, COUNT)
    for i, record in enumerate(due):
        if work.left_s() <= 0:
            return
        if record.cursor is None:
            later = 1 if any(work.due(step) for step in steps) else 0
            wait_s = max(REVOKE_WAIT_S, work.left_s() / (len(due) - i + later))
            if not await _revoked(record, work, wait_s):
                continue
        place = record.cursor or {"table": 0, "after": None}
        while place["table"] < len(org_scope.PG_ORG_BATCHES):
            if work.left_s() <= 0:
                return
            batch = org_scope.PG_ORG_BATCHES[place["table"]]
            # Fenced: a pass of a deposed term writes no batch, cursor or quiet time.
            async with election_fence.transaction() as conn:
                n, left, last = await org_scope.delete_pg_batch(
                    conn, record.org, batch, place["after"], limit
                )
                if n < limit or last is None:
                    place = {"table": place["table"] + 1, "after": None}
                else:
                    place = {"table": place["table"], "after": last}
                record.cursor = place
                await store.save(record, conn)
                if n and batch.leased:
                    record.quiet_at = await store.raise_quiet(conn, record.org, left)
        record.step, record.cursor = CONTENT_SHARDS, None
        if record.quiet_at is None:
            record.quiet_at = work.now
        await store.save(record)


async def _revoked(record: Deletion, work: _Pass, wait_s: float) -> bool:
    """Whether every worker account of the org is settled before any batch runs: its source
    worker confirmed the token deleted, and its row went then, or no worker can be asked
    about it, and its batch deletes it. The row is the only record of where the token is.
    The workers are asked for `wait_s`. While one is unconfirmed the org stays at this step,
    and a pass that confirmed none counts as a round. With less than REVOKE_WAIT_S left in
    the pass the org waits for the next pass, and no round is counted."""
    if work.left_s() < REVOKE_WAIT_S:
        return False
    try:
        await revoke_for_org(record.org, wait_s=wait_s)
    except CleanupProgressed:
        return False  # each pass that deletes rows leaves fewer accounts
    except CleanupIncomplete:
        why = "a source worker has not confirmed that it deleted an account's token"
        _another_round(record, {"failed": why}, why)
        await store.save(record)
        return False
    return True


async def _publish(work: _Pass) -> None:
    """The audit rows the batches moved to the outbox, each org's own, once due."""
    from server.memory.app.pg_delivery import publish_audit_outbox

    for record in work.due(ERASE):
        while await publish_audit_outbox(OUTBOX_PAGE, org=record.org) == OUTBOX_PAGE:
            if work.left_s() <= 0:
                return


async def _erase(work: _Pass) -> None:
    """The steps of step 4 that reach what no coalesced delete can, once per org."""
    for record in work.due(ERASE):
        if work.left_s() <= 0:
            return
        try:
            if not await _erase_one(record):
                continue  # its audit rows are not all published yet
        except Exception as e:  # noqa: BLE001 — one org's failure must not stop the others
            log.warning("org_delete: erasing org %r failed: %s", record.org, e)
            why = caller_text(e)  # the log line above has the whole text
            _another_round(record, {"failed": why}, why)
        await store.save(record)


async def _erase_one(record: Deletion) -> bool:
    """Step 4's own steps for one org, which then moves to DELETE; False while its audit
    outbox holds rows still to publish (a parked one is left to the count)."""
    org = record.org
    if not org_admins.local() and await org_scope.outbox_pending(org):
        return False
    if record.final_sums is None:
        record.final_sums = await store.meter_totals(org)
    await drop_instance_transfers(org, org)
    await delete_check_cursors_by_org(org)
    await org_scope.delete_control_state(org)
    await org_scope.delete_objects(org)
    names = await store.org_namespaces(org)
    if names:
        for backend in backends.all_backends():
            await backends.delete_namespaces(backend, org, names)
    record.step = DELETE
    return True


class _Logs(NamedTuple):
    """The batch-log rows of the orgs of a step (`_logs_held`)."""

    held: dict[str, int]
    # The orgs whose rows were not counted, and why; '' when other work took the pass's time.
    unread: Collection[str] = ()
    why: str = ""


def _content_ids(records: list[Deletion]) -> dict[int, str]:
    """The orgs of `records` with a content id, which their content key step kept, by it:
    only they have batch logs."""
    return {int(r.content["org_id"]): r.org for r in records if r.content}


async def _logs_held(work: _Pass, ids: dict[int, str]) -> _Logs:
    """The batch-log rows of the orgs of `ids` (`_content_ids`), counted within the pass's
    time left; a failed count or replica sync leaves them unread. A count the pass's end
    cuts fails when it had more than half of the pass's budget, since a later pass gives it
    less than twice that; with less, other work took the time, and it waits for the next
    pass."""
    left = work.left_s()
    if not ids:
        return _Logs({})
    if left <= 0:
        return _logs_later(ids.values())
    try:
        async with asyncio.timeout(left) as pass_ends:
            return _Logs(await org_scope.count_batch_logs(ids))
    except Exception as e:  # noqa: BLE001 — unread batch logs hold their orgs, not the pass
        if not pass_ends.expired():
            return _logs_failed(ids.values(), e)
        if left <= work.budget_s / 2:
            return _logs_later(ids.values())
        cut = TimeoutError(f"it did not end in the {left:.0f} s the pass had left")
        return _logs_failed(ids.values(), cut)


def _logs_later(unread: Collection[str]) -> _Logs:
    log.info(
        "org_delete: the pass's time ran out before %s was counted; %d org(s) wait for the "
        "next pass: %s",
        org_scope.BATCH_LOGS,
        len(unread),
        ", ".join(repr(org) for org in sorted(unread)[:5]),
    )
    return _Logs({}, unread)


def _logs_failed(unread: Collection[str], e: Exception, what: str = "count") -> _Logs:
    log.warning("org_delete: the %s of %s failed: %s", what, org_scope.BATCH_LOGS, e)
    why = f"the {what} of {org_scope.BATCH_LOGS} failed: {caller_text(e)}"
    return _Logs({}, unread, why)


class _Failed(NamedTuple):
    """Why a table's delete failed, and what clears it."""

    why: str
    then: str


# The orgs a table held at their step, each with the failures that count a round for it.
_Held = dict[str, list[_Failed]]


def _unread(logs: _Logs) -> _Held:
    return {org: [_Failed(logs.why, _LOGS_FIRST)] if logs.why else [] for org in logs.unread}


async def _counted(
    batch: list[Deletion], held: _Held, failed: _Failed | None = None
) -> list[Deletion]:
    """The orgs of `batch` not in `held`, which go on. Every other stays at its step, with a
    round counted and saved for its own failures and for `failed`, a delete's of the same
    pass; with none, other work took the pass's time and it counts none."""
    for record in batch:
        causes = [*([failed] if failed else []), *held.get(record.org, [])]
        if record.org in held and causes:
            why = "; ".join(c.why for c in causes)
            _another_round(record, {"failed": why}, why, then="; ".join(c.then for c in causes))
            await store.save(record)
    return [r for r in batch if r.org not in held]


async def _delete_tables(
    work: _Pass, orgs: list[str], ids: dict[int, str]
) -> tuple[bool, _Failed | None, _Held]:
    """The delete of each table that holds rows of `orgs`, the batch logs by the content
    ids `ids`: whether every one is done but for the orgs held, why one failed, and the orgs
    whose partition drop or batch logs hold them alone."""
    finished, logs = True, _Logs({})
    kept: _Held = {}
    failed: _Failed | None = None
    for table, engine in (await org_scope.org_tables()).items():
        if work.left_s() <= 0:
            finished = False
            continue
        reason = await org_scope.delete_running(table)
        if reason is not None:
            finished = False
            if reason:  # ClickHouse retries it; each pass that finds it failing is a round
                failed = _Failed(f"the delete on {table} keeps failing: {reason}", _CLEAR_FIRST)
            continue
        if table == org_scope.BATCH_LOGS:
            logs = await _logs_held(work, ids)
            held = logs.held
        else:
            held = await org_scope.count_orgs(table, orgs)
        if not held:
            continue
        try:
            wait_s = max(work.left_s(), 1)
            if table == org_scope.BATCH_LOGS:
                found = {i: org for i, org in ids.items() if org in held}
                await org_scope.delete_batch_logs(found, wait_s=wait_s)
            else:
                await org_scope.delete_orgs(table, engine, sorted(held), wait_s=wait_s)
        except org_scope.DropsLeft as e:
            log.warning("org_delete: %s", e)
            # With less than half of the pass's budget, other work took a cut drop's time.
            cut = [_DROP_CUT] if wait_s > work.budget_s / 2 else []
            rounds = {"cut": cut, "refused": [_DROP_REFUSED], "later": []}
            kept = {org: rounds[end] for org, end in e.left.items()}
        except MutationStillRunning:
            finished = False  # the next pass finds it still running, and waits
        except MutationFailed as e:
            log.error("org_delete: the delete on %s failed: %s", table, e)
            finished = False
            failed = _Failed(f"the delete on {table} failed", _CLEAR_FIRST)
        except Exception as e:
            if table != org_scope.BATCH_LOGS:
                raise
            # ClickHouse refused the DELETE or did not answer it in time: either holds the
            # orgs with rows there.
            logs = _logs_failed(held, e, "delete")
    for org, failures in _unread(logs).items():
        kept[org] = kept.get(org, []) + failures
    return finished, failed, kept


async def _delete(work: _Pass) -> int:
    """One delete per table naming every org due, up to ORGS_PER_DELETE, or a partition drop for
    each of them (`org_scope.delete_orgs`), then, while a pre-copy exists, each org's removal
    from it in its share of the pass's time. An org stays at this step with no round counted
    when that share runs out or every long Postgres session of this process is in use, and with
    one when the removal fails or the marker or the batch logs cannot be read. A
    partition drop that did not end holds its own org alone. Returns the number of orgs that
    wait for the next pass: those due past ORGS_PER_DELETE, and those a partition drop or the
    batch logs held with no round counted."""
    due = work.due(DELETE)
    batch, waiting = due[:ORGS_PER_DELETE], len(due) - min(len(due), ORGS_PER_DELETE)
    if not batch:
        return waiting
    orgs = [r.org for r in batch]
    finished, failed, held = await _delete_tables(work, orgs, _content_ids(batch))
    if not failed:
        waiting += sum(not failures for failures in held.values())
    batch = await _counted(batch, held, failed)
    if not batch:
        return waiting
    if finished:
        try:
            copy = await authority_copy.marker()
        except Exception as e:  # noqa: BLE001 — an unread marker holds the batch, not the pass
            await _marker_failed(batch, e)
            return waiting
        now = await store.clock()  # the insert bound runs from the ClickHouse deletes
        later = 1 if work.due(COUNT) else 0
        for i, record in enumerate(batch):
            # An even share of the time left for each org from it on, and one for the orgs
            # at the count step: one large org holds no other for its passes.
            share = _share(work, len(batch) - i + later)
            if copy is None or await _forget_copy(share, copy, record):
                record.step = COUNT
                record.quiet_at = now + timedelta(seconds=float(settings.ch_timeout_write_s))
                await store.save(record)
    elif failed:
        for record in batch:
            _another_round(record, {"failed": failed.why}, failed.why, then=failed.then)
            await store.save(record)
    return waiting


# The warnings before the stuck line name the failure.
_COPY_FIRST = (
    "fix what keeps this worker from the `loom authority migrate` pre-copy first (most "
    "often LOOM_PG_DSN unset or naming another Postgres, or an unfinished `--abort`), then "
    "`loom org erase` runs it again"
)

# A ClickHouse-only deployment reads the marker whether or not a pre-copy ever ran.
_MARKER_FIRST = (
    "fix the failing read of loom.authority_copy first (the warning before this line gives "
    "its error), then `loom org erase` runs it again"
)


_LOGS_FIRST = (
    "fix the failing or hanging replica sync, count or delete of loom.content_batch_logs "
    "first (the warning before this line gives its error), then `loom org erase` runs it again"
)


def _share(work: _Pass, parts: int) -> Callable[[], float]:
    """The time left of one of `parts` even shares of the pass's time left, and of no less
    than a Postgres statement's bound (`pg_statement_timeout_ms`) while the pass has that
    much. The floor is for the pre-copy removal: a share shorter than one batch of it would
    cancel the same batch on every pass, and the org would never leave the copy. The key
    step, which checks its time before each namespace, and the shard step, whose cache
    drops wait for the replicas at most that time, take the same share. An org after one
    that took the floor gets what is left, or waits for the next pass."""
    left = work.left_s()
    floor = settings.pg_statement_timeout_ms / 1000
    ends = time.monotonic() + min(left, max(left / parts, floor))
    return lambda: ends - time.monotonic()


async def _forget_copy(
    left_s: Callable[[], float], copy: authority_copy.Marker, record: Deletion
) -> bool:
    """Delete `record`'s org from the `loom authority migrate` pre-copy, now that ClickHouse
    holds none of its rows for a pass to copy back: a pass copies a deleted scope again only
    once it reads it, and never deletes a refusal. False when the org is not removed yet: a
    failure counts a round and saves it; the time `left_s` gives it running out, or every
    long Postgres session of this process in use, counts none and leaves it as it was."""
    try:
        await authority_copy.forget_org(copy, record.org, left_s)
    except (authority_copy.OutOfTime, pg.PgSessionBusyError) as e:
        _later(record, "removal", e)
        return False
    except Exception as e:  # noqa: BLE001 — one org's failure must not stop the others
        log.warning("org_delete: removing org %r from the pre-copy failed: %s", record.org, e)
        await _copy_failed(record, e)
        return False
    return True


async def _copy_residue(
    left_s: Callable[[], float], copy: authority_copy.Marker, record: Deletion
) -> dict[str, int] | None:
    """The rows the pre-copy still holds of `record`'s org. None when they are not counted,
    as for `_forget_copy`."""
    try:
        return await authority_copy.org_residue(copy, record.org, left_s)
    except (authority_copy.OutOfTime, pg.PgSessionBusyError) as e:
        _later(record, "count", e)
        return None
    except Exception as e:  # noqa: BLE001 — one org's failure must not stop the others
        log.warning("org_delete: counting org %r in the pre-copy failed: %s", record.org, e)
        await _copy_failed(record, e)
        return None


def _later(record: Deletion, step: str, e: Exception) -> None:
    """Log the org's removal from the pre-copy, or its count there, left for a later pass:
    it counts no round, and an org it keeps waiting is found by this line."""
    why = (
        "its time in this pass ran out"
        if isinstance(e, authority_copy.OutOfTime)
        else "every long Postgres session of this process is in use"
    )
    log.info(
        "org_delete: the pre-copy %s of org %r waits for a later pass: %s", step, record.org, why
    )


async def _marker_failed(batch: list[Deletion], e: Exception) -> None:
    """Count a round for each org of `batch`, and save it: its step could not read the
    `loom authority migrate` marker."""
    log.warning("org_delete: reading the `loom authority migrate` marker failed: %s", e)
    for record in batch:
        await _copy_failed(record, e, then=_MARKER_FIRST)


async def _copy_failed(record: Deletion, e: Exception, then: str = _COPY_FIRST) -> None:
    why = caller_text(e)  # the warning logged before has the whole text
    _another_round(record, {"failed": why}, why, then=then)
    await store.save(record)


async def _count(work: _Pass) -> None:
    """Step 5 for every org due: one count a table for all of them, then, while a pre-copy
    exists, each org's rows there, counted in the time the pass has left. An org stays at
    this step with no round counted when that time runs out or every long Postgres session
    of this process is in use, and with one when the count of the pre-copy or of the batch
    logs fails, the latter also by not ending in most of a pass, or the marker cannot be
    read."""
    batch = work.due(COUNT)[:ORGS_PER_DELETE]
    if not batch:
        return
    orgs = [r.org for r in batch]
    left: dict[str, dict[str, int]] = {org: {} for org in orgs}
    logs = _Logs({})
    with decision_reads():  # a short count closes a deletion with rows live
        for table in await org_scope.deletion_tables():
            # Not `org_scope.count_left`: the pass's time bounds the batch logs' count.
            if table == org_scope.BATCH_LOGS:
                logs = await _logs_held(work, _content_ids(batch))
                held = logs.held
            else:
                held = await org_scope.count_orgs(table, orgs)
            for org, n in held.items():
                left[org][table] = n
    batch = await _counted(batch, _unread(logs))
    if not batch:
        return
    # A pass reading a replica the delete had not reached may have copied some back.
    try:
        copy = await authority_copy.marker()
    except Exception as e:  # noqa: BLE001 — an unread marker holds the batch, not the pass
        await _marker_failed(batch, e)
        return
    # The stores counted: a count that found nothing keeps each, at 0, as the receipt.
    stores = ["clickhouse", *([] if org_admins.local() else ["postgres"])]
    stores += [*([] if copy is None else ["pre_copy"]), "objects"]
    for record in batch:
        found = left[record.org]
        if not org_admins.local():
            found.update(await org_scope.pg_counts(record.org))
        if copy is not None:
            residue = await _copy_residue(work.left_s, copy, record)
            if residue is None:
                continue
            found.update(residue)
        if keys := await org_scope.control_state_residue(record.org):
            found["loom.control_state"] = keys
        found.update(await org_scope.object_residue(record.org))
        if parts := await org_scope.part_residue(record.org):
            found[object_store.scip_org_prefix(record.org)] = parts
        if not found:
            record.step, record.cursor = CLOSE, None
            record.counts, record.verified_at = dict.fromkeys(stores, 0), work.now
        else:
            why = "rows left in " + ", ".join(sorted(found))
            if _another_round(record, {"left": found}, why):
                record.step = _first_step()
                record.cursor = record.quiet_at = None
        await store.save(record)


# Erase alone meets the same failing delete again, so the log line says to clear it first.
_CLEAR_FIRST = (
    "clear that delete first (fix its cause, or KILL MUTATION on the table's mutation naming "
    "loom.org_delete), then `loom org erase` runs it again"
)

# A partition drop leaves no mutation to kill.
_DROP_REFUSED = _Failed(
    f"ClickHouse refused its partition drop on {org_scope.NAMESPACES}",
    f"fix the cause that the org_delete line naming {org_scope.NAMESPACES} gives, then "
    "`loom org erase` runs it again",
)
_DROP_CUT = _Failed(
    f"its partition drop on {org_scope.NAMESPACES} did not end in its time",
    "check Keeper's health and the table's rows in system.replication_queue (the org_delete "
    f"line naming {org_scope.NAMESPACES} gives its error), then `loom org erase` runs it again",
)


def _another_round(
    record: Deletion,
    cursor: dict[str, Any],
    why: str,
    then: str = "`loom org erase` runs it again",
) -> bool:
    """Count a round that left rows or failed; False once ROUNDS of them leave the org stuck,
    named in a log line, which says `then`, and the stuck gauge."""
    record.rounds += 1
    if record.rounds < ROUNDS:
        return True
    record.step, record.cursor = STUCK, cursor
    log.error(
        "org_delete: org %r is stuck after %d rounds (%s); %s",
        record.org,
        record.rounds,
        why,
        then,
    )
    return False


async def _close(work: _Pass) -> None:
    for record in work.due(CLOSE):
        org = record.org
        try:
            if org_admins.local():
                await local_orgs.mark_deleted(org)
                org_registry.note_local_change()
            else:
                await tenancy.ask_router(
                    org,
                    "org deleted",
                    "POST",
                    f"/cells/v1/cells/{settings.cell}/orgs/deleted",
                    json={"org": org},
                )
        except Exception as e:  # noqa: BLE001 — the next pass posts again
            log.warning("org_delete: org %r not closed: %s", org, e)
            continue
        record.step, record.completed_at = DONE, await store.clock()
        await store.save(record)
        await audit.emit(
            "org.deleted", org="-", namespace="-", actor=f"worker:{WORKER}", subject={"org": org}
        )


async def receipt(row: dict[str, Any]) -> OrgDeletion | None:
    """Where the deletion of the org whose directory row is `row` is, as its receipt link
    and org.get answer it: None while no deletion was asked. Scheduled, the row's
    `delete_after`; once deleting, the record's step, when its stop wait ends and, on a
    cell, when the org's sealed content became unreadable and when the last backup of its
    shards expires; once the count found nothing left, each store it counted at 0, the org's
    final usage sums and when. The record is this deployment's: a cell holds those of the
    orgs placed on it."""
    retired = row["state"] in org_names.RETIRED
    if row.get("delete_after") is None and not retired:
        return None
    answer = OrgDeletion(
        org=row["org"],
        state=row["state"],
        delete_after=row.get("delete_after"),
        deleting_at=row.get("deleting_at"),
        deleted_at=row.get("deleted_at"),
        step=None,
        wait_ends_at=None,
        unreadable_at=None,
        backups_expire_at=None,
        counts=None,
        final_sums=None,
        verified_at=None,
    )
    # not served: the deletion's own record, which holds no document text
    record = await store.record(row["org"]) if retired else None
    if record is None or record.step == CANCELLED:
        return answer
    s = float(settings.jwt_revocation_max_stale_seconds)
    answer.step = record.step
    answer.wait_ends_at = (record.stop_from + timedelta(seconds=s + record.d_s)).isoformat()
    if record.unreadable_at is not None:
        answer.unreadable_at = record.unreadable_at.isoformat()
    if record.backups_expire_at is not None:
        answer.backups_expire_at = record.backups_expire_at.isoformat()
    if record.verified_at is not None:
        answer.counts, answer.final_sums = record.counts, record.final_sums
        answer.verified_at = record.verified_at.isoformat()
    return answer


async def reopen(org: str) -> str:
    """`loom org erase`: run org `org`'s deletion again from its first step after the stop
    wait (`_first_step`), and leave one still in its stop wait to it; refused for an org
    neither deleting nor deleted. What was done."""
    state = await store.org_state(org)
    if state not in ("deleting", "deleted"):
        raise ValueError(
            f"org {quoted_name(org)} is {state or 'unknown here'}: only a deleted org is erased"
        )
    step = await store.reopen(org, _first_step())
    if step == WAIT:
        return f"org {org!r}: its deletion's stop wait still runs; the org is erased once it ends"
    if step is None:
        return f"org {org!r}: the next org_delete pass starts its deletion, stop wait included"
    return f"org {org!r}: its deletion runs again at the next org_delete pass"
