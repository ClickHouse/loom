"""A document whose removal entry lapsed is hidden from a reader who does not hold the
removed namespace: its list, folder listing, deleted listing, by-id reads, outline, grep
and search leave it out, and every statement of theirs over documents or chunks that is
not a keyed head read or a corpus statistic tests `reach_removed`. A deleted document whose
tombstone carries the entry is hidden too, never served from the version before it. A
reader who holds the removed namespace, and an org with no removal entry, read the plain
namespace filter; an org whose removal entries cannot all be read hides every row that
carries one, from every reader (docs/architecture/labels.md). A document set of
`insights.query` holds the document for the reader who holds the removed namespace alone.

Seeds the label columns and the removal entries straight to ClickHouse: no op writes them
yet. A server process adopts the entries within one grant cache TTL. Skips without
LOOM_BASE_URL and LOOM_CH_HOST, and under the Postgres authority, whose heads the seed does
not reach.
"""

from __future__ import annotations

import os
import re
import time
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._op_timing import Statement, statements_by_call
from tests.integration._resources import past_rate_limit_sync, unique_org
from tests.integration.test_copy_rules_stored import ok, post

# One grant cache TTL (`grant_cache_ttl_seconds`) and a read.
_ADOPTED_S = float(os.environ.get("LOOM_GRANT_CACHE_TTL_SECONDS", "10")) + 5.0
# The removal entries one org's reads load (`label_removals_max`).
_REMOVALS_MAX = int(os.environ.get("LOOM_LABEL_REMOVALS_MAX", "10000"))
_URI, _GONE = "notes/plan.md", "notes/gone.md"
_TEXT = "The quarterly plan names three goals for the team."
_ENTRY = "{removed}#0:default_label"
_LABELLED = frozenset({"loom.documents", "loom.chunks"})


def _skip_under_postgres(base: str) -> None:
    with httpx.Client(base_url=base, timeout=30.0) as c:
        health = c.get("/v1/health")
    assert health.status_code == 200, health.text
    if health.json()["storage_authority"] == "postgres":
        pytest.skip("the seed writes the label columns to ClickHouse alone")


def _add(base: str, token: str, org: str, ns: str, uri: str) -> None:
    body = {"org": org, "namespace": ns, "source_uri": uri, "title": "Plan", "content": _TEXT}
    ok(base, token, "knowledge.add", body)


def _carry(ch_client: Any, org: str, ns: str, uri: str, entry: str) -> None:
    """A newer version of the document's newest row, live or a tombstone, carrying `entry`,
    and the entry on every chunk of it."""
    params = {"org": org, "ns": ns, "uri": uri, "entry": entry}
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


def _removals(ch_client: Any, org: str, target: str, removed: str, *, beside: int = 0) -> None:
    """The removal row of `removed` from `target`, which has no default label, so the entry
    lapsed; and `beside` more rows of other namespaces."""
    ch_client.insert(
        "loom.label_removals",
        [[org, target, removed, 0, "default_label", 1]],
        column_names=["org", "namespace", "removed_namespace", "incarnation", "rule", "est_rows"],
    )
    if beside:
        ch_client.command(
            "INSERT INTO loom.label_removals"
            " (org, namespace, removed_namespace, incarnation, rule, est_rows)"
            " SELECT {org:String}, {ns:String}, concat({prefix:String}, toString(number)), 0,"
            " 'default_label', 1 FROM numbers({n:UInt64})",
            parameters={"org": org, "ns": target, "prefix": f"{removed}-", "n": beside},
        )


def _calls(base: str, token: str, org: str, ns: str) -> dict[str, httpx.Response]:
    """The reads of the two documents: each list form, the by-id reads, the outline, grep
    and search."""
    at = {"org": org, "namespace": ns}
    return {
        "knowledge.list": post(base, token, "knowledge.list", at),
        "knowledge.list folder": post(base, token, "knowledge.list", {**at, "delimiter": "/"}),
        "knowledge.list deleted": post(base, token, "knowledge.list", {**at, "deleted_only": True}),
        "knowledge.get": post(base, token, "knowledge.get", {**at, "source_uri": _URI}),
        "knowledge.get deleted": post(
            base,
            token,
            "knowledge.get",
            {**at, "source_uri": _GONE, "include_superseded": True},
        ),
        "knowledge.outline": post(base, token, "knowledge.outline", {**at, "source_uri": _URI}),
        "knowledge.grep": post(base, token, "knowledge.grep", {**at, "pattern": "quarterly"}),
        "knowledge.search": post(
            base, token, "knowledge.search", {**at, "query": "quarterly plan", "top_k": 5}
        ),
    }


def _doc_set(base: str, token: str, org: str, ns: str) -> httpx.Response:
    """`insights.query` over one document set of the namespace's documents, sent again past
    a rate limit and past the replica's first probe of the form a set takes (OVERLOADED
    with a retry)."""
    body: dict[str, Any] = {
        "org": org,
        "namespace": ns,
        "sql": "SELECT count() FROM docs_all",
        "doc_sets": {"all": {}},
    }
    for _ in range(30):
        r = past_rate_limit_sync(lambda: post(base, token, "insights.query", body))
        if r.status_code != 503 or r.json()["detail"]["code"] != "OVERLOADED":
            return r
        time.sleep(float(r.json()["detail"].get("retry_after_s") or 1))
    return r


def _listed(base: str, token: str, org: str, ns: str) -> bool:
    r = post(base, token, "knowledge.list", {"org": org, "namespace": ns})
    assert r.status_code == 200, r.text[:300]
    return any(d.get("source_uri") == _URI for d in r.json()["rows"])


def _served(calls: dict[str, httpx.Response]) -> dict[str, bool]:
    """Per read, whether it served the document it reads."""
    for name, r in calls.items():
        assert r.status_code == 200, f"{name}: {r.status_code} {r.text[:300]}"
    body = {name: r.json() for name, r in calls.items()}
    return {
        "knowledge.list": any(d.get("source_uri") == _URI for d in body["knowledge.list"]["rows"]),
        "knowledge.list folder": any(
            p.get("prefix") == "notes/" for p in body["knowledge.list folder"].get("prefixes", [])
        ),
        "knowledge.list deleted": any(
            d.get("source_uri") == _GONE for d in body["knowledge.list deleted"]["rows"]
        ),
        "knowledge.get": bool(body["knowledge.get"]["found"]),
        "knowledge.get deleted": bool(body["knowledge.get deleted"]["found"]),
        "knowledge.outline": bool(body["knowledge.outline"]["found"]),
        "knowledge.grep": any(
            line.get("source_uri") == _URI for line in body["knowledge.grep"]["lines"]
        ),
        "knowledge.search": any(
            h.get("source_uri") == _URI for h in body["knowledge.search"].get("results", [])
        ),
    }


def _labelled(ch_client: Any, calls: dict[str, httpx.Response]) -> dict[str, list[Statement]]:
    """Per read, its statements over documents or chunks."""
    out: dict[str, list[Statement]] = {}
    for name, r in calls.items():
        op, rid = name.split(" ", 1)[0], r.headers["X-Request-Id"]
        stmts = statements_by_call(ch_client, op, [rid])[rid]
        out[name] = [s for s in stmts if s.kind == "Select" and _LABELLED & s.tables]
    return out


def _unconditioned(s: Statement) -> bool:
    """A statement that reads every row by design: the keyed head read writes share, to
    whose row the reader applies the condition, or a corpus statistic, which serves no
    row."""
    keyed = "namespace = {ns:String}" in s.query and "source_uri IN {uris:Array(String)}" in s.query
    return keyed or "avgdl" in s.query or "rankable_chunks" in s.query


# The label condition's terms: the removals a request leaves out, and the form of an
# unread summary. A projection that selects the column, as the keyed head read's does, is
# neither.
_REMOVALS_TERM = re.compile(r"hasAny\((?:\w+\.)?reach_removed\b")
_UNREAD_TERM = re.compile(r"empty\((?:\w+\.)?reach_removed\)")


def _removals_tested(s: Statement) -> bool:
    return _REMOVALS_TERM.search(s.query) is not None


def _label_conditioned(s: Statement) -> bool:
    return _removals_tested(s) or _UNREAD_TERM.search(s.query) is not None


@pytest.mark.slow
def test_a_lapsed_removal_hides_the_document_from_a_reader_who_does_not_hold_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-lapse"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    entry = _ENTRY.format(removed=removed)
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer"])
    _add(control_plane_url, writer, org, target, _URI)
    _add(control_plane_url, writer, org, target, _GONE)
    ok(
        control_plane_url,
        writer,
        "knowledge.delete",
        {"org": org, "namespace": target, "source_uri": _GONE},
    )
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    # Before the seed: every read but the search, whose legs wait for the embeddings.
    before = _served(_calls(control_plane_url, lacking, org, target))
    assert all(v for name, v in before.items() if name != "knowledge.search"), before

    # The live document's newer version, and the deleted one's newer tombstone, carry the
    # entry; the versions before them carry none.
    _carry(ch_client, org, target, _URI, entry)
    _carry(ch_client, org, target, _GONE, entry)
    _removals(ch_client, org, target, removed)

    wait_until(
        lambda: not _listed(control_plane_url, lacking, org, target),
        max_wait=_ADOPTED_S,
        description="the lapsed row hidden",
    )
    calls = _calls(control_plane_url, lacking, org, target)
    assert not any(_served(calls).values()), _served(calls)
    statements = _labelled(ch_client, calls)
    for name, stmts in statements.items():
        left = [s.query[:200] for s in stmts if not _removals_tested(s) and not _unconditioned(s)]
        assert left == [], (name, left)
    for name in ("knowledge.list", "knowledge.list folder", "knowledge.list deleted"):
        assert any(_removals_tested(s) for s in statements[name]), name
    for name in ("knowledge.grep", "knowledge.search"):
        assert any(_removals_tested(s) for s in statements[name]), name

    # A reader who holds the removed namespace reads both rows, under the plain filter.
    calls = _calls(control_plane_url, holding, org, target)
    after = _served(calls)
    assert all(v for name, v in after.items() if name != "knowledge.search"), after
    for name, stmts in _labelled(ch_client, calls).items():
        assert not any(_label_conditioned(s) for s in stmts), name

    # Another org, with the same names and no removal entry, reads the plain filter.
    other = unique_org("label-plain")
    other_writer = mint_test_token(org=other, namespaces=[target], roles=["writer"])
    _add(control_plane_url, other_writer, other, target, _URI)
    calls = _calls(control_plane_url, other_writer, other, target)
    for name, stmts in _labelled(ch_client, calls).items():
        assert not any(_label_conditioned(s) for s in stmts), name


@pytest.mark.slow
@pytest.mark.lite_differs(
    "insights.query runs a document set's statement as the analyst user, which chDB does not have"
)
def test_a_document_set_holds_a_lapsed_document_for_its_holder_alone(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """The set's order read and its member read (`documents.set_members`) leave out the
    document for a reader without the removed namespace, each statement over documents or
    chunks testing `reach_removed`, and keep it under the plain filter for one who holds
    it."""
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-set"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer"])
    _add(control_plane_url, writer, org, target, _URI)
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    _carry(ch_client, org, target, _URI, _ENTRY.format(removed=removed))
    _removals(ch_client, org, target, removed)
    wait_until(
        lambda: not _listed(control_plane_url, lacking, org, target),
        max_wait=_ADOPTED_S,
        description="the lapsed row hidden",
    )
    calls = {
        "insights.query": _doc_set(control_plane_url, lacking, org, target),
        "insights.query holding": _doc_set(control_plane_url, holding, org, target),
    }
    for name, r in calls.items():
        assert r.status_code == 200, f"{name}: {r.status_code} {r.text[:300]}"
    held = {name: r.json()["doc_sets"][0]["documents"] for name, r in calls.items()}
    assert held == {"insights.query": 0, "insights.query holding": 1}, held
    statements = _labelled(ch_client, calls)
    lacked = statements["insights.query"]
    assert any(_removals_tested(s) for s in lacked)
    left = [s.query[:200] for s in lacked if not _removals_tested(s) and not _unconditioned(s)]
    assert left == [], left
    holds = statements["insights.query holding"]
    assert holds and not any(_label_conditioned(s) for s in holds)


@pytest.mark.slow
def test_an_org_whose_removals_cannot_all_be_read_hides_every_row_that_carries_one(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """More removal entries than one read loads leaves the summary unread: a reader who
    holds the removed namespace no longer reads the row that carries the entry, and the
    statements test `empty(reach_removed)`."""
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-unread"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer"])
    _add(control_plane_url, writer, org, target, _URI)
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    _carry(ch_client, org, target, _URI, _ENTRY.format(removed=removed))
    _removals(ch_client, org, target, removed, beside=_REMOVALS_MAX)
    at = {"org": org, "namespace": target}
    wait_until(
        lambda: not _listed(control_plane_url, holding, org, target),
        max_wait=_ADOPTED_S,
        description="every row carrying an entry hidden",
    )
    calls = {
        "knowledge.list": post(control_plane_url, holding, "knowledge.list", at),
        "knowledge.search": post(
            control_plane_url,
            holding,
            "knowledge.search",
            {**at, "query": "quarterly plan", "top_k": 5},
        ),
    }
    hits = calls["knowledge.search"].json().get("results", [])
    assert all(h.get("source_uri") != _URI for h in hits)
    for name, stmts in _labelled(ch_client, calls).items():
        assert any(_UNREAD_TERM.search(s.query) for s in stmts), name
