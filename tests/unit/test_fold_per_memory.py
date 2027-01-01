"""The usage fold keeps one row per memory (`loom.memory_folds`), on clickhouse-local.

A key can be held by several memories under one agent and user: copies in two sessions,
a person's kept version in the derived shadow beside the shared row of the namespace (one
memory id under two names), and copies under different label sets in the shadow. Each
copy's fold is its own, under the name the copy is stored in, so a reader takes the folds
of the rows it reads and no other: a copy the reader is not served neither replaces nor
takes away the score of one it is. The fold pass writes the rows, `memory.list` by score
and the stack read them through `usage_counters.folded_join`, and the migration copies
each identity's newest named row of the old table before the fold folds every memory
again."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import usage_counters
from server.core.naming import shadow_of
from server.memory.domain import usage_score
from server.memory.workers import usage_fold
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, migration

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary"),
]

ORG, NS = "o", "a"
SHADOW = shadow_of(NS)
# The reader's copy of `k` in session s1, which a person keeps a version of in the shadow
# under the same identity and id.
A = "6b47c9b7-0000-0000-0000-00000000000a"
# The key's copy in session s2, under a removal the reader does not hold.
B = "6b47c9b7-0000-0000-0000-00000000000b"
# A copy of the key in the shadow under a set the first reader does not hold.
C = "6b47c9b7-0000-0000-0000-00000000000c"
FIRST = datetime(2026, 1, 1, tzinfo=UTC)
LATER = FIRST + timedelta(days=1)
# The events table as the migrations leave it (the identity read sums its credit columns).
EVENTS = (ddl("memory_usage_events"), *migration("120_usage_label_provenance.sql"))
# The copies of `k`: (namespace, session, memory id).
COPIES = ((NS, "s1", A), (NS, "s2", B), (SHADOW, "s1", A), (SHADOW, "s3", C))


@pytest.fixture
async def kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    async def _no_acted(_ch: Any, _result: Any, **_kw: Any) -> None:
        pass

    usage_fold.reset_watermark()
    monkeypatch.setattr(usage_fold, "acted_pass", _no_acted)
    kept = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_usage_totals"),
        *EVENTS,
        ddl("memory_reinforcement"),
        *migration("550_memory_folds.sql"),
    )
    values = ", ".join(
        f"('{ORG}', '{ns}', 'x', '-', '{session}', 'k', '{mid}', 'v', 1)"
        for ns, session, mid in COPIES
    )
    await kept.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"memory_id, value, version) VALUES {values}"
    )
    yield kept
    usage_fold.reset_watermark()


async def _evidence(kept: KeptCH, namespace: str, mid: str, n: int, at: datetime) -> None:
    """`n` evidence events of `mid`, recorded under `namespace`, arrived at `at`."""
    await kept.insert(
        "loom.memory_usage_totals",
        [
            {
                "org": ORG,
                "namespace": namespace,
                "memory_id": mid,
                "evidence_count": n,
                "last_recalled_at": datetime(1970, 1, 1),
                "bumped_at": at,
            }
        ],
    )


async def _fold(kept: KeptCH) -> None:
    usage_fold.reset_watermark()
    await usage_fold.run_pass(ch=kept)


async def _helped(kept: KeptCH, *sessions: str) -> dict[tuple[str, str], int]:
    """The score `memory.list` orders a reader's rows by: the reader reads the copies of
    `sessions`, under both names, and none other."""
    rows = await kept.query_all(
        f"SELECT namespace, session_id, {usage_score.helped_sql()} AS helped "
        "FROM loom.memory FINAL "
        f"{usage_counters.folded_join('agent = {agent:String}')} "
        "WHERE org = {org:String} AND namespace IN ({ns:String}, {shadow:String}) "
        "AND session_id IN {sessions:Array(String)}",
        {"org": ORG, "ns": NS, "shadow": SHADOW, "agent": "x", "sessions": list(sessions)},
    )
    return {(r["namespace"], r["session_id"]): int(r["helped"]) for r in rows}


async def test_a_hidden_copys_fold_never_changes_the_visible_copys_score(kept: KeptCH) -> None:
    """The reader reads the copy in s1 under the namespace and the person's kept version of
    it in the shadow, which holds the same id. Fails when the copy in s2, folded later
    under the same agent, user and key, takes the s1 copy's score away (`(a, s1): 1`), or
    when the kept version takes no fold of its own (`(a~derived, s1): 1`)."""
    await _evidence(kept, NS, A, 2, FIRST)
    await _evidence(kept, SHADOW, A, 4, FIRST)
    await _fold(kept)
    own = {(NS, "s1"): 1 + 2, (SHADOW, "s1"): 1 + 4}
    assert await _helped(kept, "s1") == own
    # The hidden copies are used and folded after the reader's.
    await _evidence(kept, NS, B, 5, LATER)
    await _evidence(kept, SHADOW, C, 7, LATER)
    await _fold(kept)
    assert await _helped(kept, "s1") == own


async def test_each_reader_takes_the_folds_of_the_rows_it_reads(kept: KeptCH) -> None:
    """Another reader reads the shadow's copy in s3 and the namespace's in s2. Fails when a
    row of the shadow takes no fold (`(a~derived, s3): 1`), or a row takes the fold of a
    copy of its key the reader does not read."""
    await _evidence(kept, NS, A, 2, FIRST)
    await _evidence(kept, SHADOW, A, 4, FIRST)
    await _evidence(kept, NS, B, 5, LATER)
    await _evidence(kept, SHADOW, C, 7, LATER)
    await _fold(kept)
    assert await _helped(kept, "s2", "s3") == {(NS, "s2"): 1 + 5, (SHADOW, "s3"): 1 + 7}
    assert await _helped(kept, "s1") == {(NS, "s1"): 1 + 2, (SHADOW, "s1"): 1 + 4}


async def test_the_migration_copies_each_identitys_newest_named_row(tmp_path: Path) -> None:
    """The old table holds one row per identity, the values of the memory folded last. The
    new table takes that row under its memory, at its version; an older row of the identity
    and a row that names no memory are not copied, and an identity whose newest row names
    no memory gets none, not an older row that names one. Fails when B's older score, which
    a later fold of the identity replaced, the zero id's row, or `k3`'s older row comes
    over."""
    zero = "00000000-0000-0000-0000-000000000000"
    kept = KeptCH(tmp_path, ddl("memory_reinforcement"))
    old = [
        (NS, "k", B, 50, 1),
        (NS, "k", A, 3, 2),
        (SHADOW, "k", C, 8, 3),
        (NS, "k2", zero, 9, 4),
        (NS, "k3", B, 20, 5),
    ]
    # A later fold's row is a part of its own, so the older row stands until a merge.
    for batch in (old, [(NS, "k3", zero, 7, 6)]):
        await kept.insert(
            "loom.memory_reinforcement",
            [
                {
                    "org": ORG,
                    "namespace": ns,
                    "agent": "x",
                    "user_id": "-",
                    "memory_key": key,
                    "memory_id": mid,
                    "reinforcement_count": score,
                    "last_reinforced_at": datetime(2026, 1, version),
                    "version": version,
                }
                for ns, key, mid, score, version in batch
            ],
        )
    for statement in migration("550_memory_folds.sql"):
        await kept.execute(statement)
    rows = await kept.query_all(
        "SELECT namespace, memory_key, toString(memory_id) AS mid, reinforcement_count, "
        "last_reinforced_at, version FROM loom.memory_folds FINAL ORDER BY namespace"
    )
    assert [
        (
            r["namespace"],
            r["memory_key"],
            r["mid"],
            int(r["reinforcement_count"]),
            r["last_reinforced_at"],
            int(r["version"]),
        )
        for r in rows
    ] == [
        (NS, "k", A, 3, datetime(2026, 1, 2), 2),
        (SHADOW, "k", C, 8, datetime(2026, 1, 3), 3),
    ]


async def test_a_rerun_of_the_migration_leaves_a_later_fold_standing(tmp_path: Path) -> None:
    """The migration runs again on a table this build has folded into since. Fails when the
    rerun's copy, at the old row's version, replaces the newer row of the same memory, or
    adds a second row of it."""
    kept = KeptCH(tmp_path, ddl("memory_reinforcement"))
    await kept.insert(
        "loom.memory_reinforcement",
        [
            {
                "org": ORG,
                "namespace": NS,
                "agent": "x",
                "user_id": "-",
                "memory_key": "k",
                "memory_id": A,
                "reinforcement_count": 3,
                "last_reinforced_at": datetime(2026, 1, 2),
                "version": 2,
            }
        ],
    )
    statements = migration("550_memory_folds.sql")
    for statement in statements:
        await kept.execute(statement)
    await kept.insert(
        "loom.memory_folds",
        [
            {
                "org": ORG,
                "namespace": NS,
                "agent": "x",
                "user_id": "-",
                "memory_key": "k",
                "memory_id": A,
                "reinforcement_count": 9,
                "last_reinforced_at": datetime(2026, 1, 5),
                "version": 5,
            }
        ],
    )
    for statement in statements:
        await kept.execute(statement)
    rows = await kept.query_all(
        "SELECT toString(memory_id) AS mid, reinforcement_count, version "
        "FROM loom.memory_folds FINAL"
    )
    assert [(r["mid"], int(r["reinforcement_count"]), int(r["version"])) for r in rows] == [
        (A, 9, 5)
    ]


async def test_the_fold_folds_every_memory_again_once_the_fleet_runs_the_gate(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy gave each identity one memory's row. Once every live process runs the
    gate migration, the first pass starts from the start of the totals, whatever the
    earlier build's cursor says, and writes every memory its own row. Fails when the s2
    copy, folded by the earlier build into the old table alone, has no row of its own."""
    from server.workers import pass_context

    async def fleet_at(_ch: Any, migration: int) -> bool:
        return migration <= usage_score.FOLD_MIGRATION

    monkeypatch.setattr(usage_fold, "fleet_at", fleet_at)
    await _evidence(kept, NS, A, 2, FIRST)
    await _evidence(kept, NS, B, 5, FIRST)
    # The earlier build's cursor is past every total, with its own mark.
    earlier = f'["{LATER.isoformat()}", "", "", "", "helped-1"]'
    ctx = pass_context.begin("usage_fold", resume_cursor=earlier)
    try:
        usage_fold.reset_watermark()
        assert (await usage_fold.run_pass(ch=kept)).folded == 2
        saved = ctx.cursor
    finally:
        pass_context.clear()
    assert saved.endswith(f'"{usage_score.FOLD_MARK}"]')
    assert await _helped(kept, "s1", "s2") == {
        (NS, "s1"): 1 + 2,
        (NS, "s2"): 1 + 5,
        (SHADOW, "s1"): 1,
    }


async def test_an_erasure_deletes_the_rows_of_its_scope(tmp_path: Path) -> None:
    """A user's erasure deletes that user's rows under every name, a namespace's erasure
    every row of its names, and the census counts the table for both sagas. Fails while
    no step deletes from the table: its rows name the user's keys."""
    from server.erasure.app import saga_steps
    from server.erasure.store import census
    from server.erasure.store import steps_memory as memory_steps
    from server.memory.app.reinforcement import build_reinforcement_row

    kept = KeptCH(tmp_path, ddl("memory_reinforcement"), *migration("550_memory_folds.sql"))
    rows = [(NS, "u1", A), (SHADOW, "u1", C), (NS, "u2", B), ("other", "u1", A)]
    await kept.insert(
        "loom.memory_folds",
        [
            build_reinforcement_row(
                org=ORG, namespace=ns, agent="x", user_id=user, memory_key="k", memory_id=mid
            )
            for ns, user, mid in rows
        ],
    )

    async def left() -> list[tuple[str, str]]:
        found = await kept.query_all(
            "SELECT namespace, user_id FROM loom.memory_folds ORDER BY namespace, user_id"
        )
        return [(r["namespace"], r["user_id"]) for r in found]

    assert await memory_steps.delete_memory_folds_by_user(ORG, "u1", ch=kept) == 3  # type: ignore[arg-type]
    assert await left() == [(NS, "u2")]
    assert await memory_steps.delete_memory_folds_by_namespace(ORG, [NS, SHADOW], ch=kept) == 1  # type: ignore[arg-type]
    assert await left() == []
    [row] = [s for s in census._CENSUS if s.table == "loom.memory_folds"]
    assert (row.ns_step, row.user_step) == ("memory_folds.delete", "memory_folds.delete")
    assert "memory_folds.delete" in [name for name, _ in saga_steps.USER_STEPS]
    assert "memory_folds.delete" in [name for name, _ in saga_steps.NAMESPACE_STEPS]


async def _left_by_an_earlier_erasure(tmp_path: Path) -> KeptCH:
    """The tables the re-verify reads, after an erasure run by a build that does not know
    the folded rows: A was written again after the census, C and B went with the erasure,
    and another namespace holds a row of B too."""
    from server.memory.app.reinforcement import build_reinforcement_row

    links = ("entity_triple_rows", "entity_edge_rows", "entity_type_rows", "memory_event_refs")
    kept = KeptCH(
        tmp_path,
        ddl("memory"),
        *(ddl(table) for table in links),
        ddl("memory_reinforcement"),
        *migration("550_memory_folds.sql"),
    )
    await kept.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"memory_id, value, version, updated_at) VALUES ('{ORG}', '{NS}', 'x', 'u1', '-', "
        f"'k', '{A}', 'v', 2, '{LATER:%Y-%m-%d %H:%M:%S}')"
    )
    rows = [(NS, "u1", A), (SHADOW, "u1", C), (NS, "u2", B), ("other", "u2", B)]
    await kept.insert(
        "loom.memory_folds",
        [
            build_reinforcement_row(
                org=ORG, namespace=ns, agent="x", user_id=user, memory_key="k", memory_id=mid
            )
            for ns, user, mid in rows
        ],
    )
    return kept


async def _folds_left(kept: KeptCH) -> list[tuple[str, str, str]]:
    found = await kept.query_all(
        "SELECT namespace, user_id, toString(memory_id) AS mid FROM loom.memory_folds "
        "ORDER BY namespace, user_id"
    )
    return [(r["namespace"], r["user_id"], r["mid"]) for r in found]


async def test_the_re_verify_deletes_the_rows_an_earlier_builds_erasure_left(
    tmp_path: Path,
) -> None:
    """A user's erasure run by a build that does not know the table deleted the user's
    memories and left their folded rows. The re-verify of that saga deletes the rows whose
    memory has no live row, and keeps the row of a memory written since the census and
    another user's. Fails while the re-verify does not check the table."""
    from server.erasure.store import steps_graph

    kept = await _left_by_an_earlier_erasure(tmp_path)
    deleted = await steps_graph.delete_orphan_row_links(
        ORG,
        "user",
        "u1",
        verified_at=FIRST.replace(tzinfo=None),
        ch=kept,  # type: ignore[arg-type]
    )
    assert deleted == 1
    assert await _folds_left(kept) == [(NS, "u1", A), (NS, "u2", B), ("other", "u2", B)]


async def test_the_re_verify_of_a_namespace_deletes_the_rows_under_its_names(
    tmp_path: Path,
) -> None:
    """A namespace's erasure run by such a build, over the namespace and its shadow. Fails
    when the re-verify leaves a row of either name whose memory has no live row, or deletes
    the row of a memory written since the census or another namespace's row."""
    from server.erasure.store import steps_graph

    kept = await _left_by_an_earlier_erasure(tmp_path)
    deleted = await steps_graph.delete_orphan_row_links(
        ORG,
        "namespace",
        [NS, SHADOW],
        verified_at=FIRST.replace(tzinfo=None),
        ch=kept,  # type: ignore[arg-type]
    )
    assert deleted == 2
    assert await _folds_left(kept) == [(NS, "u1", A), ("other", "u2", B)]
