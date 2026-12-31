"""File reads for the implementation excerpts in code.ask."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest

from server.code.app import answers
from server.code.app.answers import _expand_mechanism
from server.code.app.search import CodeSearchResult
from server.code.domain.units import CodeUnit
from server.code.store.index import CodeRepo
from server.observability import degradations


class _Files:
    def __init__(self, paths: list[str]) -> None:
        self.symbol_reads = 0
        self.reads: list[tuple[str, str, str, str]] = []
        self.symbols: list[dict[str, Any]] = []
        self.rows: dict[str, list[dict[str, Any]]] = {}
        for i, path in enumerate(paths):
            name = f"parse_payload_{i}"
            symbol = dict(
                path=path,
                name=name,
                qualified_name=f"module::{name}",
                start_line=10 * i + 1,
                end_line=10 * i + 3,
            )
            self.symbols.append(symbol)
            self.rows.setdefault(path, []).append(
                dict(
                    scope=symbol["qualified_name"],
                    start_line=symbol["start_line"],
                    end_line=symbol["end_line"],
                    chunk_id=str(i),
                    content=f"body {i}",
                )
            )

    async def functions_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> list[dict[str, Any]]:
        self.symbol_reads += 1
        assert paths == list(self.rows)
        return self.symbols

    async def live_chunks_for_path(
        self, org: str, ns: str, path: str, model: str
    ) -> list[dict[str, Any]]:
        self.reads.append((org, ns, path, model))
        return self.rows[path]

    async def expand(self) -> list[CodeUnit]:
        return await _expand_mechanism(
            cast(CodeRepo, self),
            "org",
            "code-one",
            "How do we parse payload data?",
            [CodeUnit(path=p, unit_id=p) for p in self.rows],
            "local",
        )


async def test_interleaved_files_are_read_once_in_the_order_first_needed() -> None:
    files = _Files(["a.py", "b.py", "a.py", "b.py", "unused.py"])
    units = await files.expand()
    assert [u.body for u in units] == ["body 0", "body 1", "body 2", "body 3"]
    assert files.reads == [
        ("org", "code-one", "a.py", "local"),
        ("org", "code-one", "b.py", "local"),
    ]


async def test_a_miss_and_a_duplicate_keep_the_first_match_rule() -> None:
    files = _Files(["a.py", "b.py", "a.py", "a.py", "a.py"])
    rows = files.rows["a.py"]
    rows.pop(0)
    # An earlier enclosing row wins even with an exact name later. A second
    # candidate in this row must not emit the same chunk again.
    rows.insert(
        0, dict(scope="module", start_line=21, end_line=33, chunk_id="whole", content="enclosing")
    )
    units = await files.expand()
    assert [u.body for u in units] == ["body 1", "enclosing", "body 4"]
    assert [r[2] for r in files.reads] == ["a.py", "b.py"]


async def test_a_second_request_sees_a_changed_file() -> None:
    files = _Files(["a.py", "a.py"])
    before = await files.expand()
    files.rows["a.py"][1]["content"] = "edited"
    after = await files.expand()
    assert before[1].body == "body 1" and after[1].body == "edited"
    assert len(files.reads) == 2


async def test_a_failed_read_still_marks_the_answer_incomplete() -> None:
    class Unavailable(_Files):
        async def live_chunks_for_path(
            self, org: str, ns: str, path: str, model: str
        ) -> list[dict[str, Any]]:
            if path == "b.py":
                raise ConnectionError("file read failed")
            return await super().live_chunks_for_path(org, ns, path, model)

    with degradations.scoped():
        assert await Unavailable(["a.py", "a.py", "b.py"]).expand() == []
        assert degradations.current()


def _first() -> CodeUnit:
    return CodeUnit(
        unit_id="first",
        path="a.py",
        start_line=1,
        end_line=2,
        symbol="module::load_data",
        kind="function",
        body="def load_data():\n    return read()",
        lexical_rank=1,
        vector_rank=1,
    )


async def _expand_primary(
    files: _Files,
    question: str,
    *units: CodeUnit,
    limit: int = 0,
    history: bool = False,
    fill_cards: bool = True,
    constrained: bool = False,
    partial: bool = False,
    declaration_end: int = 2,
) -> list[CodeUnit]:
    unit = units[0]
    files.symbols.append(
        dict(
            path=unit.path,
            name="load_data",
            qualified_name=unit.symbol,
            start_line=1,
            end_line=declaration_end,
        )
    )
    ctx: Any = SimpleNamespace(
        repo=files, org="org", ns="code-one", model="local", question=question
    )
    retrieval = CodeSearchResult(
        units=list(units), constrained=constrained, epistemic="partial" if partial else ""
    )
    no_memory = AsyncMock(return_value=answers.MemoryContext())
    with patch.object(answers, "_inject_memory_context", no_memory):
        evidence = await answers._answer_context(
            ctx, retrieval, ["issue"] if history else [], limit, fill_cards
        )
    assert evidence.units[: len(units)] == list(units)
    return evidence.units[len(units) :]


async def test_one_distinct_term_cannot_match_any_implementation() -> None:
    files = _Files(["a.py"])
    assert await _expand_primary(files, "How do we parse parse?", _first()) == []
    assert files.symbol_reads == 0
    assert not files.reads


async def test_skip_weak_expansions_for_a_named_definition_both_searches_rank_first() -> None:
    for q in (
        "How does load_data() parse the payload?",
        "How does module.load_data parse the payload?",
        "How does api.load_data with read() parse the payload?",
        "I call load_data(). How does it parse the payload?",
    ):
        files = _Files(["a.py"])
        assert await _expand_primary(files, q, _first()) == []
        assert not files.reads


@pytest.mark.parametrize(
    "options",
    [
        {"limit": 5000},
        {"history": True},
        {"fill_cards": False},
        {"constrained": True},
        {"partial": True},
    ],
)
async def test_a_scoped_or_incomplete_request_keeps_its_expansions(options: dict[str, Any]) -> None:
    q = "How does load_data() parse the payload?"
    assert await _expand_primary(_Files(["a.py"]), q, _first(), **options)


@pytest.mark.parametrize(
    "question",
    [
        "How does the service parse the payload?",
        "How does .load_data() parse the payload?",
        "How does other.load_data() parse the payload?",
        "Which callers of load_data() parse the payload?",
        "Who calls load_data() to parse the payload?",
        "Does load_data() parse the payload after set_mode()?",
        "Which tests show how load_data() can parse the payload?",
        "Which docs show how load_data() can parse the payload?",
        "Does module.load_data or other.load_data parse the payload?",
    ],
)
async def test_a_missing_name_or_a_question_beyond_the_definition_keeps_expansion(
    question: str,
) -> None:
    assert await _expand_primary(_Files(["a.py"]), question, _first())


@pytest.mark.parametrize(
    "attrs",
    [
        {"kind": "class_skeleton"},
        {"symbol": "lib::Wrong::load_data"},
        {"elided": True},
        {"granularity": "window"},
        {"end_line": 9},
        {"body": "def load_data():\n" + "x" * 4000},
        {"lexical_rank": 2},
        {"vector_rank": 0},
        {"namespace": "other"},
        {"callees": [{"name": "parse_payload_0"}]},
        {"callees": [{"name": "module::parse_payload_0"}]},
        {"callees_truncated": True},
        {"body": "def load_data():\n    return parse_payload_0()"},
    ],
)
async def test_keep_helpers_when_the_first_match_is_incomplete_or_calls_them(
    attrs: dict[str, Any],
) -> None:
    q = "How does module.load_data parse the payload?"
    assert await _expand_primary(_Files(["a.py"]), q, _first().model_copy(update=attrs))


async def test_keep_expansion_for_overloads_and_stronger_matches() -> None:
    q = "How does load_data() parse the payload?"
    overload = _first().model_copy(update={"unit_id": "second"})
    assert await _expand_primary(_Files(["a.py"]), q, _first(), overload)
    files = _Files(["a.py"])
    files.symbols[0]["name"] = "parse_data_payload"
    assert await _expand_primary(files, q, _first())


@pytest.mark.parametrize(
    "query",
    [
        "Where is load_data() used to parse the payload?",
        "Which functions use load_data() to parse the payload?",
        "Which functions call load_data() to parse the payload?",
        "Which functions call module.load_data() to parse the payload?",
        "Does invoking load_data() parse the payload?",
        "How does calling load_data() parse the payload?",
    ],
)
async def test_keep_the_caller_when_the_question_asks_about_uses(query: str) -> None:
    files = _Files(["a.py"])
    files.rows["a.py"][0]["content"] = "return parse(load_data())"
    extra = await _expand_primary(files, query, _first())
    assert [u.body for u in extra] == ["return parse(load_data())"]


async def test_a_short_first_piece_cannot_rule_out_a_later_call() -> None:
    first = _first()
    files = _Files(["a.py"])
    q = "How does load_data() parse the payload?"
    assert await _expand_primary(files, q, first, declaration_end=7)


async def test_an_unseen_overload_keeps_expansion() -> None:
    files = _Files(["a.py"])
    files.symbols.append(
        dict(
            path="a.py",
            name="load_data",
            qualified_name="module::load_data",
            start_line=20,
            end_line=30,
        )
    )
    assert await _expand_primary(files, "How does load_data() parse the payload?", _first())
