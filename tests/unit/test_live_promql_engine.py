"""The PromQL runner sends one request per leg to the pinned address of its registration,
with the Host header and TLS server name of the registered host, never following a
redirect. It checks the step, points and ranges first and answers a refusal or an
estimate with nothing sent and nothing drawn; it draws once per request on the query's
class, withholds a series the enforced matchers contradict, cuts the series at the cap,
and keeps the upstream's text, the credential, the tenant value and the query out of
every answer and log line."""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any, cast

import httpx
import pydantic
import pytest
import re2

from server.clients import upstream_draw
from server.core import gcra, read_envelope
from server.core.caller_regex import PatternTooLargeError, compile_caller_regex
from server.core.read_envelope import ReplyBudget
from server.core.upstream_budget import BudgetKey
from server.live.api.models import LiveCallIn, LiveQueryInput
from server.live.api.models_sources import Matcher, PromqlOptions
from server.live.app import broker, query, registrations
from server.live.app.engines import promql as engine
from server.live.app.registrations import Pinned
from server.live.domain import digests, jsonrows, outcomes, promql
from server.live.domain.model import (
    Leg,
    LegContext,
    LegResult,
    Limits,
    Operation,
    Param,
    Registration,
    SourceRow,
    Spec,
)
from server.settings import settings
from tests.fixtures.live.clickhouse import source_row
from tests.fixtures.live.handles import MemoryHandles
from tests.fixtures.live.promql_api import FakePromql, duration_s, series
from tests.fixtures.live.registrations import reach, registration
from tests.unit.upstream_budget_fake import FakeBudgets

TOKEN = "tok-3b9f1c-secret"
TENANT = "acme-tenant-7"
ADDRESS = "203.0.113.7"
REG = registration("metrics", engine="promql")
OPTIONS = {
    "path_prefix": "/prometheus",
    "auth": "bearer",
    "tenant_header": "X-Scope-OrgID",
    "tenant_value": TENANT,
    "enforced_matchers": [{"label": "tenant", "op": "=", "value": "a"}],
}
TEMPLATE = 'sum by (instance, tenant) (rate(up{service="${service}"}[5m]))'
OP = Operation(
    id="request_rate",
    kind="query",
    title="Request rate",
    description="Requests per second by instance.",
    body={"promql": TEMPLATE, "query": "range"},
    params=(
        Param("service", "string", required=True, max_length=64),
        Param("start", "datetime", required=True, pair="end", max_range_s=31 * 86_400),
        Param("end", "datetime", required=True, pair="start"),
        Param("step", "duration", required=True, min=15),
    ),
    columns=promql.MATRIX,
)
INSTANT = Operation(
    id="current",
    kind="query",
    title="Current",
    description="The current value.",
    body={"promql": 'up{service="${service}"}', "query": "instant"},
    params=(Param("service", "string", required=True), Param("time", "datetime")),
    columns=promql.VECTOR,
)
END = datetime(2026, 12, 1, 12, tzinfo=UTC)
HOUR = {"service": "api", "start": END - timedelta(hours=1), "end": END, "step": 60.0}
MIB = jsonrows.RESERVE_CHUNK
# A reply budget that holds the first of five 1 KB series, and then a page of them at a
# time.
SERIES_PAGE_CHARS = 4_000
# A repeat whose program RE2's default memory bound holds and a matcher's does not.
OVER_BOUND = r"\pL{400}"
# One alternation of 41 service names, as long as a matcher's value may be.
SERVICE_NAMES = "|".join(f"checkout-service-eu-{i:04d}" for i in range(41))


def _row(ad_hoc_sql: int = 0, **limits: Any) -> SourceRow:
    return source_row(
        REG,
        engine="promql",
        host="metrics.example.com",
        port=443,
        login="",
        objects=[],
        objects_json="[]",
        database="",
        engine_json=json.dumps(OPTIONS),
        limits_json=json.dumps({"max_range_s": 31 * 86_400, **limits}),
        ad_hoc_sql=ad_hoc_sql,
    )


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakePromql]:
    """Every PromQL client reads the fake, the stored row is `_row()` with its credential
    opened, and each host is vetted to `ADDRESS`."""
    held = FakePromql(series(3, tenant="a", service="api"))
    stored = {"row": _row()}

    async def leg_row(_: Any) -> SourceRow:
        return stored["row"]

    async def pin(row: Any, host: str | None = None) -> Pinned:
        return Pinned(host or row.host, ADDRESS, "")

    monkeypatch.setattr(registrations, "leg_row", leg_row)
    monkeypatch.setattr(registrations, "pin", pin)
    monkeypatch.setattr(engine, "unseal", lambda purpose, sealed: TOKEN)
    monkeypatch.setattr(engine, "_CLIENTS", engine._Clients())
    monkeypatch.setattr(
        engine, "new_client", lambda _: httpx.AsyncClient(transport=held.transport())
    )
    held.row = stored  # type: ignore[attr-defined]
    yield held


def _limits(fake: FakePromql, **limits: Any) -> None:
    fake.row["row"] = _row(**limits)  # type: ignore[attr-defined]


def _store_matcher_past_the_bound(fake: FakePromql, **limits: Any) -> None:
    """The stored row holds a matcher whose pattern passes the bound, which no add stores."""
    matcher = {"label": "tenant", "op": "=~", "value": OVER_BOUND}
    options = json.dumps(OPTIONS | {"enforced_matchers": [matcher]})
    fake.row["row"] = replace(_row(**limits), engine_json=options)  # type: ignore[attr-defined]


def _leg(op: Operation | None = OP, params: dict[str, Any] | None = None, **kw: Any) -> Leg:
    return Leg(
        id=kw.pop("leg_id", "p0"),
        registration=REG,
        kind="op" if op is not None else "promql",
        runner=engine.run,
        operation=op,
        params=HOUR if params is None else params,
        named=True,
        **kw,
    )


def _labels(result: LegResult) -> list[dict[str, str]]:
    """The label map of each series of a result's rows."""
    assert result.table is not None
    return [cast("dict[str, str]", row[0]) for row in result.table.rows]


async def _run(*legs: Leg) -> list[LegResult]:
    return await broker.run(list(legs), time.monotonic() + 5, reach())


def _ctx() -> LegContext:
    return LegContext(
        org="acme",
        request_id="req-1",
        index=0,
        deadline=time.monotonic() + 30,
        request_deadline=time.monotonic() + 31,
        principal="p-alice",
        traceparent="00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01",
        nonce="0a1b2c3d",
    )


async def test_a_range_request_goes_to_the_pinned_address_as_the_registered_host(
    fake: FakePromql, draw_scope: Any
) -> None:
    with broker.result_lease():
        answer = await engine.run(_leg(), _ctx())
    [sent] = fake.sent
    assert sent.method == "POST"
    assert str(sent.url) == f"https://{ADDRESS}/prometheus/api/v1/query_range"
    assert sent.headers["host"] == "metrics.example.com"
    assert sent.extensions["sni_hostname"] == "metrics.example.com"
    assert sent.headers["authorization"] == f"Bearer {TOKEN}"
    assert sent.headers["x-scope-orgid"] == TENANT
    assert sent.headers["traceparent"] == _ctx().traceparent
    [recorded] = fake.requests
    assert recorded.form["query"] == (
        'sum by (instance, tenant) (rate(up{service="api",tenant="a"}[5m]))'
    )
    assert recorded.form["start"] == f"{(END - timedelta(hours=1)).timestamp():.3f}"
    assert recorded.form["end"] == f"{END.timestamp():.3f}"
    assert recorded.form["step"] == "60.000"
    assert 0 < float(recorded.form["timeout"]) < 30
    assert answer.state == "searched" and answer.table is not None
    assert [len(r[1]) for r in answer.table.rows] == [61, 61, 61]  # type: ignore[arg-type]
    assert answer.estimate is not None and answer.estimate.points == 61


def test_the_timeout_and_step_are_plain_seconds_the_api_parses() -> None:
    form = engine.asked("up", "range", HOUR).form(9.75)
    assert (form["timeout"], form["step"]) == ("9.750", "60.000")
    assert duration_s(form["timeout"]) == 9.75 and duration_s(form["step"]) == 60
    assert duration_s("1m30s") == 90 and duration_s("10s") == 10
    assert duration_s("9.750s") is None and duration_s("") is None


async def test_a_redirect_is_an_upstream_error_and_is_not_followed(fake: FakePromql) -> None:
    fake.status = 302
    [result] = await _run(_leg())
    assert (result.state, result.reason, result.detail.get("class")) == (
        "unavailable",
        "upstream_error",
        "other",
    )
    assert [r.path for r in fake.requests] == ["/prometheus/api/v1/query_range"]


async def test_estimate_only_answers_the_points_with_nothing_sent_or_drawn(
    fake: FakePromql, upstream_budgets: FakeBudgets
) -> None:
    [alone] = await _run(_leg(estimate_only=True))
    assert alone.state == "searched" and alone.table is None
    assert alone.estimate is not None and alone.estimate.points == 61
    assert alone.estimate.ceiling == Limits().max_points_per_series
    assert alone.stats is not None and alone.stats.upstream_calls == 0
    assert fake.requests == [] and upstream_budgets.log == []
    [run] = await _run(_leg())
    assert run.estimate == alone.estimate
    [instant] = await _run(_leg(INSTANT, {"service": "api"}, estimate_only=True))
    assert instant.estimate is not None and instant.estimate.points == 1


async def test_thirty_days_at_fifteen_seconds_is_refused_before_any_request(
    fake: FakePromql, upstream_budgets: FakeBudgets
) -> None:
    month = {**HOUR, "start": END - timedelta(days=30), "step": 15.0}
    [result] = await _run(_leg(params=month))
    assert (result.state, result.reason) == ("refused", "estimate_over_budget")
    assert result.estimate is not None and result.estimate.points == 172_801
    assert result.rewrite is not None and "172,801 points per series" in result.rewrite["text"]
    assert fake.requests == [] and upstream_budgets.log == []


@pytest.mark.parametrize(
    ("status", "error_type", "cls"),
    [
        (401, "bad_data", "access_denied"),
        (403, "bad_data", "access_denied"),
        (400, "bad_data", "other"),
        (422, "execution", "other"),
        # The API answers a query timeout 503 and a cancel 499.
        (503, "timeout", "timeout"),
        (499, "canceled", "timeout"),
        (500, "bad_data", "other"),
        (404, "bad_data", "other"),
    ],
)
async def test_each_status_maps_to_its_class_and_no_upstream_text(
    fake: FakePromql, status: int, error_type: str, cls: str
) -> None:
    """A query error is never tried again, whatever its status."""
    fake.status, fake.error_type = status, error_type
    [result] = await _run(_leg())
    assert (result.state, result.reason, result.detail.get("class")) == (
        "unavailable",
        "upstream_error",
        cls,
    )
    assert "secret upstream text" not in repr(result)
    assert len(fake.queries()) == 1


async def test_an_execution_error_at_a_limit_reads_limit(fake: FakePromql) -> None:
    fake.status, fake.error_type = 422, "execution"
    fake.error = "query processing would load too many samples into memory"
    [result] = await _run(_leg())
    assert result.detail.get("class") == "limit"


@pytest.mark.parametrize(("status", "error_type"), [(502, None), (503, None), (500, "internal")])
async def test_a_server_error_is_transient_and_tried_once_more(
    fake: FakePromql, status: int, error_type: str | None
) -> None:
    """A 5xx that names no query error, a 503 without `Retry-After` among them."""
    fake.status, fake.error_type = status, error_type
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("unavailable", "upstream_error")
    assert result.detail.get("class") is None
    assert len(fake.queries()) == 2


async def test_a_429_pauses_the_credential_for_the_next_leg(
    fake: FakePromql, upstream_budgets: FakeBudgets
) -> None:
    fake.status, fake.retry_after = 429, "7"
    [limited] = await _run(_leg())
    assert (limited.state, limited.reason, limited.retry_after_s) == ("rate_limited", None, 7)
    [held] = await _run(_leg())
    assert held.state == "rate_limited" and held.retry_after_s is not None
    assert held.stats is not None and held.stats.upstream_calls == 0
    assert len(fake.queries()) == 1


@pytest.mark.parametrize(
    ("status", "retry_after", "paused_s"),
    [
        # An HTTP date, two hours from the request: a rate limit, not a transient failure
        # tried again.
        (503, timedelta(hours=2), gcra.MAX_PAUSE_S),
        # The wait is the budget's, which caps any one pause.
        (429, "1000000000", gcra.MAX_PAUSE_S),
        (503, "7", 7),
    ],
)
async def test_a_rate_limit_waits_the_pause_the_budget_recorded(
    fake: FakePromql,
    upstream_budgets: FakeBudgets,
    status: int,
    retry_after: str | timedelta,
    paused_s: float,
) -> None:
    if isinstance(retry_after, timedelta):
        retry_after = format_datetime(datetime.now(UTC) + retry_after, usegmt=True)
    fake.status, fake.retry_after = status, retry_after
    [limited] = await _run(_leg())
    assert (limited.state, limited.reason) == ("rate_limited", None)
    assert limited.retry_after_s is not None and 0 < limited.retry_after_s <= paused_s
    assert limited.retry_after_s > paused_s - 2
    assert len(fake.queries()) == 1


@pytest.mark.parametrize(
    ("op", "params", "cls"),
    [(OP, HOUR, "promql.range"), (INSTANT, {"service": "api"}, "promql.instant")],
)
async def test_each_request_draws_once_on_its_class(
    fake: FakePromql,
    upstream_budgets: FakeBudgets,
    op: Operation,
    params: dict[str, Any],
    cls: str,
) -> None:
    [result] = await _run(_leg(op, params))
    assert result.state == "searched"
    key = BudgetKey("acme", f"source:{REG.source_id}", "promql", cls)
    assert upstream_budgets.grants(key) == 1
    assert {k.method_class for k, *_ in upstream_budgets.log} == {cls}


async def test_a_refused_draw_sends_nothing(
    fake: FakePromql, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuse(method_class: str = "default", **_: Any) -> None:
        raise upstream_draw.BudgetDenied(4.0, END, "rate_limited")

    monkeypatch.setattr(upstream_draw, "draw", refuse)
    [result] = await _run(_leg())
    assert (result.state, result.retry_after_s) == ("rate_limited", 4.0)
    assert result.estimate is not None and result.estimate.points == 61
    assert fake.requests == []


async def test_series_over_the_cap_are_cut_and_flagged(fake: FakePromql) -> None:
    fake.stored = series(8, tenant="a", service="api")
    _limits(fake, max_series=5)
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("cut_off", "series")
    assert result.rows == 5
    assert result.table is not None and (result.table.total, result.table.total_exact) == (8, True)
    instances = [labels["instance"] for labels in _labels(result)]
    assert instances == sorted(instances)


async def test_a_series_the_matchers_contradict_is_withheld(fake: FakePromql) -> None:
    fake.mode = "leaky"
    fake.stored = series(2, tenant="a", service="api") + series(3, tenant="b", service="api")
    [result] = await _run(_leg())
    assert result.state == "searched" and result.rows == 2
    assert result.table is not None
    assert {labels["tenant"] for labels in _labels(result)} == {"a"}
    assert result.withheld.get("unplaceable") == 3


async def test_a_body_over_the_bound_is_cut_off_bytes(
    fake: FakePromql, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "live_result_max_bytes", 4096)
    fake.padding = 8192
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("cut_off", "bytes")
    assert result.rows == 0


async def test_a_body_over_the_bound_names_the_declared_columns(
    fake: FakePromql, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An instant operation may declare the scalar shape, not its kind's first."""
    monkeypatch.setattr(settings, "live_result_max_bytes", 4096)
    fake.padding = 8192
    scalar = replace(INSTANT, columns=promql.SCALAR)
    [result] = await _run(_leg(scalar, {"service": "api"}))
    assert (result.state, result.reason) == ("cut_off", "bytes")
    assert result.table is not None
    assert result.table.columns == promql.SCALAR


async def test_the_body_counts_against_the_result_bytes_and_its_rows_take_it_over(
    fake: FakePromql, draw_scope: Any
) -> None:
    """A small answer padded past 3 MiB holds the four chunks its body was read under,
    and its rows, which replace the body, add nothing to them."""
    fake.padding = 3 * MIB
    with broker.result_lease():
        before = broker._RESULTS.reserved
        answer = await engine.run(_leg(), _ctx())
        assert answer.state == "searched" and answer.table is not None
        assert 0 < answer.bytes < MIB
        assert broker._RESULTS.reserved - before == 4 * MIB


async def test_a_body_the_process_has_no_room_for_is_skipped_for_budget(
    fake: FakePromql, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(broker, "result_bytes_per_process", lambda: 2 * MIB)
    fake.padding = 3 * MIB
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("skipped", "budget")
    assert result.table is None and len(fake.queries()) == 1


def test_rows_past_the_body_grant_are_held_past_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rows wider than the body they were built from exist once built: what the body's
    grant leaves over is counted past the process's bound."""
    monkeypatch.setattr(broker, "result_bytes_per_process", lambda: MIB)
    with broker.result_lease():
        before = broker._RESULTS.reserved
        reserved = engine._Reserved()
        assert reserved.room(10) and not reserved.room(MIB + 10)
        reserved.take_over(MIB + 10)
        assert broker._RESULTS.reserved - before == MIB + 10


def test_a_regex_matcher_reads_a_newline_as_the_api_does() -> None:
    """Prometheus 3 anchors a matcher's regular expression as `^(?s:…)$`, so `.` matches
    a newline: a series an upstream returns against `tenant!~"b.*"` is withheld whatever
    its value holds."""
    result = [
        {"metric": {"tenant": "b\nx"}, "value": [1, "1"]},
        {"metric": {"tenant": "a"}, "value": [1, "1"]},
    ]
    body = json.dumps({"status": "success", "data": {"resultType": "vector", "result": result}})
    excluded = Matcher(label="tenant", op="!~", value="b.*")
    answered = engine.read_answer(body.encode(), (excluded,), 10)
    assert answered is not None and answered.withheld == 1
    assert [row[0] for row in answered.rows] == [{"tenant": "a"}]
    assert promql.matches({"tenant": "b\nx"}, Matcher(label="tenant", op="=~", value="b.x"))
    assert "missing )" in (promql.regex_error("(unclosed") or "")


def test_a_pattern_past_the_memory_bound_is_refused_as_one_re2_cannot_read() -> None:
    refused = promql.regex_error(OVER_BOUND)
    assert refused is not None and "pattern too large - compile failed" in refused


@pytest.mark.parametrize(
    ("pattern", "value"),
    [
        ("api|web|worker-.*", "worker-7"),
        (".{0,200}", "x" * 200),
        ("(?i)prod.*", "PROD-eu"),
        (SERVICE_NAMES, "checkout-service-eu-0040"),
    ],
)
def test_a_matcher_of_ordinary_shape_compiles_within_the_bound(pattern: str, value: str) -> None:
    assert len(SERVICE_NAMES) == 1024  # the longest value a matcher takes
    assert promql.regex_error(pattern) is None
    assert promql.matches({"service": value}, Matcher(label="service", op="=~", value=pattern))


def _compiles(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every pattern a matcher compiles from here on, in order."""
    compiled: list[str] = []

    def counted(pattern: str, **options: Any) -> Any:
        compiled.append(pattern)
        return compile_caller_regex(pattern, **options)

    monkeypatch.setattr(promql, "compile_caller_regex", counted)
    return compiled


def test_the_memo_keeps_a_matched_pattern_and_not_a_validated_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A body is validated before its caller's role is checked, so validating a pattern
    adds nothing to the memo: the first series compiles it again, and the memo answers
    the next."""
    compiled = _compiles(monkeypatch)
    # A pattern the process-wide memo cannot hold from another test.
    pattern = f"tenant-{uuid.uuid4().hex}-.*"
    assert promql.regex_error(pattern) is None
    matcher = Matcher(label="tenant", op="=~", value=pattern)
    assert compiled == [pattern, pattern]  # `regex_error`, then the model's own check
    series_labels = {"tenant": pattern.removesuffix(".*") + "a"}
    assert promql.matches(series_labels, matcher)
    assert compiled == [pattern, pattern, pattern]
    assert promql.matches(series_labels, matcher)
    assert promql.matches({"tenant": "b"}, matcher) is False
    assert compiled == [pattern, pattern, pattern]


def test_a_body_validated_through_the_model_keeps_no_pattern(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A body's options are validated before its caller's role is checked. Their patterns
    reach neither the matcher memo, nor the options kept for a stored text, nor the regex
    module's cache: the same body compiles them again, and so does the first series."""
    compiled = _compiles(monkeypatch)
    pattern = f"tenant-{uuid.uuid4().hex}-.*"
    body = {"enforced_matchers": [{"label": "tenant", "op": "=~", "value": pattern}]}
    re2.purge()
    [matcher] = PromqlOptions.model_validate(body).enforced_matchers
    PromqlOptions.model_validate(body)
    assert compiled == [pattern, pattern]
    assert re2._Regexp._make.cache_info().currsize == 0
    assert promql.matches({"tenant": pattern.removesuffix(".*") + "a"}, matcher)
    assert compiled == [pattern, pattern, pattern]


async def test_legs_on_one_stored_text_validate_its_matchers_once(
    fake: FakePromql, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leg reads its row's options, and validating them compiles each `=~` matcher. The
    options are validated once for a stored text, so the next leg compiles nothing; a row
    that stores another text is validated when it is first read."""
    compiled = _compiles(monkeypatch)
    # A pattern no other test's stored text or matcher holds.
    pattern = f"a|tenant-{uuid.uuid4().hex}"
    options = OPTIONS | {"enforced_matchers": [{"label": "tenant", "op": "=~", "value": pattern}]}
    fake.row["row"] = replace(_row(), engine_json=json.dumps(options))  # type: ignore[attr-defined]
    [first] = await _run(_leg())
    assert (first.state, first.rows, len(fake.requests)) == ("searched", 3, 1)
    assert compiled == [pattern, pattern]  # the options' validation, then the first series
    [second] = await _run(_leg(leg_id="p1"))
    assert (second.state, second.rows, len(fake.requests)) == ("searched", 3, 2)
    assert compiled == [pattern, pattern]
    # The same options as another text: validated again, with the matcher memo answering.
    respelled = json.dumps(options, separators=(",", ":"))
    fake.row["row"] = replace(_row(), engine_json=respelled)  # type: ignore[attr-defined]
    [third] = await _run(_leg(leg_id="p2"))
    assert (third.state, third.rows, len(fake.requests)) == ("searched", 3, 3)
    assert compiled == [pattern, pattern, pattern]


def test_each_reader_of_a_stored_text_gets_its_own_options() -> None:
    """The validated options answer every reader of a stored text, and the model is not
    frozen: what one reader changes, the next does not see."""
    text = json.dumps(OPTIONS | {"tenant_value": f"tenant-{uuid.uuid4().hex}"})
    first = engine.options_of(text)
    first.enforced_matchers.clear()
    first.auth = "none"
    second = engine.options_of(text)
    assert second == PromqlOptions.model_validate_json(text)
    assert second is not first
    assert second.enforced_matchers[0] is not engine.options_of(text).enforced_matchers[0]


async def test_a_stored_matcher_past_the_bound_lets_no_series_through(fake: FakePromql) -> None:
    """A stored row may hold a pattern past the bound. Nothing reads it as a matcher that
    passes: the row's options do not load, so its leg fails with nothing sent, and a
    matcher held against a series raises, where None would keep the series."""
    stored = Matcher.model_construct(label="tenant", op="=~", value=OVER_BOUND)
    with pytest.raises(PatternTooLargeError):
        promql.matches({"tenant": "a"}, stored)
    result = [{"metric": {"tenant": "a"}, "value": [1, "1"]}]
    body = json.dumps({"status": "success", "data": {"resultType": "vector", "result": result}})
    with pytest.raises(PatternTooLargeError):
        engine.read_answer(body.encode(), (stored,), 10)
    _store_matcher_past_the_bound(fake)
    [leg] = await _run(_leg())
    assert (leg.state, leg.reason, leg.table) == ("unavailable", "upstream_error", None)
    assert fake.requests == []


async def test_the_pages_of_a_series_cut_count_only_the_series_held(
    fake: FakePromql, adhoc: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The call names every series that passed the matchers; its handle holds the
    `max_series` kept, so a page's `remaining` and the last page's total count those."""
    MemoryHandles().install(monkeypatch)
    _limits(fake, ad_hoc_sql=30, max_series=5)
    fake.stored = series(8, tenant="a", service="api", pad="x" * 1000)
    with read_envelope.bind_budget(ReplyBudget(chars=SERIES_PAGE_CHARS, bound_by="call")):
        call = await _ask("up")
        assert (call.status, call.reason, call.truncated) == ("cut_off", "series", True)
        assert (call.rows_total, call.handle.rows_total) == (8, 5)
        assert 0 < call.row_count < 5 and call.cut.remaining == 5 - call.row_count
        instances = [row["metric"]["instance"] for row in call.rows]
        nxt, last = call.cut.next, call
        while nxt is not None:
            out = await query.handle_live_query(LiveQueryInput(org="acme", **nxt.arguments))
            [last] = out.calls
            assert isinstance(last.rows, list)
            instances += [row["metric"]["instance"] for row in last.rows]
            if last.cut is not None:
                assert last.cut.remaining == 5 - len(instances)
            nxt = last.cut.next if last.cut is not None else None
    assert instances == [f"host-{i:03d}" for i in range(5)]
    assert last is not call and (last.rows_total, last.truncated) == (5, False)


async def test_a_spec_drift_reads_columns_mismatch_and_keeps_the_estimate(
    fake: FakePromql,
) -> None:
    fake.result_type = "vector"
    [result] = await _run(_leg())
    assert (result.reason, result.detail.get("class")) == ("upstream_error", "columns_mismatch")
    assert result.estimate is not None and result.estimate.points == 61


async def test_a_request_past_the_deadline_is_cut_off_and_keeps_the_estimate(
    fake: FakePromql, monkeypatch: pytest.MonkeyPatch
) -> None:
    def time_out(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("no answer", request=request)

    slow = httpx.MockTransport(time_out)
    monkeypatch.setattr(engine, "new_client", lambda _: httpx.AsyncClient(transport=slow))
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("cut_off", "deadline")
    assert result.estimate is not None and result.estimate.points == 61


async def test_an_ad_hoc_leg_checks_the_ranges_read_as_its_call_resolved(
    fake: FakePromql, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner reads no ad hoc text: the leg carries its ranges."""

    def unread(text: str) -> Any:
        raise AssertionError("the runner read the query again")

    monkeypatch.setattr(promql, "tokens", unread)
    # Past the source's 31 days.
    wide = ((40 * 86_400.0, None),)
    adhoc = _leg(None, {}, statement='rate(up{tenant="a"}[40d])', ranges=wide)
    [result] = await _run(replace(adhoc, kind="promql"))
    assert (result.state, result.reason) == ("refused", "required_filter_missing")
    assert fake.requests == []


@pytest.fixture
def adhoc(fake: FakePromql, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Ad hoc text on for the stored row, which the caller reads; each text read into
    tokens is recorded."""
    monkeypatch.setattr(settings, "live_sql_enabled", True)
    monkeypatch.setattr(settings, "live_sql_approval_role", "admin")
    _limits(fake, ad_hoc_sql=30)

    async def row(org: str, namespace: str, name: str, *, fresh: bool = False) -> Any:
        return fake.row["row"] if name == REG.source_name else None  # type: ignore[attr-defined]

    async def active_spec(reg: Registration) -> Spec:
        return Spec(reg.active_spec, reg.namespace, reg.source_name, {})

    read: list[str] = []
    tokens = promql.tokens

    def recorded(text: str) -> list[promql.Token]:
        read.append(text)
        return tokens(text)

    monkeypatch.setattr(registrations, "row", row)
    monkeypatch.setattr(registrations, "active_spec", active_spec)
    monkeypatch.setattr(promql, "tokens", recorded)
    monkeypatch.setattr(query, "current_auth", lambda: None)
    monkeypatch.setattr(broker, "request_reach", lambda auth: reach())
    return read


async def _ask(text: str, **params: Any) -> Any:
    call = LiveCallIn(source=f"{REG.namespace}/{REG.source_name}", promql=text, params=params)
    out = await query.handle_live_query(LiveQueryInput(org="acme", calls=[call]))
    [answer] = out.calls
    return answer


async def test_an_ad_hoc_query_on_a_stored_matcher_past_the_bound_sends_nothing(
    fake: FakePromql, adhoc: list[str]
) -> None:
    """The row's options do not load as the call resolves, so the request fails with
    nothing sent."""
    _store_matcher_past_the_bound(fake, ad_hoc_sql=30)
    with pytest.raises(pydantic.ValidationError, match="pattern too large - compile failed"):
        await _ask("up")
    assert fake.requests == []


async def test_an_ad_hoc_query_takes_the_matchers_once_as_its_call_resolves(
    fake: FakePromql, adhoc: list[str]
) -> None:
    fake.stored = series(2, tenant="a", service="api") + series(2, tenant="b", service="api")
    call = await _ask("up")
    assert call.status == "ok" and len(call.rows) == 2
    [recorded] = fake.requests
    assert recorded.path.endswith("/api/v1/query") and recorded.form["query"] == 'up{tenant="a"}'
    assert call.statement_digest == digests.statement_digest('up{tenant="a"}')
    assert adhoc == ["up"]


async def test_an_ad_hoc_range_binds_its_end_so_the_range_checked_is_the_one_sent(
    fake: FakePromql, adhoc: list[str]
) -> None:
    """A range call sends start, end and step, as a range operation declares them: an end
    left out would be read at bind and again, later, as the request is built. The
    source's range cap is 31 days, which a 300 s step holds under the points cap."""
    widest = {"start": "now-31d", "step": "300s"}
    left_out = await _ask("up", **widest)
    assert (left_out.status, left_out.reason) == ("refused", "param_invalid")
    assert left_out.rewrite["param"] == "end"
    assert fake.requests == []
    call = await _ask("up", **widest, end="now")
    assert call.status == "ok"
    [recorded] = fake.requests
    assert recorded.path.endswith("/api/v1/query_range")
    span = float(recorded.form["end"]) - float(recorded.form["start"])
    assert span == pytest.approx(31 * 86_400, abs=0.001)


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("sum(rate(by[5m]))", "unreadable"),
        ('up{job="x" or env="y"}', "unreadable"),
        # Ranges are read as the call resolves, as selectors are.
        ("rate(up[5m+1m])", "unreadable"),
        ("rate(up[later])", "unreadable"),
        ("+".join(["a"] * 20_000), "too_long"),
    ],
)
async def test_an_ad_hoc_query_refused_as_it_resolves_sends_nothing(
    fake: FakePromql, adhoc: list[str], text: str, rule: str
) -> None:
    call = await _ask(text)
    assert (call.status, call.reason) == ("refused", "sql_refused")
    assert call.rewrite["rule"] == rule
    assert call.rewrite["text"].startswith(outcomes.PROMQL_UNREADABLE[rule])
    assert call.statement_digest == digests.statement_digest(text)
    assert fake.requests == []


async def test_no_log_line_holds_the_token_the_tenant_or_the_query(
    fake: FakePromql, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await _run(_leg())
    fake.status = 403
    await _run(_leg())
    text = caplog.text
    assert TOKEN not in text and TENANT not in text
    assert "rate(up" not in text and 'service="api"' not in text
