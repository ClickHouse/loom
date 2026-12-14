"""The backfill's edge pass resolves the files below a class whose bases it wrote once
more, so a subclass resolved before its base's `inherits` edge landed does not keep its
`super()` calls unbound: the same commit gives the same call graph whatever order the
pass ran its files in."""

from __future__ import annotations

import asyncio
import types
from pathlib import Path
from typing import Any

import pytest

from server.cli import code_backfill
from server.code.store.index import CodeRepo, version_now
from server.code.store.index import edges as edge_store
from server.core.ch import sequential_reads_active
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

# file -> (class, base) it declares; each class's super() call reaches `Func`, the root
CLASSES = {
    "lookups.py": ("Transform", "Func"),
    "functions/math.py": ("Round", "Transform"),
    "functions/sub.py": ("Floor", "Round"),
    "functions/stub.pyi": ("Trunc", "Floor"),  # a stub parses as Python; three levels down
    "unrelated.py": ("Other", "Base"),
    "outside.py": ("Ceil", "Transform"),  # indexed, and left out of this pass
}


class _Store:
    """The namespace's edges with their versions, read as `CodeRepo` reads them."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def write(self, kind: str, frm: str, to: str, path: str) -> None:
        if not self.has(kind, frm, to):
            self.rows.append(
                {
                    "edge_kind": kind,
                    "from_symbol_id": frm,
                    "to_symbol_id": to,
                    "path": path,
                    "version": version_now(),
                }
            )

    def has(self, kind: str, frm: str, to: str) -> bool:
        return any(
            (r["edge_kind"], r["from_symbol_id"], r["to_symbol_id"]) == (kind, frm, to)
            for r in self.rows
        )

    async def inherits_written_since(
        self, org: str, ns: str, since: int, *, after: str = ""
    ) -> list[tuple[str, str]]:
        found = {
            (r["from_symbol_id"], r["path"])
            for r in self.rows
            if r["edge_kind"] == "inherits" and r["version"] >= since
        }
        return sorted(c for c in found if c[0] > after)[: edge_store.INHERITS_WRITTEN_PAGE]

    async def live_paths_for_lang(self, org: str, ns: str, lang: str) -> list[str]:
        assert lang == "python"
        return [*CLASSES, "expressions.py"]

    async def edges_for_symbols(
        self,
        org: str,
        ns: str,
        ids: list[str],
        *,
        direction: str,
        edge_kinds: list[str],
        limit: int,
    ) -> list[dict[str, Any]]:
        assert (direction, edge_kinds) == ("callers", ["inherits"])
        return [r for r in self.rows if r["edge_kind"] in edge_kinds and r["to_symbol_id"] in ids]


def _ancestors(store: _Store, cls: str) -> list[str]:
    """A class's own base, then the three levels a file's hierarchy read climbs."""
    out = []
    for _ in range(4):
        bases = [
            r["to_symbol_id"]
            for r in store.rows
            if r["edge_kind"] == "inherits" and r["from_symbol_id"] == cls
        ]
        if not bases:
            break
        cls = bases[0]
        out.append(cls)
    return out


def _indexed() -> _Store:
    """The index phase bound every hierarchy but Transform's: expressions.py's `Func`
    was not in the name table yet when lookups.py was indexed."""
    store = _Store()
    for path, (cls, base) in CLASSES.items():
        if cls != "Transform":
            store.write("inherits", cls, base, path)
    return store


PATHS = [
    "expressions.py",
    "functions/math.py",
    "functions/stub.pyi",
    "functions/sub.py",
    "lookups.py",
    "unrelated.py",
]


@pytest.mark.asyncio
async def test_a_subclass_resolved_before_its_base_edge_is_resolved_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(edge_store, "INHERITS_WRITTEN_PAGE", 1)  # one class a page
    store = _indexed()
    resolved: list[tuple[str, bool]] = []

    async def edge_batch(paths: list[str]) -> str:
        """An edges-only resolution of each file against the store as it stands."""
        for path in paths:
            resolved.append((path, sequential_reads_active()))
            if path in CLASSES:
                cls, base = CLASSES[path]
                store.write("inherits", cls, base, path)
                if "Func" in _ancestors(store, cls)[1:]:
                    store.write("calls", f"{cls}.as_sqlite", "Func.get_source_expressions", path)
            run.edges["files"] += 1
        return ""

    run = types.SimpleNamespace(
        repo=store, org="o", ns="n", edges=code_backfill.edge_counters(), edge_batch=edge_batch
    )

    second = await code_backfill._second_edge_pass(run, PATHS, None, size=10)  # type: ignore[arg-type]

    assert store.has("calls", "Round.as_sqlite", "Func.get_source_expressions")
    assert store.has("calls", "Floor.as_sqlite", "Func.get_source_expressions")
    assert store.has("calls", "Trunc.as_sqlite", "Func.get_source_expressions")
    # one more round over the pass's three files below Transform, and none after it
    assert resolved == [
        *((p, False) for p in PATHS),
        ("functions/math.py", True),  # read sequentially, after other connections' writes
        ("functions/stub.pyi", True),
        ("functions/sub.py", True),
    ]
    assert not store.has("calls", "Ceil.as_sqlite", "Func.get_source_expressions")
    assert second["files"] == len(PATHS)  # a file resolved again counts once in the pass


@pytest.mark.asyncio
async def test_a_file_that_fails_when_resolved_again_is_counted_with_the_pass(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The second resolution's errors and the rows its failed writes left out join the
    pass's, so the run reports them and the pass stays owed; its line is printed even
    when every file it resolved again failed."""
    store = _indexed()

    async def edge_batch(paths: list[str]) -> str:
        for path in paths:
            if sequential_reads_active():  # the second resolution: every file fails
                run.edges["errors"] += 1
                code_backfill.count_unwritten(run.edges, {"code_edges": 2})
                continue
            if path in CLASSES:
                store.write("inherits", *CLASSES[path], path)
            run.edges["files"] += 1
        return code_backfill.write_failed(run.edges)

    run = types.SimpleNamespace(
        repo=store, org="o", ns="n", edges=code_backfill.edge_counters(), edge_batch=edge_batch
    )

    second = await code_backfill._second_edge_pass(run, PATHS, None, size=10)  # type: ignore[arg-type]

    assert (second["files"], second["errors"]) == (len(PATHS), 3)
    assert code_backfill.unwritten(second) == {"code_edges": 6}
    assert code_backfill.write_failed(second)
    out = capsys.readouterr().out
    assert "files resolved again: files=0 edges=+0 errors=3" in out


@pytest.mark.asyncio
async def test_the_second_resolution_stops_after_its_rounds_while_another_writer_adds_bases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each round asks again from its own stamp; while another writer keeps adding
    `inherits` rows below the pass's classes, the rounds stop at `_REBIND_ROUNDS`."""
    store = _indexed()
    rounds: list[list[str]] = []

    async def edge_batch(paths: list[str]) -> str:
        rounds.append(paths)
        # another writer on the namespace rewrites Round's bases in this round
        row = {"edge_kind": "inherits", "from_symbol_id": "Round", "to_symbol_id": "Transform"}
        store.rows.append({**row, "path": "functions/math.py", "version": version_now()})
        return ""

    run = types.SimpleNamespace(
        repo=store, org="o", ns="n", edges=code_backfill.edge_counters(), edge_batch=edge_batch
    )
    monkeypatch.setattr(code_backfill, "_REBIND_ROUNDS", 2)

    await code_backfill._rebind_subclasses(run, None, set(PATHS), 0, size=10)  # type: ignore[arg-type]

    assert len(rounds) == 2


@pytest.mark.asyncio
async def test_a_pass_with_no_python_file_reads_no_edges() -> None:
    """The listing of the namespace's Python paths is the only read."""

    class _NoEdges(_Store):
        async def inherits_written_since(self, *a: Any, **k: Any) -> list[tuple[str, str]]:
            raise AssertionError("read the edges")

    run = types.SimpleNamespace(repo=_NoEdges(), org="o", ns="n")

    again = await code_backfill._rebind_subclasses(run, None, {"docs/a.md"}, 0, size=10)  # type: ignore[arg-type]

    assert again == code_backfill.edge_counters()


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")
def test_the_classes_whose_bases_were_written_since_a_version_page_in_id_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One row a class, from `since` on (a tombstone is a write too), of the parser
    tier's `inherits` edges in one namespace."""
    ch = KeptCH(tmp_path, ddl("code_edges"))
    rows = [
        # (namespace, tier, kind, from, to, path, version, tombstoned)
        ("n", "treesitter", "inherits", "A", "Base", "a.py", 5, False),  # at `since`
        ("n", "treesitter", "inherits", "A", "Mixin", "a.py", 7, False),  # one row a class
        ("n", "treesitter", "inherits", "B", "Base", "b.py", 4, False),  # before `since`
        ("n", "treesitter", "inherits", "C", "Base", "c.py", 9, True),  # a tombstone
        ("n", "scip", "inherits", "D", "Base", "d.py", 9, False),
        ("n", "treesitter", "calls", "E", "Base", "e.py", 9, False),
        ("other", "treesitter", "inherits", "F", "Base", "f.py", 9, False),
    ]
    for ns, tier, kind, frm, to, path, version, gone in rows:
        asyncio.run(
            ch.execute(
                "INSERT INTO loom.code_edges (org, namespace, tier, edge_kind, from_symbol_id, "
                "to_symbol_id, path, version, tombstoned_at) SELECT 'o', {ns:String}, "
                "{tier:String}, {kind:String}, {frm:String}, {to:String}, {path:String}, "
                "{version:UInt64}, if({gone:Bool}, now(), NULL)",
                {"ns": ns, "tier": tier, "kind": kind, "frm": frm, "to": to, "path": path}
                | {"version": version, "gone": gone},
            )
        )
    repo = CodeRepo(ch)  # type: ignore[arg-type]

    assert asyncio.run(repo.inherits_written_since("o", "n", 5)) == [("A", "a.py"), ("C", "c.py")]
    assert asyncio.run(repo.inherits_written_since("o", "n", 5, after="A")) == [("C", "c.py")]
    monkeypatch.setattr(edge_store, "INHERITS_WRITTEN_PAGE", 1)
    assert asyncio.run(repo.inherits_written_since("o", "n", 5)) == [("A", "a.py")]
