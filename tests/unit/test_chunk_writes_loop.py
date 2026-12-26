"""A clustered namespace's write assigns its rows' clusters without holding the event
loop (`server/knowledge/app/chunk_writes.py`, `ivf.assign_rows`).

A defect this fails on: the assignment run on the event loop, or its conversion of the
rows done in one step that holds the GIL, so every other request of the process waits
for a large batch's conversion.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import numpy as np
import pytest

from server.core.vectors.index import ivf
from server.knowledge.app import chunk_writes, ivf_routers

# Few clusters: the products release the GIL, and a long product on a busy machine
# keeps the loop's thread off a CPU whatever the code does.
CLUSTERS, DIM, ROWS = 256, 1024, 2000
TICK_S = 0.005


def _one_step(vectors: list[list[float]]) -> float:
    """Seconds to convert `vectors` to one array in a single step, which holds the GIL."""
    started = time.perf_counter()
    np.asarray(vectors, dtype=np.float32)
    return time.perf_counter() - started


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
    # What a one-step conversion keeps the loop waiting: the least of three, which a
    # busy machine does not raise.
    stall = min(_one_step([r["embedding"] for r in rows]) for _ in range(3))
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
    assigned = await chunk_writes._assigned(rows)  # type: ignore[arg-type]
    done.set()
    await ticking

    [(key, placed)] = assigned.items()
    assert key == ("acme", "docs", "m1")
    assert len(placed.cids) == ROWS and placed.band == 64
    assert set(placed.cids) <= set(range(1, CLUSTERS + 1))
    # Converted CONVERT_ROWS rows at a time, a tick waits for about two handoffs of the
    # GIL, each a switch interval (5 ms) and one step (about 2 ms); converted in one
    # step, or on the loop, it waits for the whole conversion, some 30 steps.
    assert max(gaps) < stall / 2, (
        f"the loop waited {max(gaps) * 1000:.0f} ms; one step takes {stall * 1000:.0f}"
    )
