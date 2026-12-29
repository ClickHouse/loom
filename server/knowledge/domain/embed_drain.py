"""The fair share of a content shard's embedding drain among orgs
(docs/architecture/content-shards.md#fair-shares-and-budgets): deficit round-robin by
tokens. Pure: no I/O.

Each round gives every org with queued chunks its quantum times its weight; an org takes its
next chunks, newest first, while the tokens they are estimated at fit its deficit. A visit a
batch's limit cuts short is resumed by the next batch without a new quantum, so the batch
size never shortens an org's turn. The tokens of a chunk are known only once its text is
read, so a pick charges each chunk the mean tokens of the chunks the shard's drain has
counted (a whole quantum before the first), and the batch's count then settles the
difference (`charge`): an org that took more than its estimate waits out the rounds that pay
it back. Over a run each org takes its weight's share of the tokens to within a quantum and
what a batch's estimate missed by. An org whose every queued chunk a pick took starts again
from nothing.

A pick sees only the chunks its caller read of each org. An org whose read runs out while
more of its chunks are queued ends the pick, its visit resumed once its caller read more, so
a read's size never bounds an org's share.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field


@dataclass
class Fair:
    """One shard's round-robin state, kept by the process holding its drain: each org's
    deficit in tokens, the org visited last, the org whose visit was cut short, which the
    next pick resumes without a new quantum, and the tokens and chunks counted so far."""

    deficits: dict[int, float] = field(default_factory=dict)
    last: int = 0
    resume: int | None = None
    tokens: int = 0
    chunks: int = 0

    def estimate(self, quantum: float) -> float:
        """The tokens a chunk is estimated at before its text is read."""
        return self.tokens / self.chunks if self.chunks else quantum

    def pick[T](
        self,
        queued: Mapping[int, Sequence[T]],
        weights: Mapping[int, float],
        *,
        quantum: float,
        estimate: float,
        limit: int,
        whole: Collection[int],
    ) -> list[T]:
        """At most `limit` of `queued` (each org's chunks read, newest first), each charged
        `estimate` tokens, in rounds that resume the visit cut short last, then go on from
        the org after the one visited last. `whole`: the orgs whose every queued chunk
        `queued` holds; one whose chunks a pick takes all of keeps no deficit, and any other
        org whose chunks run out ends the pick, so its caller reads more of them first."""
        orgs = sorted(queued, key=lambda org: (org <= self.last, org))
        resumed = self.resume if self.resume in queued else None
        if resumed is not None:
            orgs = [resumed, *(o for o in orgs if o != resumed)]
        self.resume = None
        at = dict.fromkeys(orgs, 0)
        taken: list[T] = []
        while len(taken) < limit:
            live = [o for o in orgs if at[o] < len(queued[o])]
            if not live:
                break
            if resumed is None:
                self._skip_empty_rounds(live, weights, quantum, estimate)
            for org in orgs:
                chunks = queued[org]
                if len(taken) >= limit:
                    break
                if at[org] >= len(chunks):
                    continue
                deficit = self.deficits.get(org, 0.0)
                if org == resumed:
                    resumed = None
                else:
                    deficit += quantum * weights.get(org, 1.0)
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
        self, live: Sequence[int], weights: Mapping[int, float], quantum: float, estimate: float
    ) -> None:
        """Add at once the quanta of the rounds in which no org of `live` would reach
        `estimate`, so a pick takes as many steps however small the weights are."""
        rounds = min(
            math.ceil((estimate - self.deficits.get(o, 0.0)) / (quantum * weights.get(o, 1.0)))
            for o in live
        )
        if rounds > 1:
            for o in live:
                self.deficits[o] = self.deficits.get(o, 0.0) + (rounds - 1) * quantum * weights.get(
                    o, 1.0
                )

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

    def charge(self, picked: Mapping[int, int], tokens: Mapping[int, int], estimate: float) -> None:
        """Settle each org's picks, `picked` chunks by org each charged `estimate` when
        picked, at the `tokens` by org that the text of those it sent counts."""
        for org, n in picked.items():
            if org in self.deficits:
                self.deficits[org] += n * estimate - tokens.get(org, 0)

    def count(self, chunks: int, tokens: int) -> None:
        """Count `chunks` sent, of `tokens` in all, in the mean a chunk is estimated at."""
        self.chunks += chunks
        self.tokens += tokens
