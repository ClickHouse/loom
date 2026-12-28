"""The Postgres runner runs one statement per call in a read-only transaction it rolls
back: one budget draw before the connection, nothing drawn or sent for an estimate alone,
the role's connection limit read as a skip that leaves the breaker closed, as does an ad
hoc statement's own failure and a search's error the server answered, the server's own
failure run once more and counted, a header that drifted from the spec refused, values
written as a reply writes them, and a call cut at its deadline answered at once while the
driver cancels the statement."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock
from decimal import Decimal
from typing import Any
from uuid import UUID

import asyncpg
import pytest
from asyncpg.pgproto import types as pgtypes

from server.clients import upstream_draw
from server.core import upstream_budget
from server.live.app import broker, registrations, search_ops
from server.live.app.engines import postgres
from server.live.domain import jsonrows, sqltext
from server.live.domain.model import Leg, LegResult, Param
from server.settings import settings
from tests.fixtures.live.postgres import (
    HANG,
    FakePool,
    Script,
    pg_operation,
    pg_source_row,
    postgres_registration,
    serve,
)
from tests.fixtures.live.registrations import reach

REG = postgres_registration()
ROW = pg_source_row(REG)
OP = pg_operation()
# The pin itself, which `serve` replaces with one that admits every address.
_PIN = registrations.pin


def _leg(**kw: Any) -> Leg:
    return Leg(
        id="c0",
        registration=REG,
        kind="op",
        runner=postgres.run,
        operation=kw.pop("op", OP),
        params=kw.pop("params", {"id": 2}),
        named=True,
        **kw,
    )


def _adhoc(sql: str, **kw: Any) -> Leg:
    lexed = sqltext.check(sql, None, "postgres")
    assert isinstance(lexed, sqltext.Lexed)
    return Leg(
        id="c0",
        registration=REG,
        kind="sql",
        runner=postgres.run,
        statement=sql,
        lexed=lexed,
        named=True,
        **kw,
    )


def _search() -> Leg:
    """A `search.query` leg of the operation, as a live search runs it."""
    return search_ops._leg(REG, OP, {"id": 2}, postgres.run, bodies=False)


async def _run(*legs: Leg, wait_s: float = 5.0) -> list[LegResult]:
    return await broker.run(list(legs), time.monotonic() + wait_s, reach())


@pytest.fixture
def pool(monkeypatch: pytest.MonkeyPatch) -> FakePool:
    held = FakePool(Script(rows=[(2, "b")]))
    serve(monkeypatch, ROW, held)
    return held


async def test_an_operation_runs_once_in_a_read_only_transaction_that_rolls_back(
    pool: FakePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    draws: list[tuple[str, int]] = []

    async def draw(method_class: str = "default", **_: Any) -> None:
        draws.append((method_class, pool.acquired))

    monkeypatch.setattr(upstream_draw, "draw", draw)
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("searched", None)
    assert result.table is not None and result.table.rows == ((2, "b"),)
    assert result.table.columns == (("id", "int4"), ("note", "text"))
    assert result.stats is not None and result.stats.upstream_calls == 1
    assert result.estimate is not None and not result.estimate.estimable
    # One draw, before the connection was acquired.
    assert draws == [("default", 0)]
    [con] = pool.connections
    assert con.calls == [
        ("transaction", {"readonly": True}),
        ("begin",),
        ("prepare", OP.body["sql"]),
        ("cursor", (2,), 256),
        ("rollback",),
    ]


async def test_a_plain_source_runs_only_while_its_host_resolves_to_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = FakePool(Script(rows=[(2, "b")]))
    looked = serve(monkeypatch, pg_source_row(REG, secure=0), held)
    addresses = {"pg.example.com": "127.0.0.1"}

    async def vet(org: str, host: str) -> tuple[str, tuple[str, ...]]:
        return "", (addresses[host],)

    monkeypatch.setattr(registrations, "vet", vet)
    monkeypatch.setattr(registrations, "pin", _PIN)
    [result] = await _run(_leg())
    assert result.state == "searched" and looked == ["127.0.0.1"]
    addresses["pg.example.com"] = "203.0.113.9"
    registrations._PINS.clear()  # as after the 5 s a pin is kept
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("unavailable", "registration_refused")
    assert looked == ["127.0.0.1"] and held.acquired == 1
    assert broker._breaker(REG).state == "CLOSED"


async def test_a_budget_refusal_opens_no_connection(
    pool: FakePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def denied(*_: Any, **__: Any) -> None:
        raise upstream_draw.BudgetDenied(7.0, datetime.now(UTC), "rate_limited")

    monkeypatch.setattr(upstream_draw, "draw", denied)
    [result] = await _run(_leg())
    assert (result.state, result.retry_after_s) == ("rate_limited", 7)
    assert result.stats is not None and result.stats.upstream_calls == 0
    assert pool.acquired == 0
    assert broker._breaker(REG).state == "CLOSED"


async def test_a_budget_store_that_does_not_answer_opens_no_connection(
    pool: FakePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*_: Any, **__: Any) -> None:
        raise upstream_budget.Unavailable("the budget store did not answer")

    monkeypatch.setattr(upstream_draw, "draw", down)
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("unavailable", None)
    assert pool.acquired == 0


@pytest.mark.parametrize("adhoc", [False, True])
async def test_estimate_only_sends_nothing(monkeypatch: pytest.MonkeyPatch, adhoc: bool) -> None:
    held = FakePool()
    looked = serve(monkeypatch, ROW, held)
    draws: list[str] = []

    async def draw(method_class: str = "default", **_: Any) -> None:
        draws.append(method_class)

    monkeypatch.setattr(upstream_draw, "draw", draw)
    leg = _adhoc("SELECT 1 AS n", estimate_only=True) if adhoc else _leg(estimate_only=True)
    [result] = await _run(leg)
    assert result.state == "searched"
    assert result.estimate is not None and result.estimate.estimable is False
    assert result.stats is not None and result.stats.upstream_calls == 0
    assert (draws, looked, held.acquired) == ([], [], 0)


async def test_too_many_connections_reads_skipped_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The role's connection limit, shared by every process, says nothing of the
    database's health: legs it refuses never open the breaker, and the next leg runs."""
    monkeypatch.setattr(settings, "live_breaker_failures", 2)
    held = FakePool(Script(rows=[(1, "a")]))
    held.acquire_error = asyncpg.TooManyConnectionsError("too many connections for role")
    serve(monkeypatch, ROW, held)
    for _ in range(settings.live_breaker_failures + 1):
        [result] = await _run(_leg())
        assert (result.state, result.reason) == ("skipped", "budget")
    assert broker._breaker(REG).state == "CLOSED"
    held.acquire_error = None
    [result] = await _run(_leg())
    assert result.state == "searched"


async def test_a_header_that_drifted_from_the_spec_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = FakePool(Script(header=(("id", "int4"), ("note", "varchar")), rows=[(1, "a")]))
    serve(monkeypatch, ROW, held)
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("unavailable", "upstream_error")
    assert result.detail == {"class": "columns_mismatch", "identifier": ""}
    [con] = held.connections
    assert ("rollback",) in con.calls and not any(c[0] == "cursor" for c in con.calls)


@pytest.mark.parametrize(
    ("sqlstate", "cls"),
    [
        ("42501", "access_denied"),
        ("25006", "access_denied"),
        ("42P01", "unknown_identifier"),
        ("57014", "timeout"),
        ("54000", "limit"),
        ("42601", "other"),
        ("22012", "other"),
    ],
)
async def test_a_server_error_answers_its_class_and_no_text(
    monkeypatch: pytest.MonkeyPatch, sqlstate: str, cls: str
) -> None:
    error = asyncpg.PostgresError.new(
        {"C": sqlstate, "S": "ERROR", "M": 'relation "zq-canary" does not exist'}
    )
    held = FakePool(Script(error=error))
    serve(monkeypatch, ROW, held)
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("unavailable", "upstream_error")
    assert result.detail == {"class": cls, "identifier": ""}
    assert "zq-canary" not in repr(result)


async def test_a_value_the_driver_could_not_send_leaves_the_breaker_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The driver's own data error, raised before anything is sent, carries no severity:
    it says nothing of the database. A data exception the server raised has one, and is
    judged as any statement's failure."""
    monkeypatch.setattr(settings, "live_breaker_failures", 1)
    unsent = asyncpg.DataError("invalid input for query argument $1: 'x'")
    serve(monkeypatch, ROW, FakePool(Script(error=unsent, raise_at="cursor")))
    for _ in range(settings.live_breaker_failures + 1):
        [result] = await _run(_leg())
        assert (result.state, result.reason) == ("unavailable", "upstream_error")
        assert result.detail == {"class": "other", "identifier": ""}
    assert broker._breaker(REG).state == "CLOSED"


async def test_an_unknown_name_the_source_declares_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = asyncpg.PostgresError.new({"C": "42703", "M": 'column "note" does not exist'})
    serve(monkeypatch, ROW, FakePool(Script(error=error)))
    [result] = await _run(_leg())
    assert result.detail == {"class": "unknown_identifier", "identifier": "note"}


async def test_an_ad_hoc_statement_runs_as_written_with_distinct_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = FakePool(Script(header=(("n", "int4"), ("n", "int4")), rows=[(1, 2)]))
    serve(monkeypatch, ROW, held)
    [result] = await _run(_adhoc("SELECT 1 AS n, 2 AS n;"))
    assert result.table is not None
    assert result.table.columns == (("n", "int4"), ("n_2", "int4"))
    [con] = held.connections
    assert ("prepare", "SELECT 1 AS n, 2 AS n") in con.calls
    assert ("cursor", (), 256) in con.calls


async def test_a_call_cut_at_its_deadline_answers_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    held = FakePool(Script(rows=[HANG]))
    serve(monkeypatch, ROW, held)
    started = time.monotonic()
    [result] = await _run(_leg(), wait_s=1.0)
    assert time.monotonic() - started < 2.0
    assert (result.state, result.reason) == ("cut_off", "deadline")
    assert result.stats is not None and result.stats.cancel_confirmed is None


# A statement the server refuses, one it ends at the role's statement timeout, and one
# still running at the leg's deadline: each with the request's time and what its leg reads.
_FAILURES: dict[str, tuple[Script, float, tuple[str, str]]] = {
    "refused": (
        Script(error=asyncpg.PostgresError.new({"C": "22012", "S": "ERROR"})),
        5.0,
        ("unavailable", "upstream_error"),
    ),
    "statement_timeout": (
        Script(error=asyncpg.PostgresError.new({"C": "57014", "S": "ERROR"})),
        5.0,
        ("unavailable", "upstream_error"),
    ),
    "cut": (Script(rows=[HANG]), 0.5, ("cut_off", "deadline")),
}


@pytest.mark.parametrize("failure", ["refused", "statement_timeout"])
async def test_an_ad_hoc_statements_own_failure_never_opens_the_breaker_operations_share(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A reader's statement that the server refused, or ended at the role's statement
    timeout, failed on its own: such legs leave the breaker closed, and the next operation
    runs."""
    monkeypatch.setattr(settings, "live_breaker_failures", 1)
    script, wait_s, outcome = _FAILURES[failure]
    serve(monkeypatch, ROW, FakePool(script))
    for _ in range(settings.live_breaker_failures + 1):
        [result] = await _run(_adhoc("SELECT 1 / 0 AS n"), wait_s=wait_s)
        assert (result.state, result.reason) == outcome
    assert broker._breaker(REG).state == "CLOSED"
    serve(monkeypatch, ROW, FakePool(Script(rows=[(2, "b")])))
    [result] = await _run(_leg())
    assert result.state == "searched"


@pytest.mark.parametrize("sqlstate", ["42601", "2201B", "XX000"])
async def test_a_search_legs_error_the_server_answered_never_opens_the_breaker(
    monkeypatch: pytest.MonkeyPatch, sqlstate: str
) -> None:
    """A search's words are every searcher's: a query or a pattern the server refused
    with a SQLSTATE is that search's own, and leaves closed the breaker that the source's
    operations share, which the same failure of an operation opens."""
    monkeypatch.setattr(settings, "live_breaker_failures", 1)
    error = asyncpg.PostgresError.new({"C": sqlstate, "S": "ERROR"})
    serve(monkeypatch, ROW, FakePool(Script(error=error)))
    for _ in range(settings.live_breaker_failures + 1):
        [result] = await _run(_search())
        assert (result.state, result.reason) == ("unavailable", "upstream_error")
    assert broker._breaker(REG).state == "CLOSED"
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("unavailable", "upstream_error")
    assert broker._breaker(REG).state == "OPEN"


_LEGS: dict[str, Callable[[], Leg]] = {
    "op": _leg,
    "adhoc": lambda: _adhoc("SELECT 1 AS n"),
    "search": _search,
}


@pytest.mark.parametrize(
    ("failure", "kind"),
    [
        ("refused", "op"),
        ("statement_timeout", "op"),
        ("cut", "op"),
        ("cut", "adhoc"),
        ("statement_timeout", "search"),
    ],
)
async def test_an_operations_failure_or_any_cut_counts_against_the_breaker(
    monkeypatch: pytest.MonkeyPatch, failure: str, kind: str
) -> None:
    """An operation's failure counts, and so do any leg's cut at the deadline, which no
    cancel confirms, and a search's end at the role's statement timeout, as a ClickHouse
    search's end at the target's time limit does: a server that stopped answering reads
    so."""
    monkeypatch.setattr(settings, "live_breaker_failures", 1)
    script, wait_s, outcome = _FAILURES[failure]
    serve(monkeypatch, ROW, FakePool(script))
    [result] = await _run(_LEGS[kind](), wait_s=wait_s)
    assert (result.state, result.reason) == outcome
    assert broker._breaker(REG).state == "OPEN"


@pytest.mark.parametrize("sqlstate", ["57P01", "57P02", "58030", "XX001"])
@pytest.mark.parametrize("kind", ["adhoc", "search"])
async def test_the_servers_own_failure_runs_once_more_and_opens_the_breaker(
    monkeypatch: pytest.MonkeyPatch, kind: str, sqlstate: str
) -> None:
    """A shutdown, a crash, a system error or corrupted data is the server's failure,
    whatever the statement was, as a dropped connection is: an ad hoc or a search leg runs
    once more, and its failure counts against the breaker the source's operations share."""
    monkeypatch.setattr(settings, "live_breaker_failures", 1)
    held = FakePool(Script(error=asyncpg.PostgresError.new({"C": sqlstate, "S": "FATAL"})))
    serve(monkeypatch, ROW, held)
    [result] = await _run(_LEGS[kind]())
    assert (result.state, result.reason) == ("unavailable", "upstream_error")
    assert held.acquired == 2
    assert broker._breaker(REG).state == "OPEN"


async def test_rows_past_the_bound_prove_more_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, ROW, FakePool(Script(rows=[(i, "x") for i in range(5)])))
    [result] = await _run(_leg(max_rows=2))
    assert result.table is not None and len(result.table.rows) == 2
    assert result.table.total_exact is False


def test_parameters_bind_in_declared_order_a_duration_as_a_timedelta() -> None:
    op = pg_operation(
        params=(Param("window", "duration"), Param("id", "int"), Param("tags", "array_string"))
    )
    assert postgres.args_of(op, {"window": 90, "id": 3, "tags": ["a"]}) == [
        timedelta(seconds=90),
        3,
        ["a"],
    ]
    assert postgres.args_of(op, {"window": None, "id": None, "tags": []}) == [None, None, []]


@pytest.mark.parametrize(
    ("value", "written"),
    [
        (clock(12, 30), "12:30:00.000000"),
        (datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC), "2026-01-02T03:04:05.000000Z"),
        (date(2026, 1, 2), "2026-01-02"),
        (Decimal("1.50"), "1.50"),
        (UUID(int=1), "00000000-0000-0000-0000-000000000001"),
        (timedelta(days=1), 86400.0),
        (b"\x00\x01", "AAE="),
        (2**60, str(2**60)),
        (asyncpg.Range(1, 5), "[1,5)"),
        (asyncpg.Range(None, 5, upper_inc=True), "(,5]"),
        (asyncpg.Range(empty=True), "empty"),
        (pgtypes.BitString("0101"), "0101"),
        (pgtypes.Point(1, 2), [1.0, 2.0]),
        (pgtypes.Box(pgtypes.Point(1, 2), pgtypes.Point(0, 0)), [[1.0, 2.0], [0.0, 0.0]]),
        (pgtypes.Path(pgtypes.Point(1, 2), pgtypes.Point(3, 4)), [[1.0, 2.0], [3.0, 4.0]]),
        (pgtypes.Polygon(pgtypes.Point(1, 2), pgtypes.Point(3, 4)), [[1.0, 2.0], [3.0, 4.0]]),
        ([[1, 2], [3, None]], [[1, 2], [3, None]]),
        ([asyncpg.Range(1, 2)], ["[1,2)"]),
    ],
)
def test_a_value_is_written_as_a_reply_writes_it(value: Any, written: Any) -> None:
    assert jsonrows.normalise(postgres.pg_value(value)) == written
