"""loom.write_trace against a live server: a memory.set and an observe.record each record a
request row naming their operation, with the insert funnel's spans (under the ClickHouse
authority) or the memory commit's (under Postgres), an acceptance inside the request's wall
and the statements the request ran; a step memory.set left after its answer records a row
under its request, in the same (org, namespace), over HTTP and over MCP alike; a capture
queued in a session answers on its one inbox statement and lands in a step of its own."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest

from server.core import pg
from server.core.datetimes import naive_utc_now
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

clickhouse_authority = pytest.mark.skipif(
    pg.enabled(), reason="the ClickHouse insert funnel; the Postgres commit's case follows"
)
postgres_authority = pytest.mark.skipif(
    not pg.enabled(), reason="a memory commits to Postgres under its authority alone"
)


def _post(
    base: str,
    token: str,
    op: str,
    body: dict[str, Any],
    request_id: str,
    *,
    client: httpx.Client | None = None,
) -> Any:
    post = client.post if client else httpx.post
    r = post(
        f"{base}/v1/{op}",
        json=body,
        headers={"Authorization": f"Bearer {token}", "X-Request-Id": request_id},
        timeout=60.0,
    )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return r.json()


_COLUMNS = (
    "ts, org, namespace, operation, request_id, step, latency_ms, accepted_ms, lag_ms,"
    " span_ms, ch_statements, provider_ms, failed"
)
# The server's clock against this process's: both read UTC on one host in the suite.
_CLOCK_SLACK = timedelta(seconds=5)


def _written_since(row: dict[str, Any], since: datetime) -> None:
    """`row` was written after `since` and before now."""
    assert since - _CLOCK_SLACK <= row["ts"] <= naive_utc_now() + _CLOCK_SLACK


def _rows(ch_client: Any, where: str, value: str) -> list[dict[str, Any]]:
    """The rows whose `where` column (`request_id` or `org`) is `value`."""
    return list(
        ch_client.query(
            f"SELECT {_COLUMNS} FROM loom.write_trace WHERE {where} = {{value:String}}",
            parameters={"value": value},
        ).named_results()
    )


async def _request_row(
    base: str, token: str, op: str, body: dict[str, Any], ch_client: Any
) -> dict[str, Any]:
    """The request row of one `op` call, once it landed."""
    request_id = f"wt-{uuid.uuid4().hex[:16]}"
    sent = naive_utc_now()
    _post(base, token, op, body, request_id)

    async def landed() -> list[dict[str, Any]] | None:
        return [r for r in _rows(ch_client, "request_id", request_id) if r["step"] == ""] or None

    [row] = await eventually(landed, max_wait=30, description="the write trace row")
    assert row["request_id"] == request_id
    assert row["lag_ms"] == 0  # a step's column
    _written_since(row, sent)
    return row


def _assert_step(row: dict[str, Any], org: str, ns: str) -> None:
    """The `loom-set-entities` step row of a `memory.set` in (org, ns): its run, its lag
    from its queueing inside the request, and the spans and statements it ran itself."""
    assert (row["org"], row["namespace"], row["operation"]) == (org, ns, "memory.set")
    assert (row["accepted_ms"], row["provider_ms"], row["failed"]) == (0, 0, False)
    assert 0 < row["latency_ms"] <= row["lag_ms"]
    assert row["ch_statements"] > 0
    assert all(ms <= row["latency_ms"] for ms in row["span_ms"].values())


# A first write naming two entities leaves its graph projection as an after-answer step.
_TWO_ENTITIES = {
    "agent": "a",
    "memory_key": "trace/step",
    "value": "The deploy moved to friday.",
    "entities": ["deploy", "friday"],
}


@clickhouse_authority
@pytest.mark.parametrize(
    ("op", "body"),
    [
        (
            "memory.set",
            {"agent": "a", "memory_key": "trace/plain", "value": "The build runs on Linux."},
        ),
        ("observe.record", {"agent": "a", "tool_name": "Bash", "tool_input": {"command": "ls"}}),
    ],
)
async def test_a_write_records_where_its_time_went(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    op: str,
    body: dict[str, Any],
) -> None:
    org, ns = unique_org("write-trace"), "traced"
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    row = await _request_row(
        control_plane_url, token, op, {"org": org, "namespace": ns, **body}, ch_client
    )
    assert (row["org"], row["namespace"], row["operation"], row["failed"]) == (
        org,
        ns,
        op,
        False,
    )
    assert 0 < row["accepted_ms"] <= row["latency_ms"]
    assert row["provider_ms"] <= row["latency_ms"]
    span_ms = row["span_ms"]
    for span in ("memory.write.heads", "memory.write.refusals", "memory.write.insert"):
        assert span in span_ms, sorted(span_ms)
    assert {"fence.admit", "fence.release"} <= set(span_ms)
    assert span_ms["memory.write.insert"] <= row["latency_ms"]
    assert row["ch_statements"] > 0


@postgres_authority
async def test_a_postgres_commit_records_its_acceptance(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("write-trace-pg"), "traced"
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    body = {"org": org, "namespace": ns, "agent": "a", "memory_key": "trace/pg"}
    row = await _request_row(
        control_plane_url,
        token,
        "memory.set",
        {**body, "value": "The build runs on Linux."},
        ch_client,
    )
    assert (row["org"], row["namespace"], row["operation"], row["failed"]) == (
        org,
        ns,
        "memory.set",
        False,
    )
    assert 0 < row["accepted_ms"] <= row["latency_ms"]
    assert row["provider_ms"] <= row["latency_ms"]
    assert "pg.commit.memory" in row["span_ms"], sorted(row["span_ms"])
    assert row["span_ms"]["pg.commit.memory"] <= row["latency_ms"]


async def test_a_step_after_the_answer_records_its_lag(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """A first write naming two entities projects its graph edges after its answer. The
    step's lag runs from its queueing inside the request, so it is at least its own run."""
    org, ns = unique_org("write-trace-step"), "traced"
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    request_id = f"wt-{uuid.uuid4().hex[:16]}"
    body = {"org": org, "namespace": ns, **_TWO_ENTITIES}
    sent = naive_utc_now()
    _post(control_plane_url, token, "memory.set", body, request_id)

    async def landed() -> dict[str, dict[str, Any]] | None:
        rows = {r["step"]: r for r in _rows(ch_client, "request_id", request_id)}
        return rows if {"", "loom-set-entities"} <= set(rows) else None

    rows = await eventually(landed, max_wait=30, description="the request and step rows")
    _assert_step(rows["loom-set-entities"], org, ns)
    _written_since(rows["loom-set-entities"], sent)


@clickhouse_authority
async def test_a_queued_capture_answers_on_its_inbox_entry_and_lands_in_a_step(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """A capture in a session answers once its inbox entry is written, the one statement of
    its request, and its row lands in the `observe.land` step after the answer."""
    org, ns = unique_org("write-trace-capture"), "traced"
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    body = {
        "org": org,
        "namespace": ns,
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "tool_name": "Bash",
        "tool_input": {"command": "ls"},
    }
    # The cache is per process. Reuse the connection to measure the worker we warmed.
    with httpx.Client() as client:
        warm = f"wt-{uuid.uuid4().hex[:16]}"
        first = _post(control_plane_url, token, "observe.record", body, warm, client=client)
        request_id = f"wt-{uuid.uuid4().hex[:16]}"
        sent = naive_utc_now()
        body["tool_input"] = {"command": "pwd"}
        out = _post(control_plane_url, token, "observe.record", body, request_id, client=client)
    assert (first["queued"], out["queued"]) == (True, True)

    async def landed() -> dict[str, dict[str, Any]] | None:
        rows = {r["step"]: r for r in _rows(ch_client, "request_id", request_id)}
        return rows if {"", "observe.land"} <= set(rows) else None

    rows = await eventually(landed, max_wait=30, description="the request and step rows")
    request, step = rows[""], rows["observe.land"]
    assert request["ch_statements"] == 1
    assert (step["org"], step["namespace"], step["operation"], step["failed"]) == (
        org,
        ns,
        "observe.record",
        False,
    )
    assert 0 < step["latency_ms"] <= step["lag_ms"]
    assert step["ch_statements"] > 0
    _written_since(step, sent)


async def test_an_mcp_write_records_its_request_and_its_step(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """Over MCP the request row and its step row carry the call's request id and operation,
    as they do over HTTP."""
    org, ns = unique_org("write-trace-mcp"), "traced"
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=60.0
    ) as client:
        hello = {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "write-trace"},
        }
        r = await client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": hello}
        )
        assert r.status_code == 200 and "result" in r.json(), r.text
        session = {"Mcp-Session-Id": r.headers["Mcp-Session-Id"]}
        arguments = {"namespace": ns, **_TWO_ENTITIES}
        params = {"name": "loom_op", "arguments": {"op": "memory.set", "arguments": arguments}}
        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": params}
        r = await client.post("/mcp", json=call, headers=session)
        assert r.status_code == 200 and "error" not in r.json(), r.text
        assert r.json()["result"].get("isError") is not True, r.text

    async def landed() -> dict[str, dict[str, Any]] | None:
        rows = {r["step"]: r for r in _rows(ch_client, "org", org)}
        return rows if {"", "loom-set-entities"} <= set(rows) else None

    rows = await eventually(landed, max_wait=30, description="the request and step rows")
    request, step = rows[""], rows["loom-set-entities"]
    assert (request["namespace"], request["operation"]) == (ns, "memory.set")
    assert request["request_id"] and step["request_id"] == request["request_id"]
    _assert_step(step, org, ns)
