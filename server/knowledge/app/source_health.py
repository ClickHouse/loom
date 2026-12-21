"""`knowledge.source.list_org`: every source of an org, a page at a time, for an org admin,
in the namespaces the caller's org-wide scope reads (`context.resolve_org_scope`), so a
mirror and a restricted namespace the caller holds no grant on are on no page.

A synced page reads the registry, the pages' sync states and the budgets of its sources
once each; its states, last syncs and bounds are `sync_health.health_rows`', the rule a
read's coverage and the catalogue card judge by, and its rates `sync_health.rate_view`'s.
A live page is the org's `broker.leg_states`, the registrations with a leg in the last
day or a breaker change in the last week, kept to the scope and paged in memory: live
registrations are bounded per org. A budget or live read that fails reads null or empty
with a degraded note and never fails the page; a failed state read fails it, since no
state can be shown without it.

The cursor is bound to (op, org, rows) under the server's MAC, and the scope filter runs
on every page, so a cursor shows nothing the caller's scope does not.
"""

from __future__ import annotations

import asyncio
import json
import logging

from server.auth import authz, context
from server.core import ch
from server.core.cursors import decode_bound_key, encode_bound_key
from server.core.datetimes import utc_now
from server.core.error_summary import error_summary
from server.core.errors import AuthInsufficientError
from server.core.read_envelope import NextCall
from server.knowledge.api.models_source_health import (
    OrgLiveRow,
    OrgSourceRow,
    SourceListOrgInput,
    SourceListOrgOutput,
)
from server.knowledge.app import sync_health
from server.knowledge.domain import sources as domain
from server.knowledge.store import sources as store
from server.live.app import broker
from server.observability import degradations
from server.operations.base import Role

log = logging.getLogger(__name__)

_OP = "knowledge.source.list_org"
# The position before the first row.
_START = ("", "")
# A page's rows and the (namespace, name) of its last when more follow.
_Page = tuple[SourceListOrgOutput, tuple[str, str] | None]


async def handle_knowledge_source_list_org(input: SourceListOrgInput) -> SourceListOrgOutput:
    ch.set_query_tag(_OP)
    auth = context.current_auth()
    # The op skips the namespace gate: this check is its one org-wide guard, and it refuses a
    # scoped, delegated or `*` token whatever its flat roles.
    if auth is not None and not authz.org_wide_admin(auth, input.org):
        raise AuthInsufficientError(
            "an org admin lists every source of the org; a namespace admin lists one "
            "namespace's sources"
        )
    scope = await context.resolve_org_scope(input.org)
    if not scope.accessible:
        return SourceListOrgOutput()
    bound = (_OP, input.org, input.rows)
    after = _START
    if input.cursor:
        namespace, name = json.loads(decode_bound_key(input.cursor, bound))
        after = (str(namespace), str(name))
    page = _live_page if input.rows == "live" else _synced_page
    out, last = await page(input.org, scope, after, input.page_size)
    if last is not None:
        cursor = encode_bound_key(bound, json.dumps(list(last)))
        out.next = NextCall(
            op=_OP, arguments={**input.model_dump(exclude_none=True), "cursor": cursor}
        )
    return out


async def _synced_page(
    org: str, scope: context.OrgScopeFilter, after: tuple[str, str], size: int
) -> _Page:
    found = await store.org_sources_page(org, scope, after, limit=size + 1)
    rows = found[:size]
    if not rows:
        return SourceListOrgOutput(), None
    states = await store.read_states_of(org, {(s.namespace, s.name): s.source_id for s in rows})
    # A connected source's budget is its owner's account connection's: read for none here.
    rates = await sync_health.read_rates(
        org, [s for s in rows if s.credential_mode != "connected"], _OP
    )
    now = utc_now()
    health = sync_health.health_rows(
        rows, states, {i: r.paused_until for i, r in (rates or {}).items()}, now
    )
    spaces = sorted({s.namespace for s in rows})
    checks = await asyncio.gather(
        *(authz.row_in_scope(org, ns, Role.ADMIN, hides_answer=False) for ns in spaces)
    )
    admin = dict(zip(spaces, checks, strict=True))
    out = SourceListOrgOutput()
    for s in rows:
        h = health[s.source_id]
        detail = states.get((s.namespace, s.name), {}).get("detail", "")
        out.sources.append(
            OrgSourceRow(
                namespace=s.namespace,
                name=s.name,
                kind=domain.wire_kind(s),
                state=h.state,
                last_synced_at=h.last_synced_at,
                lag_bound_s=h.lag_bound_s,
                # What the namespace's readers are shown: no error of a source they are
                # not shown the details of (a mirrored, connected or worker one).
                detail=str(domain.sync_shown(s, detail).get("error", "")),
                rate=sync_health.rate_view(rates.get(s.source_id), now=now)
                if rates is not None and s.credential_mode != "connected"
                else None,
                can_retry=admin[s.namespace],
            )
        )
    more = len(found) > size
    return out, ((rows[-1].namespace, rows[-1].name) if more else None)


async def _live_page(
    org: str, scope: context.OrgScopeFilter, after: tuple[str, str], size: int
) -> _Page:
    try:
        legs = await broker.leg_states(org, None)
    except Exception as e:  # noqa: BLE001 — the live table must not fail the call; it reads empty
        log.info("%s: live legs unread: %s", _OP, error_summary(e))
        degradations.partial(_OP, "live_unread", type(e).__name__)
        return SourceListOrgOutput(), None
    kept = set(await context.admitted(scope, [leg.namespace for leg in legs]))
    rows = sorted(
        (leg for leg in legs if leg.namespace in kept and (leg.namespace, leg.source_name) > after),
        key=lambda leg: (leg.namespace, leg.source_name),
    )
    out = SourceListOrgOutput(
        live=[
            OrgLiveRow(
                namespace=leg.namespace,
                name=leg.source_name,
                engine=leg.engine,
                breaker=leg.breaker,
                opened_at=leg.opened_at,
                outcomes_24h=dict(leg.outcomes_24h),
                org_cap=leg.org_cap,
            )
            for leg in rows[:size]
        ]
    )
    last = out.live[-1] if len(rows) > size else None
    return out, ((last.namespace, last.name) if last is not None else None)
