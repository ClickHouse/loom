"""A PromQL spec: each operation is a range or an instant query whose placeholders take
typed parameters, escaped where they stand; a range query declares start, end and step;
its golden parameters render and read. Its golden check sends one request of each
operation's own kind to the pinned address, outside any leg: it draws nothing and holds
no result bytes."""

from __future__ import annotations

import asyncio
import copy
import json
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.clients import upstream_draw
from server.live.app import broker, registrations
from server.live.app.engines import promql as engine
from server.live.app.registrations import Pinned
from server.live.domain import promql
from server.live.domain.model import Limits, Param, SourceRow, Spec
from server.live.domain.spec import SpecRefusal
from tests.fixtures.live.clickhouse import source_row
from tests.fixtures.live.promql_api import FakePromql, series
from tests.fixtures.live.registrations import registration

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
MATRIX = [
    {"name": "metric", "type": "Map(String, String)"},
    {"name": "values", "type": "Array(Tuple(Float64, String))"},
]
VECTOR = [
    {"name": "metric", "type": "Map(String, String)"},
    {"name": "ts", "type": "Float64"},
    {"name": "value", "type": "String"},
]
RANGE_PARAMS = [
    {"name": "start", "type": "datetime", "required": True, "pair": "end", "max_range_s": 86400},
    {"name": "end", "type": "datetime", "required": True, "pair": "start"},
    {"name": "step", "type": "duration", "required": True, "min": 15},
]
RAW: dict[str, Any] = {
    "description": "Request metrics of the example services.",
    "operations": [
        {
            "id": "request_rate",
            "title": "Request rate",
            "description": "Requests per second by instance.",
            "promql": 'sum by (instance) (rate(http_requests_total{service="${service}"}[5m]))',
            "query": "range",
            "params": [
                {"name": "service", "type": "string", "required": True, "max_length": 64},
                *RANGE_PARAMS,
            ],
            "columns": MATRIX,
            "golden_params": {"service": "api", "start": "now-1h", "end": "now", "step": "60s"},
        },
        {
            "id": "up",
            "title": "Up",
            "description": "Whether each instance is up.",
            "promql": 'up{service="${service}"}',
            "query": "instant",
            "params": [
                {"name": "service", "type": "string", "required": True},
                {"name": "time", "type": "datetime"},
            ],
            "columns": VECTOR,
            "golden_params": {"service": "api"},
        },
    ],
}


def _raw(*changes: tuple[int, dict[str, Any]]) -> dict[str, Any]:
    raw = copy.deepcopy(RAW)
    for i, change in changes:
        raw["operations"][i].update(change)
    return raw


def _parse(raw: dict[str, Any]) -> Spec | list[SpecRefusal]:
    return promql.parse_spec(raw, namespace="ns", source_name="metrics", limits=Limits(), now=NOW)


def _refusals(raw: dict[str, Any]) -> list[tuple[str, str, str]]:
    parsed = _parse(raw)
    assert isinstance(parsed, list), "the spec parsed"
    return [(r.field, r.rule, r.detail) for r in parsed]


def test_the_spec_parses_with_its_result_shapes() -> None:
    parsed = _parse(RAW)
    assert isinstance(parsed, Spec), parsed
    assert parsed.operations["request_rate"].columns == promql.MATRIX
    assert parsed.operations["up"].columns == promql.VECTOR
    assert parsed.operations["request_rate"].body["query"] == "range"


def test_a_string_placeholder_outside_quotes_is_refused() -> None:
    raw = _raw((1, {"promql": 'up{service=~".*"} > ${service}'}))
    assert ("operations[1].promql", "placeholder_type", "service") in _refusals(raw)


def test_a_range_operation_without_step_is_refused() -> None:
    params = [p for p in RAW["operations"][0]["params"] if p["name"] != "step"]
    raw = _raw((0, {"params": params, "golden_params": {"service": "api", "start": "now-1h"}}))
    assert any(rule == "query_params" for _, rule, _ in _refusals(raw))


def test_a_step_finer_than_the_source_allows_is_refused() -> None:
    params = copy.deepcopy(RAW["operations"][0]["params"])
    params[-1]["min"] = 5
    assert ("operations[0].params.step.min", "limit", "min_step_s") in _refusals(
        _raw((0, {"params": params}))
    )


def test_an_instant_operation_takes_no_step_and_a_range_one_no_time() -> None:
    assert any(r == "query_params" for _, r, _ in _refusals(_raw((1, {"query": "range"}))))
    assert any(r == "columns_shape" for _, r, _ in _refusals(_raw((0, {"columns": VECTOR}))))


def test_a_sql_body_is_refused_on_a_promql_source() -> None:
    raw = _raw((1, {"sql": "SELECT 1"}))
    assert ("operations[1]", "engine_body", "a PromQL query: promql and query") in _refusals(raw)


def test_a_query_it_cannot_read_is_refused_when_the_spec_is_set() -> None:
    assert any(
        r == "query_unreadable"
        for _, r, _ in _refusals(_raw((1, {"promql": 'up{service="${service}"'})))
    )


def test_the_rules_every_engine_shares_hold_for_a_promql_operation() -> None:
    twice = _raw((1, {"audience": ["role:admin", "role:admin"]}))
    assert ("operations[1].audience", "audience", "role:admin") in _refusals(twice)
    unbound = _raw((1, {"golden_params": {}}))
    assert _refusals(unbound) == [
        ("operations[1].golden_params.service", "golden_params", "service")
    ]


def test_a_regex_placeholder_is_quoted_and_an_enum_one_is_not() -> None:
    template = 'up{job=~"${job}", env=~"${env}", name="${job}"}'
    types = {
        "job": Param("job", "string", required=True),
        "env": Param("env", "enum", values=("a.b", "c")),
    }
    rendered = promql.render_template(template, {"job": 'a.b"(c)', "env": "a.b"}, types)
    assert rendered == 'up{job=~"a\\\\.b\\"\\\\(c\\\\)", env=~"a.b", name="a.b\\"(c)"}'


def test_a_placeholder_after_a_comment_a_carriage_return_ends_stands_bare() -> None:
    template = "topk(${k}, up) # top ${k}\r> ${k}"
    assert [(p.name, p.place) for p in promql.placeholders(template)] == [
        ("k", "bare"),
        ("k", "other"),
        ("k", "bare"),
    ]


def test_golden_parameters_render_and_take_the_matchers() -> None:
    parsed = _parse(RAW)
    assert isinstance(parsed, Spec)
    op = parsed.operations["request_rate"]
    values = {"service": "api", "start": NOW, "end": NOW, "step": 60.0}
    text = promql.render_template(op.body["promql"], values, {p.name: p for p in op.params})
    tenant = [type("M", (), {"label": "tenant", "op": "=", "value": "a"})()]
    assert promql.inject(text, tenant).text == (
        'sum by (instance) (rate(http_requests_total{service="api",tenant="a"}[5m]))'
    )


# ---- the golden check

REG = registration("metrics", engine="promql")


def _row() -> SourceRow:
    options = {"auth": "bearer", "enforced_matchers": [{"label": "tenant", "value": "a"}]}
    return source_row(
        REG,
        engine="promql",
        host="metrics.example.com",
        port=443,
        login="",
        objects=[],
        objects_json="[]",
        engine_json=json.dumps(options),
    )


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakePromql]:
    """The fake behind every client, the host vetted, the credential opened, and any
    draw or result reservation raising: the golden check makes neither."""
    held = FakePromql(series(2, tenant="a", service="api"))

    async def pin(row: Any, host: str | None = None) -> Pinned:
        return Pinned(host or row.host, "203.0.113.9", "")

    def forbidden(*_: Any, **__: Any) -> Any:
        raise AssertionError("the golden check ran as a leg")

    monkeypatch.setattr(registrations, "pin", pin)
    monkeypatch.setattr(engine, "unseal", lambda purpose, sealed: "tok")
    monkeypatch.setattr(
        engine, "new_client", lambda _: httpx.AsyncClient(transport=held.transport())
    )
    monkeypatch.setattr(upstream_draw, "draw", forbidden)
    monkeypatch.setattr(broker, "reserve_result_bytes", forbidden)
    monkeypatch.setattr(engine, "run", forbidden)
    yield held


async def _check(spec: Spec) -> Any:
    return await engine.check_spec(_row(), spec, deadline=time.monotonic() + 30, principal="p")


async def test_check_spec_never_uses_the_runner(fake: FakePromql) -> None:
    parsed = _parse(RAW)
    assert isinstance(parsed, Spec)
    result = await _check(parsed)
    assert (result.code, result.ok, result.item) == ("golden", True, 8)
    assert sorted(r.path for r in fake.requests) == ["/api/v1/query", "/api/v1/query_range"]
    assert {str(r.url.host) for r in fake.sent} == {"203.0.113.9"}
    assert {r.headers["host"] for r in fake.sent} == {"metrics.example.com"}
    assert all('tenant="a"' in r.form["query"] for r in fake.requests)


async def test_a_vector_answer_for_a_range_operation_fails_golden(fake: FakePromql) -> None:
    parsed = _parse(RAW)
    assert isinstance(parsed, Spec)
    fake.result_type = "vector"
    result = await _check(parsed)
    assert (result.ok, result.detail, result.operation) == (
        False,
        "columns_mismatch",
        "request_rate",
    )
    assert result.subject == "column 2: the target returns ts, the spec declares values"


class _Trickle(httpx.AsyncByteStream):
    """A body that never ends, one byte at a time."""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            yield b" "
            await asyncio.sleep(0.01)


async def test_an_answer_that_trickles_past_the_deadline_fails_golden_as_timeout(
    fake: FakePromql, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed = _parse(RAW)
    assert isinstance(parsed, Spec)
    trickle = httpx.MockTransport(lambda request: httpx.Response(200, stream=_Trickle()))
    monkeypatch.setattr(engine, "new_client", lambda _: httpx.AsyncClient(transport=trickle))
    deadline = time.monotonic() + 0.3
    result = await engine.check_spec(_row(), parsed, deadline=deadline, principal="p")
    assert (result.ok, result.detail, result.operation) == (False, "timeout", "request_rate")
    assert time.monotonic() - deadline < 1


async def test_a_redirect_fails_golden_and_is_not_followed(fake: FakePromql) -> None:
    parsed = _parse(RAW)
    assert isinstance(parsed, Spec)
    fake.status = 307
    result = await _check(parsed)
    assert (result.ok, result.detail, result.operation) == (False, "other", "request_rate")
    assert len(fake.requests) == len(parsed.operations)


async def test_the_operations_are_checked_at_once_within_the_deadline(
    fake: FakePromql, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two operations whose answers each take most of the deadline both pass: they run at
    most `max_in_flight` at once, not one after the other."""
    parsed = _parse(RAW)
    assert isinstance(parsed, Spec) and len(parsed.operations) == 2
    inner = fake.transport()

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.4)
        return await inner.handle_async_request(request)

    slowed = httpx.MockTransport(slow)
    monkeypatch.setattr(engine, "new_client", lambda _: httpx.AsyncClient(transport=slowed))
    deadline = time.monotonic() + 0.7
    result = await engine.check_spec(_row(), parsed, deadline=deadline, principal="p")
    assert (result.code, result.ok) == ("golden", True)
