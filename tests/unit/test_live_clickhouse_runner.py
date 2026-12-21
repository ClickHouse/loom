"""The ClickHouse runner reads one approved statement raw on the event loop, with its query
id, log comment, quota key and bound parameters, and answers rows only when the read ended
cleanly or Loom stopped it at a bound: an error trailer after rows, a header that drifted
from the spec or a driver error is a fixed failure that holds no upstream text."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import aiohttp
import pytest
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError, ProgrammingError

from server.clients import upstream_draw
from server.live.app import broker, registrations
from server.live.app.engines import clickhouse
from server.live.app.registrations import Pinned
from server.live.domain import digests
from server.live.domain.model import Leg, LegContext, LegResult
from server.settings import settings
from tests.fixtures.live.clickhouse import (
    ScriptedClient,
    ch_operation,
    clickhouse_registration,
    compact,
    source_row,
)
from tests.fixtures.live.registrations import reach

REG = clickhouse_registration()
ROW = source_row(REG)
OP = ch_operation()
HEADER = list(OP.columns)


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> ScriptedClient:
    """The client every leg gets, with the stored row and a vetted host behind it."""
    held = ScriptedClient(compact(HEADER))
    built: list[dict[str, Any]] = []

    async def leg_row(_: Any) -> Any:
        return ROW

    async def pin(row: Any, host: str | None = None) -> Pinned:
        return Pinned(host or row.host, "203.0.113.7", "")

    async def build(target: Any, **kw: Any) -> ScriptedClient:
        built.append({**target, **kw})
        return held

    monkeypatch.setattr(registrations, "leg_row", leg_row)
    monkeypatch.setattr(registrations, "pin", pin)
    monkeypatch.setattr(clickhouse.remote_clickhouse, "client", build)
    monkeypatch.setattr(clickhouse, "unseal", lambda purpose, sealed: "secret")
    held.built = built  # type: ignore[attr-defined]
    return held


def _leg(leg_id: str = "c0", **kw: Any) -> Leg:
    return Leg(
        id=leg_id,
        registration=REG,
        kind="op",
        runner=clickhouse.run_operation,
        operation=kw.pop("op", OP),
        params=kw.pop("params", {"service": "api"}),
        named=True,
        **kw,
    )


async def _run(*legs: Leg, wait_s: float = 5.0) -> list[LegResult]:
    return await broker.run(list(legs), time.monotonic() + wait_s, reach())


def _ctx(**kw: Any) -> LegContext:
    return LegContext(
        org="acme",
        request_id=kw.pop("request_id", "req-1"),
        index=kw.pop("index", 2),
        deadline=kw.pop("deadline", time.monotonic() + 30),
        request_deadline=time.monotonic() + 31,
        principal="p-alice",
        traceparent=kw.pop("traceparent", ""),
        nonce="0a1b2c3d",
        **kw,
    )


# ---- what a statement sends


async def test_a_run_sends_bound_parameters_and_its_tags_in_settings(
    client: ScriptedClient,
) -> None:
    client.bodies = [compact(HEADER, ["2026-01-01", "3"])]
    [result] = await _run(_leg(params={"service": "x' OR 1=1 --"}))
    assert result.state == "searched"
    [call] = client.calls
    # The statement is the approved text; the value is a parameter, never in the text.
    assert call["sql"] == OP.body["sql"]
    assert call["parameters"] == {"service": "x' OR 1=1 --"}
    assert call["fmt"] == "JSONCompactEachRowWithNamesAndTypes"
    sent = call["settings"]
    assert sent["query_id"].startswith("loom_") and sent["query_id"].endswith("_0_0_run")
    assert sent["quota_key"] == digests.principal_tag(
        "p-alice@example.com", secret=settings.jwt_secret
    )
    assert json.loads(sent["log_comment"]) == {
        "loom_request": sent["query_id"].split("_")[1],
        "op": "team/events/daily",
        "principal": sent["quota_key"],
    }
    assert sent["date_time_output_format"] == "iso"
    assert "workload_admission_timeout_ms" not in sent
    assert result.stats is not None and result.stats.remote_query_id == sent["query_id"]
    # The client is pinned to the vetted address, waiting past the registration's bound.
    [built] = client.built  # type: ignore[attr-defined]
    assert built["address"] == "203.0.113.7" and built["host"] == "ch.example.com"
    assert built["read_timeout_s"] > REG.limits.max_execution_s


def test_statement_settings_bound_the_run_by_the_deadline_and_the_registration() -> None:
    ctx = _ctx()
    near = clickhouse.statement_settings(ROW, ctx, time.monotonic() + 0.2, "run", op="daily")
    assert near["max_execution_time"] == 1
    far = clickhouse.statement_settings(ROW, ctx, time.monotonic() + 3600, "run", op="daily")
    assert far["max_execution_time"] == int(REG.limits.max_execution_s)
    assert far["query_id"] == "loom_req-1_0a1b2c3d_2_0_run"
    newer = source_row(REG, server_version="26.9.1.1")
    admitted = clickhouse.statement_settings(newer, ctx, time.monotonic() + 10, "run", op="daily")
    assert 9_000 <= admitted["workload_admission_timeout_ms"] <= 10_000


def test_statement_headers_carry_only_a_trace_context() -> None:
    assert clickhouse.statement_headers(_ctx()) == {}
    assert clickhouse.statement_headers(_ctx(traceparent="00-a-b-01")) == {
        "traceparent": "00-a-b-01"
    }


# ---- what a run answers


async def test_rows_decode_by_column_type(client: ScriptedClient) -> None:
    op = ch_operation(
        columns=(
            ("at", "DateTime64(3, 'UTC')"),
            ("big", "UInt64"),
            ("huge", "Int128"),
            ("price", "Decimal(18, 4)"),
            ("ratio", "Float64"),
            ("tags", "Array(Nullable(UInt64))"),
            ("attrs", "Map(String, Decimal(9, 2))"),
            ("pair", "Tuple(a UInt64, b String)"),
            ("note", "LowCardinality(Nullable(String))"),
        )
    )
    body = (
        b'["at","big","huge","price","ratio","tags","attrs","pair","note"]\n'
        b'["DateTime64(3, \'UTC\')","UInt64","Int128","Decimal(18, 4)","Float64",'
        b'"Array(Nullable(UInt64))","Map(String, Decimal(9, 2))","Tuple(a UInt64, b String)",'
        b'"LowCardinality(Nullable(String))"]\n'
        b'["2026-01-01T00:00:00.250Z","42","170141183460469231731687303715884105727",'
        b'0.0000,0.5,["1",null],{"k":12.50},{"a":"9007199254740993","b":"x"},null]\n'
    )
    client.bodies = [[body]]
    [result] = await _run(_leg(op=op))
    assert result.table is not None
    assert result.table.rows == (
        (
            "2026-01-01T00:00:00.250Z",
            42,
            "170141183460469231731687303715884105727",
            "0.0000",
            0.5,
            [1, None],
            {"k": "12.50"},
            {"a": "9007199254740993", "b": "x"},
            None,
        ),
    )


def test_decode_row_keeps_exact_decimals_and_safe_integers() -> None:
    decode = clickhouse.decode_row(
        ["Decimal(38, 10)", "Int64", "Float32", "Variant(String, UInt64)"]
    )
    assert decode([Decimal("0.0000001000"), "-9007199254740991", None, Decimal("1.5")]) == (
        "0.0000001000",
        -9007199254740991,
        None,
        1.5,
    )
    # A type the parser does not know still answers its values.
    assert clickhouse.decode_row(["Object('json')"])([{"a": Decimal("2.5")}]) == ({"a": 2.5},)


async def test_fields_project_and_reorder_with_their_own_types(client: ScriptedClient) -> None:
    client.bodies = [compact(HEADER, ["2026-01-02", "9007199254740993"])]
    [result] = await _run(_leg(fields=("n", "day")))
    assert result.table is not None
    assert result.table.columns == (("n", "UInt64"), ("day", "Date"))
    assert result.table.rows == (("9007199254740993", "2026-01-02"),)
    assert result.table.total_exact and result.table.total == 1


async def test_rows_split_across_chunks_are_read_whole(client: ScriptedClient) -> None:
    body = compact(HEADER, ["2026-01-01", "1"], ["2026-01-02", "2"])
    client.bodies = [[body[i : i + 7] for i in range(0, len(body), 7)]]
    [result] = await _run(_leg())
    assert result.table is not None and result.table.rows == (("2026-01-01", 1), ("2026-01-02", 2))
    assert client.opened[0].closed


@pytest.mark.parametrize(
    "trailer",
    [
        b"Code: 241. DB::Exception: Memory limit exceeded at host-a for user loom_reader\n",
        b"__exception__\nCode: 241. DB::Exception: Memory limit (for query) exceeded\n",
    ],
)
async def test_an_error_after_rows_is_a_failure_never_a_short_answer(
    client: ScriptedClient, trailer: bytes
) -> None:
    client.bodies = [[compact(HEADER, ["2026-01-01", "1"]), trailer]]
    [result] = await _run(_leg())
    assert (result.state, result.reason, result.table) == ("unavailable", "upstream_error", None)
    assert result.detail == {"class": "limit", "identifier": ""}
    assert "host-a" not in repr(result) and "loom_reader" not in repr(result)


async def test_a_drifted_header_is_columns_mismatch(client: ScriptedClient) -> None:
    client.bodies = [compact([("day", "Date"), ("n", "UInt32")], ["2026-01-01", 1])]
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("unavailable", "upstream_error")
    assert result.detail["class"] == "columns_mismatch"
    # The statement's own answer: the registration's other operations keep serving.
    assert broker._breaker(REG).state == "CLOSED"


async def test_a_line_past_the_byte_bound_cuts_the_call(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "live_result_max_bytes", 64)
    client.bodies = [[compact(HEADER, ["2026-01-01", "1"]) + b'["' + b"x" * 200]]
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("cut_off", "bytes")
    assert result.table is not None and result.table.rows == (("2026-01-01", 1),)
    assert result.table.total == 2 and not result.table.total_exact


async def test_rows_past_the_byte_bound_stop_the_read(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "live_result_max_bytes", 40)
    rows = [[f"2026-01-{d:02}", str(d)] for d in range(1, 20)]
    client.bodies = [compact(HEADER, *rows)]
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("cut_off", "bytes")
    assert result.table is not None and len(result.table.rows) == 2
    assert client.opened[0].closed


async def test_a_full_process_bound_skips_the_call(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(broker, "result_bytes_per_process", lambda: 0)
    client.bodies = [compact(HEADER, ["2026-01-01", "1"])]
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("skipped", "budget")
    assert broker._RESULTS.reserved == 0


@pytest.mark.parametrize(
    ("error", "cls", "identifier"),
    [
        (
            DatabaseError(
                "HTTPDriver for https://ch.example.com:8443 received ClickHouse error code 47\n"
                " Code: 47. DB::Exception: Unknown expression identifier `service` in scope "
                "SELECT ... (UNKNOWN_IDENTIFIER)"
            ),
            "unknown_identifier",
            "service",
        ),
        (
            DatabaseError("Code: 60. DB::Exception: Table db.secret_table does not exist."),
            "unknown_identifier",
            None,
        ),
        (
            ProgrammingError("Setting log_comment is read-only for user loom_reader"),
            "access_denied",
            None,
        ),
        (
            DatabaseError(
                "Code: 164. DB::Exception: loom_reader: Cannot modify 'max_execution_time'"
            ),
            "access_denied",
            None,
        ),
        (aiohttp.ClientPayloadError("Response payload is not completed"), "other", None),
    ],
)
async def test_a_driver_error_is_a_fixed_class_with_a_declared_identifier(
    client: ScriptedClient, error: Exception, cls: str, identifier: str | None
) -> None:
    client.bodies = [error]
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("unavailable", "upstream_error")
    assert result.detail == {"class": cls, "identifier": identifier or ""}


async def test_a_dropped_connection_runs_once_more_with_a_new_query_id(
    client: ScriptedClient,
) -> None:
    client.bodies = [
        OperationalError("Network Error: Server disconnected"),
        compact(HEADER, ["2026-01-01", "1"]),
    ]
    [result] = await _run(_leg())
    assert result.state == "searched"
    first, second = (c["settings"]["query_id"] for c in client.calls)
    assert first.endswith("_0_run") and second.endswith("_1_run") and first != second


async def test_a_budget_refusal_sends_nothing(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def denied(*_: Any, **__: Any) -> None:
        raise upstream_draw.BudgetDenied(7.0, datetime.now(UTC), "rate_limited")

    monkeypatch.setattr(upstream_draw, "draw", denied)
    [result] = await _run(_leg())
    assert (result.state, result.retry_after_s) == ("rate_limited", 7)
    assert result.stats is not None and result.stats.upstream_calls == 0
    assert client.calls == []
    assert broker._breaker(REG).state == "CLOSED"


async def test_a_refused_pin_refuses_the_leg(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(row: Any, host: str | None = None) -> Pinned:
        return Pinned(row.host, "", "the host resolves to a private address")

    monkeypatch.setattr(registrations, "pin", refused)
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("unavailable", "registration_refused")
    assert client.calls == []
    assert broker._breaker(REG).state == "CLOSED"


async def test_a_hanging_target_is_cut_at_the_deadline(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def hang(sql: str, **kwargs: Any) -> Any:
        await asyncio.Event().wait()

    monkeypatch.setattr(client, "raw_stream", hang)
    started = time.monotonic()
    [result] = await _run(_leg(), wait_s=0.6)
    assert (result.state, result.reason) == ("cut_off", "deadline")
    assert time.monotonic() - started < 1.5


# ---- clients


async def test_one_client_per_source_generation_and_host_and_older_ones_close(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    clients: list[ScriptedClient] = []

    async def build(target: Any, **kw: Any) -> ScriptedClient:
        clients.append(ScriptedClient(compact(HEADER)))
        return clients[-1]

    monkeypatch.setattr(clickhouse.remote_clickhouse, "client", build)
    pinned = Pinned("ch.example.com", "203.0.113.7", "")
    first = await clickhouse._CLIENTS.get(ROW, pinned)
    assert await clickhouse._CLIENTS.get(ROW, pinned) is first
    first.users += 1
    newer = source_row(REG, generation=2)
    second = await clickhouse._CLIENTS.get(newer, pinned)
    assert second is not first and first.retired
    # Still read through: it closes when its last reader leaves.
    assert not clients[0].closed
    clickhouse._CLIENTS.release(first)
    await _settle()
    assert clients[0].closed and not clients[1].closed


async def test_the_least_recently_used_client_is_evicted(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    clients: list[ScriptedClient] = []

    async def build(target: Any, **kw: Any) -> ScriptedClient:
        clients.append(ScriptedClient(compact(HEADER)))
        return clients[-1]

    monkeypatch.setattr(clickhouse.remote_clickhouse, "client", build)
    monkeypatch.setattr(clickhouse, "_CLIENTS", clickhouse._Clients(max_clients=2))
    for host in ("a.example.com", "b.example.com", "c.example.com"):
        await clickhouse._CLIENTS.get(ROW, Pinned(host, "203.0.113.7", ""))
    await _settle()
    assert [c.closed for c in clients] == [True, False, False]


async def test_a_credential_that_cannot_be_opened_refuses_the_leg(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(clickhouse, "unseal", lambda purpose, sealed: "")
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("unavailable", "registration_refused")


async def _settle() -> None:
    for _ in range(3):
        await asyncio.sleep(0)
