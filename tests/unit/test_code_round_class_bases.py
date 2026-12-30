"""A round reads its Python files' class hierarchies once per level for all of them, and
each file gets the rows its own read returns: the first 400 classes it names, the first
2000 rows of theirs in the statement's order."""

from __future__ import annotations

import asyncio
import hashlib
import types
from typing import Any

import pytest

from server.code.app.index import reconcile, round_reads
from server.code.app.index.ingest_edges import _py_class_bases
from server.code.app.index.round_reads import RoundReads
from server.code.domain.extract.name_scope import gate_name_table
from tests.unit.code_fixtures import repo_config

ORG, NS = "o", "n"
SOURCES = {
    "src/a.py": b"from pkg.base import Base\n\n\nclass A(Base):\n    pass\n",
    "src/b.py": (
        b"from pkg.base import Base\nfrom pkg.wide import Wide\n\n\nclass B(Base, Wide):\n"
        b"    pass\n"
    ),
}
# `Wide` names 450 classes: b.py's first level binds the first 400 of its 451
NAMES = {
    "Base": [("base", "pkg.base::Base", "class")],
    "Wide": [(f"w{k:03}", f"pkg.wide{k}::Wide", "class") for k in range(450)],
}


def _edge(frm: str, to: str, path: str, line: int, tier: str, confidence: float) -> dict[str, Any]:
    return {
        "tier": tier,
        "edge_kind": "inherits",
        "from_symbol_id": frm,
        "to_symbol_id": to,
        "path": path,
        "line": line,
        "from_qualified_name": f"pkg.{frm}::{frm.title()}",
        "to_qualified_name": f"pkg.{to}::{to.title()}",
        "confidence": confidence,
    }


def _edges() -> list[dict[str, Any]]:
    rows = [
        _edge("base", "root", "pkg/base.py", 3, "treesitter", 1.0),
        _edge("root", "obj", "pkg/root.py", 1, "scip", 1.0),
    ]
    # six bases each, across both tiers and three confidences: b.py's first level
    # matches 1 + 399 * 6 rows, so its own read is cut at 2000
    for k in range(450):
        for j in range(6):
            tier = "scip" if j % 3 == 0 else "treesitter"
            rows.append(_edge(f"w{k:03}", f"wb{j}", f"pkg/wide{k}.py", 9 - j, tier, 1 - j % 3 / 5))
    rows += [_edge(f"wb{j}", "root", "pkg/wb.py", j, "treesitter", 0.8) for j in range(6)]
    return rows


class _Repo:
    """`edges_for_symbols` as the statement answers it: live `inherits` rows from the
    first 500 ids, compiler tier first, then by confidence, path, line, the two names
    and the two ids, cut to `limit`."""

    def __init__(self) -> None:
        self.edges = _edges()
        self.reads: list[tuple[int, int]] = []  # (classes bound, rows returned)

    async def name_candidate_views(self, org: str, ns: str, names: list[str]) -> Any:
        return {n: list(NAMES[n]) for n in names if n in NAMES}, {}

    async def edges_for_symbols(
        self, org: str, ns: str, ids: list[str], *, direction: str, edge_kinds: Any, limit: int
    ) -> list[dict[str, Any]]:
        assert direction == "callees" and edge_kinds == ["inherits"]
        wanted = set(ids[:500])
        rows = [dict(r) for r in self.edges if r["from_symbol_id"] in wanted]
        rows.sort(
            key=lambda r: (
                -{"treesitter": 1, "scip": 2}[r["tier"]],
                -r["confidence"],
                r["path"],
                r["line"],
                r["to_qualified_name"],
                r["from_qualified_name"],
                r["to_symbol_id"],
                r["from_symbol_id"],
            )
        )
        self.reads.append((len(wanted), min(len(rows), limit)))
        return rows[:limit]

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.edges += [r for r in rows if table == "code_edges"]


async def _bases(repo: Any, pf: Any) -> dict[str, list[str]]:
    return await _py_class_bases(
        repo, ORG, NS, pf, gate_name_table(NAMES, "python"), edges_only=False
    )


async def _round() -> tuple[_Repo, RoundReads]:
    store = _Repo()
    reads = RoundReads(store, ORG, NS)
    await reads.prefetch(dict(SOURCES))
    return store, reads


def test_a_round_reads_each_level_once_and_each_file_gets_its_own_rows() -> None:
    async def go() -> None:
        store, reads = await _round()
        assert store.reads == [(400, 2395), (7, 7), (1, 0)]
        for path in SOURCES:
            pf = reads.parsed[path][0]
            alone = _Repo()
            assert await _bases(reads, pf) == await _bases(alone, pf)
            assert len(alone.reads) == 3
        assert len(store.reads) == 3
        # b.py's own first read binds 400 of its 451 classes and is cut at 2000 rows
        assert alone.reads[0] == (400, 2000)

    asyncio.run(go())


def test_an_inherits_row_the_round_writes_sends_its_class_to_the_store() -> None:
    async def go() -> None:
        store, reads = await _round()
        new = _edge("base", "mixin", "pkg/base.py", 4, "treesitter", 1.0)
        await reads.insert_rows("code_edges", [new])
        pf = reads.parsed["src/a.py"][0]
        alone = _Repo()
        alone.edges.append(new)
        got = await _bases(reads, pf)
        assert got == await _bases(alone, pf)
        assert "pkg.mixin::Mixin" in got["pkg.base::Base"]
        assert len(store.reads) == 5  # base and mixin read again, after the write

    asyncio.run(go())


def test_a_read_that_reaches_its_limit_leaves_its_classes_to_each_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(round_reads, "BASE_ROWS_PER_CLASS", 1)

    async def go() -> None:
        store, reads = await _round()
        assert store.reads == [(400, 400)]  # it may have been cut: nothing kept
        for path in SOURCES:
            pf = reads.parsed[path][0]
            assert await _bases(reads, pf) == await _bases(_Repo(), pf)
        assert len(store.reads) > 1

    asyncio.run(go())


class _DownRepo(_Repo):
    """A store whose first read fails."""

    def __init__(self) -> None:
        super().__init__()
        self.down = True

    async def edges_for_symbols(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
        if self.down:
            self.down = False
            raise ConnectionError("store unavailable")
        return await super().edges_for_symbols(*a, **k)


def test_a_read_that_fails_leaves_its_classes_to_each_file() -> None:
    async def go() -> None:
        store = _DownRepo()
        reads = RoundReads(store, ORG, NS)
        await reads.prefetch(dict(SOURCES))
        assert store.reads == []  # the first level's read failed: no level after it
        for path in SOURCES:
            pf = reads.parsed[path][0]
            assert await _bases(reads, pf) == await _bases(_Repo(), pf)
        assert len(store.reads) == 6  # three a file, as without the round

    asyncio.run(go())


class _HealRepo(_Repo):
    async def set_state(self, *a: Any, **k: Any) -> None:
        return None

    async def repair_clock(self) -> int:
        return 1

    async def set_repair_done(self, *a: Any, **k: Any) -> None:
        return None


@pytest.mark.parametrize(
    ("stages", "reads"), [(None, 3), (frozenset({"edge"}), 3), (frozenset({"guard"}), 0)]
)
def test_a_heal_reads_hierarchies_only_when_its_files_run_the_edge_stage(
    stages: frozenset[str] | None, reads: int
) -> None:
    """A heal scoped to stages without `edge` runs no edge stage on a file whose recorded
    content hash it matches, so its rounds read no hierarchy."""

    async def ingest_file(reads: Any, org: str, ns: str, *, path: str, **kw: Any) -> Any:
        return types.SimpleNamespace(chunks_new=0, chunks_moved=0, symbols_moved=0)

    async def show_file(git_dir: str, head: str, path: str, max_bytes: int = 0) -> bytes:
        return SOURCES.get(path, b"")

    async def go() -> None:
        store = _HealRepo()
        await reconcile.heal(
            store,
            repo_config(org=ORG, namespace=NS, git_dir="/x"),
            "h" * 40,
            list(SOURCES),
            embedder=types.SimpleNamespace(model_name="m"),
            ingest_file=ingest_file,
            show_file=show_file,
            stages=stages,
            live_hashes={p: hashlib.sha256(s).hexdigest() for p, s in SOURCES.items()},
        )
        assert len(store.reads) == reads

    asyncio.run(go())
