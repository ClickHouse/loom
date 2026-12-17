"""The rolling-upgrade gate of multi-branch repositories (`store_fleet`): a store is created, and
a member made shared-only, only while every live process reads stores."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.index.store_control.keeper import fleet as store_fleet
from server.code.domain.index import stores
from server.core import instances
from server.core.errors import OverloadedError


def _live(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]] | Exception) -> list[bool]:
    asked: list[bool] = []

    async def read_live(ch: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        asked.append(all_deployments)
        if isinstance(rows, Exception):
            raise rows
        return rows

    monkeypatch.setattr(instances, "read_live", read_live)
    return asked


async def test_the_fleet_reads_stores_when_every_live_process_is_at_the_stores_migration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _live(
        monkeypatch,
        [
            {"instance_id": "a", "schema_version": stores.STORES_MIGRATION},
            {"instance_id": "b", "schema_version": stores.STORES_MIGRATION + 3},
        ],
    )
    assert await store_fleet.fleet_reads_stores(None) is True
    assert asked == [True], "every deployment sharing the ClickHouse is asked, not this one"


async def test_one_process_below_the_stores_migration_holds_the_fleet_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _live(
        monkeypatch,
        [
            {"instance_id": "old", "schema_version": stores.STORES_MIGRATION - 1},
            {"instance_id": "new", "schema_version": stores.STORES_MIGRATION},
        ],
    )
    assert await store_fleet.fleet_reads_stores(None) is False
    with pytest.raises(OverloadedError):
        await store_fleet.require_fleet_reads_stores(None)


@pytest.mark.parametrize("rows", [[], RuntimeError("clickhouse is down")])
async def test_an_unread_fleet_is_not_a_fleet_that_reads_stores(
    monkeypatch: pytest.MonkeyPatch, rows: Any
) -> None:
    _live(monkeypatch, rows)
    assert await store_fleet.fleet_reads_stores(None) is False


class _Reads:
    """The reads table: instance id -> {key: revision}."""

    def __init__(self, reads: dict[str, dict[str, int]]) -> None:
        self._reads = reads
        self._ch = None

    async def store_reads(self) -> dict[str, dict[str, int]]:
        return self._reads


async def test_the_fleet_has_read_a_key_when_every_live_process_reported_its_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _live(
        monkeypatch,
        [
            {"instance_id": "a", "schema_version": 999},
            {"instance_id": "b", "schema_version": 999},
        ],
    )
    both = _Reads({"a": {"code_store/k": 7}, "b": {"code_store/k": 5, "code_store/j": 9}})
    assert await store_fleet.reached(both, "code_store/k", 5) is True
    assert await store_fleet.reached(both, "code_store/k", 6) is False, "b has read rev 5 only"
    # a live process that reported none, or none of this key, holds every switch back
    assert await store_fleet.reached(_Reads({"a": {"code_store/k": 7}}), "code_store/k", 1) is False
    assert await store_fleet.reached(both, "code_store/other", 1) is False
    _live(monkeypatch, [])
    assert await store_fleet.reached(both, "code_store/k", 1) is False
