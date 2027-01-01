"""code.scip_ingest / code.scip_status / code.refresh handlers — the
surfaces CI pushes through: compiler-tier deltas (scip_ingest) and the
merge trigger (refresh) that tells loom "new code, index it now"."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import math
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from server.code.api.models_ingest import (
    CodeRefreshInput,
    CodeRefreshOutput,
    CodeScipIngestInput,
    CodeScipIngestOutput,
    CodeScipStatusInput,
    CodeScipStatusOutput,
)
from server.code.app.common import invalidate_index_as_of, require_code_intel, resolve_code_identity
from server.code.app.index import erasing
from server.code.app.index.entry_lock import entry_lease_ttl_s
from server.code.app.spans import set_code_span_attributes
from server.code.domain.index.blame_range import sha_text
from server.code.domain.index.compiler_tiers import watermark_key_for
from server.code.domain.index.scip_jobs import BATCH_STATUS
from server.code.store.index import CodeRepo, pg_scip_jobs, scip_objects, upload_jobs
from server.code.store.index.scip_staging import ScipBatch
from server.core import errors, leases, pg, pg_lease, rmt_carry
from server.core.background import TaskSet
from server.core.ch import own_write_reads
from server.core.datetimes import to_naive_utc
from server.core.errors import (
    LoomServerError,
    NotFoundError,
    OverloadedError,
    ValidationError,
    stored_caller_text,
)
from server.core.ttl_cache import TtlCache
from server.settings import settings

logger = logging.getLogger(__name__)


# (org, ns) -> the lock a refresh here holds. One dropped while held lets one more trigger
# past it to the lease.
_REFRESH_LOCKS: TtlCache[tuple[str, str], asyncio.Lock] = TtlCache(
    math.inf, name="code.refresh_locks", maxsize=10_000
)
_REFRESH_TASKS = TaskSet()


# The writers that index an entry from git hold the entry's refresh lease while they write
# its rows: the ingest pass for each entry it runs, a refresh, `loom code backfill` and
# `loom code reconcile --heal`, so no two of them index one entry at once. The embed writers
# take none. `loom code ship` holds it while it reads the entry's rows. A dead holder's
# lease expires after the entry lock's TTL (`entry_lease_ttl_s`).
def refresh_lease_name(org: str, ns: str) -> str:
    return f"code_refresh:{quote(org, safe='')}/{quote(ns, safe='')}"


def refresh_lease_holder(who: str) -> str:
    """The holder string each taker of the refresh lease uses: what it is, then its
    process, so a waiter can say what holds the lease."""
    return f"{who} on {leases.default_holder()}"


def command_refresh_lease(
    org: str, ns: str, who: str, on_wait: Callable[[str], None]
) -> contextlib.AbstractAsyncContextManager[leases.Lease]:
    """The refresh lease a command holds for the block while it writes or reads the entry's
    rows (`leases.cluster_lease`). It waits as long as an ingest pass may hold the lease,
    the `code_ingest` deadline, and tells `on_wait` each holder it waits for."""
    from server.workers.registry import pass_deadline_seconds

    return leases.cluster_lease(
        refresh_lease_name(org, ns),
        ttl_s=entry_lease_ttl_s(),
        wait_s=pass_deadline_seconds("code_ingest"),
        holder=refresh_lease_holder(who),
        on_wait=on_wait,
    )


@contextlib.asynccontextmanager
async def _held(org: str, ns: str, lock: asyncio.Lock, wait_s: float) -> AsyncIterator[bool]:
    """The lock, so a trigger here meanwhile answers `already_running`, then the refresh
    lease once its holder gives it up, within `wait_s`; False when it stayed held.
    LeaseUnavailable when the store did not answer: the refresh runs no pass then, as the
    ingest pass runs no entry whose lease it could not take."""
    async with lock:
        name = refresh_lease_name(org, ns)
        lease = await leases.take(
            name, ttl_s=entry_lease_ttl_s(), wait_s=wait_s, holder=refresh_lease_holder("a refresh")
        )
        if lease is None:
            yield False
            return
        async with lease.renewed():
            yield True


async def _settle_links(org: str, ns: str, by: float) -> None:
    """Follow the namespace's memory links, document anchors and vocabulary refs to the
    head the pass indexed, together, until loop time `by`, so their state is current when
    the refresh answers, not a worker interval later. Never raises."""
    await asyncio.gather(
        _settle_memory(org, ns, by), _settle_documents(org, ns, by), _settle_vocabulary(org, ns, by)
    )


async def _settle_memory(org: str, ns: str, by: float) -> None:
    """The memory link recheck until `by`: links another pass is checking, a recheck that
    fails and one cut at `by` are left to the link worker's next pass."""
    from server.memory.app import code_link_recheck

    await _settled(
        "memory links", org, ns, by, lambda: code_link_recheck.recheck_repository(org, ns)
    )


async def _settle_documents(org: str, ns: str, by: float) -> None:
    """The document anchor follow until `by`, left to the anchor worker as the memory leg
    leaves its links."""
    from server.knowledge.app import anchor_pass

    await _settled("document anchors", org, ns, by, lambda: anchor_pass.follow_repository(org, ns))


async def _settle_vocabulary(org: str, ns: str, by: float) -> None:
    """One slice of the vocabulary refs follow until `by`, left to its worker as the other
    legs leave theirs."""
    from server.identity.app import ontology_refs_pass

    await _settled(
        "vocabulary refs", org, ns, by, lambda: ontology_refs_pass.follow_repository(org, ns)
    )


async def _settled(
    what: str, org: str, ns: str, by: float, follow: Callable[[], Awaitable[Any]]
) -> None:
    from server.workers.status import log_pass_errors

    cut = asyncio.timeout_at(by)
    try:
        async with cut:
            result = await follow()
    except leases.LeaseBusy:
        logger.info("code.refresh(%s/%s): another pass is checking the %s", org, ns, what)
    except Exception:
        # the index is refreshed either way: the refresh answers for that alone
        if cut.expired():
            logger.warning("code.refresh(%s/%s): the %s check was cut short", org, ns, what)
        else:
            logger.exception("code.refresh(%s/%s): the %s check failed", org, ns, what)
    else:
        if result is not None:
            log_pass_errors(logger, f"code.refresh({org}/{ns}) {what}", result.errors)


async def _refresh_pass(org: str, ns: str) -> None:
    """The ingest pass of the namespace, as a refresh runs it."""
    from server.code.app.index.ingest_pass import run_pass

    result = await run_pass(org, ns)
    # The freshness envelope (as_of, 30 s cache) must not lag its own refresh.
    invalidate_index_as_of(org, ns)
    logger.info(
        "code.refresh(%s/%s): ingested %d commit(s), head %s",
        org,
        ns,
        result.commits,
        result.head[:12],
    )


async def _one_refresh(org: str, ns: str, lock: asyncio.Lock, wait_s: float) -> bool:
    """Whether a refresh's ingest pass ran to its end, under the lock and the lease
    (`_held`), waited for up to `wait_s`. An error taking them goes up: no pass ran."""
    try:
        async with _held(org, ns, lock, wait_s) as free:
            if not free:
                logger.info("code.refresh(%s/%s): the lease stayed held; no pass ran", org, ns)
                return False
            try:
                await _refresh_pass(org, ns)
            except Exception:
                logger.exception("code.refresh: ingest pass failed")
                return False
    except leases.LeaseLost:
        logger.warning("code.refresh(%s/%s): lease lost; the pass stopped", org, ns)
        return False
    return True


async def handle_code_refresh(input: CodeRefreshInput) -> CodeRefreshOutput:
    """CI push-trigger: 'new code just merged — index it NOW'.

    The per-merge poller (code_ingest worker) is the fallback cadence; this
    op is the fast path a merge-queue CI job calls right after pushing, so
    agents see the new code in seconds instead of waiting out the poll
    interval. Runs the SAME ingest pass the worker runs (same watermark,
    same idempotent upserts), scoped to the addressed namespace, under the
    namespace's lease across every replica. The poller's pass holds the lease of each
    entry it runs, and may have fetched before the push: a trigger waits for the lease,
    whoever holds it, then runs its own pass, so only triggers on one replica coalesce;
    with `wait`, a wait the lease store cannot answer fails the call (503).
    A mirror this host lacks is cloned in the background, not in the pass.
    A pass that ran to its end is followed by the recheck of the memories linked to the
    namespace's code (`_settle_links`), inside the wait when the caller waits.

    Only a CONFIGURED namespace can be refreshed: the addressed identity
    must match a repo entry (scalar config or LOOM_CODE_REPOS_JSON), else
    404. Branch choice lives in that config — CI can fire for any push,
    but only branches an operator configured ever get indexed. An entry another
    Loom instance indexes is refused (`INDEXED_ELSEWHERE`): this deployment runs
    no pass for it, and nothing is written.

    Works even when the poller worker is disabled, so a deployment can be
    trigger-only (LOOM_CODE_INGEST_ENABLED=false + CI calls after merge).
    """
    from server.code.domain.index.repos import (
        INDEXED_ELSEWHERE,
        externally_indexed,
        repo_for_namespace,
    )

    require_code_intel()
    org, ns = resolve_code_identity(input.org, input.namespace)
    cfg = repo_for_namespace(org, ns)
    if cfg is None:
        raise NotFoundError(f"namespace {org}/{ns} is not configured for code indexing")
    if externally_indexed(cfg):
        raise ValidationError(
            f"{org}/{ns} {INDEXED_ELSEWHERE}: this deployment runs no ingest pass for it",
            code="INDEXED_ELSEWHERE",
        )
    if await erasing.being_erased(org, ns):
        raise errors.ErasureRunningError(f"{org}/{ns} is being erased; refresh it after that")
    repo = CodeRepo()
    head_before = await repo.get_state(org, ns, "git_head")
    # Durable "CI reached us" breadcrumb. The poller keeps the index fresh
    # on its own, so a hook that never fires is invisible in the watermarks;
    # the dashboard's Health view reads this key to show "last CI refresh".
    await repo.set_state(
        org,
        ns,
        "last_refresh_at",
        datetime.now(UTC).isoformat(timespec="seconds"),
        detail=" ".join(
            f"{k}={v}"
            for k, v in (("agent", input.agent), ("expected_head", input.expected_head[:12]))
            if v
        ),
    )

    lock = _REFRESH_LOCKS.get((org, ns))
    if lock is None:
        lock = asyncio.Lock()
        _REFRESH_LOCKS.put((org, ns), lock)
    already_running = CodeRefreshOutput(
        triggered=False,
        already_running=True,
        head_before=head_before,
    )
    # A fast answer for a pass already running or waiting here, not exclusion: two
    # triggers can both get past it; the lease orders them.
    if lock.locked():
        return already_running
    loop = asyncio.get_running_loop()
    if input.wait:
        # the links are followed in what the pass leaves of the wait, and never fail it
        wait_ends = loop.time() + input.wait_timeout_seconds
        # the wait for a pass that holds the lease counts against the timeout too; a wait
        # the lease store does not answer fails the call (503), so CI sends it again
        one = _one_refresh(org, ns, lock, math.inf)
        if await asyncio.wait_for(one, timeout=input.wait_timeout_seconds):
            await _settle_links(org, ns, wait_ends)
        head_after = await repo.get_state(org, ns, "git_head")
        return CodeRefreshOutput(
            triggered=True,
            already_running=False,
            head_before=head_before,
            head_after=head_after,
        )

    async def _in_background() -> None:
        from server.workers.registry import pass_deadline_seconds

        try:
            # as long as the poller's pass may hold the lease
            ran = await _one_refresh(org, ns, lock, pass_deadline_seconds("code_ingest"))
        except leases.LeaseUnavailable as e:
            logger.warning(
                "code.refresh(%s/%s): the lease store did not answer; no pass ran: %s",
                org,
                ns,
                e.__cause__ or e,
            )
            return
        if ran:
            # for as long as a pass of the link worker may run
            await _settle_links(org, ns, loop.time() + settings.memory_code_links_max_pass_seconds)

    _REFRESH_TASKS.spawn(_in_background(), name="code-refresh")
    return CodeRefreshOutput(
        triggered=True,
        already_running=False,
        head_before=head_before,
    )


class EntryLeaseNotHeld(LoomServerError):
    """The pass that built this upload no longer holds its entry's lease:
    another pass may be indexing the entry, so its batch must not complete."""

    code = "ENTRY_LEASE_NOT_HELD"
    status_code = 409


async def _require_entry_lease(org: str, ns: str, holder: str) -> None:
    from server.code.app.index.entry_lock import entry_lease_name

    name = entry_lease_name(org, ns)
    if not await leases.held_by(name, holder):
        raise EntryLeaseNotHeld(f"{holder} no longer holds {name}; the upload is refused")


def _require_repo_entry(org: str, ns: str) -> None:
    """Where MCP serves the upload ops (`mcp_code_upload_tools`), every MCP caller that
    may write some namespace, a memory namespace of its own included, reaches
    `code.scip_ingest`. An upload is then accepted only for a namespace that has a
    repository entry, the operator's or a self-service one, so no other namespace
    stores upload batches. With the setting off the op takes any namespace its caller
    may write."""
    from server.code.domain.index.repos import repo_for_namespace

    if settings.mcp_code_upload_tools and repo_for_namespace(org, ns) is None:
        raise NotFoundError(
            f"{org}/{ns} is not a repository index: this deployment accepts a compiler-tier "
            "upload only for a repository it indexes (LOOM_MCP_CODE_UPLOAD_TOOLS); "
            "code.repos lists them"
        )


async def handle_code_scip_ingest(input: CodeScipIngestInput) -> CodeScipIngestOutput:
    """Accept one part of a SCIP index upload (compiler-tier symbols and references) for a batch."""
    require_code_intel()
    org, ns = resolve_code_identity(input.org, input.namespace)
    _require_repo_entry(org, ns)

    payload_bytes = len(input.payload.encode("utf-8"))
    if payload_bytes > settings.code_scip_max_part_bytes:
        raise ValidationError(
            f"payload part is {payload_bytes} bytes; max {settings.code_scip_max_part_bytes}"
        )
    if input.total_parts > settings.code_scip_max_parts:
        raise ValidationError(
            f"total_parts {input.total_parts} exceeds max {settings.code_scip_max_parts}"
        )
    if not (0 <= input.seq < input.total_parts):
        raise ValidationError(f"seq {input.seq} outside [0, {input.total_parts})")

    if input.entry_lease_holder:
        await _require_entry_lease(org, ns, input.entry_lease_holder)

    repo = CodeRepo()
    payload_hash = hashlib.sha256(input.payload.encode("utf-8")).hexdigest()
    if pg.enabled():
        return await _ingest_job(repo, org, ns, input, payload_hash, payload_bytes)
    with own_write_reads():  # a record another replica wrote a moment ago counts
        existing = await repo.get_scip_batch(org, ns, input.batch_id)
    created = False
    if existing is None:
        existing = await _reserve_batch(repo, org, ns, input)
        created = existing is None
    held = str(existing.get("producer") or "") if existing else input.producer
    if watermark_key_for(held) != watermark_key_for(input.producer):
        raise _other_tier(input, held)
    copy = await repo.stored_scip_part(org, ns, input.batch_id, input.seq)
    # What the apply read of the batch, or reads now, may not be what the upload sends: the
    # batch is pending again even where it was settled. Any stored copy of other bytes says
    # so, not the newest alone: a part that landed though its insert got no answer is sent
    # again, and the batch may have been settled on the copy before it. A part whose every
    # copy holds its bytes, as a request sent again leaves, or one with no copy, as once the
    # batch's parts expired, leaves a settled batch so: applied again it would take the
    # tier's watermark back to its commit.
    replaces = existing is not None and (
        _sent_as(existing) != (input.commit_sha, input.total_parts)
        or bool(copy.hashes - {payload_hash})
    )
    await repo.insert_scip_part(
        org, ns, input.batch_id, input.seq, input.payload, payload_hash, copy=copy
    )
    if not created:
        # Upsert the batch bookkeeping row (idempotent re-uploads refresh it), read again
        # after the part, as the apply may have settled the batch meanwhile. The record a
        # first upload reserved names this part's fields already.
        with own_write_reads():
            existing = await repo.get_scip_batch(org, ns, input.batch_id)
        if replaces or _is_pending(existing):
            await _record_batch(repo, org, ns, input, existing)
    with own_write_reads():
        received = await repo.scip_parts_received(org, ns, input.batch_id, input.total_parts)
    return CodeScipIngestOutput(
        batch_id=input.batch_id,
        parts_received=received,
        total_parts=input.total_parts,
        complete=received >= input.total_parts,
    )


def _is_pending(batch: ScipBatch | None) -> bool:
    return batch is None or str(batch.get("status")) == "pending"


def _sent_as(batch: ScipBatch) -> tuple[str, int]:
    """The commit and the part count of the upload the batch's record names."""
    return sha_text(batch["commit_sha"]), int(batch["total_parts"])


# not a setting: with `settle_writes` the block ends `rmt_carry.send_bound_s()` before the
# TTL (24.5 s at the defaults, 5.5 s of 30 left for the reads and the insert); much less
# leaves it none, so every first upload of a batch would fail
_RESERVE_TTL_S = 30.0
"""The claim on a new batch's ID: two reads and one insert run under it, and the insert
ends before the claim's TTL or keeps the key until it expires (`settle_writes`), so the
next holder reads the record."""


async def _reserve_batch(
    repo: CodeRepo, org: str, ns: str, input: CodeScipIngestInput
) -> ScipBatch | None:
    """The batch's record as another upload created it, or None where this one did. A batch
    no upload has created yet gets its pending record, naming this upload's producer, before
    its first part lands, under a claim on its ID: of two first uploads of one ID the
    first reserves the batch's tier, and the other reads that record under the claim and
    is refused, as a job's row is created under the Postgres authority
    (`pg_scip_jobs.begin_part`). A batch's parts name no producer: unreserved, the other's
    part could replace the first's under the record the first writes after its part, and
    the apply would read it as the first's tier."""
    name = f"code.scip_batch/{org}/{ns}/{uuid.UUID(input.batch_id)}"
    async with leases.holding(name, ttl_s=_RESERVE_TTL_S, wait_s=5.0, settle_writes=True) as mine:
        if not mine:
            raise OverloadedError(
                "another upload is creating this scip batch; send the part again",
                retry_after_s=1,
            )
        with own_write_reads():
            existing = await repo.get_scip_batch(org, ns, input.batch_id)
        if existing is None:
            await _record_batch(repo, org, ns, input, None)
    return existing


async def _record_batch(
    repo: CodeRepo, org: str, ns: str, input: CodeScipIngestInput, held: ScipBatch | None
) -> None:
    """The batch's pending record with the part's fields, created when the record it replaces,
    `held`, was, or now for None."""
    await repo.upsert_scip_batch(
        org,
        ns,
        input.batch_id,
        commit_sha=input.commit_sha,
        base_sha=input.base_sha,
        total_parts=input.total_parts,
        status="pending",
        producer=input.producer,
        created_at=held.get("created_at") if held else None,
    )


def _other_tier(input: CodeScipIngestInput, held: str) -> ValidationError:
    """A part whose producer names another tier than its batch's, `held`: the batch's parts
    name no producer, so the apply reads them as the tier its record names, and another
    tier's parts under its ID would move that tier's watermark without their files."""
    return ValidationError(
        f"scip batch {input.batch_id} holds an upload of {held or 'the C++ tier'}; a part of"
        f" {input.producer or 'the C++ tier'} takes a batch_id of its own"
    )


def _batch_of(input: CodeScipIngestInput) -> pg_scip_jobs.Batch:
    return pg_scip_jobs.Batch(
        batch_id=input.batch_id,
        commit_sha=input.commit_sha,
        base_sha=input.base_sha,
        total_parts=input.total_parts,
        producer=input.producer,
    )


def _batch_gone(batch_id: str) -> NotFoundError:
    return NotFoundError(
        f"scip batch {batch_id} takes no parts: an erasure has cancelled it, or a job of "
        "another kind holds its id"
    )


def _batch_runs(batch_id: str) -> OverloadedError:
    return OverloadedError(
        f"scip batch {batch_id} is being applied as another commit or part count;"
        " send the part again once it has ended, or the upload under a batch_id of its own",
        retry_after_s=30,
    )


async def _ingest_job(
    repo: CodeRepo, org: str, ns: str, input: CodeScipIngestInput, payload_hash: str, size: int
) -> CodeScipIngestOutput:
    """Under the Postgres authority the batch is a `code_scip` job (`pg_scip_jobs`): the job
    takes the part under an upload lease, the part is stored before that lease ends, and
    the job then records it. A job created while `document_object_store` is `s3` keeps
    its parts under a bucket prefix of its own, drawn here, and any other in ClickHouse.
    An erasure's fence reports the lease, so it waits for a part in flight before it
    purges; one recorded after the fence asked the ledger again under the lease, so no
    part of a namespace being erased lands after its purge. A bucket put that lands past
    the lease's end and the insert bound deletes its object and is refused, as ClickHouse
    refuses a late insert. A refused upload leaves the job as it is: a concurrent upload's
    lease is on its row. The batch's bytes are checked against the cap when the part is
    recorded, under the row lock, where a smaller part count has dropped the parts past
    it."""
    batch = _batch_of(input)
    what = "the batch's parts"
    await erasing.refuse_erased(org, ns, what)
    cap = settings.code_scip_max_batch_bytes
    if size > cap:
        raise _over_cap(cap)  # before the job exists: no batch could take this part
    parts_at = None
    if settings.document_object_store == "s3":  # refused here when its keys would not fit
        parts_at = scip_objects.new_placement(org, ns, settings.code_scip_max_parts)
    started = time.monotonic()
    try:
        job = await pg_scip_jobs.begin_part(org, ns, batch, parts_at=parts_at)
    except pg_scip_jobs.BatchRuns:
        raise _batch_runs(input.batch_id) from None
    if job is None:
        raise _batch_gone(input.batch_id)
    held = str(job.get("producer") or "")
    if watermark_key_for(held) != watermark_key_for(input.producer):
        raise _other_tier(input, held)
    ends_at = pg_lease.lease_deadline(upload_jobs.UPLOAD_LEASE_S, started)
    put_id: uuid.UUID | None = None
    with rmt_carry.under_lease(ends_at):
        await erasing.refuse_erased(org, ns, what)
        if time.monotonic() >= ends_at:
            raise lease_ended()
        if job["parts_in"] == "bucket":
            put_id = await scip_objects.put(
                job["parts_at"], input.seq, input.payload, payload_hash, ends_at=ends_at
            )
            if put_id is None:
                raise lease_ended()
        else:
            await repo.insert_scip_part(
                org, ns, input.batch_id, input.seq, input.payload, payload_hash
            )
    try:
        recorded = await pg_scip_jobs.record_part(
            org, ns, batch, input.seq, payload_hash, size, put_id=put_id, cap=cap
        )
    except pg_scip_jobs.OverCap:
        raise _over_cap(cap) from None
    except pg_scip_jobs.OtherTier as e:
        raise _other_tier(input, e.producer) from None
    except pg_scip_jobs.BatchRuns:  # its run began after the part did
        raise _batch_runs(input.batch_id) from None
    if recorded is None:
        raise _batch_gone(input.batch_id)
    received, total = recorded
    return CodeScipIngestOutput(
        batch_id=input.batch_id,
        parts_received=received,
        total_parts=total,
        complete=received >= total,
    )


def lease_ended() -> OverloadedError:
    """The part was not sent before its upload lease ended, or landed too late after it
    and was deleted again."""
    return OverloadedError(
        "the part was not stored within its upload lease; send it again", retry_after_s=1
    )


def _over_cap(cap: int) -> ValidationError:
    return ValidationError(
        f"the batch's parts would pass {cap} bytes (code_scip_max_batch_bytes); an operator "
        "can raise LOOM_CODE_SCIP_MAX_BATCH_BYTES, with about 20 times it in the apply "
        "worker's memory"
    )


async def handle_code_scip_status(input: CodeScipStatusInput) -> CodeScipStatusOutput:
    """Report the progress of a SCIP upload batch: parts received and apply status."""
    require_code_intel()
    _require_uuid(input.batch_id)
    org, ns = resolve_code_identity(input.org, input.namespace)
    if pg.enabled():
        return await _status_job(org, ns, input.batch_id)
    repo = CodeRepo()
    batch = await repo.get_scip_batch(org, ns, input.batch_id)
    if batch is None:
        raise NotFoundError(f"scip batch not found: {input.batch_id}")
    total = int(batch["total_parts"])
    received = await repo.scip_parts_received(org, ns, input.batch_id, total)
    set_code_span_attributes(route=str(batch["status"]), results=received)
    return CodeScipStatusOutput(
        batch_id=input.batch_id,
        status=str(batch["status"]),
        parts_received=received,
        total_parts=total,
        # A stored error can carry the driver's text (a statement, an address): the kind.
        error=shown_batch_error(str(batch.get("error") or "")),
        commit_sha=sha_text(batch.get("commit_sha")),
        applied_at=str(batch.get("applied_at") or ""),
    )


async def _status_job(org: str, ns: str, batch_id: str) -> CodeScipStatusOutput:
    found = await pg_scip_jobs.status(org, ns, batch_id)
    if found is None:
        raise NotFoundError(f"scip batch not found: {batch_id}")
    status = BATCH_STATUS[found.state]
    received = int(found.payload["received"])
    set_code_span_attributes(route=status, results=received)
    applied_at = ""
    if status == "applied" and found.finished_at is not None:
        applied_at = str(to_naive_utc(found.finished_at).replace(microsecond=0))
    return CodeScipStatusOutput(
        batch_id=batch_id,
        status=status,
        parts_received=received,
        total_parts=int(found.payload["total_parts"]),
        error=shown_batch_error(found.error if status == "failed" else ""),
        commit_sha=sha_text(found.payload.get("commit_sha")),
        applied_at=applied_at,
    )


def shown_batch_error(stored: str) -> str:
    """A failed batch's `error` as `code.scip_status` and `code.paths_status` return it:
    `caller_text`'s shape, or a fixed sentence for text in no such shape."""
    return stored_caller_text(stored) or (
        "the apply failed; the error is in the server log" if stored else ""
    )


def _require_uuid(batch_id: str) -> None:
    """Reject a batch_id that is not a UUID with a 422.

    loom.code_scip_batches keys on a UUID column, so an unparsable id would otherwise reach
    ClickHouse and fail there as a 500 (code 376, CANNOT_PARSE_UUID); it is the caller's error.
    """
    try:
        uuid.UUID(batch_id)
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValidationError(f"batch_id is not a UUID: {batch_id!r}") from exc
