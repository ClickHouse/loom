"""An agent on the `coding+context` MCP listing, the one a coding-agent plugin opts into,
counts last month's crash reports by facet, against a ClickHouse server, through the
application in this process with sign-in required.

The reports a sync wrote carry `component`, `created_at` and `time_to_resolve`; a change
fixes a third of last month's, two are older, and one sits in a namespace the reader
cannot read. In order, `loom_search` with no query counts last month's reports by
component, `loom_search` with no query lists those no change fixes, and `loom_op` runs a
`knowledge.query` facets plan with the count and p95 time to resolve per component. Each
structured answer is validated with its op's output model from the registry.

A defect these fail on: counts read from the ranked page or that reach the unreadable
report, a listing that keeps a fixed report or lists out of date order, a quantile that is
not the exact one, an answer whose coverage is not complete, a model change the transport
does not carry, and a step that needs a statement from the agent. Skips without
LOOM_CH_HOST."""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from pydantic import TypeAdapter

from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.integration._facet_app import ITEM_BASE, Caller, facet, facet_app, synced
from tests.integration._item_links import Link, write_links
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

TOOLSET = "coding+context"
FACETS = [
    facet("component", "keyword"),
    facet("created_at", "datetime"),
    facet("time_to_resolve", "duration"),
]
CHANGE = "changes/checkout-retry.md"
NO_FIX = {"relations": ["fixes"], "direction": "in"}


def _reports(today: date) -> tuple[dict[str, dict[str, Any]], list[str], tuple[str, str]]:
    """The reports by id (their facets and time), the ids of last month's, and the bounds
    of last month as ISO text."""
    first = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    last = today.replace(day=1) - timedelta(days=1)
    # (day of last month, component or "" for none, time to resolve in seconds)
    month = [
        (2, "checkout", 3_600),
        (5, "checkout", 7_200),
        (9, "search", 1_800),
        (13, "checkout", 86_400),
        (17, "", 600),
        (21, "search", 5_400),
    ]
    reports: dict[str, dict[str, Any]] = {}
    for n, (day, component, seconds) in enumerate(month, start=1):
        reports[f"crash-{n}"] = _report(first.replace(day=day), component, seconds)
    for n, back in ((7, 10), (8, 40)):
        reports[f"crash-{n}"] = _report(first - timedelta(days=back), "checkout", 900)
    bounds = (f"{first.isoformat()}T00:00:00+00:00", f"{last.isoformat()}T23:59:59+00:00")
    return reports, [f"crash-{n}" for n in range(1, len(month) + 1)], bounds


def _report(day: date, component: str, seconds: int) -> dict[str, Any]:
    at = datetime(day.year, day.month, day.day, 9, tzinfo=UTC).isoformat()
    held = {"created_at": at, "time_to_resolve": seconds, "modified": at}
    return {**held, "component": component} if component else held


def _p95(values: list[float]) -> float:
    """The exact 95th percentile, interpolated between the two values around it."""
    ordered = sorted(values)
    at = 0.95 * (len(ordered) - 1)
    low = int(at)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (at - low)


def _sent_no_statement(arguments: Any) -> bool:
    """Whether no argument, at any depth, names a statement."""
    if isinstance(arguments, dict):
        return "sql" not in arguments and all(map(_sent_no_statement, arguments.values()))
    if isinstance(arguments, list):
        return all(map(_sent_no_statement, arguments))
    return True


async def _call(agent: Caller, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The structured answer of the tool `name`, which answers without an error."""
    result = await agent.mcp(TOOLSET, "tools/call", {"name": name, "arguments": arguments})
    assert result.get("isError") is not True, result
    return dict(result["structuredContent"])


def _valid(op: str, answer: dict[str, Any], *paths: str) -> None:
    """The values at `paths` of `answer` (`receipt.items` names a field of a nested model),
    each validated with its type in `op`'s output model from the registry. MCP leaves a
    value at its default out of an answer, so the answer whole is no model's."""
    for path in paths:
        model: Any = OPERATIONS_BY_NAME[op].output_model
        value: Any = answer
        *parents, name = path.split(".")
        for parent in parents:
            model, value = model.model_fields[parent].annotation, value[parent]
        TypeAdapter(model.model_fields[name].annotation).validate_python(value[name])


def _complete(coverage: dict[str, Any]) -> None:
    assert coverage["complete"] is True, coverage
    assert all(leg["state"] != "partial" for leg in coverage.get("legs", [])), coverage


async def test_a_viewer_counts_documents_over_http_and_mcp_with_sql_off(
    mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "ch_analysis_enabled", False)
    org = unique_org("count-journey")
    home = "reports"
    async with facet_app(monkeypatch) as client:
        writer = Caller(client, org, home, mint_test_token(org=org, namespaces=["*"]))
        for ns, uri in [(home, "manual/a"), (home, "notes/a"), ("other", "manual/b")]:
            await writer.ok("knowledge.add", namespace=ns, source_uri=uri, content="Out of memory")
        viewer = Caller(
            client, org, home, mint_test_token(org=org, namespaces=[home], roles=["viewer"])
        )
        plan = {
            "namespace": home,
            "datasets": [{"kind": "documents"}],
            "where": [
                {"column": {"column": "text"}, "op": "contains", "value": "out of memory"},
                {"column": {"column": "source_uri"}, "op": "starts_with", "value": "manual/"},
            ],
            "aggregates": [{"fn": "count", "name": "matches"}],
        }
        http = await viewer.ok("knowledge.query", **plan)
        mcp = await _call(viewer, "loom_op", {"op": "knowledge.query", "arguments": plan})
        refused = await viewer.refused("insights.query", 503, sql="SELECT 1")
    assert refused["code"] == "ANALYSIS_UNAVAILABLE"
    assert http["complete"] and mcp["complete"]
    assert http["rows"] == mcp["rows"] == [[1]]


async def test_an_agent_on_the_coding_and_context_listing_counts_crash_reports_by_facet(
    ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, tag = unique_org("crash-journey"), uuid.uuid4().hex[:6]
    home, hidden = f"crashes-{tag}", f"restricted-{tag}"
    reports, month, (first, last) = _reports(datetime.now(UTC).date())
    fixed = {month[1], month[3]}
    window = {"created_at": {"gte": first, "lte": last}}
    sent: list[dict[str, Any]] = []
    async with facet_app(monkeypatch) as client:
        writer = Caller(client, org, home, mint_test_token(org=org, namespaces=["*"]))
        await synced(ch_client, org, home, FACETS, reports)
        await synced(ch_client, org, hidden, FACETS, {"crash-9": reports[month[0]]})
        await writer.ok("knowledge.add", source_uri=CHANGE, title=CHANGE, content="Retry.")
        write_links(ch_client, org, *(Link(home, CHANGE, CHANGE, ITEM_BASE + n) for n in fixed))
        agent = Caller(
            client,
            org,
            home,
            mint_test_token(org=org, namespaces=[home], roles=["viewer"], subject="crash-agent"),
        )
        listed = await agent.mcp(TOOLSET, "tools/list", {})

        async def step(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            sent.append(arguments)
            return await _call(agent, name, arguments)

        # 1. Last month's reports counted by component, at any page size.
        counted = await step(
            "loom_search", {"query": "", "facets": window, "facet_counts": ["component"]}
        )
        one = await step(
            "loom_search",
            {"query": "", "facets": window, "facet_counts": ["component"], "top_k": 1},
        )
        # 2. Last month's reports no change fixes, newest first.
        unfixed = await step(
            "loom_search", {"query": "", "facets": window, "not_linked": NO_FIX, "top_k": 10}
        )
        # 3. The count and p95 time to resolve per component.
        plan = {
            "namespace": home,
            "datasets": [{"kind": "facets", "fields": [f["field"] for f in FACETS]}],
            "where": [
                {"column": {"column": "created_at"}, "op": "ge", "value": first},
                {"column": {"column": "created_at"}, "op": "le", "value": last},
            ],
            "group_by": [{"column": {"column": "component"}}],
            "aggregates": [
                {"fn": "count", "name": "reports"},
                {"fn": "p95", "column": {"column": "time_to_resolve"}, "name": "p95"},
            ],
        }
        aggregated = await step("loom_op", {"op": "knowledge.query", "arguments": plan})

    assert {"loom_search", "loom_op"} <= {tool["name"] for tool in listed["tools"]}
    for answer, paths in ((counted, ["facet_counts"]), (one, ["facet_counts"]), (unfixed, [])):
        _valid("search.query", answer, "coverage", *paths)
        _complete(answer["coverage"])
    _valid(
        "knowledge.query",
        aggregated,
        "columns",
        "rows",
        "complete",
        "receipt.coverage",
        "receipt.items",
    )

    components = counted["facet_counts"]["component"]
    assert components["values"] == [
        {"value": "checkout", "count": 3},
        {"value": "search", "count": 2},
    ]
    assert (components["other_count"], components["missing"]) == (0, 1)
    shown = sum(v["count"] for v in components["values"])
    assert shown + components["other_count"] + components["missing"] == len(month)
    assert one["facet_counts"] == counted["facet_counts"]

    hits = [h["source_uri"] for h in unfixed["knowledge"]["results"]]
    assert hits == [ITEM_BASE + n for n in reversed(month) if n not in fixed]

    by_component: dict[str, list[float]] = defaultdict(list)
    for n in month:
        if component := reports[n].get("component"):
            by_component[component].append(reports[n]["time_to_resolve"])
    assert aggregated["rows"] == [
        [component, len(seconds), pytest.approx(_p95(seconds))]
        for component, seconds in sorted(by_component.items())
    ]
    assert aggregated["complete"] is True and not aggregated.get("incomplete")
    receipt = aggregated["receipt"]
    assert receipt["items"] == len(month)
    # The share of last month's reports holding each field, to four places.
    shares = {"component": 5 / 6, "created_at": 1.0, "time_to_resolve": 1.0}
    assert receipt["coverage"] == pytest.approx(shares, abs=1e-4)
    assert all(map(_sent_no_statement, sent))
