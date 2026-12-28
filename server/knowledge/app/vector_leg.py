"""A content search's vector leg and its rescoring
(docs/architecture/content-shards.md#the-vector-leg). Postgres mode only: ClickHouse-only
and Loom Lite keep main's vector paths and never call this module.

Each shard in scope answers one statement over every slice of the scope it holds
(`candidates`): a slice at or below `content_exhaustive_rows` code rows, or with no complete
generation, has every code row of one generation scored, and a larger one the code rows of
the lists `content_probe_table` gives it (`vector_lists.plan`). The caller's access bitmaps
are tested while the codes are scanned, and the statement reads no table by key. Its best
`vector_lists.shard_keep` candidates come back with the last one's code score as the
shard's bound.

The union of every shard's candidates is rescored by int8 in rounds of
`content_rescore_round` (`rescore`): each round sends one keyed statement to each shard that
holds any of its candidates, all at once, to the shard's search service. After each round
rescoring stops once the best unrescored candidate cannot reach the 10th rescored score
(`vector_lists.rescoring_done`), counting a shard whose returned candidates are all rescored
at its bound, or at `content_rescore_limit` candidates.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from server.core import content_directory
from server.knowledge.domain import vector_lists
from server.knowledge.domain.access_groups import AccessScope
from server.knowledge.domain.vector_lists import Candidate, Rescored, Slice, SliceStats
from server.knowledge.store import vector_codes as store
from server.knowledge.store.vector_codes import LegQuery
from server.settings import settings
from server.settings.catalog import parse_probe_table


@dataclass(frozen=True)
class Plan:
    """How the leg reads a shard's slices: each one's probes, and the coarse lists a slice
    that probes chooses its fine lists under, both from one read of
    `content_probe_table`."""

    slices: list[Slice]
    coarse: int


def plan(stats: Mapping[int, SliceStats], *, slice_count: int, filter_share: float = 1.0) -> Plan:
    """How the leg reads each slice of `stats` when the scope holds `slice_count` slices in
    all, under the request's filter of estimated share `filter_share`."""
    table = parse_probe_table(settings.content_probe_table)
    slices = [
        vector_lists.plan(
            s,
            slice_count=slice_count,
            filter_share=filter_share,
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


async def candidates(
    shard: int,
    org_id: int,
    planned: Plan,
    queries: Mapping[str, LegQuery],
    scope: AccessScope,
    *,
    shards: int,
    shown: Collection[UUID] = (),
) -> ShardCandidates:
    """The leg's statement over the slices `planned` of `shard`, on its warehouse's search
    service, when the scope spans `shards` shards."""
    wanted = keep(shards)
    sql, params, run_with = store.leg_sql(
        org_id, planned.slices, queries, scope, keep=wanted, coarse=planned.coarse, shown=shown
    )
    client = await content_directory.search_client(shard)
    rows = await store.leg(client, shard, sql, params, run_with)
    # The bound counts every row the statement returned, a chunk's two rows under two
    # groups both; the candidates hold the chunk once.
    bound = rows[-1].code if len(rows) >= wanted else None
    found: dict[tuple[int, bytes, int, int], Candidate] = {}
    for c in rows:
        found.setdefault(c.key, c)
    return ShardCandidates(shard, list(found.values()), bound)


async def rescore_round(
    org_id: int, batch: Sequence[Candidate], queries: Mapping[str, LegQuery]
) -> list[Rescored]:
    """Rescore `batch`: one keyed statement to each shard holding any of it, on the shard's
    search service, all sent at once."""
    by_shard: dict[int, list[Candidate]] = {}
    for c in batch:
        by_shard.setdefault(c.shard, []).append(c)
    answers = await asyncio.gather(
        *(_rescore_shard(s, org_id, part, queries) for s, part in sorted(by_shard.items()))
    )
    return [r for answer in answers for r in answer]


async def _rescore_shard(
    shard: int, org_id: int, part: Sequence[Candidate], queries: Mapping[str, LegQuery]
) -> list[Rescored]:
    client = await content_directory.search_client(shard)
    return await store.rescore(client, org_id, part, queries)


def _best_unrescored(
    union: Sequence[Candidate], sent: int, left: Counter[int], shards: Sequence[ShardCandidates]
) -> int | None:
    """The best code score a candidate not yet rescored may have: the union's next one, or
    the bound of a shard whose returned candidates are all rescored, where that is higher."""
    found = [union[sent].code] if sent < len(union) else []
    found += [s.bound for s in shards if s.bound is not None and not left[s.shard]]
    return max(found, default=None)


async def rescore(
    org_id: int, shards: Sequence[ShardCandidates], queries: Mapping[str, LegQuery]
) -> list[Rescored]:
    """Rescore the union of `shards`' candidates by int8 in rounds, best code score first,
    until the stopping rule holds or `content_rescore_limit` candidates are rescored: the
    rescored, best first, equal scores by key."""
    union = sorted((c for s in shards for c in s.candidates), key=vector_lists.by_code)
    left = Counter(c.shard for c in union)
    limit, size = settings.content_rescore_limit, settings.content_rescore_round
    done: list[Rescored] = []
    sent = 0
    while sent < min(len(union), limit):
        batch = union[sent : min(sent + size, limit)]
        sent += len(batch)
        left.subtract(c.shard for c in batch)
        done += await rescore_round(org_id, batch, queries)
        best = _best_unrescored(union, sent, left, shards)
        if vector_lists.rescoring_done(
            [r.candidate.code for r in done],
            [r.score for r in done],
            best,
            margin=settings.content_rescore_margin,
        ):
            break
    return sorted(done, key=lambda r: (-r.score, r.candidate.key))


__all__ = ["Plan", "ShardCandidates", "candidates", "keep", "plan", "rescore", "rescore_round"]
