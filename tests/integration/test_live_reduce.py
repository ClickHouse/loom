# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""Reductions against a registered ClickHouse on the test's own server, through the real
routers in this process: a call that sends `reduce` reads its source once, stores every
row and answers the groups; its handle reduces again and pages its raw rows with no other
statement upstream; a plan naming no column of the result sends nothing; a group table
past the reply pages its own handle; another caller's or another namespace's handle
answers as an unknown one; a result Loom cannot store is dropped; and a reduced value
reaches no Loom table but the handles, no log line and no span."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.fixtures.live.canary import assert_canary_absent, tables_holding
from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    host,
    live_targets,
    post,
    served,
    store,
    token,
)
from tests.integration.test_live_handles import _follow, _query, _reader, _statements
from tests.integration.test_live_registration_ready import _approved, _registered, _spec

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

_OPS = [
    {
        "id": "bulk",
        "title": "Numbered rows with a status",
        "description": "Numbers, each with its remainder by three as its status.",
        "sql": "SELECT number AS n, toString(number % 3) AS status FROM numbers({n:UInt64})",
        "params": [{"name": "n", "type": "int", "required": True, "min": 1, "max": 100000}],
        "columns": [{"name": "n", "type": "UInt64"}, {"name": "status", "type": "String"}],
        "golden_params": {"n": 1},
    },
    {
        "id": "messages",
        "title": "Every error message",
        "description": "The message of every error event, by id.",
        "sql": "SELECT id, message FROM errors ORDER BY id",
        "columns": [{"name": "id", "type": "UInt64"}, {"name": "message", "type": "String"}],
    },
]
_N = 100_000
_BY_STATUS = {
    "group_by": ["status"],
    "aggregates": [{"fn": "count"}, {"fn": "sum", "column": "n"}],
    "order": [{"column": "status"}],
}


async def _source(served: Any, mint: Any, targets: LiveTargets) -> tuple[str, str]:
    """An approved source with the operations above: (org, its user's login)."""
    org, admin, user = await _registered(served, mint, targets, "readonly_one")
    raw = _spec(targets)
    raw["operations"] += _OPS
    _, approved = await _approved(served, admin, org, raw)
    assert approved.status_code == 200, approved.text[:800]
    assert approved.json()["check_state"] == "ready"
    return org, user["login"]


async def test_a_reduction_reads_its_source_once_and_its_handle_reduces_again(
    served: Any, store: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, login = await _source(served, mint_test_token, live_targets)
    alice = _reader(mint_test_token, org, "alice@example.com")
    call = {"op": "analytics/events/bulk", "params": {"n": _N}}
    sent = _statements(live_targets, login)

    # A plan naming no column of the result sends nothing upstream.
    typo = await _query(
        served, alice, {"org": org, "calls": [{**call, "reduce": {"group_by": ["stauts"]}}]}
    )
    [t] = typo["calls"]
    assert (t["status"], t["reason"]) == ("refused", "param_invalid")
    assert t["rewrite"]["param"] == "reduce.group_by"
    assert t["rewrite"]["schema"] == {"columns": ["n", "status"]}
    assert _statements(live_targets, login) == sent

    # The call reads once, stores every row and answers the groups under the input's total.
    out = await _query(served, alice, {"org": org, "calls": [{**call, "reduce": _BY_STATUS}]})
    [c] = out["calls"]
    assert c["status"] == "ok" and not c["truncated"] and c["cut"] is None
    assert c["rows"] == [
        {"status": s, "count": len(range(r, _N, 3)), "sum_n": sum(range(r, _N, 3))}
        for r, s in enumerate("012")
    ]
    assert c["rows_total"] == _N and c["row_count"] == 3
    handle = c["handle"]["id"]
    assert c["handle"]["rows_total"] == _N
    assert c["receipt"]["op"] == f"handle:{handle}" and c["receipt"]["rows"] == 3
    assert _statements(live_targets, login) == sent + 1

    # The handle reduces again and pages its raw rows, with no statement upstream.
    again = await _query(
        served,
        alice,
        {
            "org": org,
            "handle": handle,
            "reduce": {
                "aggregates": [{"fn": "max", "column": "n"}, {"fn": "uniq", "column": "status"}]
            },
        },
    )
    [a] = again["calls"]
    assert (a["id"], a["op"], a["status"]) == ("reduce", "analytics/events/bulk", "ok")
    assert a["rows"] == [{"max_n": _N - 1, "uniq_status": 3}] and a["rows_total"] == _N
    raw = await _query(served, alice, {"org": org, "handle": handle, "limit": 3})
    assert raw["calls"][0]["rows"] == [{"n": i, "status": str(i % 3)} for i in range(3)]

    # Groups past the limit are cut with a next that asks for more.
    many = {"group_by": ["n"], "aggregates": [{"fn": "count"}], "limit": 10}
    cut = await _query(served, alice, {"org": org, "handle": handle, "reduce": many})
    [m] = cut["calls"]
    assert m["truncated"] and m["row_count"] == 10 and m["cut"]["reason"] == "limit"
    assert [r["n"] for r in m["rows"]] == list(range(10))
    assert m["cut"]["next"]["arguments"]["reduce"]["limit"] == 10_000
    assert _statements(live_targets, login) == sent + 1

    # Another caller with the same role, and a token for another namespace, read it as an
    # unknown handle.
    bob = _reader(mint_test_token, org, "bob@example.com")
    elsewhere = mint_test_token(
        org=org, namespaces=["other"], roles=["viewer"], subject="alice@example.com"
    )
    unknown = await _query(
        served, bob, {"org": org, "handle": handle[:-4] + "0000", "reduce": _BY_STATUS}
    )
    for bearer in (bob, elsewhere):
        theirs = await _query(served, bearer, {"org": org, "handle": handle, "reduce": _BY_STATUS})
        [o] = theirs["calls"]
        assert (o["status"], o["reason"]) == ("not_found", "handle_not_found")
        assert theirs["calls"] == unknown["calls"]

    # An expired handle names the call that makes it again.
    from server.core.ch import own_write_reads
    from server.live.app.handles import _b36

    past = int((datetime.now(UTC) - timedelta(seconds=30)).timestamp())
    expired_id = f"lh_{_b36(past)}_{uuid.uuid4().hex}"
    with own_write_reads():
        [page0] = await store.query_all(
            "SELECT * FROM loom.live_handles WHERE org = {org:String} AND handle_id = {id:String} "
            "AND page = 0",
            params={"org": org, "id": handle},
        )
    page0 = dict(page0)
    page0.update(handle_id=expired_id, expires_at=page0["created_at"] - timedelta(seconds=1))
    await store.insert("loom.live_handles", [page0], settings={"async_insert": 0})
    refused = await post(
        served, alice, "live.query", {"org": org, "handle": expired_id, "reduce": _BY_STATUS}
    )
    assert refused.status_code == 422, refused.text[:400]
    detail = refused.json()["detail"]
    assert detail["reason"] == "handle_expired"
    assert detail["next"]["arguments"]["calls"][0]["op"] == "analytics/events/bulk"


async def test_a_group_table_past_the_reply_pages_its_own_handle(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, _ = await _source(served, mint_test_token, live_targets)
    alice = _reader(mint_test_token, org, "alice@example.com")
    call = {
        "op": "analytics/events/bulk",
        "params": {"n": 5000},
        "reduce": {"group_by": ["n"], "aggregates": [{"fn": "count"}], "limit": 10_000},
    }
    out = await _query(served, alice, {"org": org, "reply_chars": 20_000, "calls": [call]})
    [c] = out["calls"]
    assert c["truncated"] and c["cut"]["reason"] == "reply_budget"
    assert c["rows_total"] == 5000 and 0 < c["row_count"] < 5000
    nxt = c["cut"]["next"]
    assert nxt["arguments"]["handle"] != c["handle"]["id"]
    paged, last = await _follow(served, alice, org, nxt)
    assert [*c["rows"], *paged] == [{"n": i, "count": 1} for i in range(5000)]
    assert last["cut"] is None


async def test_a_result_loom_cannot_store_is_not_reduced(
    served: Any,
    live_targets: LiveTargets,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import machines

    org, _ = await _source(served, mint_test_token, live_targets)
    alice = _reader(mint_test_token, org, "alice@example.com")

    async def behind(migration: int) -> bool:
        return False

    monkeypatch.setattr(machines, "fleet_at_cached", behind)
    call = {"op": "analytics/events/bulk", "params": {"n": 100}, "reduce": _BY_STATUS}
    out = await _query(served, alice, {"org": org, "calls": [call]})
    [c] = out["calls"]
    assert (c["status"], c["reason"]) == ("unavailable", "budget")
    assert c["retry_after_s"] and c["rows"] is None and c["handle"] is None


async def test_a_reduced_value_reaches_only_the_handles(
    served: Any,
    live_targets: LiveTargets,
    mint_test_token: Any,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    org, _ = await _source(served, mint_test_token, live_targets)
    canary = f"cnry-{uuid.uuid4().hex}"
    db = live_targets.database
    live_targets.ch.command(
        f"INSERT INTO {db}.errors (id, ts, service, level, message) "
        f"SELECT 2000 + number, now(), 'api', 'error', concat('{canary} ', toString(number)) "
        "FROM numbers(2000)"
    )
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("loom.handlers")
    monkeypatch.setattr(trace, "get_tracer", lambda *_a, **_kw: tracer)
    caplog.set_level(logging.DEBUG)
    alice = _reader(mint_test_token, org, "alice@example.com")
    call = {
        "op": "analytics/events/messages",
        "params": {},
        "reduce": {"group_by": ["message"], "aggregates": [{"fn": "count"}], "limit": 10_000},
    }
    out = await _query(served, alice, {"org": org, "reply_chars": 20_000, "calls": [call]})
    [c] = out["calls"]
    assert c["truncated"] and c["cut"]["reason"] == "reply_budget"
    assert canary in json.dumps(c["rows"])
    from server.core.ch import own_write_reads

    with own_write_reads():
        assert_canary_absent(
            live_targets.ch,
            canary,
            logs=caplog.records,
            spans=exporter.get_finished_spans(),
            allow=("loom.live_handles",),
        )
        assert tables_holding(live_targets.ch, canary) == ["loom.live_handles"]
