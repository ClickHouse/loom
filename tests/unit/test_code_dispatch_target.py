"""A selected name can lead to one imported definition, still outside the call graph."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.symbol import boundaries
from server.code.app.symbol.flow import _Read
from server.code.domain.extract.treesitter import file_symbol_id
from server.code.domain.git_blob import blob_sha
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
                chunk_count=1,
                index_error="",
                lang="python",
            )
            for path in paths
            if path in texts
        }

    graph.file_rows_for_paths = metadata

    async def source(git_dir: str, commit: str, path: str, *, max_bytes: int) -> bytes:
        assert git_dir == "mirror" and commit == SHA and max_bytes <= 32768
        return texts[path].encode()

    monkeypatch.setattr("server.code.app.index.gitrepo.show_file", source)
    monkeypatch.setattr(
        "server.code.app.index.mirrors.present_dir", AsyncMock(return_value="mirror")
    )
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
        "drift",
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
    elif change == "drift":
        monkeypatch.setattr(
            "server.code.app.index.gitrepo.show_file", AsyncMock(return_value=b"changed")
        )
    assert not await _site(graph)


async def test_drift_discards_the_candidate_and_site(graph: Any, modules: dict[str, str]) -> None:
    graph.drift = True
    result = await boundaries.dispatch_boundaries(
        graph, "o", "n", [graph.rows[-1]], op="code.callers"
    )
    assert result == {}


async def test_exact_verdicts_do_not_pay_for_a_location(
    graph: Any, modules: dict[str, str]
) -> None:
    assert not await _site(graph, "code.verify")
    graph.edges_for_symbols.assert_not_awaited()


async def test_module_ending_without_a_newline(graph: Any, modules: dict[str, str]) -> None:
    modules[_OWNER] = _OWNER_TEXT.rstrip("\\n")
    modules[_ITEM] = _ITEM_TEXT.rstrip("\\n")
    assert await _site(graph) == dict(path=_ITEM, line=3, import_line=2, head=SHA)
