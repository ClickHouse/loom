# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""An alert run reaches its first evidence in two calls, through the Python SDK under a
workflow bot's own token, against the server in this process on the test's own ClickHouse
and Postgres: a ClickHouse live source over the run's error events, and three mapped live
sources run by the source worker's own live operation route
(`tests/fixtures/live/companion.py`).

1. The run starts under the bot's token, which carries no person.
2. One `search.query` with the alert's text and live legs answers the precedent memory,
   rows of the error events and the operation cards, and its coverage names each live
   leg: the events searched, the connected search skipped for want of a person, and the
   rate-limited status source with its wait.
3. One `live.query` of four calls answers a preview and a handle for the long error
   series, and the three small calls whole.
4. The coverage sentence names the skipped and the rate-limited leg in words, and the run
   went on.

The SDK sent two requests before the first evidence, the search's legs started together,
and the worker sent nothing for the connected search and one request to the rate-limited
status endpoint, retried nowhere."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.fixtures.live.companion import companion as companion  # the fixture
from tests.integration._cli_in_process import answer_here, served_by
from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    live_targets,
    post,
    served,
    store,
)
from tests.integration.fixtures_live import in_thread, registered, spec_file
from tests.integration.test_live_mapped_ops import NS, Scene
from tests.integration.test_live_mapped_ops import scene as scene  # the fixture
from tests.integration.test_pg_authority import pg_authority as pg_authority
from tests.integration.test_pg_authority import pg_conn as pg_conn

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

ALERT = "checkout errors: upstream timeout"
PRECEDENT = (
    "checkout errors: upstream timeout came from the payment pool last time; restarting "
    "the pool cleared them."
)
PRECEDENT_KEY = "checkout-timeouts"
# Services past the alert's own, each with one error six hours ago: the error count over
# the last day answers a row for each, more than the reply holds.
SERVICES = 2000
REPLY_CHARS = 20_000
# The two live searches start within this interval on the broker's clock.
TOGETHER_S = 0.05
EVENTS_SEARCH = f"{NS}/events/search_events"


def _string(name: str, max_length: int) -> dict[str, Any]:
    """A parameter schema of one required string."""
    return {
        "type": "object",
        "properties": {name: {"type": "string", "maxLength": max_length}},
        "required": [name],
        "additionalProperties": False,
    }


def _search(name: str, description: str, path: str, **extra: Any) -> dict[str, Any]:
    """A search operation sending the search's words to `/v1/<path>` as `q`, whose answer
    lists hits under `path`."""
    return {
        "name": name,
        "description": description,
        "kind": "search",
        "call": {"path": ["v1", path], "query": {"q": {"$param": "query"}}},
        "result_path": f"$.{path}",
        "parameters": _string("query", 200),
        "golden": {"query": "timeout"},
        "columns": [{"name": c, "path": f"$.{c}"} for c in ("id", "title", "url")],
        "item": {"id": "id", "title": "title", "url": "url"},
        **extra,
    }


INCIDENT: dict[str, Any] = {
    "name": "incident",
    "description": "One incident by its id: its state and the upstream that failed.",
    "kind": "get",
    "call": {"path": ["v1", "incidents", {"$param": "id"}]},
    "parameters": _string("id", 64),
    "golden": {"id": "INC-7"},
    "columns": [{"name": "id", "path": "$.id"}, {"name": "state", "path": "$.state"}],
}
WHO_IS_ON_CALL: dict[str, Any] = {
    "name": "who_is_on_call",
    "description": "Who is on call now for a service such as checkout.",
    "kind": "get",
    "call": {"path": ["v1", "oncall", {"$param": "id"}]},
    "parameters": _string("id", 64),
    "golden": {"id": "checkout"},
    "columns": [{"name": "service", "path": "$.service"}, {"name": "person", "path": "$.person"}],
}
# The caller's own pages, read with their own account.
FIND_PAGES = _search(
    "find_pages",
    "The pages sent to the caller whose text holds a phrase.",
    "pages",
    credential_mode="connected",
)
# Its hits read their id, title and link from the columns its item roles name.
FIND_STATUS = _search(
    "find_status",
    "Status page events whose text holds a phrase.",
    "events",
    columns=[
        {"name": "event", "path": "$.id"},
        {"name": "headline", "path": "$.title"},
        {"name": "link", "path": "$.url"},
    ],
    item={"id": "event", "title": "headline", "url": "link"},
)
# What the upstream answers each operation's call with, by path.
UPSTREAM: dict[str, Any] = {
    "/v1/incidents/INC-7": {"id": "INC-7", "state": "open"},
    "/v1/oncall/checkout": {"service": "checkout", "person": "dana"},
    "/v1/pages": {
        "pages": [{"id": "P-1", "title": "checkout", "url": "https://pages.example.com/P-1"}]
    },
    "/v1/events": {
        "events": [{"id": "S-1", "title": "checkout", "url": "https://status.example.com/S-1"}]
    },
}


def _events_spec(targets: LiveTargets) -> dict[str, Any]:
    """The events fixture spec on the run database, whose search operation answers an id,
    a title, a link and an excerpt, so a search asks it with its words, and whose `recent`
    reads the table itself."""
    raw = spec_file(targets, "spec_events.json")
    ops = {op["id"]: op for op in raw["operations"]}
    ops["search_events"]["sql"] = (
        "SELECT toString(id) AS id, service AS title, "
        "concat('https://errors.example.com/', toString(id)) AS url, message AS content "
        "FROM errors WHERE positionCaseInsensitive(message, {query:String}) > 0 "
        "ORDER BY ts DESC LIMIT 50"
    )
    ops["search_events"]["columns"] = [
        {"name": c, "type": "String"} for c in ("id", "title", "url", "content")
    ]
    recent = ops["recent"]
    del recent["view"]
    recent["sql"] = (
        "SELECT id, ts, service, message FROM errors WHERE ts >= {since:DateTime64(3)} "
        "ORDER BY ts DESC LIMIT 100"
    )
    return raw


def _seed(targets: LiveTargets) -> None:
    """The alert's two error events, minutes old, and one error of each of `SERVICES`
    other services six hours ago."""
    db = targets.database
    targets.ch.command(
        f"INSERT INTO {db}.errors (id, ts, service, level, message) "
        "SELECT 10000 + number, now64(3) - INTERVAL 6 HOUR, "
        f"concat('svc-', toString(number)), 'error', 'disk full' FROM numbers({SERVICES})"
    )
    targets.ch.command(
        f"INSERT INTO {db}.errors (id, ts, service, level, message) VALUES "
        f"(9001, now64(3) - INTERVAL 5 MINUTE, 'checkout', 'error', '{ALERT} after 30 s'), "
        f"(9002, now64(3) - INTERVAL 4 MINUTE, 'checkout', 'error', '{ALERT} on retry')"
    )


def _first_statement_at(targets: LiveTargets, address: str, after: float) -> float:
    """When the target started the first statement of operation `address` that a call
    sent after `after`, both as Unix seconds: its query log entry, found by the operation
    its log comment names, outside the checklist's statements."""
    targets.ch.command("SYSTEM FLUSH LOGS query_log")
    [(started,)] = targets.ch.query(
        "SELECT min(toUnixTimestamp64Micro(query_start_time_microseconds)) "
        "FROM system.query_log WHERE type = 'QueryStart' AND event_date >= yesterday() "
        "AND JSONExtractString(log_comment, 'op') = {op:String} "
        "AND NOT startsWith(query_id, 'loom_check_') "
        "AND toUnixTimestamp64Micro(query_start_time_microseconds) >= {after:Int64}",
        parameters={"op": address, "after": int(after * 1_000_000)},
    ).result_rows
    assert started, f"no statement of {address} in the query log"
    return int(started) / 1_000_000


async def test_an_alert_run_reaches_first_evidence_in_two_calls(
    scene: Scene,
    live_targets: LiveTargets,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from loom import Agent

    from server.core.read_envelope import LIVE_LEG_WORDS, REASON_WORDS, STATE_WORDS
    from server.live.api.models import LiveQueryOutput
    from server.live.app import search_ops
    from server.memory.api.models_loom_search import SearchOutput
    from server.settings import settings

    # The fake embedder ranks by shared trigrams, on which the default floor, set for a
    # model that embeds meaning, admits no card of this alert. The cards' order below
    # shows that the alert's words find them.
    monkeypatch.setattr(settings, "mcp_loom_search_catalog_min_similarity", 0.0)

    worker, org, admin = scene.worker, scene.org, scene.admin
    worker.http.update(UPSTREAM)
    await registered(
        scene.served,
        admin,
        org,
        NS,
        name="events",
        spec=_events_spec(live_targets),
        targets=live_targets,
    )
    _seed(live_targets)
    # The admin's own account approves the connected search.
    for name, live_ops in (
        ("incidents", [INCIDENT]),
        ("oncall", [WHO_IS_ON_CALL, FIND_PAGES]),
        ("status", [FIND_STATUS]),
    ):
        await registered(
            scene.served,
            admin,
            org,
            NS,
            name=name,
            spec={"live_ops": live_ops},
            engine="mapped",
            companion=worker,
        )
    precedent = {
        "org": org,
        "namespace": NS,
        "agent": "oncall-notes",
        "memory_key": PRECEDENT_KEY,
        "memory_type": "semantic",
        "value": PRECEDENT,
        "wait_for_verdict": True,  # searched right after
    }
    written = await post(scene.served, admin, "memory.set", precedent)
    assert written.status_code == 200, written.text[:800]
    # From here the status upstream answers every search with a 429.
    worker.http["/v1/events"] = httpx.Response(429, headers={"Retry-After": "30"})
    seen = len(worker.requests)

    # 1. The run starts under a workflow bot's own token: no person stands behind it.
    bot = scene.mint(org=org, namespaces=[NS], roles=["viewer"], subject="alert-bot")
    sent: list[str] = []
    forward = served_by(scene.served)

    async def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return await forward(request)

    answer_here(answer, monkeypatch, tmp_path, token=bot)
    calls = [
        {"op": f"{NS}/events/errors_by_service", "params": {"start": "now-23h", "end": "now"}},
        {"op": f"{NS}/incidents/incident", "params": {"id": "INC-7"}},
        {"op": f"{NS}/oncall/who_is_on_call", "params": {"id": "checkout"}},
        {"op": f"{NS}/events/recent", "params": {"since": "now-1h"}},
    ]

    async def run() -> tuple[dict[str, Any], dict[str, Any]]:
        async with Agent(
            org=org, namespace=NS, agent="alert-run", api_key=bot, base_url="http://test"
        ) as a:
            found = await a.client.search.query(
                {
                    "query": ALERT,
                    "live": True,
                    "live_deadline_ms": 4000,
                    "coverage": "full",
                    "top_k": 20,
                }
            )
            answered = await a.live.query(calls=calls, deadline_ms=10_000, reply_chars=REPLY_CHARS)
        return dict(found), answered

    # Measure both starts in the broker. ClickHouse and the upstream put their own
    # timestamps on requests after different amounts of connection and queue time.
    started: dict[str, float] = {}
    finished: dict[str, float] = {}
    search = search_ops._searched

    async def measured(runner: Any, leg: Any, ctx: Any) -> Any:
        name = leg.registration.source_name
        started[name] = time.monotonic()
        try:
            return await search(runner, leg, ctx)
        finally:
            finished[name] = time.monotonic()

    monkeypatch.setattr(search_ops, "_searched", measured)
    began = time.time()
    found_json, answered_json = await in_thread(run)

    # 2. One search: the precedent, the alert's error events and the operation cards of
    # the error series the run reads next, with each live leg named in coverage.
    found = SearchOutput.model_validate(found_json)
    memories = found.memory.get("results") or []
    assert PRECEDENT_KEY in [h.get("memory_key") for h in memories], memories
    assert found.live is not None, found_json
    rows = sorted((h.op, h.id) for h in found.live.op_results)
    assert rows == [(EVENTS_SEARCH, "9001"), (EVENTS_SEARCH, "9002")], rows
    cards = [h for h in (found.catalog or {}).get("results", []) if h.type == "operation"]
    assert all(h.next is not None and h.next.op == "live.query" for h in cards), cards
    named = [h.name for h in cards]
    assert named[:2] == [f"{NS}/events/errors_by_service", f"{NS}/events/recent"], named
    assert found.coverage is not None, found_json
    legs = {leg.leg: leg for leg in found.coverage.legs if leg.leg.startswith("live:")}
    assert set(legs) == {"live:events", "live:oncall", "live:status"}, legs
    assert legs["live:events"].state == "searched", legs["live:events"]
    oncall, status = legs["live:oncall"], legs["live:status"]
    assert (oncall.state, oncall.reason) == ("skipped", "identity"), oncall
    assert (status.state, status.retry_after_s) == ("rate_limited", 30), status

    # 3. One call of four: a preview and a handle for the long series, the rest whole.
    answered = LiveQueryOutput.model_validate(answered_json)
    series, incident, on_call, recent = answered.calls
    assert series.truncated and series.handle is not None, series
    assert series.cut is not None and series.cut.reason == "reply_budget", series.cut
    for small in (incident, on_call, recent):
        assert small.status == "ok" and not small.truncated and small.handle is None, small
    assert incident.rows == [{"id": "INC-7", "state": "open"}], incident
    assert on_call.rows == [{"service": "checkout", "person": "dana"}], on_call
    assert isinstance(recent.rows, list), recent
    assert [r["id"] for r in recent.rows] == [9002, 9001], recent

    # 4. The search named one leg skipped for want of a person and one rate limited, in
    # words, and the run went on: the four calls were sent and answered.
    every = found.coverage.legs
    assert [g.leg for g in every if (g.state, g.reason) == ("skipped", "identity")] == [
        "live:oncall"
    ]
    assert [g.leg for g in every if g.state == "rate_limited"] == ["live:status"]
    summary = found.coverage.summary
    clauses = dict(re.findall(r"(Not searched|Skipped by the request): ([^.]*)\.", summary))
    assert f"{LIVE_LEG_WORDS} status ({STATE_WORDS['rate_limited']}" in clauses.get(
        "Not searched", ""
    ), summary
    assert f"{LIVE_LEG_WORDS} oncall ({REASON_WORDS['identity']})" in clauses.get(
        "Skipped by the request", ""
    ), summary
    assert "rate_limited" not in summary and "identity" not in summary, summary

    # Outcome: two requests to the first evidence; the search's legs started together;
    # nothing sent for the connected search, and one request to the rate-limited status
    # endpoint, with no retry and no other call in its place.
    assert sent == ["/v1/search.query", "/v1/live.query"], sent
    paths = [r.url.path for r in worker.requests[seen:]]
    assert "/v1/pages" not in paths, paths
    assert paths.count("/v1/events") == 1, paths
    assert sorted(p for p in paths if p != "/v1/events") == [
        "/v1/incidents/INC-7",
        "/v1/oncall/checkout",
    ], paths
    assert worker.received_at[seen + paths.index("/v1/events")] >= began
    assert _first_statement_at(live_targets, EVENTS_SEARCH, began) >= began
    assert set(started) == set(finished) == {"events", "status"}
    assert max(started.values()) - min(started.values()) < TOGETHER_S, started
    assert max(started.values()) < min(finished.values()), (started, finished)
