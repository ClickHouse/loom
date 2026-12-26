"""Every ClickHouse replica holds every graph loaded, for the tests of the vector read
and its status that are not about the warm gate (`server/core/vectors/index/warm.py`):
the gate's own cases are in tests/unit/test_vector_index_read.py and
tests/unit/test_vector_index_warm.py."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.vectors.index import warm

REPLICA = warm.ReplicaStart("ch-1", 0.0)


def every_graph_warm(monkeypatch: pytest.MonkeyPatch) -> None:
    """One replica, which holds every graph: no replica read reaches a fake client."""

    async def replicas(*, ch: Any = None) -> tuple[warm.ReplicaStart, ...]:
        return (REPLICA,)

    monkeypatch.setattr(warm, "replicas", replicas)
    monkeypatch.setattr(warm, "is_warm", lambda detail, reps: True)
