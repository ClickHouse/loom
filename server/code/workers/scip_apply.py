"""Apply staged SCIP deltas to the compiler-grade tier.

Batches arrive via code.scip_ingest as chunked JSON parts; this loop finds
pending batches whose every part is present, reassembles the delta, applies
it (upsert tier='scip' symbols/edges per touched file, tombstone what the
delta stopped emitting), and marks the batch applied. Re-apply after a
crash is idempotent — apply converges on the same live set.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING

import pydantic

from server.core import org_registry
from server.core.datetimes import naive_utc_now, naive_utc_now_seconds
from server.core.errors import ValidationError, caller_text
from server.core.lease_writes import FenceUnavailableError
from server.workers import pass_context
from server.workers.status import record_pass

if TYPE_CHECKING:
    from server.code.app.index.scip_delta import ScipDelta
    from server.code.store.index import CodeRepo
    from server.code.store.index.scip_staging import PendingScipBatch

logger = logging.getLogger("loom.workers.code_scip_apply")


@dataclass
class CodeScipApplyResult:
    batches_applied: int = 0
    batches_failed: int = 0
    files: int = 0
    symbols_new: int = 0
    edges_new: int = 0
    errors: list[str] = field(default_factory=list)


def watermark_key_for(producer: str) -> str:
    """scip_commit stays the C++ key (freshness gauge + delta worker read
    it); python producers advance their own — see the comment at the call
    site for why sharing one key regresses windows."""
    low = producer.lower()
    if "python" in low:
        return "scip_commit_py"
    if "typescript" in low:
        return "scip_commit_ts"
    if low in ("go", "scip-go") or low.startswith("scip-go"):
        return "scip_commit_go"
    return "scip_commit"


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
            "files": result.files,
            "symbols_new": result.symbols_new,
            "edges_new": result.edges_new,
        }
    return result


async def _run(result: CodeScipApplyResult) -> None:
    from server.code.app.index.scip_delta import DELTA_VERSIONS, ScipDelta, apply_delta
    from server.code.store.index import CodeRepo

    repo = CodeRepo()
    # Every namespace with a complete pending batch, not only the registry's:
    # the upload was already gated by a writer token on that namespace, and a
    # namespace indexed by the CLI alone has no other way to receive its
    # compiler tier. One statement for all of them.
    refused = await org_registry.work_refused()
    batches = []
    if refused is not None:  # None: a shut cell gate, nothing may be taken
        batches = await repo.pending_scip_batches(per_namespace=3, refused=refused)
    for batch in batches:
        org, ns = str(batch["org"]), str(batch["namespace"])
        if not org_registry.takes_work(org, refused):
            continue  # its org is not active on this cell: the batch waits
        batch_id = str(batch["batch_id"])
        commit = _fixed_str(batch.get("commit_sha"))
        try:
            parts = await repo.scip_parts(org, ns, batch_id)
            payload = "".join(str(p["payload"]) for p in parts)
            for p in parts:
                got = hashlib.sha256(str(p["payload"]).encode()).hexdigest()
                want = _fixed_str(p.get("payload_hash"))
                if want and got != want:
                    raise ValidationError(f"part {p['seq']} hash mismatch")
            try:
                delta = ScipDelta.model_validate_json(payload)
            except pydantic.ValidationError as e:
                # The uploader reads `code.scip_status`: the first bad field, not its value.
                where = ".".join(str(x) for x in e.errors()[0]["loc"]) or "the top"
                raise ValidationError(f"the batch is not a SCIP delta (at {where})") from e
            if delta.delta_version not in DELTA_VERSIONS:
                raise ValidationError(f"unsupported delta_version {delta.delta_version}")
            producer = str(batch.get("producer") or "")
            tier = tier_for(producer)
            stats = await apply_delta(repo, org, ns, delta, tier=tier)
            try:
                await _publish(repo, batch, delta, tier=tier)
            except FenceUnavailableError as e:
                # The batch stays pending, and the next pass applies it again
                logger.warning("code_scip_apply: batch %s waits for its fence: %s", batch_id, e)
                continue
            result.batches_applied += 1
            result.files += stats.files
            result.symbols_new += stats.symbols_new
            result.edges_new += stats.edges_new
        except Exception as e:
            logger.exception("code_scip_apply: batch %s failed", batch_id)
            result.batches_failed += 1
            result.errors.append(f"{batch_id}: {type(e).__name__}: {e}")
            pass_context.note_failure(e, ns)
            try:
                await repo.upsert_scip_batch(
                    org,
                    ns,
                    batch_id,
                    commit_sha=commit,
                    base_sha=_fixed_str(batch.get("base_sha")),
                    total_parts=int(batch.get("total_parts") or 0),
                    status="failed",
                    # `code.scip_status` returns it: the kind, or Loom's words about the
                    # uploader's batch (`VALIDATION_FAILED: ...`); the text is logged above.
                    error=caller_text(e)[:500],
                    producer=str(batch.get("producer") or ""),
                    created_at=batch.get("created_at"),
                )
            except Exception as mark_err:  # noqa: BLE001 — the batch stays pending; the rest apply
                logger.warning("code_scip_apply: marking %s failed: %s", batch_id, mark_err)


async def _publish(repo: CodeRepo, batch: PendingScipBatch, delta: ScipDelta, *, tier: str) -> None:
    """Record the applied batch and move its producer's watermark; a Go batch first marks
    the files it does not hold (`_mark_unlisted`), all inside its fence (`_go_fence`)."""
    org, ns, batch_id = str(batch["org"]), str(batch["namespace"]), str(batch["batch_id"])
    commit, producer = _fixed_str(batch.get("commit_sha")), str(batch.get("producer") or "")
    async with _go_fence(org, ns, tier):
        holds_to = None
        if tier == "go":
            # Inside the fence a Go file row is in ClickHouse already, for the marks
            # read, or is stamped after this second (`insert_rows`)
            holds_to = naive_utc_now_seconds() - timedelta(seconds=1)
            await _mark_unlisted(repo, org, ns, delta)
        await repo.upsert_scip_batch(
            org,
            ns,
            batch_id,
            commit_sha=commit,
            base_sha=_fixed_str(batch.get("base_sha")),
            total_parts=int(batch.get("total_parts") or 0),
            status="applied",
            producer=producer,
            applied_at=naive_utc_now(),
            created_at=batch.get("created_at"),
        )
        # Producer-scoped watermark: the python tier (scip-python) and
        # the C++ tier (scip-clang) run on different toolchains and
        # cadences — a shared key would let a python backfill at an
        # older commit REGRESS the C++ watermark and re-widen its next
        # delta window. "scip_commit" stays the C++ key (the freshness
        # gauge and delta worker read it); python batches advance
        # "scip_commit_py".
        await repo.set_state(
            org, ns, watermark_key_for(producer), commit, detail=batch_id, updated_at=holds_to
        )


def _go_fence(org: str, ns: str, tier: str) -> AbstractAsyncContextManager[object]:
    """A Go batch's fence (`go_rows_fence`), held from the second its watermark holds to
    until it moves the watermark; no fence for another tier's batch."""
    from server.code.store.index.base import go_rows_fence

    return go_rows_fence([(org, ns)]) if tier == "go" else contextlib.nullcontext()


async def _mark_unlisted(repo: CodeRepo, org: str, ns: str, delta: ScipDelta) -> None:
    """The Go producer uploads a batch per module it builds (`run_go_monorepo_delta.sh`),
    so the watermark a batch moves vouches only for the files it lists. Before it moves,
    mark stale, at the batch's commit, each Go file with compiler rows that the batch does
    not list and that reads stale by age (`paths_written_after`): a file of a module the
    producer could not build, or of one whose batch has not applied yet. A delta that
    applies the file ends the mark, and a mark in force stands. The reads see what the
    batches before this one wrote, or they would mark the files those applied.
    Under the batch's fence a Go row the reads do not see is stamped after the second the
    watermark holds to, so it reads newer than the watermark, stale by age. A file an
    earlier batch applied that the fast tier wrote again since is marked too."""
    from server.code.domain.index.compiler_tiers import SUFFIXES
    from server.code.domain.index.state import SCIP_STALE_PREFIX
    from server.core.ch import own_write_reads

    listed = {f.path for f in delta.files} | {*delta.deleted_files, *delta.skipped_files}
    with own_write_reads():
        written = await repo.paths_written_after(org, ns, watermark_key_for("go"), SUFFIXES["go"])
        unlisted = [p for p in written if p not in listed]
        to_mark = await repo.scip_covered_paths(org, ns, unlisted)
        if to_mark:
            to_mark -= await repo.scip_stale_marks(org, ns, "go")
    if to_mark:
        marks = {f"{SCIP_STALE_PREFIX}go:{p}": delta.commit for p in sorted(to_mark)}
        await repo.set_states(org, ns, marks)


def _fixed_str(v: object) -> str:
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace").rstrip("\x00")
    return str(v or "")
