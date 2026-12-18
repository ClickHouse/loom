"""Each author's row of an operator edge, as real SQL on clickhouse-local: the rows of two
authors survive a merge side by side, every read answers an edge once, live while any
author's row is, and `other_authors` counts the live rows of the caller's namespace only.
The migration that adds `author` to the sort key first tombstones, on the old key, each
author's link that a removal under that key retracted, and a rerun writes nothing."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.memory.domain.upstream import WATCHED
from server.memory.store import operator_edges
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, migration

pytestmark = [
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
    pytest.mark.upstream_edges,
]

# A link, a removal and a re-link in three months: rows a merge never replaced.
OCT, NOV, DEC = datetime(2026, 10, 1, 10), datetime(2026, 11, 1, 10), datetime(2026, 12, 1, 10)
MIGRATION = "272_operator_edges_author_key.sql"
AUTHOR_KEY = "ORDER BY (org, namespace, from_key, to_key, relation, author)"
OLD_KEY = "ORDER BY (org, namespace, from_key, to_key, relation)"


def edge(
    from_key: str,
    to_key: str,
    author: str,
    at: datetime,
    *,
    gone: bool = False,
    relation: str = "depends_on",
    **over: Any,
) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "team",
        "from_key": from_key,
        "to_key": to_key,
        "relation": relation,
        "label": "",
        "explanation": f"{author} wrote it",
        "evidence": [],
        "confidence": 1.0,
        "weight": 1.0,
        "author": author,
        "run_id": "-",
        "created_at": at,
        "tombstoned_at": at if gone else None,
        "declared_at": at,
    } | over


@pytest.fixture
def local(tmp_path: Path) -> KeptCH:
    return KeptCH(tmp_path, ddl("operator_edges"))


async def _rows(ch: KeptCH) -> list[tuple[str, str, str, datetime, bool]]:
    found = await ch.query_all(
        "SELECT from_key, to_key, author, created_at, tombstoned_at FROM loom.operator_edges "
        "ORDER BY from_key, to_key, author, created_at"
    )
    return [
        (r["from_key"], r["to_key"], r["author"], r["created_at"], r["tombstoned_at"] is not None)
        for r in found
    ]


async def test_two_authors_rows_of_an_edge_survive_a_merge(local: KeptCH) -> None:
    await local.insert(
        "loom.operator_edges", [edge("a", "b", "ana", OCT), edge("a", "b", "bo", OCT)]
    )
    await local.execute("OPTIMIZE TABLE loom.operator_edges FINAL")
    found = await local.query_all("SELECT author FROM loom.operator_edges ORDER BY author")
    assert [r["author"] for r in found] == ["ana", "bo"]


async def test_reads_answer_an_edge_once_while_any_authors_row_is_live(local: KeptCH) -> None:
    await local.insert(
        "loom.operator_edges",
        [
            # held by two authors
            edge("a", "b", "ana", OCT),
            edge("a", "b", "bo", NOV),
            # one author removed theirs, the other's stands
            edge("a", "c", "ana", OCT),
            edge("a", "c", "bo", OCT),
            edge("a", "c", "bo", NOV, gone=True),
            # every author removed theirs
            edge("a", "d", "ana", OCT, gone=True),
            edge("a", "d", "bo", NOV, gone=True),
        ],
    )
    live = await operator_edges.list_live("o", "team", limit=10, ch=local)
    assert [(r["to_key"], r["explanation"]) for r in live] == [
        ("b", "bo wrote it"),
        ("c", "ana wrote it"),
    ]
    # The cursor is the edge: a page of one goes on with the next edge.
    (first,) = await operator_edges.list_live("o", "team", limit=1, ch=local)
    after = (first["from_key"], first["to_key"], first["relation"])
    rest = await operator_edges.list_live("o", "team", limit=10, after=after, ch=local)
    assert [r["to_key"] for r in rest] == ["c"]

    counted = await operator_edges.counted_edges("o", "team", ["a"], ch=local)
    assert sorted((e.to_key, e.author) for e in counted) == [("b", "bo"), ("c", "ana")]
    into = await operator_edges.edges_into("o", "team", ["b", "c", "d"], ch=local)
    assert sorted(e.to_key for e in into) == ["b", "c"]
    read = await operator_edges.chain_edges("o", "team", ["a"], {"none"}, {"none"}, ch=local)
    assert sorted(e.to_key for _, e in read.edges) == ["b", "c"] and not read.cut
    rows = await operator_edges.edge_rows_out("o", "team", ["a"], relations=WATCHED, ch=local)
    assert sorted((r["to_key"], r["tombstoned_at"] is None) for r in rows) == [
        ("b", True),
        ("c", True),
        ("d", False),
    ]
    found = await operator_edges.live_between(
        "o", "team", [("a", "b", "depends_on"), ("a", "c", "depends_on")], ch=local
    )
    assert sorted(r["to_key"] for r in found) == ["b", "c"]


async def test_a_page_of_one_reads_every_authors_row(
    local: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(operator_edges, "EDGE_PAGE", 1)
    await local.insert(
        "loom.operator_edges",
        [edge("exp", "hyp", a, OCT, relation="refutes") for a in ("ana", "bo", "cy")],
    )
    rows = await operator_edges.author_rows_out(
        "o", "team", ["exp"], relations={"refutes"}, ch=local
    )
    assert [r["author"] for r in rows] == ["ana", "bo", "cy"]
    (edge_into,) = await operator_edges.evidence_into("o", "team", ["hyp"], ch=local)
    assert edge_into.author == "cy"


async def test_other_authors_counts_the_live_rows_of_the_namespace_only(local: KeptCH) -> None:
    await local.insert(
        "loom.operator_edges",
        [
            edge("a", "b", "ana", OCT),
            edge("a", "b", "bo", OCT),
            edge("a", "b", "cy", NOV, gone=True),
            edge("a", "b", "dee", OCT, namespace="other"),
        ],
    )
    count = operator_edges.other_authors
    assert await count("o", "team", "a", "b", "depends_on", "ana", ch=local) == 1
    assert await count("o", "team", "a", "b", "depends_on", "cy", ch=local) == 2
    assert await count("o", "other", "a", "b", "depends_on", "dee", ch=local) == 0


def _data_step() -> str:
    first, target = migration(MIGRATION)
    assert first.lstrip().startswith("INSERT INTO loom.operator_edges") and AUTHOR_KEY in target
    return first


SEEDED = [
    # one author linked, another removed it: removed
    edge("k1", "k2", "ana", OCT),
    edge("k1", "k2", "bo", NOV, gone=True),
    # removed by another, then linked again: live on the re-link alone
    edge("k3", "k4", "ana", OCT),
    edge("k3", "k4", "bo", NOV, gone=True),
    edge("k3", "k4", "bo", DEC),
    # never removed
    edge("k5", "k6", "ana", OCT),
    # removed by its own author
    edge("k7", "k8", "ana", OCT),
    edge("k7", "k8", "ana", NOV, gone=True),
]

# The rows the data step adds: each author's link older than its edge's newest removal,
# tombstoned at that removal's time.
ADDED = [("k1", "k2", "ana", NOV, True), ("k3", "k4", "ana", NOV, True)]
_ALL = "SELECT * FROM loom.operator_edges"


async def test_the_data_step_keeps_each_removal_made_under_the_old_key(tmp_path: Path) -> None:
    # It runs on the old key where the rows are copied: before the copy, and on the old
    # table after the swap for the rows written during the copy.
    old = KeptCH(tmp_path / "old", ddl("operator_edges").replace(AUTHOR_KEY, OLD_KEY))
    await old.insert("loom.operator_edges", SEEDED)
    before = await _rows(old)
    await old.execute(_data_step())
    after = await _rows(old)
    assert sorted(set(after) - set(before)) == ADDED and len(after) == len(before) + len(ADDED)
    await old.execute(_data_step())
    assert await _rows(old) == after

    # The rows as the new key holds them: the edges the old key read as live, and no other.
    rebuilt = KeptCH(tmp_path / "rebuilt", ddl("operator_edges"))
    await rebuilt.insert("loom.operator_edges", await old.query_all(_ALL))
    live = await operator_edges.list_live("o", "team", limit=10, ch=rebuilt)
    assert [(r["from_key"], r["to_key"]) for r in live] == [("k3", "k4"), ("k5", "k6")]

    # A removal written during the copy, under the old key, retracts every author's link
    # once the step runs on the old table again and what it wrote is copied.
    await old.insert("loom.operator_edges", [edge("k5", "k6", "bo", DEC, gone=True)])
    await old.execute(_data_step())
    await rebuilt.insert("loom.operator_edges", await old.query_all(_ALL))
    live = await operator_edges.list_live("o", "team", limit=10, ch=rebuilt)
    assert [(r["from_key"], r["to_key"]) for r in live] == [("k3", "k4")]
