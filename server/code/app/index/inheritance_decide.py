"""The code-repos refresher's step that decides each undecided registry branch once.

A registry row written before the branch inheritance column existed, or by a build that
does not know it, reads undecided: no until this step gives it the value of
`inheritance.decided_value`, no on a restricted repository or under a stricter join rule,
else yes. It runs between the refresher's registry reads, never before the process
serves, and one replica decides at a time (a cluster lease), at most `_PER_PASS` branches
a pass. Each decision copies the row whole under the account claim every whole-row writer
holds, so a maintainer's value set meanwhile is never overwritten, decides on the branch's
rows and its trunk's as read under their claims, writes to its end within them, and is
journalled (`CodeRepo.decide_inheritance`) as `ACTOR`.
docs/architecture/branch-inheritance.md.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Final

from server.auth.directory import ClassificationUnavailable
from server.auth.grant_claims import accounts_change, to_its_end_within_claims
from server.code.app.index import repo_registry
from server.code.domain import inheritance
from server.code.domain.index import repos
from server.code.domain.index.repos import RepoConfig
from server.code.store.index import CodeRepo
from server.core import leases
from server.core.ch import decision_reads, mark_write_in_flight, sequential_reads
from server.core.errors import BackendUnavailableError, GrantBusyError, ValidationError
from server.core.logging_config import log_value
from server.identity.app import namespace_classification as nc
from server.identity.app.registration import namespace_row
from server.identity.domain.join_policy import CODE_KIND, effective_join_policy
from server.memory.domain.provenance import pipeline_actor
from server.observability import audit

log = logging.getLogger(__name__)

LEASE = "code_inheritance_decide"
# The writer the journal records and the audit events of a decision name.
ACTOR: Final = "process:code_inheritance"
# not a setting: the decisions one pass writes before the refresher's other steps run; the
# rest wait for the next pass, one registry read later. A branch left for a later pass
# (another writer's claim, a failure) takes none of them, so it never holds the rest back.
_PER_PASS: Final = 32


async def _pending() -> list[tuple[RepoConfig, RepoConfig]]:
    """Each registry branch the snapshot holds undecided, with its trunk, where the org's
    classification snapshot holds both join rules. A trunk, a branch whose repository has
    none, one registered before its registry trunk (which it never takes the readers of),
    and a branch whose rule or trunk's rule is not read (the org's classification cannot
    be read, or a directory row is not of kind `code`) wait and take no lease: deciding
    them now would fix a value before a trunk exists, or close the branch for good."""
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
    """Decide undecided registry branches, up to `_PER_PASS` of them; how many were
    decided. Never raises."""
    decided = 0
    with pipeline_actor(ACTOR):
        try:
            pending = await _pending()
            if not pending:
                return 0
            async with leases.cluster_lease(LEASE, ttl_s=120, wait_s=0):
                store = CodeRepo(ch)
                for i, (cfg, trunk) in enumerate(pending):
                    if decided == _PER_PASS:
                        log.info(
                            "branch inheritance: %d branches left for the next pass",
                            len(pending) - i,
                        )
                        break
                    try:
                        decided += await _decide(store, cfg, trunk, ch)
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


async def _decide(store: CodeRepo, cfg: RepoConfig, trunk: RepoConfig, ch: Any | None) -> int:
    """1 once `cfg`'s row is decided, 0 when it is left for a later pass: another writer
    holds its account claim or its trunk's, the row was decided or removed meanwhile, a
    directory row is no code namespace's now, its trunk reads as no repository
    (`_registered`), or the write was cut off and may be in force."""
    try:
        # The trunk's claim with the branch's: every access change of the repository holds
        # the trunk's, so the trunk's rows read here stand until the value is written, and
        # no restriction of the trunk lands beside a yes. A writer that holds either claim
        # is not waited for: the next pass decides the row.
        async with accounts_change(cfg.org, [trunk.namespace, cfg.namespace], wait_s=0):
            # The copy reads the row as the check did: a lagging replica's older version,
            # written anew, would undo a writer's change. Decision statements: the rows
            # read here decide whether the branch takes its trunk's readers.
            with sequential_reads(), decision_reads():
                row = await store.code_repo_row(cfg.org, cfg.namespace)
                held = (row or {}).get("inherits_trunk_access", inheritance.UNDECIDED)
                if not (row and row.get("active")) or int(held) != inheritance.UNDECIDED:
                    return 0
                # Decided on the rows as they read now, not on the snapshot: a branch
                # restricted, or given a stricter join rule, since it was read gets no.
                branch = await _access(cfg, str(row.get("classification") or ""), ch)
                # The trunk's registry row is read under its claim, as an access change
                # reads it: an opening that stopped after the directory row leaves the
                # registry row alone restricted, which the pass's copy may not hold.
                registered = await _registered(trunk, ch)
                if branch is None or registered is None:
                    return 0
                trunk_access = await _access(trunk, registered, ch)
                if trunk_access is None:
                    return 0
                decided = inheritance.decided_value(branch, trunk_access)
                value = inheritance.YES if decided else inheritance.NO
                # To its end within the claims: a write cut off can still land, so it
                # keeps the claims until it ended or leaves them to expire, and no
                # restriction of the trunk reads the branch undecided beside it.
                try:
                    wrote = await to_its_end_within_claims(
                        store.decide_inheritance(row, value),
                        name=f"code.repo.inheritance_decide {cfg.namespace}",
                    )
                except asyncio.CancelledError as e:
                    mark_write_in_flight(e)
                    raise
                if not wrote:
                    return 0
    except GrantBusyError:
        return 0
    except BackendUnavailableError as e:
        if not e.extra.get("outcome_unknown"):
            raise
        log.warning(
            "branch inheritance: the decision of %s/%s was cut off at its write and may "
            "be in force",
            log_value(cfg.org),
            log_value(cfg.namespace),
        )
        return 0
    await audit.emit(
        "code.repo.inheritance_decided",
        org=cfg.org,
        namespace=cfg.namespace,
        actor=ACTOR,
        subject={"inherits_trunk_access": decided},
    )
    return 1


async def _registered(trunk: RepoConfig, ch: Any | None) -> str | None:
    """The classification `trunk`'s registry row gives it, read as an access change reads
    that row (`repo_registry.live_row`): the active row's, or with none an operator
    entry's own, whose configuration then stands. None for a trunk that reads as no
    repository, which that read refuses as NOT_A_REPO: an entry added from the page whose
    row is gone or inactive, or an operator entry whose namespace holds a page row."""
    try:
        row = await repo_registry.live_row(trunk, ch)
    except ValidationError as e:
        if e.extra.get("code") != "NOT_A_REPO":
            raise
        return None
    return str(trunk.classification if row is None else row.get("classification") or "")


async def _access(
    cfg: RepoConfig, classification: str, ch: Any | None
) -> inheritance.BranchAccess | None:
    """`cfg`'s classification and join rule as its directory row reads now, restricted
    where `classification` or the row is; None while that row is no code namespace's."""
    row = await namespace_row(cfg.org, cfg.namespace, ch=ch)
    if not row or row.get("kind") != CODE_KIND:
        return None
    restricted = nc.RESTRICTED in (classification, row.get("classification"))
    return inheritance.BranchAccess(
        field=None,
        classification=nc.RESTRICTED if restricted else nc.STANDARD,
        join_policy=effective_join_policy(row),
        configured=False,
    )
