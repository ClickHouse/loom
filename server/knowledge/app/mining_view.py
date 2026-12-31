"""A source's decision mining view (`KnowledgeSourceMiningView`): what `knowledge.source.list`
and `knowledge.source.inspect` serve as `mining`, the one object the source card and `loom
knowledge source inspect` print (docs/features/knowledge.md#a-sources-mining-state).

Given a page's mining counts, it reads the UTC day's spend and the scan's discovery state
together, one statement each for the sources of the page that mine; a source whose switch
is off waits for nothing and spends nothing, and a read that fails leaves its figures at 0,
noted, rather than failing the list or inspect. The counts are read once every live
process runs the decision mining worker (DECISION_MINING_MIGRATION), before which an older
process mines in its sync pass and none of them is kept. A chat source's channels waiting
for the notice that names mining are taken from its answer's channels, read from the same
sync state. A source whose documents are never mined is served why, its other fields left
at their zero values; a source under a window says so (`rolling`), since its decisions
are removed with the window, and its switch reads on only once an admin turned it on
(`mining.switch_of`): a worker-fed source's window is its terms in force, which the
caller reads (`source_windows.window`). The worker counts a source's documents once, for
every copy, as a sync turn counts them: a source assigned to a worker subject whose turn
counts the caller is not shown (its copies in a mirror, or carrying labels the caller's
scope may hide) answers none of its counts, spend or discovery state, said withheld
(`counts_withheld`), and costs no read of them.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Collection, Mapping, Sequence

from server.core.datetimes import utc_now
from server.knowledge.api.models_sources import (
    KnowledgeSourceChannel,
    KnowledgeSourceMiningExcluded,
    KnowledgeSourceMiningNotice,
    KnowledgeSourceMiningSelected,
    KnowledgeSourceMiningValue,
    KnowledgeSourceMiningView,
)
from server.knowledge.app.mining_budget import utc_day
from server.knowledge.app.source_notices import notice_sha256
from server.knowledge.domain import mining, mining_defaults, rolling
from server.knowledge.domain.mail_guard import SHAPE as EMAIL_SHAPE
from server.knowledge.domain.slack import MINING_PENDING_NOTICE
from server.knowledge.domain.source_controls import (
    MiningOptions,
    mining_json_of,
    mining_options,
    mining_switch,
)
from server.knowledge.domain.sources import KnowledgeSource, is_assigned
from server.knowledge.store import decision_mining as mining_store
from server.knowledge.store import mining_spend
from server.knowledge.store import source_controls as controls_store
from server.observability import degradations
from server.settings import settings


async def views(
    org: str,
    sources: Sequence[tuple[KnowledgeSource, str]],
    names: Mapping[str, Mapping[str, str]],
    counts: Mapping[str, mining_store.Counts] | None,
    mail: Collection[str] | None,
    waiting: Mapping[str, KnowledgeSourceMiningNotice],
    *,
    windows: Mapping[str, rolling.Rolling | None],
    withheld: Collection[str] = (),
    op: str,
) -> dict[str, KnowledgeSourceMiningView]:
    """source name -> its view, for each of `sources` (a source with its stored mining
    options, `Controls.mining_json`); `names` holds, by source name, the name the caller is
    shown for each container id of its items, `counts`, by source id, the documents
    waiting of the sources that mine (None for no such source, and before the fleet mark,
    when no spend or discovery state is read), `mail` the ids of the mail sources, whose
    cards hold mail fields (None when the cards were unread: an assigned source's origin,
    which its card's shape decides, and the default reason that names it are then left
    empty), and `waiting`, by source name, its channels waiting for the notice that names
    mining (`pending_notice`), and `windows`, by source name, the window each source is
    under (`source_windows.window`). A source `withheld` names, by name, answers none of
    the figures the worker kept of its copies or the day's reads find (`counts_withheld`),
    and its spend and discovery state are not read. A failed read is noted for `op`."""
    # It imports the sources module, which imports this one.
    from server.knowledge.app.decision_mining import backfilling

    out: dict[str, KnowledgeSourceMiningView] = {}
    minable: list[tuple[KnowledgeSource, str]] = []
    windowed = {name for name, window in windows.items() if window is not None}
    for src, raw in sources:
        windowed_out = src.name in windowed and mining.window_refuses(src)
        if why := mining.refusal(src) or (mining.WINDOWED_NOT_MINED if windowed_out else ""):
            out[src.name] = KnowledgeSourceMiningView(not_mined=why)
        else:
            minable.append((src, raw))
    if not minable:
        return out
    spent: Mapping[str, float] = {}
    starting: set[str] = set()
    if counts is not None and (
        on := [
            s
            for s, raw in minable
            if s.name not in withheld and mining.mines(s, raw, windowed=s.name in windowed)
        ]
    ):
        spent, starting = await asyncio.gather(
            _or_empty(
                mining_spend.for_day(
                    org, [(s.namespace, s.source_id) for s in on], utc_day(utc_now())
                ),
                {},
                op,
            ),
            _or_empty(backfilling(org, [s.source_id for s in on]), set(), op),
        )
    for src, raw in minable:
        sid = src.source_id
        stored = mining_options(raw)
        options = MiningOptions.of(stored)
        is_rolling = src.name in windowed
        switch = mining.switch_of(src, raw, windowed=is_rolling)
        hidden = src.name in withheld
        c = mining_store.Counts() if hidden else (counts or {}).get(sid) or mining_store.Counts()
        shown = names.get(src.name, {})
        origin = reason = ""
        # An assigned source's origin is its card's shape: unknown while the cards are unread.
        if mail is not None or not is_assigned(src):
            shape = EMAIL_SHAPE if mail and sid in mail else None
            origin = mining_defaults.source_origin(src.kind, shape)
            reason = mining_defaults.stored_reason(stored)
            # A rolling source's switch stored on that no admin turned on is off for being
            # rolling, whatever default stored it.
            stored_on = mining_switch(raw) if is_assigned(src) else src.mine_decisions
            if is_rolling and stored_on and not switch:
                reason = mining_defaults.ROLLING
            reason = mining_defaults.shown_reason(reason, switch, rolling=is_rolling)
        out[src.name] = KnowledgeSourceMiningView(
            mine_decisions=switch,
            origin=origin,
            default_reason=reason,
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
            pending_notice=waiting.get(src.name),
            rolling=is_rolling,
            counts_withheld=hidden,
        )
    return out


def pending_notice(
    channels: Sequence[KnowledgeSourceChannel], notice: str
) -> KnowledgeSourceMiningNotice | None:
    """The channels of a source's answer that are read and wait for a notice that names
    mining (status MINING_PENDING_NOTICE), as the caller is shown them, with the SHA-256 of
    the source's `notice`, the one to post in each; None when none waits."""
    ids = [c.id for c in channels if c.status == MINING_PENDING_NOTICE]
    if not ids:
        return None
    return KnowledgeSourceMiningNotice(
        count=len(ids), channels=ids, notice_sha256=notice_sha256(notice)
    )


async def stored_options(
    org: str, namespace: str, sources: Sequence[KnowledgeSource], *, op: str
) -> dict[str, str]:
    """source name -> its stored mining options (`Controls.mining_json`), for each of
    `sources` whose switch is in its controls (`mining.switch_in_controls`), read from
    their controls rows in one statement: the switch `mining.mines` reads. A source whose
    row is absent or unreadable has none, and so has every one when the read fails, which
    is noted for `op`: their switch reads off."""
    held = [s for s in sources if mining.switch_in_controls(s)]
    if not held:
        return {}
    names = [s.name for s in held]
    rows = await _or_empty(controls_store.read_controls(org, namespace, names), {}, op)
    return {
        s.name: mining_json_of(rows.get(s.name), kind=s.kind, source_id=s.source_id) for s in held
    }


async def _or_empty[T](read: Awaitable[T], empty: T, op: str) -> T:
    """`read`'s answer, or `empty` when it fails, noted for `op`."""
    try:
        return await read
    except Exception as e:  # noqa: BLE001 — the mining figures must not fail the sources' answer
        degradations.partial(op, "mining_unread", e)
        return empty


__all__ = ["pending_notice", "stored_options", "views"]
