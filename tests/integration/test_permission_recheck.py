"""`recheck_permissions` against the stores: mirrored copies admitted by their stored
access lists are searched by the person those lists admit, and the copies' upstream,
stood in by `_recheck_upstream.Upstream`, answers each live recheck. A hit the person was
taken off upstream leaves the answer of both search ops and of MCP's `loom_op` without a
trace; one whose upstream rate limits or hangs is served and named in
`coverage.recheck_unavailable`; a larger request rechecks the setting's bound; each
recheck's `live.leg` audit row is filed under the copies' mirror, which no token lists,
and feeds the alert's gauge; `uri_prefix` keeps one part of a central source on both ops,
for its mirrored copies as for its namespace-wide ones."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from server.core.ch import set_query_tag
from tests.integration._mirrored_copy import MirroredCopy
from tests.integration._recheck_upstream import (
    QUERY,
    Caller,
    Upstream,
    application,
    install,
    leg_rows,
    serve,
    token,
)
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "team"


def _uris(n: int) -> list[str]:
    return [f"https://drive.example.com/file/{i}" for i in range(n)]


def _nonce(copy: MirroredCopy) -> str:
    """The part of the copy's text no other copy holds."""
    return copy.content.rsplit(" ", 1)[1]


def _ref(hits: list[dict[str, Any]], copy: MirroredCopy) -> str:
    (hit,) = [h for h in hits if h["source_uri"] == copy.public_uri]
    return str(hit["ref"])


def _search(**fields: Any) -> dict[str, Any]:
    return {"query": QUERY, "top_k": 20, **fields}


async def test_a_hit_revoked_upstream_leaves_both_ops_and_mcp_without_a_trace(
    ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a hit the person was taken off upstream is served by `knowledge.search`,
    `search.query` or MCP's `loom_op`, or any field of an answer names it (address, text
    or a count), when `rechecked` is not the served 3, when the field is named in
    `ignored_args`, or when a request asks an item's upstream more than once."""
    set_query_tag("test.permission_recheck")
    org, upstream = unique_org("recheck-revoked"), Upstream()
    serve(monkeypatch, upstream)
    async with application(monkeypatch) as http:
        copies = await install(org, NS, _uris(3), upstream)
        revoked = copies[1]
        upstream.revoke(revoked)
        caller = Caller(http, org, NS, token(mint_test_token, org, NS))
        searched = await caller.op("knowledge.search", **_search(recheck_permissions=3))
        unified = await caller.op(
            "search.query", **_search(recheck_permissions=3, namespace_scope="this")
        )
        tool = await caller.loom_op("knowledge.search", **_search(recheck_permissions=3))
    kept = {copies[0].public_uri, copies[2].public_uri}
    for answer, hits in (
        (searched, searched["results"]),
        (unified, unified["knowledge"]["results"]),
    ):
        assert "ignored_args" not in answer, answer["ignored_args"]
        assert {h["source_uri"] for h in hits} == kept, hits
        assert answer["coverage"]["rechecked"] == 3, answer["coverage"]
        assert not answer["coverage"].get("recheck_unavailable"), answer["coverage"]
        assert not [a for a in answer.get("applied", []) if a["field"] == "recheck_permissions"]
        text = json.dumps(answer)
        assert revoked.public_uri not in text and _nonce(revoked) not in text
    text = json.dumps(tool)
    assert all(_nonce(copy) in text for copy in copies if copy is not revoked), tool
    assert revoked.public_uri not in text and _nonce(revoked) not in text
    assert dict(upstream.calls) == {copy.uri: 3 for copy in copies}


async def test_a_rate_limited_recheck_serves_the_hit_named_and_files_under_the_mirror(
    ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a hit whose upstream answers 429 is dropped or served unnamed, when a
    recheck's `live.leg` row is filed under the collection, which its readers list, or
    holds no outcome to set the alert's share from, or when the gauge's statement reads
    no failed share from those rows."""
    from server.observability.otel_probes import _PERMISSION_RECHECK_SQL

    set_query_tag("test.permission_recheck")
    org, upstream = unique_org("recheck-limited"), Upstream()
    serve(monkeypatch, upstream)
    async with application(monkeypatch) as http:
        copies = await install(org, NS, _uris(3), upstream)
        upstream.rate_limited.add(copies[0].uri)
        caller = Caller(http, org, NS, token(mint_test_token, org, NS))
        answer = await caller.op("knowledge.search", **_search(recheck_permissions=3))
    hits = answer["results"]
    assert {h["source_uri"] for h in hits} == {copy.public_uri for copy in copies}
    assert answer["coverage"]["recheck_unavailable"] == [_ref(hits, copies[0])]
    rows = await leg_rows(ch_client, org, expect=3)
    assert len(rows) == 3, rows
    assert {(ns, rid) for ns, rid, _ in rows} == {(copies[0].mirror, caller.last_request)}
    states = sorted(subject["state"] for _, _, subject in rows)
    assert states == ["rate_limited", "searched", "searched"], rows
    assert all("locators" not in subject for _, _, subject in rows), rows
    shares = dict(ch_client.query(_PERMISSION_RECHECK_SQL, parameters={"min_legs": 1}).result_rows)
    assert shares.get("gdrive", 0) > 0, shares


async def test_a_request_past_the_setting_rechecks_the_setting_s_bound(
    ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `recheck_permissions: 40` with the setting at 10 asks more or fewer than
    ten items upstream, or an answer over HTTP or MCP's `loom_op` does not name the clamp
    in `applied` and `rechecked: 10` in coverage, or names the clamp in coverage."""
    from server.settings import settings

    set_query_tag("test.permission_recheck")
    monkeypatch.setattr(settings, "knowledge_search_recheck_max_items", 10)
    org, upstream = unique_org("recheck-bound"), Upstream()
    serve(monkeypatch, upstream)
    async with application(monkeypatch) as http:
        await install(org, NS, _uris(12), upstream)
        caller = Caller(http, org, NS, token(mint_test_token, org, NS))
        answer = await caller.op("knowledge.search", **_search(recheck_permissions=40))
        asked = dict(upstream.calls)
        tool = await caller.loom_op("knowledge.search", **_search(recheck_permissions=40))
    assert len(answer["results"]) == 12
    assert len(asked) == 10 and set(asked.values()) == {1}, asked
    clamp = {
        "field": "recheck_permissions",
        "requested": 40,
        "served": 10,
        "setting": "knowledge_search_recheck_max_items",
    }
    for served in (answer, tool["structuredContent"]):
        applied = [
            {key: value for key, value in a.items() if value is not None}
            for a in served["applied"]
            if a["field"] == "recheck_permissions"
        ]
        assert applied == [clamp], applied
        assert served["coverage"]["rechecked"] == 10, served["coverage"]
        assert "knowledge_search_recheck_max_items" not in json.dumps(served["coverage"])


async def test_a_hanging_upstream_costs_the_hit_its_recheck_never_the_section(
    ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an upstream that never answers holds `search.query` past the live
    timeout, cuts its knowledge section, or drops the hit; or when a request asks an
    item's upstream twice or files more than one `live.leg` row per rechecked item."""
    from server.settings import settings

    set_query_tag("test.permission_recheck")
    monkeypatch.setattr(settings, "knowledge_live_search_timeout_s", 1.0)
    org, upstream = unique_org("recheck-hanging"), Upstream()
    serve(monkeypatch, upstream)
    async with application(monkeypatch) as http:
        copies = await install(org, NS, _uris(3), upstream)
        upstream.hanging.add(copies[2].uri)
        caller = Caller(http, org, NS, token(mint_test_token, org, NS))
        began = time.monotonic()
        answer = await caller.op(
            "search.query",
            **_search(recheck_permissions=3, namespace_scope="this", coverage="full"),
        )
        took = time.monotonic() - began
    assert took < 1.0 + 4.0, took
    hits = answer["knowledge"]["results"]
    assert {h["source_uri"] for h in hits} == {copy.public_uri for copy in copies}
    legs = {leg["leg"]: leg["state"] for leg in answer["coverage"]["legs"]}
    assert legs["knowledge"] == "searched", answer["coverage"]["legs"]
    assert answer["coverage"]["recheck_unavailable"] == [_ref(hits, copies[2])]
    assert dict(upstream.calls) == {copy.uri: 1 for copy in copies}
    rows = await leg_rows(ch_client, org, expect=3)
    assert sorted(rid for _, rid, _ in rows) == [caller.last_request] * 3, rows
    assert {ns for ns, _, _ in rows} == {copies[0].mirror}, rows


async def test_a_revoked_hit_leaks_to_no_answer_ledger_receipt_or_listed_audit_row(
    ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when anything the person can read names the item it was taken off
    upstream: the answer's hits, coverage or `applied`, the request's ledger rows, the
    org's read receipts, or a `live.leg` row `audit.list` shows the person for the
    collection or for the whole org. The control: the request's rechecks filed one row
    per item under the mirror."""
    set_query_tag("test.permission_recheck")
    org, upstream = unique_org("recheck-leak"), Upstream()
    serve(monkeypatch, upstream)
    async with application(monkeypatch) as http:
        copies = await install(org, NS, _uris(3), upstream)
        revoked = copies[0]
        upstream.revoke(revoked)
        caller = Caller(http, org, NS, token(mint_test_token, org, NS))
        answer = await caller.op(
            "knowledge.search", **_search(recheck_permissions=5, coverage="full")
        )
        request = caller.last_request
        listed = [
            await caller.op("audit.list", event_type="live.leg"),
            await caller.op("audit.list", namespace=None, event_type="live.leg"),
        ]
    traces = (revoked.public_uri, revoked.uri, _nonce(revoked), "file-0")
    assert {h["source_uri"] for h in answer["results"]} == {c.public_uri for c in copies[1:]}
    assert not any(trace in json.dumps(answer) for trace in traces), answer
    rows = await leg_rows(ch_client, org, expect=3)
    assert {(ns, rid) for ns, rid, _ in rows} == {(revoked.mirror, request)}, rows
    for page in listed:
        assert not [row for row in page["rows"] if row.get("request_id") == request], page
    ledger = 0
    for table, where in (
        ("loom.agent_events", "request_id = {rid:String}"),
        ("loom.agent_events_private", "request_id = {rid:String}"),
        ("loom.read_receipts", "org = {org:String}"),
        ("loom.read_receipts_private", "org = {org:String}"),
    ):
        stored = ch_client.query(
            f"SELECT * FROM {table} WHERE {where}", parameters={"rid": request, "org": org}
        ).result_rows
        text = json.dumps(stored, default=str)
        assert not any(trace in text for trace in traces), (table, text[:400])
        ledger += len(stored) if table.startswith("loom.agent_events") else 0
    # The search's own row, marked private: the check above read it.
    assert ledger == 1


async def test_a_uri_prefix_keeps_one_part_of_a_central_source_on_both_ops(
    ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `uri_prefix` naming one team's space serves a page of another space on
    `knowledge.search` or `search.query`, or leaves out the space's mirrored copy, whose
    stored address is the page's address plus `#<source id>`, or its namespace-wide
    page."""
    from tests.integration._mirrored_copy import document

    set_query_tag("test.permission_recheck")
    org, upstream = unique_org("recheck-prefix"), Upstream()
    space = "https://wiki.example.com/spaces/"
    async with application(monkeypatch) as http:
        for team in ("team-a", "team-b"):
            await document(
                org, NS, f"{space}{team}/handbook", f"{QUERY} {team}", title=team, embed=QUERY
            )
        copies = await install(org, NS, [f"{space}team-a/plan", f"{space}team-b/plan"], upstream)
        caller = Caller(http, org, NS, token(mint_test_token, org, NS))
        prefix = {"uri_prefix": [f"{space}team-a/"]}
        searched = await caller.op("knowledge.search", **_search(**prefix))
        unified = await caller.op("search.query", **_search(namespace_scope="this", **prefix))
    wanted = {f"{space}team-a/handbook", copies[0].public_uri}
    assert {h["source_uri"] for h in searched["results"]} == wanted, searched["results"]
    assert {h["source_uri"] for h in unified["knowledge"]["results"]} == wanted, unified
