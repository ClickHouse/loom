"""`knowledge.source.list_org`: every source of an org, a page at a time, for an org admin,
in the namespaces the caller's org-wide scope reads (`context.resolve_org_scope`), so a
mirror and a restricted namespace the caller holds no grant on are on no page.

A synced page reads the registry, then the page's sync states, the budgets of its sources
and its admin checks at once; its states, last syncs and bounds are
`sync_health.health_rows`', the rule a read's coverage and the catalogue card judge by,
and a row names the container past that bound longest as the namespace's list names it
(`sources.lagging_container`). A row of a namespace the caller administers also shows its
upstream budget, as its rate (`sync_health.rate_view`) and as a `paused` state while the
budget's pause runs, which coverage and the card do not read; a connected source's budget,
its owner's account connection's, shows on no row. A live page is the org's `broker.leg_states`, the
registrations with a leg in the last day or a breaker change in the last week, kept to the
registrations that stand (`registrations.rows`), the scope and the active namespaces, and
paged in memory: live registrations are bounded per org. A duplicates page is the
registrations of each upstream tenant that more than one registration holding its own
credential reads in the active namespaces the scope admits (`source_covering.duplicates`,
kept to those namespaces before a tenant is judged), paged in memory the same way; each row
names the other registrations of its tenant in those namespaces, and a registration
outside them is neither named nor counted. A budget read that fails reads
null, with a degraded note when a row of the page would have shown a rate; a live read
that fails reads empty with a degraded note. Neither fails the page; a failed state read
fails it, since no state can be shown without it. A synced row also answers what the
same source's `knowledge.source.list` entry answers the caller of its listings: the
first and last complete listing, the current listing's progress and the last good
passes, read only for the rows a page keeps, with one `source_passes.coverage` read per
namespace of them; pass records that cannot be read leave the rate and the passes out,
noted `passes_unread`.

A synced call may filter by `kinds`, which the registry read applies, and by `states`,
which each row's state decides: a filtered page reads at most `SCAN_PAGES` pages of
sources, so it may hold fewer rows than its size, or none, with `next` set. The first
synced page also answers the totals of every page in the scope, filters aside, in one read
beside the page's; the rows need nothing from it, so a totals read that fails reads null
with a degraded note and fails nothing.

The cursor is bound to (op, org, rows) under the server's MAC, and to the filters when one
is set, and the scope filter runs on every page, so a cursor shows nothing the caller's
scope does not. An unfiltered cursor binds what a build without the filters bound.
Each page also names the sync turns each pod that runs them runs at once
(`sync_concurrency`), as the answering replica reads the setting.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any, cast

from server.auth import authz, context
from server.core import ch
from server.core.background import bounded_gather, gather_or_cancel
from server.core.cursors import decode_bound_key, encode_bound_key
from server.core.datetimes import utc_now
from server.core.error_summary import error_summary
from server.core.errors import AuthInsufficientError
from server.core.read_envelope import NextCall
from server.knowledge.api.models_source_health import (
    CopiesRead,
    OrgDuplicateOther,
    OrgDuplicateRow,
    OrgLiveRow,
    OrgSourceRow,
    OrgSourceTotals,
    SourceListOrgInput,
    SourceListOrgOutput,
)
from server.knowledge.app import source_covering, source_passes, sources, sync_health
from server.knowledge.domain import sources as domain
from server.knowledge.domain.sync_health import success_age_s
from server.knowledge.store import sources as store
from server.live.app import broker, registrations
from server.live.app.broker import LiveLegState
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

_OP = "knowledge.source.list_org"
# The position before the first row.
_START = ("", "")
# Pages of sources a call filtered by state reads at most, so a rare state costs more
# calls rather than a longer one.
SCAN_PAGES = 2  # not a setting: bounds a filtered call's reads
COVERAGE_READS = 8  # not a setting: namespaces' pass records a page reads at once
# A page's rows and the (namespace, name) the next page starts after, when more follow.
_Page = tuple[SourceListOrgOutput, tuple[str, str] | None]
# What a synced page reads at once: its sync states, its budgets (the error when unread),
# then whether the caller administers each of its namespaces.
_PageReads = tuple[
    dict[tuple[str, str], dict[str, str]],
    dict[str, sync_health.RateState] | Exception,
    *tuple[bool, ...],
]


@dataclass(frozen=True)
class _Kept:
    """A source a page keeps: its sync-state detail, the sync block as the caller is shown
    it, and its row before its listings are read."""

    src: domain.KnowledgeSource
    detail: dict[str, Any]
    sync: dict[str, Any]
    row: OrgSourceRow


async def handle_knowledge_source_list_org(input: SourceListOrgInput) -> SourceListOrgOutput:
    ch.set_query_tag(_OP)
    auth = context.current_auth()
    # The op skips the namespace gate: this check is its one org-wide guard, and it refuses a
    # token of org `*` or of another org, one with per-namespace roles and a delegated one,
    # whatever its flat roles.
    if auth is not None and not authz.org_reach(auth, input.org):
        raise AuthInsufficientError(
            "an org admin lists every source of the org; a namespace admin lists one "
            "namespace's sources"
        )
    scope = await context.resolve_org_scope(input.org)
    if not scope.accessible:
        return SourceListOrgOutput()
    bound = (_OP, input.org, input.rows, *_filters(input))
    after = _START
    if input.cursor:
        namespace, name = json.loads(decode_bound_key(input.cursor, bound))
        after = (str(namespace), str(name))
    if input.rows == "live":
        out, last = await _live_page(input.org, scope, after, input.page_size)
    elif input.rows == "duplicates":
        out, last = await _duplicates_page(input.org, scope, after, input.page_size)
    elif input.cursor:
        out, last = await _synced_page(input, scope, after)
    else:
        # The first page's totals are read beside it, under the same scope.
        (out, last), totals = cast(
            tuple[_Page, OrgSourceTotals | None],
            await gather_or_cancel(_synced_page(input, scope, after), _totals(input.org, scope)),
        )
        out.totals = totals
    # The value in force on this replica, which adopts an override within a refresh.
    out.sync_concurrency = int(settings.knowledge_source_sync_concurrency)
    if last is not None:
        cursor = encode_bound_key(bound, json.dumps(list(last)))
        out.next = NextCall(
            op=_OP, arguments={**input.model_dump(exclude_none=True), "cursor": cursor}
        )
    return out


def _filters(input: SourceListOrgInput) -> tuple[str, ...]:
    """What a cursor binds of the filters: none when neither is set, so an unfiltered
    cursor reads back on a build without them; else each as its sorted distinct values."""
    if not (input.states or input.kinds):
        return ()
    return tuple(json.dumps(sorted(set(f or ()))) for f in (input.states, input.kinds))


async def _totals(org: str, scope: context.OrgScopeFilter) -> OrgSourceTotals | None:
    """The totals of every page in `scope`, or None noted `totals_unread`."""
    try:
        totals = await store.org_sources_totals(org, scope)
    except Exception as e:  # noqa: BLE001 — the totals must not fail the page; they read null
        log.info("%s: totals unread: %s", _OP, error_summary(e))
        degradations.partial(_OP, "totals_unread", type(e).__name__)
        return None
    return OrgSourceTotals(sources=totals.sources, failing=totals.failing)


async def _synced_page(
    input: SourceListOrgInput, scope: context.OrgScopeFilter, after: tuple[str, str]
) -> _Page:
    """`page_size` rows at most past `after`, of the input's kinds and states, with their
    listings read once for the whole page (`_listed`)."""
    kept, last = await _scanned(input, scope, after)
    return SourceListOrgOutput(sources=await _listed(input.org, kept)), last


async def _scanned(
    input: SourceListOrgInput, scope: context.OrgScopeFilter, after: tuple[str, str]
) -> tuple[list[_Kept], tuple[str, str] | None]:
    """The rows a page keeps, `page_size` at most past `after`, before their listings are
    read, and where the next page starts. A page filtered by state reads on while it is
    short, `SCAN_PAGES` pages of sources at most; the next starts after the last source it
    read, kept or not, or after the last row kept once the page is full."""
    size, wanted = input.page_size, set(input.states or ())
    kept: list[_Kept] = []
    for _ in range(SCAN_PAGES if wanted else 1):
        found = await store.org_sources_page(
            input.org, scope, after, limit=size + 1, kinds=input.kinds
        )
        batch = found[:size]
        if not batch:
            return kept, None
        more, end = len(found) > size, (batch[-1].namespace, batch[-1].name)
        # A row past the page's room is judged again by the next page, which starts at it.
        kept += (await _judged(input.org, batch, wanted))[: size - len(kept)]
        if len(kept) == size:
            last = (kept[-1].src.namespace, kept[-1].src.name)
            return kept, (last if more or last != end else None)
        if not more:
            return kept, None
        after = end
    return kept, after


async def _judged(
    org: str, rows: list[domain.KnowledgeSource], wanted: Collection[str]
) -> list[_Kept]:
    """The rows of `rows` in a state of `wanted` (any state when it is empty), in order,
    from one read of their sync states and one of their budgets, beside their namespaces'
    admin checks, before their listings are read."""
    spaces = sorted({s.namespace for s in rows})
    # A connected source's budget is its owner's account connection's: none is read or shown.
    rated = {s.source_id for s in rows if s.credential_mode != "connected"}
    # A failed state read fails the call, and stops the others: none outlives the answer.
    states, rates, *checks = cast(
        _PageReads,
        await gather_or_cancel(
            store.read_states_of(org, {(s.namespace, s.name): s.source_id for s in rows}),
            _budgets(org, [s for s in rows if s.source_id in rated]),
            *(authz.row_in_scope(org, ns, Role.ADMIN, hides_answer=False) for ns in spaces),
        ),
    )
    admin = dict(zip(spaces, checks, strict=True))
    # A budget shows to the namespace's admins alone, as the row's rate and as the pause its
    # state reads; any other row reads the state a read's coverage and the card show. The
    # budgets were read beside the admin checks, so another row's budget is dropped here.
    shown = {s.source_id for s in rows if s.source_id in rated and admin[s.namespace]}
    if isinstance(rates, Exception):
        log.info("%s: upstream budgets unread: %s", _OP, error_summary(rates))
        # Noted only when a row of the page would have shown its rate.
        if shown:
            degradations.partial(_OP, "rate_unread", type(rates).__name__)
        shown, rates = set(), {}
    budgets = {i: r for i, r in rates.items() if i in shown}
    now = utc_now()
    details = {
        s.source_id: domain.json_object(states.get((s.namespace, s.name), {}).get("detail", ""))
        for s in rows
    }
    health = sync_health.health_of_details(
        rows, details, {i: r.paused_until for i, r in budgets.items()}, now
    )
    kept: list[_Kept] = []
    for s in rows:
        h = health[s.source_id]
        if wanted and h.state not in wanted:
            continue
        sync = domain.sync_shown_state(s, details[s.source_id])
        row = OrgSourceRow(
            namespace=s.namespace,
            name=s.name,
            kind=domain.wire_kind(s),
            state=h.state,
            last_synced_at=h.last_synced_at,
            lag_bound_s=h.lag_bound_s,
            # What the namespace's readers are shown: no error of a source they are not
            # shown the details of (a mirrored, connected or worker one).
            detail=str(sync.get("error", "")),
            rate=sync_health.rate_view(budgets.get(s.source_id), now=now)
            if s.source_id in shown
            else None,
            can_retry=admin[s.namespace],
            failed_counts=sync.get("failed_counts"),
            status=str(sync.get("status", "")),
            disabled=sync.get("disabled"),
            dependency_hold=sync.get("dependency_hold"),
            # As `sync_of` reads it: none for a record this build cannot read.
            probe=sync.get("probe"),
            last_success_age_s=success_age_s(s, details[s.source_id], h, now),
            lagging_container=sources.lagging_container(
                sync.get("containers_total", 0), details[s.source_id], h.lag_bound_s, now
            ),
        )
        kept.append(_Kept(s, details[s.source_id], sync, row))
    return kept


async def _listed(org: str, kept: list[_Kept]) -> list[OrgSourceRow]:
    """The rows of `kept` with their listings: the sync-block check of each, then one
    `source_passes.coverage` read per namespace of them (`_coverage`). A shared namespace
    source's row in a namespace whose rows the caller's label scope may not all keep shows
    no error, failed items or lagging container, as `knowledge.source.list` withholds them
    there: its turn wrote them over every document, a hidden one's included."""
    srcs = [k.src for k in kept]
    synced = await sources.sync_blocks_shown(srcs)
    covered = await _coverage(org, srcs, {k.src.source_id: k.detail for k in kept}, synced)
    out: list[OrgSourceRow] = []
    for k in kept:
        # The full-listing times only where knowledge.source.list shows the caller the sync block.
        times = k.sync if k.src.source_id in synced else {}
        listings = covered[k.src.source_id]
        # And the last one's only where it shows an assigned source's turn counts: the age
        # pass clears it only where the source holds a copy (`sources._TURN_COUNTS`).
        withheld = not listings.counts_shown
        update: dict[str, Any] = {
            "first_full_at": times.get(domain.FIRST_FULL_KEY, ""),
            "last_full_at": ""
            if domain.is_assigned(k.src) and withheld
            else times.get("last_full_at", ""),
            "progress": listings.progress,
            "last_good_pass": listings.last_good_pass,
        }
        if domain.served(k.src) and withheld:
            update |= {"detail": "", "failed_counts": None, "lagging_container": ""}
        out.append(k.row.model_copy(update=update))
    return out


async def _coverage(
    org: str,
    rows: list[domain.KnowledgeSource],
    details: dict[str, dict[str, Any]],
    synced: set[str],
) -> dict[str, source_passes.Coverage]:
    """Each row's `progress` and last good passes by id, from the sync-state `details` by
    id, as knowledge.source.list answers them in the row's namespace, the passes only of
    the ids in `synced`, whose sync block the caller is shown: one
    `source_passes.coverage` call per namespace of `rows`, `COVERAGE_READS` at once, each
    after the namespace's counts decision (`source_passes.counts_decided`, which reads the
    caller's label scope only for a namespace with a source whose counts every reader may
    see). Each answer carries that decision for its source (`Coverage.counts_shown`):
    a shared source's error, failed items and lagging container follow it, and an
    assigned source's last full listing."""
    spaces: dict[str, list[domain.KnowledgeSource]] = {}
    for s in rows:
        spaces.setdefault(s.namespace, []).append(s)

    async def covered(
        namespace: str, srcs: list[domain.KnowledgeSource]
    ) -> dict[str, source_passes.Coverage]:
        return await source_passes.coverage(
            org,
            namespace,
            srcs,
            {s.name: details[s.source_id] for s in srcs},
            op=_OP,
            sync_block_shown={s.name for s in srcs if s.source_id in synced},
            counted=await source_passes.counts_decided(org, namespace, srcs, op=_OP),
        )

    answers = await bounded_gather(
        COVERAGE_READS, (covered(namespace, srcs) for namespace, srcs in spaces.items())
    )
    return {
        s.source_id: answer[s.name]
        for srcs, answer in zip(spaces.values(), answers, strict=True)
        for s in srcs
    }


async def _budgets(
    org: str, srcs: list[domain.KnowledgeSource]
) -> dict[str, sync_health.RateState] | Exception:
    """`sync_health.rate_states` of `srcs`, or the error it raised: whether a failed read
    is noted waits for the admin checks it runs beside."""
    try:
        return await sync_health.rate_states(org, srcs)
    except Exception as e:  # noqa: BLE001 — a budget read must not fail the page; its rates read null
        return e


async def _live_page(
    org: str, scope: context.OrgScopeFilter, after: tuple[str, str], size: int
) -> _Page:
    try:
        legs = await broker.leg_states(org, None)
    except Exception as e:  # noqa: BLE001 — the live table must not fail the call; it reads empty
        return _live_unread(e)
    names = sorted({leg.namespace for leg in legs})
    if not names:
        return SourceListOrgOutput(), None
    kept, inactive, standing = cast(
        tuple[list[str], set[tuple[str, str]], set[str] | Exception],
        await gather_or_cancel(
            context.admitted(scope, names),
            store.inactive_namespaces([(org, ns) for ns in names]),
            _standing(org, names),
        ),
    )
    if isinstance(standing, Exception):
        return _live_unread(standing)
    shown = set(kept) - {ns for _, ns in inactive}
    rows = sorted(
        (
            _live_row(leg)
            for leg in legs
            if leg.source_id in standing
            and leg.namespace in shown
            and (leg.namespace, leg.source_name) > after
        ),
        key=lambda r: (r.namespace, r.name),
    )
    out = SourceListOrgOutput(live=rows[:size])
    last = out.live[-1] if len(rows) > size else None
    return out, ((last.namespace, last.name) if last is not None else None)


async def _duplicates_page(
    org: str, scope: context.OrgScopeFilter, after: tuple[str, str], size: int
) -> _Page:
    """`size` registrations at most past `after` of the tenants more than one registration
    in the active namespaces `scope` admits reads, by namespace and name. A registration
    in a namespace the scope leaves out, or an inactive one, makes no other a duplicate:
    the rows and the cursor are what the org would answer without it."""
    tenants = await source_covering.duplicates(org)
    names = sorted({s.namespace for regs in tenants.values() for s in regs})
    if not names:
        return SourceListOrgOutput(), None
    kept, inactive = cast(
        tuple[list[str], set[tuple[str, str]]],
        await gather_or_cancel(
            context.admitted(scope, names), store.inactive_namespaces([(org, ns) for ns in names])
        ),
    )
    shown = set(kept) - {ns for _, ns in inactive}
    listed = ([s for s in regs if s.namespace in shown] for regs in tenants.values())
    rows = sorted(
        (
            _duplicate_row(src, regs)
            for regs in listed
            if len(regs) > 1
            for src in regs
            if (src.namespace, src.name) > after
        ),
        key=lambda r: (r.namespace, r.name),
    )
    out = SourceListOrgOutput(duplicates=rows[:size])
    last = out.duplicates[-1] if len(rows) > size else None
    return out, ((last.namespace, last.name) if last is not None else None)


def _duplicate_row(
    src: domain.KnowledgeSource, regs: list[domain.KnowledgeSource]
) -> OrgDuplicateRow:
    """`src`'s row, with the other registrations of its tenant the page shows (`regs`)
    named, each with its reason."""
    return OrgDuplicateRow(
        namespace=src.namespace,
        name=src.name,
        kind=domain.wire_kind(src),
        tenant=src.tenant_key,
        access=cast(CopiesRead, src.access),
        duplicate_reason=src.duplicate_reason,
        others=[
            OrgDuplicateOther(
                namespace=r.namespace, name=r.name, duplicate_reason=r.duplicate_reason
            )
            for r in regs
            if r.source_id != src.source_id
        ],
    )


async def _standing(org: str, namespaces: list[str]) -> set[str] | Exception:
    """The source ids of the live registrations of `namespaces` that stand, or the error the
    read raised. A source removed, or removed and added again under its name, keeps its old
    id's legs in the audit: a row shows only the legs of the registration that stands, as
    its namespace's `live.source.list` shows them and the broker keys its breaker."""
    try:
        return {r.source_id for r in await registrations.rows(org, namespaces)}
    except Exception as e:  # noqa: BLE001 — the live table must not fail the call; it reads empty
        return e


def _live_unread(e: Exception) -> _Page:
    log.info("%s: live sources unread: %s", _OP, error_summary(e))
    degradations.partial(_OP, "live_unread", type(e).__name__)
    return SourceListOrgOutput(), None


def _live_row(leg: LiveLegState) -> OrgLiveRow:
    return OrgLiveRow(
        namespace=leg.namespace,
        name=leg.source_name,
        engine=leg.engine,
        breaker=leg.breaker,
        opened_at=leg.opened_at,
        outcomes_24h=dict(leg.outcomes_24h),
        org_cap=leg.org_cap,
    )
