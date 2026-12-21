# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""`live.query` runs approved operations on a registered ClickHouse, against real users on
the test's own server, through the real HTTP router in this process: calls answer in
request order with their rows; a value is a bound parameter that matches only itself and
runs the same statement shape; every statement is tagged in the target's query log with
the request; a refused parameter sends nothing; and a source error answers fixed words."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    live_targets,
    post,
    served,
    store,
    token,
)
from tests.integration.test_live_registration_ready import _approved, _registered, _spec

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

# Operations beside the fixture spec's: one that fails once its rows pass a bound the
# golden check never reaches, and one that reads exact decimals and times.
_EXTRA_OPS = [
    {
        "id": "fails_late",
        "title": "Rows up to a bound",
        "description": "Every error id, failing past a bound.",
        "sql": "SELECT id, throwIf(id >= {fail_at:UInt64}, 'zq-boundary-hit') AS stopped FROM errors ORDER BY id",
        "params": [{"name": "fail_at", "type": "int", "required": True, "min": 0}],
        "columns": [{"name": "id", "type": "UInt64"}, {"name": "stopped", "type": "UInt8"}],
        "golden_params": {"fail_at": 1_000_000_000},
    },
    {
        "id": "amount",
        "kind": "get",
        "title": "One error's amount",
        "description": "The amount and time of the error event with an id.",
        "sql": "SELECT id, amount, ts FROM errors WHERE id = {id:UInt64}",
        "params": [{"name": "id", "type": "int", "required": True, "min": 0}],
        "columns": [
            {"name": "id", "type": "UInt64"},
            {"name": "amount", "type": "Decimal(18, 4)"},
            {"name": "ts", "type": "DateTime64(3, 'UTC')"},
        ],
        "golden_params": {"id": 1},
    },
]


async def _source(served: Any, mint: Any, targets: LiveTargets) -> tuple[str, str, dict[str, Any]]:
    """An approved source over the run's error events: (org, viewer token, user)."""
    org, admin, user = await _registered(served, mint, targets, "readonly_one")
    db = targets.database
    targets.ch.command(f"ALTER TABLE {db}.errors ADD COLUMN amount Decimal(18, 4) DEFAULT 0")
    targets.ch.command(
        f"INSERT INTO {db}.errors (id, ts, service, level, message, amount) VALUES "
        "(1, '2026-01-01 00:00:00.250', 'api', 'error', 'timeout talking to db', 12.5), "
        "(2, '2026-01-01 00:00:01', 'web', 'error', 'bad gateway', 0.0001), "
        "(3, '2026-01-01 00:00:02', 'x'' OR 1=1 --', 'warn', 'odd service name', 3)"
    )
    raw = _spec(targets)
    raw["operations"] += _EXTRA_OPS
    _, approved = await _approved(served, admin, org, raw)
    assert approved.status_code == 200, approved.text[:800]
    assert approved.json()["check_state"] == "ready"
    return org, token(mint, org, "analytics", "viewer"), user


async def _query(served: Any, bearer: str, org: str, *calls: dict[str, Any]) -> Any:
    answered = await post(served, bearer, "live.query", {"org": org, "calls": list(calls)})
    assert answered.status_code == 200, answered.text[:800]
    return answered.json()


def _logged(targets: LiveTargets, login: str) -> list[dict[str, Any]]:
    targets.ch.command("SYSTEM FLUSH LOGS query_log")
    rows = targets.ch.query(
        "SELECT query_id, log_comment, quota_key, normalized_query_hash, "
        "Settings['max_execution_time'] AS max_execution_time "
        "FROM system.query_log WHERE user = {login:String} AND type = 'QueryFinish' "
        "AND query_id LIKE 'loom\\_%\\_run' AND query_id NOT LIKE 'loom\\_check\\_%' "
        "ORDER BY event_time_microseconds",
        parameters={"login": login},
    )
    return [dict(zip(rows.column_names, r, strict=True)) for r in rows.result_rows]


_WINDOW = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T12:00:00Z"}


async def test_calls_answer_in_request_order_with_typed_rows(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, viewer, _ = await _source(served, mint_test_token, live_targets)
    out = await _query(
        served,
        viewer,
        org,
        {"op": "analytics/events/errors_by_service", "params": _WINDOW, "id": "by-service"},
        {"op": "analytics/events/amount", "params": {"id": 1}},
        {"op": "analytics/events/event", "params": {"id": 2}, "fields": ["message", "id"]},
        {"op": "analytics/events/recent", "params": {"since": "2025-12-31T00:00:00Z"}},
        {"op": "analytics/events/amount", "params": {"id": 2}},
    )
    calls = out["calls"]
    assert [(c["id"], c["status"]) for c in calls] == [
        ("by-service", "ok"),
        ("c1", "ok"),
        ("c2", "ok"),
        ("c3", "ok"),
        ("c4", "ok"),
    ]
    by_service = calls[0]
    assert by_service["columns"] == [["service", "String"], ["n", "UInt64"]]
    assert sorted((r["service"], r["n"]) for r in by_service["rows"]) == [
        ("api", 1),
        ("web", 1),
        ("x' OR 1=1 --", 1),
    ]
    assert by_service["rows_total"] == 3 and by_service["as_of"]
    assert by_service["source"]["name"] == "events" and by_service["operation_digest"]
    assert calls[1]["rows"] == [{"id": 1, "amount": "12.5", "ts": "2026-01-01T00:00:00.250Z"}]
    assert calls[2]["rows"] == [{"message": "bad gateway", "id": 2}]
    assert [r["id"] for r in calls[3]["rows"]] == [3, 2, 1]
    assert calls[4]["rows"][0]["amount"] == "0.0001"


async def test_a_value_is_a_parameter_that_matches_only_itself(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, viewer, user = await _source(served, mint_test_token, live_targets)
    out = await _query(
        served,
        viewer,
        org,
        {"op": "analytics/events/errors_by_service", "params": {**_WINDOW, "service": "api"}},
        {
            "op": "analytics/events/errors_by_service",
            "params": {**_WINDOW, "service": "x' OR 1=1 --"},
        },
    )
    plain, injected = out["calls"]
    assert plain["rows"] == [{"service": "api", "n": 1}]
    assert injected["rows"] == [{"service": "x' OR 1=1 --", "n": 1}]
    # Both ran as one statement shape: the value never entered the text.
    hashes = {r["normalized_query_hash"] for r in _logged(live_targets, user["login"])}
    assert len(hashes) == 1


async def test_every_statement_is_tagged_with_the_request_on_the_target(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, viewer, user = await _source(served, mint_test_token, live_targets)
    out = await _query(
        served,
        viewer,
        org,
        {"op": "analytics/events/event", "params": {"id": 1}},
        {"op": "analytics/events/search_events", "params": {"query": "gateway"}},
    )
    assert [c["status"] for c in out["calls"]] == ["ok", "ok"]
    request_id = out["request_id"]
    logged = _logged(live_targets, user["login"])
    assert len(logged) == 2
    comments = [json.loads(r["log_comment"]) for r in logged]
    assert {c["op"] for c in comments} == {
        "analytics/events/event",
        "analytics/events/search_events",
    }
    assert {c["loom_request"] for c in comments} == {request_id}
    for row, comment in zip(logged, comments, strict=True):
        assert row["query_id"].startswith(f"loom_{request_id}_")
        assert row["quota_key"] == comment["principal"] != ""
        assert 1 <= int(row["max_execution_time"]) <= 60
    # The tag is a keyed hash of the principal set: the same for both calls.
    assert len({r["quota_key"] for r in logged}) == 1


async def test_a_refused_parameter_sends_nothing(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, viewer, user = await _source(served, mint_test_token, live_targets)
    out = await _query(served, viewer, org, {"op": "analytics/events/event", "params": {"id": "1"}})
    [call] = out["calls"]
    assert (call["status"], call["reason"]) == ("refused", "param_invalid")
    assert (call["rewrite"]["param"], call["rewrite"]["value"]) == ("id", "1")
    assert _logged(live_targets, user["login"]) == []


async def test_a_source_error_answers_fixed_words(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, viewer, user = await _source(served, mint_test_token, live_targets)
    live_targets.ch.command(f"ALTER TABLE {live_targets.database}.errors DROP COLUMN level")
    out = await _query(
        served,
        viewer,
        org,
        {"op": "analytics/events/fails_late", "params": {"fail_at": 2}},
        {"op": "analytics/events/event", "params": {"id": 1}},
    )
    late, dropped = out["calls"]
    assert (late["status"], late["reason"], late.get("rows")) == (
        "unavailable",
        "upstream_error",
        None,
    )
    assert late["rewrite"]["class"] == "other"
    assert (dropped["status"], dropped["rewrite"]["class"]) == ("unavailable", "unknown_identifier")
    assert dropped["rewrite"]["identifier"] == "level"
    assert dropped["rewrite"]["text"] == (
        "Live source events answered an error: unknown_identifier on level."
    )
    text = json.dumps(out)
    for secret in (user["login"], "DB::Exception", "zq-boundary-hit", live_targets.database):
        assert secret not in text


async def test_live_query_out_of_reach_answers_as_missing(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, _, _ = await _source(served, mint_test_token, live_targets)
    outsider = token(mint_test_token, org, "elsewhere", "viewer")
    out = await _query(
        served,
        outsider,
        org,
        {"op": "analytics/events/event", "params": {"id": 1}, "id": "a"},
        {"op": "analytics/nothing/event", "params": {"id": 1}, "id": "a"},
    )
    hidden, missing = out["calls"]
    assert hidden["status"] == missing["status"] == "not_found"
    assert hidden.get("source") is None and missing.get("source") is None
    assert hidden["rewrite"]["operations"] == missing["rewrite"]["operations"] == []
    assert hidden["rewrite"]["text"] == "No operation analytics/events/event that you can read."
    assert "events answered" not in json.dumps(out)
