"""A document or a memory whose removal entry lapsed is hidden from a reader who does not
hold the removed namespace: its list, count, search, keyed and by-id reads leave it out,
and each of their statements over a labelled table tests `reach_removed`. A reader who
holds it, and an org with no removal entry, read the plain namespace filter
(docs/architecture/labels.md).

Seeds the label columns and the removal entry straight to the store: no op writes them
yet. A server process adopts the entry within one grant cache TTL. Skips without
LOOM_BASE_URL and LOOM_CH_HOST. The ClickHouse cases skip under the Postgres authority,
whose heads their seed does not reach; the Postgres case seeds the head in
`loom.memory_current` and runs only under that authority.
"""

from __future__ import annotations

import asyncio
import os
import re
import uuid
from typing import Any

import asyncpg
import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._op_timing import statements_by_call
from tests.integration._resources import unique_org
from tests.integration.test_copy_rules_stored import ok, post

# One grant cache TTL (`grant_cache_ttl_seconds`) and a read.
_ADOPTED_S = float(os.environ.get("LOOM_GRANT_CACHE_TTL_SECONDS", "10")) + 5.0
_URI = "notes/plan.md"
_KEY = "plan_goals"
_ENTRY = "{removed}#0:default_label"
# A statement's test of the removals, over any alias of the row.
_TESTS_REMOVALS = re.compile(r"hasAny\((?:\w+\.)?reach_removed,")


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
    _seed_removal(ch_client, org, target, removed)


def _seed_memory(ch_client: Any, org: str, target: str, removed: str) -> None:
    """A newer version of the memory row and of its vector carrying the entry, and the
    removal row."""
    params = {"org": org, "ns": target, "key": _KEY, "entry": _ENTRY.format(removed=removed)}
    for table in ("loom.memory", "loom.memory_embeddings"):
        ch_client.command(
            f"INSERT INTO {table} SELECT * REPLACE (version + 1 AS version,"
            f" [{{entry:String}}] AS reach_removed) FROM {table} FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}",
            parameters=params,
        )
    _seed_removal(ch_client, org, target, removed)


def _seed_removal(ch_client: Any, org: str, target: str, removed: str) -> None:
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


def _carried(
    ch_client: Any,
    calls: dict[str, httpx.Response],
    tables: frozenset[str] = frozenset({"loom.documents", "loom.chunks"}),
) -> dict[str, list[bool]]:
    """Per op, whether each of its statements over a labelled table tests the removals."""
    out: dict[str, list[bool]] = {}
    for op, r in calls.items():
        rid = r.headers["X-Request-Id"]
        stmts = statements_by_call(ch_client, op, [rid])[rid]
        out[op] = [
            bool(_TESTS_REMOVALS.search(s.query))
            for s in stmts
            if s.kind == "Select" and tables & s.tables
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


_MEMORY = frozenset({"loom.memory", "loom.memory_embeddings"})


def _memory_calls(base: str, token: str, org: str, ns: str) -> dict[str, httpx.Response]:
    """The reads of the memory: a list, a search and the owner's org-wide report."""
    at = {"org": org, "namespace": ns, "agent": "bot", "user_id": "u1"}
    return {
        "memory.list": post(base, token, "memory.list", at),
        "memory.search": post(
            base, token, "memory.search", {**at, "query": "quarterly plan goals", "top_k": 5}
        ),
        "memory.owner_report": post(
            base, token, "memory.owner_report", {"org": org, "namespace": ns, "user_id": "u1"}
        ),
    }


def _memory_listed(r: httpx.Response) -> bool:
    assert r.status_code == 200, r.text[:300]
    return any(e.get("memory_key") == _KEY for e in r.json().get("entries", []))


@pytest.mark.slow
def test_a_lapsed_removal_hides_the_memory_from_a_reader_who_does_not_hold_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-lapse-memory"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer"])
    ok(
        control_plane_url,
        writer,
        "memory.set",
        {
            "org": org,
            "namespace": target,
            "agent": "bot",
            "user_id": "u1",
            "memory_key": _KEY,
            "value": "The quarterly plan names three goals for the team.",
        },
    )
    params = {"org": org, "ns": target, "key": _KEY}

    def embedded() -> bool:
        return bool(
            ch_client.query(
                "SELECT count() FROM loom.memory_embeddings FINAL WHERE org = {org:String}"
                " AND namespace = {ns:String} AND memory_key = {key:String}"
                " AND embedding_dim > 0",
                parameters=params,
            ).result_rows[0][0]
        )

    # The vector is seeded with the head: a vector written after the seed would not carry it.
    wait_until(embedded, max_wait=60.0, description="the memory's vector written")
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    at = {"org": org, "namespace": target, "agent": "bot", "user_id": "u1"}
    assert _memory_listed(post(control_plane_url, lacking, "memory.list", at))

    _seed_memory(ch_client, org, target, removed)

    def hidden() -> bool:
        return not _memory_listed(post(control_plane_url, lacking, "memory.list", at))

    wait_until(hidden, max_wait=_ADOPTED_S, description="the lapsed memory hidden")
    calls = _memory_calls(control_plane_url, lacking, org, target)
    hits = calls["memory.search"].json().get("results", [])
    assert all(h.get("memory_key") != _KEY for h in hits)
    assert calls["memory.owner_report"].json()["live_rows"] == 0
    carried = _carried(ch_client, calls, _MEMORY)
    for op in calls:
        assert any(carried[op]), (op, carried)

    # A reader who holds the removed namespace reads the row, under the plain filter.
    calls = _memory_calls(control_plane_url, holding, org, target)
    assert _memory_listed(calls["memory.list"])
    assert calls["memory.owner_report"].json()["live_rows"] == 1
    for op, carried_by in _carried(ch_client, calls, _MEMORY).items():
        assert not any(carried_by), op


def _write_memory(base: str, token: str, org: str, target: str) -> dict[str, Any]:
    return ok(
        base,
        token,
        "memory.set",
        {
            "org": org,
            "namespace": target,
            "agent": "bot",
            "user_id": "u1",
            "memory_key": _KEY,
            "value": "The quarterly plan names three goals for the team.",
        },
    )


def _keyed_calls(
    base: str, token: str, org: str, ns: str, memory_id: str
) -> dict[str, httpx.Response]:
    """The reads of the memory by its key, by its id and through its history."""
    at = {"org": org, "namespace": ns, "agent": "bot", "user_id": "u1", "memory_key": _KEY}
    return {
        "memory.get": post(base, token, "memory.get", at),
        "memory.get_by_id": post(
            base, token, "memory.get_by_id", {"org": org, "memory_id": memory_id}
        ),
        "memory.history": post(base, token, "memory.history", at),
    }


def _found(r: httpx.Response) -> bool:
    assert r.status_code == 200, r.text[:300]
    return bool(r.json().get("found"))


@pytest.mark.slow
def test_a_lapsed_removal_hides_the_memory_from_its_keyed_and_id_reads(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A key read and an id read answer as for a missing row, and the history leaves out
    the version that carries the entry; each tests the removals where versions are
    resolved. A reader who holds the removed namespace reads the row under the plain
    filter."""
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-lapse-keyed"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer"])
    memory_id = str(_write_memory(control_plane_url, writer, org, target)["memory_id"])
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    assert _found(_keyed_calls(control_plane_url, lacking, org, target, memory_id)["memory.get"])

    _seed_memory(ch_client, org, target, removed)
    at = {"org": org, "namespace": target, "agent": "bot", "user_id": "u1", "memory_key": _KEY}

    def hidden() -> bool:
        return not _found(post(control_plane_url, lacking, "memory.get", at))

    wait_until(hidden, max_wait=_ADOPTED_S, description="the lapsed memory hidden")
    calls = _keyed_calls(control_plane_url, lacking, org, target, memory_id)
    assert not _found(calls["memory.get_by_id"])
    head = post(control_plane_url, holding, "memory.get", at).json()
    assert head.get("found") and head["memory_id"] == memory_id
    versions = [row["version"] for row in calls["memory.history"].json()["rows"]]
    assert head["version"] not in versions
    for op, carried_by in _carried(ch_client, calls, frozenset({"loom.memory"})).items():
        assert any(carried_by), (op, carried_by)

    calls = _keyed_calls(control_plane_url, holding, org, target, memory_id)
    assert _found(calls["memory.get"]) and _found(calls["memory.get_by_id"])
    for op, carried_by in _carried(ch_client, calls, frozenset({"loom.memory"})).items():
        assert not any(carried_by), op


async def _seed_head(dsn: str, org: str, target: str, removed: str) -> None:
    """The entry on the authority's head of the key, and the removal row."""
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "UPDATE loom.memory_current SET row = jsonb_set(row, '{reach_removed}',"
            " jsonb_build_array($4::text)) WHERE org = $1 AND namespace = $2 AND memory_key = $3",
            org,
            target,
            _KEY,
            _ENTRY.format(removed=removed),
        )
        await conn.execute(
            "INSERT INTO loom.label_removals"
            " (org, namespace, removed_namespace, incarnation, rule, est_rows)"
            " VALUES ($1, $2, $3, 0, 'default_label', 1)",
            org,
            target,
            removed,
        )
    finally:
        await conn.close()


@pytest.mark.slow
def test_a_lapsed_removal_hides_the_authoritys_head_from_its_keyed_and_id_reads(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Under the Postgres authority the key and id reads answer from `memory_current`,
    whose head read binds the condition: a head that carries a lapsed entry reads as
    missing to a reader who does not hold the removed namespace."""
    with httpx.Client(base_url=control_plane_url, timeout=30.0) as c:
        if c.get("/health").json().get("storage_authority") != "postgres":
            pytest.skip("the authority's heads are Postgres rows only under that authority")
    dsn = os.environ.get("LOOM_PG_DSN")
    if not dsn:
        pytest.skip("LOOM_PG_DSN names no Postgres to seed the head in")
    org, tag = unique_org("label-lapse-pg"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer"])
    memory_id = str(_write_memory(control_plane_url, writer, org, target)["memory_id"])
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    asyncio.run(_seed_head(dsn, org, target, removed))
    at = {"org": org, "namespace": target, "agent": "bot", "user_id": "u1", "memory_key": _KEY}

    def hidden() -> bool:
        return not _found(post(control_plane_url, lacking, "memory.get", at))

    wait_until(hidden, max_wait=_ADOPTED_S, description="the lapsed head hidden")
    calls = _keyed_calls(control_plane_url, lacking, org, target, memory_id)
    assert not _found(calls["memory.get_by_id"])
    calls = _keyed_calls(control_plane_url, holding, org, target, memory_id)
    assert _found(calls["memory.get"]) and _found(calls["memory.get_by_id"])
