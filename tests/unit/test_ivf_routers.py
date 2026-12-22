"""The centroids a document namespace's `ivf` reads and writes route by
(`server/knowledge/app/ivf_routers.py`): one load per (namespace, model, generation),
shared by the callers that miss together and kept, a failed one remembered as none.

A defect these fail on: callers that miss together each reading the generation; a load
that fails failing the read or the write that asked; and a newer serving generation
answered with the centroids of the one before.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import numpy as np
import pytest

from server.core.vectors.index import budget, ivf
from server.knowledge.app import ivf_routers

ORG, NS, MODEL = "acme", "docs", "m1"


def _cents(generation: int) -> ivf.Centroids:
    return ivf.Centroids(
        generation=generation,
        matrix=np.eye(2, dtype=np.float32),
        ids=np.asarray([1, 2], dtype=np.uint32),
        sizes={1: 1, 2: 1, 0: 0},
        band=0,
    )


class _Store:
    """The serving generation, and `_load` answers that wait for `release`."""

    def __init__(self) -> None:
        self.generation = 2
        self.loads: list[int] = []
        self.fail = False
        self.release = asyncio.Event()

    async def serving_generation(self, org: str, namespace: str) -> int:
        return self.generation

    async def load(self, org: str, namespace: str, model: str, generation: int) -> Any:
        self.loads.append(generation)
        await self.release.wait()
        if self.fail:
            raise ConnectionError("store unreachable")
        return _cents(generation)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Store]:
    s = _Store()
    monkeypatch.setattr(budget, "switched_off", lambda: False)
    monkeypatch.setattr(ivf_routers, "serving_generation", s.serving_generation)
    monkeypatch.setattr(ivf_routers, "_load", s.load)
    ivf_routers.reset_cache()
    yield s
    ivf_routers.reset_cache()


async def test_callers_that_miss_together_share_one_load(store: _Store) -> None:
    waiting = [asyncio.create_task(ivf_routers.centroids(ORG, NS, MODEL)) for _ in range(8)]
    await asyncio.sleep(0)
    store.release.set()

    got = await asyncio.gather(*waiting)

    assert store.loads == [2]
    assert all(c is got[0] and c is not None and c.generation == 2 for c in got)
    # kept: a later caller reads no generation
    assert await ivf_routers.centroids(ORG, NS, MODEL) is got[0]
    assert store.loads == [2]


async def test_a_failed_load_answers_none_and_is_remembered(store: _Store) -> None:
    store.fail = True
    store.release.set()

    assert await ivf_routers.centroids(ORG, NS, MODEL) is None
    assert await ivf_routers.centroids(ORG, NS, MODEL) is None
    assert store.loads == [2]


async def test_a_newer_serving_generation_is_loaded_apart(store: _Store) -> None:
    store.release.set()
    assert (await ivf_routers.centroids(ORG, NS, MODEL)).generation == 2  # type: ignore[union-attr]

    store.generation = 3

    assert (await ivf_routers.centroids(ORG, NS, MODEL)).generation == 3  # type: ignore[union-attr]
    assert store.loads == [2, 3]
