"""An imported Rust function needs a module and an owner at the pinned revision."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import dependent_pages, gitrepo, ingest_edges, ingest_resolve, pr_overlay
from server.code.app.index.dependents import CommitDelta
from server.code.app.index.ingest_reconcile import write_edge_diff
from server.code.app.index.ingest_stats import FileIngestStats
from server.code.domain.extract.edges_treesitter import Edge
from server.code.domain.extract.lang_rust import parse_rust
from server.code.domain.extract.treesitter import file_symbol_id
from server.settings import settings
from tests.unit.lane_walks import NameRepo, name_table

pytest.importorskip("tree_sitter_rust")

_ROOT = "src/lib.rs"
_CHILD = "src/orders.rs"
_TARGET = "src/check.rs"
_DEF = "pub fn accepted(value: u8) -> bool { value != 0 }"
_IMPORT = "use crate::{check::accepted, pricing::{Item, Price}};\n"
_BODY = "impl Order { pub fn place(&self) -> bool { accepted(1) } }"
_MODS = "mod orders;\nmod check;\n"


class _Index(NameRepo):
    def __init__(self) -> None:
        owner = parse_rust(_TARGET, _DEF.encode())
        super().__init__(name_table(owner))
        self.files = {_ROOT: _MODS, _CHILD: _IMPORT + _BODY, _TARGET: _DEF}
        self.live = set(self.files)
        self.reads: list[str] = []
        self.metadata: list[set[str]] = []
        symbol = owner.symbols[0]
        self.keys = AsyncMock(
            return_value=[
                {
                    "symbol_id": symbol.id,
                    "qualified_name": symbol.qualified_name,
                    "path": symbol.path,
                    "tier": "treesitter",
                    "kind": symbol.kind,
                    "start_line": symbol.start_line,
                    "end_line": symbol.end_line,
                }
            ]
        )
        self.symbols_by_keys = self.keys

    async def live_path_set(self, org: str, ns: str) -> set[str]:
        return self.live

    async def probe(self, git_dir: str, sha: str, paths: set[str]) -> set[str]:
        self.metadata.append(paths)
        return paths & self.files.keys()

    async def read(self, git_dir: str, sha: str, path: str, max_bytes: int) -> bytes:
        self.reads.append(path)
        content = self.files[path].encode()
        return content if len(content) <= max_bytes else b""


@pytest.fixture
def index(monkeypatch: pytest.MonkeyPatch) -> Any:
    repo = _Index()
    monkeypatch.setattr(gitrepo, "blob_paths_at", repo.probe)
    monkeypatch.setattr(gitrepo, "show_file", repo.read)
    ingest_resolve.forget_index_reads()
    yield repo
    ingest_resolve.forget_index_reads()


async def _edges(repo: Any, path: str = _CHILD, revision: str = "a" * 40) -> list[Edge]:
    stats = FileIngestStats(path=path)
    pf = parse_rust(path, repo.files[path].encode())
    with ingest_resolve.git_text_source("mirror", revision):
        edges, _ = await ingest_edges._derive_edges(repo, "o", "rust", pf, path, stats)
    assert not stats.error
    return edges


async def _grades(index: _Index, revision: str = "a" * 40) -> list[float]:
    return [
        e.confidence
        for e in await _edges(index, revision=revision)
        if e.edge_kind == "calls" and e.to_qualified_name.endswith("::accepted")
    ]


@pytest.mark.parametrize("caller", [_ROOT, _CHILD])
async def test_root_module_and_named_import_bind_a_free_function(
    index: _Index, caller: str
) -> None:
    if caller == _ROOT:
        index.files[caller] = _MODS + _BODY.replace("accepted", "check::accepted")
    calls = [e for e in await _edges(index, caller) if e.edge_kind == "calls"]
    assert len(calls) == 1
    call = calls[0]
    assert call.confidence == 0.9
    assert call.to_qualified_name == "crate::check::accepted"
    assert call.from_qualified_name.endswith("::Order::place")
    assert len(call.site_ranges) == 1
    start, end = call.site_ranges[0]
    assert index.files[caller][start:end] == (
        "check::accepted(1)" if caller == _ROOT else "accepted(1)"
    )
    assert len(index.metadata) == 1
    assert sorted(index.reads) == ([_TARGET] if caller == _ROOT else [_TARGET, _ROOT])
    index.keys.assert_awaited_once_with("o", "rust", [(call.to_qualified_name, call.to_symbol_id)])


async def test_bare_calls_are_distinct_from_a_method_on_a_library_type(index: _Index) -> None:
    index.files[_CHILD] = (
        "// A valid UTF-8 example can contain �.\nuse crate::check::accepted;\n"
        "fn place(v: Error) -> bool { accepted(v.accepted()) }"
    )
    calls = await _grades(index)
    # Both sites share an edge key and must retain their original grade.
    assert calls == [0.6]
    assert not index.metadata
    index.files[_CHILD] = index.files[_CHILD].replace("v.accepted()", "\n v.accepted()")
    assert await _grades(index) == [0.9, 0.6]
    assert index.keys.await_count == 1


@pytest.mark.parametrize(
    "source",
    [
        "use crate::check::accepted as other;\n" + _BODY,
        "use crate::check::*;\n" + _BODY,
        '#[cfg(feature = "optional")]\n' + _IMPORT + _BODY,
        _IMPORT + "use other::accepted;\n" + _BODY,
        _IMPORT + "use other::*;\n" + _BODY,
        _IMPORT + _BODY.replace("&self", "&self, accepted: fn(u8) -> bool"),
        _IMPORT + _BODY.replace("accepted(1)", "let accepted = test; accepted(1)"),
        _IMPORT + _BODY.replace("accepted(1)", "let r#accepted = test; accepted(1)"),
        _IMPORT + _BODY.replace("accepted(1)", "use another::test as accepted; accepted(1)"),
        _IMPORT + _BODY.replace("accepted(1)", "let Task { accepted } = task; accepted(1)"),
        _IMPORT + _BODY.replace("accepted(1)", "thing.accepted(1)"),
        _IMPORT + _BODY.replace("accepted(1)", "accepted(1) && accepted(2)"),
        _IMPORT + _BODY.replace("accepted(1)", "declare!(); accepted(1)"),
        _IMPORT + "mod nested { " + _BODY + " }",
        _IMPORT + "fn run() { fn place() { accepted(1); } }",
        _IMPORT + "fn place() -> bool { #![cfg(any())] accepted(1) }",
        _IMPORT + _BODY.replace("{ pub", "{ #![cfg(any())] pub"),
        _IMPORT + _BODY.replace("{ accepted", "{ #![cfg_attr(all(), cfg(any()))] accepted"),
        _IMPORT + "#[cfg(test)]\n" + _BODY,
        _IMPORT + "#[derive(Clone)]\n" + _BODY,
        _IMPORT + _BODY + " broken",
    ],
)
async def test_no_module_read_for_an_uncertain_site(index: _Index, source: str) -> None:
    index.files[_CHILD] = source
    assert 0.9 not in await _grades(index)
    assert not index.metadata


@pytest.mark.parametrize(
    "root",
    [
        "mod check;",
        "mod orders;",
        "mod orders; mod check {}",
        'mod orders; #[path="elsewhere.rs"] mod check;',
        "mod orders; #[cfg(any())] /* only here */ mod check;",
        "mod check; #[cfg(any())] mod orders;",
        _MODS + "mod check;",
        _MODS + "#[cfg(test)] mod r#check;",
        _MODS + "impl check { fn accepted(_: u8) {} }",
        _MODS + "struct check;",
        _MODS + "broken",
    ],
)
async def test_imports_require_plain_unique_modules_in_the_crate(index: _Index, root: str) -> None:
    index.files[_ROOT] = root
    assert await _grades(index) == [0.6]
    index.keys.assert_not_awaited()


@pytest.mark.parametrize(
    "source",
    [
        _DEF.replace("pub ", ""),
        _DEF.replace("u8", "u32"),
        _DEF.replace("value: u8", "value: u8, max: u8"),
        _DEF.replace("accepted", "other"),
        _DEF + "\n" + _DEF,
        "#[cfg(debug_assertions)] " + _DEF,
        _DEF.replace("{ value", "{ #![cfg(any())] value")
        + " pub use crate::other::passes as accepted;",
        "impl Check { " + _DEF + " }",
        "mod nested { " + _DEF + " }",
        "broken " + _DEF,
    ],
)
async def test_target_source_must_define_the_exact_function(index: _Index, source: str) -> None:
    index.files[_TARGET] = source
    assert await _grades(index) == [0.6]
    index.keys.assert_not_awaited()


@pytest.mark.parametrize(
    "change",
    [
        {"path": "src/alternate.rs"},
        {"path": "src/check.cpp"},
        {"tier": "scip"},
        {"kind": "struct"},
        {"symbol_id": "other"},
        {"start_line": 2},
        {"end_line": 2},
    ],
)
async def test_the_live_parser_row_must_match_the_sibling(
    index: _Index, change: dict[str, object]
) -> None:
    index.keys.return_value[0].update(change)
    assert await _grades(index) == [0.6]
    index.keys.assert_awaited_once()


async def test_an_absent_revision_or_unindexed_owner_never_promotes(index: _Index) -> None:
    assert await _grades(index, revision="") == [0.6]
    assert not index.metadata
    ingest_resolve.forget_index_reads()
    index.live.remove(_TARGET)
    assert await _grades(index) == [0.6]
    assert not index.metadata


async def _repair(index: _Index, previous: list[Edge], changed: str, revision: str) -> list[Edge]:
    # Each commit can only find callers through the preceding commit's edges.
    async def reverse(
        org: str, ns: str, keys: list[str], *, edge_kinds: list[str], **kwargs: Any
    ) -> list[dict[str, str]]:
        return [
            {"path": e.path}
            for e in previous
            if e.edge_kind in edge_kinds and e.to_symbol_id in keys
        ]

    repo = AsyncMock()
    repo.live_edges_to_symbols.side_effect = reverse
    pages = await dependent_pages.first_pages(
        repo,
        "o",
        "rust",
        modules=CommitDelta(touched_paths={changed}).binding_paths,
        tomb_ids=[],
        ambiguous_ids=[],
        names=[],
        miss_paths=[],
        misses_full=False,
        stop_after=None,
    )
    assert {p for page in pages for p in page.paths} == {_CHILD}
    return await _edges(index, revision=revision)


@pytest.mark.parametrize(
    ("changed", "content"),
    [
        ("src/check/mod.rs", ""),
        ("src/orders/mod.rs", ""),
        ("src/main.rs", ""),
        (_ROOT, "mod orders; #[cfg(any())] mod check;"),
        (_TARGET, "#[cfg(any())] " + _DEF),
    ],
)
async def test_module_changes_repair_untouched_callers_in_both_directions(
    index: _Index, changed: str, content: str
) -> None:
    edges = await _edges(index)
    dependencies = {e.to_symbol_id for e in edges if e.edge_kind == "includes"}
    assert dependencies == {file_symbol_id(_ROOT), file_symbol_id(_TARGET)}
    assert [e.confidence for e in edges if e.edge_kind == "calls"] == [0.9]
    original = index.files.copy()
    index.files[changed] = content
    weak = await _repair(index, edges, changed, "b" * 40)
    assert [e.confidence for e in weak if e.edge_kind == "calls"] == [0.6]
    index.files = original
    restored = await _repair(index, weak, changed, "c" * 40)
    assert [e.confidence for e in restored if e.edge_kind == "calls"] == [0.9]
    assert {e.to_symbol_id for e in weak if e.edge_kind == "includes"} == dependencies
    assert len(index.metadata) == 3
    assert len(index.reads) == 4 + {_ROOT: 1, _TARGET: 2}.get(changed, 0)


async def test_both_module_layouts_trigger_repair_of_a_library_caller(index: _Index) -> None:
    index.files[_ROOT] = _MODS + _BODY.replace("accepted", "check::accepted")
    assert _TARGET in CommitDelta(touched_paths={"src/check/mod.rs"}).binding_paths
    index.files["src/check/mod.rs"] = _DEF
    assert [e.confidence for e in await _edges(index, _ROOT) if e.edge_kind == "calls"] == [0.6]
    assert not index.reads


async def test_absent_proof_cannot_remove_an_existing_edge(
    index: _Index, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(gitrepo, "blob_paths_at", AsyncMock(side_effect=gitrepo.GitError("offline")))
        assert await _grades(index) == [0.6]
        assert not index.reads
    index.keys.side_effect = TimeoutError()
    assert await _grades(index) == [0.6]


async def test_a_caller_at_the_call_budget_has_every_call_verified(index: _Index) -> None:
    index.files[_CHILD] = _IMPORT + "fn place() {\n" + "accepted(1);\n" * 64 + "}"
    assert await _grades(index) == [0.9] * 64
    assert len(index.metadata) == 1
    index.keys.assert_awaited_once()


async def test_call_and_source_budgets_bound_all_reads(
    index: _Index, monkeypatch: pytest.MonkeyPatch
) -> None:
    index.files[_CHILD] = _IMPORT + "fn place() {\n" + "accepted(1);\n" * 65 + "}"
    assert await _grades(index) == [0.6] * 65
    index.files[_CHILD] = _IMPORT + _BODY + " " * (128 * 1024)
    assert await _grades(index) == [0.6]
    assert not index.metadata
    index.files[_CHILD] = _IMPORT + _BODY
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 1024)
    index.files[_TARGET] += " " * 1024
    assert await _grades(index) == [0.6]
    assert len(index.metadata) == 1
    index.keys.assert_not_awaited()


def test_overlay_has_no_pinned_sibling_proof(index: _Index) -> None:
    caller = parse_rust(_CHILD, index.files[_CHILD].encode())
    overlay = pr_overlay._file_edges(caller, pr_overlay._Names(index.table))
    assert not overlay.failed
    assert [e.confidence for e in overlay.found] == [0.6]
    assert not index.metadata


async def test_competing_definition_ids_must_not_collapse_to_one_owner(index: _Index) -> None:
    index.table["accepted"].append(("another", "crate::check::accepted", "function"))
    assert await _grades(index) == [0.6]
    assert not index.metadata


async def test_normalized_parameter_name_blocks_an_import(index: _Index) -> None:
    index.files[_TARGET] = _DEF.replace("accepted", "booK")
    owner = parse_rust(_TARGET, index.files[_TARGET].encode())
    index.table = name_table(owner)
    index.keys.return_value[0].update(
        qualified_name=owner.symbols[0].qualified_name, symbol_id=owner.symbols[0].id
    )
    index.files[_CHILD] = (
        "use crate::check::booK; fn place(boo\u212a: fn(u8) -> bool) -> bool { booK(1) }"
    )
    assert [e.confidence for e in await _edges(index) if e.edge_kind == "calls"] == [0.6]
    assert not index.metadata


async def test_receiver_method_stays_weak_beside_a_proven_call(index: _Index) -> None:
    index.files[_TARGET] += "\nimpl Local { fn position(&self) -> u8 { 0 } }"
    index.table = name_table(parse_rust(_TARGET, index.files[_TARGET].encode()))
    index.files[_CHILD] = _IMPORT + "fn submit(v: Foreign) -> bool { accepted(v.position()) }"
    calls = {
        e.to_qualified_name: e.confidence for e in await _edges(index) if e.edge_kind == "calls"
    }
    assert calls == {"crate::check::accepted": 0.9, "crate::check::Local::position": 0.6}


async def test_losing_the_module_replaces_the_grade_and_then_retires_the_call(
    index: _Index,
) -> None:
    store = AsyncMock()
    store.live_edges_for_path.return_value = []
    for revision in ("a", "b", "c"):
        if revision == "b":
            index.files[_ROOT] = 'mod orders; #[path="alternate.rs"] mod check;'
        if revision == "c":
            index.table.clear()
        sha = revision * 40
        calls = [e for e in await _edges(index, revision=sha) if e.edge_kind == "calls"]
        stats = FileIngestStats(path=_CHILD)
        await write_edge_diff(store, "o", "rust", _CHILD, calls, sha, stats)
        table, rows = store.insert_rows.call_args.args
        assert table == "code_edges" and len(rows) == 1
        if revision == "c":
            assert stats.edges_tombstoned == 1 and rows[0]["tombstoned_at"] is not None
        else:
            assert rows[0]["confidence"] == (0.9 if revision == "a" else 0.6)
            assert rows[0]["indexed_commit"] == sha
            store.live_edges_for_path.return_value = rows


@pytest.mark.parametrize("count", [3, 4])
async def test_modules_share_one_path_probe_and_one_owner_read(index: _Index, count: int) -> None:
    modules = {}
    rows = []
    imports, calls = [], []
    for i in range(count):
        path = f"src/policy{i}.rs"
        modules[path] = _DEF.replace("accepted", f"accepted{i}")
        index.files[_ROOT] += f"mod policy{i};\n"
        imports.append(f"use crate::policy{i}::accepted{i};")
        calls.append(f"accepted{i}(1);")
        item = parse_rust(path, modules[path].encode())
        index.table.update(name_table(item))
        row = index.keys.return_value[0]
        rows.append(
            dict(
                row,
                path=path,
                qualified_name=item.symbols[0].qualified_name,
                symbol_id=item.symbols[0].id,
            )
        )
    index.live.update(modules)
    index.files.update(modules)
    index.keys.return_value = rows
    index.files[_CHILD] = "\n".join([*imports, "fn place() {", *calls, "}"])
    edges = await _edges(index)
    assert [e.confidence for e in edges if e.edge_kind == "calls"] == [
        0.9 if count == 3 else 0.6
    ] * count
    if count == 3:
        assert len(index.metadata) == 1 and len(index.metadata[0]) == 10
        assert len(index.reads) == 4
        index.keys.assert_awaited_once()
    else:
        assert not index.metadata
        index.keys.assert_not_awaited()
