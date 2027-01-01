"""Keep the implementation of a returned private call with the public method."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.private_result import fit_private
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _POOL_KEEP
from server.code.domain.extract.chunker import chunk_file
from server.code.domain.extract.lang_typescript import parse_typescript
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens, unit_from_chunk
from server.settings import settings
from tests.unit.test_code_related_methods import _order, _state

_PAIR = "On a fresh Ledger I call record(2). How does the result reach the caller?"
_SOURCE = """export class Ledger {
    record(value) {
        const answer = this.#persist(value);
        this.last = answer;
        return answer;
    }
    #persist(value) {
        return value * 2;
    }
}
"""


def _rows(source: str = _SOURCE, suffix: str = "ts", limit: int = 1024) -> list[CodeUnit]:
    parsed = parse_typescript("src/ledger." + suffix, source.encode())
    parts = [
        unit_from_chunk(asdict(chunk) | {"chunk_id": chunk.chunk_id("ns")})
        for chunk in chunk_file(parsed, max_chars=limit)
        if chunk.scope
    ]
    for unit in parts:
        unit.via = "both"
    outline = next(unit for unit in parts if unit.kind == "class_skeleton")
    parts.remove(outline)
    other = [
        CodeUnit(
            unit_id=f"noise-{n}",
            path=f"src/extra{n}.ts",
            kind="function",
            symbol=f"src.extra{n}::flush",
            body="function flush() {}\n",
            start_line=2,
            end_line=2,
            via="vector",
        )
        for n in range(6)
    ]
    return [outline, *other, *parts]


@pytest.mark.parametrize("suffix", ["ts", "js"])
@pytest.mark.parametrize("decay", [0.0, 0.5])
async def test_a_private_call_supplies_the_result(
    suffix: str, decay: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", decay)
    hits = _rows(suffix=suffix)
    actual = [u.model_copy() for u in hits]
    expected = tuple(u.unit_id for u in hits[-2:])
    order: list[str] = []
    for k in (1, 3, 5, 8):
        st = _state()
        st.definition_rows = [
            {"chunk_id": hits[0].unit_id, "symbol_ids": ["class"], "kind": hits[0].kind}
        ]
        st.work["named_definitions"] = 1
        results = await _order(st, hits, _PAIR, k=k)
        assert st.body_group == expected
        assert results[1:3] == hits[-2:]
        assert results[0] == hits[0]
        assert set(u.unit_id for u in results) == {u.unit_id for u in hits}
        assert [u.unit_id for u in st.result.pool] == [u.unit_id for u in results]
        assert not order or order == [u.unit_id for u in results]
        order = [u.unit_id for u in results]
    assert hits == actual


@pytest.mark.parametrize(
    "question",
    [
        "With Ledger, where is record(2) defined?",
        "With Ledger, who calls record(2)?",
        "I call record(2) on a Buffer. What happens?",
        "I have a Ledger. What does record(2) on a Buffer return?",
        "On a fresh Buffer I call record(Ledger). How does the result reach the caller?",
        "I have a Ledger. On a Buffer I call record(2). What happens?",
        "On a Ledger I call .record(2). What does it return?",
        "I use Ledger and Buffer, then call record(2). What happens?",
        "In Ledger I set record = other. What does record(2) return?",
        "I use Ledger. What does new record(2) return?",
        "In Ledger, what does other.record(2) return?",
        "I use Ledger and call record(2) and clear(). Which value comes back?",
        "With Ledger, show tests for record(2). What happens?",
        "What does record(2) return?",
    ],
)
async def test_a_method_name_needs_the_owner_and_a_behavior_request(question: str) -> None:
    st = _state()
    await _order(st, _rows(), question)
    assert not st.body_group


async def test_an_argument_is_not_the_receiver() -> None:
    rows = _rows()
    rows[1] = rows[0].model_copy(
        update={
            "unit_id": "buffer",
            "symbol": "src.buffer::Buffer",
            "path": "src/buffer.ts",
            "body": rows[0].body.replace("Ledger", "Buffer"),
        }
    )
    st = _state()
    query = "On a fresh Buffer I call record(Ledger). How does the result reach the caller?"
    assert await _order(st, rows, query) == rows
    assert not st.body_group


@pytest.mark.parametrize("suffix", ["js", "ts"])
@pytest.mark.parametrize("early_return", [False, True])
async def test_a_direct_return_must_supply_every_result(suffix: str, early_return: bool) -> None:
    source = _SOURCE.replace(
        "const answer = this.#persist(value);\n        this.last = answer;\n        return answer;",
        ("if (!value) return 0;\n        " if early_return else "")
        + "return this.#persist(value);",
    )
    rows = _rows(source, suffix)
    st = _state()
    result = await _order(st, rows, _PAIR)
    if early_return:
        assert not st.body_group
    else:
        assert result[1:3] == rows[-2:]
        assert st.body_group == tuple(u.unit_id for u in rows[-2:])


@pytest.mark.parametrize(
    "value",
    [
        "other.#persist(value)",
        "this.persist(value)",
        "false && this.#persist(value)",
        "'this.#persist(value)'",
        "() => this.#persist(value)",
        "this.#persist(value) + 1",
        "(function() { return this.#persist(value); })()",
    ],
)
async def test_a_private_method_mention_is_not_a_returned_call(value: str) -> None:
    st = _state()
    await _order(st, _rows(_SOURCE.replace("this.#persist(value)", value)), _PAIR)
    assert not st.body_group


async def test_copied_comments_yield_to_source_only_when_both_methods_fit() -> None:
    rows = _rows()
    for unit in rows:
        if unit.symbol.startswith("src.ledger::Ledger::"):
            unit.body = "/** Repeated context. " + "words " * 140 + "*/\n" + unit.body
        elif unit.unit_id.startswith("noise-"):
            unit.body = "function flush() { " + "log(); " * 20 + "}\n"
    st = _state()
    results = await _order(st, rows, _PAIR)
    assert st.body_group == tuple(u.unit_id for u in rows[-2:])
    page = results[:5]
    before = [u.model_copy() for u in page]
    cards, _ = budget_units(page, 0, bodies="none")
    methods = [u.model_copy(update={"body": u.body.partition("\n")[2]}) for u in page[1:3]]
    cost = sum(estimate_unit_tokens(u) for u in [cards[0], *methods, *cards[3:]])
    assert fit_private(page, (1, 2), cost - 1) is None
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        results,
        top_k=5,
        bodies="auto",
        token_budget=cost,
        track_path="",
        embedder=None,
        question=_PAIR,
    )
    assert st.result.tokens_returned == cost
    assert st.result.units[1:3] == methods
    assert len(st.result.units) == 5
    assert page == before


@pytest.mark.parametrize(
    "case",
    [
        "duplicate",
        "overlap",
        "wrong",
        "namespace",
        "elided",
        "decorator",
        "missing",
        "static",
        "alternative",
        "class",
        "prefix",
        "unclosed",
        "short",
        "overload",
        "second",
        "other",
        "unrelated",
    ],
)
async def test_private_calls_need_consistent_declarations(case: str) -> None:
    rows = _rows()
    outer, inner = rows[-2:]
    if case == "duplicate":
        rows.append(inner.model_copy(update={"unit_id": "dupe"}))
    elif case == "overlap":
        inner.start_line, inner.end_line = outer.start_line, outer.start_line + 2
    elif case == "wrong":
        inner.body = inner.body.replace("#persist", "#write")
    elif case == "namespace":
        inner.namespace = "other"
    elif case == "elided":
        inner.elided = True
    elif case == "decorator":
        outer.body = "    @wrap\n" + outer.body
    elif case == "static":
        outer.body = outer.body.replace("record(", "static record(")
    elif case == "prefix":
        inner.body = "other();\n" + inner.body
    elif case == "unclosed":
        outer.body = "/* unfinished\n" + outer.body
    elif case == "short":
        rows[0].body = rows[0].body[:-2]
    elif case == "overload":
        rows[0].body = rows[0].body.replace("    record(", "    record(k: string);\n    record(")
    elif case == "second":
        rows.append(inner.model_copy(update={"unit_id": "other", "symbol": inner.symbol + "#2"}))
    elif case == "other":
        rows.append(
            outer.model_copy(
                update={
                    "unit_id": "alternative",
                    "path": "src/other.ts",
                    "symbol": "src.other::record",
                }
            )
        )
    elif case == "unrelated":
        rows[0].body = rows[0].body.replace("#persist", "#different")
    elif case == "alternative":
        rows.insert(
            1,
            outer.model_copy(
                update={
                    "unit_id": "other",
                    "path": "src/other.ts",
                    "symbol": "src.other::Ledger::record",
                }
            ),
        )
    elif case == "class":
        rows.insert(
            1,
            rows[0].model_copy(
                update={"unit_id": "other", "path": "src/other.ts", "symbol": "src.other::Ledger"}
            ),
        )
    else:
        rows.remove(inner)
    st = _state()
    await _order(st, rows, _PAIR)
    assert not st.body_group


@pytest.mark.parametrize("alter", ["", "gap", "wrong", "extra", "prefix", "refill"])
async def test_a_ranked_continuation_can_be_the_implementation(alter: str) -> None:
    rows = _rows()
    entry, helper = rows[-2:]
    header, _, rest = helper.body.partition("\n")
    start = helper.model_copy(
        update={"unit_id": "header", "body": header + "\n", "end_line": helper.start_line}
    )
    helper.body = "// … continued from " + header.strip() + "\n" + rest
    helper.start_line += 1
    rows.append(start)
    if alter != "refill":
        # Short pools can refill from duplicates. They skip parser-based
        # placement so a busy parser cannot change the order on a retry.
        rows.extend(
            rows[1].model_copy(
                update={"unit_id": f"extra-{i}", "path": f"f{i}.ts", "symbol": f"f{i}::send"}
            )
            for i in range(_POOL_KEEP)
        )
    if alter == "gap":
        helper.start_line += 1
        helper.end_line += 1
        rows[0].end_line += 1
    elif alter == "wrong":
        helper.body = helper.body.replace("#persist", "#write")
    elif alter == "extra":
        rows.append(start.model_copy(update={"unit_id": "header2"}))
    elif alter == "prefix":
        helper.body = "// comment\n" + rest
    st = _state()
    result = await _order(st, rows, _PAIR)
    if alter:
        assert not st.body_group
    else:
        assert result[2].unit_id == helper.unit_id
        assert st.body_group == (entry.unit_id, helper.unit_id)


async def test_an_interface_can_supply_types_for_the_same_class() -> None:
    rows = _rows()
    outline = rows[0]
    rows.append(
        outline.model_copy(
            update={
                "unit_id": "interface",
                "symbol": outline.symbol + "#2",
                "start_line": 11,
                "end_line": 11,
                "body": "export interface Ledger { last: number }\n",
            }
        )
    )
    st = _state()
    results = await _order(st, rows, _PAIR)
    assert results[1:3] == rows[-3:-1]
    assert st.body_group == tuple(u.unit_id for u in rows[-3:-1])
