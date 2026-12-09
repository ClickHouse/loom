"""code.paths_ingest / code.paths_status: how another Loom instance (the indexer
instance) ships the index of an entry this deployment does not index itself.

A shipment is uploaded in parts under one batch id. Part 0 carries the header and starts
the batch; every later part carries a slice of the body alone. A stored header and a
stored part never change: the same content again is accepted, other content is refused,
so the apply worker reads a batch that stands still and is the only writer of a batch
row after its first version.

A namespace's batches are started one at a time, under a lease, each created a second
or more after the one before: the apply takes them in that order.

The org and the namespace of every row written here are the ones the transport
authorized the caller as a writer on. Nothing reads either from the header or a payload.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta
from urllib.parse import quote

from server.code.api.models_paths import (
    CodePathsIngestInput,
    CodePathsIngestOutput,
    CodePathsStatusInput,
    CodePathsStatusOutput,
)
from server.code.app.common import require_code_intel, resolve_code_identity
from server.code.app.index import erasing, tier_health
from server.code.app.ingest import _require_uuid, _shown_batch_error
from server.code.app.spans import set_code_span_attributes
from server.code.domain.index import path_snapshot
from server.code.domain.index.blame_range import sha_text
from server.code.domain.index.path_snapshot import PathsHeader
from server.code.domain.index.repos import RepoConfig, externally_indexed, repo_for_namespace
from server.code.store.index import CodeRepo
from server.code.store.index.paths_staging import PathsBatch
from server.core import errors, leases
from server.core.ch import get_client, sequential_reads
from server.core.datetimes import naive_utc_now
from server.core.errors import NotFoundError, OverloadedError, ValidationError
from server.settings import settings

logger = logging.getLogger(__name__)

# The first build whose every replica knows the staging tables and applies a batch: the
# number of the migration that creates them (tests/unit/test_code_paths_ingest.py ties
# it to the file).
PATHS_MIGRATION = 165
# How many missing part numbers `code.paths_status` lists.
MISSING_PARTS_SHOWN = 1000
# The lease a batch is started under. A dead holder's lease expires.
_START_LEASE_TTL_S = 30  # not a setting: the lease protocol between replicas


def start_lease_name(org: str, ns: str) -> str:
    return f"code_paths_start:{quote(org, safe='')}/{quote(ns, safe='')}"


def _entry(org: str, ns: str) -> RepoConfig:
    """The namespace's entry, which must be one another Loom instance indexes."""
    cfg = repo_for_namespace(org, ns)
    if cfg is None:
        raise NotFoundError(
            f"{org}/{ns} has no repository entry; code.repos lists the indexed namespaces"
        )
    if not externally_indexed(cfg):
        raise ValidationError(
            f"{org}/{ns} is indexed by this deployment; it takes no shipped index",
            code="INDEXED_HERE",
        )
    return cfg


async def _require_taking_shipments(org: str, ns: str) -> None:
    """The deployment applies shipments, every live replica knows the staging tables, and
    the namespace is not being erased. An unread fleet or erasure ledger refuses."""
    from server.auth.machines import fleet_at

    if not settings.code_paths_apply_enabled:
        raise ValidationError(
            "this deployment applies no shipped index (LOOM_CODE_PATHS_APPLY_ENABLED); "
            "ask the operator",
            code="SHIPMENTS_OFF",
        )
    if not await fleet_at(get_client(), PATHS_MIGRATION):
        raise OverloadedError(
            "not every replica can take a shipped index yet; retry after the rollout",
            retry_after_s=30,
        )
    if await erasing.being_erased(org, ns):
        raise errors.ErasureRunningError(f"{org}/{ns} is being erased; ship to it after that")


async def _fitting_header(
    repo: CodeRepo, cfg: RepoConfig, input: CodePathsIngestInput
) -> PathsHeader | None:
    """Part 0's header, which must fit this deployment; None for a later part, which
    carries none. A header that does not fit is refused whole and recorded on the
    entry's ingest tier: the one refusal that writes a row, so that this deployment's
    operator reads why the index stopped moving."""
    if input.seq != 0:
        if input.header is not None:
            raise ValidationError("only part 0 of a batch carries its header")
        return None
    if input.header is None:
        raise ValidationError("part 0 of a batch carries its header")
    if why := path_snapshot.mismatch(input.header, cfg):
        message = path_snapshot.refusal(why)
        failure = tier_health.ToolOutputError(message, kind="shipment")
        await tier_health.record(repo, cfg.org, cfg.namespace, "ingest", failure)
        raise ValidationError(message, code="INDEXER_MISMATCH")
    return input.header


async def _created_at(repo: CodeRepo, org: str, ns: str) -> datetime:
    """When a batch that starts now is created: after every batch the namespace holds,
    whatever this replica's clock, so that a namespace's batches apply in the order
    they were started. The caller holds the namespace's start lease, and the read is
    sequentially consistent: a batch another replica started a moment ago counts."""
    now = naive_utc_now().replace(microsecond=0)
    with sequential_reads():
        newest = await repo.newest_paths_batch_at(org, ns)
    return now if newest is None else max(now, newest + timedelta(seconds=1))


async def _start(
    repo: CodeRepo, org: str, ns: str, batch_id: str, header: PathsHeader
) -> PathsBatch | None:
    """Start the batch under the namespace's start lease: None once this call wrote its
    row, else the row another upload of its part 0 wrote meanwhile. The apply orders a
    namespace's batches by creation time, to the second: two starts that read the
    newest time together would share one, and a delta could then apply before the batch
    it follows. Nothing starts without the lease: one another upload holds, and one the
    lease store cannot give, answer a one-second retry."""
    name = start_lease_name(org, ns)
    try:
        async with leases.holding(name, ttl_s=_START_LEASE_TTL_S) as held:
            if not held:
                raise OverloadedError(
                    "another shipment of this namespace is being started; retry",
                    retry_after_s=1,
                )
            with sequential_reads():
                batch = await repo.get_paths_batch(org, ns, batch_id)
            if batch is None:
                await repo.insert_paths_batch(
                    org,
                    ns,
                    batch_id,
                    header=header.canonical(),
                    commit_sha=header.commit_sha,
                    base_sha=header.base_sha,
                    complete=header.complete,
                    total_parts=header.total_parts,
                    created_at=await _created_at(repo, org, ns),
                )
            return batch
    except leases.LeaseUnavailable as e:
        logger.warning("code.paths_ingest lease %s: %s", name, e.__cause__ or e)
        raise OverloadedError(
            "the lease a shipment of this namespace starts under is not available; retry",
            retry_after_s=1,
        ) from e


async def _batch_of(
    repo: CodeRepo, org: str, ns: str, input: CodePathsIngestInput, header: PathsHeader | None
) -> tuple[int, str]:
    """(part count, status) of the batch this part belongs to. Part 0 starts it, or
    finds it started with the same header; any other part needs it started and a number
    inside it."""
    batch_id = input.batch_id
    with sequential_reads():
        batch = await repo.get_paths_batch(org, ns, batch_id)
    if batch is None and header is not None:
        batch = await _start(repo, org, ns, batch_id, header)
        if batch is None:
            return header.total_parts, "pending"
    if batch is None:
        raise ValidationError(
            f"upload part 0 of batch {batch_id}, which carries its header, before part {input.seq}",
            code="BATCH_NOT_STARTED",
        )
    if header is not None and str(batch["header"]) != header.canonical():
        raise ValidationError(
            f"batch {batch_id} was started with another header; start a new batch",
            code="BATCH_CONFLICT",
        )
    total = int(batch["total_parts"])
    if input.seq >= total:
        raise ValidationError(f"seq {input.seq} outside [0, {total})")
    return total, str(batch["status"])


async def _store_part(
    repo: CodeRepo, org: str, ns: str, input: CodePathsIngestInput, status: str
) -> None:
    """Store the part unless it is stored: the same content again writes nothing, other
    content is refused, and a batch the apply has settled takes no part it lacks."""
    batch_id, seq = input.batch_id, input.seq
    payload_hash = hashlib.sha256(input.payload.encode("utf-8")).hexdigest()
    with sequential_reads():
        stored = await repo.paths_part_hash(org, ns, batch_id, seq)
    if stored == payload_hash:
        return
    if stored:
        raise ValidationError(
            f"part {seq} of batch {batch_id} was uploaded with other content; start a new batch",
            code="BATCH_CONFLICT",
        )
    if status != "pending":
        raise ValidationError(f"batch {batch_id} is already {status}", code="BATCH_CONFLICT")
    await repo.insert_paths_part(org, ns, batch_id, seq, input.payload, payload_hash)


async def handle_code_paths_ingest(input: CodePathsIngestInput) -> CodePathsIngestOutput:
    """Accept one part of an index that another Loom instance built and ships for an entry."""
    require_code_intel()
    org, ns = resolve_code_identity(input.org, input.namespace)
    cfg = _entry(org, ns)
    await _require_taking_shipments(org, ns)
    if why := path_snapshot.part_problem(input.payload):
        raise ValidationError(why)
    repo = CodeRepo()
    header = await _fitting_header(repo, cfg, input)
    total, status = await _batch_of(repo, org, ns, input, header)
    await _store_part(repo, org, ns, input, status)
    with sequential_reads():
        received = len(await repo.paths_parts_received(org, ns, input.batch_id))
    return CodePathsIngestOutput(
        batch_id=input.batch_id,
        parts_received=received,
        total_parts=total,
        complete=received >= total,
    )


def _header_paths(batch: PathsBatch) -> int:
    """How many path records the batch's stored header says it holds."""
    try:
        return PathsHeader.model_validate_json(str(batch["header"])).paths
    except ValueError:
        return 0


async def handle_code_paths_status(input: CodePathsStatusInput) -> CodePathsStatusOutput:
    """Report a shipped index's batch: the parts stored and missing, and how far it is applied."""
    require_code_intel()
    _require_uuid(input.batch_id)
    org, ns = resolve_code_identity(input.org, input.namespace)
    repo = CodeRepo()
    batch = await repo.get_paths_batch(org, ns, input.batch_id)
    if batch is None:
        raise NotFoundError(f"paths batch not found: {input.batch_id}")
    received = set(await repo.paths_parts_received(org, ns, input.batch_id))
    total = int(batch["total_parts"])
    missing = [seq for seq in range(total) if seq not in received]
    set_code_span_attributes(route=str(batch["status"]), results=len(received))
    return CodePathsStatusOutput(
        batch_id=input.batch_id,
        status=str(batch["status"]),
        parts_received=len(received),
        total_parts=total,
        missing_parts=missing[:MISSING_PARTS_SHOWN],
        paths=_header_paths(batch),
        paths_applied=int(batch["paths_applied"]),
        # A stored error can carry the driver's text (a statement, an address): the kind.
        error=_shown_batch_error(str(batch["error"] or "")),
        commit_sha=sha_text(batch["commit_sha"]),
        applied_at=str(batch["applied_at"] or ""),
        git_head=await repo.get_state(org, ns, "git_head"),
    )
