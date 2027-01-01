"""The constructor in the question can represent its own class in search."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, cast

import pytest

from server.code.app.search import priors, search
from server.code.app.search.constructors import place_constructor
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.extract.lang_python import parse_python
from server.code.domain.extract.py_decorated_chunks import python_chunks
from server.code.domain.units import CodeUnit, unit_from_chunk
from server.settings import settings
from tests.unit.code_search_world import ChunkRepo, Embedder, chunk_row

_QUERY = "What does the Channel constructor do when I pass zero for the timeout?"
_PATH = "src/stream.py"
_OWNER = "src.stream::Channel"


class _Channels(ChunkRepo):
    async def symbols_named(self, *args: Any, **kwargs: Any) -> list[Any]:
        return []

    async def definition_chunks(self, *args: Any, **kwargs: Any) -> list[Any]:
        return []

    async def pr_corpus_stats(
        self, org: str, ns: str, tokens: list[str], **kw: Any
    ) -> tuple[list[int], int]:
        return [0] * len(tokens), 0

    rows = (
        {
            **chunk_row("outline", _PATH, _OWNER, 3, lex_score=10, distance=0.1),
            "kind": "class_skeleton",
            "end_line": 54,
            "content": "class Channel:\n    def __init__(self, timeout): ...",
        },
        chunk_row("other", "src/send.py", "src.send::open", 4, lex_score=9, distance=0.2),
        {
            **chunk_row("body", _PATH, _OWNER + "::__init__", 8, lex_score=8, distance=0.3),
            "content": "def __init__(self, timeout):\n    self.timeout = timeout or 15",
            "end_line": 9,
        },
        chunk_row("last", "src/check.py", "src.check::ready", 2, lex_score=7, distance=0.4),
    )


async def _find(**opts: Any) -> tuple[list[CodeUnit], list[CodeUnit], str]:
    result = await search(
        cast(Any, _Channels()),
        "acme",
        "code-channel",
        query=_QUERY,
        top_k=1,
        embedding_model="stream",
        embedder=Embedder(),
        rerank_endpoint="none",
        **opts,
    )
    return result.units, result.pool, result.score_explanation


async def test_the_first_page_and_its_cursor_agree_on_the_constructor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", True)
    page, pool, why = await _find()
    assert [u.unit_id for u in page] == ["body"]
    assert "timeout or 15" in page[0].body
    assert pool[0].unit_id == "body" and {u.unit_id for u in pool} == {
        "body",
        "other",
        "outline",
        "last",
    }
    assert "constructor" in why


@pytest.mark.parametrize("bodies", ["auto", "none"])
@pytest.mark.parametrize("retry_bodies", ["auto", "none"])
@pytest.mark.parametrize("offset", [2, 5])
@pytest.mark.parametrize("owner", ["", "Packet "])
@pytest.mark.parametrize("repeat_at", [4, 6])
async def test_a_later_constructor_cannot_displace_a_method_across_the_cursor(
    monkeypatch: pytest.MonkeyPatch,
    bodies: str,
    retry_bodies: str,
    offset: int,
    owner: str,
    repeat_at: int,
) -> None:
    # Keep the outline behind the first page in both retrieval legs.
    monkeypatch.setattr(settings, "code_fusion_signals", True)
    monkeypatch.setattr(settings, "code_search_kind_prior", "off")
    monkeypatch.setattr(priors, "_SYMBOL_LIFT", 0.0)
    source = (
        b"class Packet:\n"
        b"    def __init__(self):\n        self.value = 1\n"
        b"    def render_text(self): return self.collect()\n"
        b"    def other(self): return 0\n"
        b"    def collect(self): return self.value\n"
        b"    def current(self): return self.value\n"
    )
    chunks = python_chunks(parse_python(_PATH, source), max_chars=4096)
    by_name = {c.scope.rpartition("::")[2]: asdict(c) for c in chunks}
    by_name["repeat"] = by_name["current"]
    order = ["render_text", "other", "collect", "current", "Packet", "__init__", "repeat"]
    hits = order.copy()
    hits.insert(repeat_at, hits.pop())
    rows = tuple(
        dict(by_name[name], chunk_id=name, lex_score=10 - i, distance=0.1 + i / 10)
        for i, name in enumerate(hits)
    )
    monkeypatch.setattr(_Channels, "rows", rows)

    async def page(depth: int, start: int, mode: str) -> CodeSearchResult:
        return await search(
            cast(Any, _Channels()),
            "acme",
            "code-channel",
            query=f"What does Packet.render_text() return after the {owner}constructor runs?",
            top_k=depth,
            page_offset=start,
            bodies=mode,
            embedder=Embedder(),
            rerank_endpoint="none",
            llm_legs="none",
            deadline_ms=0,
        )

    first = await page(offset, 0, bodies)
    retry = await page(len(rows), offset, retry_bodies)
    if owner:
        order[4], order[5] = order[5], order[4]
    else:
        order[1], order[2] = order[2], order[1]
    assert [u.unit_id for u in first.units + retry.units] == order
    assert [u.unit_id for u in retry.pool] == order


async def test_an_unrelated_duplicate_preserves_the_requested_constructor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", True)
    repeat = dict(_Channels.rows[-1], chunk_id="repeat", lex_score=6, distance=0.5)
    monkeypatch.setattr(_Channels, "rows", (*_Channels.rows, repeat))
    page, _, why = await _find()
    assert [u.unit_id for u in page] == ["body"]
    assert "timeout or 15" in page[0].body
    assert "constructor" in why


@pytest.mark.parametrize("first_mode", ["auto", "none"])
@pytest.mark.parametrize("retry_mode", ["auto", "none"])
async def test_file_decay_can_lift_a_constructor_onto_the_first_page(
    monkeypatch: pytest.MonkeyPatch, first_mode: str, retry_mode: str
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", True)
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.5)
    monkeypatch.setattr(settings, "code_search_kind_prior", "off")
    monkeypatch.setattr(priors, "_SYMBOL_LIFT", 0.0)
    outline, _, body, _ = _Channels.rows
    earlier = [
        chunk_row(
            f"send{i}",
            "src/send.py",
            f"src.send::send{i}",
            10 + i,
            lex_score=100 - i,
            distance=0.1 + i / 100,
        )
        for i in range(6)
    ]
    rows = (
        *earlier,
        dict(outline, lex_score=94, distance=0.16),
        dict(body, lex_score=93, distance=0.17),
        dict(
            earlier[-1], chunk_id="repeat", lex_score=92, distance=0.18, start_line=80, end_line=81
        ),
    )
    monkeypatch.setattr(_Channels, "rows", rows)

    async def page(depth: int, offset: int, mode: str) -> CodeSearchResult:
        return await search(
            cast(Any, _Channels()),
            "acme",
            "code-channel",
            query=_QUERY,
            top_k=depth,
            page_offset=offset,
            bodies=mode,
            embedder=Embedder(),
            rerank_endpoint="none",
            llm_legs="none",
            deadline_ms=0,
        )

    first = await page(2, 0, first_mode)
    retry = await page(len(rows), 2, retry_mode)
    assert [u.unit_id for u in first.units] == ["send0", "body"]
    served = [u.unit_id for u in first.units + retry.units]
    assert served == [u.unit_id for u in retry.pool]
    assert len(set(served)) == len(rows)


def _state() -> _SearchState:
    return _SearchState(
        result=CodeSearchResult(),
        work={},
        model="stream",
        scope=None,
        constrained=False,
        shape="issue",
        legs_mode="hybrid",
        run_lexical=True,
        run_vector=True,
        fusion_signals=True,
    )


def _pool(path: str = _PATH) -> list[CodeUnit]:
    rows = [unit_from_chunk(r, score=1 / (i + 1)) for i, r in enumerate(_Channels.rows[:3])]
    for i, row in enumerate(rows, 1):
        row.via = "both"
        row.lexical_rank = i
        row.vector_rank = i + 2
    rows[0].path = rows[2].path = path
    if not path.endswith(".py"):
        rows[2].symbol = _OWNER + "::constructor"
    return rows


@pytest.mark.parametrize("path", [_PATH, "src/stream.ts", "src/stream.mjs", "src/stream.tsx"])
def test_files_keep_their_scores_and_the_constructor_keeps_its_provenance(
    path: str,
) -> None:
    state = _state()
    state.result.score_explanation_extra = "prior"
    rows = _pool(path)
    rows.append(
        rows[0].model_copy(
            update={
                "unit_id": "stub",
                "path": "types.pyi" if path.endswith(".py") else "types.d.ts",
            }
        )
    )
    original = [u.model_copy() for u in rows]
    out = place_constructor(state, rows, _QUERY.lower(), 1)
    assert [u.unit_id for u in out] == ["body", "other", "outline", "stub"]
    assert [(u.path, u.score) for u in out] == [(u.path, u.score) for u in rows]
    assert out[0].model_copy(update={"score": rows[2].score}) == rows[2]
    assert out[2].model_copy(update={"score": rows[0].score}) == rows[0]
    assert rows == original
    assert state.result.score_explanation_extra == "prior, constructor"


@pytest.mark.parametrize(
    "query",
    [
        "How does Channel handle zero timeouts?",
        "What is the constructor of the Channel class?",
        "What do tests assert about the Channel constructor?",
        "Document the Channel constructor in src/stream.py",
        "How does the Queue constructor handle zero?",
        "Show ChannelConstructor settings",
        "What happens in a channel when the constructor fails?",
        "What does the Queue constructor do when passed a Channel?",
        "What does the Queue constructor for Channel objects do?",
        "Why does Channel call Queue.constructor()?",
        "What does the constructor of other.Channel do?",
        "How does the other::Channel constructor work?",
        "Does the constructor in `other.Channel` accept a Channel?",
        "Why does Channel call the constructor in Queue?",
        "Why does Channel call the constructor on Queue?",
        "Why does Channel call the constructor of an external Queue?",
        "Why does Channel call the Queue constructor?",
        "What does the constructor for Queue do with a Channel?",
        "Why does Channel call the constructor of `Queue`?",
        "Why does Channel call the constructor of the queue?",
        "Does Channel call the Queue constructor or the Channel constructor?",
        "Does the Channel constructor call Base::__init__?",
    ],
)
def test_only_a_question_about_a_named_constructor_moves_the_outline(query: str) -> None:
    rows = _pool()
    assert place_constructor(_state(), rows, query, 1) is rows


def test_a_second_named_type_can_be_the_subject_even_after_an_explicit_constructor() -> None:
    rows = _pool()
    rows.append(rows[0].model_copy(update={"unit_id": "second", "symbol": "src.stream::Queue"}))
    query = "After calling the Channel constructor, how does Queue.receive check the timeout?"
    assert place_constructor(_state(), rows, query, 1) is rows


@pytest.mark.parametrize(
    ("index", "fields"),
    [
        (0, {"start_line": 0}),
        (0, {"via": "lexical"}),
        (2, {"via": "vector"}),
        (2, {"symbol": "src.stream::Queue::__init__"}),
        (2, {"path": "src/other.py"}),
        (2, {"end_line": 55}),
        (2, {"body": ""}),
        (2, {"body": continuation_prefix("#") + "def __init__(self):\n    self.closed = True"}),
        (2, {"elided": True}),
    ],
)
def test_only_a_contained_implementation_with_both_matches_can_move(
    index: int, fields: dict[str, Any]
) -> None:
    rows = _pool()
    rows[index] = rows[index].model_copy(update=fields)
    assert place_constructor(_state(), rows, _QUERY, 1) is rows


@pytest.mark.parametrize(
    ("index", "fields"),
    [
        (0, {"path": "src/other.py"}),
        (0, {"kind": "function"}),
        (2, {"kind": "symbol"}),
        (2, {"start_line": 10, "end_line": 14}),
        (2, {"symbol": _OWNER + "::__new__"}),
    ],
)
def test_no_choice_between_owners_chunks_or_allocation_methods(
    index: int,
    fields: dict[str, Any],
) -> None:
    rows = _pool()
    rows.append(rows[index].model_copy(update={"unit_id": "extra", **fields}))
    assert place_constructor(_state(), rows, _QUERY, 1) is rows


def test_only_the_outline_in_the_requested_window_can_move() -> None:
    owner, other, body = _pool()
    for rows in (
        [body, owner, other],
        [other, owner, body],
        _pool("tests/stream.py"),
        _pool("src/Channel.java"),
    ):
        assert place_constructor(_state(), rows, _QUERY, 1) is rows


def test_overrides_and_incomplete_results_keep_their_order() -> None:
    from dataclasses import replace

    rows = _pool()
    st = _state()
    for state in (
        replace(st, constrained=True),
        replace(st, reranked=frozenset({"outline"})),
        replace(st, result=CodeSearchResult(legs_timed_out=["lexical"])),
        replace(st, history_units=[rows[1]]),
        replace(st, shape="symbol"),
        replace(st, fusion_signals=False),
    ):
        assert place_constructor(state, rows, _QUERY, 1) is rows
        assert state.result.score_explanation_extra == ""


@pytest.mark.parametrize(
    "options",
    [{"bodies": "preview"}, {"bodies": "none"}, {"path_prefix": "src/"}, {"kind_prior": "flat"}],
)
async def test_an_explicit_search_order_or_a_preview_keeps_the_outline(
    monkeypatch: pytest.MonkeyPatch, options: dict[str, Any]
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", True)
    _, _, why = await _find(**options)
    assert "constructor" not in why
