"""A document whose removal entry lapsed is hidden from a reader who does not hold the
removed namespace: its list, count, search and by-id reads leave it out, and each of their
statements over a labelled table tests `reach_removed`. A reader who holds it, and an org
with no removal entry, read the plain namespace filter (docs/architecture/labels.md).

Seeds the label columns and the removal entry straight to ClickHouse: no op writes them
yet. A server process adopts the entry within one grant cache TTL. Skips without
LOOM_BASE_URL and LOOM_CH_HOST, and under the Postgres authority, whose heads the seed does
not reach.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._op_timing import statements_by_call
from tests.integration._resources import unique_org
from tests.integration.test_copy_rules_stored import ok, post

# One grant cache TTL (`grant_cache_ttl_seconds`) and a read.
_ADOPTED_S = float(os.environ.get("LOOM_GRANT_CACHE_TTL_SECONDS", "10")) + 5.0
_URI = "notes/plan.md"
_ENTRY = "{removed}#0:default_label"


def _skip_under_postgres(base: str) -> None:
    with httpx.Client(base_url=base, timeout=30.0) as c:
        health = c.get("/health").json()
    if health.get("storage_authority") == "postgres":
        pytest.skip("the seed writes the label columns to ClickHouse alone")


def _seed(ch_client: Any, org: str, target: str, removed: str) -> None:
    """A newer version of the document carrying the entry, the entry on its chunks, and
    the removal row; `target` has no default label, so the entry lapsed."""
    entry = _ENTRY.format(removed=removed)
    params = {"org": org, "ns": target, "uri": _URI, "entry": entry}
    ch_client.command(
        "INSERT INTO loom.documents SELECT * REPLACE (version + 1 AS version,"
        " [{entry:String}] AS reach_removed) FROM loom.documents FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}",
        parameters=params,
    )
    ch_client.command(
        "ALTER TABLE loom.chunks UPDATE reach_removed = [{entry:String}]"
        " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
        " SETTINGS mutations_sync = 2",
        parameters=params,
    )
    ch_client.insert(
        "loom.label_removals",
        [[org, target, removed, 0, "default_label", 1]],
        column_names=["org", "namespace", "removed_namespace", "incarnation", "rule", "est_rows"],
    )


def _calls(base: str, token: str, org: str, ns: str) -> dict[str, httpx.Response]:
    """The reads of the document: a list, a by-id get and a search."""
    at = {"org": org, "namespace": ns}
    return {
        "knowledge.list": post(base, token, "knowledge.list", at),
        "knowledge.get": post(base, token, "knowledge.get", {**at, "source_uri": _URI}),
        "knowledge.search": post(
            base, token, "knowledge.search", {**at, "query": "quarterly plan", "top_k": 5}
        ),
    }


def _listed(r: httpx.Response) -> bool:
    assert r.status_code == 200, r.text[:300]
    return any(d.get("source_uri") == _URI for d in r.json().get("rows", []))


def _carried(ch_client: Any, calls: dict[str, httpx.Response]) -> dict[str, list[bool]]:
    """Per op, whether each of its statements over a labelled table tests the removals."""
    out: dict[str, list[bool]] = {}
    for op, r in calls.items():
        rid = r.headers["X-Request-Id"]
        stmts = statements_by_call(ch_client, op, [rid])[rid]
        out[op] = [
            "hasAny(" in s.query and "reach_removed" in s.query
            for s in stmts
            if s.kind == "Select" and {"loom.documents", "loom.chunks"} & s.tables
        ]
    return out


@pytest.mark.slow
def test_a_lapsed_removal_hides_the_document_from_a_reader_who_does_not_hold_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-lapse"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer"])
    ok(
        control_plane_url,
        writer,
        "knowledge.add",
        {
            "org": org,
            "namespace": target,
            "source_uri": _URI,
            "title": "Plan",
            "content": "The quarterly plan names three goals for the team.",
        },
    )
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    assert _listed(
        post(control_plane_url, lacking, "knowledge.list", {"org": org, "namespace": target})
    )

    _seed(ch_client, org, target, removed)

    def hidden() -> bool:
        r = post(control_plane_url, lacking, "knowledge.list", {"org": org, "namespace": target})
        return not _listed(r)

    wait_until(hidden, max_wait=_ADOPTED_S, description="the lapsed row hidden")
    calls = _calls(control_plane_url, lacking, org, target)
    assert calls["knowledge.get"].json()["found"] is False
    hits = calls["knowledge.search"].json().get("results", [])
    assert all(h.get("source_uri") != _URI for h in hits)
    # The scans test the removals; the keyed get reads the head writes share and applies
    # the same condition to the row it returns.
    carried = _carried(ch_client, calls)
    assert any(carried["knowledge.list"]) and any(carried["knowledge.search"]), carried

    # A reader who holds the removed namespace reads the row, under the plain filter.
    calls = _calls(control_plane_url, holding, org, target)
    assert _listed(calls["knowledge.list"])
    assert calls["knowledge.get"].json()["found"] is True
    for op, carried in _carried(ch_client, calls).items():
        assert not any(carried), op

    # Another org, with the same names and no removal entry, reads the plain filter.
    other = unique_org("label-plain")
    other_writer = mint_test_token(org=other, namespaces=[target], roles=["writer"])
    ok(
        control_plane_url,
        other_writer,
        "knowledge.add",
        {"org": other, "namespace": target, "source_uri": _URI, "title": "P", "content": "x"},
    )
    calls = _calls(control_plane_url, other_writer, other, target)
    for op, carried in _carried(ch_client, calls).items():
        assert not any(carried), op
