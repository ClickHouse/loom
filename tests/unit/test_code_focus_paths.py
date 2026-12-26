"""Active files break near ties in one request. They never suppress evidence."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from server.code.api.models_grep import CodeGrepInput
from server.code.api.models_search import CodeSearchInput
from server.code.app import search_cursor, search_memo
from server.code.app.grep import _grep_params_hash, _matching_lines
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.app.search.window import _order_window
from server.code.domain.focus import PathFocus
from server.code.domain.units import CodeUnit
from server.settings import settings

_PATH = "src/cart/run.py"


@pytest.mark.parametrize(
    "paths",
    [
        [""],
        ["/tmp/log"],
        ["../outside"],
        ["."],
        ["C:/temp"],
        ["bad\npath"],
        ["a" * 1025],
        ["x"] * 21,
    ],
)
def test_invalid_or_excessive_paths(paths: list[str]) -> None:
    with pytest.raises(ValidationError):
        CodeSearchInput(query="trace invoice total", focus_paths=paths)
    with pytest.raises(ValidationError):
        CodeGrepInput(pattern="total", focus_paths=paths)


def _unit(path: str, score: float) -> CodeUnit:
    return CodeUnit(unit_id=path, path=path, score=score)


def test_exact_directory_no_prefix_siblings_and_no_root_boost() -> None:
    focus = PathFocus([_PATH, "root.py"])
    assert [
        focus.priority(p) for p in [_PATH, "src/cart/write.py", "src/cart2/foo.py", "other.py"]
    ] == [0, 1, 2, 2]
    head = [_unit("src/cart2/log.py", 1), _unit(_PATH, 0.95)]
    assert focus.near_ties(head) == (head, 0, 0)
    head[1].score = 0.96
    assert focus.near_ties(head) == (head[::-1], 1, 0)
    head.append(_unit("root.py", 0.96))
    assert focus.near_ties(head) == ([head[1], head[0], head[2]], 1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "guard",
    [
        "plain",
        "picked",
        "reranked",
        "exact",
        "file",
        "definition",
        "abstain",
        "partial",
        "constrained",
    ],
)
async def test_focus_only_changes_plain_relevance_pools(
    monkeypatch: pytest.MonkeyPatch, guard: str
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    result = CodeSearchResult()
    st = _SearchState(
        result,
        result.retrieval_work,
        "model",
        None,
        guard == "constrained",
        "hybrid",
        "hybrid",
        True,
        True,
    )
    units = [_unit("src/distant.py", 1), _unit(_PATH, 0.98)]
    if guard == "picked":
        result.pick_confidence = "low"
    if guard == "reranked":
        st.reranked = frozenset([units[0].unit_id])
    if guard == "exact":
        st.shape = "symbol"
    if guard == "definition":
        st.definition_rows = [{"chunk_id": "unit"}]
    if guard == "abstain":
        result.abstain = True
    if guard == "partial":
        result.connectivity_gap = "connectivity: read limit"
    ordered = await _order_window(
        None,
        "org",
        "ns",
        st,
        units,
        query="find src/cart.py" if guard == "file" else "trace invoice total",
        top_k=1,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        focus_paths=[_PATH],
    )
    assert ordered == result.pool == (units[::-1] if guard == "plain" else units)
    assert st.work.get("focus_swaps", 0) == int(guard == "plain")
    assert _PATH not in str(st.work)


def test_cursor_hash_and_memo_are_scoped_to_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_search_memo_enabled", True)
    plain = CodeSearchInput(query="trace invoice total")
    focused = plain.model_copy(update={"focus_paths": [_PATH, "b.py"]})
    assert search_memo.enabled(plain) and not search_memo.enabled(focused)

    def digest(paths: list[str]) -> tuple[str, str]:
        return (
            search_cursor.params_hash(
                plain.model_copy(update={"focus_paths": paths}), rerank="none", embedding_model="m"
            ),
            _grep_params_hash(CodeGrepInput(pattern="total", focus_paths=paths)),
        )

    assert digest([_PATH, "b.py"]) == digest(["b.py", _PATH, _PATH])
    assert all(a != b for a, b in zip(digest([]), digest([_PATH]), strict=True))


def test_grep_keeps_seen_set_batch_priority_and_line_order() -> None:
    paths = ["src/cart2/a.py", "src/cart/find.py", _PATH, "src/other.py"]
    chunks: list[dict[str, Any]] = [
        dict(path=p, scope="", content="needle\nneedle", start_line=1, end_line=2) for p in paths
    ]
    request = CodeGrepInput(pattern="needle", focus_paths=[_PATH], exclude_unit_ids=[paths[-1]])
    hits, capped = _matching_lines(chunks, {}, request, None, 50)
    assert not capped
    assert [(h["path"], h["line"]) for h in hits] == [
        (p, n) for p in paths[:3][::-1] for n in [1, 2]
    ]
    batch = request.model_copy(update={"pattern": ["needle", "other"]})
    plain = request.model_copy(update={"focus_paths": []})
    assert (
        _matching_lines(chunks, {}, batch, None, 50)[0]
        == _matching_lines(chunks, {}, plain, None, 50)[0]
    )
    assert [c["path"] for c in chunks] == paths
