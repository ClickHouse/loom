"""A stable compiler symbol identity still refreshes changed serving metadata."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.index import scip_delta as sd
from server.code.store.index import CodeRepo, build_row
from server.code.store.index.symbols import LastRow


def _symbol(**changes: Any) -> sd.ScipSymbol:
    return sd.ScipSymbol(
        **{
            "qualified_name": "project::run",
            "name": "run",
            "kind": "function",
            "signature": "(int value)",
            "line_start": 2,
            "line_end": 8,
            "doc": "Original notes",
            "decl_paths": ["run.h"],
            "scip_symbol": "producer old run",
            **changes,
        }
    )


def _live(symbol: sd.ScipSymbol, commit: str = "b" * 40) -> dict[str, Any]:
    """The symbol's live row, written at `commit`: by default the commit `_reconcile`
    applies, so a file whose rows are unchanged writes none again."""
    return build_row(
        "code_symbols",
        org="org",
        namespace="code",
        tier="scip",
        path="run.cpp",
        qualified_name=symbol.qualified_name,
        symbol_id=sd.symbol_id(symbol.qualified_name, symbol.signature),
        name=symbol.name,
        kind=symbol.kind,
        signature=symbol.signature,
        start_line=symbol.line_start,
        end_line=symbol.line_end,
        doc_comment=symbol.doc[:2000],
        decl_paths=symbol.decl_paths,
        scip_symbol=symbol.scip_symbol,
        indexed_commit=commit,
    )


def _last(rows: list[dict[str, Any]]) -> LastRow:
    """The newest of a file's `rows` as the store reads it, none of them retired."""
    newest = max(rows, key=lambda r: r["version"])
    return LastRow(newest["indexed_commit"], newest["version"], retired=False)


async def _reconcile(live: dict[str, Any], symbol: sd.ScipSymbol) -> sd._RoundSink:
    """The rows an apply at `b` writes for the file, as a build's apply writes them."""
    sink = sd._RoundSink()
    await sd._apply_file(
        CodeRepo(),
        "org",
        "code",
        "b" * 40,
        sd.ScipFile(path="run.cpp", symbols=[symbol]),
        sd.ScipApplyStats(),
        existing=[live],
        existing_edges=[],
        last=_last([live]),
        spans=[],
        fn_symbol_spans=[],
        sink=sink,
    )
    return sink


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"doc": "Current notes"},
        {"name": "current_run"},
        {"decl_paths": ["current.h"]},
        {"signature": "(int  value)"},
    ],
)
async def test_metadata_refreshes_without_changing_identity_or_span(
    changes: dict[str, Any],
) -> None:
    before = _symbol()
    after = _symbol(**changes, scip_symbol="producer current run")
    live = _live(before)
    assert before.line_start == after.line_start and before.line_end == after.line_end
    assert before.qualified_name == after.qualified_name and before.signature != ""
    assert sd.symbol_id(before.qualified_name, before.signature) == sd.symbol_id(
        after.qualified_name, after.signature
    )
    result = await _reconcile(live, after)
    (row,) = result.symbols
    assert row["symbol_id"] == live["symbol_id"] and row["indexed_commit"] == "b" * 40
    assert row["name"] == after.name and row["signature"] == after.signature
    assert row["doc_comment"] == after.doc[:2000] and row["decl_paths"] == after.decl_paths
    assert row["scip_symbol"] == after.scip_symbol
    assert not (await _reconcile(row, after)).symbols


@pytest.mark.asyncio
async def test_provenance_changes_alone_do_not_rewrite_identical_metadata() -> None:
    live = _live(_symbol())
    assert not (await _reconcile(live, _symbol(scip_symbol="producer current run"))).symbols


@pytest.mark.asyncio
async def test_unstored_documentation_suffix_does_not_rewrite_the_row() -> None:
    live = _live(_symbol(doc="x" * 2000 + "before"))
    assert not (await _reconcile(live, _symbol(doc="x" * 2000 + "after"))).symbols


@pytest.mark.asyncio
async def test_a_file_whose_rows_are_unchanged_writes_one_again_at_the_build_s_commit() -> None:
    """A build that lists a file and finds every row unchanged writes one of them again at
    its commit, the row as it was but for its commit and its write's stamps, so a late delta of
    an older commit reads the file as that build's (`scip_delta._written_past`); a file
    already at the build's commit writes none."""
    live = _live(_symbol(), commit="a" * 40)
    (row,) = (await _reconcile(live, _symbol())).symbols
    written = {
        "indexed_commit": "b" * 40,
        "version": row["version"],
        "created_at": row["created_at"],
    }
    assert row == live | written
    assert not (await _reconcile(row, _symbol())).symbols


async def _apply_rows(
    symbols: list[sd.ScipSymbol],
    live: list[dict[str, Any]],
    edges: list[sd.ScipEdge] | None = None,
    live_edges: list[dict[str, Any]] | None = None,
    last: LastRow | None = None,
) -> sd._RoundSink:
    """The rows an apply at `b` writes for `run.cpp` holding `symbols` and `edges`."""
    sink = sd._RoundSink()
    await sd._apply_file(
        CodeRepo(),
        "org",
        "code",
        "b" * 40,
        sd.ScipFile(path="run.cpp", symbols=symbols, edges=edges or []),
        sd.ScipApplyStats(),
        existing=live,
        existing_edges=live_edges or [],
        last=last or _last([*live, *(live_edges or [])]),
        spans=[],
        fn_symbol_spans=[],
        sink=sink,
    )
    return sink


@pytest.mark.asyncio
async def test_an_unchanged_file_applied_again_at_its_commit_writes_no_row_again() -> None:
    """Of a file whose three rows are unchanged, the apply writes one again at `b`, and an
    apply of `b` again, which finds that row at `b`, writes none: the file is `b`'s."""
    symbols = [_symbol(qualified_name=f"project::f{i}") for i in range(3)]
    live = [_live(s, commit="a" * 40) for s in symbols]
    (row,) = (await _apply_rows(symbols, live)).symbols
    assert (row["qualified_name"], row["indexed_commit"]) == ("project::f0", "b" * 40)
    again = await _apply_rows(symbols, [row, *live[1:]])
    assert (again.symbols, again.edges) == ([], [])


@pytest.mark.asyncio
@pytest.mark.parametrize("newest", ["another-build's", "a-retirement"])
async def test_an_unchanged_file_whose_newest_row_is_not_its_build_s_writes_one_again(
    newest: str,
) -> None:
    """A row of the file at `b` is no build of it the store reads as the last: `a` wrote
    one after it, or the newest row at `b` retires a symbol, whose key the file it moved to
    holds after a merge."""
    symbols = [_symbol(qualified_name=f"project::f{i}") for i in range(2)]
    live = [_live(s, commit="b" * 40) for s in symbols]
    version = max(r["version"] for r in live) + 1
    retired = newest == "a-retirement"
    last = LastRow(("b" if retired else "a") * 40, version, retired=retired)
    (row,) = (await _apply_rows(symbols, live, last=last)).symbols
    assert (row["qualified_name"], row["indexed_commit"]) == ("project::f0", "b" * 40)


@pytest.mark.asyncio
async def test_an_unchanged_file_of_edges_alone_writes_its_first_edge_again() -> None:
    """A file with no symbol whose edges are all unchanged writes its first edge again at
    `b`, with every call range the delta's entries for it hold, and none once an edge row of
    it holds `b`."""
    ranges = [(3, 9), (12, 18)]
    edges = [
        sd.ScipEdge(
            from_qualified_name="project::run",
            to_qualified_name="project::g",
            line=5,
            site_ranges=[span],
        )
        for span in ranges
    ]
    fid, tid = sd.symbol_id("project::run", ""), sd.symbol_id("project::g", "")
    live = sd._edge_row("org", "code", "a" * 40, "run.cpp", edges[0], fid, tid, ranges)
    sink = await _apply_rows([], [], edges, [live])
    (row,) = sink.edges
    assert row == live | {
        "indexed_commit": "b" * 40,
        "version": row["version"],
        "created_at": row["created_at"],
    }
    assert sink.symbols == []
    assert (await _apply_rows([], [], edges, [row])).edges == []
