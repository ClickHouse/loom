"""A clustered namespace's write assigns its rows' clusters without holding the event
loop (`server/knowledge/app/chunk_writes.py`, `ivf.assign_rows`).

A defect this fails on: the assignment run on the event loop, or its conversion of the
rows done in one step that holds the GIL, so every other request of the process waits
for a large batch's conversion.
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from typing import Any

import numpy as np
import pytest

from server.core.vectors.index import ivf
from server.knowledge.app import chunk_writes, ivf_routers

CLUSTERS, DIM, ROWS = 16, 8, 2000


class _Rows:
    """Vectors that record how many rows each slice of a conversion takes."""

    def __init__(self, rows: Sequence[Sequence[float]]) -> None:
        self.rows = list(rows)
        self.steps: list[int] = []

    def __len__(self) -> int:
        return len(self.rows)

    def __getitem__(self, at: slice) -> list[Sequence[float]]:
        taken = self.rows[at]
        self.steps.append(len(taken))
        return taken


async def test_assigning_a_large_batch_leaves_the_loop_free(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rng = np.random.default_rng(1)
    cents = ivf.Centroids(
        generation=1,
        matrix=ivf.unit_rows(rng.standard_normal((CLUSTERS, DIM)).astype(np.float32)),
        ids=np.arange(1, CLUSTERS + 1, dtype=np.uint32),
        sizes={},
        band=64,
    )

    async def centroids(*_: Any, **__: Any) -> ivf.Centroids:
        return cents

    assign_rows = ivf.assign_rows
    converted: list[_Rows] = []
    threads: list[int] = []

    def recorded(vectors: Sequence[Sequence[float]], centroids: ivf.Centroids) -> list[int]:
        threads.append(threading.get_ident())
        converted.append(_Rows(vectors))
        return assign_rows(converted[-1], centroids)  # type: ignore[arg-type]

    monkeypatch.setattr(ivf_routers, "centroids", centroids)
    monkeypatch.setattr(ivf, "assign_rows", recorded)
    rows = [
        {
            "org": "acme",
            "namespace": "docs",
            "embedding_model": "m1",
            "embedding_dim": DIM,
            "embedding": rng.standard_normal(DIM).tolist(),
        }
        for _ in range(ROWS)
    ]

    assigned = await chunk_writes._assigned(rows)  # type: ignore[arg-type]

    [(key, placed)] = assigned.items()
    assert key == ("acme", "docs", "m1")
    assert len(placed.cids) == ROWS and placed.band == 64
    assert set(placed.cids) <= set(range(1, CLUSTERS + 1))
    # Off the loop's thread, converted CONVERT_ROWS rows at a time: the loop takes the
    # GIL back between two steps, never waiting for the whole batch's conversion.
    assert threads and threading.get_ident() not in threads
    [steps] = [c.steps for c in converted]
    assert sum(steps) == ROWS and max(steps) <= ivf.CONVERT_ROWS < ROWS
