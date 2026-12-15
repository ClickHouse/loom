"""The one-time identity pass against ClickHouse, step by step on one namespace: keys
every stored name, re-derives an edge and a triple link written under a join from their
value's text, copies the old name's type vote and deletes the old rows, counts the
residue, then flattens a chain, heals a join the gate refuses with an entry, joins two
spelling variants, and a second sweep writes no map row. `memory.health` then reads the
namespace as swept."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

import pytest

from server.core.ch_writes import async_insert_settings
from server.core.hashing import sha256_value
from server.memory.app import entity_redecide as app
from server.memory.app.projections import triple_row_link
from server.memory.domain.entity_redecide import Cursor, Summary
from server.memory.domain.triples_follow_rows import SortKey
from server.memory.store import entity_identity as names
from server.memory.store import entity_repair as repair
from server.memory.store import entity_type_rows
from tests.integration._resources import unique_org
from tests.integration.same_key._rows import NS, _mentions, _row

VALUE = "Alpha met gamma at the fair"


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


class _MapInserts:
    """A client that counts the alias-map rows it is sent."""

    def __init__(self, ch: Any) -> None:
        self._ch = ch
        self.map_rows = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ch, name)

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> Any:
        if table == names.MAP:
            self.map_rows += len(rows)
        return await self._ch.insert(table, rows, **kw)


def _pass(ch: Any, org: str, t0: int) -> app._Pass:
    at = Cursor(t0=t0, org=org, namespace=NS, orgs_at="2026-01-01T00:00:00")
    return app._Pass(ch, at, time.monotonic() + 900)


async def _seed(ch: Any, org: str) -> dict[str, Any]:
    """An older build's namespace: `beta` joined to `alpha`, a value naming alpha linked
    under beta, a chain, a join the gate refuses and two spellings of one name."""
    from server.memory import store as M

    joins = {
        "beta": "alpha",
        "alpha": "alpha",
        "gamma": "gamma",
        "a1": "b1",
        "b1": "c1",
        "c1": "c1",
        "issue-123": "issue-124",
        "issue-124": "issue-124",
        "github actions": "github actions",
        "github-actions": "github-actions",
    }
    await names.insert_map_rows(
        ch,
        [
            names.map_row(org, NS, m, c, strategy="self" if m == c else "fuzzy")
            for m, c in joins.items()
        ],
    )
    row = _row(
        org,
        "s1",
        VALUE,
        datetime(2026, 5, 1),
        content_sha256=sha256_value(VALUE),
        entities=["beta", "gamma"],
    )
    await M.insert_memory_versions([row], ch=ch)
    await _mentions(ch, org, row, "beta", "gamma")
    mid, sha = str(row["memory_id"]), str(row["content_sha256"])
    key = SortKey(row["agent"], row["user_id"], row["session_id"], row["memory_key"])
    await ch.insert(
        "loom.entity_triple_rows",
        [triple_row_link(org, NS, mid, sha, ("beta", "meet", "gamma"), key=key)],
        settings=async_insert_settings(),
    )
    await entity_type_rows.insert_rows(
        ch,
        [
            {
                "org": org,
                "namespace": NS,
                "entity": "beta",
                "entity_type": "person",
                "memory_id": mid,
                "user_id": key.user_id,
                "content_sha256": sha,
                "agent": key.agent,
                "session_id": key.session_id,
                "memory_key": key.memory_key,
            }
        ],
    )
    return row


async def _links(ch: Any, org: str) -> set[tuple[str, str]]:
    rows = await ch.query_all(
        "SELECT entity_a, entity_b FROM loom.entity_edge_rows FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        params={"org": org, "ns": NS},
    )
    return {(r["entity_a"], r["entity_b"]) for r in rows}


async def _triples(ch: Any, org: str) -> set[tuple[str, str, str]]:
    rows = await ch.query_all(
        "SELECT subject, relation, object FROM loom.entity_triple_rows FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        params={"org": org, "ns": NS},
    )
    return {(r["subject"], r["relation"], r["object"]) for r in rows}


async def _types(ch: Any, org: str) -> set[tuple[str, str]]:
    rows = await ch.query_all(
        "SELECT entity, entity_type FROM loom.entity_type_rows FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        params={"org": org, "ns": NS},
    )
    return {(r["entity"], r["entity_type"]) for r in rows}


@pytest.mark.asyncio
async def test_the_pass_keys_repairs_and_sweeps_a_namespace(ch: Any, monkeypatch) -> None:
    from server.memory.app import health

    async def keyed(org: str, namespace: str) -> bool:
        return True

    monkeypatch.setattr(app.graph_support, "applies", keyed)
    org = unique_org("redecide")
    await _seed(ch, org)
    assert await _links(ch, org) == {("beta", "gamma")}
    assert await _triples(ch, org) == {("beta", "meet", "gamma")}
    t0 = await repair.clock_ns(ch)

    await _pass(ch, org, t0)._keys(org, NS)
    filed = await names.candidates_by_point(
        ch, org=org, namespace=NS, windowed=(), plain=[("c", "githubactions")]
    )
    assert {name for *_, name in filed} == {"github actions", "github-actions"}

    work = _pass(ch, org, t0)
    await work._repair(org, NS)
    # An edge and a triple link re-derived; one head still served.
    assert work.cursor.counts == (2, 0, 1)
    assert work.pending  # its summary waits for the flush
    await work.end("")
    assert work.progress.waiting == ""
    assert await _links(ch, org) == {("alpha", "gamma")}
    assert await _triples(ch, org) == {("alpha", "meet", "gamma")}
    # The type vote is copied to the re-derived name; the old name's vote stays.
    assert await _types(ch, org) == {("alpha", "person"), ("beta", "person")}
    summary = await names.pass_summary(ch, org=org, namespace=NS)
    assert summary is not None and Summary.parse(summary.reason) == Summary(2, 0, 1)

    await _pass(ch, org, t0)._sweep(org, NS)
    joins = await names.namespace_joins(ch, org=org, namespace=NS)
    assert {m: r.canonical for m, r in joins.items()} == {
        "beta": "alpha",
        "a1": "c1",
        "b1": "c1",
        "github-actions": "github actions",
    }
    assert joins["github-actions"].strategy == "variant"
    entries = await ch.query_all(
        "SELECT entity, other, gate_reason FROM loom.entity_decisions FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND kind = 'upgrade_separated' "
        "AND name = entity",
        params={"org": org, "ns": NS},
    )
    assert [(e["entity"], e["other"], e["gate_reason"]) for e in entries] == [
        ("issue-123", "issue-124", "digit_runs")
    ]
    swept = Summary.parse((await names.pass_summary(ch, org=org, namespace=NS)).reason)
    assert (swept.repaired_rows, swept.residue_rows, swept.healed, swept.variant_groups) == (
        2,
        1,
        1,
        1,
    )
    assert swept.swept_at

    counted = _MapInserts(ch)
    again = _pass(counted, org, t0)
    await again._sweep(org, NS)
    assert counted.map_rows == 0
    assert (again.progress.flattened, again.progress.healed, again.progress.rejoined) == (0, 0, 0)

    state = await health._identity(org, NS)
    assert state is not None and (state.pass_state, state.healed) == ("swept", 1)
