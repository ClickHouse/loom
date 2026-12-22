"""A clustered namespace's write assigns its rows' clusters without holding the event
loop (`server/knowledge/app/chunk_writes.py`, `ivf.assign_rows`).

A defect this fails on: the rows' conversion or the products run on the event loop, or
the conversion done in one step that holds the GIL, so every other request of the
process waits for a large batch's assignment.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import numpy as np
import pytest

from server.core.vectors.index import ivf
from server.knowledge.app import chunk_writes, ivf_routers

CLUSTERS, DIM, ROWS = 2048, 1024, 2000
TICK_S = 0.005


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

    monkeypatch.setattr(ivf_routers, "centroids", centroids)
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
    gaps: list[float] = []
    done = asyncio.Event()

    async def ticker() -> None:
        last = time.perf_counter()
        while not done.is_set():
            await asyncio.sleep(TICK_S)
            now = time.perf_counter()
            gaps.append(now - last - TICK_S)
            last = now

    ticking = asyncio.create_task(ticker())
    await asyncio.sleep(TICK_S * 4)
    started = time.perf_counter()
    assigned = await chunk_writes._assigned(rows)  # type: ignore[arg-type]
    elapsed = time.perf_counter() - started
    done.set()
    await ticking

    [(key, placed)] = assigned.items()
    assert key == ("acme", "docs", "m1")
    assert len(placed.cids) == ROWS and placed.band == 64
    assert set(placed.cids) <= set(range(1, CLUSTERS + 1))
    # The loop waits one conversion step at a time: an assignment on the loop, or one
    # converted in a single step, keeps it waiting for most of the assignment. A busy
    # machine slows both alike, so the bound grows with the assignment's own time.
    bound = max(0.05, elapsed / 4)
    assert max(gaps) < bound, f"the loop waited {max(gaps) * 1000:.0f} ms of {elapsed * 1000:.0f}"
