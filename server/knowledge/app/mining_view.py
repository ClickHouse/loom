"""A source's decision mining view (`KnowledgeSourceMiningView`): what `knowledge.source.list`
and `knowledge.source.inspect` serve as `mining`, the one object the source card and `loom
knowledge source inspect` print (docs/features/knowledge.md#a-sources-mining-state).

For a page of sources it reads, one statement each for every source of the page that may
mine, the shape a worker source declares (its card's mail fields), and, given the page's
mining counts, the UTC day's spend and the scan's discovery state. The counts are read
once every live process runs the decision mining worker (DECISION_MINING_MIGRATION), before
which an older process mines in its sync pass and none of them is kept. A source whose
documents are never mined is served why, and nothing else.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence

from server.core.datetimes import utc_now
from server.knowledge.api.models_sources import (
    KnowledgeSourceMiningExcluded,
    KnowledgeSourceMiningSelected,
    KnowledgeSourceMiningValue,
    KnowledgeSourceMiningView,
)
from server.knowledge.app.mining_budget import utc_day
from server.knowledge.domain import mining, mining_defaults
from server.knowledge.domain.mail_guard import SHAPE as EMAIL_SHAPE
from server.knowledge.domain.source_controls import MiningOptions
from server.knowledge.domain.sources import KnowledgeSource, is_assigned
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import decision_mining as mining_store
from server.knowledge.store import mining_spend
from server.settings import settings


async def views(
    org: str,
    sources: Sequence[tuple[KnowledgeSource, str]],
    names: Mapping[str, Mapping[str, str]],
    counts: Mapping[str, mining_store.Counts] | None,
) -> dict[str, KnowledgeSourceMiningView]:
    """source name -> its view, for each of `sources` (a source with its stored mining
    options, `Controls.mining_json`); `names` holds, by source name, the name the caller is
    shown for each container id of its items, and `counts`, by source id, the documents
    waiting: None before the fleet mark, when no count, spend or discovery state is read."""
    # It imports the sources module, which imports this one.
    from server.knowledge.app.decision_mining import backfilling

    out: dict[str, KnowledgeSourceMiningView] = {}
    minable: list[tuple[KnowledgeSource, str]] = []
    for src, raw in sources:
        if why := mining.refusal(src):
            out[src.name] = KnowledgeSourceMiningView(not_mined=why)
        else:
            minable.append((src, raw))
    if not minable:
        return out
    mail = await _mail_sources(org, [s for s, _ in minable if is_assigned(s)])
    spent: Mapping[str, float] = {}
    starting: set[str] = set()
    if counts is not None:
        spent = await mining_spend.today(
            org, [(s.namespace, s.source_id) for s, _ in minable], utc_day(utc_now())
        )
        if on := [s.source_id for s, raw in minable if mining.mines(s, raw)]:
            starting = await backfilling(org, on)
    for src, raw in minable:
        sid = src.source_id
        options = MiningOptions.parse(raw)
        switch = mining.switch_of(src, raw)
        c = (counts or {}).get(sid) or mining_store.Counts()
        shown = names.get(src.name, {})
        out[src.name] = KnowledgeSourceMiningView(
            mine_decisions=switch,
            origin=mining_defaults.source_origin(src.kind, EMAIL_SHAPE if sid in mail else None),
            default_reason=mining_defaults.shown_reason(mining_defaults.stored_reason(raw), switch),
            select=[
                KnowledgeSourceMiningSelected(
                    field=f,
                    values=[
                        KnowledgeSourceMiningValue(id=v, name=shown.get(v, ""))
                        for v in sorted(values)
                    ],
                )
                for f, values in sorted(options.select.items())
            ],
            exclude=[
                KnowledgeSourceMiningExcluded(facet=f, values=sorted(v)) for f, v in options.exclude
            ],
            daily_budget_usd=options.budget_usd(settings.knowledge_source_mining_daily_budget_usd),
            daily_budget_default=options.daily_budget_usd is None,
            spent_today_usd=round(spent.get(sid, 0.0), 6),
            queued=c.queued,
            # `pending` counts every open row the source may mine, the queued ones included.
            pending=c.pending - c.queued,
            discovering=sid in starting,
            quiet_period_s=options.quiet_s(settings.knowledge_mining_quiet_period_seconds),
            quiet_period_default=options.quiet_period_s is None,
        )
    return out


async def _mail_sources(org: str, assigned: Sequence[KnowledgeSource]) -> set[str]:
    """The ids of `assigned` that are mail sources: their cards hold mail fields. One read
    per namespace."""
    by_namespace: defaultdict[str, list[KnowledgeSource]] = defaultdict(list)
    for src in assigned:
        by_namespace[src.namespace].append(src)
    found: set[str] = set()
    for namespace, srcs in by_namespace.items():
        cards = await catalog_store.read_mail(org, namespace, [(s.name, s.source_id) for s in srcs])
        found |= {sid for _, sid in cards}
    return found


__all__ = ["views"]
