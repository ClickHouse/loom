"""Probe each approved operation of a ready live source with its golden parameters every
`source_probe_interval_seconds`, then run each live source's checklist again every
`live_registration_recheck_s`, the longest unchecked first. Gauges count the live sources
that do not serve (refused, or past their check's age), those held for their environment
tier, and the operations whose last probe failed. A live source held for its tier
(`registration_tiers.held`) is not probed, checked or counted among the others: the
pass's reads leave it out (`sources.TIER_SERVES`), so held sources never fill a page.

The probes run first, so slow re-checks never keep a pass from them. A pass starts at most
`PROBES_PER_PASS`, the longest unprobed first, at most `PROBES_AT_ONCE` registrations at
once and one operation of a registration at a time, and none after `PROBE_STARTS_S`; each
ends within `PROBE_RUN_S`, so the probes end well inside the pass. A probe with an outcome
is stored on the operation's row (`cards.write_probe`), and the operations of a
registration whose probe the pass stored failing are named in one notice to its owners,
which the inbox keeps one a day, so a notice a stop or a failed read lost goes out with a
later pass. An outcome that says nothing of the operation (a rate limit, an open breaker)
writes nothing, and the next pass probes it again.

A re-check starts only while the pass has `RECHECK_NEEDS_S` left before its deadline, and
holds a per-registration claim sized from the checklist's bound, so a slow target ends its
own re-check, never the pass; the registrations left over lead the next pass. Under
`enforce` with the implicit listing on, a pass probes and checks nothing while the process
has not read the approved live hosts (`egress_hosts.unread`), as `sources.recheck` refuses
then.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from typing import Any, Final

from server.core import leases, org_registry
from server.core.background import bounded_gather
from server.core.datetimes import naive_utc_now_ms
from server.live.app import (
    broker,
    cards,
    egress_hosts,
    engines,
    notices,
    registration_tiers,
    registrations,
)
from server.live.app import sources as sources_app
from server.live.domain import probes
from server.live.domain.model import LegResult, SourceRow
from server.live.store import sources, specs
from server.live.store.specs import DueOp
from server.observability import metrics, metrics_gauges
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

# not a setting: one re-check's claim block (the checklist's bound and its write) and spare
RECHECK_NEEDS_S: Final = sources_app.CHECKLIST_S + 20
# not a setting: a memory bound on the registrations one pass reads
_DUE_MAX: Final = 500
# not a setting: the due operations one pass starts at most, the longest unprobed first
PROBES_PER_PASS: Final = 200
# not a setting: the registrations probed at once
PROBES_AT_ONCE: Final = 4
# not a setting: no probe starts later than this into the probe phase
PROBE_STARTS_S: Final = 45.0
# not a setting: one probe's bound, or the registration's `max_execution_s` when lower, so
# the probes end inside the pass
PROBE_RUN_S: Final = 60.0
# not a setting: how long the failing-operations gauge stands after a pass, ten passes
PROBE_GAUGE_FRESH_S: Final = 600.0
_PROBE = "live operation probe"


async def run_pass() -> dict[str, int]:
    result = {"checked": 0, "refused": 0, "probed": 0, "probe_failing": 0, "probes_left": 0}
    if egress_hosts.unread():
        return result
    refused_orgs = await org_registry.work_refused()
    if refused_orgs is None:  # a shut cell gate: nothing may be taken
        return result
    tier = settings.environment_tier
    due = await sources.due_for_check(
        settings.live_registration_recheck_s,
        deployment_tier=tier,
        refused=refused_orgs,
        limit=_DUE_MAX,
    )
    refused, stale, tier_held = await sources.unsafe_counts(
        settings.live_registration_check_max_age_s, deployment_tier=tier
    )
    metrics.set_live_registrations_unsafe(refused + stale)
    metrics.set_live_registrations_tier_held(tier_held)
    with record_pass("live_registration_check") as rec:
        rec.outcome = result
        any_due = await _probe_phase(refused_orgs, result)
        for row in due:
            pass_context.check_stop()
            if pass_context.time_left() < RECHECK_NEEDS_S:
                break  # the rest lead due_for_check on the next pass
            org, ns, name = str(row["org"]), str(row["namespace"]), str(row["source_name"])
            if not org_registry.takes_work(org, refused_orgs):
                continue
            if engines.adapter(str(row["engine"])) is None:
                continue  # an engine this build does not serve: nothing is written
            pass_context.set_namespace(f"{org}/{ns}")
            try:
                # The try holds the whole claim: a block cut past its share of the TTL
                # raises ClaimExpired as it exits, which ends this registration only.
                async with leases.holding(
                    f"live.check/{org}/{ns}/{name}",
                    ttl_s=leases.claim_ttl_s(sources_app.CHECKLIST_S + 10),
                ) as held:
                    if not held:
                        continue
                    out = await sources_app.recheck(org, ns, name, notify=True)
                if out is not None:
                    result["checked"] += 1
                    result["refused"] += out["check_state"] == "refused"
            except Exception as e:  # noqa: BLE001 — one registration (a cut claim or run included) must not stop the pass
                pass_context.note_failure(e, "live registration check")
    if not due and not any_due:
        pass_context.mark_idle()
    return result


async def _probe_phase(refused_orgs: Sequence[str], result: dict[str, int]) -> bool:
    """Probe the due operations and set the failing-operations gauge: whether any was due,
    or the due ones could not be read. Raises PassStopped, bare, when the pass is stopped;
    a failed read leaves the re-checks to run."""
    try:
        # Read on each pass, so an override takes effect at the next one.
        due = await specs.probes_due(
            cards.probe_spacing_s(),
            max_age_s=settings.live_registration_check_max_age_s,
            deployment_tier=settings.environment_tier,
            refused=refused_orgs,
            limit=PROBES_PER_PASS + 1,
        )
    except Exception as e:  # noqa: BLE001 — an unread probe list must not stop the re-checks
        pass_context.note_failure(e, _PROBE)
        return True
    # The row past the page says more are due.
    result["probes_left"] = max(0, len(due) - PROBES_PER_PASS)
    groups: dict[tuple[str, str, str], list[DueOp]] = {}
    for op in due[:PROBES_PER_PASS]:  # the longest unprobed first, per registration
        groups.setdefault(op.key, []).append(op)
    stop_at = time.monotonic() + PROBE_STARTS_S
    # Never a TaskGroup: it would wrap PassStopped, a BaseException, in a group the
    # supervisor does not catch, and one probe's error would cancel the others. A pass
    # deadline still cancels every probe: a cancelled gather cancels its children.
    ended = await bounded_gather(
        PROBES_AT_ONCE,
        (
            _probe_registration(key, ops, stop_at, refused_orgs, result)
            for key, ops in groups.items()
        ),
        return_exceptions=True,
    )
    if (stopped := next((e for e in ended if isinstance(e, BaseException)), None)) is not None:
        raise stopped
    if result["probes_left"]:
        log.info("live probes: %d due operations left for the next pass", result["probes_left"])
    try:
        failing = await specs.failing_count(
            max_age_s=settings.live_registration_check_max_age_s,
            deployment_tier=settings.environment_tier,
        )
    except Exception as e:  # noqa: BLE001 — telemetry: the gauge goes stale, the re-checks run
        pass_context.note_failure(e, _PROBE)
    else:
        metrics_gauges.set_live_probe_failing_operations(failing, fresh_for=PROBE_GAUGE_FRESH_S)
    return bool(due)


async def _probe_registration(
    key: tuple[str, str, str],
    ops: Sequence[DueOp],
    stop_at: float,
    refused_orgs: Sequence[str],
    result: dict[str, int],
) -> None:
    """Probe one registration's due operations, one at a time, and name those whose probe
    it stored failing in one notice to its owners. Every Exception is caught here: what
    leaves is PassStopped."""
    org, ns, name = key
    if time.monotonic() >= stop_at:
        result["probes_left"] += len(ops)
        return
    if not org_registry.takes_work(org, refused_orgs):
        return
    try:
        row = await registrations.row(org, ns, name)
    except Exception as e:  # noqa: BLE001 — one unreadable registration must not stop the other probes
        pass_context.note_failure(e, _PROBE)
        return
    # The broker refuses a registration that does not serve, or one held for its tier
    # since the read: it is not called.
    if (
        row is None
        or row.deleted
        or registration_tiers.held(row)
        or registrations.serving_state(row, naive_utc_now_ms())[0] != "ready"
    ):
        return
    failed: list[dict[str, Any]] = []
    turned = False
    for i, op in enumerate(ops):
        if time.monotonic() >= stop_at:
            result["probes_left"] += len(ops) - i  # the next pass takes them first
            break
        pass_context.check_stop()
        if op.spec_digest != row.active_spec:
            continue  # another spec was approved since the read
        try:
            res = await _golden_call(row, op)
            if res is None:
                continue  # an approval dropped the operation since the read
            outcome = probes.probe_outcome(res)
            if outcome is None:
                continue  # no outcome: nothing is written, and the next pass probes it again
            changed = await cards.write_probe(row, op, outcome, at=naive_utc_now_ms())
        except Exception as e:  # noqa: BLE001 — one operation's probe must not stop the pass
            pass_context.note_failure(e, _PROBE)
            continue
        result["probed"] += 1
        if outcome.state == "failing":
            result["probe_failing"] += 1
            # None: nothing was written (another replica probed it, or the registration or
            # its row no longer serves).
            if changed is not None:
                failed.append({"operation": op.operation.id, "reason": outcome.reason})
                turned = turned or changed
    if not failed:
        return
    try:
        # One notice for every operation this pass stored failing, sent on each such pass:
        # the inbox keeps one a day, so one a stop or a failed read lost goes out later.
        await notices.notify_owner(
            row, kind="probe_failing", subject={"operations": failed}, turned=turned
        )
    except Exception as e:  # noqa: BLE001 — a lost notice must not stop the pass
        pass_context.note_failure(e, _PROBE)


async def _golden_call(row: SourceRow, op: DueOp) -> LegResult | None:
    """`op`'s call with its golden parameters on the registration `row`, bounded by the
    lower of its `max_execution_s` and `PROBE_RUN_S`; None when an approval dropped the
    operation since the read, which `run_service` raises as a bare LookupError."""
    try:
        return await broker.run_service(
            row.org,
            row.namespace,
            row.source_name,
            op.operation.id,
            op.operation.golden_params,
            time.monotonic() + min(row.limits.max_execution_s, PROBE_RUN_S),
        )
    except LookupError as e:
        if type(e) is not LookupError:
            raise  # a KeyError or an IndexError is a fault
        return None
