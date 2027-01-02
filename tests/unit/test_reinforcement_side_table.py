"""The usage fold's reinforcement lives in
loom.memory_folds and the fact leg reads it after its fetch.

The builder mirrors every column of the table (the RMT rule), the
Python boost is the SQL rank term, the post-fetch fold re-scores only the
rows that have a fold row and only within the fetched shortlist, and the
leg fails open when the table cannot be read.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory.app import reinforcement as R
from server.memory.app.retrieval import vector_search
from server.memory.store.reads import Hold, hold_key
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.schema_ddl import column_names
from tests.unit.test_memory_search_service import StubCH, _q

MID = "6b47c9b7-0000-0000-0000-000000000001"


def _ddl_columns() -> list[str]:
    return column_names("memory_folds", materialized=False)


def test_builder_mirrors_every_column_of_the_table() -> None:
    assert set(R.REINFORCEMENT_PERSISTED_COLS) == set(_ddl_columns())
    row = R.build_reinforcement_row(
        org="o", namespace="n", agent="a", memory_key="k", reinforcement_count=5
    )
    assert set(row) == set(_ddl_columns())
    assert row["user_id"] == "-" and row["reinforcement_count"] == 5
    assert (
        isinstance(row["last_reinforced_at"], datetime) and row["last_reinforced_at"].tzinfo is None
    )
    assert row["version"] > 0
    with pytest.raises(ValueError):
        R.build_reinforcement_row(memory_key="k", reinforcment_count=1)  # typo'd column


def test_lookup_statement_is_a_keyed_group_by_per_memory() -> None:
    sql = R.reinforcement_lookup_sql()
    assert f"FROM {R.TABLE}" in sql
    for fragment in (
        "org = {org:String}",
        "(namespace, agent, user_id, memory_key)",
        "IN {idents:Array(Tuple(String, String, String, String))}",
        "toString(memory_id) AS mid",
        "argMax(reinforcement_count, version)",
        "argMax(last_reinforced_at, version)",
        "GROUP BY namespace, agent, user_id, memory_key, memory_id",
    ):
        assert fragment in sql
    assert "FINAL" not in sql  # argMax by version is the collapse


def test_the_read_by_memory_binds_the_whole_key() -> None:
    """Fails when the read of a caller that knows each memory binds less than the whole
    key: another copy's rows of the identity would then be read."""
    sql = R.folds_by_memory_sql()
    assert f"FROM {R.TABLE}" in sql and "FINAL" not in sql
    assert "(namespace, agent, user_id, memory_key, memory_id)" in sql
    assert "IN {keys:Array(Tuple(String, String, String, String, UUID))}" in sql
    assert "GROUP BY namespace, agent, user_id, memory_key, memory_id" in sql


@pytest.mark.asyncio
async def test_the_fetch_by_memory_sends_each_key_once() -> None:
    """Fails when a key is sent twice or one with no key or no memory is sent, or when
    nothing asked still sends a statement."""
    ch = StubCH()
    t = datetime(2026, 9, 1, 12, 0, 0)
    ch.query_all_returns.append(
        [
            {
                "namespace": "n~derived",
                "agent": "bot",
                "user_id": "-",
                "memory_key": "k",
                "mid": MID,
                "reinforcement_count": 4,
                "last_reinforced_at": t,
            }
        ]
    )
    own = ("n~derived", "bot", "-", "k", MID)
    asked = [own, own, ("n", "bot", "-", "", MID), ("n", "bot", "-", "k", "")]
    assert await R.fetch_folds(ch, org="o", keys=asked) == {own: R.Folded(4, t)}
    _, params = ch.query_all_calls[0]
    assert params == {"org": "o", "keys": [own]}
    calls = len(ch.query_all_calls)
    assert await R.fetch_folds(ch, org="o", keys=[]) == {}
    assert len(ch.query_all_calls) == calls


@pytest.mark.asyncio
async def test_fetch_dedups_identities_and_maps_by_memory() -> None:
    ch = StubCH()
    t = datetime(2026, 9, 1, 12, 0, 0)
    ch.query_all_returns.append(
        [
            {
                "namespace": "n",
                "agent": "bot",
                "user_id": "-",
                "memory_key": "k",
                "mid": MID,
                "reinforcement_count": 9,
                "last_reinforced_at": t,
            },
            {
                "namespace": "n",
                "agent": "bot",
                "user_id": "-",
                "memory_key": "z",
                "mid": MID,
                "reinforcement_count": 2,
                "last_reinforced_at": "not a datetime",
            },
        ]
    )
    asked = [
        ("n", "bot", "-", "k"),
        ("n", "bot", "-", "k"),
        ("n", "bot", "-", ""),
        ("n~derived", "bot", "-", "z"),
    ]
    out = await R.fetch_reinforcement(ch, org="o", idents=asked)
    assert out == {("n", "bot", "-", "k", MID): R.Folded(9, t)}
    _, params = ch.query_all_calls[0]
    assert params == {
        "org": "o",
        "idents": [("n", "bot", "-", "k"), ("n~derived", "bot", "-", "z")],
    }
    calls = len(ch.query_all_calls)
    # nothing asked, or an identity with no name or no key, sends no statement
    assert await R.fetch_reinforcement(ch, org="o", idents=[]) == {}
    assert await R.fetch_reinforcement(ch, org="o", idents=[("", "bot", "-", "k")]) == {}
    assert len(ch.query_all_calls) == calls


def _row(
    key: str, *, base: int = 1, rank: float = 0.8, sql_boost: float = 0.0, agent: str = "bot"
) -> dict[str, Any]:
    return {
        "namespace": "n",
        "memory_key": key,
        "agent": agent,
        "user_id": "-",
        "session_id": "-",
        "rank_score": rank,
        "reinforcement_sql": sql_boost,
        "reinforcement_base": base,
        "last_reinforced_base": datetime(2026, 9, 1),
        "created_at": "2026-08-01 00:00:00",
    }


def test_apply_takes_the_greater_of_the_fold_and_the_write_time_base() -> None:
    now = datetime(2026, 9, 14)
    rows = [_row("a", base=1), _row("b", base=1), _row("c", base=50, sql_boost=0.2)]
    folded = {
        ("n", "bot", "-", "a", MID): R.Folded(6, datetime(2026, 9, 10)),
        # below the write-time base: base wins
        ("n", "bot", "-", "c", MID): R.Folded(3, datetime(2026, 8, 1)),
        ("n", "other", "-", "b", MID): R.Folded(9, now),  # a different agent's row: not this one
    }
    holds = {hold_key(r): Hold(pinned=False, held=False, memory_id=MID) for r in rows}
    n = R.apply_folded_reinforcement(
        rows, folded, weight=0.15, half_life_days=90.0, holds=holds, now=now
    )
    # c (count 50) leads, a (count 6) next, b (count 1, never reinforced) is the pool's zero
    assert (
        rows[2]["reinforcement_sql"] > rows[0]["reinforcement_sql"] > rows[1]["reinforcement_sql"]
    )
    assert abs(sum(r["reinforcement_sql"] for r in rows)) < 1e-9
    assert rows[2]["rank_score"] == pytest.approx(0.8 - 0.2 + rows[2]["reinforcement_sql"])
    assert n == 3
    assert (
        R.apply_folded_reinforcement(rows, folded, weight=0.0, half_life_days=90.0, holds=holds)
        == 0
    )


def _fact_hit(key: str, rank: float) -> dict[str, Any]:
    return {
        "namespace": "ns",
        "memory_key": key,
        "memory_type": "preference",
        "content_excerpt": key,
        "distance": 0.2,
        "rank_score": rank,
        "agent": "bot",
        "user_id": "-",
        "reinforcement_sql": 0.0,
        "reinforcement_base": 1,
        "last_reinforced_base": datetime(2026, 9, 1),
        "created_at": "2026-08-01 00:00:00",
    }


@pytest.fixture(autouse=True)
def _codes_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "vector_search_quantized_codes", False)


@pytest.mark.asyncio
async def test_fact_leg_selects_the_fold_identity_and_reads_the_side_table_after_the_fetch() -> (
    None
):
    ch = StubCH()
    ch.query_all_returns.append([_fact_hit("a", 0.8), _fact_hit("b", 0.7)])
    ch.query_all_returns.append(
        [  # the keyed read: b was folded to 6
            {
                "namespace": "ns",
                "agent": "bot",
                "user_id": "-",
                "memory_key": "b",
                "mid": MID,
                "reinforcement_count": 6,
                "last_reinforced_at": datetime.now(UTC).replace(tzinfo=None),
            },
        ]
    )
    ch.query_all_returns.append(
        [  # the holds read: b holds the memory the fold was written for
            {
                "namespace": "ns",
                "agent": "bot",
                "user_id": "-",
                "session_id": "",
                "memory_key": "b",
                "hold": (False, False),
                "mid": MID,
            },
        ]
    )
    out = await vector_search(
        _q(
            search_mode="temporal",
            reinforcement_weight=0.15,
            execution_planes=["fact", "temporal"],
            key_axis=False,
        ),
        ch=ch,
    )
    fact_sql, _ = ch.query_all_calls[0]
    for col in (
        "e.agent AS agent",
        "e.user_id AS user_id",
        "e.reinforcement_count AS reinforcement_base",
        "e.last_reinforced_at AS last_reinforced_base",
    ):
        assert col in fact_sql
    side_sql, side_params = ch.query_all_calls[1]
    assert f"FROM {R.TABLE}" in side_sql
    # each row's identity under the namespace it is stored in
    assert side_params["idents"] == [("ns", "bot", "-", "a"), ("ns", "bot", "-", "b")]
    by_key = {h.memory_key: h for h in out}
    # pool_centred (the default): the folded row gains, the unfolded
    # row loses the same amount — the pool's net lift is zero.
    assert by_key["b"].rank_score > 0.7 and by_key["a"].rank_score < 0.8
    assert by_key["b"].score_components["reinforcement"] > 0.0
    assert by_key["a"].score_components["reinforcement"] < 0.0
    assert (
        abs(
            by_key["a"].score_components["reinforcement"]
            + by_key["b"].score_components["reinforcement"]
        )
        < 1e-9
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_row_takes_the_fold_of_the_namespace_it_is_stored_in() -> None:
    """A labelled row is stored in its target's derived shadow, and the fold writes its
    count under that name. A person's kept version there keeps the shared row's memory id,
    so the shadow's folded row of 50 names the same memory as the target's of 2. Each row
    takes the count written under the name it is stored in, though both share an agent, a
    user, a key and a memory id: the target row 2, the shadow row 50, and `other` its own
    10. The reader reads the shadow row's set, so the holds read names its memory. Fails
    when the shadow row takes the target's count or none, or the target row the shadow's."""
    from server.core.label_scope import LabelScope
    from server.memory.app.retrieval.search import _fold_reinforcement_into_rows

    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    shared, other = (f"6b47c9b7-0000-0000-0000-00000000001{i}" for i in range(2))

    def fold(namespace: str, key: str, n: int, memory_id: str) -> str:
        return (
            f"('o', '{namespace}', 'bot', '-', '{key}', {n}, '{now:%Y-%m-%d %H:%M:%S}', "
            f"'{memory_id}', 1)"
        )

    def stored(namespace: str, session: str, key: str, memory_id: str, label_set: int) -> str:
        return (
            f"('o', '{namespace}', 'bot', '-', '{session}', '{key}', '{memory_id}', 'v', 1, "
            f"{label_set})"
        )

    class _Typed(LocalCH):
        """clickhouse-local, its times read back as the server's client reads them."""

        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            rows = await super().query_all(sql, params, **kw)
            for r in rows:
                if isinstance(r.get("last_reinforced_at"), str):
                    r["last_reinforced_at"] = datetime.fromisoformat(r["last_reinforced_at"])
            return rows

    ch = _Typed(
        ddl("memory"),
        ddl("memory_folds"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"memory_id, value, version, label_set_id) VALUES {stored('n', 's1', 'k', shared, 0)}, "
        f"{stored('n~derived', 's2', 'k', shared, 12)}, "
        f"{stored('n', 's1', 'other', other, 0)}",
        "INSERT INTO loom.memory_folds (org, namespace, agent, user_id, memory_key, "
        "reinforcement_count, last_reinforced_at, memory_id, version) VALUES "
        f"{fold('n', 'k', 2, shared)}, {fold('n~derived', 'k', 50, shared)}, "
        f"{fold('n', 'other', 10, other)}",
    )
    rows = [
        {**_fact_hit("k", 0.5), "namespace": "n", "session_id": "s1"},
        {**_fact_hit("k", 0.5), "namespace": "n~derived", "session_id": "s2"},
        {**_fact_hit("other", 0.5), "namespace": "n", "session_id": "s1"},
    ]
    label = LabelScope(targets=("n",), org="o", shadows={"n~derived": (12,)})
    q = _q(org="o", namespace="n", reinforcement_weight=0.15, label=label)
    await _fold_reinforcement_into_rows(ch, q, rows)  # type: ignore[arg-type]
    on_target, on_shadow, on_other = (r["reinforcement_sql"] for r in rows)
    assert on_shadow > on_other > on_target


@pytest.mark.asyncio
async def test_fact_leg_skips_the_side_table_when_the_boost_is_off() -> None:
    ch = StubCH()
    ch.query_all_returns.append([_fact_hit("a", 0.8)])
    await vector_search(
        _q(
            search_mode="temporal",
            reinforcement_weight=0.0,
            execution_planes=["fact", "temporal"],
            key_axis=False,
        ),
        ch=ch,
    )
    assert not any(R.TABLE in sql for sql, _ in ch.query_all_calls)


@pytest.mark.asyncio
async def test_fact_leg_reads_the_shadows_folded_rows_for_a_pool_stored_there() -> None:
    """A row of the derived shadow takes the folded row written under the shadow's name for
    the memory it holds, so a pool stored there alone reads the table under that name, and
    under no other."""
    ch = StubCH()
    ch.query_all_returns.append([{**_fact_hit("a", 0.8), "namespace": "ns~derived"}])
    await vector_search(
        _q(
            search_mode="temporal",
            reinforcement_weight=0.15,
            execution_planes=["fact", "temporal"],
            key_axis=False,
        ),
        ch=ch,
    )
    folds = [params["idents"] for sql, params in ch.query_all_calls if R.TABLE in sql]
    assert folds == [[("ns~derived", "bot", "-", "a")]]


@pytest.mark.asyncio
async def test_fact_leg_fails_open_when_the_side_table_cannot_be_read() -> None:
    """A replica that cannot serve the side-table read keeps the SQL's write-time base."""

    class _Failing(StubCH):
        async def query_all(self, sql, params=None):
            if R.TABLE in sql:
                raise RuntimeError("Code: 159. DB::Exception: Timeout exceeded")
            return await super().query_all(sql, params)

    ch = _Failing()
    ch.query_all_returns.append([_fact_hit("a", 0.8)])
    out = await vector_search(
        _q(
            search_mode="temporal",
            reinforcement_weight=0.15,
            execution_planes=["fact", "temporal"],
            key_axis=False,
        ),
        ch=ch,
    )
    assert [h.rank_score for h in out] == [0.8]
