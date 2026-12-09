"""The reads of a memory search op name the ClickHouse workload the org it reads maps to,
while every replica can schedule into it (`server/core/ch_workloads.py`); a refused
workload, or a refused slot wait, is dropped and the read runs without it, and a full
workload answers 429."""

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
_SLOT_WAIT_UNKNOWN = "Unknown setting 'workload_admission_timeout_ms'"


def _error(code: int, text: str = "DB::Exception") -> DatabaseError:
    return DatabaseError(f"Received ClickHouse exception, server response: Code: {code}. {text}")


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


def _usable(*names: str, slot_wait: bool = True) -> None:
    """As a probe had left it that found `names` on every replica, all of 26.9 or later or
    not, with none due."""
    ch_workloads._usable = frozenset(names)
    ch_workloads._slot_wait_known = slot_wait
    ch_workloads._probed_at = float("inf")


def _probe_answers(monkeypatch: pytest.MonkeyPatch, answer: Any) -> list[str]:
    """Point the probe at a client whose `query_all` is `answer`; the statements it sent."""
    sent: list[str] = []

    class _Client:
        async def query_all(self, sql: str, params: Any = None) -> Any:
            sent.append(sql)
            return await answer(sql)

    monkeypatch.setattr(ch_mod, "get_client", _Client)
    return sent


@pytest.fixture(autouse=True)
def _workloads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "memory_search_workloads", '{"gold-org": "gold", "*": "std"}')
    monkeypatch.setattr(settings, "memory_search_workload_admission_timeout_ms", 1000)


# ---------------------------------------------------------------------------
# The settings a statement carries.
# ---------------------------------------------------------------------------


def test_a_read_in_a_search_workload_names_it_and_a_write_or_a_read_outside_does_not() -> None:
    _usable("gold")
    with ch_workloads.search_workload("gold"):
        read = ch_mod.statement_settings("SELECT 1")
        write = ch_mod.statement_settings("INSERT INTO t VALUES (1)")
    assert read["workload"] == "gold" and read["workload_admission_timeout_ms"] == 1000
    assert "workload" not in write
    with ch_workloads.search_workload(""):
        assert "workload" not in ch_mod.statement_settings("SELECT 1")
    assert "workload" not in ch_mod.statement_settings("SELECT 1")


def test_a_workload_no_longer_usable_is_not_sent_by_a_block_that_names_it() -> None:
    _usable("std")
    with ch_workloads.search_workload("gold"):
        assert "workload" not in ch_mod.statement_settings("SELECT 1")


def test_the_slot_wait_is_sent_only_while_every_replica_knows_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _usable("gold", slot_wait=False)
    with ch_workloads.search_workload("gold"):
        out = ch_mod.statement_settings("SELECT 1")
    assert out["workload"] == "gold" and "workload_admission_timeout_ms" not in out
    _usable("gold")
    monkeypatch.setattr(settings, "memory_search_workload_admission_timeout_ms", 0)
    with ch_workloads.search_workload("gold"):
        assert "workload_admission_timeout_ms" not in ch_mod.statement_settings("SELECT 1")


def test_a_coordination_sessions_statements_name_no_workload() -> None:
    class _Session:
        identifier, checked = "s", False

        def check(self, *args: Any) -> None:
            return None

    _usable("gold")
    token = ch_mod._coordination_session.set(_Session())  # type: ignore[arg-type]
    try:
        with ch_workloads.search_workload("gold"):
            assert "workload" not in ch_mod.statement_settings("SELECT 1")
    finally:
        ch_mod._coordination_session.reset(token)


def test_the_orgs_workload_wins_over_a_traffic_classs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings, "ch_settings_by_traffic_class", '{"production": {"workload": "other"}}'
    )
    _usable("gold")
    token = ch_mod.traffic_class_var.set(("production", ""))
    try:
        assert ch_mod.statement_settings("SELECT 1")["workload"] == "other"
        with ch_workloads.search_workload("gold"):
            assert ch_mod.statement_settings("SELECT 1")["workload"] == "gold"
    finally:
        ch_mod.traffic_class_var.reset(token)


def test_shared_work_runs_outside_the_search_workload() -> None:
    _usable("gold")
    with ch_workloads.search_workload("gold"):
        with ch_mod.shared_work():
            assert "workload" not in ch_mod.statement_settings("SELECT 1")
        out = ch_mod.shared_context().run(ch_mod.statement_settings, "SELECT 1")
        assert "workload" not in out
        assert ch_mod.statement_settings("SELECT 1")["workload"] == "gold"


# ---------------------------------------------------------------------------
# What a server's refusal does.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("code", [672, 673])
async def test_a_refused_workload_is_dropped_and_the_read_runs_without_it(code: int) -> None:
    _usable("gold", "std")
    c = _client([_error(code), _OK, _OK])
    with ch_workloads.search_workload("gold"):
        assert await c.query_all("SELECT k FROM t") == [{"k": "a"}]
        await c.query_all("SELECT k FROM t")  # a later read of the same search
    assert [s.get("workload") for s in c.sent] == ["gold", None, None]
    assert not ch_workloads.sendable("gold") and ch_workloads.sendable("std")


async def test_a_refused_slot_wait_is_dropped_and_the_read_runs_without_it() -> None:
    _usable("gold")
    c = _client([_error(115, _SLOT_WAIT_UNKNOWN), _OK])
    with ch_workloads.search_workload("gold"):
        assert await c.query_all("SELECT k FROM t") == [{"k": "a"}]
    assert [s.get("workload_admission_timeout_ms") for s in c.sent] == [1000, None]
    assert c.sent[1]["workload"] == "gold" and ch_workloads.slot_wait_ms() == 0


async def test_an_unknown_setting_other_than_the_slot_wait_is_raised() -> None:
    _usable("gold")
    c = _client([_error(115, "Unknown setting 'other'")])
    with ch_workloads.search_workload("gold"), pytest.raises(DatabaseError):
        await c.query_all("SELECT k FROM t")
    assert ch_workloads.slot_wait_ms() == 1000


@pytest.mark.parametrize("code", [745, 1019])
async def test_a_full_workload_answers_429(code: int) -> None:
    _usable("gold")
    c = _client([_error(code)])
    with ch_workloads.search_workload("gold"), pytest.raises(RateLimitedError):
        await c.query_all("SELECT k FROM t")
    assert len(c.sent) == 1 and ch_workloads.sendable("gold")


_QUANTIZED_UNKNOWN = (
    "DB::Exception: Setting vector_search_use_quantized_codes is neither a builtin setting "
    "nor started with the prefix 'custom_' registered for user-defined settings."
)
_QUANTIZED_SQL = (
    "SELECT k FROM t SETTINGS vector_search_index_fetch_multiplier = 3.0, "
    "vector_search_use_quantized_codes = 1"
)


@pytest.fixture
def quantized() -> Any:
    from server.core.vectors import quantized_setting

    quantized_setting.set_quantized_codes_supported(True)
    yield
    quantized_setting.set_quantized_codes_supported(None)


async def test_a_read_run_again_without_the_quantized_setting_keeps_the_workload_rules(
    quantized: None,
) -> None:
    _usable("gold")
    c = _client([_error(115, _QUANTIZED_UNKNOWN), _error(672), _OK])
    with ch_workloads.search_workload("gold"):
        assert await c.query_all(_QUANTIZED_SQL) == [{"k": "a"}]
    assert [s.get("workload") for s in c.sent] == ["gold", "gold", None]
    _usable("gold")
    c = _client([_error(115, _QUANTIZED_UNKNOWN), _error(745)])
    with ch_workloads.search_workload("gold"), pytest.raises(RateLimitedError):
        await c.query_all(_QUANTIZED_SQL)


async def test_a_read_that_sent_no_workload_raises_its_errors_as_they_are() -> None:
    c = _client([_error(745), _error(672)])
    with pytest.raises(DatabaseError):
        await c.query_all("SELECT k FROM t")
    with ch_workloads.search_workload("gold"), pytest.raises(DatabaseError):
        await c.query_all("SELECT k FROM t")  # named, but not usable: not sent
    assert [s.get("workload") for s in c.sent] == [None, None]


# ---------------------------------------------------------------------------
# Which workload an org's search names.
# ---------------------------------------------------------------------------


def test_an_org_takes_its_own_entry_or_the_one_for_every_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _usable()
    assert ch_workloads.for_org("gold-org") == "gold"
    assert ch_workloads.for_org("other") == "std"
    # a blank or non-string entry keeps the org out of the "*" workload
    monkeypatch.setattr(settings, "memory_search_workloads", '{"gold-org": " ", "*": "std"}')
    assert ch_workloads.for_org("gold-org") == ""
    monkeypatch.setattr(settings, "memory_search_workloads", '{"gold-org": 3, "*": "std"}')
    assert ch_workloads.for_org("gold-org") == ""
    monkeypatch.setattr(settings, "memory_search_workloads", '{"gold-org": "gold"}')
    assert ch_workloads.for_org("other") == ""
    monkeypatch.setattr(settings, "memory_search_workloads", "{}")
    assert ch_workloads.for_org("gold-org") == ""


async def test_a_search_never_waits_for_the_probe_it_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def probe() -> None:
        started.set()
        await release.wait()
        _usable("gold")

    monkeypatch.setattr(ch_workloads, "probe", probe)
    assert ch_workloads.for_org("gold-org") == "gold"  # the first search starts the probe
    assert not ch_workloads.sendable("gold")  # and sends nothing until it answers
    await asyncio.wait_for(started.wait(), 1)
    first = ch_workloads._probing
    ch_workloads.for_org("gold-org")
    assert ch_workloads._probing is first  # one probe at a time
    release.set()
    await asyncio.wait_for(first, 1)
    assert ch_workloads.sendable("gold")


async def test_a_probe_runs_once_the_last_one_expired(monkeypatch: pytest.MonkeyPatch) -> None:
    probes: list[int] = []

    async def probe() -> None:
        probes.append(1)

    monkeypatch.setattr(ch_workloads, "probe", probe)
    monkeypatch.setattr(settings, "memory_search_workload_probe_interval_s", 60)
    ch_workloads._probed_at = 1e18  # a probe just started
    ch_workloads.for_org("gold-org")
    assert ch_workloads._probing is None
    ch_workloads._probed_at = 0.0  # its interval has passed
    ch_workloads.for_org("gold-org")
    await asyncio.wait_for(ch_workloads._probing, 1)
    assert probes == [1]


async def test_a_failed_probe_sends_no_workload(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ch_cluster", "loom")
    _usable("gold")

    async def refuse(sql: str) -> Any:
        raise _error(497)

    sent = _probe_answers(monkeypatch, refuse)
    await ch_workloads.probe()
    assert not ch_workloads.sendable("gold") and ch_workloads.slot_wait_ms() == 0
    assert len(sent) == 1  # only a missing cluster is asked again of this server alone


async def test_a_probe_that_ran_starts_no_other_until_its_interval_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def answer(sql: str) -> Any:
        return _rows("a", "26.11.3.10", True, _TREE)

    sent = _probe_answers(monkeypatch, answer)
    ch_workloads.for_org("gold-org")
    await asyncio.wait_for(ch_workloads._probing, 1)
    ch_workloads.for_org("gold-org")
    await asyncio.wait_for(ch_workloads._probing, 1)
    assert len(sent) == 1 and ch_workloads.sendable("gold")


async def test_a_refusal_during_a_probe_outlives_its_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def answer(sql: str) -> Any:
        # the server refuses gold and the slot wait while the probe's read is out
        ch_workloads.refused("gold", RuntimeError("672"))
        ch_workloads.slot_wait_refused(RuntimeError("115"))
        return _rows("a", "26.11.3.10", True, _TREE)

    _probe_answers(monkeypatch, answer)
    await ch_workloads.probe()
    assert not ch_workloads.sendable("gold") and ch_workloads.sendable("std")
    assert ch_workloads.slot_wait_ms() == 0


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


@pytest.mark.parametrize(("version", "known"), [("26.8.19.1", False), ("26.9.1.1", True)])
async def test_the_slot_wait_is_known_from_26_9_on_every_replica(
    monkeypatch: pytest.MonkeyPatch, version: str, known: bool
) -> None:
    async def answer(sql: str) -> Any:
        return _rows("a", "26.11.3.10", True, _TREE) + _rows("b", version, True, _TREE)

    _probe_answers(monkeypatch, answer)
    await ch_workloads.probe()
    assert ch_workloads.sendable("gold") and (ch_workloads.slot_wait_ms() == 1000) is known


def test_the_probe_reads_every_replica_of_the_cluster() -> None:
    sql = ch_workloads.probe_sql("loom")
    for table in ("one", "resources", "workloads"):
        assert f"clusterAllReplicas('loom', system.{table})" in sql
    assert "skip_unavailable_shards = 0" in sql


async def test_a_server_without_the_cluster_is_probed_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ch_cluster", "loom")

    async def answer(sql: str) -> Any:
        if "clusterAllReplicas" in sql:
            raise _error(701)
        return _rows("a", "26.11.3.10", True, _TREE)

    sent = _probe_answers(monkeypatch, answer)
    await ch_workloads.probe()
    assert len(sent) == 2 and "clusterAllReplicas" not in sent[1]
    assert ch_workloads.sendable("gold")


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
    # a resource that is not CPU schedules no thread
    io = ["CREATE RESOURCE io (READ DISK default)", *setup[1:]]
    assert ch_workloads.usable_leaves(run(io, ch_workloads.probe_sql("")))[0] == set()


# ---------------------------------------------------------------------------
# The memory search ops.
# ---------------------------------------------------------------------------


@pytest.fixture
def scans(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The search fakes; each vector read records the workload its context names."""
    from server.memory.app import retrieval
    from server.memory.app.search import past_time

    install_search_fakes(monkeypatch)
    fake = retrieval.vector_search
    seen: list[str] = []

    async def scan(q: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(ch_workloads.WORKLOAD.get())
        return await fake(q)

    async def legs(*args: Any, **kwargs: Any) -> Any:
        seen.append(ch_workloads.WORKLOAD.get())
        return [], [], 0

    monkeypatch.setattr(retrieval, "vector_search", scan)
    monkeypatch.setattr(past_time, "_legs", legs)
    return seen


def _input(**extra: Any) -> MemorySearchInput:
    return MemorySearchInput(
        org="gold-org", namespace="ns", agent="a", query="q", auto_touch=False, **extra
    )


async def test_a_searchs_vector_reads_run_in_its_orgs_workload(scans: list[str]) -> None:
    from server.memory.app.search import handle_memory_search

    await handle_memory_search(_input())
    assert scans and set(scans) == {"gold"}
    assert ch_workloads.WORKLOAD.get() == ""


async def test_a_search_with_a_time_field_runs_in_its_orgs_workload(scans: list[str]) -> None:
    from server.memory.app.search import handle_memory_search

    await handle_memory_search(_input(as_of="2020-01-01T00:00:00Z"))
    assert scans == ["gold"]


def test_the_search_trace_and_memory_ask_run_in_the_workload() -> None:
    from server.memory.app.ask.handler import handle_memory_ask
    from server.memory.app.search import handle_memory_search_trace

    for handler in (handle_memory_search_trace, handle_memory_ask):
        assert handler.__code__.co_qualname == "scheduled.<locals>.run"
