# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""PromQL live sources against a fake Prometheus-compatible API on a loopback port,
through the real HTTP router in this process: a range past the points cap is refused
before any request; an ad hoc query gets the live source's matchers, and a series an
upstream returns against them is withheld; series past the cap are cut and flagged; the
checklist names the matchers and the caps, and an approved template runs from
`loom live query`; a reader of another namespace reaches nothing; and the credential
reaches no log record, span or Loom table."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.fixtures.live.canary import assert_canary_absent
from tests.fixtures.live.promql_api import FakePromql, series
from tests.integration._cli_in_process import answer_here, run_cli, served_by
from tests.integration._live_targets import host, post, token
from tests.integration._resources import unique_org
from tests.integration.fixtures_live import live_app  # noqa: F401

NS = "observability"
NAME = "metrics"
SOURCE = f"{NS}/{NAME}"
RATE = f"{SOURCE}/request_rate"
MATRIX = [
    {"name": "metric", "type": "Map(String, String)"},
    {"name": "values", "type": "Array(Tuple(Float64, String))"},
]
SPEC: dict[str, Any] = {
    "description": "Request metrics of the example services.",
    "operations": [
        {
            "id": "request_rate",
            "title": "Request rate",
            "description": "Requests per second by instance.",
            "promql": "sum by (instance) (rate(http_requests_total[5m]))",
            "query": "range",
            "params": [
                {"name": "start", "type": "datetime", "required": True, "pair": "end"},
                {"name": "end", "type": "datetime", "required": True, "pair": "start"},
                {"name": "step", "type": "duration", "required": True, "min": 15},
            ],
            "columns": MATRIX,
            "golden_params": {"start": "now-1h", "end": "now", "step": "60s"},
        }
    ],
}
HOUR = {"start": "now-1h", "end": "now", "step": "60s"}


@pytest.fixture
def fake() -> Iterator[tuple[FakePromql, int]]:
    """The fake API on a loopback port, holding three series of tenant `a` and two of
    tenant `b` for each of two metrics."""
    api = FakePromql(
        [
            *series(3, name="http_requests_total", tenant="a"),
            *series(2, name="http_requests_total", tenant="b"),
            *series(3, tenant="a"),
            *series(2, tenant="b"),
        ]
    )
    with api.serve() as port:
        yield api, port


@pytest.fixture
def switched_on(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    from server.settings import settings

    monkeypatch.setattr(settings, "live_sql_enabled", True)
    monkeypatch.setattr(settings, "live_sql_approval_role", "admin")
    return monkeypatch


def _options(tenant: str = "acme-tenant") -> dict[str, Any]:
    return {
        "auth": "bearer",
        "tenant_header": "X-Scope-OrgID",
        "tenant_value": tenant,
        "enforced_matchers": [{"label": "tenant", "op": "=", "value": "a"}],
    }


def _body(port: int, *, credential: str, tenant: str) -> dict[str, Any]:
    """The add body as the Live tab sends it: every limit, with a 31-day range and five
    series."""
    from server.live.api.models_sources import LiveLimits

    return {
        "name": NAME,
        "engine": "promql",
        "host": host(),
        "port": port,
        "secure": False,
        "credential": credential,
        "promql": _options(tenant),
        "limits": LiveLimits(max_range_s=31 * 86_400, max_series=5).model_dump(),
    }


async def _added(
    app: Any,
    mint: Any,
    port: int,
    *,
    ad_hoc: bool = False,
    credential: str = "tok-example",
    tenant: str = "acme-tenant",
) -> tuple[str, str, Any]:
    """A source added over HTTP: (org, admin token, the add's answer)."""
    org = unique_org("live-promql")
    admin = token(mint, org, NS, "admin")
    body = {"org": org, "namespace": NS, **_body(port, credential=credential, tenant=tenant)}
    if ad_hoc:
        body["ad_hoc_sql"] = True
    added = await post(app, admin, "live.source.add", body)
    assert added.status_code == 200, added.text[:800]
    return org, admin, added


async def _approve(app: Any, admin: str, org: str) -> None:
    where = {"org": org, "namespace": NS, "name": NAME}
    set_ = await post(app, admin, "live.source.set_spec", {**where, "spec": SPEC})
    assert set_.status_code == 200, set_.text[:800]
    digest = set_.json()["digest"]
    approved = await post(app, admin, "live.source.approve", {**where, "digest": digest})
    assert approved.status_code == 200, approved.text[:800]
    assert approved.json()["check_state"] == "ready", approved.json()


async def _ready(app: Any, mint: Any, port: int, **kw: Any) -> tuple[str, str]:
    """An approved source: (org, a viewer's token)."""
    org, admin, added = await _added(app, mint, port, **kw)
    assert added.json()["check_state"] == "pending", added.json()
    await _approve(app, admin, org)
    return org, token(mint, org, NS, "viewer")


async def _ask(app: Any, bearer: str, org: str, *calls: dict[str, Any]) -> dict[str, Any]:
    """The calls' answer, read from the source: no cached result is taken."""
    body = {"org": org, "calls": list(calls), "max_age_s": 0}
    answered = await post(app, bearer, "live.query", body)
    assert answered.status_code == 200, answered.text[:800]
    out: dict[str, Any] = answered.json()
    return out


def _rows(call: dict[str, Any]) -> list[dict[str, Any]]:
    """A call's rows with the columns every row shares put back."""
    shared = call.get("constants") or {}
    return [{**shared, **row} for row in call["rows"]]


def _lower(headers: dict[str, str]) -> dict[str, str]:
    return {k.lower(): v for k, v in headers.items()}


async def test_a_range_over_the_points_cap_is_refused_before_any_request(
    live_app: Any, mint_test_token: Any, fake: tuple[FakePromql, int]
) -> None:
    api, port = fake
    org, viewer = await _ready(live_app, mint_test_token, port)
    api.requests.clear()
    month = {"start": "now-30d", "end": "now", "step": "15s"}
    [call] = (await _ask(live_app, viewer, org, {"op": RATE, "params": month}))["calls"]
    assert (call["status"], call["reason"]) == ("refused", "estimate_over_budget"), call
    assert call["estimate"]["points"] == 172_801
    assert api.queries("/query_range") == []


async def test_an_ad_hoc_query_without_the_matcher_returns_only_matching_series(
    live_app: Any, mint_test_token: Any, fake: tuple[FakePromql, int], switched_on: Any
) -> None:
    api, port = fake
    api.stored = [*series(3, tenant="a"), *series(2, tenant="b")]
    org, viewer = await _ready(live_app, mint_test_token, port, ad_hoc=True)
    api.requests.clear()
    [call] = (await _ask(live_app, viewer, org, {"source": SOURCE, "promql": "up"}))["calls"]
    assert call["status"] == "ok", call
    rows = _rows(call)
    assert len(rows) == 3 and {r["metric"]["tenant"] for r in rows} == {"a"}
    [sent] = api.queries("/query")
    assert sent.form["query"] == 'up{tenant="a"}'
    assert call["statement_digest"]

    # An upstream that ignores the matchers returns tenant b too: those series are withheld.
    api.mode = "leaky"
    [call] = (await _ask(live_app, viewer, org, {"source": SOURCE, "promql": "up"}))["calls"]
    assert call["status"] == "ok", call
    rows = _rows(call)
    assert len(rows) == 3 and {r["metric"]["tenant"] for r in rows} == {"a"}
    assert call["rows_total"] == 3


async def test_series_over_the_cap_are_cut_and_flagged(
    live_app: Any, mint_test_token: Any, fake: tuple[FakePromql, int]
) -> None:
    api, port = fake
    api.stored = series(8, name="http_requests_total", tenant="a")
    org, viewer = await _ready(live_app, mint_test_token, port)
    [call] = (await _ask(live_app, viewer, org, {"op": RATE, "params": HOUR}))["calls"]
    assert (call["status"], call["reason"], call["truncated"]) == ("cut_off", "series", True)
    assert (call["row_count"], call["rows_total"]) == (5, 8)


async def test_the_checklist_names_matchers_and_caps_and_a_template_runs_from_the_cli(
    live_app: Any,
    mint_test_token: Any,
    fake: tuple[FakePromql, int],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from server.live.api.models_sources import PromqlOptions
    from server.live.app.engines import promql as engine

    api, port = fake
    org, admin, added = await _added(live_app, mint_test_token, port)
    listed = await post(live_app, admin, "live.source.list", {"org": org, "namespace": NS})
    assert listed.status_code == 200, listed.text[:800]
    [row] = listed.json()["sources"]
    assert row["check_state"] == "pending"
    by_code = {c["code"]: c for c in row["checks"]}
    assert all(c["ok"] for c in row["checks"]), row["checks"]
    assert by_code["promql_matchers"]["subject"] == 'tenant="a"'
    assert by_code["promql_caps"]["subject"] == (
        "range 31d, step at least 15s, 11000 points per series, 5 series"
    )
    assert row["promql"] == PromqlOptions.model_validate(_options()).model_dump()
    assert "tok-example" not in added.text + listed.text
    [buildinfo, probe] = api.requests
    assert _lower(buildinfo.headers)["authorization"] == "Bearer tok-example"
    assert _lower(buildinfo.headers)["x-scope-orgid"] == "acme-tenant"
    assert probe.form["query"] == "vector(1)"

    await _approve(live_app, admin, org)
    viewer = token(mint_test_token, org, NS, "viewer")
    # The harness routes every httpx client made after it to the app, so the leg's client
    # to the fake API is made first.
    upstream = engine.new_client(4)
    monkeypatch.setattr(engine, "new_client", lambda _: upstream)
    answer_here(served_by(live_app), monkeypatch, tmp_path, token=viewer)
    argv = ["live", "query", RATE, "start=now-1h", "end=now", "step=60s", "--json", "--org", org]
    code, printed, err = await run_cli(argv, capsys)
    assert code == 0, err[:800]
    [call] = json.loads(printed)["calls"]
    assert call["status"] == "ok", call
    rows = _rows(call)
    assert 0 < len(rows) <= 5
    assert all(len(r["values"]) <= 61 for r in rows)
    assert {r["metric"]["tenant"] for r in rows} == {"a"}


async def test_another_namespace_cannot_reach_the_registration(
    live_app: Any, mint_test_token: Any, fake: tuple[FakePromql, int], switched_on: Any
) -> None:
    api, port = fake
    org, _ = await _ready(live_app, mint_test_token, port, ad_hoc=True)
    api.requests.clear()
    other = token(mint_test_token, org, "elsewhere", "viewer")
    out = await _ask(
        live_app,
        other,
        org,
        {"op": RATE, "params": HOUR},
        {"source": SOURCE, "promql": "up"},
    )
    assert [(c["status"], c["reason"]) for c in out["calls"]] == [
        ("not_found", "unknown_operation")
    ] * 2
    assert api.requests == []


async def test_a_credential_reaches_no_log_line(
    live_app: Any,
    mint_test_token: Any,
    fake: tuple[FakePromql, int],
    ch_client: Any,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from server.core.ch import own_write_reads

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("loom.handlers")
    monkeypatch.setattr(trace, "get_tracer", lambda *_a, **_kw: tracer)
    caplog.set_level(logging.DEBUG)

    api, port = fake
    secret, tenant = f"tok-{uuid.uuid4().hex}", f"acme-{uuid.uuid4().hex}"
    org, viewer = await _ready(live_app, mint_test_token, port, credential=secret, tenant=tenant)
    [call] = (await _ask(live_app, viewer, org, {"op": RATE, "params": HOUR}))["calls"]
    assert call["status"] == "ok", call
    sent = _lower(api.queries("/query_range")[-1].headers)
    assert (sent["authorization"], sent["x-scope-orgid"]) == (f"Bearer {secret}", tenant)
    spans = exporter.get_finished_spans()
    with own_write_reads():
        assert_canary_absent(ch_client, secret, logs=caplog.records, spans=spans, allow=())
        # The tenant is the source's configuration, stored with it and shown to its admin.
        assert_canary_absent(
            ch_client, tenant, logs=caplog.records, spans=spans, allow=("loom.live_sources",)
        )
