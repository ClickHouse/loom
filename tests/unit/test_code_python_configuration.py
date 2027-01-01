"""Follow the registration that covers the types of a factory result operation."""

from __future__ import annotations

import json
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from server.code.api.models_search import CodeSearchInput
from server.code.app import search_cursor
from server.code.app.search import handler, shared
from server.code.app.search.ranked_calls import place_ranked_calls
from server.code.app.search.state import _SearchState
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from server.settings import settings
from tests.unit.test_code_ranked_calls import _order
from tests.unit.test_code_related_methods import _state
from tests.unit.test_code_search_called_helpers import _Packets, _row

_QUERY = (
    "I import lib.json and use box = lib.json.build(). What does box.load('a', Text | Flag) return?"
)
_SETUP = """def install(instance):
    instance.add(Number, num)
    register(Union[Flag, Number, Text], instance)
"""
_FACTORY = """def build() -> Box:
    result = Box()
    install(result)
    return result
"""
_LOAD = """    def load(self, raw, types):
        return self.convert(raw, types)
"""
_HEAD = """def register(
    choices, instance, strict=False
):
    limit = len(choices)
"""
_BODY = """    if strict:
        instance.set_max(limit)
    instance.set_types(choices)
"""


def _example(
    *, split: bool = True
) -> tuple[_Packets, _SearchState, list[CodeUnit], list[CodeUnit]]:
    repo = _Packets()
    path = "lib/json.py"
    repo.defs = [
        _row("lib.json::build", 20, _FACTORY, path),
        _row("lib.json::install", 5, _SETUP, path),
        _row("lib.rules::register", 2, _HEAD + _BODY, "lib/rules.py"),
        _row("lib.json::Box::load", 35, _LOAD, path),
    ]
    repo.calls = [(0, 1, 22), (1, 2, 7)]
    repo.root = repo.defs[1]
    spare = [
        _row(f"aux{i}::copy", 1, "def copy(a):\n    return a\n", f"aux{i}.py") for i in range(5)
    ]
    sources = [repo.root, repo.defs[0], *spare, repo.defs[3], repo.defs[2]]
    rows = [
        CodeUnit(
            unit_id=str(r["chunk_id"]),
            path=r["path"],
            kind="function",
            start_line=r["start_line"],
            end_line=r["end_line"],
            symbol=r["scope"],
            body=r["content"],
            via="both",
            score=1.0 / rank,
            lexical_rank=rank,
        )
        for rank, r in enumerate(sources, 1)
    ]
    st = _state()
    st.definition_rows = [repo.defs[0]]
    st.work["named_definitions"] = 1
    st.ranked_symbols = {u.unit_id: [u.symbol] for u in rows}
    rows[-1].via = "lexical"
    extra = []
    if split:
        extra.append(
            rows[-1].model_copy(update={"unit_id": "header", "body": _HEAD, "end_line": 5})
        )
        rows[-1].start_line = 6
        rows[-1].body = continuation_prefix("#") + _HEAD.partition("\n")[0] + "\n" + _BODY
    return repo, st, rows, extra


@pytest.mark.parametrize("split", [True, False])
@pytest.mark.parametrize("kind", ["Text | Flag", "Union[Flag, Text]", "typing.Union[Flag, Text]"])
async def test_the_registered_types_and_their_default_reach_the_page(
    split: bool, kind: str
) -> None:
    repo, st, rows, hidden = _example(split=split)
    question = _QUERY.replace("Text | Flag", kind)
    order = await place_ranked_calls(
        cast(Any, repo), "acme", "code-packets", st, rows, question, hidden
    )
    assert order[:2] == rows[:2]
    assert [u.unit_id for u in order[2:4]] == [rows[-2].unit_id, rows[-1].unit_id]
    assert [u.score for u in order] == [u.score for u in rows]
    assert st.body_group == tuple(u.unit_id for u in order[:4])
    assert repo.reads == [r["scope"] for r in repo.defs[:2]]
    assert order[3].body == rows[-1].body and not rows[-1].signature
    assert ("strict=False" in order[3].signature) == split
    assert order[3].start_line == rows[-1].start_line
    cards, cost = budget_units(order[:5], 0, bodies="none")
    assert cost == sum(map(estimate_unit_tokens, cards))
    assert all(u.elided for u in cards)


@pytest.mark.parametrize("with_signature", [False, True])
async def test_the_first_page_keeps_the_declaration_when_all_four_cards_fit(
    with_signature: bool,
) -> None:
    repo, st, rows, hidden = _example()
    order = await place_ranked_calls(
        cast(Any, repo), "acme", "code-packets", st, rows, _QUERY, hidden
    )
    expected = order[:4]
    if not with_signature:
        expected[3] = expected[3].model_copy(update={"signature": ""})
    cards, budget = budget_units(expected, 0, bodies="none")
    await shared.fill_page(
        cast(Any, repo),
        "acme",
        "code-packets",
        st.result,
        order,
        top_k=5,
        bodies="none",
        token_budget=budget,
    )
    assert st.result.units == cards and st.result.tokens_returned == budget
    assert "strict=False" in order[3].signature


@pytest.mark.parametrize(
    "after",
    [
        ". What",
        ", what",
        " and then ask what",
        "? What",
        " for a new message. What",
        " with an empty configuration. What",
        " to deserialize a key. What",
    ],
)
async def test_an_import_can_end_the_sentence_before_the_factory_call(after: str) -> None:
    repo, st, rows, hidden = _example()
    query = _QUERY.replace(" and use", ". I use").replace(". What", after)
    order = await place_ranked_calls(
        cast(Any, repo), "acme", "code-packets", st, rows, query, hidden
    )
    assert [u.symbol for u in order[2:4]] == [rows[-2].symbol, rows[-1].symbol]


@pytest.mark.parametrize(
    "after",
    [
        ".child",
        "[0]",
        " or fallback",
        " and fallback",
        " if flag else other",
        " + other",
        " == other",
    ],
)
async def test_only_the_factory_result_can_supply_the_receiver(after: str) -> None:
    repo, st, rows, hidden = _example()
    query = _QUERY.replace("build()", "build()" + after)
    order = await place_ranked_calls(
        cast(Any, repo), "acme", "code-packets", st, rows, query, hidden
    )
    assert order is rows
    assert not repo.reads


def _cursor_pool(
    st: _SearchState, order: list[CodeUnit], monkeypatch: pytest.MonkeyPatch, *, served: int = 3
) -> list[dict[str, Any]]:
    st.result.pool, st.result.units = order, order[:served]
    monkeypatch.setattr(settings, "code_search_cursor_pool", 5)
    monkeypatch.setattr(search_cursor, "enabled", lambda: True)
    stored: dict[str, Any] = {}

    def save(org, ns, key, payload, **kw):
        stored.update(json.loads(json.dumps(payload)))

    monkeypatch.setattr(search_cursor, "put_pool", save)
    request = CodeSearchInput(query=_QUERY, top_k=served)
    cursor, _ = handler._issue_search_cursor(
        request,
        "acme",
        "code-packets",
        st.result,
        run_id="run",
        embedding_model="m",
        indexed_commit="a" * 40,
        scope=handler._scope_of(request),
    )
    assert cursor and "strict=False" not in json.dumps(stored)
    assert [e["id"] for e in stored["pool"]] == [u.unit_id for u in order[:5]]
    return stored["pool"]


@pytest.mark.parametrize(
    "case", ["live", "three", "missing", "gap", "namesake", "other_hit", "excluded", "skipped"]
)
async def test_a_cursor_reads_the_declaration_only_with_its_continuation(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, st, rows, hidden = _example()
    header = hidden[0]
    if case == "three":
        first, _, rest = _HEAD.partition("\n")
        middle = continuation_prefix("#") + first + "\n" + rest
        hidden.append(
            header.model_copy(update={"unit_id": "middle", "start_line": 3, "body": middle})
        )
        header.body, header.end_line = first + "\n", 2
    order = await place_ranked_calls(
        cast(Any, repo), "acme", "code-packets", st, rows, _QUERY, hidden
    )
    hit = order[3]
    assert "strict=False" in hit.signature
    pool = _cursor_pool(st, order, monkeypatch)
    exclude = {"excluded": {header.unit_id}, "skipped": {hit.unit_id}}.get(case, set())
    entries, offset, more = search_cursor.take_page(pool, offset=3, size=3, exclude=exclude)
    assert offset == 5 and not more
    if case == "gap":
        header.end_line -= 1
    elif case == "namesake":
        header.symbol = "other::register"
    available = [hit, *hidden, order[4]]
    if case == "missing":
        available.remove(header)
    elif case == "other_hit":
        # Another hit can carry the same declaration at the expected line.
        available = [hit, header.model_copy(update={"unit_id": order[4].unit_id})]
        entries[1]["path"] = hit.path

    async def read(org, ns, model, keys):
        assert (org, ns, model) == ("acme", "code-packets", "m")
        if exclude:
            assert (header.path, header.unit_id) not in keys
        return [
            dict(
                chunk_id=u.unit_id,
                path=u.path,
                scope=u.symbol,
                kind=u.kind,
                content=u.body,
                start_line=u.start_line,
                end_line=u.end_line,
            )
            for u in available
            if (u.path, u.unit_id) in keys
        ]

    monkeypatch.setattr(repo, "chunks_by_keys", read, raising=False)
    chunks = await handler._page_bodies(cast(Any, repo), "acme", "code-packets", "m", entries)
    units = search_cursor.rebuild_units(entries, chunks)
    assert [u.unit_id for u in units] == [u.unit_id for u in order[3:5] if u.unit_id not in exclude]
    if case != "skipped":
        assert units[0].body == hit.body and units[0].start_line == hit.start_line
        assert units[0].signature == (hit.signature if case in {"live", "three"} else "")


@pytest.mark.parametrize("position", [2, 3, 4])
async def test_a_consumer_already_on_page_one_is_part_of_the_question(position: int) -> None:
    repo, st, rows, _ = _example(split=False)
    rows.insert(position, rows.pop(-2))
    order = await place_ranked_calls(cast(Any, repo), "acme", "code-packets", st, rows, _QUERY, [])
    assert order[:2] == rows[:2]
    assert [u.symbol for u in order[2:4]] == [rows[position].symbol, rows[-1].symbol]
    assert repo.reads


@pytest.mark.parametrize("constructor", [False, True])
async def test_an_explicit_replacement_of_the_consumer_blocks_the_walk(constructor: bool) -> None:
    repo, st, rows, _ = _example(split=False)
    rows.append(
        rows[0].model_copy(
            update={
                "unit_id": "shadow",
                "kind": "function" if constructor else "other",
                "symbol": "lib.json::Box::__init__" if constructor else "",
                "body": "    def __init__(self):\n        self.load = other\n"
                if constructor
                else "Box.load = alternate\n",
                "start_line": 37,
                "end_line": 38 if constructor else 37,
            }
        )
    )
    order = await place_ranked_calls(cast(Any, repo), "acme", "code-packets", st, rows, _QUERY, [])
    assert order is rows
    assert not repo.reads and not st.body_group


@pytest.mark.parametrize("depth", [1, 3, 5, 8])
async def test_setup_and_consumer_keep_the_same_cursor_order(
    depth: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    repo, st, rows, _ = _example(split=False)
    order = await _order(repo, st, rows, _QUERY, depth)
    assert order == st.result.pool
    assert [u.symbol for u in order] == [u.symbol for u in rows[:2] + rows[-2:] + rows[2:-2]]


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("lib.json.build", "other.json.build"),
        _QUERY.replace("box.load", "other.load"),
        _QUERY.replace("box.load", "box.dump"),
        _QUERY.replace("Text | Flag", "Text | Other"),
        _QUERY.replace("Text | Flag", "Text"),
        _QUERY.replace("Text | Flag", "Text + Flag"),
        _QUERY.replace("Text | Flag", "dict[Text, Flag]"),
        _QUERY.replace("Text | Flag", "Union[Text, Flag, pkg.Other]"),
        _QUERY.replace("Text | Flag", "Union[Text, Flag, None]"),
        _QUERY.replace("Text | Flag", "Text | Flag | None"),
        _QUERY.replace("Text | Flag", "Text | Flag, Flag | Number"),
        _QUERY.replace("What", "I use box = other. What"),
        _QUERY + " Which callers use it?",
        _QUERY + " Where is it defined?",
        _QUERY.replace("What", "In src/file.py what"),
        _QUERY.replace(" and use", ". In src/file.py I use"),
        _QUERY.replace("lib.json and", "lib.json.extra.py. I"),
        _QUERY.replace("lib.json and", "lib.json/file.py. I"),
        _QUERY.replace("lib.json and", "other.json. I"),
        _QUERY + " What does box.load('a', Text | Extra) return?",
    ],
)
async def test_unrelated_questions_do_not_pay_for_a_walk(query: str) -> None:
    repo, st, rows, hidden = _example()
    assert (
        await place_ranked_calls(cast(Any, repo), "acme", "code-packets", st, rows, query, hidden)
        is rows
    )
    assert not repo.reads and not st.body_group


@pytest.mark.parametrize(
    ("index", "before", "after"),
    [
        (0, "Text", "Other"),
        (0, "Union", "dict"),
        (0, "Flag, Number", "Flag, pkg.Other"),
        (0, "], instance", "], other"),
        (0, "instance.add(Number, num)", "register = other"),
        (0, "instance.add(Number, num)", "instance.load = other"),
        (0, "instance.add(Number, num)", "return"),
        (0, "instance.add(Number, num)", "Text = other"),
        (0, "instance.add(Number, num)", "instance = other"),
        (0, "instance.add(Number, num)", "also(Text | Flag, instance)"),
        (1, "install(result)", "install(other)"),
        (1, "return result", "return other"),
        (1, "result = Box()", "result = Other()"),
        (1, "build()", "build(required)"),
        (-2, "def load", "def other"),
        (-2, "self, raw", "other, raw"),
        (-1, "continued from", "from"),
    ],
)
async def test_an_unverified_source_path_preserves_the_page(
    index: int, before: str, after: str
) -> None:
    repo, st, rows, hidden = _example()
    assert before in rows[index].body
    rows[index].body = rows[index].body.replace(before, after)
    assert (
        await place_ranked_calls(cast(Any, repo), "acme", "code-packets", st, rows, _QUERY, hidden)
        is rows
    )
    assert not repo.reads and not st.body_group


@pytest.mark.parametrize(
    "case",
    [
        "gap",
        "missing",
        "duplicate",
        "protected",
        "stale",
        "timeout",
        "ambiguous",
        "unresolved",
        "overridden",
    ],
)
async def test_an_incomplete_or_competing_path_keeps_the_ranking(case: str) -> None:
    repo, st, rows, hidden = _example()
    if case == "gap":
        hidden[0].end_line -= 1
    elif case == "missing":
        hidden.clear()
    elif case == "duplicate":
        hidden.append(rows[-2])
    elif case == "protected":
        st.body_group = ("protected",)
    elif case == "stale":
        repo.defs[2]["end_line"] += 1
    elif case == "timeout":
        repo.edges_for_symbols = AsyncMock(side_effect=TimeoutError)
    elif case == "ambiguous":
        repo.calls.append((1, 2, 7))
    elif case == "overridden":
        hidden.append(
            rows[0].model_copy(
                update={
                    "kind": "other",
                    "body": "build = alternate\n",
                    "symbol": "",
                    "unit_id": "other",
                }
            )
        )
    else:
        st.definition_rows = []
    assert (
        await place_ranked_calls(cast(Any, repo), "acme", "code-packets", st, rows, _QUERY, hidden)
        is rows
    )
    assert st.body_group == (("protected",) if case == "protected" else ())
