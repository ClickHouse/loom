"""Apply staged SCIP deltas to the compiler-grade tier.

Batches arrive via code.scip_ingest as chunked JSON parts; this loop finds
pending batches whose every part is present, reassembles the delta, applies
it (upsert tier='scip' symbols/edges per touched file, tombstone what the
delta stopped emitting), and marks the batch applied. Re-apply after a
crash is idempotent — apply converges on the same live set.

Under the Postgres authority a batch is a `code_scip` job (`pg_scip_jobs`): a pass
claims the due jobs one at a time, one per namespace at a time (the job's serial key),
each under a lease it renews before every write phase, whose end bounds that phase's
inserts, so an erasure that fences the job waits for its last insert. A run that would
still be writing when the pass's deadline cancels it is handed back instead and taken
first by the next pass, which reads the org from the cursor this pass left. A run that
Postgres or ClickHouse did not answer keeps its job, and with it its namespace's turn,
until a longer lease passes; the last run the cap allows fails the batch with the store's
answer instead. A batch whose runs stopped `_ATTEMPTS` times before they ended is failed.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import posixpath
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import pydantic

from server.code.app.index.entry_lock import (
    EntryLockLost,
    EntryLockUnavailable,
    OrderUnread,
    stored_digest,
)
from server.code.domain.index.blame_range import git_sha, sha_text
from server.code.domain.index.compiler_tiers import (
    CLOCK_MARGIN,
    INDEXED_AT_TIERS,
    applying_key,
    moved_by,
    moved_detail,
    moved_detail_of,
    moved_since_of,
    named_detail,
    named_since,
    watermark_key_for,
)
from server.code.domain.index.scip_jobs import KIND, parts_digest, upload_of
from server.code.domain.index.state import MARKS_PAGE
from server.core import jobs, org_registry, pg, rmt_carry
from server.core.ch import LateSendError, own_write_reads
from server.core.datetimes import naive_utc_now, naive_utc_now_seconds, to_naive_utc
from server.core.errors import BackendUnavailableError, ValidationError, caller_text
from server.core.lease_writes import FenceUnavailableError
from server.core.leases import LeaseUnavailable
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager

    from server.code.app.index.entry_lock import NamedBatch
    from server.code.app.index.scip_delta import ScipApplyStats, ScipDelta
    from server.code.domain.index.state import StateEntry
    from server.code.store.index import CodeRepo, pg_scip_jobs
    from server.code.store.index.scip_staging import PendingScipBatch, ScipPart

logger = logging.getLogger("loom.workers.code_scip_apply")

WORKER = "code_scip_apply"
_LEASE_S = 120.0  # not a setting: what an erasure waits for a run's last insert
# A batch whose runs stopped this often before they ended (a lost lease, a store that did
# not answer, a pass too short for it, a process that stopped) is failed; a run handed back
# mid-pass is not counted.
_ATTEMPTS = 3  # not a setting: a bound on the runs of one upload
# What a store that cannot answer now raises, and on a job's run, a rows lease the lease
# store did not answer for or lost, or a read of the batch's order that failed: the batch
# is not at fault, and the run is counted toward the cap, as one that held for its tier's
# rows or its fence is not (`_apply_held`)
_RUNS_AGAIN = (*pg.STORE_NOT_NOW, EntryLockUnavailable, EntryLockLost, OrderUnread)
# A run hands its job back rather than start a write phase this close to the pass's
# deadline: longer than one phase of `APPLY_ROUND_FILES` files and the hand-back take.
_PASS_END_S = 30.0  # not a setting: a bound on one write phase
# The batches a pass applies at most, as the ClickHouse pick's 3 for each of 50 namespaces.
_PER_PASS = 150  # not a setting: a bound on one pass
_STOPPED = (
    f"the apply stopped {_ATTEMPTS} times before it ended (its lease lost, a store that "
    "did not answer, a whole pass too short for it or its process stopped)"
)
_HANDED_BACK = "handed back at the pass end"
_HELD = "waits for its tier's rows, its fence or the rest of an upload that replaces it"
_clock = time.monotonic  # a seam for the tests


class _PassEnds(BaseException):
    """The pass's deadline is too near for another write phase. A BaseException, as
    `PassStopped` is, so no `except Exception` in the apply carries on past it."""


@dataclass
class CodeScipApplyResult:
    batches_applied: int = 0
    batches_failed: int = 0
    # a batch left pending: a native pass of its tier held its rows, or their lease could
    # not be taken or was lost (`batch_held`), a read of the mirror it needs failed
    # (`OrderUnread`), its record moved on past its parts or a part is no longer stored
    # (`_read_batch`), an upload sent a part while its run held it (`_hold`) or replaced one
    # its apply read (`_apply_held`), it could not take its fence, its work in the fence ran
    # past the fence's deadline, or its move was taken back (`_publish`)
    batches_held: int = 0
    files: int = 0
    symbols_new: int = 0
    edges_new: int = 0
    errors: list[str] = field(default_factory=list)


def watermark_time(indexed_at: int) -> datetime | None:
    """The watermark's time a delta names: its indexed_at (the JVM harness: when the
    fast tier reached the commit the build indexed), not the apply time, so a
    fast-tier file rewritten for a later commit while the build ran reads as stale
    against it (`scip_stale_paths`). Never later than now: a watermark dated ahead
    would read every fast-tier write until then as current. None for a delta without
    one, which only a tier other than the JVM's applies: the time the move's reads hold
    to stands (`_publish`). Read before the apply writes a row."""
    if not indexed_at:
        return None
    return min(datetime.fromtimestamp(indexed_at, tz=UTC).replace(tzinfo=None), naive_utc_now())


def tier_for(producer: str) -> str:
    """The compiler tier an upload's producer applies for: the one whose watermark it
    moves (`watermark_key_for`)."""
    from server.code.domain.index.compiler_tiers import TIERS

    key = watermark_key_for(producer)
    return next(t.producer for t in TIERS if t.watermark_key == key)


async def run_pass() -> CodeScipApplyResult:
    result = CodeScipApplyResult()
    with record_pass("code_scip_apply") as rec:
        await _run(result)
        rec.outcome = {
            "batches_applied": result.batches_applied,
            "batches_failed": result.batches_failed,
            "batches_held": result.batches_held,
            "files": result.files,
            "symbols_new": result.symbols_new,
            "edges_new": result.edges_new,
        }
    return result


async def _run(result: CodeScipApplyResult) -> None:
    from server.code.store.index import CodeRepo

    repo = CodeRepo()
    refused = await org_registry.work_refused()
    if pg.enabled():
        if refused is not None:  # None: a shut cell gate, nothing may be claimed
            await _run_jobs(repo, result, refused)
        return
    # Every namespace with a complete pending batch, not only the registry's:
    # the upload was already gated by a writer token on that namespace, and a
    # namespace indexed by the CLI alone has no other way to receive its
    # compiler tier. One statement for all of them.
    batches = []
    if refused is not None:  # None: a shut cell gate, nothing may be taken
        batches = await repo.pending_scip_batches(per_namespace=3, refused=refused)
    # A watermark whose batch could not publish: the namespace's later batches for it wait
    # behind it, oldest first, or the older batch would move it back past them next pass.
    # They still take the namespace's slots, so another tier's batch past them waits too.
    held: set[tuple[str, str, str]] = set()
    for batch in batches:
        org, ns = str(batch["org"]), str(batch["namespace"])
        producer = str(batch.get("producer") or "")
        watermark = (org, ns, watermark_key_for(producer))
        if not org_registry.takes_work(org, refused) or watermark in held:
            continue  # its org is not active on this cell, or it is behind a held batch
        batch_id = str(batch["batch_id"])
        try:
            read = await _read_batch(repo, batch)
            if read is None:
                held.add(watermark)
                result.batches_held += 1
                continue
            batch, delta, digest = read
            stats = await _apply_held(
                repo,
                batch,
                delta,
                tier=tier_for(producer),
                at=watermark_time(delta.indexed_at),
                digest=digest,
                stored=functools.partial(_digest_now, repo, batch),
            )
            if stats is None:
                held.add(watermark)
                result.batches_held += 1
                continue  # pending: the next pass applies it again
            result.batches_applied += 1
            result.files += stats.files
            result.symbols_new += stats.symbols_new
            result.edges_new += stats.edges_new
        except Exception as e:
            logger.exception("code_scip_apply: batch %s failed", batch_id)
            result.batches_failed += 1
            result.errors.append(f"{batch_id}: {type(e).__name__}: {e}")
            pass_context.note_failure(e, ns)
            if not isinstance(e, ValidationError) and await _named(repo, batch):
                # an attempt began its apply, and its rows stand unmarked: pending, a native
                # pass's claim waits for it, and the tier's later batches wait behind it. Not
                # where no attempt can apply the parts, as those an upload that stopped left
                # of two: recorded failed, the key reads expired, and the tier's next claim or
                # batch marks the rows of the attempt it names (`named_batch`)
                held.add(watermark)
            else:
                await _record_failed(repo, batch, e)


async def _read_batch(
    repo: CodeRepo, batch: PendingScipBatch
) -> tuple[PendingScipBatch, ScipDelta, str] | None:
    """The batch as its record stands after its parts were read (`_as_recorded`), their
    delta and their digest. None, the batch left pending, where an upload sent the parts
    again after the poll or sends them now, one of them is no longer stored, which the
    others can join without (`_decode`), or the store did not answer for the parts or the
    record: a later poll reads the two together."""
    org, ns, batch_id = str(batch["org"]), str(batch["namespace"]), str(batch["batch_id"])
    try:
        with own_write_reads():  # the parts of an upload the poll saw the record of
            parts = await repo.scip_parts(org, ns, batch_id, int(batch["total_parts"]))
    except BackendUnavailableError as e:  # not a timeout: parts too large to read fail
        logger.warning(
            "code_scip_apply: batch %s waits: its parts were not read: %s", batch_id, caller_text(e)
        )
        return None
    if gone := set(range(int(batch["total_parts"]))) - {int(p["seq"]) for p in parts}:
        logger.warning(
            "code_scip_apply: batch %s waits: part %d is no longer stored", batch_id, min(gone)
        )
        return None
    digest = parts_digest(sha_text(p["payload_hash"]) for p in parts)
    current = await _as_recorded(repo, batch, digest)
    if current is None:
        return None
    try:
        producer = str(batch.get("producer") or "")
        return current, _decode(parts, producer, sha_text(batch.get("commit_sha"))), digest
    except PartsAtOdds:
        if not _landing(parts):
            raise
        return None


class PartsAtOdds(ValidationError):
    """A batch whose parts are no delta of the commit its record names (`_decode`): broken,
    or those of two uploads under its ID, one of them still landing (`_landing`)."""


class PartsGone(ValidationError):
    """A batch whose parts `seqs` its job recorded and its store no longer holds."""

    def __init__(self, seqs: Sequence[int]) -> None:
        super().__init__(
            f"part {seqs[0]} of the batch is no longer stored (parts are kept 7 days); "
            "upload the batch again"
        )
        self.seqs = seqs


async def _stored_digest(repo: CodeRepo, batch: PendingScipBatch) -> str:
    """The `parts_digest` of the parts the batch's record declares as they are stored now
    (`stored_digest`)."""
    org, ns, batch_id = str(batch["org"]), str(batch["namespace"]), str(batch["batch_id"])
    return await stored_digest(repo, org, ns, batch_id, int(batch["total_parts"]))


async def _digest_now(repo: CodeRepo, batch: PendingScipBatch) -> str | None:
    """`_stored_digest`, or None where the read fails: the batch then waits with its rows
    written, and a later pass applies it again."""
    try:
        return await _stored_digest(repo, batch)
    except Exception as e:  # noqa: BLE001 — unread, the parts may have been replaced: pending
        logger.warning(
            "code_scip_apply: batch %s waits: its parts were not read again: %s",
            batch["batch_id"],
            caller_text(e),
        )
        return None


# not a setting: past the 60 s the uploader gives a part's request (`scip_to_delta.py`)
_PARTS_LAND_S = 120.0


def _landing(parts: Sequence[ScipPart]) -> bool:
    """Whether an upload stored one of the batch's parts within `_PARTS_LAND_S`, so its
    other parts or its record may follow: parts at odds by then are the uploader's."""
    stored = max((p["stored_at"] for p in parts if "stored_at" in p), default=None)
    return stored is not None and naive_utc_now() - stored < timedelta(seconds=_PARTS_LAND_S)


async def _as_recorded(
    repo: CodeRepo, batch: PendingScipBatch, digest: str
) -> PendingScipBatch | None:
    """The batch with the version of its record, read after its parts, which the end of its
    apply writes its own record past (`upsert_scip_batch`'s `past`). None, the batch left
    as it is for a poll that reads the record and the parts together, when an upload sent
    the batch again since the poll: the parts stored are not those of `digest`, or the
    record names another upload (`upload_of`), which an ingest of the release before takes
    under the ID (the parts name no producer, so the apply would read another tier's as the
    polled one's). None too when either cannot be read, or when the record is settled: a
    replica behind answered the poll, and the batch applied again could take its tier's
    watermark back to its commit."""
    org, ns = str(batch["org"]), str(batch["namespace"])
    try:
        with own_write_reads():
            now = await repo.get_scip_batch(org, ns, str(batch["batch_id"]))
        stored = await _stored_digest(repo, batch)
    except Exception as e:  # noqa: BLE001 — unread, the batch may have moved on: pending
        logger.warning(
            "code_scip_apply: batch %s waits: its record was not read again: %s",
            batch["batch_id"],
            caller_text(e),
        )
        return None
    settled = now is not None and str(now.get("status")) != "pending"
    if stored != digest or settled or (now is not None and upload_of(now) != upload_of(batch)):
        logger.info(
            "code_scip_apply: batch %s waits: %s since the poll",
            batch["batch_id"],
            "it was settled" if settled else "an upload sent it again",
        )
        return None
    if now is None:
        return batch
    return cast("PendingScipBatch", {**batch, "version": now.get("version")})


def _decode(parts: Sequence[ScipPart], producer: str, commit: str) -> ScipDelta:
    """The batch's delta from its parts, in seq order, each checked against its hash, and
    against the tier its producer names and the commit its record names, before the
    apply writes a row (`PartsAtOdds`). Either may spell the commit by a prefix of
    the other: the delta's commit is then the longer, which the watermark moves to and
    whose ancestry decides whether the batch is late. The parts' commit is a commit id by
    the rule the record's is (`git_sha`), or the watermark would hold a value no build
    can take as its base."""
    from server.code.app.index.scip_delta import UPLOAD_DELTA_VERSIONS, ScipDelta

    payload = "".join(str(p["payload"]) for p in parts)
    for p in parts:
        got = hashlib.sha256(str(p["payload"]).encode()).hexdigest()
        want = sha_text(p.get("payload_hash"))
        if want and got != want:
            raise ValidationError(f"part {p['seq']} hash mismatch")
    try:
        delta = ScipDelta.model_validate_json(payload)
    except pydantic.ValidationError as e:
        # The uploader reads `code.scip_status`: the first bad field, not its value.
        where = ".".join(str(x) for x in e.errors()[0]["loc"]) or "the top"
        raise PartsAtOdds(f"the batch is not a SCIP delta (at {where})") from e
    if delta.delta_version not in UPLOAD_DELTA_VERSIONS:
        raise ValidationError(f"unsupported delta_version {delta.delta_version}")
    try:
        named = git_sha(delta.commit)
    except ValueError as e:
        raise ValidationError(
            "the batch's parts name a commit that is not 7..64 hex characters"
        ) from e
    if not commit:  # its move would clear the watermark
        raise ValidationError(
            f"the batch names no commit_sha; its parts are a delta of {named[:12] or 'none'}"
        )
    short, full = sorted((named, commit), key=len)
    if not (short and full.startswith(short)):  # either may be an abbreviated id
        raise PartsAtOdds(
            f"the batch's parts are a delta of {named[:12] or 'none'}, not of the commit its"
            f" record names, {commit[:12]}"
        )
    delta.commit = full  # lower-cased, and whole where either spelling is
    if watermark_key_for(producer) == "scip_commit_jvm" and not delta.indexed_at:
        # Dated at the apply, the JVM watermark would read a file the fast tier
        # rewrote while the build ran as current against the older commit's rows.
        raise ValidationError(
            "a JVM upload without indexed_at (when the fast tier reached its commit)"
        )
    return delta


async def _run_jobs(repo: CodeRepo, result: CodeScipApplyResult, refused: list[str]) -> None:
    """Claim and apply due jobs, one at a time, until none is due, `_PER_PASS` have been
    taken, or half the pass's deadline has gone: a run that starts then has at least the
    other half. A pass that stops with work left says so (`mark_behind`)."""
    from server.workers.registry import pass_deadline_seconds

    deadline = pass_deadline_seconds(WORKER)
    started = _clock()
    pass_ends = started + deadline
    after, resume = _cursor_left()
    for taken in range(_PER_PASS):
        if _clock() >= started + deadline / 2:
            break
        pass_context.check_stop()
        after, job = await _claim(refused, after, resume)
        resume = False
        if job is None:
            return
        pass_context.set_cursor(json.dumps([after, False]))
        if not await _apply_job(repo, job, result, first=taken == 0, pass_ends=pass_ends):
            pass_context.set_cursor(json.dumps([job.org, True]))  # the next pass starts here
            break
    pass_context.mark_behind()


def _cursor_left() -> tuple[str | None, bool]:
    """The org the last pass served last, and whether it handed a run back there, from
    the cursor it left, `[org, handed_back]`; no org for none or one of another shape."""
    try:
        left = json.loads(pass_context.resume_cursor() or "[]")
    except ValueError:
        left = []
    if not (isinstance(left, list) and len(left) == 2 and isinstance(left[0], str)):
        return None, False
    return left[0], left[1] is True


async def _claim(
    refused: list[str], after: str | None, resume: bool
) -> tuple[str | None, jobs.Job | None]:
    """A due job: in the org `after` names when a run was handed back there, else in the
    first org past it holding one. Returns the org served, the next claim's `after`."""
    if resume:
        _, taken = await jobs.claim(
            KIND, limit=1, lease_s=_LEASE_S, refused=refused, org_only=after
        )
        if taken:
            return after, taken[0]
    org, taken = await jobs.claim(KIND, limit=1, lease_s=_LEASE_S, after=after, refused=refused)
    return org or after, (taken[0] if taken else None)


async def _apply_job(
    repo: CodeRepo, job: jobs.Job, result: CodeScipApplyResult, *, first: bool, pass_ends: float
) -> bool:
    """Apply a claimed job's batch and end the job under its token: done, or failed for
    good; False when the run was handed back at the pass's end. A run that loses the job
    (an erasure fenced it, its renewals failed), or that a store did not answer before its
    last allowed run, leaves it to its lease, as does one that failed while its tier's
    `applying_key` still names the batch (`_named`), and one whose batch waits for its
    tier's rows or its fence (`_apply_held`), had a part replaced since the run read it, or
    fails with a part sent since the run's claim keeps it running, its namespace's later
    batches behind it, until a lease passes (`pg_scip_jobs.hold`)."""
    from server.code.store.index import pg_scip_jobs

    batch_id = str(job.payload["batch_id"])
    try:
        if _runs(job) > _ATTEMPTS:
            stopped = ValidationError(_STOPPED)
            if not await pg_scip_jobs.fail(job, caller_text(stopped)):
                return await _hold(job, result)
            result.batches_failed += 1
            result.errors.append(f"{batch_id}: {_STOPPED}")
            pass_context.note_failure(stopped, job.namespace)
            return True
        async with jobs.renewed(job, _LEASE_S) as held:
            read: dict[int, str] = {}
            try:
                stats = await _apply_claimed(repo, held, pass_ends, read)
            except _PassEnds:
                held.stop()
                # The pass's first claim had the whole pass: its run is counted.
                await pg_scip_jobs.hand_back(held.job, _HANDED_BACK, spared=not first)
                return False
            except jobs.JobLost:
                raise
            except Exception as e:
                held.stop()
                text = caller_text(e)
                # one its tier's key still names began its apply, and its rows stand
                # unmarked (`_named`): it runs again, as a store that did not answer does,
                # and as one whose parts are at odds does, which an upload may be replacing
                again = isinstance(e, (*_RUNS_AGAIN, PartsAtOdds))
                again = again or await _named(repo, _batch_of(held.job))
                again = again and _runs(held.job) < _ATTEMPTS
                gone = e.seqs if isinstance(e, PartsGone) else ()
                if not again and not await pg_scip_jobs.fail(
                    held.job, text[:500], read or None, gone=gone
                ):
                    return await _hold(held.job, result)
                result.errors.append(f"{batch_id}: {text}")
                pass_context.note_failure(e, job.namespace)
                if again:
                    logger.warning("code_scip_apply: batch %s runs again later: %s", batch_id, text)
                    await _back_off(held.job)
                    return True
                logger.exception("code_scip_apply: batch %s failed", batch_id)
                result.batches_failed += 1
                return True
            held.stop()
            if stats is None or not await pg_scip_jobs.complete(held.job, read):
                return await _hold(held.job, result)
    except jobs.JobLost:
        logger.info("code_scip_apply: batch %s lost its claim (fenced, or not renewed)", batch_id)
        return True
    result.batches_applied += 1
    result.files += stats.files
    result.symbols_new += stats.symbols_new
    result.edges_new += stats.edges_new
    return True


async def _hold(job: jobs.Job, result: CodeScipApplyResult) -> bool:
    """Keep the job running until a lease passes (`pg_scip_jobs.hold`), its run over: True,
    as `_apply_job` answers."""
    from server.code.store.index import pg_scip_jobs

    await pg_scip_jobs.hold(job, _HELD, _LEASE_S)
    logger.info("code_scip_apply: batch %s %s", job.payload["batch_id"], _HELD)
    result.batches_held += 1
    return True


def _runs(job: jobs.Job) -> int:
    """The job's runs the cap counts: its claims less those handed back mid-pass or held
    for their tier's rows or fence (`pg_scip_jobs.hold`), and those before an upload last
    replaced a part (`pg_scip_jobs.record_part`)."""
    return job.attempts - int(job.payload.get("handed_back") or 0)


async def _back_off(job: jobs.Job) -> None:
    """Keep the job running, its namespace's later batches behind it, under a lease of
    `_LEASE_S` times its runs; when Postgres does not answer, the lease it has stands."""
    with contextlib.suppress(*pg.STORE_NOT_NOW):
        await jobs.renew(job, _LEASE_S * _runs(job))


async def _apply_claimed(
    repo: CodeRepo, held: jobs.Held, pass_ends: float, read: dict[int, str]
) -> ScipApplyStats | None:
    """Read the parts the job recorded, decode them off the event loop, and apply the
    delta and move its watermark as a ClickHouse pick's batch does (`_apply_held`), each
    write phase under a renewed lease (`leased`): what it applied. `read` takes the hash of
    each part, by seq, before one is read. None when the batch waits for its tier's rows or
    its fence, or an upload replaced a part while it applied."""
    from server.code.store.index import pg_scip_jobs

    job = held.job
    batch = job.payload
    producer = str(batch.get("producer") or "")
    recorded = await pg_scip_jobs.recorded_parts(job)
    read.update({seq: part.payload_hash for seq, part in sorted(recorded.items())})
    await _require_under_cap(repo, job, recorded)
    named = await _stored_parts(repo, job, recorded)
    seqs = range(int(batch["total_parts"]))
    if gone := [seq for seq in seqs if seq not in named]:
        raise PartsGone(gone)
    parts = [named[seq] for seq in seqs]
    delta = await asyncio.to_thread(_decode, parts, producer, sha_text(batch.get("commit_sha")))
    del parts, named

    async def stored() -> str:
        now = await pg_scip_jobs.recorded_parts(job)
        return parts_digest(now[seq].payload_hash for seq in sorted(now))

    @contextlib.asynccontextmanager
    async def leased() -> AsyncIterator[None]:
        # A run that would still write when the pass's deadline cancels it stops here;
        # each phase's inserts start by the end of the lease renewed for it.
        if _clock() >= pass_ends - _PASS_END_S:
            raise _PassEnds
        held.job = await jobs.renew(held.job, _LEASE_S)
        with rmt_carry.under_lease(held.job.deadline):
            yield

    at = watermark_time(delta.indexed_at)
    tier = tier_for(producer)
    return await _apply_held(
        repo,
        _batch_of(job),
        delta,
        tier=tier,
        at=at,
        leased=leased,
        digest=parts_digest(read.values()),
        stored=stored,
    )


def _listed_base(delta: ScipDelta, tier: str) -> str:
    """The base a batch's move records (`moved_detail`): its delta's, the base of a build
    that listed every file of its tier its window moved, which a late batch of that base
    reads as its window's build (`scip_delta.later_build_base`). '' for a delta that skipped
    a file, of any tier, whose rows its build vouched for none of, and for a Go batch: the
    producer uploads one per module (`run_go_monorepo_delta.sh`), and a module it could not
    build is in no batch, so a batch's base says nothing of the other modules."""
    return "" if tier == "go" or delta.skipped_files else delta.base


def _batch_of(job: jobs.Job) -> PendingScipBatch:
    """A claimed job's batch as the ClickHouse authority's pick returns one, for the
    apply both authorities share (`_apply_held`): uploaded when its job was created."""
    fields = job.payload
    return cast(
        "PendingScipBatch",
        {
            "org": job.org,
            "namespace": job.namespace,
            "batch_id": str(fields["batch_id"]),
            "commit_sha": str(fields.get("commit_sha") or ""),
            "base_sha": str(fields.get("base_sha") or ""),
            "total_parts": int(fields["total_parts"]),
            "status": "pending",
            "error": "",
            "producer": str(fields.get("producer") or ""),
            "applied_at": None,
            "created_at": to_naive_utc(job.created_at),
            "version": 0,
            "received_parts": int(fields.get("received") or 0),
        },
    )


async def _named(repo: CodeRepo, batch: PendingScipBatch) -> bool:
    """Whether the batch's tier's `applying_key` names it: an attempt of it, this one or
    an earlier one whose move was held, began its apply, and no marks keep its rows stale
    (`_keep_stale` clears the key once they landed). True when the key cannot be read."""
    org, ns = str(batch["org"]), str(batch["namespace"])
    key = applying_key(watermark_key_for(str(batch.get("producer") or "")))
    try:
        with own_write_reads():
            return await repo.get_state(org, ns, key) == str(batch["batch_id"])
    except Exception:  # noqa: BLE001 — unread, it may name the batch: it stays pending
        return True


async def _record_failed(repo: CodeRepo, batch: PendingScipBatch, e: Exception) -> None:
    """Record the batch failed with `e`'s text as `code.scip_status` returns it; a write
    that fails leaves it pending, logged, and the rest of the pass applies."""
    org, ns, batch_id = str(batch["org"]), str(batch["namespace"]), str(batch["batch_id"])
    try:
        await repo.upsert_scip_batch(
            org,
            ns,
            batch_id,
            commit_sha=sha_text(batch.get("commit_sha")),
            base_sha=sha_text(batch.get("base_sha")),
            total_parts=int(batch.get("total_parts") or 0),
            status="failed",
            # `code.scip_status` returns it: the kind, or Loom's words about the
            # uploader's batch (`VALIDATION_FAILED: ...`); `_run` logs the text.
            error=caller_text(e)[:500],
            producer=str(batch.get("producer") or ""),
            created_at=batch.get("created_at"),
            past=batch.get("version"),
        )
    except Exception as mark_err:  # noqa: BLE001 — the batch stays pending; the rest apply
        logger.warning("code_scip_apply: marking %s failed: %s", batch_id, mark_err)


async def _apply_held(
    repo: CodeRepo,
    batch: PendingScipBatch,
    delta: ScipDelta,
    *,
    tier: str,
    at: datetime | None,
    leased: Callable[[], AbstractAsyncContextManager[Any]] = contextlib.nullcontext,
    digest: str,
    stored: Callable[[], Awaitable[str | None]],
) -> ScipApplyStats | None:
    """Apply the batch's delta and move its watermark (`_publish`, no later than `at`) under
    its tier's rows lease (`batch_held`), so no native pass of the tier, of any process,
    writes the entry's compiler rows between the two. None, the batch left pending, when a
    pass holds the rows, the lease store does not answer, the lease is lost before the batch
    is recorded applied, a read of the mirror it needs fails (`OrderUnread`), the parts
    `stored` by then, or once the watermark moved (`_publish`), are not those of `digest`,
    as an upload replaced them, or were not read (None), or the move is held. A batch whose
    base is not the commit its tier's watermark holds marks the files of the window between
    that it does not list stale (`window_unbuilt`). A batch of a commit its tier's watermark
    follows, or the later commit a late batch's move kept in it, by the entry's mirror
    (`watermark_past`), is late: its apply leaves the files a later build wrote, marked
    stale, and marks those it writes that the window from its commit to the later one can
    move, but where the later commit's build ran from its commit (`later_build_base`,
    `apply_delta`'s `late`). It marks the window before its base only where that base
    follows its commit, as after a push back (`window_unbuilt`). Its move takes the
    watermark back to its commit, from which the tier's next build applies them again,
    keeping that later commit and the base its build ran from (`moved_detail`), so another
    batch of its commit, or a run of this one whose move landed, is late too. A move records
    the batch's own base there where its build listed every file its window moved
    (`_listed_base`), which a late batch past it reads.
    Before its first row the batch names itself under `applying_key`: a native pass that
    claims the rows while it is still pending, its apply cut or its move held, builds
    nothing past its rows (`entry_lock.BatchPending`); the key holds its commit and its
    upload's time beside its ID, which, with the key row's version that a later attempt of
    the batch keeps, dates its rows, all outliving its parts and its record
    (`entry_lock.named_batch`, `named_detail`). Before it replaces another batch's key whose
    move is owed, it marks that batch's files stale (`_named_before`), and it gives its own
    up once it is recorded applied (`_give_key_up`), or under the Postgres authority once
    its watermark moved, before its job ends (`_apply_job`). One whose apply or move fails
    marks its files stale and gives the key up before it is recorded failed (`_keep_stale`),
    as no claim waits for a failed batch, unless the move of its parts (`digest`) landed
    (`_moved`); a batch the key still names when it fails stays pending (`_named`), but for
    one whose parts no attempt can apply, which fails (`_run`). Each
    write phase runs in `leased()`, as `apply_delta`'s do: a run that holds a job renews it
    there, and one that lost it writes nothing more (`jobs.JobLost`)."""
    from server.code.app.index.entry_lock import EntryLockHeld, batch_held
    from server.code.app.index.scip_delta import (
        apply_delta,
        later_build_base,
        mark_window_unbuilt,
        spell_out,
        watermark_past,
        watermark_stamp,
        window_unbuilt,
    )

    org, ns = str(batch["org"]), str(batch["namespace"])
    try:
        async with batch_held(tier, org, ns):
            # the record may name the commit by a prefix the delta spells out (`_decode`),
            # and both by one the entry's mirror does
            await spell_out(org, ns, delta)
            commit = delta.commit
            later = await watermark_past(repo, org, ns, tier, commit)
            # the base the later commit's build ran from, which a late move keeps beside it
            later_base = await later_build_base(repo, org, ns, tier, later) if later else ""
            # a late batch's apply marks the window past its commit (`apply_delta`'s `late`)
            unbuilt = await window_unbuilt(repo, org, ns, tier, delta, late=bool(later))
            if later:
                logger.info(
                    "code_scip_apply: batch %s of %s is late: the %s build of %s follows it;"
                    " it leaves the files a later build wrote",
                    batch["batch_id"],
                    commit[:12],
                    tier,
                    later[:12],
                )
            async with leased():
                if (named := await _named_before(repo, batch, tier, digest)) is None:
                    return None
                if (named.batch_id, named.digest) != (str(batch["batch_id"]), digest):
                    key = applying_key(watermark_key_for(tier))
                    detail = named_detail(commit, batch.get("created_at"), digest)
                    await repo.set_state(org, ns, key, str(batch["batch_id"]), detail=detail)
            # the move reads the rows from this stamp, though a pass moves it before the
            # move (`watermark_stamp`); a tier dated by indexed_at reads none
            held_to = (
                None if tier in INDEXED_AT_TIERS else await watermark_stamp(repo, org, ns, tier)
            )
            try:
                stats = await apply_delta(
                    repo,
                    org,
                    ns,
                    delta,
                    tier=tier,
                    leased=leased,
                    late=later,
                    late_base=later_base,
                )
                agreed = functools.partial(_stored_as_read, batch, digest, stored)
                if not await agreed():
                    return None
                async with leased():
                    await mark_window_unbuilt(repo, org, ns, tier, unbuilt)
                    attempt = moved_detail(
                        str(batch["batch_id"]),
                        digest,
                        later,
                        base=_listed_base(delta, tier),
                        past_base=later_base,
                        since=await _rows_since(
                            repo, org, ns, tier, str(batch["batch_id"]), digest
                        ),
                    )
                    published = await _publish(
                        repo,
                        batch,
                        delta,
                        tier=tier,
                        held_to=held_to,
                        at=at,
                        attempt=attempt,
                        agreed=agreed,
                    )
            except (EntryLockLost, jobs.JobLost):
                raise  # pending: a claim waits for it
            except Exception as e:
                if not await _moved(repo, batch, commit, tier, digest):
                    async with leased():
                        await _keep_stale(repo, org, ns, delta, tier, after=e)
                raise
            if published:
                # moved: a pass's end that comes first leaves the key naming the job, which
                # the next claim gives up once the job is done (`entry_lock.named_batch`)
                with contextlib.suppress(_PassEnds):
                    async with leased():
                        await _give_key_up(repo, batch, tier)
                return stats
    except EntryLockHeld as e:
        logger.info("code_scip_apply: batch %s waits for its tier: %s", batch["batch_id"], e)
    except (EntryLockUnavailable, EntryLockLost, OrderUnread) as e:
        if pg.enabled():
            raise  # a job's run counts it toward the cap (`_apply_job`)
        logger.warning("code_scip_apply: batch %s waits for its tier: %s", batch["batch_id"], e)
    return None


async def _rows_since(
    repo: CodeRepo, org: str, ns: str, tier: str, batch_id: str, digest: str
) -> int:
    """The version the rows of the attempt that names itself under the tier's
    `applying_key` are read from, which its move keeps once the key is given up
    (`moved_detail`): the key row's (`named_since`), which an attempt that runs again with
    the same parts keeps, or, where the watermark records the move of those parts already,
    the one it holds, as an apply of them again writes no row of a file that holds its
    commit's. An apply of them again once another batch moved the watermark finds no record
    of the first. 0 with no key."""
    watermark = watermark_key_for(tier)
    with own_write_reads():
        moved = (await repo.get_state_entry(org, ns, watermark) or {}).get("detail")
        if moved_detail_of(moved)[:2] == (batch_id, digest) and (since := moved_since_of(moved)):
            return since
        named = await repo.get_state_entry(org, ns, applying_key(watermark))
    version = int((named or {}).get("version") or 0)
    return named_since(version) if version else 0


async def _stored_as_read(
    batch: PendingScipBatch, digest: str, stored: Callable[[], Awaitable[str | None]]
) -> bool:
    """Whether the batch's parts stored now (`stored`) are those of `digest`, the ones its
    apply read: False where an upload replaced one, and where they were not read (None)."""
    now = await stored()
    if now is not None and now != digest:
        logger.info(
            "code_scip_apply: batch %s waits: an upload replaced its parts while they applied",
            batch["batch_id"],
        )
    return now == digest


async def _named_before(
    repo: CodeRepo, batch: PendingScipBatch, tier: str, digest: str
) -> NamedBatch | None:
    """The batch its tier's `applying_key` names, read under the rows lease, once this one
    can name itself there: the key names this one, as an earlier attempt of it with the same
    parts (`digest`, `parts_digest`) left it, or none, or a batch whose move is not owed
    (`named_batch`). Before it replaces one whose move is owed, an attempt of other parts
    under this ID included, it marks the files that batch may have written stale
    (`mark_unmoved_rows`), as a native pass's claim marks an expired one: its own move would
    read their rows current, and a delta of other parts may not list them. One whose parts
    or record expired is applied by no pass again; one pending with every part in, its move
    held, applies again and its delta ends the marks of the files it lists, so this one
    waits behind no batch, whose place in the poll may be past it. So it marks the files of
    the attempt the watermark records, where an upload replaced its parts once it moved
    (`mark_reopened_rows`): this one's move takes the record of it. None, the batch left
    pending, when the key or the marks cannot be read or written."""
    from server.code.app.index.entry_lock import (
        mark_reopened_rows,
        mark_unmoved_rows,
        named_batch,
    )

    org, ns, batch_id = str(batch["org"]), str(batch["namespace"]), str(batch["batch_id"])
    watermark = watermark_key_for(tier)
    try:
        named = await named_batch(repo, org, ns, watermark)
        known = [(batch_id, digest)]
        if named.batch_id and named.owed and (named.batch_id, named.digest) not in known:
            await mark_unmoved_rows(repo, org, ns, watermark, named)
            known.append((named.batch_id, named.digest))
        await mark_reopened_rows(repo, org, ns, watermark, but=known)
    except Exception as e:  # unread or unmarked, the rows could read current
        if pg.enabled():
            raise  # a job's run counts it toward the cap (`_apply_job`)
        logger.warning("code_scip_apply: batch %s waits for its tier's key: %s", batch_id, e)
        return None
    return named


async def _give_key_up(repo: CodeRepo, batch: PendingScipBatch, tier: str) -> None:
    """Empty the tier's `applying_key` once the batch is recorded applied, under its rows
    lease: an ID the key holds is then a batch whose move is owed, and one whose record is
    gone, as every record is 30 days on, reads expired (`named_batch`). Under the Postgres
    authority it is emptied once the watermark moved, before the job ends, while the
    job's lease bounds the write: a run stopped between the two applies the batch again,
    late where it was late, as its move kept the later commit (`watermark_past`), and its
    move marks the rows a pass wrote since that its commit lacks.
    A write that fails is logged, and the key keeps the ID, which the tier's next batch
    replaces."""
    org, ns = str(batch["org"]), str(batch["namespace"])
    try:
        await repo.set_state(org, ns, applying_key(watermark_key_for(tier)), "")
    except Exception as e:  # noqa: BLE001 — the batch is applied either way
        logger.warning("code_scip_apply: batch %s keeps its tier's key: %s", batch["batch_id"], e)


class BatchUnmarked(RuntimeError):
    """A batch whose apply began failed, and the marks that keep its files stale did not
    land (`_keep_stale`): the tier's `applying_key` still names it, so it stays pending, a
    native pass's claim waits for it, and the next pass applies it again (`_named`)."""


async def _moved(
    repo: CodeRepo, batch: PendingScipBatch, commit: str, tier: str, digest: str
) -> bool:
    """Whether the move of the batch's attempt that read the parts of `digest` landed: its
    tier's watermark holds its `commit` and names it and those parts (`moved_detail`), as
    other parts sent under its ID do not. False when the watermark cannot be read, so its
    files are marked."""
    org, ns = str(batch["org"]), str(batch["namespace"])
    try:
        with own_write_reads():
            entry = await repo.get_state_entry(org, ns, watermark_key_for(tier))
    except Exception:  # noqa: BLE001 — unread, the move counts as not landed
        return False
    return moved_by(entry, commit, str(batch["batch_id"]), digest)


async def _keep_stale(
    repo: CodeRepo, org: str, ns: str, delta: ScipDelta, tier: str, *, after: Exception
) -> None:
    """Before a batch whose apply began is recorded failed for `after`, mark stale at its
    commit each file of its tier its delta names (`owns_path`), `MARKS_PAGE` at a time: its
    apply may have written their rows, which no watermark's move vouched for, and no claim
    waits for a failed batch (`entry_lock.BatchPending`). An apply that failed before its
    first row marks them too. A later delta of the tier that applies or deletes a file ends
    its mark. Once they landed the tier's `applying_key` is given up, so the batch is
    recorded failed (`_named`). `BatchUnmarked` when a mark write fails."""
    from server.code.domain.index.compiler_tiers import owns_path
    from server.code.domain.index.state import SCIP_STALE_PREFIX

    prefix = f"{SCIP_STALE_PREFIX}{tier}:"
    named = {f.path for f in delta.files} | set(delta.deleted_files)
    paths = sorted(p for p in named if owns_path(tier, p))  # another tier's are not its
    try:
        for start in range(0, len(paths), MARKS_PAGE):
            page = paths[start : start + MARKS_PAGE]
            await repo.set_states(org, ns, {prefix + p: delta.commit for p in page})
    except Exception as e:
        raise BatchUnmarked(
            f"{type(after).__name__} after its apply began, and the stale marks of its files"
            f" did not land: {caller_text(e)}"
        ) from e
    await repo.set_state(org, ns, applying_key(watermark_key_for(tier)), "")


class _Move:
    """A batch's move of its tier's `watermark`, written by `to`. It stands once `stands` is
    set (`_publish`)."""

    def __init__(self, repo: CodeRepo, org: str, ns: str, watermark: str) -> None:
        self._repo, self._org, self._ns, self._watermark = repo, org, ns, watermark
        self._before: StateEntry | None = None
        self._begun = self.stands = False

    async def to(self, commit: str, attempt: str, holds_to: datetime) -> None:
        """Write the watermark's row at `commit`, its detail `attempt`, holding to
        `holds_to`, and keep the one it replaces."""
        with own_write_reads():
            self._before = await self._repo.get_state_entry(self._org, self._ns, self._watermark)
        self._begun = True  # from here its write may land, whatever it answers
        await self._repo.set_state(
            self._org, self._ns, self._watermark, commit, detail=attempt, updated_at=holds_to
        )

    @contextlib.asynccontextmanager
    async def taken_back_unless_it_stands(self) -> AsyncIterator[None]:
        """Run the block, then put the watermark's row back where the block wrote it and the
        move does not stand, an error the block raised included, but for a cancelled run,
        which writes nothing more."""
        try:
            yield
        except Exception:
            await self._take_back()
            raise
        await self._take_back()

    async def _take_back(self) -> None:
        """Put the row back as it was before the move, or unset for none. Only the watermark
        of the batch's tier is written, under its rows lease, and past the move's row, so a
        native pass that read either builds nothing from it (`entry_lock.BuildSuperseded`)."""
        if self.stands or not self._begun:
            return
        put = functools.partial(self._repo.set_state, self._org, self._ns, self._watermark)
        if (row := self._before) is None:
            await put("")
        else:
            await put(row["value"], detail=row["detail"], updated_at=row["updated_at"])


async def _publish(
    repo: CodeRepo,
    batch: PendingScipBatch,
    delta: ScipDelta,
    *,
    tier: str,
    held_to: datetime | None,
    at: datetime | None,
    attempt: str,
    agreed: Callable[[], Awaitable[bool]],
) -> bool:
    """Move the batch's producer's watermark, its detail `attempt` (`moved_detail`), and
    record the batch applied, under the ClickHouse authority (a job's end records it under
    Postgres's). The batch first takes and releases its namespace's file-rows fence
    (`file_rows_fence`), after which every file row insert admitted before it has landed or
    can no longer land, and a row the fast tier inserts after it is stamped after it
    (`insert_rows`). Before it moves, the files whose fast-tier row the move reads as
    current and that hold bytes the batch's commit lacks are marked (`mark_uncovered`), and
    it is stamped `CLOCK_MARGIN` before the second it took the fence in, or at `at`, the
    delta's indexed_at (`watermark_time`), when that is earlier. A tier dated by indexed_at
    (`INDEXED_AT_TIERS`) marks none and takes no fence, as its move reads no row: its stamp
    alone reads a row the fast tier wrote for a later commit as stale. A Go batch marks
    those files and the ones it does not hold (`_mark_unlisted`); then, inside the fence
    again, it marks both of the rows stamped since it first took the fence, which the first
    read may not have seen, and stamps the watermark `CLOCK_MARGIN` before the second it
    took the fence in again. A native pass that read the watermark before the batch moved
    it, to build or to restamp it, writes one version past what it read (`read_watermark`,
    `restamp_current`), and the move, through `set_state` with no `past`, lands one past the
    key's next version, so at least two past that row: the batch's move stands. Its reads
    take the rows from `held_to`, the stamp the batch read before its apply, when a restamp
    moved the stamp past it since (`mark_uncovered`).
    The move stands only where the parts stored once it landed are the ones applied
    (`agreed`): an upload may replace one after the apply last read them, and the watermark
    would then vouch for rows of parts no longer stored, and for files only the new ones
    list. Otherwise its row is put back as it was (`_Move`), past the fence, whose
    deadline may have cut the read: where the parts differ, or anything but a cancelled run
    ends the phase before they were read the same. The tier's `applying_key` still names
    the attempt, so the files it wrote read stale, and the next pass marks them. A part that
    replaces one after that read makes the applied batch pending again, and the tier's next
    batch or native pass marks the files this attempt wrote as it starts to apply
    (`mark_reopened_rows`), as it does where the run was cut, or the row could not be put
    back. One that replaces a part while that next one applies marks nothing: its move takes
    the record.
    False, the batch left pending, when it cannot take the fence, when its work in the fence
    runs past the fence's deadline, before or after the watermark moved, or when its move
    was taken back: each pass applies the parts stored then until one records them
    applied."""
    from server.code.app.index.scip_delta import end_tied_marks, mark_uncovered
    from server.code.store.index.base import file_rows_fence

    org, ns, batch_id = str(batch["org"]), str(batch["namespace"]), str(batch["batch_id"])
    commit, producer = delta.commit, str(batch.get("producer") or "")
    move = _Move(repo, org, ns, watermark_key_for(producer))
    try:
        # left in turn: the fence given up, then a move that does not stand taken back
        async with move.taken_back_unless_it_stands(), contextlib.AsyncExitStack() as stack:
            try:
                async with (
                    contextlib.nullcontext()
                    if tier in INDEXED_AT_TIERS
                    else file_rows_fence([(org, ns)])
                ):
                    settled = naive_utc_now_seconds() - CLOCK_MARGIN
                if tier == "go":
                    await end_tied_marks(repo, org, ns, tier)
                    await _mark_unlisted(repo, org, ns, delta, held_to=held_to)
                    await stack.enter_async_context(file_rows_fence([(org, ns)]))
            except (FenceUnavailableError, LeaseUnavailable) as e:
                logger.warning("code_scip_apply: batch %s waits for its fence: %s", batch_id, e)
                return False
            holds_to = naive_utc_now_seconds() - CLOCK_MARGIN if tier == "go" else settled
            holds_to = min(holds_to, at or holds_to)
            if tier == "go":
                # a file row the first read missed was inserted after the fence was first
                # released, and so stamped at `settled` or later
                await _mark_unlisted(repo, org, ns, delta, since=settled, held_to=held_to)
            elif tier not in INDEXED_AT_TIERS:
                await mark_uncovered(repo, org, ns, tier, commit, until=holds_to, held_to=held_to)
            # Each producer moves its own tier's watermark: a shared key would let one
            # tier's batch at an older commit move another's back. It moves first, so a
            # batch that reads applied has moved it.
            await move.to(commit, attempt, holds_to)
            move.stands = await agreed()
            if move.stands and not pg.enabled():  # a job's end records it (`_apply_job`)
                await repo.upsert_scip_batch(
                    org,
                    ns,
                    batch_id,
                    commit_sha=sha_text(batch.get("commit_sha")),  # as the upload spelled it
                    base_sha=sha_text(batch.get("base_sha")),
                    total_parts=int(batch.get("total_parts") or 0),
                    status="applied",
                    producer=producer,
                    applied_at=naive_utc_now(),
                    created_at=batch.get("created_at"),
                    past=batch.get("version"),
                )
    except BackendUnavailableError as e:
        # the fence's deadline, or a write in it that started past its send deadline
        if e.extra.get("operation") != "leased_write" and not isinstance(e, LateSendError):
            raise
        if pg.enabled():
            raise  # a job's run counts it toward the cap, as its lease ends the phase too
        # the fence cut its work, most likely the `FINAL` read of the files to mark
        logger.warning("code_scip_apply: batch %s ran past its fence's deadline: %s", batch_id, e)
        return False
    return move.stands


async def _mark_unlisted(
    repo: CodeRepo,
    org: str,
    ns: str,
    delta: ScipDelta,
    *,
    since: datetime | None = None,
    held_to: datetime | None,
) -> None:
    """The Go producer uploads a batch per module it builds (`run_go_monorepo_delta.sh`),
    so the watermark a batch moves vouches only for the files it lists. Before it moves,
    mark stale, at the batch's commit, each Go file with compiler rows that reads stale by
    age (`paths_written_after`; with `since`, of the rows written at or after it) and that
    the batch does not list, or lists while its row holds bytes the batch's commit lacks,
    or while no mirror here can tie the row to that commit (`uncovered_of`, as
    `mark_uncovered` reads them): a file of a module the producer could not build, or of
    one whose batch has not applied yet, or one the fast tier wrote from a later commit
    before this batch applied. A delta that applies the file ends the mark, and a mark in
    force stands. The reads see what the batches before this one wrote, or they would mark
    the files those applied. A file an earlier batch applied that the fast tier wrote
    again since is marked too, as is each file the batch does not list of a module whose
    `go.mod` or `go.sum` changed, or in the directory of a `go.work` or `go.work.sum` that
    did or below it, or of any `go.work` where any `go.mod` or `go.sum` changed, whose
    last build read another one of those files than its commit holds
    (`_mark_unbuilt_modules`). A file
    whose module the branch removed while its bytes stayed is not in the read: the producer
    deletes each Go file no module holds in a batch of its own, before its modules'
    batches. With `held_to`, the stamp the batch read before its apply, the rows are read
    from the earlier of it and the watermark's stamp (`mark_uncovered`). The paths are read
    `MARKS_PAGE` at a time."""
    from server.code.app.index.scip_delta import uncovered_of
    from server.code.domain.index.state import REVISION_MARK, SCIP_STALE_PREFIX

    held = {f.path for f in delta.files}
    listed = held | {*delta.deleted_files, *delta.skipped_files}
    after = ""
    while True:
        with own_write_reads():
            page = await repo.paths_written_after(
                org,
                ns,
                watermark_key_for("go"),
                "go",
                limit=MARKS_PAGE,
                after=after,
                since=since,
                held_to=held_to,
            )
            uncovered = await uncovered_of(
                repo, org, ns, delta.commit, [p for p in page if p in held]
            )
            asked = [p for p in page if p not in listed or p in uncovered]
            to_mark = await repo.scip_rowed_paths(org, ns, asked)
            if to_mark:
                to_mark -= await repo.scip_stale_marks(org, ns, "go", paths=sorted(to_mark))
        if to_mark:
            marks = {
                f"{SCIP_STALE_PREFIX}go:{p}": (REVISION_MARK if p in uncovered else "")
                + delta.commit
                for p in sorted(to_mark)
            }
            await repo.set_states(org, ns, marks)
        if len(page) < MARKS_PAGE:
            break
        after = page[-1]
    await _mark_unbuilt_modules(repo, org, ns, delta, listed, since=since, held_to=held_to)


_GO_MANIFESTS = ("go.mod", "go.work")
"""The files of a Go build that choose the versions of its dependencies, of a module and
of a workspace, which the fast tier indexes (`lang_detect`), and whose rows' age a batch
reads (`module_files_written_after`); it keeps no row of a `go.sum` or `go.work.sum`,
whose changes only the read of the window finds (`_mark_unbuilt_modules`)."""


async def _mark_unbuilt_modules(
    repo: CodeRepo,
    org: str,
    ns: str,
    delta: ScipDelta,
    listed: set[str],
    *,
    since: datetime | None,
    held_to: datetime | None,
) -> None:
    """Mark stale, at the batch's commit, each Go file with compiler rows that the batch
    does not list (`listed`), of a module whose `go.mod` or `go.sum` changed, or in the
    directory of a `go.work` or `go.work.sum` that did or below it, or in a workspace, the
    directory of a `go.work` of the batch's commit or below it, where any `go.mod` or
    `go.sum` changed, as a `go.work` can use a module outside its directory (`_reaching`):
    the change can move a callee every file of the module resolves in a dependency, their
    bytes kept, and this batch, another module's, did not build them, as with a module the
    producer could not build. The changed manifests are those the fast tier wrote again past
    the watermark's stamp (`module_files_written_after`), read as `_mark_unlisted` reads its
    rows, and, in the first of its two calls, those of the window from the watermark's
    commit to the batch's, by the entry's mirror (`window_files_named`), their checksum
    files included, of which the fast tier keeps no row, as the native pass and the harness
    rebuild a module for them too (`scip_go_delta._module_file_changed`), and each of those
    files of the batch's commit that is a link where the window changed the file it leads
    to, which no diff of its own path shows (`go_links_changed`): a row the fast tier
    wrote before the previous move is older than the stamp. Where the deployment mirrors
    the entry but no mirror here holds both commits, as one a fetch behind the upload, or
    one that lost the watermark's after the branch was rewritten, the window is unknown,
    and each Go file with compiler rows the batch does not list is marked, its layout
    unread: the producer's batches of the other modules of the commit apply theirs and end
    those marks, and a module none of them builds (one `MODULES` leaves out, or one that
    fails to build) keeps its marks until a delta applies its files, as no later batch
    reads that window again. Only where no entry mirrors the namespace does a change both
    reads miss stay unmarked: one whose row is older than the previous move's stamp, and a
    deleted manifest, as the rows' age reads live rows only. A file's module is the nearest
    `go.mod` above it (`_reaching`): a nested module whose own `go.mod` stayed is not
    marked, nor is a file below a changed `go.work` of a module above it, but where the
    read of the module layout stopped at its cap (`go_named_dirs`), nor is a file whose
    last build read each changed manifest that reaches it as the batch's commit holds it,
    as another module's batch of that commit does (`_built_at`), a link read through to the
    file it leads to. Where that read stopped at its cap, a changed `go.mod` or `go.sum` in a
    directory between a file and the nearest module the read holds marks the file too, as
    a module the read left out can be there. A mark in force stands, but
    a `REVISION_MARK`, which a later move ends once the file's row ties to its commit
    (`end_tied_marks`), takes the mark at the batch's commit. The module layout is the tree
    of the batch's commit where a mirror here holds it, a module or workspace the fast
    tier's scope leaves out included, else, for an entry the deployment configures, none
    known, or the fast tier's live files for a namespace only uploads feed (`go_named_dirs`).
    The `go.work` files are read only where a `go.mod` or `go.sum` changed, and one past
    their read's cap is taken at the root. Each file costs its depth, in a thread. The
    marks are written `MARKS_PAGE` at a time."""
    from server.code.app.index.scip_delta import (
        go_links_changed,
        go_named_dirs,
        window_files_named,
    )
    from server.code.domain.index.compiler_tiers import owns_path
    from server.code.domain.index.state import REVISION_MARK, SCIP_STALE_PREFIX
    from server.code.workers.scip_go_delta import _MODULE_FILES, _WORKSPACE_FILES
    from server.core.ch_params import chunks

    changed: list[str] = []
    while True:
        with own_write_reads():
            page = await repo.module_files_written_after(
                org,
                ns,
                watermark_key_for("go"),
                _GO_MANIFESTS,
                limit=MARKS_PAGE,
                after=changed[-1] if changed else "",
                since=since,
                held_to=held_to,
            )
        changed += page
        if len(page) < MARKS_PAGE:
            break
    window: list[str] | None = []
    if since is None:  # the window is the same for the call in the fence
        with own_write_reads():
            entry = await repo.get_state_entry(org, ns, watermark_key_for("go")) or {}
        held = sha_text(entry.get("value"))
        names = (*_MODULE_FILES, *_WORKSPACE_FILES)
        window = await window_files_named(org, ns, held, delta.commit, names)
        if window is not None and held and held != delta.commit:
            links = await go_links_changed(org, ns, held, delta.commit)
            window += sorted(links - set(window))
    if window is not None and not (changed or window):
        return
    rowed = await repo.live_scip_rowed_paths(org, ns)
    if window is None:  # unknown: any manifest may have changed, so every file is unverified
        asked = sorted(p for p in rowed - listed if owns_path("go", p))
    else:
        every = [*changed, *window]
        named = [p.rpartition("/") for p in every]
        modules, cut = await go_named_dirs(repo, org, ns, "go.mod", delta.commit)
        modules |= {d for d, _, name in named if name == "go.mod"}
        workspaces: set[str] = set()
        if any(name in _MODULE_FILES for _, _, name in named):
            found, works_cut = await go_named_dirs(repo, org, ns, "go.work", delta.commit)
            workspaces = {""} if works_cut else found
        # a file's directories, not the manifests times the files, off the loop
        reach = await asyncio.to_thread(
            _reaching, rowed - listed, every, modules, workspaces=workspaces, cut=cut
        )
        built = await _built_at(repo, org, ns, delta.commit, reach, changed)
        asked = sorted(set(reach) - built)
    prefix = f"{SCIP_STALE_PREFIX}go:"
    for start in range(0, len(asked), MARKS_PAGE):
        keys = [prefix + p for p in asked[start : start + MARKS_PAGE]]
        standing: dict[str, str] = {}
        with own_write_reads():
            for part in chunks(keys):
                standing |= await repo.get_states(org, ns, part)
        marks = {
            k: delta.commit
            for k in keys
            if not standing.get(k) or standing[k].startswith(REVISION_MARK)
        }
        if marks:
            await repo.set_states(org, ns, marks)


def _reached_by(
    paths: Iterable[str],
    manifests: Iterable[str],
    modules: set[str],
    *,
    workspaces: Collection[str] = (),
    cut: bool = False,
) -> set[str]:
    """The Go files among `paths` that a change of one of `manifests` reaches
    (`_reaching`); pure."""
    return set(_reaching(paths, manifests, modules, workspaces=workspaces, cut=cut))


def _reaching(
    paths: Iterable[str],
    manifests: Iterable[str],
    modules: set[str],
    *,
    workspaces: Collection[str] = (),
    cut: bool = False,
) -> dict[str, tuple[frozenset[str], ...]]:
    """Each Go file among `paths` that a change of one of `manifests` reaches, with those
    that reach it, in sets that share no name, by its module, the nearest of `modules`
    (every `go.mod` directory, '' for the root) above the file (`scip_go_delta._nearest`):
    the module's own `go.mod` or `go.sum`; a `go.work` or `go.work.sum` in the module's
    directory or above it, as the go
    command reads the first `go.work` it finds from a module's directory up; and, below a
    workspace, one of `workspaces` (the directories of the namespace's `go.work` files) or
    of a changed `go.work`, any `go.mod` or `go.sum`, as the go command runs MVS over the
    requirements of every module the `go.work` uses and applies their `replace` directives
    workspace-wide, and a `go.work` can use a module outside its directory (`use ../b`),
    which no `go.work` read here tells from one it does not use. Where `cut`, the read of
    `modules` stopped at its cap (`go_named_dirs`), and for a file no module holds, which
    module holds a file is not known, and the file's own directories stand for its module's;
    where `cut`, a `go.mod` or `go.sum` in each of them up to the nearest of `modules`
    reaches it too, as a module the read left out can hold it, and a change of its `go.sum`
    alone adds no directory to `modules`, as one of its `go.mod` does (`_mark_unbuilt_modules`).
    A file costs its depth, whatever the number of manifests, and the files of a module
    share the sets of those that reach them. Below a workspace the changed module files
    are one set every module shares, their own among them, kept apart from the set of the
    changed workspace files above each module, which the modules whose workspace files are
    the same share too: a dependency bump of 2,048 modules below a root `go.work` holds one
    set of 2,048, not one per module, and so does one that also changes a `go.work` beside
    each `go.mod`, beside 2,048 sets of one. A caller with a namespace's files calls it in
    a thread; pure."""
    from server.code.domain.index.compiler_tiers import owns_path
    from server.code.workers.scip_go_delta import (
        _MODULE_FILES,
        _WORKSPACE_FILES,
        _dirs_up,
        _nearest,
    )

    changed = set(manifests)
    named = [p.rpartition("/") for p in changed]
    works = {*workspaces, *(d for d, _, name in named if name == "go.work")}
    used = frozenset(p for p in changed if p.rpartition("/")[2] in _MODULE_FILES)
    out: dict[str, tuple[frozenset[str], ...]] = {}
    # (module, the directory the walk starts at) -> the manifests that reach its files
    found_hits: dict[tuple[str | None, str], tuple[frozenset[str], ...]] = {}
    # the changed workspace files above a module below a workspace -> `used` and those
    in_workspace: dict[frozenset[str], tuple[frozenset[str], ...]] = {}
    for path in paths:
        if not owns_path("go", path):
            continue
        found = _nearest(path, modules)
        module = "" if found == "." else found
        start = posixpath.dirname(path) if cut or module is None else module
        if (hits := found_hits.get((module, start))) is None:
            got: set[str] = set()
            if module is not None:
                got |= changed.intersection(posixpath.join(module, n) for n in _MODULE_FILES)
            below = False
            owner = cut  # a directory up to the module the read holds can be the file's module
            for d in _dirs_up(start):
                names = (*_WORKSPACE_FILES, *_MODULE_FILES) if owner else _WORKSPACE_FILES
                got |= changed.intersection(posixpath.join(d, n) for n in names)
                owner = owner and d != module
                below = below or d in works
            if not below:
                hits = (frozenset(got),) if got else ()
            # below a workspace, the module's own files are among `used`
            elif (hits := in_workspace.get(extra := frozenset(got - used))) is None:
                hits = in_workspace[extra] = tuple(part for part in (used, extra) if part)
            found_hits[(module, start)] = hits
        if hits:
            out[path] = hits
    return out


async def _built_at(
    repo: CodeRepo,
    org: str,
    ns: str,
    commit: str,
    reach: dict[str, tuple[frozenset[str], ...]],
    written: list[str],
) -> set[str]:
    """Of the files a manifest change reaches, each with the manifests that reach it
    (`reach`, `_reaching`), those whose last build read each of those as `commit` holds
    it, by the entry's mirror (`built_against`): another module's batch of `commit`
    applied the file, or a batch or pass of an earlier commit with the same bytes of those
    manifests did, as when the fast tier wrote again past the stamp a `go.mod` that the
    window to `commit` left as it was. A manifest the fast tier wrote past the watermark's
    stamp (`written`) whose row holds bytes `commit` lacks (`uncovered_of`, a fast tier
    ahead of the batch) is a change no such build read, and a file it reaches is not among
    them. None is where no mirror here holds `commit` or a read of it fails."""
    from server.code.app.index.scip_delta import built_against, uncovered_of

    if not reach:
        return set()
    later = await uncovered_of(repo, org, ns, commit, sorted(set(written))) if written else set()
    # the files of a module share their sets (`_reaching`): each set is compared once
    ahead: dict[frozenset[str], bool] = {}

    def reaches_ahead(hits: frozenset[str]) -> bool:
        if (found := ahead.get(hits)) is None:
            found = ahead[hits] = not hits.isdisjoint(later)
        return found

    if not (asked := {p: hits for p, hits in reach.items() if not any(map(reaches_ahead, hits))}):
        return set()
    with own_write_reads():
        last = await repo.scip_last_rows(org, ns, sorted(asked))
    builds = {p: row.commit for p, row in last.items()}
    return await built_against(org, ns, commit, builds, asked)


async def _stored_parts(
    repo: CodeRepo, job: jobs.Job, recorded: dict[int, pg_scip_jobs.Recorded]
) -> dict[int, ScipPart]:
    """The recorded part of each seq that its store still holds: the object of the put it
    names under the job's recorded bucket prefix, or the `code_scip_parts` row of its
    hash."""
    from server.code.store.index import scip_objects

    org, ns = job.org, job.namespace
    if job.payload.get("parts_in") == "bucket":
        puts = {seq: p.put_id for seq, p in recorded.items() if p.put_id is not None}
        found = await scip_objects.read(str(job.payload["parts_at"]), puts)
        return {
            seq: {"seq": seq, "payload": payload, "payload_hash": recorded[seq].payload_hash}
            for seq, payload in found.items()
        }
    hashes = {seq: part.payload_hash for seq, part in recorded.items()}
    batch_id = str(job.payload["batch_id"])
    stored = await repo.scip_parts_named(org, ns, batch_id, list(hashes.values()))
    return {
        int(p["seq"]): p
        for p in stored
        if hashes.get(int(p["seq"])) == sha_text(p.get("payload_hash"))
    }


async def _require_under_cap(
    repo: CodeRepo, job: jobs.Job, recorded: dict[int, pg_scip_jobs.Recorded]
) -> None:
    """A part the boot carried from a ClickHouse-only build is recorded with no size. The
    bytes of such parts are summed in ClickHouse before any payload is read, so a batch
    past `code_scip_max_batch_bytes` fails naming it rather than taking the worker's
    memory."""
    unsized = {seq: part.payload_hash for seq, part in recorded.items() if part.bytes is None}
    if not unsized:
        return
    batch_id = str(job.payload["batch_id"])
    size = sum(part.bytes or 0 for part in recorded.values())
    size += await repo.scip_parts_bytes(job.org, job.namespace, batch_id, unsized)
    cap = settings.code_scip_max_batch_bytes
    if size > cap:
        raise ValidationError(
            f"the batch's parts are {size} bytes, past {cap} (code_scip_max_batch_bytes); an "
            "operator can raise LOOM_CODE_SCIP_MAX_BATCH_BYTES, with about 20 times it in the "
            "apply worker's memory, then run `loom code scip-retry` on the batch"
        )
