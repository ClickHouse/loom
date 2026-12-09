"""A search's reads name the ClickHouse workload its org maps to, when every replica can
schedule into it (`server/core/ch_workloads.py`); a refused workload is dropped and the read
runs without it, and a full one answers 429."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

import server.core.ch as ch_mod
from server.core import ch_workloads
from server.core.errors import RateLimitedError
from server.memory.api.models_search import MemorySearchInput
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, run
from tests.unit.memory_search_fakes import install_search_fakes

_OK = SimpleNamespace(column_names=["k"], result_rows=[("a",)])


def _error(code: int) -> DatabaseError:
    return DatabaseError(f"Received ClickHouse exception, server response: Code: {code}. DB::...")


def _client(responses: list[Any]) -> Any:
    """A client whose driver answers `responses` in order and keeps each read's settings."""
    c = ch_mod.CHClient.__new__(ch_mod.CHClient)
    c.sent = []

    async def _reconnect(seen: int | None = None) -> None:
        return None

    class _Inner:
        async def query(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
            c.sent.append(dict(settings or {}))
            r = responses.pop(0)
            if isinstance(r, BaseException):
                raise r
            return r

    c._reconnect = _reconnect
    c._client = _Inner()
    return c


def _usable(*names: str, version: tuple[int, ...] = (26, 11)) -> None:
    """As a probe that found `names` on every replica had left it."""
    ch_workloads._usable = frozenset(names)
    ch_workloads._version = version
    ch_workloads._probed_at = float("inf")


@pytest.fixture(autouse=True)
def _workloads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "memory_search_workloads", '{"gold-org": "gold", "*": "std"}')
    monkeypatch.setattr(settings, "memory_search_workload_admission_timeout_ms", 1000)


# ---------------------------------------------------------------------------
# The settings a read carries.
# ---------------------------------------------------------------------------


def test_a_read_in_a_search_workload_names_it_and_a_write_or_a_read_outside_does_not() -> None:
    with ch_mod.search_workload("gold", 500):
        read = ch_mod.statement_settings("SELECT 1")
        write = ch_mod.statement_settings("INSERT INTO t VALUES (1)")
    assert read["workload"] == "gold" and read["workload_admission_timeout_ms"] == 500
    assert "workload" not in write
    with ch_mod.search_workload("gold"):
        assert "workload_admission_timeout_ms" not in ch_mod.statement_settings("SELECT 1")
    with ch_mod.search_workload(""):
        assert "workload" not in ch_mod.statement_settings("SELECT 1")
    assert "workload" not in ch_mod.statement_settings("SELECT 1")


@pytest.mark.parametrize("code", [672, 673])
async def test_a_refused_workload_is_dropped_and_the_read_runs_without_it(code: int) -> None:
    _usable("gold", "std")
    c = _client([_error(code), _OK, _OK])
    with ch_mod.search_workload("gold"):
        assert await c.query_all("SELECT k FROM t") == [{"k": "a"}]
        # the rest of the block still names it; the next search does not
        await c.query_all("SELECT k FROM t")
    assert [s.get("workload") for s in c.sent] == ["gold", None, "gold"]
    assert ch_workloads.for_org("gold-org") == ("", 0)
    assert ch_workloads.for_org("other") == ("std", 1000)


@pytest.mark.parametrize("code", [745, 1019])
async def test_a_full_workload_answers_429(code: int) -> None:
    c = _client([_error(code)])
    with ch_mod.search_workload("gold"), pytest.raises(RateLimitedError):
        await c.query_all("SELECT k FROM t")
    assert len(c.sent) == 1


async def test_outside_a_workload_its_errors_are_raised_as_they_are() -> None:
    c = _client([_error(745), _error(672)])
    with pytest.raises(DatabaseError):
        await c.query_all("SELECT k FROM t")
    with pytest.raises(DatabaseError):
        await c.query_all("SELECT k FROM t")
    assert len(c.sent) == 2


# ---------------------------------------------------------------------------
# Which workload an org's search names.
# ---------------------------------------------------------------------------


def test_an_org_takes_its_workload_or_the_one_for_every_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _usable("gold", "std")
    assert ch_workloads.for_org("gold-org") == ("gold", 1000)
    assert ch_workloads.for_org("other") == ("std", 1000)
    monkeypatch.setattr(settings, "memory_search_workload_admission_timeout_ms", 0)
    assert ch_workloads.for_org("gold-org") == ("gold", 0)
    monkeypatch.setattr(settings, "memory_search_workloads", '{"gold-org": "gold"}')
    assert ch_workloads.for_org("other") == ("", 0)
    monkeypatch.setattr(settings, "memory_search_workloads", '{"gold-org": " ", "*": 3}')
    assert ch_workloads.for_org("gold-org") == ("", 0)
    monkeypatch.setattr(settings, "memory_search_workloads", "{}")
    assert ch_workloads.for_org("gold-org") == ("", 0)


def test_a_workload_the_probe_did_not_find_usable_is_not_sent() -> None:
    _usable("std")
    assert ch_workloads.for_org("gold-org") == ("", 0)
    assert ch_workloads.for_org("other") == ("std", 1000)


def test_the_slot_wait_is_sent_only_to_servers_that_know_it() -> None:
    _usable("gold", version=(26, 8))
    assert ch_workloads.for_org("gold-org") == ("gold", 0)
    _usable("gold", version=(26, 9))
    assert ch_workloads.for_org("gold-org") == ("gold", 1000)


async def test_a_search_never_waits_for_the_probe_it_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def probe(ch: Any = None) -> None:
        started.set()
        await release.wait()
        _usable("gold")

    monkeypatch.setattr(ch_workloads, "probe", probe)
    assert ch_workloads.for_org("gold-org") == ("", 0)  # no probe has answered yet
    await asyncio.wait_for(started.wait(), 1)
    assert ch_workloads.for_org("gold-org") == ("", 0)  # one probe at a time
    release.set()
    await asyncio.wait_for(ch_workloads._probing, 1)
    assert ch_workloads.for_org("gold-org") == ("gold", 1000)


async def test_an_expired_probe_is_run_again(monkeypatch: pytest.MonkeyPatch) -> None:
    probes: list[int] = []

    async def probe(ch: Any = None) -> None:
        probes.append(1)

    monkeypatch.setattr(ch_workloads, "probe", probe)
    monkeypatch.setattr(settings, "memory_search_workload_probe_interval_s", 60)
    _usable("gold")
    ch_workloads.for_org("gold-org")
    ch_workloads._probed_at = 0.0  # its interval has passed
    ch_workloads.for_org("gold-org")
    await asyncio.wait_for(ch_workloads._probing, 1)
    assert probes == [1]


async def test_a_failed_probe_sends_no_workload() -> None:
    _usable("gold")

    class _Failing:
        async def query_all(self, sql: str, params: Any = None) -> Any:
            raise _error(497)

    await ch_workloads.probe(_Failing())
    assert ch_workloads.for_org("gold-org") == ("", 0)


# ---------------------------------------------------------------------------
# Detection.
# ---------------------------------------------------------------------------


def _rows(host: str, version: str, cpu: bool, workloads: dict[str, str]) -> list[dict[str, str]]:
    rows = [{"host": host, "kind": "host", "name": version, "parent": ""}]
    if cpu:
        rows.append({"host": host, "kind": "cpu", "name": "cpu", "parent": ""})
    rows += [
        {"host": host, "kind": "workload", "name": name, "parent": parent}
        for name, parent in workloads.items()
    ]
    return rows


_TREE = {"all": "", "loom_search": "all", "gold": "loom_search", "std": "loom_search"}


def test_a_leaf_with_a_parent_on_every_replica_with_a_cpu_resource_is_usable() -> None:
    rows = _rows("a", "26.11.3.10", True, _TREE) + _rows("b", "26.5.1.882", True, _TREE)
    assert ch_workloads.usable_leaves(rows) == (frozenset({"gold", "std"}), (26, 5, 1, 882))


def test_a_workload_is_not_usable_where_any_replica_cannot_schedule_into_it() -> None:
    a = _rows("a", "26.11.3.10", True, _TREE)
    # a child of gold: every read naming it fails with 672
    child = _rows("b", "26.11", True, {**_TREE, "x": "gold"})
    assert ch_workloads.usable_leaves(a + child)[0] == {"std"}
    # gold replaced without its parent: a root of its own, bounded by nothing
    root = _rows("b", "26.11", True, {**_TREE, "gold": ""})
    assert ch_workloads.usable_leaves(a + root)[0] == {"std"}
    # gone from one replica, which runs it unscheduled
    std_only = {k: v for k, v in _TREE.items() if k != "gold"}
    assert ch_workloads.usable_leaves(a + _rows("b", "26.11", True, std_only))[0] == {"std"}
    # no CPU resource on one replica: nothing is scheduled there
    assert ch_workloads.usable_leaves(a + _rows("b", "26.11", False, _TREE))[0] == frozenset()
    assert ch_workloads.usable_leaves([]) == (frozenset(), ())


def test_the_probe_reads_every_replica_of_the_cluster() -> None:
    sql = ch_workloads.probe_sql("loom")
    for table in ("one", "resources", "workloads"):
        assert f"clusterAllReplicas('loom', system.{table})" in sql
    assert "skip_unavailable_shards = 0" in sql


async def test_a_server_without_the_cluster_is_probed_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ch_cluster", "loom")
    sent: list[str] = []

    class _OneServer:
        async def query_all(self, sql: str, params: Any = None) -> Any:
            sent.append(sql)
            if "clusterAllReplicas" in sql:
                raise _error(701)
            return _rows("a", "26.11.3.10", True, _TREE)

    await ch_workloads.probe(_OneServer())
    assert len(sent) == 2 and "clusterAllReplicas" not in sent[1]
    assert ch_workloads.for_org("gold-org") == ("gold", 1000)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_probe_finds_the_leaves_of_a_configured_hierarchy() -> None:
    setup = [
        "CREATE RESOURCE cpu (MASTER THREAD, WORKER THREAD)",
        "CREATE WORKLOAD all",
        "CREATE WORKLOAD default IN all",
        "CREATE WORKLOAD loom_search IN all",
        "CREATE WORKLOAD gold IN loom_search SETTINGS weight = 3",
        "CREATE WORKLOAD std IN loom_search",
    ]
    usable, version = ch_workloads.usable_leaves(run(setup, ch_workloads.probe_sql("")))
    assert usable == {"default", "gold", "std"} and version >= (26, 4)
    assert ch_workloads.usable_leaves(run(setup[1:], ch_workloads.probe_sql("")))[0] == set()


# ---------------------------------------------------------------------------
# Through memory.search.
# ---------------------------------------------------------------------------


async def test_every_read_of_a_search_names_its_orgs_workload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app import retrieval
    from server.memory.app.search import handle_memory_search

    install_search_fakes(monkeypatch)
    fake = retrieval.vector_search
    seen: list[Any] = []

    async def scan(q: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(ch_mod._workload_var.get())
        return await fake(q)

    monkeypatch.setattr(retrieval, "vector_search", scan)
    _usable("gold", "std")
    inp = MemorySearchInput(org="gold-org", namespace="ns", agent="a", query="q", auto_touch=False)
    await handle_memory_search(inp)
    assert seen and set(seen) == {("gold", 1000)}
    assert ch_mod._workload_var.get() is None
