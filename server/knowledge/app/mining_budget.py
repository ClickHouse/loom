"""A source's daily decision mining budget within one pass of the `decision_mining`
worker (docs/features/knowledge.md#mining-decisions).

A source's turn reads its spend of the UTC day once, under the source's mining lease and
with sequential consistency (`TurnBudget.open`), adds every spend it records
(`TurnBudget.record`) and checks the allowance before each document (`TurnBudget.left`):
one document's spend counts before the next starts, and a turn never mines on a read that
misses what another process's turn of the source wrote before it let the lease go. A
document started under the budget finishes even past it: a source overshoots by at most
one document's spend. Before a pass chooses rows it reads the day's spend of every
source of an org at once (`spent`), so the queued rows of a source with nothing left are
not chosen again that day. Only mining and its lineage calls count against the budget: a
re-derivation's call is booked on the same rows under its own kind and removal
(`record_rederive`), which the budget leaves out.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime

from server.core.ch import sequential_reads
from server.knowledge.domain.mining import QUEUED_PAUSED, QUEUED_SPENT
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import mining_spend
from server.observability import metrics


@dataclass(frozen=True, slots=True)
class Allowance:
    """What a source may still spend today, and why it may not mine: '' while it may,
    QUEUED_SPENT once its budget is spent, QUEUED_PAUSED at a budget of 0."""

    left_usd: float
    reason: str


@dataclass(slots=True)
class TurnBudget:
    """One source's budget for one turn: the day's spend read when the turn opened it and
    what the turn has recorded since."""

    org: str
    namespace: str
    source_id: str
    budget_usd: float
    day: date  # the turn's UTC day
    spent_usd: float  # the day's budgeted spend when the turn read it
    turn_usd: float = 0.0  # the spend this turn recorded for the source

    @classmethod
    async def open(
        cls, org: str, namespace: str, source_id: str, budget_usd: float, now: datetime
    ) -> TurnBudget:
        """The source's budget for a turn on the UTC day of `now`: one keyed read of its
        spend that day, on every replica's writes, since the turn of another process that
        held the lease before may have written its spend on another; none at a budget of 0,
        which pauses its mining whatever was spent."""
        day = utc_day(now)
        spent = 0.0
        if budget_usd > 0:
            with sequential_reads():
                read = await mining_spend.for_day(org, [(namespace, source_id)], day)
            spent = read.get(source_id, 0.0)
        return cls(org, namespace, source_id, budget_usd, day, spent)

    def left(self) -> Allowance:
        """The allowance before the next document."""
        if self.budget_usd <= 0:
            return Allowance(0.0, QUEUED_PAUSED)
        # Rounded past the six places spend is kept to, so summed float noise never leaves
        # a spent budget a sliver to start one more document with.
        left = round(self.budget_usd - (self.spent_usd + self.turn_usd), 9)
        return Allowance(left, QUEUED_SPENT if left <= 0 else "")

    async def record(self, spends: Mapping[str, tuple[float, int]]) -> None:
        """Add one document's spend, its USD and model calls by kind, to the source's day:
        every kind counted for the rest of the turn before their rows are written, in one
        insert, so a write that fails still holds the turn to the budget. A kind with
        nothing to add writes no row."""
        spent = {
            kind: (usd, calls) for kind, (usd, calls) in spends.items() if usd > 0 or calls > 0
        }
        if not spent:
            return
        for kind, (usd, _calls) in spent.items():
            self.turn_usd += usd
            metrics.record_decision_mining_spend(kind, usd)
        await mining_spend.add(self.org, self.namespace, self.source_id, self.day, spent)


def utc_day(now: datetime) -> date:
    return now.astimezone(UTC).date()


async def spent(
    org: str, budgets: Iterable[tuple[str, str, float]], now: datetime
) -> frozenset[str]:
    """The sources of `budgets` (namespace, source id, daily budget in USD) with nothing
    left to spend on the UTC day of `now`, a budget of 0 included: one read of the day's
    spend for all of them."""
    wanted = list(budgets)
    day = utc_day(now)
    read = await mining_spend.for_day(org, [(ns, sid) for ns, sid, usd in wanted if usd > 0], day)
    return frozenset(
        sid
        for ns, sid, usd in wanted
        if TurnBudget(org, ns, sid, usd, day, read.get(sid, 0.0)).left().reason
    )


async def record_rederive(
    org: str, src: KnowledgeSource, usd: float, calls: int, removal_id: str
) -> None:
    """A re-derivation's spend on `src`'s spend rows of the UTC day, kind `rederive`,
    under the removal `removal_id`: one row, which no mining budget counts."""
    await mining_spend.add(
        org,
        src.namespace,
        src.source_id,
        utc_day(datetime.now(UTC)),
        {mining_spend.REDERIVE: (usd, calls)},
        removal_id=removal_id,
    )


__all__ = ["Allowance", "TurnBudget", "record_rederive", "spent", "utc_day"]
