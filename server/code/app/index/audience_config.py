"""The operator entries' audience grants, applied once per configuration change.

An operator entry that sets `audience_grants` owns its repository's value. Each process
applies its entries once, at the first registry read, under a fleet lease: an entry is
written only when this deployment's `config_generation` is newer than the one stored,
and an equal generation with another value applies only what both allow (and is
reported as drift, since a configuration changed without a new generation). Before the
write the change is audited once, under an id that stays the same on a retry, and the
write is journalled under the configuration's generation, so a restore that lacks it
reports it as made again by the configuration. The reader narrows the stored value by this
process's entry at once, so a narrowing never waits for this step.
docs/features/code-index/repositories.md.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from typing import Final

from server.auth.grant_claims import account_change
from server.code.domain.audience import Decision, Local, config_decision, entry_digest
from server.code.domain.index import repos
from server.code.domain.index.repos import RepoConfig
from server.code.store.index import code_repo_audience as store
from server.core import governance_journal, grant_cache, leases, readiness
from server.core.ch import query_tag
from server.core.logging_config import log_value, request_id_var
from server.observability import audit
from server.observability.metrics import record_code_audience_config
from server.settings import settings

log = logging.getLogger(__name__)

LEASE: Final = "code_repo_audience_config"
ACTOR: Final = "config:code_repos"
EVENT: Final = "code.repo.audience_grants"
LEASE_TTL_S: Final = 30  # not a setting: the lease only has to outlive one apply pass

# The operator configuration changes only at a restart: once every entry is decided,
# this process has nothing left to apply.
_done = False
# (org, namespace) -> label of each entry whose configuration differs from the stored one
# at the same generation, for readiness and health.
_drift: dict[tuple[str, str], str] = {}


def operator_entries() -> list[RepoConfig]:
    """The operator entries, each deciding its repository's audience grants: one that
    sets `audience_grants` owns them, one that leaves it out hands them back."""
    return [c for c in repos.config_entries() if c.source == "config"]


def owning_entries() -> list[RepoConfig]:
    """The operator entries that set `audience_grants`, and so own the value."""
    return [c for c in operator_entries() if c.audience_grants is not None]


def change_id(decision: Decision) -> str:
    """The id of one configuration change: the same for every replica and retry that
    applies it, another for each change."""
    text = f"{decision.generation}:{decision.digest}:{list(decision.write or ())}"
    return hashlib.sha256(text.encode()).hexdigest()


async def apply_once() -> None:
    """Apply this process's operator entries' audience grants under the fleet lease, once
    every entry is decided. Never raises: what is not applied is tried again at the next
    registry read."""
    global _done
    if _done:
        return
    with query_tag("code.repo_audience_config"):
        try:
            async with leases.cluster_lease(LEASE, ttl_s=LEASE_TTL_S, wait_s=0):
                _done = await _apply_all()
        except leases.LeaseBusy:
            record_code_audience_config("leasebusy")
        except leases.LeaseUnavailable:
            record_code_audience_config("leaseunavailable")
        except leases.LeaseLost:
            record_code_audience_config("leaselost")
        except Exception as e:  # noqa: BLE001 — the refresher's other steps must still run; the reader narrows at once
            log.warning("repository audience configuration not applied: %s", type(e).__name__)
            record_code_audience_config("error")


async def _apply_all() -> bool:
    """Decide every operator entry against the stored rows; True when each one was."""
    generation = int(settings.config_generation)
    configured = repos.configured_audience_grants()
    by_org: dict[str, list[RepoConfig]] = {}
    for entry in operator_entries():
        by_org.setdefault(entry.org, []).append(entry)
    decided = True
    written = 0
    for org, entries in by_org.items():
        stored = await store.read_many(org, [e.namespace for e in entries])
        for entry in entries:
            local = local_value(entry, generation, configured)
            held = stored.get(entry.namespace)
            d = config_decision(local, store.stored(held) if held else None)
            _note_drift(entry, d)
            if d.write is None:
                continue
            try:
                written += await _apply(entry, local)
            except Exception as e:  # noqa: BLE001 — one entry's failure leaves the rest to apply
                decided = False
                record_code_audience_config("error")
                log.warning(
                    "audience grants of %s not applied: %s",
                    log_value(entry.label),
                    type(e).__name__,
                )
    if not written:
        record_code_audience_config("nothing")
    return decided


def local_value(
    entry: RepoConfig,
    generation: int,
    configured: Mapping[tuple[str, str], tuple[str, ...] | None],
) -> Local:
    """`entry`'s value as this process serves it at `generation`, with the digest of the
    value its configuration sets (`configured`, from `repos.configured_audience_grants()`):
    a registry restriction that drops `public` from the list is no configuration change,
    so it never reads as drift. What this step decides and `loom doctor` grades."""
    key = (entry.org, entry.namespace)
    digest = entry_digest(*key, configured.get(key, entry.audience_grants))
    return Local(entry.audience_grants, generation, digest)


def _note_drift(entry: RepoConfig, d: Decision) -> None:
    key = (entry.org, entry.namespace)
    if d.drift:
        if key not in _drift:
            record_code_audience_config("drift")
            log.warning(
                "audience grants of %s differ from the stored ones at the same configuration "
                "generation; raise config_generation and roll out",
                log_value(entry.label),
            )
        _drift[key] = entry.label
    else:
        _drift.pop(key, None)


async def _apply(entry: RepoConfig, local: Local) -> int:
    """1 once `entry`'s decision is written, 0 when the row read again under the claim
    needs nothing. The audit row comes first, once per change: a crash between the two
    leaves the record, and the retry writes the row under the same change id. A row that
    keeps its grants and source only takes the newer generation: no audit row, and the
    journal records nothing for an unchanged list."""
    org, namespace = entry.org, entry.namespace
    async with account_change(org, namespace):
        held = await store.read_one(org, namespace)
        was = store.stored(held) if held else None
        d = config_decision(local, was)
        if d.write is None:
            return 0
        old = list(was.grants) if was else []
        changed = was is None or (was.grants, was.source) != (d.write, d.source)
        change = change_id(d)
        if changed and not await store.change_audited(org, namespace, EVENT, change):
            await audit.emit_strict(
                EVENT,
                org=org,
                namespace=namespace,
                actor=ACTOR,
                subject={
                    "from": old,
                    "to": list(d.write),
                    "source": "config",
                    "generation": d.generation,
                    "digest": d.digest,
                    "change": change,
                },
            )
        row = store.new_row(
            org, namespace, d.write, source=d.source, generation=d.generation, digest=d.digest
        )
        token = request_id_var.set(f"code_repo_audience:{org}:{namespace}:{change}")
        try:
            with governance_journal.configuration(ACTOR, d.generation):
                await store.write(row, held=held)
        finally:
            request_id_var.reset(token)
    log.info(
        "audience grants of %s set by the deployment configuration at generation %d",
        log_value(entry.label),
        d.generation,
    )
    if changed:
        await grant_cache.changed(org, kind=grant_cache.CODE_AUDIENCE)
    record_code_audience_config("applied")
    return 1


def drift() -> list[str]:
    """The entries whose configuration differs from the stored value at the same
    generation, as this process last decided them."""
    return sorted(_drift.values())


def readiness_check() -> readiness.CheckResult:
    """Reported, not required: an entry whose `audience_grants` cannot be used, which is
    served with none or not at all, and a configuration changed without a new generation
    serve narrower than the operator meant, never wider. `/v1/health/ready` answers anyone,
    so the reason counts no entry: the entries of every org; the log and `loom doctor`
    name them."""
    if repos.audience_error_count():
        return readiness.result(
            False,
            "code repo audience grants: one or more entries have audience_grants that cannot "
            "be used; an entry that is served is served with none (see the log)",
        )
    return readiness.result(
        not _drift,
        "configuration changed without a new generation for one or more repositories; "
        "raise configGeneration (LOOM_CONFIG_GENERATION) and roll out",
    )


def reset_for_tests() -> None:
    global _done
    _done = False
    _drift.clear()


__all__: list[str] = [
    "ACTOR",
    "EVENT",
    "LEASE",
    "apply_once",
    "change_id",
    "drift",
    "local_value",
    "operator_entries",
    "owning_entries",
    "readiness_check",
]
