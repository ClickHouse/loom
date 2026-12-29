"""The fair share of a content shard's embedding drain among orgs
(docs/architecture/content-shards.md#fair-shares-and-budgets): deficit round-robin by
tokens. Pure: no I/O.

Each round gives every org with queued chunks its quantum times its weight; an org takes its
next chunks, newest first, while the tokens they are estimated at fit its deficit. A visit a
batch's limit cuts short is resumed by the next batch without a new quantum, so the batch
size never shortens an org's turn. The tokens of a chunk are known only once its text is
read, so a pick charges each chunk the mean tokens of its org's chunks counted so far (every
org's before the org's first is counted, a whole quantum before any is), and the batch's
count then settles the difference (`settle`): an org that took more than its estimate waits
out the rounds that pay it back. A visit's deficit never passes the org's quantum times its
weight plus one chunk's estimate, the most deficit round-robin lets an org hold, so what an
estimate overcharged comes back only up to that and no org runs ahead on credit. Over a run
each org takes its weight's share of the tokens to within a quantum and what a batch's
estimate missed by. An org whose every queued chunk a pick took starts again from nothing,
and so does every org when a turn starts (`start`).

A pick sees only the chunks its caller read of each org. An org whose read runs out while
more of its chunks are queued ends the pick, its visit resumed once its caller read more, so
a read's size never bounds an org's share.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field


@dataclass
class Fair:
    """One shard's round-robin state, kept by the process holding its drain: each org's
    deficit in tokens, the org visited last, the org whose visit was cut short, which the
    next pick resumes without a new quantum, and the tokens and chunks counted of each
    org."""

    deficits: dict[int, float] = field(default_factory=dict)
    last: int = 0
    resume: int | None = None
    tokens: Counter[int] = field(default_factory=Counter)
    chunks: Counter[int] = field(default_factory=Counter)

    def start(self) -> None:
        """Start a turn with every org from nothing: what this process's last turn on the
        shard left is stale once others drained it. The rotation and the counts stay."""
        self.deficits.clear()
        self.resume = None

    def estimate(self, org: int, quantum: float) -> float:
        """The tokens a chunk of `org` is estimated at before its text is read."""
        if self.chunks[org]:
            return self.tokens[org] / self.chunks[org]
        counted = self.chunks.total()
        return self.tokens.total() / counted if counted else quantum

    def pick[T](
        self,
        queued: Mapping[int, Sequence[T]],
        weights: Mapping[int, float],
        *,
        quantum: float,
        limit: int,
        whole: Collection[int],
    ) -> list[T]:
        """At most `limit` of `queued` (each org's chunks read, newest first), each charged
        its org's estimate, in rounds that resume the visit cut short last, then go on from
        the org after the one visited last. `whole`: the orgs whose every queued chunk
        `queued` holds; one whose chunks a pick takes all of keeps no deficit, and any other
        org whose chunks run out ends the pick, so its caller reads more of them first."""
        orgs = sorted(queued, key=lambda org: (org <= self.last, org))
        resumed = self.resume if self.resume in queued else None
        if resumed is not None:
            orgs = [resumed, *(o for o in orgs if o != resumed)]
        self.resume = None
        estimates = {o: self.estimate(o, quantum) for o in orgs}
        quanta = {o: quantum * weights.get(o, 1.0) for o in orgs}
        at = dict.fromkeys(orgs, 0)
        taken: list[T] = []
        while len(taken) < limit:
            live = [o for o in orgs if at[o] < len(queued[o])]
            if not live:
                break
            if resumed is None:
                self._skip_empty_rounds(live, quanta, estimates)
            for org in orgs:
                chunks = queued[org]
                if len(taken) >= limit:
                    break
                if at[org] >= len(chunks):
                    continue
                estimate = estimates[org]
                deficit = self.deficits.get(org, 0.0)
                if org == resumed:
                    resumed = None
                else:
                    deficit += quanta[org]
                deficit = min(deficit, quanta[org] + estimate)
                while at[org] < len(chunks) and deficit >= estimate and len(taken) < limit:
                    taken.append(chunks[at[org]])
                    at[org] += 1
                    deficit -= estimate
                self.deficits[org] = deficit
                self.last = org
                if deficit >= estimate and (at[org] < len(chunks) or org not in whole):
                    self.resume = org
                if at[org] >= len(chunks) and org not in whole:
                    return self._end(taken, queued, at, whole)
        return self._end(taken, queued, at, whole)

    def _skip_empty_rounds(
        self, live: Sequence[int], quanta: Mapping[int, float], estimates: Mapping[int, float]
    ) -> None:
        """Add at once the quanta of the rounds in which no org of `live` would reach its
        estimate, so a pick takes as many steps however small the weights are."""
        rounds = min(
            math.ceil((estimates[o] - self.deficits.get(o, 0.0)) / quanta[o]) for o in live
        )
        if rounds > 1:
            for o in live:
                self.deficits[o] = self.deficits.get(o, 0.0) + (rounds - 1) * quanta[o]

    def _end[T](
        self,
        taken: list[T],
        queued: Mapping[int, Sequence[T]],
        at: Mapping[int, int],
        whole: Collection[int],
    ) -> list[T]:
        for org, n in at.items():
            if n >= len(queued[org]) and org in whole:
                self.deficits.pop(org, None)
                if self.resume == org:
                    self.resume = None
        return taken

    def settle(
        self,
        picked: Mapping[int, int],
        sent: Mapping[int, int],
        tokens: Mapping[int, int],
        quantum: float,
    ) -> None:
        """Settle a batch: each org's `picked` chunks, each charged its estimate when picked,
        at the `tokens` by org that the text of its `sent` chunks counts; then count those
        chunks and tokens in the org's estimate."""
        for org, n in picked.items():
            if org in self.deficits:
                self.deficits[org] += n * self.estimate(org, quantum) - tokens.get(org, 0)
        self.chunks.update(sent)
        self.tokens.update(tokens)
