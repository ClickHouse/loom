"""Mode advice (docs/architecture/source-contract.md#mode-advice): once a day for each
namespace, each source's reads of its indexed copies, its live legs and its spend over a
window, which the admin's thresholds turn into at most one move per data set
(`domain.mode_advice.advise`), stored as one `advice` stats row per source. The card shows
the moves that still apply (`card_advice`), and an admin's mode change clears the moves it
settles (`clear`).

Only the governance pass's advice leg (`run_pass`) and `clear` write: a card read never
does, and the leg writes nothing until every live replica runs the stats table's
migration. A read that fails carries the namespace's stored advice to a new generation
unchanged: its moves stand, and the namespace waits a day like any other.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final, cast

from server.core import leases, org_registry
from server.core.background import gather_or_cancel
from server.core.ch import query_step_tag, query_tag, statement_timeout
from server.core.datetimes import as_aware_utc, parse_iso_aware, utc_now
from server.core.errors import BackendUnavailableError
from server.knowledge.api.models_catalog import ModeAdvice, ModeMove
from server.knowledge.app import contract_view
from server.knowledge.domain import contract_choice, rolling
from server.knowledge.domain.mode_advice import (
    Advice,
    DataSetMode,
    Move,
    Signals,
    Thresholds,
    advice_json,
    advise,
    holds,
    parse_advice,
    without,
)
from server.knowledge.domain.modes import Rung
from server.knowledge.domain.sources import (
    FIRST_FULL_KEY,
    NAMESPACE_ACCESS,
    KnowledgeSource,
    json_object,
)
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import mode_signals
from server.knowledge.store import sources as source_store
from server.knowledge.store.catalog import Clocked, StatKind
from server.live.app import broker
from server.memory.app import read_receipts
from server.observability import metrics
from server.settings import settings
from server.workers import pass_context

if TYPE_CHECKING:
    from server.knowledge.app.source_governance import PassReads

log = logging.getLogger(__name__)

ADVICE_EVERY_S: Final = 86_400  # not a setting: the signals are daily figures
ADVICE_STATEMENT_S: Final = 60  # not a setting: each read's deadline
# Not a setting: the latest a namespace may start before the pass ends. Its reads run in
# three steps of ADVICE_STATEMENT_S each (its newest advice, its cards and sync states, its
# signals), then the lease and the write take the margin.
ADVICE_NAMESPACE_S: Final = 3 * ADVICE_STATEMENT_S + 60
LEASE_TTL_S: Final = 300  # not a setting: above a namespace's reads and write
QUERY_TAG: Final = "knowledge.mode_advice"


def lease_name(org: str, namespace: str) -> str:
    return f"mode-advice:{org}:{namespace}"


def thresholds() -> Thresholds:
    """The admin's thresholds as in force now."""
    return Thresholds(
        promote_reads_per_day=settings.knowledge_mode_advice_promote_reads_per_day,
        latency_share=settings.knowledge_mode_advice_latency_share,
        rate_limited_share=settings.knowledge_mode_advice_rate_limited_share,
        cache_repeat_share=settings.knowledge_mode_advice_cache_repeat_share,
        demote_reads_per_week=settings.knowledge_mode_advice_demote_reads_per_week,
        demote_min_cost_usd=settings.knowledge_mode_advice_demote_min_cost_usd,
    )


@dataclass(slots=True)
class Tally:
    namespaces: int = 0  # advised
    moves: int = 0  # in the generations written

    def counts(self) -> dict[str, int]:
        return {"advice_namespaces": self.namespaces, "advice_moves": self.moves}

    def any(self) -> bool:
        return self.namespaces > 0


def _due(at: datetime | None, now: datetime) -> bool:
    return at is None or (now - as_aware_utc(at)).total_seconds() >= ADVICE_EVERY_S


def _oldest(
    srcs: Sequence[KnowledgeSource], advised: Mapping[tuple[str, str, str], datetime]
) -> datetime | None:
    """The oldest newest generation of the sources; None when one has none."""
    found = [advised.get((s.org, s.namespace, s.source_id)) for s in srcs]
    return None if None in found else min(as_aware_utc(at) for at in found if at is not None)


async def run_pass(reads: PassReads, *, stop_at: float) -> Tally:
    """The advice of each namespace holding an active source of an org that takes work,
    in an active namespace, whose oldest generation is ADVICE_EVERY_S old or that has a
    source with none, oldest first, under the namespace's lease (another replica holding
    it: the namespace waits for a later pass). No namespace starts past `stop_at`; one
    that fails is noted on the pass and does not stop the others. Nothing is read or
    written until every live replica runs the stats table's migration, so every build
    that erases a namespace deletes its advice."""
    # Imported here: the stats module reaches the source write path, which imports this.
    from server.knowledge.app import catalog_stats

    tally = Tally()
    if not await catalog_stats.require_stats_fleet():
        return tally
    refused = await org_registry.work_refused()
    srcs = list(org_registry.taken(await reads.active_sources(), refused, lambda s: s.org))
    inactive = await reads.inactive_namespaces({(s.org, s.namespace) for s in srcs})
    by_namespace: dict[tuple[str, str], list[KnowledgeSource]] = {}
    for src in srcs:
        if (src.org, src.namespace) not in inactive:
            by_namespace.setdefault((src.org, src.namespace), []).append(src)
    if not by_namespace:
        return tally
    advised = await catalog_store.advised_at(sorted({org for org, _ in by_namespace}))
    now = utc_now()
    due = [
        (oldest, key, group)
        for key, group in by_namespace.items()
        if _due(oldest := _oldest(group, advised), now)
    ]
    due.sort(key=lambda d: (d[0] is not None, d[0] or now, d[1]))
    for _, (org, namespace), group in due:
        if time.monotonic() >= stop_at:
            break
        try:
            moves = await advise_namespace(org, namespace, group)
        except leases.LeaseBusy:
            continue
        except Exception as e:  # noqa: BLE001 — one namespace's advice must not stop the others
            pass_context.note_failure(e, "mode advice")
            continue
        if moves is not None:
            tally.namespaces += 1
            tally.moves += moves
    return tally


async def _read[T](name: str, read: Awaitable[T]) -> T:
    """`read`'s answer; its failure as BackendUnavailableError naming it."""
    try:
        return await read
    except Exception as e:
        raise BackendUnavailableError(f"the {name} read failed: {type(e).__name__}") from e


def _covered(detail: Mapping[str, object], since: datetime) -> bool:
    """Whether the source's first full listing ended by `since`: its copies existed for
    the whole window."""
    ended = parse_iso_aware(detail.get(FIRST_FULL_KEY))
    return ended is not None and ended <= since


async def _signals(
    org: str,
    namespace: str,
    srcs: Sequence[KnowledgeSource],
    standings: Mapping[str, contract_view.Standing],
    details: Mapping[str, Mapping[str, object]],
    *,
    days: int,
    now: datetime,
) -> dict[str, Signals]:
    """{source id: its figures}: the three namespace-wide reads at once, the first to fail
    cancelling the others. A mirrored source's indexed reads and spend are its mirror's,
    which this read does not reach. While answers write no receipt
    (`read_receipts.recording`), a receipt missing is no read missing, so no source's
    reads are counted. Unread figures give no move that drops copies."""
    own = [s.source_id for s in srcs if s.access == NAMESPACE_ACCESS]
    counted = read_receipts.recording()
    asked = own if counted else []  # no source asked, no statement sent
    lags = {sid: st.bounds.permissions_s for sid, st in standings.items()}
    found = await gather_or_cancel(
        _read("receipts", mode_signals.source_reads(org, namespace, asked, days=days)),
        _read("sync_cost", catalog_store.source_costs(org, namespace, own, days=days)),
        _read("live_legs", broker.leg_signals(org, namespace, days=days, lags=lags)),
    )
    reads = cast(dict[str, int], found[0])
    costs = cast(dict[str, tuple[float, float]], found[1])
    legs = cast(dict[str, broker.LegSignals], found[2])
    since = now - timedelta(days=days)
    out: dict[str, Signals] = {}
    for src in srcs:
        sid = src.source_id
        home = src.access == NAMESPACE_ACCESS
        leg = legs.get(sid)
        out[sid] = Signals(
            live_calls_per_day=leg.calls / days if leg else 0.0,
            live_p95_share=leg.p95_share if leg else None,
            rate_limited_share=leg.rate_limited_share if leg else None,
            repeat_share=leg.repeat_share if leg else None,
            reads_per_week=reads.get(sid, 0) * 7 / days if home and counted else None,
            sync_cost_usd=sum(costs.get(sid, (0.0, 0.0))) if home else None,
            identity_skips=leg.identity_skips if leg else 0,
            window_covered=home and _covered(details.get(sid, {}), since),
        )
    return out


def _moves(standing: contract_view.Standing, signals: Signals, t: Thresholds) -> list[Move]:
    """At most one move per data set. The figures are the source's: a leg, a receipt and
    a ledger row name no data set, so a source that declares more than one is given
    none."""
    if len(standing.data_sets) != 1:
        return []
    return [m for at in standing.data_set_modes().values() if (m := advise(at, signals, t))]


async def _advice_of(
    org: str, namespace: str, srcs: Sequence[KnowledgeSource], *, days: int, now: datetime
) -> dict[str, Advice]:
    """{source id: its advice now}: the sources' cards and sync states read at once, then
    their signals."""
    cards, states = await gather_or_cancel(
        _read(
            "cards",
            catalog_store.read_shown_cards(org, namespace, [(s.name, s.source_id) for s in srcs]),
        ),
        _read(
            "sync_states",
            source_store.read_states_of(org, {(namespace, s.name): s.source_id for s in srcs}),
        ),
    )
    details = {
        s.source_id: json_object((states.get((namespace, s.name)) or {}).get("detail", ""))
        for s in srcs
    }
    standings = {
        s.source_id: contract_view.standing(
            s,
            details[s.source_id],
            contract_choice.card_contract(cards.get((s.name, s.source_id))),
        )
        for s in srcs
    }
    signals = await _signals(org, namespace, srcs, standings, details, days=days, now=now)
    t = thresholds()
    return {
        s.source_id: Advice(days, tuple(_moves(standings[s.source_id], signals[s.source_id], t)))
        for s in srcs
    }


async def _write(
    org: str,
    namespace: str,
    srcs: Sequence[KnowledgeSource],
    bodies: Mapping[str, str],
    *,
    at: datetime,
) -> None:
    """One generation of the sources' advice computed `at`: a row per source, its body
    `bodies[source id]`, in one insert."""
    await catalog_store.write_stats(
        [
            catalog_store.stat_row(
                org,
                namespace,
                s.source_id,
                home_namespace=namespace,
                source_name=s.name,
                kind="advice",
                computed_at=at,
                body=bodies[s.source_id],
            )
            for s in srcs
        ]
    )


async def advise_namespace(org: str, namespace: str, srcs: Sequence[KnowledgeSource]) -> int | None:
    """The advice of the namespace's sources `srcs`, one generation of one row per
    source written in one insert, under the namespace's lease (LeaseBusy when another
    replica holds it); the moves written, or None when every source was advised within
    ADVICE_EVERY_S, by another replica since the pass looked. Each statement has
    ADVICE_STATEMENT_S. A failed read of the cards, sync states or signals writes a
    generation of each source's stored advice unchanged (the marker for one with none)
    before the error is raised: the moves stand, none is counted dismissed, and the
    namespace waits a day, where it would go first in every pass while the read kept
    failing."""
    ids = [s.source_id for s in srcs]
    async with leases.cluster_lease(lease_name(org, namespace), ttl_s=LEASE_TTL_S, wait_s=0):
        with query_tag(QUERY_TAG), statement_timeout(ADVICE_STATEMENT_S):
            previous = await catalog_store.newest_of(org, namespace, ids, ("advice",))
            now = utc_now()
            if not any(_due(_at(previous, s.source_id), now) for s in srcs):
                return None
            days = settings.knowledge_mode_advice_window_days
            try:
                advice = await _advice_of(org, namespace, srcs, days=days, now=now)
            except Exception as e:
                log.warning(
                    "mode advice: %s; the stored moves stand for a day",
                    e,
                    extra={"org": org, "namespace": namespace},
                )
                marker = advice_json(Advice(days))
                kept = {
                    sid: row[1] if (row := previous.get((sid, "advice"))) else marker for sid in ids
                }
                await _write(org, namespace, srcs, kept, at=now)
                raise
            await _write(
                org, namespace, srcs, {sid: advice_json(a) for sid, a in advice.items()}, at=now
            )
    issued = dismissed = 0
    for sid, new in advice.items():
        before = _advice(previous.get((sid, "advice")))
        old = {(m.data_set, m.to) for m in before.moves} if before else set()
        now_given = {(m.data_set, m.to) for m in new.moves}
        issued += len(now_given - old)
        dismissed += len(old - now_given)
    metrics.record_mode_advice("issued", issued)
    metrics.record_mode_advice("dismissed", dismissed)
    moves = sum(len(a.moves) for a in advice.values())
    log.info(
        "mode advice computed",
        extra={
            "org": org,
            "namespace": namespace,
            "sources": len(srcs),
            "moves": moves,
        },
    )
    return moves


def _at(rows: Mapping[tuple[str, StatKind], Clocked], source_id: str) -> datetime | None:
    row = rows.get((source_id, "advice"))
    return row[0] if row else None


def _advice(row: Clocked | None) -> Advice | None:
    return parse_advice(row[1]) if row else None


def card_advice(
    row: Clocked | None,
    at: Mapping[str, DataSetMode],
    *,
    admin: bool,
    applicable: bool,
) -> ModeAdvice | None:
    """The newest generation's moves that still apply (`holds`) against each data set's
    mode now (`at`), the figures to a namespace or platform admin (`admin`) alone; None
    when none does."""
    advice = _advice(row)
    if row is None or advice is None:
        return None
    moves = [
        ModeMove(
            data_set=m.data_set,
            current=contract_view.rung_view(m.current),
            to=contract_view.rung_view(m.to),
            reasons=list(m.reasons),
            signals=dict(m.signals) if admin else None,
            applicable=applicable,
        )
        for m in advice.moves
        if (mode := at.get(m.data_set)) is not None and holds(m, mode)
    ]
    if not moves:
        return None
    return ModeAdvice(computed_at=as_aware_utc(row[0]), window_days=advice.window_days, moves=moves)


async def clear(src: KnowledgeSource, applied: Mapping[str, Rung | None]) -> None:
    """After a committed change of the modes of `applied`'s data sets ({data set: the
    rung set, None for a choice removed}), the source's advice without their moves: a new
    generation one millisecond after the one it replaces, so the daily run's clock does
    not move. A move whose target was set counts `applied`, any other `dismissed`. A
    failure is logged, never raised: the change is committed, and the next daily run
    recomputes the advice."""
    try:
        with query_step_tag("mode_advice"):
            rows = await catalog_store.newest_of(
                src.org, src.namespace, [src.source_id], ("advice",)
            )
            row = rows.get((src.source_id, "advice"))
            advice = _advice(row)
            if row is None or advice is None:
                return
            gone = [m for m in advice.moves if m.data_set in applied]
            if not gone:
                return
            await _write(
                src.org,
                src.namespace,
                [src],
                {src.source_id: advice_json(without(advice, list(applied)))},
                at=as_aware_utc(row[0]) + timedelta(milliseconds=1),
            )
        for move in gone:
            metrics.record_mode_advice(
                "applied" if applied[move.data_set] == move.to else "dismissed"
            )
    except Exception as e:  # noqa: BLE001 — the change is committed; the daily run recomputes
        log.warning(
            "mode advice: clearing the advice of a source failed: %s",
            type(e).__name__,
            extra={"org": src.org, "namespace": src.namespace},
        )


def applied_window(before: KnowledgeSource, after: KnowledgeSource) -> dict[str, Rung | None]:
    """{data set: the window set} of a committed update that moved a rolling source's
    window, the mode of its one data set; {} for any other update."""
    window = rolling.rung_of(after)
    if window is None or window == rolling.rung_of(before):
        return {}
    return {contract_choice.DEFAULT_DATA_SET: window}
