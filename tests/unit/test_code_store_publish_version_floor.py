"""A publication's rows carry a version above the mark an open sweep generation holds, whatever
the publishing host's clock says: a store row at or below `mark_version` that nothing names is
reclaimable, and the sweep may run on a host whose clock is ahead."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import erasing, store_publish
from server.code.store.index.store_reclaim import Mark
from server.core import leases


class _Repo:
    def __init__(self, mark: Mark) -> None:
        self.mark = mark
        self.versions: list[int] = []

    async def pin_store_paths(self, *_a: Any) -> None:
        return None

    async def store_mark(self, org: str, store: str) -> Mark:
        return self.mark

    async def publish_store_rows(self, *_a: Any, floor: int, version: int, **_k: Any) -> int:
        self.versions.append(version)
        return 0

    async def publish_member_rows(self, *_a: Any, version: int, **_k: Any) -> int:
        self.versions.append(version)
        return 0

    async def publish_member_tombstones(self, *_a: Any, version: int, **_k: Any) -> int:
        self.versions.append(version)
        return 0

    async def publish_gaps(self, *_a: Any, **_k: Any) -> dict[str, int]:
        return {}


@pytest.fixture(autouse=True)
def _world(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def _lease(*_a: Any, **_k: Any) -> Any:
        yield

    monkeypatch.setattr(leases, "cluster_lease", _lease)
    monkeypatch.setattr(erasing, "being_erased", AsyncMock(return_value=False))
    monkeypatch.setattr(store_publish, "_remap", AsyncMock(return_value=None))


@pytest.mark.parametrize(
    ("clock", "mark", "expected"),
    [
        (5, Mark(generation=1, mark_version=10, open=True), 11),  # this host's clock lags
        (50, Mark(generation=1, mark_version=10, open=True), 50),
        (5, Mark(generation=1, mark_version=10, open=False), 5),  # no open generation
    ],
    ids=["clock behind the mark", "clock ahead", "mark closed"],
)
async def test_a_batch_is_versioned_above_the_open_mark(
    monkeypatch: pytest.MonkeyPatch, clock: int, mark: Mark, expected: int
) -> None:
    monkeypatch.setattr(store_publish, "version_now", lambda: clock)
    repo = _Repo(mark)
    out = store_publish.Published()
    await store_publish._publish_batch(repo, "o", "ns", "crs-1", ["a.py"], "c1", ["t"], out)
    assert set(repo.versions) == {expected}
