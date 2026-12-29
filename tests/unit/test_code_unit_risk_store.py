"""The weekly unit-risk leg's statements, on clickhouse-local: the newest rows of each path
with their churn and tested flag; the carry, which stamps the rows whose newest version was
computed after `since` and before `before` anew, one version above, every other column as
stored, and whose retry finds nothing left in the window; and the paths that hold a unit,
a live chunk under the model or a live function symbol."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

import pytest

from server.code.store.index import CodeRepo, build_row
from server.code.store.index.graph_stats import BuiltPath
from tests.unit import clickhouse_local

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

ORG, NS = "o", "n"


def _day(n: int) -> datetime:
    return datetime(2026, 9, 1 + n, 12, 0)


def _row(uid: str, path: str, day: int, version: int, *, ns: str = NS, **kw: Any) -> dict:
    return build_row(
        "code_unit_risk",
        org=ORG,
        namespace=ns,
        unit_id=uid,
        path=path,
        churn=kw.get("churn", 0),
        amp=kw.get("amp", 1),
        tested=kw.get("tested", 0),
        callees=kw.get("callees", "[]"),
        computed_at=_day(day),
        version=version,
    )


async def _final(ch: clickhouse_local.KeptCH) -> list[tuple[Any, ...]]:
    rows = await ch.query_all(
        """
        SELECT namespace, unit_id, churn, amp, tested, callees, computed_at, version
        FROM loom.code_unit_risk FINAL ORDER BY namespace, unit_id
        """
    )
    return [tuple(r.values()) for r in rows]


async def test_newest_rows_per_path_and_the_carry_of_a_window(tmp_path: Any) -> None:
    ch = clickhouse_local.KeptCH(tmp_path / "ch", clickhouse_local.ddl("code_unit_risk"))
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    hop = '[{"symbol":"z1"}]'
    await repo.insert_rows(
        "code_unit_risk",
        [
            _row("a1", "src/a.py", 0, 10, churn=3, tested=1),
            _row("a1", "src/a.py", 2, 20, churn=5, tested=1, amp=4, callees=hop),
            _row("a2", "src/a.py", 2, 20, churn=5, tested=1),
            _row("b1", "src/b.py", 1, 15),  # at `since`: not after it
            _row("d1", "src/d.py", 3, 12),  # in the window, but a newer version is not
            _row("d1", "src/d.py", 6, 25),
            _row("a1", "src/a.py", 2, 20, ns="other"),
        ],
    )
    assert await repo.unit_risk_paths(ORG, NS) == {
        "src/a.py": BuiltPath(_day(2), 5, True),
        "src/b.py": BuiltPath(_day(1), 0, False),
        "src/d.py": BuiltPath(_day(6), 0, False),
    }

    await repo.carry_unit_risk(ORG, NS, since=_day(1), before=_day(5), at=_day(9))
    carried = [
        (NS, "a1", 5, 4, 1, hop, _day(9), 21),
        (NS, "a2", 5, 1, 1, "[]", _day(9), 21),
        (NS, "b1", 0, 1, 0, "[]", _day(1), 15),
        (NS, "d1", 0, 1, 0, "[]", _day(6), 25),
        ("other", "a1", 0, 1, 0, "[]", _day(2), 20),
    ]
    assert await _final(ch) == carried
    assert (await repo.unit_risk_paths(ORG, NS))["src/a.py"] == BuiltPath(_day(9), 5, True)

    await repo.carry_unit_risk(ORG, NS, since=_day(1), before=_day(5), at=_day(10))
    assert await _final(ch) == carried


async def test_unit_paths_are_those_with_a_live_chunk_or_function(tmp_path: Any) -> None:
    ch = clickhouse_local.KeptCH(
        tmp_path / "ch",
        clickhouse_local.ddl_less_vector_codec("code_chunks"),
        clickhouse_local.ddl("code_symbols"),
    )
    repo = CodeRepo(ch)  # type: ignore[arg-type]

    def chunk(path: str, version: int, *, model: str = "m", **kw: Any) -> dict:
        return build_row(
            "code_chunks",
            org=ORG,
            namespace=NS,
            embedding_model=model,
            path=path,
            chunk_id=str(uuid.uuid5(uuid.NAMESPACE_URL, path)),
            version=version,
            **kw,
        )

    def symbol(path: str, kind: str, version: int, **kw: Any) -> dict:
        return build_row(
            "code_symbols",
            org=ORG,
            namespace=NS,
            tier="treesitter",
            qualified_name=f"q:{path}",
            symbol_id=f"s:{path}",
            path=path,
            kind=kind,
            version=version,
            **kw,
        )

    gone = datetime(2026, 9, 2)
    await repo.insert_rows(
        "code_chunks",
        [
            chunk("src/chunked.md", 1),
            chunk("src/other_model.md", 1, model="m2"),
            chunk("src/deleted.md", 1),
            chunk("src/deleted.md", 2, tombstoned_at=gone),
        ],
    )
    await repo.insert_rows(
        "code_symbols",
        [
            symbol("src/func.py", "function", 1),
            symbol("src/meth.py", "method", 1),
            symbol("src/class.py", "class", 1),
            symbol("src/dropped.py", "function", 1),
            symbol("src/dropped.py", "function", 2, tombstoned_at=gone),
        ],
    )
    paths = [
        "src/chunked.md",
        "src/other_model.md",
        "src/deleted.md",
        "src/func.py",
        "src/meth.py",
        "src/class.py",
        "src/dropped.py",
        "docs/notes.txt",
    ]
    assert await repo.unit_paths(ORG, NS, "m", paths) == {
        "src/chunked.md",
        "src/func.py",
        "src/meth.py",
    }
    assert await repo.unit_paths(ORG, NS, "m", []) == set()
