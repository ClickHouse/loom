"""Python behavior questions can need a decision hidden by file saturation."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import gitrepo
from server.code.app.search import public_import
from server.code.app.search.constructors import place_constructor
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.app.search.window import _order_window
from server.code.domain.git_blob import blob_sha
from server.code.domain.index.repos import WHOLE_TREE
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from server.settings import settings

_MARKER = "I use record.field with record.NO_VALUE. What happens when I omit the value?"
_ASSIGNMENT = "What happens if I write size: record.NO_VALUE = record.field()?"
_METHOD = "I use record.field(format=quote). What does format(item) return for an empty item?"
_BUILDER = "src/record/build.py"
_SOURCE = (
    'def build_format():\n    source = "def __format__(self, spec):\\n    return encode(spec)"\n'
    "    return source, {}\n"
)
_WRAPPER = (
    "def wrap_format(render):\n"
    "    def __format__(self, spec):\n        return render(self, spec)\n"
    "    return __format__\n"
)
_CHECK = "def resolve(value):\n    if value is NO_VALUE:\n        return fallback()\n"


def _unit(name: str, rank: int, path: str = _BUILDER, source: str = "") -> CodeUnit:
    source = source or f"def {name}():\n    pass\n"
    start = rank * 20
    return CodeUnit(
        unit_id=name,
        path=path,
        symbol=path[:-3].replace("/", ".") + "::" + name,
        start_line=start,
        end_line=start + source.count("\n") - 1,
        kind="function",
        via="both",
        lexical_rank=rank,
        vector_rank=rank,
        body=source,
        score=1 / rank,
    )


def _pool() -> list[CodeUnit]:
    return [
        _unit("field", 1, "src/record/api.py", 'def field():\n    """Generate __format__."""\n'),
        _unit("record", 2),
        _unit("encode", 3, "src/record/encode.py"),
        _unit("read", 4, "src/record/read.py"),
        _unit("parse", 5, "src/record/parse.py"),
        _unit("resolve", 6, source=_CHECK),
        _unit("build_format", 7, source=_SOURCE),
        _unit("wrap_format", 8, source=_WRAPPER).model_copy(
            update={"via": "vector", "lexical_rank": 0}
        ),
    ]


def _state() -> _SearchState:
    return _SearchState(
        result=CodeSearchResult(),
        work={},
        model="local",
        scope=None,
        constrained=False,
        shape="issue",
        legs_mode="hybrid",
        run_lexical=True,
        run_vector=True,
        fusion_signals=True,
    )


def _local_sources(rows: list[CodeUnit]) -> dict[str, bytes]:
    sources = {
        "src/record/__init__.py": b"from .api import field\nfrom .build import NO_VALUE\n",
        _BUILDER: b"NO_VALUE = object()\n",
    }
    for row in sorted(rows, key=lambda u: u.start_line):
        text = sources.get(row.path, b"")
        pad = row.start_line - 1 - text.count(b"\n")
        if pad < 0:
            continue
        span = row.end_line - row.start_line + 1
        lines = row.body.splitlines(keepends=True)[-span:]
        sources[row.path] = text + b"\n" * pad + "".join(lines).encode()
    return sources


async def _window(
    state: _SearchState,
    ranked: list[CodeUnit],
    query: str,
    *,
    allow: bool = True,
    top_k: int = 5,
    repo: Any = None,
) -> list[CodeUnit]:
    with pytest.MonkeyPatch.context() as patch:
        if repo is None:
            repo = _verified_repo(patch, _local_sources(ranked))
        return await _order_window(
            repo,
            "acme",
            "code-record",
            state,
            ranked,
            query=query,
            top_k=top_k,
            path_prefix="",
            sort_by="score",
            min_fan_in=0,
            exclude_unit_ids=None,
            allow_forwarded=allow,
        )


def _verified_repo(
    monkeypatch: pytest.MonkeyPatch, sources: dict[str, bytes], *, case: str = "bound"
) -> SimpleNamespace:
    head = "a" * 40
    files = {
        p: dict(indexed_commit=head, index_error="", blob_sha=blob_sha(data), loc=data.count(b"\n"))
        for p, data in sources.items()
    }
    monkeypatch.setattr(
        public_import, "repo_for_namespace", lambda *_: SimpleNamespace(path_prefixes=WHOLE_TREE)
    )
    monkeypatch.setattr(
        public_import,
        "present_dir",
        AsyncMock(return_value="" if case == "unavailable" else "checkout"),
    )
    monkeypatch.setattr(
        gitrepo.LocalBlobBatch,
        "read",
        AsyncMock(side_effect=lambda commit, path, **kw: sources[path]),
    )
    monkeypatch.setattr(public_import, "_RANK_SECONDS", 10.0)
    heads = [head, head]
    if case == "moved":
        heads = [head, "b" * 40] * settings.code_map_render_attempts
    if case == "settled":
        heads = [head, "b" * 40, "b" * 40, "b" * 40]
    return SimpleNamespace(
        get_state=AsyncMock(side_effect=heads),
        file_rows_for_paths=AsyncMock(
            side_effect=lambda org, ns, paths: {p: files[p] for p in paths if p in files}
        ),
    )


@pytest.mark.parametrize(
    ("query", "prefer"),
    [
        (_MARKER, True),
        (_METHOD, True),
        (_ASSIGNMENT, True),
        *[
            (_ASSIGNMENT.replace("write", verb), True)
            for verb in ("declare", "define", "change the field to", "replace that field with")
        ],
        ("What happens if I write size: record.NO_VALUE = record.field() inside a class?", True),
        ("What happens if I use size: record.NO_VALUE = record.field() in my class?", True),
        ("With `size: record.NO_VALUE = record.field()` on the class, what happens?", True),
        ("I write size: record.NO_VALUE = record.field(). What happens to the constructor?", True),
        ("What happens if I use size: record.NO_VALUE = record.field() in values?", False),
        ("What happens if I use size: record.NO_VALUE = record.field() is None?", False),
        ("If I use size: record.NO_VALUE = record.field(), what happens to the constructor?", True),
        ("What happens to the constructor if I use size: record.NO_VALUE = record.field()?", True),
        ("What happens to my field if I use size: record.NO_VALUE = record.field()?", False),
        ("With size: record.NO_VALUE = record.field() what happens?", True),
        ("Given `size: record.NO_VALUE=record.field()`, how does the constructor behave?", True),
        (
            "Our record.define class declares a limit. How should a caller pass it? "
            "What happens when I use `limit: record.NO_VALUE=record.field()`?",
            True,
        ),
        (_ASSIGNMENT + " What does record.field() return?", False),
        ("I use record.field(). What does it return? " + _ASSIGNMENT, False),
        ("What is the return type of the factory? " + _ASSIGNMENT, False),
        ("What does it do? " + _ASSIGNMENT, False),
        ("Show me the implementation of record.field(). " + _ASSIGNMENT, False),
        ("Explain what record.field() returns. " + _ASSIGNMENT, False),
        ("Describe the factory implementation. " + _ASSIGNMENT, False),
        (
            "With size: record.NO_VALUE = record.field(), what does the right-hand side evaluate to?",
            False,
        ),
        (
            "With size: record.NO_VALUE = record.field(), what does the default expression evaluate to?",
            False,
        ),
        ("What value is assigned if I write size: record.NO_VALUE = record.field()?", False),
        (
            "Is the default None, and what happens if I write size: record.NO_VALUE = record.field()?",
            False,
        ),
        ("Tell me whether the default is None. " + _ASSIGNMENT, False),
        (
            "Give the default value, then what happens if I use size: record.NO_VALUE = record.field()?",
            False,
        ),
        ("Do we get a value with size: record.NO_VALUE = record.field(), what happens?", False),
        (
            "With size: record.NO_VALUE = record.field(), what happens to the expression on the right?",
            False,
        ),
        (
            "What happens if I use size: record.NO_VALUE = record.field(), and what is the default value?",
            False,
        ),
        ("My record.define class declares two fields. " + _ASSIGNMENT, True),
        ("How must a caller pass the value? " + _ASSIGNMENT, True),
        ("How can a caller specify an argument to the constructor? " + _ASSIGNMENT, True),
        ("How should a caller supply `size`? " + _ASSIGNMENT, True),
        ("How should a caller pass the result of record.field()? " + _ASSIGNMENT, False),
        (
            "What happens if I write size: record.NO_VALUE = record.field() in my class, "
            "and what is the default value?",
            False,
        ),
        (
            "What value is assigned and what happens if I write size: record.NO_VALUE = record.field()?",
            False,
        ),
        *[
            (_ASSIGNMENT[:-1] + f" on a class{join} is the default None?", False)
            for join in (",", ";", " —", " -", ":", " and", "")
        ],
        (
            "What happens if I write size: record.NO_VALUE = record.field()? What does that call return?",
            False,
        ),
        ("With size: record.NO_VALUE = record.field(), what does this call return?", False),
        ("With size: record.NO_VALUE = record.field(), what does the factory return?", False),
        (
            "What happens if I write size: record.NO_VALUE = record.field()? What does it actually return?",
            False,
        ),
        (
            "What happens if I write size: record.NO_VALUE = record.field()? What is its return type?",
            False,
        ),
        ("What happens to its return type if I use size: record.NO_VALUE = record.field()?", False),
        ("With size: record.NO_VALUE = record.field(), what does it actually return?", False),
        (
            "What happens to the value from this if I use size: record.NO_VALUE = record.field()?",
            False,
        ),
        (
            "What happens if I write size: record.NO_VALUE = record.field()? What does it return?",
            False,
        ),
        (
            "What does that function return if I write size: record.NO_VALUE = record.field()?",
            False,
        ),
        (_ASSIGNMENT.replace("What happens", "What does record.field() return"), False),
        (_ASSIGNMENT + " Which caller sets the size?", False),
        (_ASSIGNMENT + " How does the caller supply it?", False),
        (_ASSIGNMENT + " Which module declares the default?", False),
        (_ASSIGNMENT + " Which function assigns it?", False),
        ("With size: record.NO_VALUE = record.field(), what does record.field() return?", False),
        ("With size: record.NO_VALUE = record.field().copy(), what happens?", False),
        ("With size: record.NO_VALUE = record.field()[0] what happens?", False),
        ("If I use size: record.NO_VALUE = record.field() + extra, what happens?", False),
        ("With size: record.NO_VALUE = record.field() if ready else None, what happens?", False),
        ("With item.size: record.NO_VALUE = record.field() what happens?", False),
        (
            "I use record.field. What happens if I write size: record.NO_VALUE = other.field()?",
            False,
        ),
        ("What happens if I call record.field() with record.NO_VALUE?", False),
    ],
)
async def test_a_tight_budget_keeps_the_source_of_the_decision_together(
    query: str, prefer: bool
) -> None:
    rows = _method_pool() if query == _METHOD else _pool()
    count = 2 if query == _METHOD else 1
    for i in [0, *([5] if count == 1 else [6, 7])]:
        unit = rows[i]
        extra = "    observe(current_value)\n" * (10 if i == 0 else 16)
        unit.body = unit.body.replace("\n", "\n" + extra, 1)
        unit.end_line += extra.count("\n")
    state = _state()
    pool = await _window(state, rows, query)
    head = pool[: 1 + count]
    assert state.body_group == tuple(unit.unit_id for unit in head[1:])
    cards, _ = budget_units(head, 0, bodies="none")
    expected = [cards[0], *head[1:]]
    cap = sum(map(estimate_unit_tokens, expected))
    assert budget_units(head, cap)[0] != expected
    for budget in (cap, cap - 1):
        await _serve_page(
            cast(Any, object()),
            "acme",
            "code-record",
            state,
            pool,
            top_k=len(head),
            token_budget=budget,
            bodies="auto",
            track_path="",
            embedder=None,
            question=query,
        )
        chosen = expected if prefer and budget == cap else budget_units(head, budget)[0]
        assert state.result.units == chosen
        assert state.result.tokens_returned <= budget
        assert state.result.pool == pool


async def test_a_default_value_lookup_does_not_change_the_subject() -> None:
    st = _state()
    rows = _pool()
    result = await _window(
        st, rows, "With size: record.NO_VALUE = record.field(), what is the default value?"
    )
    assert not st.body_group and not st.group_question
    assert result[0] == rows[0]


@pytest.mark.parametrize(
    "query",
    [
        "What happens if I use size: record.NO_VALUE = record.field(). clone()?",
        "What happens if I write size: record.NO_VALUE = record.field() on a class. Is the default None?",
    ],
)
async def test_a_period_keeps_the_original_subject_for_the_last_sentence(query: str) -> None:
    st = _state()
    await _window(st, _pool(), query)
    assert st.body_group == ("resolve",)
    assert st.group_question == ""


async def test_a_sentinel_check_can_take_an_unnamed_place_in_its_own_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.5)
    rows = _pool()
    rows[5].body = "A repeated doc comment.\n" + rows[5].body
    before = await _window(_state(), rows, _MARKER, allow=False)
    st = _state()
    after = await _window(st, rows, _MARKER)
    assert [u.unit_id for u in after[:5]] == ["field", "resolve", "encode", "read", "parse"]
    assert [(u.path, u.score) for u in after] == [(u.path, u.score) for u in before]
    assert after[1].model_copy(update={"score": rows[5].score}) == rows[5]
    assert after[5].unit_id == "record"
    assert st.result.pool == after
    assert "sentinel" in st.result.score_explanation_extra


async def test_generated_method_and_wrapper_survive_file_saturation_and_cursor_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.5)
    rows = _method_pool()
    rows[5:5] = [_unit(f"neighbor{i}", 10 + i) for i in range(15)]
    rows += [_unit(f"other{i}", 30 + i, f"src/other{i}.py") for i in range(110)]
    original = [row.model_copy() for row in rows]
    before = await _window(_state(), rows, _METHOD, allow=False)
    assert not any(u.unit_id.endswith("_format") for u in before[:100])
    st = _state()
    after = await _window(st, rows, _METHOD, top_k=3)
    assert [u.unit_id for u in after[:5]] == [
        "record",
        "build_format",
        "wrap_format",
        "field",
        "encode",
    ]
    assert [u.score for u in after] == [u.score for u in before]
    assert sorted(u.unit_id for u in after) == sorted(u.unit_id for u in before)
    assert after[2].via == "vector" and after[2].vector_rank == 8
    assert st.result.pool == after[:100]
    assert "generated_method" in st.result.score_explanation_extra
    assert rows == original
    again = _state()
    again.result.page_offset = 3
    await _window(again, rows, _METHOD, top_k=8)
    assert again.result.pool == st.result.pool


def _method_pool() -> list[CodeUnit]:
    rows = _pool()
    rows[0], rows[1] = rows[1], rows[0]
    rows[0].score, rows[1].score = 1, 0.5
    return rows


@pytest.mark.parametrize(
    "query",
    [
        _MARKER.replace("record.NO_VALUE", "other.NO_VALUE"),
        _MARKER.replace("record.", "other."),
        _MARKER.replace("NO_VALUE", "no_value"),
        _MARKER.replace("NO_VALUE", "NO_VALUE or record.BLOCKED"),
        _MARKER.replace("record.field", "record() and record.field"),
        _MARKER.replace("record.field", "record.missing"),
        _MARKER.replace("the value", "the value in the tests"),
        _MARKER.replace("the value", "the value in build.py"),
        "Where is record.NO_VALUE used by record.field?",
        "Which callers of record.field use record.NO_VALUE?",
        "Document record.field and record.NO_VALUE.",
    ],
)
async def test_only_an_unambiguous_behavior_question_can_move_a_check(query: str) -> None:
    rows = _pool()
    assert await _window(_state(), rows, query) == await _window(_state(), rows, query, allow=False)


@pytest.mark.parametrize(
    "body",
    [
        'def resolve(value):\n    """if value is NO_VALUE: ..."""\n    return value\n',
        "def resolve(value):\n    # if value is NO_VALUE:\n    return value\n",
        "def resolve(value):\n    def check():\n        return value is NO_VALUE\n",
        "def resolve(value):\n    return value == NO_VALUE\n",
        "def resolve(value):\n    return value is OTHER_NO_VALUE\n",
        "def resolve(value, NO_VALUE):\n    return value is NO_VALUE\n",
        "def resolve(value, **NO_VALUE):\n    return value is NO_VALUE\n",
        "def resolve(value):\n    NO_VALUE = other\n    return value is NO_VALUE\n",
        "def resolve(value):\n    from other import NO_VALUE\n    return value is NO_VALUE\n",
        "def resolve(value):\n    if value is NO_VALUE:\n",
        _CHECK.replace("resolve", "different"),
        "def resolve(value):\n    match value:\n        case {'new': NO_VALUE}:\n            return value is NO_VALUE\n",
        "def resolve(value):\n    async def NO_VALUE(): ...\n    return value is NO_VALUE\n",
        "def resolve[NO_VALUE](value):\n    return value is NO_VALUE\n",
        "def resolve[*NO_VALUE](value):\n    return value is NO_VALUE\n",
        "def resolve[**NO_VALUE](value):\n    return value is NO_VALUE\n",
        "def resolve(items):\n    return [x is NO_VALUE for NO_VALUE in items]\n",
    ],
)
async def test_require_an_identity_test_in_the_declared_function(body: str) -> None:
    rows = _pool()
    rows[5] = _unit("resolve", 6, source=body)
    assert await _window(_state(), rows, _MARKER) == await _window(
        _state(), rows, _MARKER, allow=False
    )


@pytest.mark.parametrize(
    "query",
    [
        _METHOD.replace("format=quote", "custom=quote"),
        _METHOD.replace("format(item)", "tool.format(item)"),
        _METHOD.replace("format(item)", "format(item) and hash(item)").replace(
            "=quote", "=quote, hash=use"
        ),
        _METHOD.replace("format(item)", "format(item) and read()"),
        _METHOD.replace("What does", "Where does"),
        _METHOD.replace("record.field", "record.unknown"),
        _METHOD.replace("record.field", "other.field"),
        _METHOD.replace("return", "return in the tests"),
    ],
)
async def test_do_not_guess_a_protocol_or_displace_a_named_function(query: str) -> None:
    rows = _method_pool()
    assert await _window(_state(), rows, query) == await _window(_state(), rows, query, allow=False)


@pytest.mark.parametrize(
    ("i", "source"),
    [
        (6, _SOURCE.replace("return source, {}", "return {}")),
        (6, _SOURCE.replace("__format__", "__len__")),
        (6, _SOURCE.replace("source =", "# source =")),
        (6, _SOURCE.replace("return source", "source = unrelated\n    return source")),
        (7, _WRAPPER.replace("return __format__", "__format__ = other\n    return __format__")),
        (7, _WRAPPER.replace("return __format__", "return render")),
        (7, _WRAPPER.replace("return __format__", "return check(__format__)")),
        (7, "def wrap_format(render):\n    # def __format__(self, spec):\n    return render\n"),
        (7, "def __format__(self, spec):\n    return 'unrelated'\n"),
    ],
)
async def test_only_a_generated_method_and_its_returned_wrapper_can_move(
    i: int, source: str
) -> None:
    rows = _method_pool()
    rows[i] = _unit(rows[i].unit_id, i + 1, source=source)
    assert await _window(_state(), rows, _METHOD) == await _window(
        _state(), rows, _METHOD, allow=False
    )


async def test_an_existing_source_stays_visible_when_its_partner_is_missing() -> None:
    rows = _method_pool()
    rows.insert(1, rows.pop(6))
    rows[1].score = 0.75
    after = await _window(_state(), rows, _METHOD)
    assert [u.unit_id for u in after[:5]] == [
        "record",
        "build_format",
        "wrap_format",
        "field",
        "encode",
    ]


@pytest.mark.parametrize(
    "path",
    [
        "tests/build.py",
        "vendor/build.py",
        "docs/build.py",
        "src/build.pyi",
        "src/unrelated/build.py",
    ],
)
async def test_a_non_source_file_cannot_offer_a_marker_check(path: str) -> None:
    rows = _pool()
    rows[1] = _unit("record", 2, path)
    rows[5] = _unit("resolve", 6, path, _CHECK)
    assert await _window(_state(), rows, _MARKER) == await _window(
        _state(), rows, _MARKER, allow=False
    )


@pytest.mark.parametrize(
    "index,fields",
    [
        (0, {"via": "lexical"}),
        (0, {"namespace": "separate"}),
        (5, {"kind": "class_skeleton"}),
        (5, {"start_line": 0}),
        (5, {"elided": True}),
        (5, {"symbol": "src.record.build::Owner::resolve"}),
        (5, {"via": "vector"}),
        (5, {"lexical_rank": 101, "vector_rank": 112}),
        (6, {"via": "lexical"}),
        (7, {"vector_rank": 101}),
        (7, {"path": "src/record/encode.py", "symbol": "src.record.encode::wrap_format"}),
    ],
)
async def test_a_source_needs_a_supported_file_and_original_rank(
    index: int, fields: dict[str, Any]
) -> None:
    query, rows = (_MARKER, _pool()) if index < 6 else (_METHOD, _method_pool())
    rows[index] = rows[index].model_copy(update=fields)
    assert await _window(_state(), rows, query) == await _window(_state(), rows, query, allow=False)


async def test_ambiguous_or_overfull_sources_keep_their_order() -> None:
    for query, rows, extra in (
        (_MARKER, _pool(), [_unit("check", 9, source=_CHECK.replace("resolve", "check"))]),
        (
            _METHOD,
            _method_pool(),
            [_unit("also_format", 9, source=_WRAPPER.replace("wrap_format", "also_format"))],
        ),
        (
            _MARKER,
            _pool(),
            [
                _unit(f"probe{i}", 9 + i, source=f"def probe{i}():\n    return NO_VALUE\n")
                for i in range(7)
            ],
        ),
    ):
        rows.extend(extra)
        assert await _window(_state(), rows, query) == await _window(
            _state(), rows, query, allow=False
        )


@pytest.mark.parametrize("query", [_MARKER, _ASSIGNMENT])
async def test_explicit_placements_and_incomplete_searches_keep_their_order(query: str) -> None:
    from dataclasses import replace

    from server.code.app.search.python_behavior import place_python_behavior

    rows, base = _pool(), _state()
    for state in (
        replace(base, fusion_signals=False),
        replace(base, shape="symbol"),
        replace(base, constrained=True),
        replace(base, reranked=frozenset({"record"})),
        replace(base, history_units=[rows[-1]]),
        replace(base, history_section={"anchor": True}),
        replace(base, definition_rows=[{"chunk_id": "record"}]),
        replace(base, result=CodeSearchResult(score_explanation_extra="public_import")),
        replace(base, result=CodeSearchResult(legs_timed_out=["vector"])),
        replace(base, result=CodeSearchResult(abstain=True)),
    ):
        assert (
            await place_python_behavior(cast(Any, object()), "o", "ns", state, rows, query, [])
            is rows
        )
        assert not state.group_question


@pytest.mark.parametrize("owner", ["Queue", "generated"])
async def test_a_constructor_on_a_later_page_cannot_change_the_first_page(
    owner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.5)
    rows = _pool()
    path = "src/record/queue.py"
    outline = _unit("Queue", 4, path, "class Queue:\n    def __init__(self): ...\n")
    outline.kind = "class_skeleton"
    init = _unit("__init__", 9, path, "    def __init__(self):\n        self.items = []\n")
    init.symbol = outline.symbol + "::__init__"
    outline.end_line = init.end_line
    rows[3] = outline
    rows.append(init)
    query = _MARKER.replace("happens", f"happens in the {owner} constructor")

    state = _state()
    first = await _window(state, place_constructor(state, rows, query, 3), query, top_k=3)
    retry = _state()
    retry.result.page_offset = 3
    later = await _window(retry, place_constructor(retry, rows, query, 6), query, top_k=6)
    assert first[:3] + later[3:] == later
    if owner == "Queue":
        assert [u.unit_id for u in later[:6]] == [
            "field",
            "record",
            "encode",
            "__init__",
            "parse",
            "resolve",
        ]
        assert retry.result.score_explanation_extra == "constructor"
    else:
        assert first[1].unit_id == "resolve"
        assert (
            state.result.score_explanation_extra
            == retry.result.score_explanation_extra
            == "sentinel"
        )


async def test_a_named_match_cannot_change_a_promotion_on_cursor_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.5)
    query = _MARKER.replace("record.field", "record.create_field")
    rows = [
        *_pool()[:3],
        _unit("resolve", 4, source=_CHECK),
        _unit("create_field", 5, "src/record/create.py"),
        _unit("extra", 6, "src/record/extra.py"),
    ]
    first = await _window(_state(), rows, query, top_k=3)
    retry = _state()
    retry.result.page_offset = 3
    later = await _window(retry, rows, query, top_k=6)
    # Saturation can change the unserved tail. Neither page may exchange
    # a hit with that tail when the retry sees the named match.
    assert first == await _window(_state(), rows, query, top_k=3, allow=False)
    assert later == await _window(_state(), rows, query, top_k=6, allow=False)
    assert first[:3] + later[3:] == later
    assert sorted(u.unit_id for u in later) == sorted(u.unit_id for u in rows)


@pytest.mark.parametrize("query", [_MARKER, _METHOD])
@pytest.mark.parametrize("position", ["page", "later", "without_hint"])
async def test_two_implementations_of_the_public_function_in_one_package_keep_the_order(
    query: str,
    position: str,
) -> None:
    rows = _pool() if query == _MARKER else _method_pool()
    source = "" if position == "without_hint" else 'def field():\n    """Generate __format__."""\n'
    other = _unit("field", 9 if position == "later" else 3, "src/record/legacy.py", source)
    other.unit_id = "second-definition"
    if position == "later":
        rows.append(other)
    else:
        rows[2] = other
    assert await _window(_state(), rows, query) == await _window(_state(), rows, query, allow=False)


async def test_a_method_hint_must_occur_in_the_public_source() -> None:
    rows = _method_pool()
    public = rows[1]
    public.body = "Generate __format__.\ndef field():\n    pass\n"
    assert await _window(_state(), rows, _METHOD) == await _window(
        _state(), rows, _METHOD, allow=False
    )


async def test_a_local_check_must_read_the_marker_exported_by_its_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _pool()
    sources = _local_sources(rows)
    sources["src/record/__init__.py"] = b"from .api import field, NO_VALUE\n"
    api = "src/record/api.py"
    sources[api] = sources[api].replace(b"\n", b"NO_VALUE = object()\n", 1)
    sources[_BUILDER] = sources[_BUILDER].replace(
        b"NO_VALUE = object()", b"from otherlib import NO_VALUE"
    )
    repo = _verified_repo(monkeypatch, sources)
    state = _state()
    assert await _window(state, rows, _MARKER, repo=repo) == await _window(
        _state(), rows, _MARKER, allow=False
    )
    assert not state.result.score_explanation_extra


@pytest.mark.parametrize(
    "query,write",
    [
        (_MARKER, "module.NO_VALUE = object()"),
        (_MARKER, "module.resolve = None"),
        (_MARKER, "del module.NO_VALUE"),
        (_MARKER, "setattr(module, 'NO_VALUE', object())"),
        (_MARKER, "delattr(module, 'resolve')"),
        (_METHOD, "module.wrap_format = None"),
    ],
)
async def test_a_package_can_replace_a_binding_by_calling_a_function(
    monkeypatch: pytest.MonkeyPatch, query: str, write: str
) -> None:
    rows = _pool() if query == _MARKER else _method_pool()
    sources = _local_sources(rows)
    sources["src/record/api.py"] += f"def configure(module):\n    {write}\n".encode()
    sources["src/record/__init__.py"] += (
        b"from .api import configure\nfrom . import build\nconfigure(build)\n"
    )
    repo = _verified_repo(monkeypatch, sources)
    state = _state()
    assert await _window(state, rows, query, repo=repo) == await _window(
        _state(), rows, query, allow=False
    )
    assert not state.result.score_explanation_extra


async def test_an_unrelated_dynamic_setter_does_not_hide_a_marker_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _pool()
    sources = _local_sources(rows)
    sources[_BUILDER] += b"def configure(item, key, value):\n    setattr(item, key, value)\n"
    state = _state()
    after = await _window(state, rows, _MARKER, repo=_verified_repo(monkeypatch, sources))
    assert after[1].unit_id == "resolve"
    assert state.result.score_explanation_extra == "sentinel"


@pytest.mark.parametrize("query", [_MARKER, _METHOD])
@pytest.mark.parametrize("case", ["bound", "wrong_export", "rebound", "unavailable"])
async def test_a_local_helper_needs_a_verified_public_binding(
    monkeypatch: pytest.MonkeyPatch, query: str, case: str
) -> None:
    rows = _pool() if query == _MARKER else _method_pool()
    sources = _local_sources(rows)
    if case == "wrong_export":
        entry = "src/record/__init__.py"
        sources[entry] = sources[entry].replace(b".api", b".other")
    if case == "rebound":
        sources[_BUILDER] += b"resolve = other\n" if query == _MARKER else b"wrap_format = other\n"
    repo = _verified_repo(monkeypatch, sources, case=case)
    state = _state()
    after = await _window(state, rows, query, repo=repo)
    if case == "bound":
        assert after[1].unit_id == ("resolve" if query == _MARKER else "build_format")
        assert state.result.score_explanation_extra == (
            "sentinel" if query == _MARKER else "generated_method"
        )
    else:
        assert after == await _window(_state(), rows, query, allow=False)
        assert not state.result.score_explanation_extra


@pytest.mark.parametrize("query", [_MARKER, _METHOD])
@pytest.mark.parametrize(
    "case",
    [
        "bound",
        "split",
        "other",
        "shadow",
        "unavailable",
        "moved",
        "settled",
        "unrelated",
        "reimport",
        "redefined",
        "wrong_body",
        "missing_helper",
        "different_helper",
        "moved_helper",
        "replaced_helper",
        "package_write",
        "entry_write",
        "module_write",
        "replaced_api",
        "missing_marker",
        "rebound_marker",
        "reset_marker",
        "hidden_tail",
    ],
)
async def test_a_sibling_package_must_bind_the_public_function(
    monkeypatch: pytest.MonkeyPatch, query: str, case: str
) -> None:
    rows = _pool() if query == _MARKER else _method_pool()
    query = query.replace("record.", "catalog.")
    entry = "src/catalog/__init__.py"
    module = "src/record/api.py"
    public = next(u for u in rows if u.path == module)
    sources = {
        entry: b"from record import field, NO_VALUE\n",
        "src/record/__init__.py": b"from .api import field\nfrom .build import NO_VALUE\n",
        module: b"\n" * (public.start_line - 1) + public.body.encode(),
        _BUILDER: b"NO_VALUE = object()\n",
    }
    helpers = rows[5:6] if "NO_VALUE" in query else rows[6:8]
    if case != "missing_helper":
        for helper in helpers:
            pad = helper.start_line - 1 - sources[_BUILDER].count(b"\n")
            sources[_BUILDER] += b"\n" * pad + helper.body.encode()
    if case == "different_helper":
        sources[_BUILDER] = (
            sources[_BUILDER]
            .replace(b"fallback()", b"skip()")
            .replace(b"render(self, spec)", b"skip(self, spec)")
        )
    if case == "moved_helper":
        sources[_BUILDER] = b"\n" + sources[_BUILDER]
    if case == "replaced_helper":
        sources[_BUILDER] += f"{helpers[0].unit_id} = other\n".encode()
    writes = {
        "package_write": "src/record/__init__.py",
        "entry_write": entry,
        "module_write": module,
    }
    if case in writes:
        sources[writes[case]] += (
            f"from record import build\nbuild.{helpers[-1].unit_id} = other\n".encode()
        )
    if case == "replaced_api":
        sources[_BUILDER] += b"from . import api\napi.field = other\n"
    if case == "missing_marker":
        sources[_BUILDER] = sources[_BUILDER].replace(b"NO_VALUE = object()", b"# removed")
    if case == "rebound_marker":
        sources[_BUILDER] += b"NO_VALUE = replacement\n"
    if case == "reset_marker":
        sources[_BUILDER] += b"def reset():\n    global NO_VALUE\n    NO_VALUE = object()\n"
        sources["src/record/__init__.py"] += b"from .build import reset\nreset()\n"
    if case == "hidden_tail":
        sources[_BUILDER] += b"    NO_VALUE = other\n    return other\n"
    if case == "other":
        sources[entry] = b"from other import field, NO_VALUE\n"
    if case == "unrelated":
        sources[entry] = b"from record.api import encode\nfrom other import field, NO_VALUE\n"
    if case == "shadow":
        sources[entry] += b"field = unrelated\n"
    if case == "reimport":
        sources[module] += b"from other import field\n"
    if case == "redefined":
        sources[module] += b"def field(): pass\n"
    if case == "wrong_body":
        sources[module] = sources[module].replace(b"Generate", b"Skip")
    if case == "split":
        sources[module] += b"    return new_field()\n"
    if case in ("moved", "settled"):
        monkeypatch.setattr(settings, "code_map_render_attempts", 3)
    repo = _verified_repo(monkeypatch, sources, case=case)
    # The retained lines alone could suggest a different public binding.
    rows.extend(
        [
            _unit("imports", 9, entry, "from record.api import encode\n"),
            _unit("exports", 10, entry, '__all__ = ["field", "NO_VALUE"]\n'),
        ]
    )
    state = _state()
    result = await _window(state, rows, query, repo=repo)
    if case in ("moved", "settled"):
        assert repo.get_state.await_count == (6 if case == "moved" else 4)
        assert repo.file_rows_for_paths.await_count == (3 if case == "moved" else 2)
    if case in ("bound", "split", "settled") or ("marker" in case and "NO_VALUE" not in query):
        assert state.result.score_explanation_extra == (
            "sentinel" if "NO_VALUE" in query else "generated_method"
        )
    else:
        assert result == await _window(_state(), rows, query, allow=False)


@pytest.mark.parametrize("part", ["marker", "factory", "wrapper", "nested", "generated"])
async def test_async_functions_can_supply_the_same_source(part: str) -> None:
    rows = _pool() if part == "marker" else _method_pool()
    query = _MARKER if part == "marker" else _METHOD
    original = await _window(_state(), rows, query)
    name = {"marker": "resolve", "factory": "build_format", "wrapper": "wrap_format"}.get(
        part, "__format__"
    )
    target = next(
        u
        for u in rows
        if f"def {name}(" in u.body and ("return render" in u.body or part != "nested")
    )
    target.body = target.body.replace(f"def {name}(", f"async def {name}(")
    after = await _window(_state(), rows, query)
    assert [u.unit_id for u in after] == [u.unit_id for u in original]


@pytest.mark.parametrize("which", [5, 6, 7])
async def test_the_matching_code_must_be_in_the_visible_piece(which: int) -> None:
    rows = _pool() if which == 5 else _method_pool()
    query = _MARKER if which == 5 else _METHOD
    target = rows[which]
    if which == 5:
        target.body = "def resolve(value=NO_VALUE):\n    normalize(value)\n"
        tail = "    if value is NO_VALUE:\n        return fallback()\n"
    else:
        lines = target.body.splitlines(keepends=True)
        target.body, tail = "".join(lines[:-1]), lines[-1]
    target.end_line = target.start_line + target.body.count("\n") - 1
    rows.extend(_unit(f"more_{i}", 10 + i) for i in range(100))
    rows.append(
        target.model_copy(
            update={
                "unit_id": "continued",
                "start_line": target.end_line + 1,
                "end_line": target.end_line + tail.count("\n"),
                "body": f"# … continued from def {target.unit_id}():\n{tail}",
            }
        )
    )
    assert await _window(_state(), rows, query) == await _window(_state(), rows, query, allow=False)


async def test_a_later_piece_can_bind_the_marker_in_the_whole_function() -> None:
    rows = _pool()
    target = rows[5]
    rows.extend(_unit(f"more_{i}", 10 + i) for i in range(100))
    rows.append(
        target.model_copy(
            update={
                "unit_id": "binding",
                "start_line": target.end_line + 1,
                "end_line": target.end_line + 1,
                "body": "# … continued from def resolve(value):\n    NO_VALUE = value\n",
            }
        )
    )
    assert await _window(_state(), rows, _MARKER) == await _window(
        _state(), rows, _MARKER, allow=False
    )


@pytest.mark.parametrize("which", [0, 5])
async def test_a_later_piece_of_the_same_function_keeps_its_binding(which: int) -> None:
    rows = _pool()
    target = rows[which]
    rows.extend(_unit(f"more_{i}", 10 + i) for i in range(100))
    rows.append(
        target.model_copy(
            update={
                "unit_id": "continued",
                "start_line": target.end_line + 1,
                "end_line": target.end_line + 1,
                "body": f"# … continued from def {target.unit_id}():\n    return None\n",
            }
        )
    )
    after = await _window(_state(), rows, _MARKER)
    assert after[1].unit_id == "resolve"


@pytest.mark.parametrize("which", ["api", "marker", "template", "wrapper"])
async def test_diversity_cannot_hide_a_second_definition_in_a_long_pool(which: str) -> None:
    rows = _pool() if which in ("api", "marker") else _method_pool()
    target = rows[{"api": 0, "marker": 5, "template": 6, "wrapper": 7}[which]]
    rows.extend(_unit(f"extra_{i}", 10 + i) for i in range(100))
    rows.append(
        target.model_copy(
            update={
                "unit_id": "replacement",
                "start_line": 2000,
                "end_line": 2001,
                "body": f"def {target.unit_id}(value):\n    return value\n",
            }
        )
    )
    query = _MARKER if which in ("api", "marker") else _METHOD
    assert await _window(_state(), rows, query) == await _window(_state(), rows, query, allow=False)


@pytest.mark.parametrize("mechanism", ["generated", "marker"])
async def test_a_cursor_retry_that_refills_duplicates_preserves_the_first_page(
    mechanism: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.5)
    if mechanism == "generated":
        pool = _method_pool()
        rows = [pool[i] for i in (0, 1, 2, 6, 7)]
        repeated = rows[2]
        query = _METHOD
    else:
        rows = _pool()[:6]
        repeated = rows[5]
        query = _MARKER
    rows.append(repeated.model_copy(update={"unit_id": "continuation", "score": 0.001}))
    first = await _window(_state(), rows, query, top_k=3)
    retry = _state()
    retry.result.page_offset = 3
    later = await _window(retry, rows, query, top_k=len(rows))
    assert first[:3] + later[3:] == later
    assert sorted(u.unit_id for u in later) == sorted(u.unit_id for u in rows)
