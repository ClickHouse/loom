"""The `knowledge_source_probes` worker: probes each document source whose last turn
failed or whose upstream API is turned off, on the one probe schedule
(LOOM_SOURCE_PROBE_INTERVAL_SECONDS, which the live operations' probes share), and keeps
what it found as the source's `probe` (`source_probe_state`).

Only a source whose credential Loom holds is probed: one shown to its whole namespace,
with a stored credential (`domain.served`). A connected source's check needs its owner,
and crawl, mirrored and worker sources read with their owner's or their worker's
credential, so none of those is probed. Neither is a source a governance block holds, one
its admin paused (it is probed again once resumed), one of an inactive namespace, one
of an org that takes no work on this cell, nor one whose status waits for a person (a
refused or revoked credential) or for its budget (`rate_limited`).

A pass reads the active sources and the status, block, probe record and Slack config copy
of their sync states, then probes the due ones, the oldest record first, at most
`PROBES_PER_PASS` of them, `PROBES_AT_ONCE` at a time, and starts none after
`PROBE_STARTS_S`. ClickHouse reads each state's whole `detail` to answer those members, so
a pass reads them only once a source can be due: its cursor keeps the oldest record among
the candidates it read (one whose probe started at the time that probe ended, whether it
wrote a record, met the source's turn holding the lease or met an error of Loom's own), or
the pass's end when that is earlier or it found none, so a record dated ahead of this
replica's clock never holds the read back; the next read waits until that time is due
(`is_due`). A due source a pass did not start keeps its record, so the next pass reads
again. A source that fails meanwhile is found by that read, about an interval later at
most.

Each probe holds the source's turn lease, so it never runs beside the source's own turn (a
turn running is left alone), draws on the source's own upstream budget
(`source_draw.sync_scope`) and ends within LOOM_SOURCE_PROBE_TIMEOUT_S. Its record is
written under the sources lease over the state read again (`sources.edit_sync_detail`),
and only while the status is still one the probes visit and the record read again is
still due, so of two passes that overlap (a leader handover, two colours during a deploy)
only one records the source's probe of an interval. A probe the budget refused or the
upstream throttled, or whose budget store did not answer, records `skipped`, which says
nothing of whether the upstream works and leaves the failure count. A recording source's
probe records `failed` with the reason `unknown_user` when the store answers but does not
know a person the source reads, `credential_refused` when an account scope's credential
cannot list the account's users, and `unreachable` when the account has more active users
than the source may read; a check answers each of the three unreachable.

A passing probe of a source whose upstream API was turned off clears that status in the
same write (`domain.clear_disabled`) and records a sync request (`sources.release_request`),
so the next pass syncs the source; a passing probe of a failed source records itself
alone, since the sync pass retries a failed source anyway. A probe that meets the API
still off records `failed` with the reason `upstream_disabled`.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import Any, Final, NamedTuple

from server.clients import _vendor, upstream_draw
from server.core import leases, org_registry, upstream_budget
from server.core.background import bounded_gather
from server.core.datetimes import parse_iso_aware, utc_now
from server.knowledge.app import source_draw, source_probes
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import sources as domain
from server.knowledge.domain.source_probe_state import (
    PROBED_STATUSES,
    ProbeStatus,
    as_detail,
    is_due,
    next_record,
    record_of,
    recorded_at,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as store
from server.settings import settings
from server.workers import pass_context
from server.workers.status import set_worker_identity

log = logging.getLogger(__name__)

WORKER: Final = "knowledge_source_probes"
# not a setting: the due sources one pass probes at most, the oldest record first
PROBES_PER_PASS: Final = 200
# not a setting: the probes one pass runs at once
PROBES_AT_ONCE: Final = 8
# not a setting: no probe starts later than this into a pass
PROBE_STARTS_S: Final = 45.0
# The record time of a source never probed, which goes first.
_NEVER: Final = datetime.min.replace(tzinfo=UTC)
# The pass cursor's key: the time the next pass reads the candidates again once it is due.
_READ_FROM: Final = "read_from"


class Candidate(NamedTuple):
    """A source the probes visit, when its last probe was recorded (`_NEVER` for none),
    and the members of its sync state the candidate read answered."""

    recorded_at: datetime
    source: KnowledgeSource
    state: dict[str, Any]


@dataclass
class ProbePass:
    """What one pass did: the due sources it found, the probes it ran, how many of them
    failed (or timed out) and how many sent nothing, the due sources it left for the next
    pass, and each error of Loom's own."""

    planned: int = 0
    probed: int = 0
    failed: int = 0
    skipped: int = 0
    left: int = 0
    errors: list[str] = field(default_factory=list)


async def run_once() -> ProbePass:
    """One pass: the due sources, then their probes; nothing before a source can be due."""
    set_worker_identity(WORKER)
    result = ProbePass()
    now = utc_now()
    # Read on each pass, so an override takes effect at the next one.
    interval = settings.source_probe_interval_seconds
    if not is_due(parse_iso_aware(pass_context.resume_key(_READ_FROM)), now, interval):
        return result
    refused = await org_registry.work_refused()
    if refused is None:  # a shut cell gate takes none
        return result
    candidates = await _candidates(refused)
    # Sorted oldest first, so the due ones lead.
    due = [c for c in candidates if is_due(c.recorded_at, now, interval)]
    started = due[:PROBES_PER_PASS]
    result.planned, result.left = len(due), len(due) - len(started)
    # Read once a pass; the pass deadline counts the setting's ceiling instead
    # (`workers.source_probes.MAX_PASS_S`).
    limit = float(settings.source_probe_timeout_s)
    stop_at = time.monotonic() + PROBE_STARTS_S
    ended = await bounded_gather(
        PROBES_AT_ONCE,
        (_probe_one(c, interval, limit, stop_at, result) for c in started),
    )
    # Each candidate's record as it stands now: a probe's new one, else the one read. The
    # pass's end, no earlier than any probe's, caps a record dated ahead of this clock.
    records = [c.recorded_at if end is None else end for c, end in zip(started, ended, strict=True)]
    records += [c.recorded_at for c in candidates[len(started) :]]
    pass_context.set_cursor_key(_READ_FROM, min([*records, utc_now()]).isoformat())
    return result


async def _candidates(refused: Sequence[str]) -> list[Candidate]:
    """Each source the probes visit, the oldest record first: a served source of an
    active namespace, in an org that takes work, that its admin has not paused, whose status
    the probes visit and which no block holds."""
    found = [
        s
        for s in await store.all_active_sources()
        if org_registry.takes_work(s.org, refused) and domain.served(s) and not s.paused
    ]
    inactive = await store.inactive_namespaces(sorted({(s.org, s.namespace) for s in found}))
    keyed = {(s.org, s.namespace, s.name): s for s in found if (s.org, s.namespace) not in inactive}
    states = await store.read_probe_states(
        {key: s.source_id for key, s in keyed.items()}, PROBED_STATUSES
    )
    visited = (
        Candidate(recorded_at(record_of(state.get("probe"))) or _NEVER, keyed[key], state)
        for key, state in states.items()
        if _visited(state)
    )
    return sorted(visited, key=lambda c: c.recorded_at)


def _visited(detail: dict[str, Any]) -> bool:
    """Whether the probes visit a source whose sync state is `detail`."""
    return detail.get("status") in PROBED_STATUSES and not detail.get("blocked")


async def _probe_one(
    c: Candidate, interval: float, limit: float, stop_at: float, result: ProbePass
) -> datetime | None:
    """Probe `c`, within `limit` seconds, unless the pass is past its last start: when
    the attempt ended, which dates the source for the pass cursor whether it wrote a
    record, met the source's turn holding the lease or met an error of Loom's own, so none
    of those has the candidates read again before an interval; None when it started
    nothing. An error of Loom's own is counted, never recorded as the upstream's
    failure."""
    if time.monotonic() >= stop_at:
        result.left += 1
        return None
    pass_context.check_stop()
    src = c.source
    set_worker_identity(WORKER, org=src.org, namespace=src.namespace)
    try:
        status = await _probe_source(c, interval, limit)
    except Exception as e:  # noqa: BLE001 — one source's probe must not stop the pass; it is reported, and nothing is written for it
        pass_context.note_failure(e, "scheduled probe")
        result.errors.append(f"{src.org}/{src.source_id}: {type(e).__name__}")
        status = None
    if status is not None:
        result.probed += 1
        result.failed += status in ("failed", "timeout")
        result.skipped += status == "skipped"
    return utc_now()


async def _probe_source(c: Candidate, interval: float, limit: float) -> ProbeStatus | None:
    """Probe `c` under its turn lease and record the outcome: how the probe ended; None
    when the source's own turn holds the lease, whose state write is newer. The write
    reads the whole state again and writes it back, a version row carrying all of it: the
    probe's one read of that state."""
    src = c.source
    async with AsyncExitStack() as held:
        try:
            await held.enter_async_context(
                leases.cluster_lease(
                    domain.turn_lease_name(src.org, src.namespace, src.name),
                    ttl_s=domain.TURN_LEASE_TTL_S,
                )
            )
        except leases.LeaseBusy:
            return None
        status, reason = await _run_probe(c, limit)
        record = partial(_apply, status=status, reason=reason, now=utc_now(), interval=interval)
        await source_ops.edit_sync_detail(src, record)
    log.info("scheduled probe %s/%s: %s %s", src.org, src.source_id, status, reason)
    return status


async def _run_probe(c: Candidate, limit: float) -> tuple[ProbeStatus, str]:
    """How the kind's probe of `c`, bounded by `limit` seconds, ended, with its reason
    code. Its config comes from the members the candidate read answered."""
    src = c.source
    if src.kind not in source_probes.PROBES:
        return "unconfigured", "kind_unsupported"
    credential = source_ops.credential_of(src, warn=False)
    if not credential:
        # Fail closed: a credential that no longer opens is never probed as "no auth".
        return "failed", "credential_invalid"
    with (
        _vendor.watching(),
        source_draw.sync_scope(src, principal="probe", deadline=time.monotonic() + limit) as draws,
    ):
        try:
            found = await source_probes.probe(
                src.kind,
                await source_ops.probe_config(src, c.state),
                credential,
                items=source_probes.sample(src.items, src.kind),
                private=domain.private_slack(src),
                limit_s=limit,
            )
        except (
            source_probes.CredentialRefused,
            source_probes.SourceUnreachable,
            upstream_draw.BudgetDenied,
            upstream_budget.Unavailable,
        ) as e:
            return _ended(e, draws)
        if _vendor.disabled() is not None:
            # A kind's handler took the answer as an item's own.
            return "failed", "upstream_disabled"
        if draws.unavailable:
            return "skipped", "budget_unavailable"  # a per-item handler swallowed it
    if source_probes.unknown_user_refusal(found) is not None:
        # The store answered, but not for a person the source reads: a check answers it
        # unreachable and releases nothing.
        return "failed", "unknown_user"
    if source_probes.users_scope_refusal(found) is not None:
        return "failed", "credential_refused"  # it cannot list the account's users
    if source_probes.too_many_users_refusal(found) is not None:
        # An account over the user bound: a check answers it unreachable, a turn reads
        # nothing.
        return "failed", "unreachable"
    return "ok", ""


def _ended(e: Exception, draws: upstream_draw.DrawScope) -> tuple[ProbeStatus, str]:
    """How a probe that raised `e` ended. An answer that the API is turned off comes
    first; then a budget store that did not answer and a budget refusal, which reach the
    probe wrapped in the client's own error; then a timeout and a refused credential. A
    pause the scope holds explains what is left: a budget refusal whose cause the probe
    dropped, or the upstream's own throttle."""
    if _vendor.disabled() is not None:
        return "failed", "upstream_disabled"
    if draws.unavailable or isinstance(e, upstream_budget.Unavailable):
        return "skipped", "budget_unavailable"
    if upstream_draw.denial(e) is not None:
        return "skipped", "rate_limited"
    if isinstance(e, source_probes.SourceTimedOut):
        return "timeout", "timeout"
    if isinstance(e, source_probes.CredentialRefused):
        return "failed", "credential_refused"
    if draws.paused_until is not None:
        return "skipped", "rate_limited"
    return "failed", "unreachable"


def _apply(
    detail: dict[str, Any], *, status: ProbeStatus, reason: str, now: datetime, interval: float
) -> bool:
    """Record the probe in the sync state `detail` read again under the sources lease:
    whether anything changed. Nothing when a turn ended the failure since the pass read
    it, or when another pass recorded a probe of the source within the interval, so two
    passes that overlap count one failure."""
    if not _visited(detail):
        return False
    last = record_of(detail.get("probe"))
    if not is_due(recorded_at(last), now, interval):
        return False
    detail["probe"] = as_detail(
        next_record(last, status, reason, now, detail.get(domain.LAST_OK_AT))
    )
    if status == "ok" and domain.clear_disabled(detail):
        # A request already waiting stands; otherwise a plain one.
        detail.update(source_ops.release_request(detail))
    return True
