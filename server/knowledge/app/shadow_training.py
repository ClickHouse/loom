"""The training of a derived shadow's clusters within its label sets, of documents and of
memories: each planned set's centroids by mini-batch k-means on a sample of the set's
own rows, which each class's copy draws (`SetSampler`). The documents build
(`server/knowledge/app/shadow_clusters.py`) and the memory build
(`server/memory/app/shadow_clusters.py`) write what it returns as one generation.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping, Sequence
from typing import Protocol

import numpy as np

from server.core.vectors.index import ivf
from server.knowledge.domain import shadow_clusters as domain
from server.workers import pass_context


class SetSampler(Protocol):
    """The `sample_set` of a class's copy, the documents' or the memory build's: up to
    `rows` of the `of` vectors of `dim` values of one label set of the shadow, picked by
    their key's hash under `seed`."""

    async def __call__(
        self,
        org: str,
        shadow: str,
        /,
        *,
        model: str,
        dim: int,
        set_id: int,
        rows: int,
        of: int,
        seed: int,
    ) -> np.ndarray: ...


async def train_sets(
    org: str,
    shadow: str,
    planned: Sequence[domain.SetRun],
    rows: Mapping[int, int],
    *,
    model: str,
    dim: int,
    generation: int,
    deadline: float,
    sample: SetSampler,
) -> domain.Trained | None:
    """The centroids of each planned set, trained by mini-batch k-means on a sample of
    the set's own rows drawn under `generation` by `sample`, each set's share of the time
    left before `deadline`; the sets' runs of ids laid again from the first planned id,
    as many as each set's sample took. None when no set's sample gave two clusters."""
    if not planned:
        return None
    at = planned[0].first
    runs: list[domain.SetRun] = []
    matrices: list[np.ndarray] = []
    counts: list[int] = []
    sampled = 0
    for i, run in enumerate(planned):
        vectors = await sample(
            org,
            shadow,
            model=model,
            dim=dim,
            set_id=run.set_id,
            rows=ivf.sample_rows_for(run.clusters),
            of=rows[run.set_id],
            seed=generation,
        )
        k = min(run.clusters, len(vectors))
        if k < 2:
            continue
        now = time.monotonic()
        share = now + max(0.0, deadline - now) / (len(planned) - i)
        result = await asyncio.to_thread(
            ivf.train, vectors, k, seed=generation, deadline=share, stop=pass_context.check_stop
        )
        taken = max(1, int(result.counts.sum()))
        runs.append(domain.SetRun(run.set_id, at, at + k - 1))
        matrices.append(result.centroids)
        counts += [round(int(c) * rows[run.set_id] / taken) for c in result.counts]
        sampled += len(vectors)
        at += k
    if not runs:
        return None
    ids = np.arange(runs[0].first, at, dtype=np.uint32)
    return domain.Trained(runs, ids, np.vstack(matrices), counts, sampled)
