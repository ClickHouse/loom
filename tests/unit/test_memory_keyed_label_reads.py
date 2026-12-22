"""Keyed, by-id and Postgres memory reads take their namespace condition from `label_scope`.

Under a request whose scope leaves out rows of the namespace (a removal entry lapsed and
the reader does not hold it), a read of one key or one id tests `reach_removed` where
versions are resolved (a FINAL WHERE, an `argMax` HAVING), and names the namespaces
alone where it runs before them (a PREWHERE, a locate without FINAL, a fetch of located
versions). A read that loads heads and filters them in Python applies `admits`; a
Postgres head read binds the condition beside its other terms.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, naming, pg
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import conflicts
from server.memory.domain.search_types import RowKey
from server.memory.store import Identity, conflict_candidates, dedup, history, pg_memory
from server.memory.store import conflicts as conflicts_repo
from server.memory.store import reads as memory_reads
from server.memory.store.sql import with_label
from tests.unit.ch_fake import RecordingCH
from tests.unit.memory_rows import projection_row

ORG, NS = "acme", "team"
ENTRY = "finance#0:default_label"
HIDING = LabelScope(targets=(NS,), unheld={NS: (ENTRY,)})
TESTS = "NOT hasAny(reach_removed, {ls_u0:Array(String)})"
NAMES = "namespace IN {lk_n:Array(String)}"
MID = "00000000-0000-0000-0000-000000000001"


@pytest.fixture
def hiding(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, tuple[str, ...]]]]:
    """A loader whose scope of the namespace leaves out the rows carrying `ENTRY`; the
    (org, targets) of every call it answers."""
    asked: list[tuple[str, tuple[str, ...]]] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        asked.append((org, tuple(targets or ())))
        return replace(HIDING, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    yield asked


def _identity(agent: str = "bot") -> Identity:
    return Identity(org=ORG, namespace=NS, agent=agent, user_id="-", session_id="-")


def _before_and_after(sql: str) -> tuple[str, str]:
    """A statement's PREWHERE and what follows it."""
    before, after = sql.split("PREWHERE", 1)[1].split("\n        WHERE", 1)
    return before, after


async def test_a_key_read_tests_the_removals_after_the_merge(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when `get_by_key` tests a removal in its PREWHERE, where an older version that
    lacks it would answer for the key, or serves a row the scope leaves out."""
    ch = RecordingCH(strict=False)
    assert await memory_reads.get_by_key(_identity(), "k", scope=WHOLE_NAMESPACE, ch=ch) is None
    (statement,) = ch.calls
    before, after = _before_and_after(statement.sql)
    assert NAMES in before and "reach_removed" not in before
    assert TESTS in after and "{ns:String}" not in statement.sql
    assert statement.params["lk_n"] == [NS] and statement.params["ls_u0"] == [ENTRY]
    assert hiding == [(ORG, (NS,))]


async def test_an_id_read_locates_by_names_and_tests_the_removals_on_the_head(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    ch = RecordingCH().on(
        "SELECT created_at, memory_key", [{"created_at": "2026-01-01 00:00:00", "memory_key": "k"}]
    )
    ch.on("PREWHERE", [])
    got = await memory_reads.get_by_id(MID, scope=WHOLE_NAMESPACE, org=ORG, namespace=NS, ch=ch)
    assert got is None
    locate, head = ch.calls
    assert NAMES in locate.sql and "reach_removed" not in locate.sql
    before, after = _before_and_after(head.sql)
    assert NAMES in before and "reach_removed" not in before and TESTS in after


async def test_a_bulk_key_read_fetches_its_located_versions_by_names_alone(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    row = projection_row(org=ORG, namespace=NS, memory_key="k", agent="bot")
    head = {c: row[c] for c in ("memory_id", "version", "agent", "user_id", "session_id")}
    head |= {"memory_key": "k", "created_at": row["created_at"]}
    ch = RecordingCH().on("FROM loom.memory FINAL", [head]).on("FROM loom.memory\n", [row])
    got = await memory_reads.get_many_by_keys(_identity(), ["k"], scope=WHOLE_NAMESPACE, ch=ch)
    assert [r.memory_key for r in got] == ["k"]
    locate, fetch = ch.calls
    assert TESTS in locate.sql
    assert NAMES in fetch.sql and "reach_removed" not in fetch.sql
    assert fetch.params["lk_n"] == [NS] and "ns" not in fetch.params


async def test_the_newest_version_of_an_id_is_judged_in_the_having(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when a status or version read by id tests a removal before `argMax` picks
    the newest version, which brings back a version a hidden head replaced."""
    ch = RecordingCH(strict=False)
    await memory_reads.statuses_by_ids(ORG, NS, [MID], scope=WHOLE_NAMESPACE, ch=ch)
    await memory_reads.versions_by_ids(ORG, NS, [MID], scope=WHOLE_NAMESPACE, ch=ch)
    assert len(ch.calls) == 2
    for statement in ch.calls:
        grouped, having = statement.sql.split("HAVING", 1)
        assert "argMax(reach_removed, version) AS reach_removed" in grouped
        assert TESTS in having and "reach_removed, {" not in grouped
        assert NAMES in grouped.split("PREWHERE", 1)[1]


async def test_heads_read_by_id_leave_out_what_the_scope_hides(
    hiding: list[tuple[str, tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A serving read by id applies `admits` after the heads are resolved; the write
    path's read keeps every head, so a rewrite never skips a row it was asked for."""
    other = "00000000-0000-0000-0000-000000000002"
    heads = {
        MID: SimpleNamespace(namespace=NS, reach_removed=[ENTRY], label_set_id=0),
        other: SimpleNamespace(namespace=NS, reach_removed=[], label_set_id=0),
    }

    async def resolved(*_a: Any, **_k: Any) -> dict[str, Any]:
        return heads

    monkeypatch.setattr(memory_reads, "_clickhouse_heads_by_ids", resolved)
    assert list(await memory_reads.heads_by_ids(ORG, NS, [MID, other])) == [other]
    assert list(await memory_reads.heads_by_ids_for_write(ORG, NS, [MID, other])) == [MID, other]


async def test_the_heads_of_an_id_are_judged_by_their_own_namespace(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    def head(namespace: str, removed: list[str]) -> dict[str, Any]:
        return {
            "namespace": namespace,
            "id": MID,
            "deleted_at": None,
            "head_status": "active",
            "redacted": False,
            "reach_removed": removed,
            "label_set_id": 0,
        }

    ch = RecordingCH().on("argMax(memory_id", [head(NS, [ENTRY]), head("other", [])])
    heads = await memory_reads.live_heads(ORG, [MID], strong=False, ch=ch)
    assert [h.namespace for h in heads] == ["other"]
    assert sorted(hiding) == [(ORG, ("other",)), (ORG, (NS,))]


async def test_both_authorities_resolve_an_id_in_the_same_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the Postgres heads of an id are read in other namespaces than the
    ClickHouse statement names, so an id held in a readable shadow resolves under one
    authority alone."""
    shadow = naming.shadow_of(NS)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={shadow: (5,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    ch = RecordingCH(strict=False)
    await memory_reads.live_heads(ORG, [MID], [NS], strong=False, ch=ch)
    (statement,) = ch.calls
    asked: list[Any] = []

    async def pg_heads(org: str, ids: list[str], namespaces: list[str] | None) -> list[Any]:
        asked.append(namespaces)
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "live_heads", pg_heads)
    await memory_reads.live_heads(ORG, [MID], [NS], strong=False)
    assert asked == [statement.params["lk_n"]] == [[NS, shadow]]


async def test_a_pooled_row_is_scoped_by_its_target(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when a dedupe read of the rows a search pooled scopes a shadow's row by the
    shadow's name, where a read by id scopes it by its target."""
    row = RowKey(naming.shadow_of(NS), "bot", "-", "-", "k")
    ch = RecordingCH(strict=False)
    await dedup.status_by_rows(ORG, [row], scope=WHOLE_NAMESPACE, ch=ch)
    await dedup.superseded_successors(ORG, [row], scope=WHOLE_NAMESPACE, ch=ch)
    assert hiding == [(ORG, (NS,))] * 2


async def test_a_history_reads_each_version_under_the_condition(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    ch = RecordingCH(strict=False)
    assert await history.list_history(_identity(), "k", scope=WHOLE_NAMESPACE, ch=ch) == []
    (statement,) = ch.calls
    assert statement.sql.count(TESTS) == 2  # memory_versions, and the unmerged rows
    assert "{ns:String}" not in statement.sql


async def test_the_conflict_listing_fetches_values_by_names_alone(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    located = {
        "memory_id": MID,
        "version": 1,
        "conflict_with": [],
        "sensitivity": "normal",
        "memory_key": "k",
    }
    ch = RecordingCH().on("FROM loom.memory FINAL", [located]).on("value\n", [])
    rows = await conflicts_repo.list_conflicted(ORG, NS, scope=WHOLE_NAMESPACE, ch=ch)
    assert [r["memory_id"] for r in rows] == [MID]
    listing, fetch = ch.calls
    assert TESTS in listing.sql
    assert NAMES in fetch.sql and "reach_removed" not in fetch.sql


def test_every_peer_statement_carries_the_condition_where_versions_are_resolved() -> None:
    """Fails when a conflict check's statement keeps a namespace term of its own, or tests
    a removal in a PREWHERE."""
    params: dict[str, Any] = {}
    stage_a = with_label(conflict_candidates._peer_candidates_sql(32), HIDING, params)
    stage_b = with_label(conflict_candidates._PEER_ROWS_SQL, HIDING, params)
    pinned = with_label(conflict_candidates.pinned_peers_sql(), HIDING, params)
    for sql in (stage_a, stage_b, pinned):
        assert "/*" not in sql and "{ns:String}" not in sql
    assert TESTS in stage_a
    before, after = stage_b.split("PREWHERE", 1)[1].split("WHERE", 1)
    assert NAMES in before and "reach_removed" not in before and TESTS in after
    assert pinned.count("NOT hasAny(m.reach_removed, {ls_u0:Array(String)})") == 2
    assert TESTS in pinned  # the pinned rows' vectors
    assert params["ls_u0"] == [ENTRY] and params["lk_n"] == [NS]


async def test_the_peer_heads_leave_out_what_the_scope_hides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def head(key: str, removed: list[str]) -> dict[str, Any]:
        return {
            "namespace": NS,
            "agent": "bot",
            "user_id": "-",
            "session_id": "-",
            "memory_key": key,
            "memory_id": str(uuid.uuid4()),
            "memory_type": "semantic",
            "value": "v",
            "status": "active",
            "reach_removed": removed,
            "label_set_id": 0,
        }

    async def heads_by_keys(keys: list[Any]) -> dict[Any, dict[str, Any]]:
        return {k: head(k[-1], [ENTRY] if k[-1] == "hidden" else []) for k in keys}

    monkeypatch.setattr(pg_memory, "heads_by_keys", heads_by_keys)
    monkeypatch.setattr(conflicts, "_live_peer", lambda _h: True)
    candidates = [
        {"agent": "bot", "user_id": "-", "session_id": "-", "memory_key": key}
        for key in ("hidden", "shown")
    ]
    params = {"org": ORG, "ns": NS, "mt": "semantic"}
    rows = await conflicts._peer_heads(params, candidates, HIDING)
    assert [r["memory_key"] for r in rows] == ["shown"]


async def test_a_postgres_key_read_binds_the_condition_beside_its_terms(
    hiding: list[tuple[str, tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(sql: str, *args: Any) -> None:
        calls.append((sql, args))

    async def fetch(sql: str, *args: Any) -> list[Any]:
        calls.append((sql, args))
        return []

    monkeypatch.setattr(pg, "fetchrow", fetchrow)
    monkeypatch.setattr(pg, "fetch", fetch)
    key = (ORG, NS, "bot", "-", "-", "k")
    assert await pg_memory.head_by_key(key, scope=WHOLE_NAMESPACE) is None
    assert await pg_memory.head_by_id(MID, scope=WHOLE_NAMESPACE, org=ORG, namespace=NS) is None
    assert len(calls) == 2
    for sql, args in calls:
        assert "?|" in sql and "namespace = $" not in sql.replace("namespace = ANY", "")
        assert [ENTRY] in args and [NS] in args


async def test_with_nothing_left_out_a_key_read_is_the_plain_filter() -> None:
    ch = RecordingCH(strict=False)
    await memory_reads.get_by_key(_identity(), "k", scope=WHOLE_NAMESPACE, ch=ch)
    (statement,) = ch.calls
    assert "(namespace = {ls_t0:String})" in statement.sql
    assert "reach_removed" not in statement.sql.split("FROM loom.memory FINAL", 1)[1]
