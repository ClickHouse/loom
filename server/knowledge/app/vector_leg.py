"""A content search's vector leg and its rescoring
(docs/architecture/content-shards.md#the-vector-leg). Postgres mode only: ClickHouse-only
and Loom Lite keep main's vector paths and never call this module.

Each shard in scope scores every slice of the scope it holds inside its candidate statement
(`content_search`): a slice at or below `content_exhaustive_rows` code rows, or with no
complete generation, has every code row of one generation scored, and a larger one the code
rows of the lists `content_probe_table` gives it (`plan`). The caller's access bitmaps are
tested while the codes are scanned. Its best `keep` candidates come back with the last
one's code score as the shard's bound (`shard_candidates`).

The union of every shard's candidates is rescored by int8 in rounds of
`content_rescore_round` (`rescore_rounds`): each round sends one keyed statement to each
shard that holds any of its candidates, all at once. After each round rescoring stops once
the rounds have sent the search's fusion depth and the best unrescored candidate cannot
reach the 10th rescored score (`vector_lists.rescoring_done`), counting a shard whose
returned candidates are all rescored at its bound, or once they have sent
`content_rescore_limit` candidates. A candidate counts once sent, answered or not, so a
shard that never answers does not keep the rounds going. A drained shard is asked for its
candidates below its bound when the next round may need them, and no round starts past the
search's cut-off.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass

from server.knowledge.domain import vector_lists
from server.knowledge.domain.vector_lists import Candidate, Rescored, Slice, SliceStats
from server.settings import settings
from server.settings.catalog import parse_probe_table


@dataclass(frozen=True)
class Plan:
    """How the leg reads a shard's slices: each one's probes, and the coarse lists a slice
    that probes chooses its fine lists under, both from one read of
    `content_probe_table`; or, for a whole-org search the org's lists serve, those of the
    org's lists it reads (`org_lists`), which every slice shares."""

    slices: list[Slice]
    coarse: int
    org_lists: tuple[int, ...] | None = None


def plan(
    stats: Mapping[int, SliceStats],
    *,
    slice_count: int,
    filter_shares: Mapping[int, float] | None = None,
) -> Plan:
    """How the leg reads each slice of `stats` when the scope holds `slice_count` slices in
    all, under the request's filter, of the estimated share `filter_shares` names for each
    slice's namespace (1 for one it does not name)."""
    shares = filter_shares or {}
    table = parse_probe_table(settings.content_probe_table)
    slices = [
        vector_lists.plan(
            s,
            slice_count=slice_count,
            filter_share=shares.get(s.ns_id, 1.0),
            table=table,
            exhaustive_rows=settings.content_exhaustive_rows,
        )
        for _, s in sorted(stats.items())
    ]
    return Plan(slices, table.coarse)


def keep(shards: int) -> int:
    """The candidates each shard returns when the scope spans `shards` shards."""
    return vector_lists.shard_keep(
        shards, round_=settings.content_rescore_round, limit=settings.content_rescore_limit
    )


@dataclass(frozen=True)
class ShardCandidates:
    """A shard's candidates, best first, each chunk once, and its bound: its statement's
    last row's code score when it returned as many rows as it was asked for, which its
    unreturned ones score at most, None when it returned every one."""

    shard: int
    candidates: list[Candidate]
    bound: int | None
    # The last row the statement returned, which a follow-up reads past.
    last: Candidate | None = None


def shard_candidates(
    shard: int, rows: Sequence[Candidate], wanted: int, served: Collection[int]
) -> ShardCandidates:
    """A shard's candidates from the rows of its statement, which was asked for `wanted`,
    those of the namespaces of `served` alone. The bound counts every row the statement
    returned: a chunk's two rows under two groups both, and those of a namespace the search
    does not serve, whose rows the shard's unreturned ones may follow."""
    bound = rows[-1].code if len(rows) >= wanted else None
    found: dict[tuple[int, bytes, int, int], Candidate] = {}
    for c in rows:
        if c.ns_id in served:
            found.setdefault(c.key, c)
    return ShardCandidates(shard, list(found.values()), bound, rows[-1] if rows else None)


# One shard's rescoring statement over its part of a round.
type Send = Callable[[int, Sequence[Candidate]], Awaitable[list[Rescored]]]


async def rescore_round(batch: Sequence[Candidate], send: Send) -> list[Rescored]:
    """Rescore `batch`: one keyed statement to each shard holding any of it, all sent at
    once by `send`."""
    by_shard: dict[int, list[Candidate]] = {}
    for c in batch:
        by_shard.setdefault(c.shard, []).append(c)
    answers = await asyncio.gather(*(send(s, part) for s, part in sorted(by_shard.items())))
    return [r for answer in answers for r in answer]


def _drained(shards: Collection[ShardCandidates], left: Counter[int]) -> list[ShardCandidates]:
    """The shards whose returned candidates are all rescored and that hold more."""
    return [s for s in shards if s.bound is not None and not left[s.shard]]


def _best_unrescored(
    union: Sequence[Candidate], sent: int, left: Counter[int], shards: Collection[ShardCandidates]
) -> int | None:
    """The best code score a candidate not yet rescored may have: the union's next one, or
    the bound of a shard whose returned candidates are all rescored, where that is higher."""
    found = [union[sent].code] if sent < len(union) else []
    found += [s.bound for s in _drained(shards, left) if s.bound is not None]
    return max(found, default=None)


@dataclass(frozen=True)
class Rescoring:
    """What the rounds rescored, best first, equal scores by key, and whether `until` cut
    them before rescoring stopped."""

    rescored: list[Rescored]
    cut: bool = False


# A shard's candidates below its last row: what a round asks a drained shard for.
type More = Callable[[ShardCandidates], Awaitable[ShardCandidates]]


async def _follow_up(
    union: list[Candidate],
    sent: int,
    left: Counter[int],
    shards: dict[int, ShardCandidates],
    more: More,
) -> list[Candidate]:
    """The union with the candidates of each drained shard that the next round may need:
    one with a bound at least the code score of the last candidate the round would take
    (or with the union spent) is asked once for its candidates below its last row. The
    union's unrescored part is sorted again."""
    end = sent + settings.content_rescore_round - 1
    floor = union[end].code if end < len(union) else None
    needed = [
        s
        for s in _drained(shards.values(), left)
        if floor is None or (s.bound is not None and s.bound >= floor)
    ]
    if not needed:
        return union
    found = await asyncio.gather(*(more(s) for s in needed))
    fresh: list[Candidate] = []
    for old, new in zip(needed, found, strict=True):
        held = old.candidates + new.candidates
        shards[old.shard] = ShardCandidates(old.shard, held, new.bound, new.last or old.last)
        left[old.shard] += len(new.candidates)
        fresh += new.candidates
    return union[:sent] + sorted(union[sent:] + fresh, key=vector_lists.by_code)


async def rescore_rounds(
    shards: Sequence[ShardCandidates],
    *,
    send: Send,
    more: More | None = None,
    until: float | None = None,
    least: int = 0,
) -> Rescoring:
    """Rescore the union of `shards`' candidates by int8 in rounds, best code score first,
    each shard's part of a round sent by `send`, until `least` candidates are sent and the
    stopping rule holds, or `content_rescore_limit` candidates are sent. With `more`, a
    round that may need a drained shard's unreturned candidates asks it for them first
    (`_follow_up`). Once the monotonic clock passes `until` no round starts and no shard is
    asked for more."""
    held = {s.shard: s for s in shards}
    union = sorted((c for s in shards for c in s.candidates), key=vector_lists.by_code)
    left = Counter(c.shard for c in union)
    limit, size = settings.content_rescore_limit, settings.content_rescore_round
    done: list[Rescored] = []
    sent = 0
    cut = False
    while sent < limit:
        if sent >= len(union) and (more is None or not _drained(held.values(), left)):
            break
        if until is not None and time.monotonic() >= until:
            cut = True
            break
        if more is not None:
            union = await _follow_up(union, sent, left, held, more)
            if sent >= len(union):
                break
        batch = union[sent : min(sent + size, limit)]
        sent += len(batch)
        left.subtract(c.shard for c in batch)
        done += await rescore_round(batch, send)
        if sent >= least and vector_lists.rescoring_done(
            [r.candidate.code for r in done],
            [r.score for r in done],
            _best_unrescored(union, sent, left, held.values()),
            margin=settings.content_rescore_margin,
        ):
            break
    return Rescoring(sorted(done, key=lambda r: (-r.score, r.candidate.key)), cut)


__all__ = [
    "More",
    "Plan",
    "Rescoring",
    "Send",
    "ShardCandidates",
    "keep",
    "plan",
    "rescore_round",
    "rescore_rounds",
    "shard_candidates",
]
