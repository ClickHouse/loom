"""The code-repos refresher's step that decides each undecided registry branch once.

A registry row written before the branch inheritance column existed, or by a build that
does not know it, reads undecided: no until this step gives it the value of
`inheritance.decided_value`, no on a restricted repository or under a stricter join rule,
else yes. One replica decides at a time (a cluster lease). Each decision copies the row
whole under the account claim every whole-row writer holds, so a maintainer's value set
meanwhile is never overwritten, and is journalled (`CodeRepo.decide_inheritance`).
docs/architecture/branch-inheritance.md.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

from server.auth.directory import ClassificationUnavailable
from server.auth.grant_claims import account_change
from server.code.domain import inheritance
from server.code.domain.index import repos
from server.code.domain.index.repos import RepoConfig
from server.code.store.index import CodeRepo
from server.core import leases
from server.core.ch import sequential_reads
from server.core.logging_config import log_value
from server.identity.app import namespace_classification as nc
from server.observability import audit

log = logging.getLogger(__name__)

LEASE = "code_inheritance_decide"


def _undecided() -> Iterator[tuple[RepoConfig, RepoConfig]]:
    """Each registry branch the snapshot holds undecided, with its trunk. A trunk, and a
    branch whose repository has none, wait: no value of theirs is read."""
    for cfg, trunk in repos.entry_index().entries.values():
        if cfg.source == "registry" and cfg.inherits_trunk_access is None and trunk is not None:
            yield cfg, trunk


async def run(ch: Any | None = None) -> int:
    """Decide every undecided registry branch; how many were decided. Never raises."""
    pending = list(_undecided())
    if not pending:
        return 0
    decided = 0
    try:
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
    """1 once `cfg`'s row is decided, 0 when it is left for a later pass: its org's
    classification could not be read, a join rule is not read yet, or the row was decided
    or removed meanwhile."""
    try:
        await nc.restricted_set(cfg.org)
    except ClassificationUnavailable:
        return 0
    branch, top = nc.branch_access(cfg), nc.branch_access(trunk)
    if branch.join_policy is None or top.join_policy is None:
        # A directory row not read yet: deciding now would close the branch for good.
        return 0
    value = inheritance.YES if inheritance.decided_value(branch, top) else inheritance.NO
    # The copy reads the row as the check did: a lagging replica's older version, written
    # anew, would undo a writer's change.
    async with account_change(cfg.org, cfg.namespace):
        with sequential_reads():
            row = await store.code_repo_row(cfg.org, cfg.namespace)
            held = (row or {}).get("inherits_trunk_access", inheritance.UNDECIDED)
            if not (row and row.get("active")) or int(held) != inheritance.UNDECIDED:
                return 0
            if not await store.decide_inheritance(cfg.org, cfg.namespace, value):
                return 0
    await audit.emit(
        "code.repo.inheritance_decided",
        org=cfg.org,
        namespace=cfg.namespace,
        actor="loom",
        subject={"inherits_trunk_access": value == inheritance.YES},
    )
    return 1
