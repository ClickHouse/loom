"""The backfill's edge pass resolves the files below a class whose bases it wrote once
more, so a subclass resolved before its base's `inherits` edge landed does not keep its
`super()` calls unbound: the same commit gives the same call graph whatever order the
pass ran its files in."""

from __future__ import annotations

import types
from typing import Any

import pytest

from server.cli import code_backfill
from server.code.store.index import version_now
from server.core.ch import sequential_reads_active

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
        return sorted(c for c in found if c[0] > after)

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


@pytest.mark.asyncio
async def test_a_subclass_resolved_before_its_base_edge_is_resolved_again() -> None:
    store = _Store()
    # The index phase bound every hierarchy but Transform's: expressions.py's `Func`
    # was not in the name table yet when lookups.py was indexed.
    for path, (cls, base) in CLASSES.items():
        if cls != "Transform":
            store.write("inherits", cls, base, path)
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
    paths = [
        "expressions.py",
        "functions/math.py",
        "functions/stub.pyi",
        "functions/sub.py",
        "lookups.py",
        "unrelated.py",
    ]

    second = await code_backfill._second_edge_pass(run, paths, None, size=10)  # type: ignore[arg-type]

    assert store.has("calls", "Round.as_sqlite", "Func.get_source_expressions")
    assert store.has("calls", "Floor.as_sqlite", "Func.get_source_expressions")
    assert store.has("calls", "Trunc.as_sqlite", "Func.get_source_expressions")
    # one more round over the pass's three files below Transform, and none after it
    assert resolved == [
        *((p, False) for p in paths),
        ("functions/math.py", True),  # read sequentially, after other connections' writes
        ("functions/stub.pyi", True),
        ("functions/sub.py", True),
    ]
    assert not store.has("calls", "Ceil.as_sqlite", "Func.get_source_expressions")
    assert second["files"] == len(paths)  # a file resolved again counts once in the pass
