"""The search operations of live sources as live legs of `search.query`.

A `search.query` with `live: true` also searches the live sources of the namespaces it
reads: one leg per live source, with the search operation of its approved spec that ranks
first for the search's words (`cards.card_rank`), among those the search's words alone can
call (`cards.joins_search`), whose `query` parameter takes them and whose audience admits
the caller. A live source in a namespace the caller does not read, or with no such
operation, has no leg and is named nowhere; so is every one when the caller's reach cannot
be read. The legs run at once through the broker, best ranked first, at most
`knowledge_live_search_max_sources` of them; the rest are not run and read `skipped:
source_limit`. Each leg reads at most its share of the search's row budget, the smaller of
`top_k` and `knowledge_live_search_max_hits`, and the rows fill the budget leg by leg;
the connected sources' search has its own cap and budget. The leg of a source held for its
environment tier (`registration_tiers.held`) is not run either and reads `unavailable:
tier_mismatch`: it takes no place under the cap and no share of the budget. One window,
taken before the live sources are read, bounds the whole search. The words are every
searcher's, so an error the target answers with, a code or a SQLSTATE, is that search's
own and never opens the breaker that the source's operations share.

A row is served only with an id and an http or https URL, within the hit bounds of
`cards`; any other is dropped and counted in the leg's `withheld.unplaceable`, so no
other link reaches a reader. Rows reach only the reply: nothing is stored.

The live plane loads no knowledge module at import time, so the wire model of a row is
imported where rows are built.
"""

from __future__ import annotations

import asyncio
import functools
import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from operator import itemgetter
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

from server.auth.context import current_auth
from server.core.background import bounded_gather, gather_or_cancel
from server.core.ch import set_query_tag
from server.core.datetimes import utc_now
from server.core.read_envelope import SERVED_STATES
from server.live.app import broker, engines, registration_tiers, registrations
from server.live.app.reach import LiveReach
from server.live.domain import cards
from server.live.domain.jsonrows import value_text
from server.live.domain.model import (
    EngineAnswer,
    Leg,
    LegContext,
    LegFailure,
    LegResult,
    Operation,
    Registration,
    Runner,
)
from server.live.domain.spec import Bound, bind
from server.live.domain.sqltext import words
from server.settings import settings

if TYPE_CHECKING:
    from server.memory.api.models_loom_search import LiveRowHit

# not a setting: the approved specs read at once when the per-process cache misses
_SPEC_READS: Final = 16


def _runner(engine: str) -> Runner | None:
    adapter = engines.adapter(engine)
    return adapter.runner if adapter is not None else None


async def _searched(runner: Runner, leg: Leg, ctx: LegContext, /) -> EngineAnswer:
    """`runner`'s answer to a search leg. The search's words, which any searcher sends,
    can make the target answer with an error of its own (a needle or a pattern the
    statement refuses), so such an error is the search's own and frees the breaker's
    probe, as an ad hoc statement's does; a dropped connection or a stalled read still
    counts."""
    try:
        return await runner(leg, ctx)
    except LegFailure as e:
        if e.answered:
            e.breaker = False
        raise


def _leg(
    reg: Registration, op: Operation, params: Mapping[str, Any], runner: Runner, *, bodies: bool
) -> Leg:
    """The leg of `op`'s search, run by `runner` through `_searched`, reading its hit
    columns (`cards.hit_columns`) as id, title and url, in that order, then the excerpt
    when `bodies` asks for it and `op` answers one: the order `rows_to_hits` reads."""
    hit = cards.hit_columns(op)
    assert hit is not None  # only an operation that joins a search has a leg
    excerpt = bodies and any(name == cards.EXCERPT_COLUMN for name, _ in op.columns)
    return Leg(
        id=f"live:{reg.namespace}/{reg.source_name}",
        registration=reg,
        kind="op",
        runner=functools.partial(_searched, runner),
        operation=op,
        params=params,
        fields=(*hit, cards.EXCERPT_COLUMN) if excerpt else hit,
    )


async def search_legs(
    org: str, namespaces: Sequence[str], query: str, reach: LiveReach, *, bodies: bool = True
) -> list[Leg]:
    """One leg per live source of `namespaces` whose namespace the caller reads, best
    ranked first: its search operation that ranks first for `query`, among those whose
    audience admits the caller and whose `query` parameter takes `query`. A source with
    none, or whose engine runs no operation in this build, has no leg. Without `bodies`
    no leg reads an excerpt."""
    found = [
        (row, runner)
        for row in await registrations.rows(org, namespaces)
        if row.active_spec and (runner := _runner(row.engine)) is not None
    ]
    spaces = sorted({row.namespace for row, _ in found})
    verdicts = await gather_or_cancel(*(reach.admits(ns) for ns in spaces))
    readable = {ns for ns, ok in zip(spaces, verdicts, strict=True) if ok is True}
    regs = [(row.registration(), runner) for row, runner in found if row.namespace in readable]
    specs = await bounded_gather(_SPEC_READS, (registrations.active_spec(r) for r, _ in regs))
    asked = words(query)
    now = utc_now()
    picked: list[tuple[tuple[int, int, str], Leg]] = []
    for (reg, runner), spec in zip(regs, specs, strict=True):
        ranked = sorted(
            (
                (cards.card_rank(asked, op), op)
                for op in (spec.operations.values() if spec is not None else ())
                if cards.joins_search(op)
            ),
            key=itemgetter(0),
        )
        for rank, op in ranked:
            if await reach.audience_admits(reg.namespace, op.audience) is not True:
                continue
            bound = bind(op, {cards.SEARCH_PARAM: query}, now, limits=reg.limits)
            if isinstance(bound, Bound):
                picked.append((rank, _leg(reg, op, bound.values, runner, bodies=bodies)))
                break
    # Sources whose operations rank alike go by address, whatever their operations' ids.
    picked.sort(
        key=lambda p: (p[0][:2], p[1].registration.namespace, p[1].registration.source_name)
    )
    return [leg for _, leg in picked]


async def search(
    org: str,
    namespaces: Sequence[str],
    query: str,
    *,
    top_k: int,
    deadline_s: float | None = None,
    bodies: bool = True,
) -> tuple[list[LiveRowHit], list[LegResult]]:
    """The rows the live sources of `namespaces` answer `query` with, at most `top_k` and
    `knowledge_live_search_max_hits`, and each leg as served: those run and those past the
    source cap, best ranked first, then those held for their tier; ([], []) when the caller
    reaches no search operation. Choosing the legs and running them share one window,
    `deadline_s` (default `knowledge_live_search_timeout_s`): `TimeoutError` when it ends
    before the legs are chosen. Without `bodies` no excerpt is read."""
    reach = broker.request_reach(current_auth())
    if reach.unreadable or reach.org != org:
        return [], []
    set_query_tag("search.query.live")
    window = settings.knowledge_live_search_timeout_s if deadline_s is None else deadline_s
    deadline = time.monotonic() + window
    async with asyncio.timeout_at(deadline):
        legs = await search_legs(org, namespaces, query, reach, bodies=bodies)
    if not legs:
        return [], []
    # A source held for its tier serves nothing, so it leaves the cap and the budget to
    # those that serve.
    held: list[LegResult] = []
    serving: list[Leg] = []
    for leg in legs:
        if registration_tiers.held(leg.registration):
            held.append(broker.not_run(leg, "unavailable", "tier_mismatch"))
        else:
            serving.append(leg)
    limit = settings.knowledge_live_search_max_sources
    budget = min(top_k, settings.knowledge_live_search_max_hits)
    share = math.ceil(budget / max(1, min(len(serving), limit)))
    serving = [replace(leg, max_rows=share) for leg in serving]
    results = await broker.run(serving[:limit], deadline, reach) if serving else []
    results.extend(broker.not_run(leg, "skipped", "source_limit") for leg in serving[limit:])
    results.extend(held)
    return _fill(results, budget)


def _fill(results: Sequence[LegResult], budget: int) -> tuple[list[LiveRowHit], list[LegResult]]:
    """The rows served, `budget` at most, taken leg by leg in order, and each leg as
    served: its rows and bytes those it served, none once earlier legs filled the budget,
    and the rows it dropped counted in its `withheld.unplaceable`. A leg that did not
    search serves none of the rows it read."""
    served: list[LiveRowHit] = []
    legs: list[LegResult] = []
    for r in results:
        if r.state not in SERVED_STATES:
            legs.append(replace(r, rows=0, bytes=0) if r.rows else r)
            continue
        hits, dropped = rows_to_hits(r)
        take = hits[: budget - len(served)]
        served.extend(take)
        withheld = dict(r.withheld)
        if dropped:
            withheld["unplaceable"] = withheld.get("unplaceable", 0) + dropped
        size = sum(len(h.id) + len(h.title) + len(h.url) + len(h.content) for h in take)
        legs.append(replace(r, rows=len(take), bytes=size, withheld=withheld))
    return served, legs


def rows_to_hits(result: LegResult) -> tuple[list[LiveRowHit], int]:
    """The rows of a search leg as hits, in order, and how many were dropped: a row whose
    id is empty or longer than `cards.HIT_ID_MAX`, or whose URL is not an http or https
    URL (`linkable`). Each row holds the id, the title and the url, then the excerpt when
    the leg read one (`_leg`). A title is cut to `cards.HIT_TITLE_MAX` characters and the
    excerpt to `cards.HIT_EXCERPT_MAX`."""
    from server.memory.api.models_loom_search import LiveRowHit

    table = result.table
    if table is None:
        return [], 0
    excerpt = len(table.columns) > len(cards.SEARCH_COLUMNS)
    address = f"{result.namespace}/{result.source_name}/{result.operation_id}"
    hits: list[LiveRowHit] = []
    for row in table.rows:
        row_id, title, url = (value_text(v) for v in row[:3])
        if not 0 < len(row_id) <= cards.HIT_ID_MAX or not linkable(url):
            continue
        hits.append(
            LiveRowHit(
                op=address,
                namespace=result.namespace,
                source=result.source_name,
                id=row_id,
                title=title[: cards.HIT_TITLE_MAX],
                url=url,
                content=value_text(row[3])[: cards.HIT_EXCERPT_MAX] if excerpt else "",
            )
        )
    return hits, len(table.rows) - len(hits)


def linkable(url: str) -> bool:
    """Whether `url` is an http or https URL with a host, at most `cards.HIT_URL_MAX`
    characters long, holding no space or control character."""
    if not url or len(url) > cards.HIT_URL_MAX or " " in url or not url.isprintable():
        return False
    try:
        parts = urlsplit(url)
    except ValueError:  # an IPv6 host left open
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)
