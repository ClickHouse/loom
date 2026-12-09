"""Apply the indexes other Loom instances ship.

`code.paths_ingest` stages a shipment for an entry whose `indexer` is `external`; this
loop finds the pending batches whose every part arrived and applies each namespace's
oldest first (`server.code.app.index.paths_apply`): a delta only on the commit it
follows, a complete snapshot at any head. A batch larger than a pass continues at its
cursor in the next one, and an apply that runs twice writes the same rows once.

Two copies of the worker can overlap (a lease handover, two colours during a deploy).
A namespace's batches are applied under its lease, and only under it: the lease orders
the applies of one namespace. A pass lists the pending batches before it holds a lease,
so under the lease it reads each batch again and applies the ones still pending; a
lease another worker holds, or one the lease store cannot give, leaves the namespace's
batches for the next pass. Under the lease a batch that a later one of its namespace
has overtaken is failed, and so are the batches of a namespace that the registry, read
then, gives no externally indexed entry.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from urllib.parse import quote

from server.auth.context import current_caller
from server.code.app.index import erasing, history_bound, repo_registry
from server.code.app.index.paths_apply import apply_batch
from server.code.app.index.registry import ensure_registered
from server.code.domain.index.repos import (
    RepoConfig,
    configured_repos,
    externally_indexed,
    repo_for_namespace,
)
from server.code.domain.index.state import SHIPMENT_CHAIN_KEY, chain_of
from server.code.store.index import CodeRepo
from server.code.store.index.paths_staging import PathsBatch
from server.core import leases
from server.core.ch import sequential_reads
from server.llm import customer
from server.workers import pass_context
from server.workers.status import record_pass, set_worker_identity

logger = logging.getLogger("loom.workers.code_paths_apply")

# not a setting: a first index is cut into passes of this length; the cursor continues it
MAX_PASS_SECONDS = 900.0
# The share of a pass in which a round may start; the rest is for the round under way.
_START_SHARE = 0.75
# A namespace's apply lease: what orders its applies. A dead holder's lease expires.
_LEASE_TTL_S = 120  # not a setting: the lease takeover protocol between workers
# The error of a batch that became complete after the apply of a later batch of its
# namespace had begun, as `code.paths_status` returns it.
_OVERTAKEN = (
    "VALIDATION_FAILED: index shipment refused: the batch was started before a shipment "
    "that is already applied or being applied; ship it again"
)


@dataclass
class CodePathsApplyResult:
    batches_applied: int = 0
    batches_failed: int = 0
    paths: int = 0
    embedded: int = 0
    embed_stubs: int = 0
    partial: bool = False
    errors: list[str] = field(default_factory=list)


def apply_lease_name(org: str, ns: str) -> str:
    return f"code_paths_apply:{quote(org, safe='')}/{quote(ns, safe='')}"


async def run_pass() -> CodePathsApplyResult:
    result = CodePathsApplyResult()
    with record_pass("code_paths_apply") as rec:
        await _run(result)
        rec.outcome = {
            "batches_applied": result.batches_applied,
            "batches_failed": result.batches_failed,
            "paths": result.paths,
            "embedded": result.embedded,
            "embed_stubs": result.embed_stubs,
            "partial": result.partial,
        }
    return result


async def _run(result: CodePathsApplyResult) -> None:
    from server.code.app.index.repo_registry import refresh_db_repos

    stop_after = time.monotonic() + _START_SHARE * MAX_PASS_SECONDS
    await refresh_db_repos()  # an entry added a moment ago is known
    repo = CodeRepo()
    by_namespace: dict[tuple[str, str], list[PathsBatch]] = {}
    for batch in await repo.pending_paths_batches():
        by_namespace.setdefault((str(batch["org"]), str(batch["namespace"])), []).append(batch)
    for (org, ns), batches in by_namespace.items():
        pass_context.set_namespace(ns)
        set_worker_identity("code_paths_apply", org=org, namespace=ns)
        try:
            await _apply_namespace(repo, org, ns, batches, result, stop_after)
        except customer.HOLDS:
            continue  # the org's model calls are held: its batches wait
        except leases.LeaseLost:
            logger.warning("code_paths_apply: lease of %s/%s lost; its batches wait", org, ns)
        except Exception as e:  # one namespace must not stop the others
            logger.exception("code_paths_apply: %s/%s failed", org, ns)
            result.errors.append(f"{org}/{ns}: {type(e).__name__}")
            pass_context.note_failure(e, ns)
    await _publish_bounds(repo)


async def _take_lease(org: str, ns: str) -> leases.Lease | None:
    """The namespace's apply lease; None while another worker holds it, and when the
    lease store cannot be asked, which is logged. Either way the namespace's batches
    wait for the next pass: none is applied or failed without the lease."""
    name = apply_lease_name(org, ns)
    try:
        return await leases.take(name, ttl_s=_LEASE_TTL_S)
    except leases.LeaseUnavailable as e:
        logger.warning("code_paths_apply lease %s: %s; its batches wait", name, e.__cause__ or e)
        return None


async def _fresh(repo: CodeRepo, listed: PathsBatch) -> PathsBatch | None:
    """`listed` as it is now, read under the namespace's lease; None when it is gone or
    settled. The pass listed it before it held the lease: another worker may have
    applied it since, and a complete snapshot applied again takes the index back to its
    commit. The row read here also carries the cursor the apply continues at."""
    org, ns = str(listed["org"]), str(listed["namespace"])
    with sequential_reads():
        batch = await repo.get_paths_batch(org, ns, str(listed["batch_id"]))
    return batch if batch is not None and batch["status"] == "pending" else None


async def _overtaken(repo: CodeRepo, batch: PathsBatch) -> bool:
    """Whether the apply of a batch that `batch`'s namespace created after it has begun.
    The pending list passes over a batch that lacks a part, so one created earlier can
    become complete later. Applied then, a complete snapshot would take the head back
    behind an applied batch, or rewrite paths that a half-applied one has written and
    does not visit again."""
    org, ns = str(batch["org"]), str(batch["namespace"])
    with sequential_reads():
        return await repo.later_paths_batch_begun(org, ns, batch["created_at"])


async def _fail_unowned(
    repo: CodeRepo, batches: list[PathsBatch], result: CodePathsApplyResult
) -> None:
    """The batches of a namespace that has no externally indexed entry (it was removed,
    or turned local, since the upload): nothing applies them. They are failed under the
    namespace's lease, each as it is then (`_fresh`): a worker that still applies one
    holds the lease, and would write the row it has in memory over the mark."""
    for listed in batches:
        batch = await _fresh(repo, listed)
        if batch is None:
            continue  # settled since the pass listed it
        await repo.write_paths_batch(
            batch,
            status="failed",
            error="VALIDATION_FAILED: the namespace has no externally indexed entry",
        )
        result.batches_failed += 1


async def _apply_owned(
    repo: CodeRepo,
    cfg: RepoConfig,
    batches: list[PathsBatch],
    result: CodePathsApplyResult,
    stop_after: float,
) -> None:
    """Apply an entry's listed batches, oldest first, each as it is now (`_fresh`). A
    batch that is cut by the budget or has to wait ends the namespace for this pass: the
    batches after it follow its commit. A namespace's batches apply in the order they
    were created: one that a later batch has overtaken is failed, on its row alone,
    since the index is at the later shipment and nothing is wrong with it."""
    org, ns = cfg.org, cfg.namespace
    counters: dict[str, int] = {}
    await ensure_registered(cfg)
    for listed in batches:
        batch = await _fresh(repo, listed)
        if batch is None:
            continue  # applied or failed since the pass listed it
        if await _overtaken(repo, batch):
            await repo.write_paths_batch(batch, status="failed", error=_OVERTAKEN)
            result.batches_failed += 1
            continue
        with customer.for_org(org, namespace=ns, subject=current_caller()[0]):
            outcome = await apply_batch(repo, cfg, batch, stop_after=stop_after, counters=counters)
        result.batches_applied += outcome == "applied"
        result.batches_failed += outcome == "failed"
        result.partial = result.partial or outcome == "partial"
        if outcome in ("partial", "waiting"):
            break
    result.paths += counters.get("paths", 0)
    result.embedded += counters.get("embedded", 0)
    result.embed_stubs += counters.get("embed_stubs", 0)


async def _entry_now(org: str, ns: str) -> tuple[RepoConfig | None, bool]:
    """(the namespace's externally indexed entry, whether the answer may be acted on).
    This process's registry snapshot can be `code_repos_refresh_seconds` older than an
    entry that was added, or turned external, a moment ago, and another replica may have
    taken a shipment for it already. So before the namespace is said to have no such
    entry the registry is read now. When that read fails the answer is (None, False):
    no batch is failed on a snapshot that may be behind."""
    cfg = repo_for_namespace(org, ns)
    if externally_indexed(cfg):
        return cfg, True
    if not await repo_registry.read_registry():
        return None, False
    cfg = repo_for_namespace(org, ns)
    return (cfg if externally_indexed(cfg) else None), True


async def _apply_namespace(
    repo: CodeRepo,
    org: str,
    ns: str,
    batches: list[PathsBatch],
    result: CodePathsApplyResult,
    stop_after: float,
) -> None:
    """One namespace's listed batches, under its lease: applied for an entry another
    Loom instance indexes, failed for a namespace that has no such entry any more
    (`_entry_now`). The entry is read under the lease too."""
    if await erasing.being_erased(org, ns):
        return  # nothing is written: the purge deletes its batches
    lease = await _take_lease(org, ns)
    if lease is None:
        return  # another worker is applying it, or the lease store did not answer
    async with lease.renewed():
        cfg, known = await _entry_now(org, ns)
        if cfg is None:
            if known:
                await _fail_unowned(repo, batches, result)
        elif not await customer.switched_off(org):
            # new chunks are embedded: the batches wait while its model calls are off
            await _apply_owned(repo, cfg, batches, result, stop_after)


async def _shipped_chain(repo: CodeRepo, org: str, ns: str) -> list[tuple[str, int]]:
    """The first-parent chain the entry's last applied shipment carried, from the state
    row the apply keeps it in: the batch row expires, and the bound of a head that ships
    nothing for longer is still resolved. Empty before a shipment, when the row is of
    another commit than the indexed head or holds no chain, and while the namespace is
    being erased."""
    state = await repo.all_state(org, ns)
    row = state.get(SHIPMENT_CHAIN_KEY) or {}
    head = str((state.get("git_head") or {}).get("value") or "")
    chain = chain_of(str(row.get("detail") or "")) if head and row.get("value") == head else []
    if not chain or await erasing.being_erased(org, ns):
        return []
    return chain


async def _publish_bounds(repo: CodeRepo) -> None:
    """Resolve again where each externally indexed entry's head sits in the merged-PR
    ledger, from the chain of the shipment it last applied: the ledger can gain the
    head's own change after the shipment, and the built-in pass resolves the bound
    every pass for the same reason."""
    for cfg in configured_repos():
        if not externally_indexed(cfg):
            continue
        try:
            chain = await _shipped_chain(repo, cfg.org, cfg.namespace)
            await history_bound.publish_shipped(cfg, repo, chain)
        except Exception as e:  # noqa: BLE001 — an advisory row never fails the pass
            logger.warning("code_paths_apply: bound of %s not resolved: %s", cfg.label, e)
