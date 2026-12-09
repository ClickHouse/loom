"""The reads of a memory search op name the ClickHouse workload the org it reads maps to,
while every replica can schedule into it (`server/core/ch_workloads.py`); a refused
workload, or a refused slot wait, is dropped and the read runs without it, and a full
workload answers 429."""

from __future__ import annotations

import asyncio
import dataclasses
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

import server.core.ch as ch_mod
from server.core import ch_workloads, tenant_slots
from server.core.errors import RateLimitedError
from server.memory.api.models_search import MemorySearchInput
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, run
from tests.unit.clock_fake import ManualClock
from tests.unit.memory_search_fakes import install_search_fakes

_OK = SimpleNamespace(column_names=["k"], result_rows=[("a",)])
_SLOT_WAIT_UNKNOWN = (
    "DB::Exception: Setting workload_admission_timeout_ms is neither a builtin setting nor "
    "started with the prefix 'custom_' registered for user-defined settings."
)


def _error(code: int, text: str = "DB::Exception") -> DatabaseError:
    return DatabaseError(
        f"Received ClickHouse exception, code: {code}, server response: Code: {code}. {text}"
    )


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

        async def raw_query(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
            return await self.query(sql, parameters, settings)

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


async def _sent(sql: str = "SELECT k FROM t") -> dict[str, Any]:
    """The settings a read reaches the driver with, through `query_all`."""
    c = _client([_OK])
    await c.query_all(sql)
    return c.sent[0]


async def test_a_read_in_a_search_workload_names_it_and_a_read_outside_does_not() -> None:
    _usable("gold")
    with ch_workloads.search_workload("gold"):
        read = await _sent()
        assert ch_mod._sent_workload("INSERT INTO t VALUES (1)") == ""
    assert read["workload"] == "gold" and read["workload_admission_timeout_ms"] == 1000
    with ch_workloads.search_workload(""):
        assert "workload" not in await _sent()
    assert "workload" not in await _sent()


async def test_a_raw_read_which_handles_no_refusal_names_no_workload() -> None:
    _usable("gold")
    c = _client([b"x"])
    with ch_workloads.search_workload("gold"):
        assert await c.raw_bytes("SELECT k FROM t FORMAT RawBLOB") == b"x"
    assert "workload" not in c.sent[0]


async def test_a_workload_the_probe_did_not_find_usable_is_not_sent() -> None:
    _usable("std")
    with ch_workloads.search_workload("gold"):
        assert "workload" not in await _sent()


async def test_the_slot_wait_is_sent_only_while_every_replica_knows_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _usable("gold", slot_wait=False)
    with ch_workloads.search_workload("gold"):
        out = await _sent()
    assert out["workload"] == "gold" and "workload_admission_timeout_ms" not in out
    _usable("gold")
    monkeypatch.setattr(settings, "memory_search_workload_admission_timeout_ms", 0)
    with ch_workloads.search_workload("gold"):
        assert "workload_admission_timeout_ms" not in await _sent()


def test_a_coordination_sessions_statements_name_no_workload() -> None:
    _usable("gold")
    token = ch_mod._coordination_session.set(object())  # type: ignore[arg-type]
    try:
        with ch_workloads.search_workload("gold"):
            assert ch_mod._sent_workload("SELECT 1") == ""
    finally:
        ch_mod._coordination_session.reset(token)


async def test_the_orgs_workload_wins_over_a_traffic_classs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        settings, "ch_settings_by_traffic_class", '{"production": {"workload": "other"}}'
    )
    _usable("gold")
    token = ch_mod.traffic_class_var.set(("production", ""))
    try:
        assert (await _sent())["workload"] == "other"
        with ch_workloads.search_workload("gold"):
            assert (await _sent())["workload"] == "gold"
    finally:
        ch_mod.traffic_class_var.reset(token)


async def test_a_searchs_deferred_legs_keep_the_workload_and_a_joined_load_does_not() -> None:
    from server.core import grant_cache
    from server.core.background import create_deferred_task

    async def seen() -> str:
        return ch_workloads.WORKLOAD.get()

    with ch_workloads.search_workload("gold"):
        assert await create_deferred_task(seen()) == "gold"
        assert await grant_cache.shared_load({}, "k", 0, seen) == ""
        with ch_mod.shared_work():
            assert ch_workloads.WORKLOAD.get() == ""
        assert ch_workloads.WORKLOAD.get() == "gold"


async def test_the_patch_part_reading_every_org_shares_runs_in_no_workload() -> None:
    from server.core.vectors import patch_parts

    seen: list[str] = []

    class _Client:
        async def query_all(self, sql: str, params: Any = None) -> Any:
            seen.append(ch_workloads.WORKLOAD.get())
            return [{"patch_parts": 0}]

    with ch_workloads.search_workload("gold"):
        await patch_parts.probe_patch_parts(_Client(), "loom.t")
    assert seen == [""]


def test_an_answers_publication_check_runs_in_no_workload() -> None:
    from server.core import request_tail

    async def check() -> None:
        return None

    owner, tail = object(), request_tail._Tail()
    token = request_tail._tail.set(tail)
    try:
        with ch_workloads.search_workload("gold"):
            assert request_tail.retain_publication(owner, check, lambda: False)
    finally:
        request_tail._tail.reset(token)
    assert tail.publications[id(owner)].context.run(ch_workloads.WORKLOAD.get) == ""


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


@pytest.mark.parametrize(
    "refusal",
    [_SLOT_WAIT_UNKNOWN, "DB::Exception: Unknown setting 'workload_admission_timeout_ms'"],
    ids=["custom-prefixes", "no-custom-prefixes"],
)
async def test_a_refused_slot_wait_is_dropped_and_the_read_runs_without_it(refusal: str) -> None:
    _usable("gold")
    c = _client([_error(115, refusal), _OK])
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


async def test_a_full_workload_on_the_read_run_without_the_slot_wait_answers_429() -> None:
    _usable("gold")
    c = _client([_error(115, _SLOT_WAIT_UNKNOWN), _error(745)])
    with ch_workloads.search_workload("gold"), pytest.raises(RateLimitedError):
        await c.query_all("SELECT k FROM t")
    assert [s.get("workload") for s in c.sent] == ["gold", "gold"]


async def test_a_probe_answering_while_a_read_is_built_changes_nothing_it_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The read decided to send no workload; the statement and its error handling agree.
    _usable()
    build = ch_mod.statement_settings

    def probe_answers_meanwhile(*args: Any, **kwargs: Any) -> dict[str, Any]:
        _usable("gold")
        return build(*args, **kwargs)

    monkeypatch.setattr(ch_mod, "statement_settings", probe_answers_meanwhile)
    c = _client([_error(745)])
    with ch_workloads.search_workload("gold"), pytest.raises(DatabaseError):
        await c.query_all("SELECT k FROM t")
    assert "workload" not in c.sent[0]


async def test_a_read_that_sent_the_workload_keeps_its_refusal_rules_if_dropped_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _usable("gold")
    build = ch_mod.statement_settings

    def refused_meanwhile(*args: Any, **kwargs: Any) -> dict[str, Any]:
        ch_workloads.refused("gold", RuntimeError("672"))
        return build(*args, **kwargs)

    monkeypatch.setattr(ch_mod, "statement_settings", refused_meanwhile)
    c = _client([_error(745)])
    with ch_workloads.search_workload("gold"), pytest.raises(RateLimitedError):
        await c.query_all("SELECT k FROM t")
    assert c.sent[0]["workload"] == "gold"


async def test_a_115_is_a_slot_wait_refusal_only_on_a_read_that_sent_the_wait() -> None:
    _usable("gold", slot_wait=False)
    c = _client([_error(115, _SLOT_WAIT_UNKNOWN)])
    with ch_workloads.search_workload("gold"), pytest.raises(DatabaseError):
        await c.query_all("SELECT k FROM t")
    assert len(c.sent) == 1


@pytest.mark.parametrize(
    "hint",
    [
        "DB::Exception: Setting workload_admission_timeout_m is neither a builtin setting nor "
        "started with the prefix 'SQL_' registered for user-defined settings: Maybe you meant "
        "['workload_admission_timeout_ms'].",
        "DB::Exception: Unknown setting 'workload_admission_timeout_m': Maybe you meant "
        "['workload_admission_timeout_ms']",
    ],
    ids=["custom-prefixes", "no-custom-prefixes"],
)
async def test_a_misspelt_settings_hint_naming_the_slot_wait_is_raised(hint: str) -> None:
    _usable("gold")
    c = _client([_error(115, hint)])
    with ch_workloads.search_workload("gold"), pytest.raises(DatabaseError):
        await c.query_all("SELECT k FROM t")
    assert len(c.sent) == 1 and ch_workloads.slot_wait_ms() == 1000


async def test_the_orgs_slot_wait_replaces_a_traffic_classs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        settings,
        "ch_settings_by_traffic_class",
        '{"production": {"workload_admission_timeout_ms": 5}}',
    )
    token = ch_mod.traffic_class_var.set(("production", ""))
    try:
        _usable("gold")
        with ch_workloads.search_workload("gold"):
            assert (await _sent())["workload_admission_timeout_ms"] == 1000
        _usable("gold", slot_wait=False)  # the probe found a replica older than 26.9
        with ch_workloads.search_workload("gold"):
            assert "workload_admission_timeout_ms" not in await _sent()
    finally:
        ch_mod.traffic_class_var.reset(token)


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
    for _ in range(2):
        with pytest.raises(DatabaseError):
            await c.query_all("SELECT k FROM t")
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


async def test_a_failed_probe_sends_no_workload(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ch_cluster", "loom")
    _usable("gold")

    async def refuse(sql: str) -> Any:
        raise _error(497)

    sent = _probe_answers(monkeypatch, refuse)
    await ch_workloads.probe()
    assert not ch_workloads.sendable("gold") and ch_workloads.slot_wait_ms() == 0
    assert len(sent) == 1  # only a missing cluster is asked again of this server alone


async def test_a_probe_warns_once_for_each_change_in_the_unusable_workloads(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    tree = dict(_TREE)

    async def answer(sql: str) -> Any:
        return _rows("a", "26.11.3.10", True, tree)

    _probe_answers(monkeypatch, answer)
    with caplog.at_level("WARNING", logger=ch_workloads.log.name):
        await ch_workloads.probe()
        del tree["std"]
        await ch_workloads.probe()
        await ch_workloads.probe()
    warned = [r.getMessage() for r in caplog.records if "not usable" in r.getMessage()]
    assert warned == ["search workloads not usable on every replica: std"]


async def test_a_probe_runs_again_once_its_interval_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(ch_workloads, "time", clock)
    monkeypatch.setattr(settings, "memory_search_workload_probe_interval_s", 60)

    async def answer(sql: str) -> Any:
        return _rows("a", "26.11.3.10", True, _TREE)

    sent = _probe_answers(monkeypatch, answer)
    for step in (0, 59.9, 0.1):
        clock.advance(step)
        ch_workloads.for_org("gold-org")
        await asyncio.wait_for(ch_workloads._probing, 1)  # type: ignore[arg-type]
    assert len(sent) == 2 and ch_workloads.sendable("gold")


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


async def test_a_probe_after_a_refusal_sends_what_it_finds_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _usable("gold")
    ch_workloads.refused("gold", RuntimeError("672"))
    ch_workloads.slot_wait_refused(RuntimeError("115"))

    async def answer(sql: str) -> Any:
        return _rows("a", "26.11.3.10", True, _TREE)

    _probe_answers(monkeypatch, answer)
    await ch_workloads.probe()
    assert ch_workloads.sendable("gold") and ch_workloads.slot_wait_ms() == 1000


def test_ch_setup_grants_loom_the_tables_the_probe_reads() -> None:
    from server.core.schema.preflight import SYSTEM_TABLES

    read = set(re.findall(r"system\.(\w+)", ch_workloads.probe_sql("loom")))
    assert {"resources", "workloads"} <= read <= set(SYSTEM_TABLES)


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

    with tenant_slots.hold("gold-org"):
        await handle_memory_search(_input())
    assert scans and set(scans) == {"gold"}
    assert ch_workloads.WORKLOAD.get() == ""


async def test_a_search_with_a_time_field_runs_in_its_orgs_workload(scans: list[str]) -> None:
    from server.memory.app.search import handle_memory_search

    with tenant_slots.hold("gold-org"):
        await handle_memory_search(_input(as_of="2020-01-01T00:00:00Z"))
    assert scans == ["gold"]


async def test_a_search_no_request_counts_runs_in_no_workload(scans: list[str]) -> None:
    from server.memory.app.search import handle_memory_search

    await handle_memory_search(_input())  # a worker's or the CLI's
    with tenant_slots.hold("gold-org"), tenant_slots.uncounted():
        await handle_memory_search(_input())  # code.ask's cached enrichment
    assert scans and set(scans) == {""}


async def test_search_query_with_a_time_field_runs_in_the_orgs_workload(
    scans: list[str],
) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search.handler import _search_at
    from server.memory.app.past_time import instants_of

    instants = instants_of("search.query", known_as_of=None, as_of=datetime(2020, 1, 1, tzinfo=UTC))
    assert instants is not None
    with tenant_slots.hold("gold-org"):
        await _search_at(SearchInput(org="gold-org", namespace="ns", query="q"), instants)
    assert scans == ["gold"]


class _Seen(Exception):
    """Stops a handler at its first step, with the workload that step ran in."""


async def test_the_search_trace_and_memory_ask_run_in_the_orgs_workload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.identity.domain import read_scope
    from server.memory.api.models_ask import MemoryAskInput
    from server.memory.api.models_search import MemorySearchTraceInput
    from server.memory.app.ask import handler as ask_handler
    from server.memory.app.search import handle_memory_search_trace

    def seen(*args: Any, **kwargs: Any) -> Any:
        raise _Seen(ch_workloads.WORKLOAD.get())

    monkeypatch.setattr(read_scope, "pin_read_filters", seen)
    monkeypatch.setattr(ask_handler.past_time_search, "asked", seen)
    ident = {"org": "gold-org", "namespace": "ns", "agent": "a", "query": "q"}
    calls = [
        lambda: handle_memory_search_trace(MemorySearchTraceInput(**ident)),
        lambda: ask_handler.handle_memory_ask(MemoryAskInput(**ident)),
    ]
    for call in calls:
        with tenant_slots.hold("gold-org"), pytest.raises(_Seen) as e:
            await call()
        assert e.value.args == ("gold",)


# ---------------------------------------------------------------------------
# A full workload is the search's 429 at the reads that otherwise fail open.
# ---------------------------------------------------------------------------


class _FullWorkload:
    """A client whose first read meets a full workload and whose later ones answer."""

    def __init__(self, row: dict[str, Any]) -> None:
        self.reads, self.row = 0, row

    async def query_one(self, sql: str, params: Any = None) -> Any:
        return (await self.query_all(sql, params))[0]

    async def query_all(self, sql: str, params: Any = None) -> Any:
        self.reads += 1
        if self.reads == 1:
            raise RateLimitedError("full")
        return [self.row]


async def test_a_full_workload_caches_no_namespace_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app import namespace_retrieval_defaults as defaults

    monkeypatch.setattr(defaults, "_cache", {})
    ch = _FullWorkload({"retrieval_defaults": ""})
    with pytest.raises(RateLimitedError):
        await defaults.resolve("o", "ns", ch)
    assert await defaults.resolve("o", "ns", ch) == {} and ch.reads == 2


async def test_a_full_workload_caches_no_key_axis_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app.retrieval import key_axis

    monkeypatch.setattr(key_axis, "_KEY_AXIS_AUTO", {})
    ch = _FullWorkload({"reused_share": 0.0})
    with pytest.raises(RateLimitedError):
        await key_axis.key_axis_auto("o", "ns", ch=ch)
    assert key_axis._KEY_AXIS_AUTO == {}


async def test_a_full_workload_caches_no_namespace_calibration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app import embedder_calibration as calibration

    monkeypatch.setattr(calibration, "_ns_overrides", {})
    monkeypatch.setattr(ch_mod, "get_client", lambda: _FullWorkload({}))
    with pytest.raises(RateLimitedError):
        await calibration.get_namespace_calibration("o", "ns")
    assert calibration._ns_overrides == {}


async def test_a_full_workload_does_not_turn_a_knowledge_read_into_scans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import vector_index_read

    async def full(*args: Any) -> Any:
        raise RateLimitedError("full")

    monkeypatch.setattr(vector_index_read, "_whole_page", full)
    monkeypatch.setattr(vector_index_read, "_skip_until", {})
    q = SimpleNamespace(org="o", top_k=5)
    with pytest.raises(RateLimitedError):
        await vector_index_read.page(q, ("ns",), None)  # type: ignore[arg-type]
    assert not vector_index_read._skip_until


async def test_a_mirrored_documents_access_check_runs_in_no_workload() -> None:
    # A renewal refused for the org's load would read as lost access.
    from server.knowledge.app import source_search_proofs
    from server.knowledge.app.source_corpus import Proofs
    from server.knowledge.app.source_search_proofs import SearchProofs

    seen: list[str] = []
    item = SimpleNamespace(
        candidate={
            "namespace": "ns",
            "source_uri": "u",
            "chunk_idx": 0,
            "doc_version": 1,
            "revision": 1,
        },
        namespace="ns",
        document={
            "namespace": "ns",
            "source_uri": "u",
            "tags": [],
            "version": 1,
            "revision": 1,
            "ingested_at": datetime(2026, 1, 1),
        },
        serving=None,
        access="",
        canonical_owner="",
        groups=(),
        reader_emails=(),
    )

    async def check(rows: Any) -> Any:
        seen.append(ch_workloads.WORKLOAD.get())
        return [item]

    async def chunk_keys(org: str, model: str, keys: Any, **kwargs: Any) -> Any:
        seen.append(ch_workloads.WORKLOAD.get())
        return keys

    plan = SimpleNamespace(
        org="o", failed=False, unread=False, check=check, current=lambda item: True
    )
    _usable("gold")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(source_search_proofs.store, "chunk_keys", chunk_keys)
        with ch_workloads.search_workload("gold"):
            await Proofs(plan, (item,)).check()  # type: ignore[arg-type]
            await SearchProofs(plan, "m", (item,)).check()  # type: ignore[arg-type]
    assert seen and set(seen) == {""}


async def test_a_full_workload_caches_no_summary_entities(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app.retrieval import summaries

    monkeypatch.setattr(summaries, "_SUMMARY_ENTITY_CACHE", {})
    ch = _FullWorkload({"e": "ada"})
    with pytest.raises(RateLimitedError):
        await summaries.summary_entities_present(ch, "o", ["ns"])
    assert summaries._SUMMARY_ENTITY_CACHE == {}


async def test_a_full_workload_caches_no_pending_count(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import extraction_queue, pending_disclosure

    async def full(**kwargs: Any) -> int:
        raise RateLimitedError("full")

    monkeypatch.setattr(pending_disclosure, "_cache", {})
    monkeypatch.setattr(extraction_queue, "pending_count", full)
    with pytest.raises(RateLimitedError):
        await pending_disclosure.pending_extraction(
            org="o", namespace="ns", agent=None, user_id=None
        )
    assert pending_disclosure._cache == {}


async def test_a_full_workload_starts_no_spelling_back_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app.search import query_spelling

    async def full(*args: Any) -> Any:
        raise RateLimitedError("full")

    monkeypatch.setattr(query_spelling, "spelling_rows", full)
    monkeypatch.setattr(query_spelling, "get_client", lambda: None)
    monkeypatch.setattr(query_spelling, "_failed", query_spelling.OrderedDict())
    q = SimpleNamespace(org="o", namespace="ns")
    for _ in range(4):
        assert await query_spelling._lookup(q, ["x"], ("ns", ("x",))) is None  # type: ignore[arg-type]
    assert not query_spelling._failed


async def test_the_scan_beside_a_refused_index_read_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import search, vector_index_read

    scanning = asyncio.Event()
    cancelled: list[bool] = []

    async def plan(q: Any, ch: Any) -> Any:
        return vector_index_read.Plan(indexed=("a",), skipped={})

    async def page(*args: Any, **kwargs: Any) -> Any:
        await scanning.wait()
        raise RateLimitedError("full")

    async def scan(q: Any, ch: Any) -> Any:
        scanning.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    monkeypatch.setattr(vector_index_read, "plan", plan)
    monkeypatch.setattr(vector_index_read, "page", page)
    monkeypatch.setattr(search, "_scan", scan)

    @dataclasses.dataclass
    class _Query:
        namespaces: tuple[str, ...]

    with pytest.raises(RateLimitedError):
        await search.hybrid_search(_Query(("a", "b")), ch=object())  # type: ignore[arg-type]
    assert cancelled == [True]


async def test_an_uncounted_search_inside_a_scheduled_one_runs_in_no_workload() -> None:
    seen: list[str] = []

    @ch_workloads.scheduled
    async def handler(input: Any) -> None:
        seen.append(ch_workloads.WORKLOAD.get())

    with ch_workloads.search_workload("gold"), tenant_slots.uncounted():
        await handler(SimpleNamespace(org="gold-org"))
    assert seen == [""]
