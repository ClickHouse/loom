"""In Postgres mode `loom code backfill` holds the entry's refresh lease, the one
code.refresh and the ingest pass hold while they write an entry's rows and `loom code ship`
takes to read them: from before it resolves the head until its `--workers` processes have
closed. Under ClickHouse alone it takes no lease."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.cli import code_backfill
from server.core import leases, pg
from server.workers.registry import pass_deadline_seconds
from tests.unit.test_cli_backfill_second_pass import _PATHS, _backfill, _harness

_NAME = "code_refresh:acme/code-x"


def _held_lease(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A refresh lease that records each take and whether it is held now."""
    lease: dict[str, Any] = {"held": False, "taken": []}

    @contextlib.asynccontextmanager
    async def cluster_lease(name: str, *, ttl_s: float, **options: Any) -> AsyncIterator[None]:
        lease["taken"].append((name, options["wait_s"]))
        lease["held"] = True
        try:
            yield None
        finally:
            lease["held"] = False

    monkeypatch.setattr(leases, "cluster_lease", cluster_lease)
    return lease


def _recorded(monkeypatch: pytest.MonkeyPatch, lease: dict[str, Any], seen: list[str]) -> None:
    """Record, for each step of the run, whether the lease was held when it ran."""

    def wrapped(name: str) -> None:
        inner = getattr(code_backfill, name)

        async def step(*a: Any, **k: Any) -> Any:
            seen.append(f"{name}:{lease['held']}")
            return await inner(*a, **k)

        monkeypatch.setattr(code_backfill, name, step)

    for name in ("_backfill_head", "_held_batch", "_second_edge_pass", "_close_index"):
        wrapped(name)

    @contextlib.asynccontextmanager
    async def workers(*_a: Any) -> AsyncIterator[None]:
        yield None
        seen.append(f"workers closed:{lease['held']}")

    monkeypatch.setattr(code_backfill, "_workers_for", workers)


def test_in_postgres_mode_a_backfill_writes_under_the_entrys_refresh_lease(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, _PATHS)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    lease = _held_lease(monkeypatch)
    seen: list[str] = []
    _recorded(monkeypatch, lease, seen)
    assert _backfill() == 0
    assert lease["taken"] == [(_NAME, pass_deadline_seconds("code_ingest"))]
    assert seen == [
        "_backfill_head:True",
        *["_held_batch:True"] * 4,
        "_second_edge_pass:True",
        "_close_index:True",
        "workers closed:True",
    ]
    assert not lease["held"]
    assert store.state["git_head"] == "f" * 40


@pytest.mark.parametrize("error", [leases.LeaseBusy(_NAME), leases.LeaseUnavailable(_NAME)])
def test_in_postgres_mode_a_lease_it_cannot_take_stops_the_run_before_any_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
) -> None:
    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    monkeypatch.setattr(pg, "enabled", lambda: True)

    @contextlib.asynccontextmanager
    async def refused(name: str, **_k: Any) -> AsyncIterator[None]:
        raise error
        yield None

    monkeypatch.setattr(leases, "cluster_lease", refused)
    seen: list[str] = []
    _recorded(monkeypatch, {"held": False}, seen)
    assert _backfill() == 1
    assert seen == []
    assert plan["batches"] == []
    assert store.state == {}
    assert f"the refresh lease {_NAME}" in capsys.readouterr().err


def test_in_postgres_mode_a_run_that_loses_the_lease_stops(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    _harness(monkeypatch, tmp_path, _PATHS)
    monkeypatch.setattr(pg, "enabled", lambda: True)

    @contextlib.asynccontextmanager
    async def lost(name: str, **_k: Any) -> AsyncIterator[None]:
        yield None
        raise leases.LeaseLost(name)

    monkeypatch.setattr(leases, "cluster_lease", lost)
    assert _backfill() == 1
    assert f"the lease {_NAME} was lost" in capsys.readouterr().err


def test_under_clickhouse_alone_a_backfill_takes_no_lease(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    lease = _held_lease(monkeypatch)
    assert _backfill() == 0
    assert lease["taken"] == []
    assert len(plan["batches"]) == 4
    assert store.state["git_head"] == "f" * 40
