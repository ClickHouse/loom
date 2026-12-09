"""Every ClickHouse read of `loom.memory`'s usage counters takes them as the usage fold
used to leave them, from the row and the usage totals, on clickhouse-local: the fold no
longer writes `loom.memory`."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import usage_counters
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS = "o", "a"
USED = "6b47c9b7-0000-0000-0000-000000000001"
SEEDED = "6b47c9b7-0000-0000-0000-000000000002"
UNUSED = "6b47c9b7-0000-0000-0000-000000000003"
RECALLED = datetime(2026, 3, 1, 12, 0, 0)
EARLIER = datetime(2026, 2, 1, 12, 0, 0)
OLD = datetime(2025, 1, 1)
# (evidence_count, recall_count, last_recalled_at) each key serves.
SERVED = {
    # Three recalls and two evidence events, never folded: 1 + 2 evidence, 3 recalls.
    "used": (3, 3, RECALLED),
    # A bulk import's seeded counts stay above smaller totals; the later recall wins.
    "seeded": (7, 9, RECALLED),
    "unused": (1, 0, None),
}


@pytest.fixture
async def kept(tmp_path: Path) -> KeptCH:
    kept = KeptCH(tmp_path, ddl("memory"), ddl("memory_usage_totals"))
    await kept.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, evidence_count, recall_count, last_recalled_at, "
        "created_at) VALUES "
        f"('{ORG}', '{NS}', 'x', '-', '-', 'used', '{USED}', '\"v\"', 1, 1, 0, NULL, '{OLD}'), "
        f"('{ORG}', '{NS}', 'x', '-', '-', 'seeded', '{SEEDED}', '\"v\"', 1, 7, 9, "
        f"'{EARLIER}', '{OLD}'), "
        f"('{ORG}', '{NS}', 'x', '-', '-', 'unused', '{UNUSED}', '\"v\"', 1, 1, 0, NULL, '{OLD}')"
    )
    totals = [
        (ORG, NS, USED, 0, 3, RECALLED),
        (ORG, NS, USED, 2, 0, OLD),
        (ORG, NS, SEEDED, 1, 2, RECALLED),
        # The same ids elsewhere: another namespace and another org.
        (ORG, "b", UNUSED, 50, 50, RECALLED),
        ("o2", NS, UNUSED, 50, 50, RECALLED),
    ]
    await kept.insert(
        "loom.memory_usage_totals",
        [
            {
                "org": o,
                "namespace": ns,
                "memory_id": mid,
                "evidence_count": evidence,
                "recall_count": recall,
                "last_recalled_at": at,
                "bumped_at": at,
            }
            for o, ns, mid, evidence, recall, at in totals
        ],
    )
    return kept


def _served(rows: list[dict[str, Any]]) -> dict[str, tuple[int, int, Any]]:
    return {
        str(r["memory_key"]): (
            int(r["evidence_count"]),
            int(r["recall_count"]),
            r["last_recalled_at"],
        )
        for r in rows
    }


async def _same_rows(_org: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return rows


async def _no_guidance(_org: str, rows: list[dict[str, Any]]) -> list[None]:
    return [None] * len(rows)


async def test_the_counters_are_the_row_raised_to_its_own_usage_totals(kept: KeptCH) -> None:
    """A select list that renames memory_id still joins each row to its own memory."""
    rows = await kept.query_all(
        f"SELECT toString(memory_id) AS memory_id, memory_key, {usage_counters.COUNTERS} "
        "FROM loom.memory FINAL "
        f"{usage_counters.usage_join('namespace')} "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        {"org": ORG, "ns": NS},
    )
    assert _served(rows) == SERVED


async def test_a_writer_predicate_joins_only_that_writers_totals(kept: KeptCH) -> None:
    """Another writer's memory in the namespace takes none of its totals through a join
    narrowed to writer x, and x's rows serve the same counters as the namespace's join."""
    other = "6b47c9b7-0000-0000-0000-000000000004"
    await kept.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, evidence_count, recall_count, last_recalled_at, "
        f"created_at) VALUES ('{ORG}', '{NS}', 'y', '-', '-', 'other', '{other}', '\"v\"', "
        f"1, 1, 0, NULL, '{OLD}')"
    )
    await kept.insert(
        "loom.memory_usage_totals",
        [
            {
                "org": ORG,
                "namespace": NS,
                "memory_id": other,
                "evidence_count": 5,
                "recall_count": 5,
                "last_recalled_at": RECALLED,
                "bumped_at": RECALLED,
            }
        ],
    )
    rows = await kept.query_all(
        f"SELECT memory_key, {usage_counters.COUNTERS} FROM loom.memory FINAL "
        f"{usage_counters.usage_join('namespace', 'agent = {agent:String}')} "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        {"org": ORG, "ns": NS, "agent": "x"},
    )
    assert _served(rows) == {**SERVED, "other": (1, 0, None)}


async def test_a_python_read_raises_the_counters_as_the_statement_does(kept: KeptCH) -> None:
    """`memory.get`, `memory.list` and the bulk get serve the counters the statements do."""
    from server.memory.store import reads
    from server.memory.store.sql import _MEMORY_FINAL_PROJECTION

    stored = await kept.query_all(
        f"{_MEMORY_FINAL_PROJECTION} WHERE org = {{org:String}}", {"org": ORG}
    )
    raised = await reads.overlay_usage_totals_many(
        [reads._hydrate(r) for r in stored],
        ch=kept,  # type: ignore[arg-type]
    )
    assert {
        r.memory_key: (r.evidence_count, r.recall_count, r.last_recalled_at) for r in raised
    } == SERVED


async def test_the_score_list_orders_and_serves_the_raised_counters(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import query

    monkeypatch.setattr(query, "get_client", lambda: kept)
    out = await query._list_by_score(
        MemoryListInput(org=ORG, namespace=NS, agent="x", sort_by="score"),
        None,
        {"include_duplicates": False, "include_superseded": False, "include_proposed": False},
    )
    assert [e.memory_key for e in out.entries] == ["seeded", "used", "unused"]
    assert {
        e.memory_key: (e.evidence_count, e.recall_count, e.last_recalled_at) for e in out.entries
    } == SERVED


async def test_the_stacks_recent_recall_finds_rows_by_their_raised_counters(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A memory recalled only since its write is a recent recall, ranked by the totals."""
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.app import stack

    monkeypatch.setattr(stack, "current_file_rows", _same_rows)
    monkeypatch.setattr(stack, "recall_guidance_for_rows", _no_guidance)
    fill = stack._StackFill(budget=4000)
    await stack._stack_recent(kept, MemoryStackInput(org=ORG, namespace=NS, agent="x"), fill)
    assert [(e.memory_key, e.recall_count, e.last_recalled_at) for e in fill.entries] == [
        ("seeded", 9, RECALLED),
        ("used", 3, RECALLED),
    ]


async def test_the_stacks_pinned_rows_serve_their_raised_counters(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pinned rows, chosen without the counters, are raised once chosen."""
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.app import stack

    await kept.execute(
        "ALTER TABLE loom.memory UPDATE pinned = 1 WHERE 1 SETTINGS mutations_sync = 2"
    )
    monkeypatch.setattr(stack, "current_file_rows", _same_rows)
    monkeypatch.setattr(stack, "recall_guidance_for_rows", _no_guidance)
    fill = stack._StackFill(budget=4000)
    await stack._stack_pinned(kept, MemoryStackInput(org=ORG, namespace=NS, agent="x"), fill)
    assert {e.memory_key: (e.recall_count, e.last_recalled_at) for e in fill.entries} == {
        key: (recall, recalled) for key, (_, recall, recalled) in SERVED.items()
    }


async def test_a_snapshot_keeps_the_raised_counters(kept: KeptCH) -> None:
    from server.memory.app import snapshot_rows

    rows = await snapshot_rows.read_namespace(kept, org=ORG, namespace=NS)
    assert _served(rows) == SERVED


async def test_the_retention_census_counts_rows_recalled_since_their_write(kept: KeptCH) -> None:
    from server.observability import otel_probes

    [row] = await kept.query_all(otel_probes._RETENTION_SQL, {"stale": 45})
    # Only `unused` was never recalled; `used` was, after its write.
    assert (row["org"], int(row["never_recalled_7d"])) == (ORG, 1)


async def test_namespace_gc_counts_rows_recalled_since_their_write(kept: KeptCH) -> None:
    from server.cli import hygiene

    [row] = await hygiene._gc_candidates(
        kept,
        org=ORG,
        prefixes=(),
        idle_hours=1,
        include_registered=True,
        explicit=(NS,),
    )
    assert int(row["recalled_rows"]) == 2
