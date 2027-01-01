"""One file can supply both a Go wrapper and its implementation."""

from __future__ import annotations

from typing import Any, cast

import pytest

from server.code.app.search import search
from server.code.app.search.go_delegation import place_forwarded
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.domain.units import (
    CodeUnit,
    budget_units,
    estimate_json_tokens,
    estimate_unit_tokens,
)
from server.settings import settings
from server.transport.lean_results import mcp_op_result
from tests.unit.code_search_world import ChunkRepo, Embedder, chunk_row

_QUERY = "I call Queue.Writer() on a child with no writer. Which writer does it return?"
_PATH = "queue.go"
_OWNER = "pkg::Queue::"
_WRAPPER = "func (q *Queue) Writer() io.Writer {\n\treturn q.lookup(os.Stderr)\n}\n"
_HELPER = (
    "func (s *Queue) lookup(writer io.Writer) io.Writer {\n"
    "\tif s.writer != nil {\n\t\treturn s.writer\n\t}\n\treturn writer\n}\n"
)


def _row(name: str, source: str, rank: int, path: str = _PATH) -> dict[str, Any]:
    line = rank * 20
    row = chunk_row(name, path, _OWNER + name, line, lex_score=10 - rank, distance=rank / 10)
    return {**row, "content": source, "end_line": line + source.count("\n") - 1}


class _Queue(ChunkRepo):
    async def symbols_named(self, *args: Any, **kw: Any) -> list[dict[str, Any]]:
        return []

    async def definition_chunks(self, *args: Any, **kw: Any) -> list[dict[str, Any]]:
        return []

    async def pr_corpus_stats(
        self, org: str, ns: str, tokens: list[str], **kw: Any
    ) -> tuple[list[int], int]:
        return [0] * len(tokens), 0

    chunks = (
        _row("Writer", _WRAPPER, 1),
        _row("Open", "func (q *Queue) Open() { q.writer = nil }\n", 2, "open.go"),
        _row("Reset", "func (q *Queue) Reset() { q.writer = nil }\n", 3),
        _row("Stop", "func (q *Queue) Stop() { q.writer = nil }\n", 4, "stop.go"),
        _row("Close", "func (q *Queue) Close() { q.writer = nil }\n", 5, "close.go"),
        _row("lookup", _HELPER, 6),
    )

    async def lexical_search_chunks(self, *args: Any, **kw: Any) -> list[dict[str, Any]]:
        return [dict(row) for row in self.chunks]

    async def vector_search_chunks(self, *args: Any, **kw: Any) -> list[dict[str, Any]]:
        return [dict(row) for row in self.chunks]


async def test_a_tight_page_keeps_both_the_wrapper_and_its_implementation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", True)
    chunks = [
        {
            **row,
            "content": row["content"].replace(
                "{ q.writer", "{ q.stats.RecordReset(q.writer); q.writer"
            ),
        }
        for row in _Queue.chunks
    ]
    monkeypatch.setattr(_Queue, "chunks", chunks)

    async def find(budget: int) -> CodeSearchResult:
        return await search(
            cast(Any, _Queue()),
            "acme",
            "code-q",
            query=_QUERY,
            top_k=5,
            bodies="auto",
            token_budget=budget,
            embedding_model="q",
            embedder=Embedder(),
            rerank_endpoint="none",
        )

    full = await find(0)
    cards, _ = budget_units(full.units, 0, bodies="none")
    expected = [full.units[0], *cards[1:-1], full.units[-1]]
    cap = sum(map(estimate_unit_tokens, expected))
    assert not budget_units(full.units, cap)[0][-1].body
    limited = await find(cap)
    assert limited.units[0] == full.units[0]
    assert limited.units[-1] == full.units[-1]
    assert limited.units == expected
    assert limited.tokens_returned == cap
    assert limited.pool == full.pool


async def test_a_quoted_path_argument_cannot_change_the_go_cursor_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", True)
    queue = _Queue()
    wrapper = _WRAPPER.replace("Writer()", "Writer(path string)")
    monkeypatch.setattr(queue, "chunks", (_row("Writer", wrapper, 1), *queue.chunks[1:]))
    result = await search(
        cast(Any, queue),
        "acme",
        "code-q",
        query='What does Queue.Writer("config.json") return when the queue has no writer?',
        top_k=5,
        bodies="auto",
        embedding_model="q",
        embedder=Embedder(),
        rerank_endpoint="none",
    )
    assert [u.unit_id for u in result.units] == ["Writer", "Open", "Stop", "Close", "Reset"]
    assert result.pool[5].unit_id == "lookup"
    assert "forwarded" not in result.score_explanation


@pytest.mark.parametrize("query", [_QUERY, "I call Queue.Writer() on a child. What wraps it?"])
@pytest.mark.parametrize("first, later", [("auto", "auto"), ("auto", "none"), ("none", "auto")])
async def test_the_helper_uses_a_second_slot_from_its_own_file(
    monkeypatch: pytest.MonkeyPatch,
    query: str,
    first: str,
    later: str,
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", True)
    result = await search(
        cast(Any, _Queue()),
        "acme",
        "code-q",
        query=query,
        top_k=5,
        bodies=first,
        embedding_model="q",
        embedder=Embedder(),
        rerank_endpoint="none",
    )
    assert [u.unit_id for u in result.units] == ["Writer", "Open", "Stop", "Close", "lookup"]
    assert [u.unit_id for u in result.pool] == [
        "Writer",
        "Open",
        "Stop",
        "Close",
        "lookup",
        "Reset",
    ]
    assert "forwarded" in result.score_explanation
    if first == "none":
        assert all(not unit.body for unit in result.units)
    rebuilt = await search(
        cast(Any, _Queue()),
        "acme",
        "code-q",
        query=query,
        top_k=6,
        page_offset=5,
        bodies=later,
        embedding_model="q",
        embedder=Embedder(),
        rerank_endpoint="none",
    )
    assert [u.unit_id for u in rebuilt.pool] == [u.unit_id for u in result.pool]
    assert [u.unit_id for u in rebuilt.units] == ["Reset"]
    if later == "none":
        assert not rebuilt.units[0].body


@pytest.mark.parametrize("duplicate", ["Writer", "lookup", "Reset"])
async def test_a_retry_that_refills_a_duplicate_keeps_the_go_page_order(
    monkeypatch: pytest.MonkeyPatch, duplicate: str
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", True)
    queue = _Queue()
    source = next(row["content"] for row in queue.chunks if row["chunk_id"] == duplicate)
    extra = {**_row(duplicate, source, 7), "chunk_id": "extra"}
    monkeypatch.setattr(queue, "chunks", (*queue.chunks, extra))

    async def find(depth: int, offset: int) -> CodeSearchResult:
        return await search(
            cast(Any, queue),
            "acme",
            "code-q",
            query=_QUERY,
            top_k=depth,
            page_offset=offset,
            embedding_model="q",
            embedder=Embedder(),
            rerank_endpoint="none",
        )

    first = await find(5, 0)
    retry = await find(7, 5)
    pair = ["lookup", "Reset"] if duplicate == "Reset" else ["Reset", "lookup"]
    expected = ["Writer", "Open", "Stop", "Close", *pair, "extra"]
    assert [u.unit_id for u in first.units + retry.units] == expected
    assert [u.unit_id for u in first.pool] == expected[:-1]
    assert [u.unit_id for u in retry.pool] == expected
    assert ("forwarded" in first.score_explanation) == (duplicate == "Reset")


def _units() -> list[CodeUnit]:
    return [
        CodeUnit(
            unit_id=row["chunk_id"],
            path=row["path"],
            body=row["content"],
            symbol=row["scope"],
            start_line=row["start_line"],
            end_line=row["end_line"],
            kind="function",
            via="both",
            score=0.04,
        )
        for row in (*_Queue.chunks[:4], _Queue.chunks[-1])
    ]


def _places(rows: list[CodeUnit], **options: Any) -> list[dict[str, Any]]:
    raw = {
        "results": [r.model_dump(mode="json") for r in rows],
        "route": "hybrid",
        "has_more": True,
    }
    out = mcp_op_result("code.search", raw, {"query": _QUERY, **options}, None)
    return cast(list[dict[str, Any]], out["results"])


@pytest.mark.parametrize("first", [False, True])
def test_go_call_site_uses_the_physical_line_and_preserves_all_five_places(first: bool) -> None:
    rows = _units()
    rows[0].body = "Writer returns the configured writer.\n" + _WRAPPER
    if first:
        rows[0], rows[-1] = rows[-1], rows[0]
    result = _places(rows)
    assert [r["symbol"] for r in result] == [r.symbol for r in rows]
    helper, wrapper = (result[0], result[-1]) if first else (result[-1], result[0])
    assert wrapper["body"] == _WRAPPER
    assert helper["body"] == _HELPER
    assert helper["reason"] == "both, called by Writer at line 21"
    assert estimate_json_tokens(result) <= estimate_json_tokens(_places(rows, token_budget=0))


def _state() -> _SearchState:
    return _SearchState(
        result=CodeSearchResult(),
        work={},
        model="q",
        scope=None,
        constrained=False,
        shape="issue",
        legs_mode="hybrid",
        run_lexical=True,
        run_vector=True,
        fusion_signals=True,
    )


def _pool() -> list[CodeUnit]:
    pool = _units()
    pool.insert(
        4,
        pool[1].model_copy(
            update={
                "unit_id": "Close",
                "symbol": _OWNER + "Close",
                "path": "close.go",
            }
        ),
    )
    for i, unit in enumerate(pool):
        unit.score = 1 / (i + 2)
    return pool


def test_the_swap_preserves_the_input_and_the_locations_of_other_files() -> None:
    pool = _pool()
    pool[-1].via = "vector"
    pool[-1].vector_rank = 22
    snapshot = [u.model_copy(deep=True) for u in pool]
    ordered = place_forwarded(_state(), pool, _QUERY)
    assert pool == snapshot
    assert [u.path for u in ordered] == [u.path for u in pool]
    assert [u.score for u in ordered] == [u.score for u in pool]
    assert ordered[2].unit_id == "lookup" and ordered[2].vector_rank == 22
    assert ordered[-1].unit_id == "Reset"


@pytest.mark.parametrize(
    "index,update",
    [
        (-1, {"path": "other.go"}),
        (-1, {"body": _HELPER.replace("*Queue", "*Other")}),
        (0, {"body": _WRAPPER.replace("q.lookup", "other.lookup")}),
        (0, {"body": _WRAPPER.replace("os.Stderr", "log.Writer()")}),
        (0, {"body": _WRAPPER.replace("return ", "")}),
        (0, {"body": _WRAPPER.replace("return ", "q.flush(); return ")}),
        (0, {"body": _WRAPPER.replace("Writer()", "Open()")}),
        (-1, {"body": _HELPER.replace("(s *Queue) ", "")}),
        (-1, {"kind": "class_skeleton"}),
        (-1, {"elided": True}),
        (2, {"symbol": _OWNER + "lookup#2"}),
        (2, {"symbol": _OWNER + "Writer#2"}),
        (-1, {"granularity": "window"}),
        (2, {"namespace": "private"}),
        (-1, {"start_line": 20, "end_line": 25}),
    ],
)
def test_only_an_unambiguous_direct_call_can_move_or_explain_a_helper(
    index: int,
    update: dict[str, Any],
) -> None:
    st, pool = _state(), _pool()
    pool[index] = pool[index].model_copy(update=update)
    assert place_forwarded(st, pool, _QUERY) is pool
    assert not st.result.score_explanation_extra
    assert "called by" not in _places(pool)[-1].get("reason", "")


@pytest.mark.parametrize(
    "query",
    [
        "What do Queue.Writer() and Queue.Reset() do?",
        "Which methods call Queue.Writer()?",
        "Which methods call the Queue.Writer() method?",
        "Which functions call into Queue.Writer()?",
        "What are the direct calls to Queue.Writer() after a reset?",
        "What methods have a call to Queue.Writer()?",
        "I am looking at Queue.Writer(). Which methods call it?",
        "I call Queue.Writer(). Which code calls this method?",
        "What does Queue.Writer() return after (*Queue).Reset(q)?",
        "Where is Queue.Writer defined?",
    ],
)
def test_other_questions_keep_the_order(query: str) -> None:
    pool = _pool()
    pool[2].body = "func (q *Queue) Reset() { q.writer = q.Writer() }\n"
    assert place_forwarded(_state(), pool, query) is pool
    assert "called by" not in _places(pool, query=query)[-1].get("reason", "")


@pytest.mark.parametrize("callback", [False, True])
def test_do_not_trade_a_dependency_for_the_method_that_uses_it(callback: bool) -> None:
    pool = _pool()
    pool[2].symbol = _OWNER + "FallbackWriter"
    pool[2].body = "func (q *Queue) FallbackWriter() io.Writer { return os.Stdout }\n"
    if callback:
        pool[0].body = _WRAPPER.replace("os.Stderr", "q.FallbackWriter")
        pool[-1].body = _HELPER.replace("writer io.Writer", "fallback func() io.Writer").replace(
            "return writer", "return fallback()"
        )
    else:
        pool[-1].body = _HELPER.replace("return writer", "return s.FallbackWriter()")
    assert place_forwarded(_state(), pool, _QUERY) is pool


def test_an_unqualified_method_in_the_question_stays_on_the_page() -> None:
    pool = _pool()
    question = "What does Queue.Writer() return after I call Reset?"
    assert place_forwarded(_state(), pool, question) is pool


@pytest.mark.parametrize(
    "question",
    [
        "What do I get if I call the Queue.Writer() method?",
        "When does Queue.Writer() use the writer set on the child?",
        "I set a writer on the child. Does Queue.Writer() use it?",
        "If a writer is configured, when does Queue.Writer() use it?",
        _QUERY,
    ],
)
def test_behavior_questions_keep_the_wrapper_and_its_helper(question: str) -> None:
    pool = _pool()
    assert place_forwarded(_state(), pool, question)[2].unit_id == "lookup"
    assert "called by" in _places(pool, query=question)[-1]["reason"]


@pytest.mark.parametrize(
    "reason",
    ["partial", "single leg", "test file", "no spare", "reranked", "disabled", "too many lines"],
)
def test_an_ineligible_search_keeps_the_ordinary_pool(
    reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    st, pool = _state(), _pool()
    if reason == "partial":
        st.result.legs_timed_out.append("lexical")
    if reason == "single leg":
        pool[0].via = "lexical"
    if reason == "test file":
        for unit in pool:
            unit.path = "queue_test.go"
    if reason == "no spare":
        pool[2].path = "reset.go"
    if reason == "reranked":
        st.reranked = frozenset({pool[2].unit_id})
    if reason == "disabled":
        monkeypatch.setattr(settings, "code_search_places_source_max_lines", 0)
    if reason == "too many lines":
        monkeypatch.setattr(settings, "code_search_places_source_max_lines", 3)
    assert place_forwarded(st, pool, _QUERY) is pool
    assert not st.result.score_explanation_extra


def test_a_large_helper_keeps_its_ordinary_match() -> None:
    rows = _units()
    rows[-1].body = _HELPER.replace("return writer", "// " + "writer " * 400 + "\n\treturn writer")
    rows[-1].end_line += 1
    result = _places(rows)
    assert [r["symbol"] for r in result] == [r.symbol for r in rows]
    assert "body" not in result[-1]
    assert "called by" not in result[-1].get("reason", "")
    assert result[-1]["lines"] == _places(rows, token_budget=0)[-1]["lines"]
