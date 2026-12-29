"""A selected name can lead to one imported definition, still outside the call graph."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.symbol import boundaries
from server.code.app.symbol.flow import _Read
from server.code.domain.extract.treesitter import file_symbol_id
from server.code.domain.git_blob import blob_sha
from server.embedding.embedder import served_model_label
from server.settings import settings
from tests.unit.test_code_edit_flow import SHA, graph

__all__ = ["graph"]

_OWNER = "src/jobs/run.py"
_ITEM = "src/jobs/work.py"
_CALL = '    run = {"later": delay, "now": work}\n    return run["now"](task)'
_BODY = "def launch():\n" + _CALL + "\n"
_OWNER_TEXT = "from jobs.other import delay\nfrom jobs.work import work\n" + "\n" * 7 + _BODY
_ITEM_TEXT = '"""Workers."""\n\ndef work(task):\n    return task\n'


@pytest.fixture
def modules(graph: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.setattr(boundaries, "_BOUND_S", 5)
    monkeypatch.setattr(boundaries, "effective_budget_ms", lambda *_: 10000)
    graph.node("launch", _CALL, path=_OWNER)
    graph.edges_for_symbols = AsyncMock(
        return_value=[
            dict(
                from_symbol_id=file_symbol_id(_OWNER),
                to_symbol_id=file_symbol_id(_ITEM),
                path=_OWNER,
                from_qualified_name=_OWNER,
                to_qualified_name=_ITEM,
                edge_kind="includes",
                tier="treesitter",
                indexed_commit=SHA,
            )
        ]
    )
    texts = {_OWNER: _OWNER_TEXT, _ITEM: _ITEM_TEXT}

    async def metadata(org: str, ns: str, paths: list[str]) -> dict[str, Any]:
        assert (
            (org, ns) == ("o", "n")
            and len(paths) <= 64
            and all(p.startswith("src/") for p in paths)
        )
        return {
            path: dict(
                indexed_commit=SHA,
                blob_sha=blob_sha(texts[path].encode()),
                loc=texts[path].count("\n") + 1,
                chunk_count=2,
                index_error="",
                lang="python",
            )
            for path in paths
            if path in texts
        }

    graph.file_rows_for_paths = metadata

    monkeypatch.setattr(settings, "embedding_model", "text-embedding-3-small")

    async def chunks(
        org: str, ns: str, path: str, start: int, end: int, model: str, *, with_revision: bool
    ) -> list[dict[str, Any]]:
        text = texts[path]
        assert (org, ns, start, end) == ("o", "n", 1, text.count("\n") + 1)
        assert with_revision and model == served_model_label(settings.embedding_model)
        lines = text.splitlines(keepends=True)
        split = 9 if path == _OWNER else 2
        return [
            dict(
                kind=kind,
                content="".join(lines[a:b]),
                start_line=a + 1,
                end_line=b,
                indexed_commit=SHA,
            )
            for a, b, kind in (
                (0, min(split, len(lines)), "file_header"),
                (split, len(lines), "function"),
            )
            if b > a
        ]

    graph.source_chunks_for_span = chunks
    graph.edges_for_symbols.return_value[0]["confidence"] = 1.0
    return texts


async def _site(graph: Any, op: str = "code.callers") -> dict[str, Any]:
    result = await boundaries.dispatch_boundaries(graph, "o", "n", [graph.rows[-1]], op=op)
    (site,) = result["boundaries"]
    assert site["key"] == "now" and site["line"] == 12 and site["owner"] == "launch"
    selection = site["selection"]
    assert selection["name"] == "work" and selection["line"] == 11
    return dict(selection.get("candidate", {}))


@pytest.mark.parametrize("op", ["code.callers", "code.callees"])
@pytest.mark.parametrize("module", ["jobs.work", ".work"])
async def test_dispatch_definition(
    graph: Any, modules: dict[str, str], op: str, module: str
) -> None:
    modules[_OWNER] = _OWNER_TEXT.replace("jobs.work", module)
    assert await _site(graph, op) == dict(path=_ITEM, line=3, import_line=2, head=SHA)
    graph.edges_for_symbols.assert_awaited_once()
    args, kwargs = graph.edges_for_symbols.await_args
    assert args == ("o", "n", [file_symbol_id(_OWNER)])
    assert kwargs["edge_kinds"] == ["includes"] and kwargs["with_revision"]


@pytest.mark.parametrize(
    ("path", "text"),
    [
        (_OWNER, _OWNER_TEXT.replace("import work", "import store as work")),
        (_OWNER, _OWNER_TEXT.replace("jobs.work", "unknown")),
        (_OWNER, _OWNER_TEXT + "work=delay\n"),
        (_OWNER, _OWNER_TEXT + "from jobs.other import *\n"),
        (_OWNER, _OWNER_TEXT.replace("from jobs.work", "if flag: from jobs.work")),
        (_OWNER, _OWNER_TEXT.replace('"now": work', '"now": delay')),
        (_OWNER, _OWNER_TEXT.replace("def launch", "def save")),
        (_OWNER, _OWNER_TEXT + "def other():\n    global work\n    work=delay\n"),
        (_OWNER, _OWNER_TEXT + "\n" * 300),
        (_ITEM, _ITEM_TEXT.replace("def work", "def save")),
        (_ITEM, _ITEM_TEXT.replace("def work", "@wrapper\ndef work")),
        (_ITEM, _ITEM_TEXT + _ITEM_TEXT),
        (_ITEM, _ITEM_TEXT + "work=None\n"),
        (_ITEM, "from .another import work\n"),
        (_ITEM, "class Owner:\n    def work(self): return 1\n"),
        (_ITEM, "def work():\n    return (\n"),
        (_ITEM, _ITEM_TEXT + "#" + "x" * 40000),
        ("src/src/jobs/work.py", _ITEM_TEXT),
        ("src/jobs/work/__init__.py", _ITEM_TEXT),
    ],
)
async def test_only_an_unambiguous_direct_import_can_supply_a_candidate(
    graph: Any, modules: dict[str, str], path: str, text: str
) -> None:
    modules[path] = text
    assert not await _site(graph)


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "older",
        "other",
        "capped",
        "wrong_id",
        "wrong_owner",
        "wrong_kind",
        "denied",
        "overdue",
        "failing",
    ],
)
async def test_unavailable_import_proof_leaves_the_selection_only(
    graph: Any, modules: dict[str, str], monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    edge = graph.edges_for_symbols.return_value[0]
    if change == "missing":
        graph.edges_for_symbols.return_value = []
    elif change == "older":
        edge["indexed_commit"] = "c" * 40
    elif change == "other":
        edge["to_qualified_name"] = "outside/work.py"
    elif change == "capped":
        graph.edges_for_symbols.return_value = [edge.copy() for _ in range(64)]
    elif change == "wrong_id":
        edge["to_symbol_id"] = "other"
    elif change == "wrong_owner":
        edge["path"] = "arbitrary.py"
    elif change == "wrong_kind":
        edge["edge_kind"] = "calls"
    elif change == "denied":
        monkeypatch.setattr(_Read, "allowed", lambda s, p: p != _ITEM)
    elif change == "overdue":
        graph.edges_for_symbols.side_effect = TimeoutError
    elif change == "failing":
        graph.edges_for_symbols.side_effect = RuntimeError("busy")
    graph.file_rows_for_paths = AsyncMock(wraps=graph.file_rows_for_paths)
    assert not await _site(graph)
    assert graph.file_rows_for_paths.await_args.args[2] == [_OWNER]


async def test_drift_discards_the_candidate_and_site(graph: Any, modules: dict[str, str]) -> None:
    graph.drift = True
    result = await boundaries.dispatch_boundaries(
        graph, "o", "n", [graph.rows[-1]], op="code.callers"
    )
    assert result == {}


@pytest.mark.parametrize(
    ("spec", "appears", "drift"),
    [
        (".work", "src/jobs/work/__init__.py", True),
        ("jobs.work", "src/src/jobs/work.py", True),
        ("work", "src/jobs/__init__.py", True),
        (".work", "src/jobs/__init__.py", False),
        ("jobs.work", "jobs/work.py", False),
    ],
)
async def test_dispatch_rechecks_the_import_scope(
    graph: Any, modules: dict[str, str], spec: str, appears: str, drift: bool
) -> None:
    modules[_OWNER] = _OWNER_TEXT.replace("jobs.work", spec)
    original = graph.file_rows_for_paths
    reads: list[set[str]] = []

    async def metadata(org: str, ns: str, paths: list[str]) -> dict[str, Any]:
        reads.append(set(paths))
        rows: dict[str, Any] = await original(org, ns, paths)
        if _ITEM in paths:
            # The indexed head and generation stay fixed across the two reads.
            modules[appears] = _ITEM_TEXT
        return rows

    graph.file_rows_for_paths = metadata
    result = await boundaries.dispatch_boundaries(
        graph, "o", "n", [graph.rows[-1]], op="code.callers"
    )
    if drift:
        assert result == {}
    else:
        assert result["boundaries"][0]["selection"]["candidate"]["path"] == _ITEM
    owner, imports, final = reads
    assert (appears in imports) is drift
    assert final == owner | imports


async def test_import_cannot_treat_another_owner_as_an_absent_marker(
    graph: Any, modules: dict[str, str]
) -> None:
    marker = "src/jobs/__init__.py"
    graph.node("setup", path=marker)
    modules[marker] = "\n" * 9 + graph.sources["setup"]
    modules[_OWNER] = _OWNER_TEXT.replace("jobs.work", "work")
    original = graph.file_rows_for_paths

    async def metadata(org: str, ns: str, paths: list[str]) -> dict[str, Any]:
        rows: dict[str, Any] = await original(org, ns, paths)
        if _ITEM in paths and _OWNER not in paths:
            rows.pop(marker)
        return rows

    graph.file_rows_for_paths = metadata
    result = await boundaries.dispatch_boundaries(
        graph, "o", "n", graph.rows[-2:], op="code.callers"
    )
    (site,) = result["boundaries"]
    assert site["selection"] == {"name": "work", "line": 11}


async def test_exact_verdicts_do_not_pay_for_a_location(
    graph: Any, modules: dict[str, str]
) -> None:
    assert not await _site(graph, "code.verify")
    graph.edges_for_symbols.assert_not_awaited()


async def test_module_ending_without_a_newline(graph: Any, modules: dict[str, str]) -> None:
    modules[_OWNER] = _OWNER_TEXT.rstrip("\n")
    modules[_ITEM] = _ITEM_TEXT.rstrip("\n")
    assert await _site(graph) == dict(path=_ITEM, line=3, import_line=2, head=SHA)


@pytest.mark.parametrize(
    "change", ["old", "missing", "gap", "mismatch", "repeat", "overlap", "no_model"]
)
async def test_candidate_requires_complete_current_text(
    graph: Any, modules: dict[str, str], monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    original = graph.source_chunks_for_span

    async def changed(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = await original(*args, **kwargs)
        if args[2] != _ITEM:
            return rows
        if change == "old":
            rows[0]["indexed_commit"] = "c" * 40
        elif change == "missing":
            return []
        elif change == "gap":
            rows.pop(0)
        elif change == "mismatch":
            rows[0]["content"] = "# changed\n\n"
        elif change == "repeat":
            return rows * 12
        elif change == "overlap":
            rows.append(dict(rows[0], content="# changed\n\n"))
        return rows

    if change == "no_model":
        monkeypatch.setattr(settings, "embedding_model", "")
    graph.source_chunks_for_span = changed
    assert not await _site(graph)


@pytest.mark.parametrize("spec", ["work", ".work", "jobs.work"])
async def test_a_sibling_include_can_belong_to_another_import(
    graph: Any, modules: dict[str, str], spec: str
) -> None:
    # The first import supplies a file edge to .work. Inside a package,
    # an absolute import of work must not borrow that edge.
    modules["src/jobs/__init__.py"] = ""
    modules[_ITEM] += "\ndef delay(task): return task\n"
    modules[_OWNER] = _OWNER_TEXT.replace("jobs.other", ".work").replace("jobs.work", spec)
    expected = {} if spec == "work" else dict(path=_ITEM, line=3, import_line=2, head=SHA)
    assert await _site(graph) == expected
