"""Every ClickHouse read of `loom.memory`'s usage counters takes them from the row and the
usage totals, and every list by use orders by the folded score, on clickhouse-local. Under
Postgres the score list serves its heads' counter rows instead."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from server.core import usage_counters
from server.memory.domain import usage_score
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

if TYPE_CHECKING:
    from server.memory.api.models_crud import MemoryListOutput

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS = "o", "a"
USED = "6b47c9b7-0000-0000-0000-000000000001"
SEEDED = "6b47c9b7-0000-0000-0000-000000000002"
UNUSED = "6b47c9b7-0000-0000-0000-000000000003"
RECALLED = datetime(2026, 3, 1, 12, 0, 0)
EARLIER = datetime(2026, 2, 1, 12, 0, 0)
OLD = datetime(2025, 1, 1)
NEWER = datetime(2025, 1, 2)
# (evidence_count, recall_count, last_recalled_at) each key serves.
SERVED = {
    # Three recalls and two evidence events, never folded: 1 + 2 evidence, 3 recalls.
    "used": (3, 3, RECALLED),
    # A bulk import's seeded counts stay above smaller totals; the later recall wins.
    "seeded": (7, 9, RECALLED),
    "unused": (1, 0, None),
}


async def _folded(kept: KeptCH, *rows: tuple[str, str, str, int]) -> None:
    """The fold's reinforcement rows: (agent, memory_key, memory_id, score)."""
    from server.memory.app.reinforcement import build_reinforcement_row

    await kept.insert(
        "loom.memory_folds",
        [
            build_reinforcement_row(
                org=ORG,
                namespace=NS,
                agent=agent,
                memory_key=key,
                memory_id=mid,
                reinforcement_count=score,
            )
            for agent, key, mid, score in rows
        ],
    )


@pytest.fixture
async def kept(tmp_path: Path) -> KeptCH:
    kept = KeptCH(tmp_path, ddl("memory"), ddl("memory_usage_totals"), ddl("memory_folds"))
    await kept.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, evidence_count, recall_count, last_recalled_at, "
        "created_at, updated_at) VALUES "
        f"('{ORG}', '{NS}', 'x', '-', '-', 'used', '{USED}', '\"v\"', 1, 1, 0, NULL, "
        f"'{OLD}', '{OLD}'), "
        f"('{ORG}', '{NS}', 'x', '-', '-', 'seeded', '{SEEDED}', '\"v\"', 1, 7, 9, "
        f"'{EARLIER}', '{OLD}', '{OLD}'), "
        f"('{ORG}', '{NS}', 'x', '-', '-', 'unused', '{UNUSED}', '\"v\"', 1, 1, 0, NULL, "
        f"'{NEWER}', '{NEWER}')"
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
    # `seeded` was only recalled, so the fold wrote it no row.
    await _folded(kept, ("x", "used", USED, 3))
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


async def _same_rows(
    _org: str, rows: list[dict[str, Any]], *, requested: bool
) -> tuple[list[dict[str, Any]], int]:
    assert requested is True
    return rows, 0


async def _no_guidance(
    _org: str, rows: list[dict[str, Any]]
) -> tuple[list[None], list[None], list[None], list[None]]:
    """`recall_guidance_with_events` with no guidance, event, upstream or trust read."""
    return [None] * len(rows), [None] * len(rows), [None] * len(rows), [None] * len(rows)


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


async def test_the_folded_join_takes_the_writers_rows_of_its_own_memories(
    kept: KeptCH,
) -> None:
    """Fails when the folded join reads another writer's rows, or a row folded for another
    memory of the key, as one that names the zero id is."""
    other = "6b47c9b7-0000-0000-0000-000000000004"
    await kept.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, reinforcement_count) VALUES "
        f"('{ORG}', '{NS}', 'y', '-', '-', 'other', '{other}', '\"v\"', 1, 2)"
    )
    await _folded(
        kept,
        ("y", "other", other, 5),
        ("x", "unused", "00000000-0000-0000-0000-000000000000", 50),
    )
    rows = await kept.query_all(
        f"SELECT memory_key, {usage_score.helped_sql()} AS helped FROM loom.memory FINAL "
        f"{usage_counters.folded_join('agent = {agent:String}')} "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        {"org": ORG, "ns": NS, "agent": "x"},
    )
    assert {r["memory_key"]: int(r["helped"]) for r in rows} == {
        "used": 3,
        "seeded": 1,
        "unused": 1,
        "other": 2,
    }


@pytest.mark.parametrize("whole_scope", [True, False])
async def test_totals_have_a_nullable_recall_time(kept: KeptCH, whole_scope: bool) -> None:
    """Evidence alone records the epoch. A recall carries its actual time."""
    await kept.execute(
        "INSERT INTO loom.memory_usage_totals "
        "(org, namespace, memory_id, evidence_count, last_recalled_at) VALUES "
        f"('{ORG}', '{NS}', '{UNUSED}', 1, toDateTime(0))"
    )
    if whole_scope:
        rows = await kept.query_all(usage_counters.SCOPE_TOTALS, {"org": ORG, "ns": NS})
        key = "memory_id"
    else:
        rows = await kept.query_all(
            usage_counters.TOTALS_BY_NAME, {"org": ORG, "nss": [NS], "ids": [USED, SEEDED, UNUSED]}
        )
        key = "mid"
    assert {str(r[key]): r["last_recalled_at"] for r in rows} == {
        USED: RECALLED,
        SEEDED: RECALLED,
        UNUSED: None,
    }


async def test_the_folded_join_gives_a_row_of_the_shadow_its_own_folded_score(
    kept: KeptCH,
) -> None:
    """A person's kept version keeps the shared row's identity and id in the namespace's
    derived shadow, beside a labelled row there. The fold keeps one row per memory under the
    name it is stored in, so each row of the shadow is ordered by its own score, the same
    whether or not a copy its reader is not served was folded. Fails when the kept version
    takes the shared row's score (9), a row of the shadow takes none (1), or a hidden copy's
    fold moves one (7)."""
    from server.core.naming import shadow_of
    from server.memory.app.reinforcement import build_reinforcement_row

    shadow = shadow_of(NS)
    labelled = "6b47c9b7-0000-0000-0000-000000000005"
    hidden = "6b47c9b7-0000-0000-0000-000000000006"
    await kept.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version) VALUES "
        f"('{ORG}', '{shadow}', 'x', '-', '-', 'used', '{USED}', '\"kept\"', 2), "
        f"('{ORG}', '{shadow}', 'x', '-', '-', 'labelled', '{labelled}', '\"v\"', 1)"
    )

    async def fold(*rows: tuple[str, str, str, int]) -> None:
        await kept.insert(
            "loom.memory_folds",
            [
                build_reinforcement_row(
                    org=ORG,
                    namespace=ns,
                    agent="x",
                    memory_key=key,
                    memory_id=mid,
                    reinforcement_count=score,
                )
                for ns, key, mid, score in rows
            ],
        )

    async def helped() -> dict[tuple[str, str], int]:
        rows = await kept.query_all(
            f"SELECT namespace, memory_key, {usage_score.helped_sql()} AS helped "
            "FROM loom.memory FINAL "
            f"{usage_counters.folded_join('agent = {agent:String}')} "
            "WHERE org = {org:String} AND namespace IN ({ns:String}, {shadow:String})",
            {"org": ORG, "ns": NS, "shadow": shadow, "agent": "x"},
        )
        return {
            (r["namespace"], r["memory_key"]): int(r["helped"])
            for r in rows
            if r["memory_key"] in ("used", "labelled")
        }

    await fold((NS, "used", USED, 9))
    assert await helped() == {(NS, "used"): 9, (shadow, "used"): 1, (shadow, "labelled"): 1}
    await fold((shadow, "used", USED, 4), (shadow, "labelled", labelled, 6))
    own = {(NS, "used"): 9, (shadow, "used"): 4, (shadow, "labelled"): 6}
    assert await helped() == own
    await fold((shadow, "labelled", hidden, 7))
    assert await helped() == own


async def test_a_python_read_raises_the_counters_as_the_statement_does(kept: KeptCH) -> None:
    """`memory.get`, `memory.list` and the bulk get serve the counters the statements do."""
    from server.memory.store import reads
    from server.memory.store.rows import _hydrate
    from server.memory.store.sql import _MEMORY_FINAL_PROJECTION

    stored = await kept.query_all(
        f"{_MEMORY_FINAL_PROJECTION} WHERE org = {{org:String}}", {"org": ORG}
    )
    raised = await reads.overlay_usage_totals_many([_hydrate(r) for r in stored], ch=kept)
    assert {
        r.memory_key: (r.evidence_count, r.recall_count, r.last_recalled_at) for r in raised
    } == SERVED


async def test_the_score_list_orders_by_use_and_serves_the_raised_counters(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`seeded`, recalled nine times and used by nobody, comes after the newer `unused`."""
    from server.memory.app import query

    monkeypatch.setattr(query, "get_client", lambda: kept)
    out = await _score_list()
    assert [e.memory_key for e in out.entries] == ["used", "unused", "seeded"]
    assert {
        e.memory_key: (e.evidence_count, e.recall_count, e.last_recalled_at) for e in out.entries
    } == SERVED


async def test_the_stacks_recent_section_orders_by_use_then_the_newest(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each row served at its totals, and the recalls of `seeded` lift it over none."""
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.app import stack

    monkeypatch.setattr(stack, "current_file_rows", _same_rows)
    monkeypatch.setattr(stack, "recall_guidance_with_events", _no_guidance)
    fill = stack._StackFill(budget=4000)
    await stack._stack_recent(kept, MemoryStackInput(org=ORG, namespace=NS, agent="x"), fill)
    assert [(e.memory_key, e.recall_count, e.last_recalled_at) for e in fill.entries] == [
        ("used", 3, RECALLED),
        ("unused", 0, None),
        ("seeded", 9, RECALLED),
    ]


async def test_the_stacks_recent_section_leaves_out_what_no_plain_search_returns(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newest rows of a recorded session, its raw tool transcripts and episodes."""
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.app import stack

    await kept.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, memory_type, source_trace, value, version) VALUES "
        f"('{ORG}', '{NS}', 'w', '-', '-', 'fact', '{USED}', 'semantic', '', '\"v\"', 1), "
        f"('{ORG}', '{NS}', 'w', '-', '-', 'episode', '{SEEDED}', 'episodic', '', '\"v\"', "
        f"1), ('{ORG}', '{NS}', 'w', '-', '-', 'slice', '{UNUSED}', 'semantic', "
        "'observe.record', '\"v\"', 1)"
    )
    monkeypatch.setattr(stack, "current_file_rows", _same_rows)
    monkeypatch.setattr(stack, "recall_guidance_with_events", _no_guidance)
    fill = stack._StackFill(budget=4000)
    await stack._stack_recent(kept, MemoryStackInput(org=ORG, namespace=NS, agent="w"), fill)
    assert [e.memory_key for e in fill.entries] == ["fact"]


async def test_a_key_in_two_sessions_orders_each_copy_by_its_own_fold(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fold's table holds one row per memory, so of `k` in s1 and s2, both used, each
    copy takes its own score, s1's although s2's was folded after it: in s1, `k` ranks
    above `j`. Fails when s1's `k` ranks at its write's count, below `j`."""
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.app import query, stack
    from server.memory.app.reinforcement import build_reinforcement_row

    s1_k = "6b47c9b7-0000-0000-0000-000000000011"
    s2_k = "6b47c9b7-0000-0000-0000-000000000012"
    s1_j = "6b47c9b7-0000-0000-0000-000000000013"
    memories = [("s1", "k", s1_k), ("s2", "k", s2_k), ("s1", "j", s1_j)]
    await kept.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, evidence_count, recall_count, last_recalled_at, "
        "created_at) VALUES "
        + ", ".join(
            f"('{ORG}', '{NS}', 'z', '-', '{sid}', '{key}', '{mid}', '\"v\"', 1, 1, 0, "
            f"NULL, '{OLD}')"
            for sid, key, mid in memories
        )
    )
    scores = {s1_k: 3, s2_k: 4, s1_j: 2}
    recalls = {s1_k: 2, s2_k: 3, s1_j: 1}
    await kept.insert(
        "loom.memory_usage_totals",
        [
            {
                "org": ORG,
                "namespace": NS,
                "memory_id": mid,
                "evidence_count": 0,
                "recall_count": recall,
                "last_recalled_at": RECALLED,
                "bumped_at": RECALLED,
            }
            for mid, recall in recalls.items()
        ],
    )
    await kept.insert(
        "loom.memory_folds",
        [
            build_reinforcement_row(
                org=ORG,
                namespace=NS,
                agent="z",
                memory_key=key,
                memory_id=mid,
                reinforcement_count=scores[mid],
                version=version,
            )
            for version, (_, key, mid) in enumerate(memories, start=1)
        ],
    )
    monkeypatch.setattr(stack, "current_file_rows", _same_rows)
    monkeypatch.setattr(stack, "recall_guidance_with_events", _no_guidance)
    recent: dict[str, list[tuple[str, int]]] = {}
    for sid in ("s1", "s2"):
        fill = stack._StackFill(budget=4000)
        await stack._stack_recent(
            kept, MemoryStackInput(org=ORG, namespace=NS, agent="z", session_id=sid), fill
        )
        recent[sid] = [(e.memory_key, e.recall_count) for e in fill.entries]
    assert recent == {"s1": [("k", 2), ("j", 1)], "s2": [("k", 3)]}

    monkeypatch.setattr(query, "get_client", lambda: kept)
    out = await _score_list(agent="z", session_id="s1")
    assert [(e.memory_key, e.recall_count) for e in out.entries] == [("k", 2), ("j", 1)]


def _under_postgres(
    monkeypatch: pytest.MonkeyPatch,
    kept: KeptCH,
    counters: dict[str, tuple[int, int, Any]],
    moved: str = "",
) -> None:
    """Postgres on, each key's head at the version ClickHouse holds (`moved`'s one past it)
    with the counters `counters` names, (1, 0, None) for any other key."""
    from server.core import pg
    from server.memory.app import query
    from server.memory.store import pg_memory

    async def heads_by_keys(keys: list[tuple[str, ...]], **_: Any) -> dict[Any, Any]:
        heads = {}
        for key in keys:
            evidence, recall, recalled = counters.get(key[-1], (1, 0, None))
            heads[key] = {
                "version": 2 if key[-1] == moved else 1,
                "redacted_at": None,
                "evidence_count": evidence,
                "recall_count": recall,
                "last_recalled_at": recalled,
            }
        return heads

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "heads_by_keys", heads_by_keys)
    monkeypatch.setattr(query, "get_client", lambda: kept)


async def _score_list(*, agent: str = "x", session_id: str = "-") -> MemoryListOutput:
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import query

    request = MemoryListInput(
        org=ORG, namespace=NS, agent=agent, session_id=session_id, sort_by="score"
    )
    filters = await query._memory_id_filter(request)
    assert filters is not None
    return await query._list_by_score(
        request,
        None,
        {"include_duplicates": False, "include_superseded": False, "include_proposed": False},
        filters,
        None,
    )


async def test_under_postgres_the_score_list_serves_the_heads_counters_in_the_same_order(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres each row takes the counters its head read carries, and the thirty
    recalls of `seeded` move it nowhere. `used` was rewritten, so its head moved on and it
    leaves the page. No ClickHouse usage totals are read."""
    counters = {"seeded": (7, 30, RECALLED), "unused": (1, 0, None)}
    sent: list[str] = []
    query_all = kept.query_all

    async def recorded(sql: str, params: Any = None, **kwargs: Any) -> list[Any]:
        sent.append(sql)
        return await query_all(sql, params, **kwargs)

    monkeypatch.setattr(kept, "query_all", recorded)
    _under_postgres(monkeypatch, kept, counters, moved="used")
    out = await _score_list()
    assert [e.memory_key for e in out.entries] == ["unused", "seeded"]
    assert {
        e.memory_key: (e.evidence_count, e.recall_count, e.last_recalled_at) for e in out.entries
    } == counters
    assert sent and not [sql for sql in sent if "memory_usage_totals" in sql]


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
    monkeypatch.setattr(stack, "recall_guidance_with_events", _no_guidance)
    fill = stack._StackFill(budget=4000)
    await stack._stack_pinned(kept, MemoryStackInput(org=ORG, namespace=NS, agent="x"), fill)
    assert {e.memory_key: (e.recall_count, e.last_recalled_at) for e in fill.entries} == {
        key: (recall, recalled) for key, (_, recall, recalled) in SERVED.items()
    }


async def test_a_snapshot_keeps_the_raised_counters(kept: KeptCH) -> None:
    from server.memory.app import snapshot_rows

    read = await snapshot_rows.read_namespace(kept, org=ORG, namespace=NS)
    assert _served(read.rows) == SERVED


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


@pytest.mark.parametrize(
    ("key", "memory_id", "row_count", "after"),
    [
        ("used", USED, 1, 3),
        ("seeded", SEEDED, 7, 7),
    ],
)
async def test_an_outcome_answers_the_evidence_count_a_read_serves(
    kept: KeptCH,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    memory_id: str,
    row_count: int,
    after: int,
) -> None:
    """Fails when `memory.outcome`'s count misses the memory's totals, whose id the store
    answers as a UUID: `used`'s two evidence events make 1 + 2, and `seeded`'s count of 7
    stays above its one."""
    from uuid import UUID

    import server.core.ch as ch_mod
    from server.memory import store as memory_repo
    from server.memory.api.models_temporal import MemoryOutcomeInput
    from server.memory.app.ops import handle_memory_outcome

    async def get_by_id(_memory_id: str, **_: Any) -> Any:
        return SimpleNamespace(
            memory_id=UUID(memory_id), memory_key=key, namespace=NS, evidence_count=row_count
        )

    async def record(**_: Any) -> None:
        return None

    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(memory_repo, "record_usage_event", record)
    monkeypatch.setattr(ch_mod, "get_client", lambda: kept)
    out = await handle_memory_outcome(
        MemoryOutcomeInput(org=ORG, namespace=NS, memory_id=memory_id, outcome="used")
    )
    assert (out.recorded, out.evidence_count_after) == (True, after)
