"""A prefix embedder cuts a batch's vectors off the event loop (server/embedding/prefix.py):
a timer on the loop keeps its time while two thousand 3,072-dimension vectors are cut to the
content width, and each cut is `project`'s, bit for bit, its refusal of a vector shorter
than the prefix included."""

from __future__ import annotations

import math
import threading
import time

import pytest

from server.core.vectors.prefix import CONTENT_DIMS, project
from server.embedding import prefix as prefix_embedder
from server.embedding.prefix import PrefixEmbedder
from tests.unit.loop_lag import worst_lag


class _Served:
    """A served embedder that answers a batch at once, with `vectors` in turn."""

    model_name = "served"
    max_input_tokens = None

    def __init__(self, vectors: list[list[float]], dim: int) -> None:
        self.vectors = vectors
        self.dim = dim

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        return [self.vectors[i % len(self.vectors)] for i in range(len(texts))]


def _bits(vectors: list[list[float]]) -> list[list[str]]:
    return [[x.hex() for x in v] for v in vectors]


async def test_a_batch_is_cut_without_holding_the_event_loop() -> None:
    served = [math.sin(i) for i in range(3072)]
    embedder = PrefixEmbedder(base=_Served([served], 3072), spec=f"prefix:{CONTENT_DIMS}:served")
    start = time.perf_counter()
    got, lag = await worst_lag(embedder.embed_many(["text"] * 2000))
    took = time.perf_counter() - start
    assert len(got) == 2000 and _bits(got[-1:]) == _bits([project(served, CONTENT_DIMS)])
    # Cut on the loop, the batch would stall it for as long as the cuts took.
    assert lag < max(0.1, took / 2), f"the loop stalled {lag * 1000:.0f} ms"


async def test_each_cut_is_projects_own_and_a_short_vector_is_refused_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served = [
        [0.6, 0.8, 0.0, 0.0],
        [3.0, -4.0, 12.0, 1.5],
        # A zero vector is kept as it is, signs included.
        [0.0, -0.0, 0.0, 0.0],
        # A placeholder stays empty.
        [],
    ]
    threads: list[threading.Thread] = []

    def cut(vec: list[float], dim: int) -> list[float]:
        threads.append(threading.current_thread())
        return project(vec, dim)

    monkeypatch.setattr(prefix_embedder, "project", cut)
    embedder = PrefixEmbedder(base=_Served(served, 4), spec="prefix:3:served")
    got = await embedder.embed_many(["a", "b", "c", "d"])
    assert _bits(got) == _bits([project(v, 3) for v in served])
    assert len(threads) == 4 and threading.current_thread() not in threads
    short = PrefixEmbedder(base=_Served([[1.0, 2.0]], 4), spec="prefix:3:served")
    with pytest.raises(ValueError, match="vector of 2 dims cannot be cut to a 3-prefix"):
        await short.embed_many(["e"])
