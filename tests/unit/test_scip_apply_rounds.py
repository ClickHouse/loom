"""`apply_delta` walks a delta in rounds: one
read per table for a round's paths, the per-file key-diff unchanged, one
insert per table per round. Only a real `CodeRepo` (or a stand-in that says
`supports_round_reads = True`) takes the round path; every other fake —
including an `AsyncMock`, which answers any attribute — keeps the per-file
path, so the existing per-file tests hold unchanged."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import patch

from server.code.app.index import scip_delta as sd
from server.core.ch import sequential_reads_active


class _Cfg:
    path_prefixes = ("src/",)
    git_dir = ""  # no mirror here


def _delta(n: int) -> sd.ScipDelta:
    files = []
    for i in range(n):
        files.append(
            sd.ScipFile(
                path=f"src/f{i}.cpp",
                symbols=[
                    sd.ScipSymbol(
                        qualified_name=f"ns::fn{i}",
                        name=f"fn{i}",
                        kind="function",
                        signature="()",
                        line_start=1,
                        line_end=5,
                        scip_symbol=f"s{i}",
                    )
                ],
                edges=[
                    sd.ScipEdge(
                        edge_kind="calls",
                        from_qualified_name=f"ns::fn{i}",
                        from_signature="()",
                        to_qualified_name="ns::sink",
                        to_signature="()",
                        line=3,
                        confidence=1.0,
                    )
                ],
            )
        )
    return sd.ScipDelta(
        delta_version=1, commit="c" * 40, files=files, deleted_files=["src/gone.cpp"]
    )


class _RoundRepo:
    supports_round_reads = True
    newest_symbol = 0

    def __init__(self) -> None:
        self.reads: list[tuple[str, list[str]]] = []
        self.inserts: list[tuple[str, int]] = []
        self.state: dict[str, str] = {}

    async def live_symbols_for_paths(self, org, ns, paths, tier):
        assert tier in ("scip", "treesitter")  # The parser tier's spans too
        self.reads.append((f"symbols:{tier}", list(paths)))
        if tier == "treesitter":
            return {}
        # one path already holds its symbol unchanged → kept, not rewritten
        return {
            "src/f0.cpp": [
                {
                    "qualified_name": "ns::fn0",
                    "symbol_id": sd.symbol_id("ns::fn0", "()"),
                    "start_line": 1,
                    "end_line": 5,
                    "name": "fn0",
                    "kind": "function",
                    "signature": "()",
                    "decl_paths": [],
                    "doc_comment": "",
                }
            ]
        }

    async def live_edges_for_paths(self, org, ns, paths, tier):
        self.reads.append(("edges", list(paths)))
        return {}

    async def scip_last_rows(self, org: str, ns: str, paths: list[str]) -> dict[str, Any]:
        self.reads.append(("last", list(paths)))
        return {}

    async def scip_newest_symbol(self, org: str, ns: str) -> int:
        return self.newest_symbol

    async def chunk_spans_for_paths(self, org, ns, paths):
        self.reads.append(("spans", list(paths)))
        # f1's edge line sits inside a class skeleton and outside any function → dropped
        return {"src/f1.cpp": [{"kind": "class_skeleton", "start_line": 1, "end_line": 10}]}

    async def insert_rows(self, table, rows):
        self.inserts.append((table, len(rows)))

    async def set_state(self, org, ns, key, value, detail=""):
        self.state[key] = value

    async def set_states(self, org: str, ns: str, rows: dict[str, str]) -> None:
        self.state.update(rows)  # the deletion's record

    async def scip_rowed_paths(self, org: str, ns: str, paths: list[str]) -> set[str]:
        return set(paths)  # every path holds rows: each deletion reaches the apply

    async def scip_stale_marks(self, org: str, ns: str, tier: str) -> set[str]:
        return set()


def test_a_delta_is_applied_in_rounds_with_one_read_and_one_insert_per_table() -> None:
    repo = _RoundRepo()
    with patch("server.code.domain.index.repos.repo_for_namespace", return_value=_Cfg()):
        stats = asyncio.run(sd.apply_delta(repo, "o", "n", _delta(250), tier="clang"))  # type: ignore[arg-type]
    # 250 files + 1 deletion = 251 → three rounds of ≤100
    rounds = [r for r in repo.reads if r[0] == "symbols:scip"]
    assert [len(r[1]) for r in rounds] == [100, 100, 51]
    assert len(repo.reads) == 15  # five reads a round (the parser tier's included)
    # one insert per table per round; the deletion's round still inserts
    assert [t for t, _ in repo.inserts] == ["code_symbols", "code_edges"] * 3
    assert stats.files == 251
    assert stats.symbols_new == 249  # f0 unchanged and unmoved → kept
    assert stats.edges_new == 249  # f1's edge was a declaration line
    assert stats.edges_dropped_declarations == 1
    assert sum(n for t, n in repo.inserts if t == "code_symbols") == 249
    assert sum(n for t, n in repo.inserts if t == "code_edges") == 249


class _PerFileRepo:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.inserts: list[tuple[str, int]] = []

    async def live_symbols_for_path(self, org, ns, path, tier):
        if tier == "scip":  # the parser-tier read rides the same per-file walk
            self.calls.append(path)
        return []

    async def live_edges_for_path(self, org, ns, path, tier):
        return []

    async def chunk_spans_for_path(self, org, ns, path):
        return []

    async def insert_rows(self, table, rows):
        self.inserts.append((table, len(rows)))

    async def set_state(self, *a: Any, **k: Any) -> None:
        return None

    async def set_states(self, *a: Any, **k: Any) -> None:
        return None

    async def scip_rowed_paths(self, org: str, ns: str, paths: list[str]) -> set[str]:
        return set(paths)  # every path holds rows: each deletion reaches the apply

    async def scip_stale_marks(self, org: str, ns: str, tier: str) -> set[str]:
        return set()


def test_a_repository_without_round_reads_keeps_the_per_file_path() -> None:
    from unittest.mock import AsyncMock

    from server.code.store.index import CodeRepo

    assert sd._has_round_reads(AsyncMock()) is False
    assert sd._has_round_reads(CodeRepo.__new__(CodeRepo)) is True
    repo = _PerFileRepo()
    with patch("server.code.domain.index.repos.repo_for_namespace", return_value=_Cfg()):
        stats = asyncio.run(sd.apply_delta(repo, "o", "n", _delta(3), tier="clang"))  # type: ignore[arg-type]
    assert repo.calls == ["src/f0.cpp", "src/f1.cpp", "src/f2.cpp", "src/gone.cpp"]
    assert stats.files == 4 and stats.symbols_new == 3 and stats.edges_new == 3
    # per file: one insert per table, even when empty (the historical shape)
    assert len(repo.inserts) == 8


def test_each_write_phase_runs_inside_the_callers_lease_hook() -> None:
    """A caller that holds a job renews it before each write phase (`leased`): the
    constructor-call withdrawal, each round's inserts and the stale marks, and nothing is
    written outside one."""
    import contextlib
    from collections.abc import AsyncIterator

    repo = _RoundRepo()
    inside = [False]
    entered: list[int] = []
    outside: list[str] = []

    async def insert_rows(table: str, rows: list[Any]) -> None:
        if not inside[0]:
            outside.append(table)
        repo.inserts.append((table, len(rows)))

    async def set_state(org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        if not inside[0]:
            outside.append(key)

    async def set_states(org: str, ns: str, rows: dict[str, str]) -> None:
        if not inside[0]:
            outside.extend(rows)

    repo.insert_rows = insert_rows  # type: ignore[method-assign]
    repo.set_state = set_state  # type: ignore[method-assign]
    repo.set_states = set_states  # type: ignore[method-assign]

    @contextlib.asynccontextmanager
    async def leased() -> AsyncIterator[None]:
        entered.append(len(repo.inserts))
        inside[0] = True
        try:
            yield
        finally:
            inside[0] = False

    delta = _delta(250).model_copy(update={"features": ["full"]})
    with patch("server.code.domain.index.repos.repo_for_namespace", return_value=_Cfg()):
        asyncio.run(sd.apply_delta(repo, "o", "n", delta, tier="clang", leased=leased))  # type: ignore[arg-type]
    assert outside == []
    # the withdrawal, three rounds of two inserts each, then the stale marks
    assert entered == [0, 0, 2, 4, 6]


def _live(path: str, name: str, start: int = 1) -> dict[str, Any]:
    return {
        "qualified_name": name,
        "symbol_id": sd.symbol_id(name, ""),
        "path": path,
        "start_line": start,
        "end_line": start + 1,
        "name": name.split("::")[-1],
        "kind": "function",
        "signature": "",
        "decl_paths": [],
        "doc_comment": "",
        "indexed_commit": "b" * 40,
    }


class _HeldRepo(_RoundRepo):
    """A round's store whose live rows are `held`, by path, and whose inserts are kept."""

    def __init__(self, held: dict[str, list[dict[str, Any]]]) -> None:
        super().__init__()
        self.held = held
        self.rows: list[dict[str, Any]] = []

    async def live_symbols_for_paths(self, org, ns, paths, tier):
        return {p: self.held.get(p, []) for p in paths} if tier == "scip" else {}

    async def insert_rows(self, table, rows):
        if table == "code_symbols":
            self.rows += rows


def _symbols(*files: tuple[str, list[str]]) -> sd.ScipDelta:
    return sd.ScipDelta(
        delta_version=1,
        commit="c" * 40,
        files=[
            sd.ScipFile(
                path=path,
                symbols=[sd.ScipSymbol(qualified_name=n, line_start=1, line_end=2) for n in names],
            )
            for path, names in files
        ],
    )


def test_a_symbol_a_round_moves_to_a_file_before_the_one_it_left_keeps_its_row() -> None:
    """`ns::moved` goes from `src/b.cpp` to `src/a.cpp`, which comes first in the round.
    The key holds no path, so b's retirement of it, built after a's row, would take the
    newer version and retire the moved symbol: the round writes a's row alone."""
    repo = _HeldRepo({"src/b.cpp": [_live("src/b.cpp", "ns::moved")]})
    delta = _symbols(("src/a.cpp", ["ns::moved"]), ("src/b.cpp", []))
    with patch("server.code.domain.index.repos.repo_for_namespace", return_value=_Cfg()):
        stats = asyncio.run(sd.apply_delta(repo, "o", "n", delta, tier="clang"))  # type: ignore[arg-type]
    assert [(r["path"], r["tombstoned_at"] is None) for r in repo.rows] == [("src/a.cpp", True)]
    assert stats.symbols_tombstoned == 0
    assert repo.state == {"scip_dropped:clang:src/b.cpp": "c" * 40}  # the build's record


def test_a_file_whose_build_only_retires_a_symbol_writes_a_kept_row_again() -> None:
    """`src/b.cpp` keeps `ns::stay` as it was and loses `ns::gone`. A retirement is no row
    of the build where the symbol moved to another file, which a merge keeps in its place,
    so the build writes `ns::stay` again at its commit, as it does for a file it found
    unchanged."""
    held = [_live("src/b.cpp", "ns::stay"), _live("src/b.cpp", "ns::gone", 3)]
    repo = _HeldRepo({"src/b.cpp": held})
    asyncio.run(
        sd._apply_round(
            repo,
            "o",
            "n",
            "c" * 40,
            _symbols(("src/b.cpp", ["ns::stay"])).files,
            sd.ScipApplyStats(),
        )
    )
    written = {
        (r["qualified_name"], r["tombstoned_at"] is None, r["indexed_commit"]) for r in repo.rows
    }
    assert written == {("ns::gone", False, "c" * 40), ("ns::stay", True, "c" * 40)}


class _ReplicaRepo(_HeldRepo):
    """A store whose reads see the rows the apply inserted only with sequential
    consistency, as a replica another worker's statement lands on may not."""

    async def live_symbols_for_paths(self, org, ns, paths, tier):
        if tier != "scip":
            return {}
        held = {p: list(rows) for p, rows in self.held.items()}
        for row in self.rows if sequential_reads_active() else []:
            key = (row["qualified_name"], row["symbol_id"])
            for p in held:
                held[p] = [r for r in held[p] if (r["qualified_name"], r["symbol_id"]) != key]
            if row["tombstoned_at"] is None:
                held.setdefault(row["path"], []).append(row)
        return {p: held.get(p, []) for p in paths}


def test_a_symbol_moved_to_a_file_of_an_earlier_round_keeps_its_row() -> None:
    """A rename: `src/new.cpp` takes `ns::moved` from `src/old.cpp`, which the delta
    deletes, so the deletion comes in a later round. That round reads the rows the first
    one wrote, the key's newest at `src/new.cpp`, and retires none."""
    repo = _ReplicaRepo({"src/old.cpp": [_live("src/old.cpp", "ns::moved")]})
    delta = _symbols(("src/new.cpp", ["ns::moved"])).model_copy(
        update={"deleted_files": ["src/old.cpp"]}
    )
    with (
        patch("server.code.domain.index.repos.repo_for_namespace", return_value=_Cfg()),
        patch.object(sd, "APPLY_ROUND_FILES", 1),
    ):
        asyncio.run(sd.apply_delta(repo, "o", "n", delta, tier="clang"))  # type: ignore[arg-type]
    assert [(r["path"], r["tombstoned_at"] is None) for r in repo.rows] == [("src/new.cpp", True)]


def test_each_round_writes_past_the_namespace_s_newest_symbol_and_the_round_before() -> None:
    """A symbol's key holds no path: a row of it at a file of another round, written by a
    host whose clock runs ahead, is newer than this host's clock. Every row the apply
    writes takes a version past the newest symbol the namespace held, and past the rows
    of the rounds before."""
    repo = _HeldRepo({})
    repo.newest_symbol = ahead = time.time_ns() + 10**13
    delta = _symbols(("src/a.cpp", ["ns::a"]), ("src/b.cpp", ["ns::b"]), ("src/c.cpp", ["ns::c"]))
    with (
        patch("server.code.domain.index.repos.repo_for_namespace", return_value=_Cfg()),
        patch.object(sd, "APPLY_ROUND_FILES", 1),
    ):
        asyncio.run(sd.apply_delta(repo, "o", "n", delta, tier="clang"))  # type: ignore[arg-type]
    versions = [int(r["version"]) for r in repo.rows]
    assert [r["path"] for r in repo.rows] == ["src/a.cpp", "src/b.cpp", "src/c.cpp"]
    assert versions[0] > ahead and versions == sorted(set(versions))
