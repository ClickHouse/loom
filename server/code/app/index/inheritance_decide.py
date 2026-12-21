"""The code-repos refresher's step that decides each undecided registry branch once.

A registry row written before the branch inheritance column existed, or by a build that
does not know it, reads undecided: no until this step gives it the value of
`inheritance.decided_value`, no on a restricted repository or under a stricter join rule,
else yes. It runs between the refresher's registry reads, never before the process
serves, and one replica decides at a time (a cluster lease). Each decision copies the row
whole under the account claim every whole-row writer holds, so a maintainer's value set
meanwhile is never overwritten, and is journalled (`CodeRepo.decide_inheritance`).
docs/architecture/branch-inheritance.md.
"""

from __future__ import annotations

import logging
from typing import Any

from server.auth.directory import ClassificationUnavailable
from server.auth.grant_claims import account_change
from server.code.domain import inheritance
from server.code.domain.index import repos
from server.code.domain.index.repos import RepoConfig
from server.code.store.index import CodeRepo
from server.core import leases
from server.core.ch import sequential_reads
from server.core.errors import GrantBusyError
from server.core.logging_config import log_value
from server.identity.app import namespace_classification as nc
from server.observability import audit

log = logging.getLogger(__name__)

LEASE = "code_inheritance_decide"


async def _pending() -> list[tuple[RepoConfig, RepoConfig]]:
    """Each registry branch the snapshot holds undecided, with its trunk, where the org's
    classification snapshot holds both join rules. A trunk, a branch whose repository has
    none, and a branch whose rule or trunk's rule is not read (the org's classification
    cannot be read, or a directory row is not of kind `code`) wait and take no lease:
    deciding them now would fix a value before a trunk exists, or close the branch for
    good."""
    pending: list[tuple[RepoConfig, RepoConfig]] = []
    for cfg, trunk in repos.entry_index().entries.values():
        if cfg.source != "registry" or cfg.inherits_trunk_access is not None or trunk is None:
            continue
        try:
            await nc.restricted_set(cfg.org)  # the org's snapshot, read again once it lapsed
        except ClassificationUnavailable:
            continue
        if nc.code_join_policy(cfg.org, cfg.namespace) and nc.code_join_policy(
            trunk.org, trunk.namespace
        ):
            pending.append((cfg, trunk))
    return pending


async def run(ch: Any | None = None) -> int:
    """Decide every undecided registry branch; how many were decided. Never raises."""
    decided = 0
    try:
        pending = await _pending()
        if not pending:
            return 0
        async with leases.cluster_lease(LEASE, ttl_s=120, wait_s=0):
            store = CodeRepo(ch)
            for cfg, trunk in pending:
                try:
                    decided += await _decide(store, cfg, trunk)
                except Exception as e:  # noqa: BLE001 — one branch's failure leaves the rest to decide
                    log.warning(
                        "branch inheritance: %s/%s left undecided: %s",
                        log_value(cfg.org),
                        log_value(cfg.namespace),
                        type(e).__name__,
                    )
    except leases.LeaseBusy:
        return 0
    except Exception as e:  # noqa: BLE001 — the refresher's other steps must still run
        log.warning("branch inheritance: deciding failed: %s", type(e).__name__)
    if decided:
        log.info("branch inheritance: decided %d branches", decided)
    return decided


async def _decide(store: CodeRepo, cfg: RepoConfig, trunk: RepoConfig) -> int:
    """1 once `cfg`'s row is decided, 0 when it is left for a later pass: another writer
    holds its account claim, or the row was decided or removed meanwhile."""
    decided = inheritance.decided_value(nc.branch_access(cfg), nc.branch_access(trunk))
    value = inheritance.YES if decided else inheritance.NO
    try:
        # A writer that holds the claim is not waited for: the next pass decides the row.
        async with account_change(cfg.org, cfg.namespace, wait_s=0):
            # The copy reads the row as the check did: a lagging replica's older version,
            # written anew, would undo a writer's change.
            with sequential_reads():
                row = await store.code_repo_row(cfg.org, cfg.namespace)
                held = (row or {}).get("inherits_trunk_access", inheritance.UNDECIDED)
                if not (row and row.get("active")) or int(held) != inheritance.UNDECIDED:
                    return 0
                if not await store.decide_inheritance(row, value):
                    return 0
    except GrantBusyError:
        return 0
    await audit.emit(
        "code.repo.inheritance_decided",
        org=cfg.org,
        namespace=cfg.namespace,
        actor="loom",
        subject={"inherits_trunk_access": decided},
    )
    return 1
