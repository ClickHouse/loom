"""Keep the methods a constructed instance calls with the code that installs them."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, cast
from unittest.mock import Mock
from uuid import NAMESPACE_URL, uuid5

import pytest

from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _POOL_KEEP, _SearchState
from server.code.domain.extract.chunker import chunk_file
from server.code.domain.extract.lang_typescript import parse_typescript
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens, unit_from_chunk
from tests.unit.test_code_related_methods import _order, _state

_QUERY = (
    "In a TypeScript test I set `let count = 4` and create "
    "`const meter = new Meter({factor: 3, source: {read: () => count}})`. "
    "I assign `count = 5` and call `meter.record('red')`. "
    "Then I assign `count = 7` and call `meter.total('red')`. What does each call return?"
)
_VALIDATOR = """
export function validateMeterFactor(factor: number) {
  if (factor > 2) throw new RangeError("factor too large")
}
"""
_SOURCE = (
    """export namespace Meter {
  export type Source = { read: () => number }
  export interface Options {
    factor?: number
    source: Source
  }
  export type Channel = {
"""
    + "".join(f"    reading{i}?: number\n" for i in range(27))
    + """  }
}

/** Store readings by channel. */
export class Meter {
  #factor: number
  #source: Meter.Source
  #values = new Map<string, number>()
  #adjust = (value: number) => value

  constructor(options: Meter.Options) {
    const { factor = 0, source } = options
    this.#source = source
    this.#factor = factor
    if (factor !== 0) {
      this.#install()
    }
  }

  total(key: string) {
    return this.#values.get(key) ?? 0
  }

  #install() {
    const factor = this.#factor
    this.#adjust = value => {
      const scaled = value * factor
      return Math.round(scaled)
    }
    this.total = key => {
      const value = this.#values.get(key) ?? 0
      const current = this.#source.read()
      return value + current
    }
  }

  record(key: string) {
    const result = this.#record(key)
    return result
  }

  #record(key: string) {
    const previous = this.#values.get(key) ?? 0
    const value = this.#adjust(this.#source.read())
    if (!Number.isFinite(value)) {
      return previous
    }
    const total = previous + value
    this.#values.set(key, total)
    return total
  }
}
"""
)


def _pool(
    source: str = _SOURCE,
    *,
    split_class: bool = False,
    short_cards: bool = False,
    early: tuple[str, ...] = (),
    early_start: int = 2,
    imported: str = "",
) -> tuple[_SearchState, list[CodeUnit]]:
    parsed = parse_typescript("src/meter.ts", source.encode())
    assert not parsed.tree.root_node.has_error
    chunks = [
        asdict(chunk) | {"chunk_id": chunk.chunk_id("ns")}
        for chunk in chunk_file(parsed, max_chars=460 if split_class else 600)
        if chunk.scope or chunk.kind == "file_header"
    ]
    head, continuation = [row for row in chunks if row["scope"] == "src.meter::Meter"]
    *earlier, outline = [row for row in chunks if row["scope"] == "src.meter::Meter#2"]
    assert len(earlier) == int(split_class)
    methods = [
        unit_from_chunk(row)
        for row in chunks
        if row["kind"] == "function"
        or (row["kind"] == "class_skeleton" and row["scope"] == "src.meter::meterLimits")
    ]
    if imported:
        checks = parse_typescript("src/checks.ts", imported.encode())
        methods.extend(
            unit_from_chunk(asdict(c) | {"chunk_id": c.chunk_id("ns")})
            for c in chunk_file(checks)
            if c.kind == "function"
        )
    # A short pool can refill from duplicates. Only a stable prefix permits parsing.
    noise = [
        CodeUnit(
            unit_id=f"item-{i}" if short_cards else str(uuid5(NAMESPACE_URL, f"item-{i}")),
            path=f"lib/item{i}.ts" if short_cards else f"src/ui/measurements/panel/channel{i}.ts",
            symbol=(
                f"lib.item{i}::show"
                if short_cards
                else f"src.ui.measurements.panel.channel{i}::MeasurementPanel::show"
            ),
            kind="function",
            body=(
                "export function show() {}\n"
                if short_cards
                else "show() { this.element.hidden = false; this.render(this.value) }\n"
            ),
            start_line=1,
            end_line=1,
        )
        for i in range(_POOL_KEEP)
    ]
    hits = [
        unit_from_chunk(continuation),
        unit_from_chunk(head),
        *noise[:2],
        unit_from_chunk(outline),
        noise[2],
        *methods,
        *noise[3:],
        *(unit_from_chunk(row) for row in chunks if row["kind"] == "file_header"),
        *(unit_from_chunk(row) for row in earlier),
    ]
    for index, name in enumerate(early, early_start):
        other = next(i for i, u in enumerate(hits) if u.symbol.endswith("::" + name))
        hits[index], hits[other] = hits[other], hits[index]
    for rank, unit in enumerate(hits, 1):
        unit.score = 1 / rank
        unit.vector_rank = rank
        unit.via = "vector" if unit.symbol.endswith("::total") else "both"
        if unit.via == "both":
            unit.lexical_rank = rank
    st = _state()
    st.definition_rows = [head]
    st.work["named_definitions"] = 1
    return st, hits


@pytest.mark.parametrize("split_class", [False, True])
async def test_an_installed_method_and_its_private_dependency_share_the_page(
    split_class: bool,
) -> None:
    st, hits = _pool(split_class=split_class)
    original = [unit.model_copy() for unit in hits]
    ranked = await _order(st, hits, _QUERY)
    page = ranked[:5]
    hidden = [hits[1], hits[-1]] if split_class else [hits[1]]
    assert st.repeated_units == hidden
    assert page[0] == hits[0] and page[3] == hits[4]
    assert {page[i].symbol for i in (1, 2, 4)} == {
        "src.meter::Meter::record",
        "src.meter::Meter::#record",
        "src.meter::Meter::#install",
    }
    assert st.result.pool == ranked[:_POOL_KEEP]
    visible = [u for u in hits if u not in hidden]
    assert [u.score for u in ranked] == [u.score for u in visible]
    assert {u.unit_id for u in ranked} == {u.unit_id for u in visible}
    fallback = next(i for i, u in enumerate(visible) if u.symbol.endswith("::total"))
    assert ranked[fallback] == visible[fallback]

    cards, _ = budget_units(page, 0, bodies="none")
    expected = [cards[0], page[1], page[2], cards[3], page[4]]
    budget = sum(map(estimate_unit_tokens, expected))
    ordinary, _ = budget_units(page, budget)
    assert any(ordinary[i].elided for i in (1, 2, 4))
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        ranked,
        top_k=5,
        bodies="auto",
        token_budget=budget,
        track_path="",
        embedder=None,
        question=_QUERY,
    )
    assert st.result.units == expected
    assert st.result.tokens_returned == budget
    assert hits == original


@pytest.mark.parametrize("early", [("#record", "#install"), ("#install", "#record")])
async def test_short_pages_keep_the_worker_and_installer_in_reach(early: tuple[str, ...]) -> None:
    st, hits = _pool(early=early)
    ranked = await _order(st, hits, _QUERY, k=3)
    assert ranked[:3] == [hits[0], hits[2], hits[3]]
    assert {u.symbol.rpartition("::")[2] for u in ranked[:5]} >= {"record", "#record", "#install"}


async def test_a_moved_method_does_not_need_a_second_card_in_its_old_slot() -> None:
    st, hits = _pool(short_cards=True, early=("#install", "record", "#record"), early_start=6)
    hits[2], hits[4] = hits[4], hits[2]
    ranked = await _order(st, hits, _QUERY)
    assert [u.symbol.rpartition("::")[2] for u in ranked[2:5]] == ["record", "#record", "#install"]
    assert ranked[8:11] == hits[9:12]


@pytest.mark.parametrize("top_k", [9, 10])
async def test_a_longer_page_keeps_the_installed_override_with_the_prototype(top_k: int) -> None:
    st, hits = _pool()
    original = [hits[0], *hits[2:]]
    before, _ = budget_units(original[:top_k], 904)
    assert any("this.total =" in u.body for u in before)
    ranked = await _order(st, hits, _QUERY, k=top_k)
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        ranked,
        top_k=top_k,
        bodies="auto",
        token_budget=904,
        track_path="",
        embedder=None,
        question=_QUERY,
    )
    assert any("this.total =" in u.body for u in st.result.units)
    assert any("this.#install()" in u.body for u in st.result.units)
    assert any("return this.#values.get" in u.body for u in st.result.units)
    assert st.result.tokens_returned <= 904


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("meter.total", "other.total"),
        _QUERY.replace("Then I assign", "I set `meter = other`. Then I assign"),
        _QUERY.replace("I set", "I define `const Meter = Alternate` and set"),
        _QUERY.replace("What does each call return?", "Who calls meter.record('red')?"),
        _QUERY + " Where is total defined?",
        _QUERY.replace("factor: 3", "factor: 0"),
        _QUERY.replace("factor: 3", "factor: 3, ...overrides"),
    ],
)
async def test_the_example_must_activate_one_instance_and_ask_about_its_results(query: str) -> None:
    st, hits = _pool()
    assert await _order(st, hits, query) == [hits[0], *hits[2:]]
    assert not st.body_group


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("this.total =", "if (this.#factor > 5) this.total ="),
        ("this.#adjust =", "if (factor > 5) this.#adjust ="),
        ("this.#install()", "const later = () => this.#install()"),
        ("this.#install()", "this.#install()\n      this.#adjust = value => value"),
        ("this.#install()", "this.#install()\n      this.record = () => 0"),
        ("this.#install()", "this.#install();\n      (this as any).record = () => 0"),
        ("this.#install()", "this.#install();\n      this!.total = () => 0"),
        ("this.#install()", "this.#install();\n      (this satisfies Meter).total = () => 0"),
        (
            "this.#install()",
            "this.#install();\n      let other: Meter; other = this; other.total = () => 0",
        ),
        (
            "this.#install()",
            "this.#install();\n      const other = [this]; other[0].total = () => 0",
        ),
        ("this.total =", "this.record = () => 0\n    this.total ="),
        ("this.#install()", "this.#install()\n      Object.assign(this, {total: () => 0})"),
        (
            "this.#install()",
            "this.#install()\n      Object.defineProperty(this, 'record', {value: f})",
        ),
        ("  #install() {", "  async #install() {\n    const data = await Promise.resolve()"),
        ("  #install() {", "  *#install() {"),
        ("this.total =", "if (factor === 3) return\n    this.total ="),
        ("return result", "this['total'] = () => 0\n    return result"),
        ("return result", "holder.value = this; holder.value.total = () => 0\n    return result"),
        (
            "return result",
            "holder.value = this; holder['value'].total = () => 0\n    return result",
        ),
        ("this.#adjust(this.#source.read())", "this.#source.read()"),
        (
            "return value + current\n    }",
            "return value + current\n    }\n    if (factor > 2) this.total = () => 0",
        ),
        ("this.#values.set(key, total)", "this.total = () => 0"),
        ("return result", "return result + 1"),
    ],
)
async def test_the_private_call_and_method_installation_must_be_direct(
    before: str, after: str
) -> None:
    st, hits = _pool(_SOURCE.replace(before, after))
    assert await _order(st, hits, _QUERY) == [hits[0], *hits[2:]]
    assert not st.body_group


@pytest.mark.parametrize(
    "change",
    [
        "this.record = () => 0",
        'Reflect.deleteProperty(this, "total")',
        "this.#adjust = value => value",
        "this.#other()",
        'if (this.#factor > 2) throw new RangeError("factor too large")',
    ],
)
@pytest.mark.parametrize("on_page", [False, True])
async def test_a_constructor_helper_can_replace_installed_methods(
    change: str, on_page: bool
) -> None:
    source = _SOURCE.replace(
        "this.#install()", "this.#install()\n      if (factor > 2) this.#disable()"
    ).replace("  #install() {", f"  #disable() {{ {change} }}\n\n  #install() {{")
    st, hits = _pool(source, split_class=True)
    other = next(i for i, u in enumerate(hits) if u.symbol.endswith("::#disable"))
    if on_page:
        hits[2], hits[other] = hits[other], hits[2]
    ranked = await _order(st, hits, _QUERY)
    assert ranked[1] == hits[2]
    assert not st.body_group


@pytest.mark.parametrize(
    "step",
    [
        "Object.keys(options).forEach(key => this.#configure(key))",
        "const action = (key: string) => this.#configure(key); action('factor')",
        "(() => this.#configure('factor'))()",
    ],
)
async def test_an_arrow_can_run_while_constructing_the_receiver(step: str) -> None:
    source = _SOURCE.replace("this.#install()", f"this.#install();\n      {step}").replace(
        "  #install() {",
        "  #configure(key: string) { if (key === 'factor') this.record = () => 0 }\n\n  #install() {",
    )
    st, hits = _pool(source, split_class=True)
    assert await _order(st, hits, _QUERY) == [hits[0], *hits[2:-1]]
    assert not st.body_group


@pytest.mark.parametrize(
    "step",
    [
        "const factor = getFactor()",
        "const read = () => getFactor(); const factor = read()",
        "const read = getFactor; const factor = read()",
        "const factor = [1].map(getFactor)[0]",
    ],
)
async def test_an_installer_can_call_a_local_arrow_that_rejects_the_input(step: str) -> None:
    source = _SOURCE.replace(
        "  #install() {",
        "  #validate() { if (this.#factor > 2) throw new RangeError(); return this.#factor }\n\n"
        "  #install() {",
    ).replace("const factor = this.#factor", f"const getFactor = () => this.#validate(); {step}")
    st, hits = _pool(source, split_class=True)
    assert await _order(st, hits, _QUERY) == [hits[0], *hits[2:-1]]
    assert not st.body_group


async def test_an_installer_can_store_a_callback_for_later() -> None:
    source = _SOURCE.replace(
        "const factor = this.#factor",
        "const getFactor = () => this.record('blue'); const factor = this.#factor",
    ).replace("const current = this.#source.read()", "const current = getFactor()")
    st, hits = _pool(source)
    assert (await _order(st, hits, _QUERY))[1].symbol.endswith("::record")


@pytest.mark.parametrize("visible", [False, True])
async def test_a_second_setup_method_needs_visible_source(visible: bool) -> None:
    source = _SOURCE.replace("this.#install()", "this.#install()\n      this.#reset()").replace(
        "  #install() {", "  #reset() { this.#values.clear() }\n\n  #install() {"
    )
    st, hits = _pool(source)
    if not visible:
        hits = [u for u in hits if not u.symbol.endswith("::#reset")]
    ranked = await _order(st, hits, _QUERY)
    assert bool(st.body_group) is visible
    assert ranked[1].symbol.endswith("::record") is visible


@pytest.mark.parametrize(
    "rank,budget,check",
    [
        (2, 2048, "validateMeterFactor(factor)"),
        (6, 800, "validateMeterFactor(factor)"),
        (8, 800, "validateMeterFactor(factor)"),
        (2, 2048, "const guard = validateMeterFactor; guard(factor)"),
        (2, 2048, "const levels = [factor]; levels.forEach(validateMeterFactor)"),
        (2, 2048, "this.#validator.validateMeterFactor(factor)"),
        (2, 2048, "this.#checks.test(factor)"),
    ],
)
async def test_a_constructor_check_keeps_its_position_and_body(
    rank: int, budget: int, check: str
) -> None:
    source = _SOURCE.replace("this.#source = source", f"{check}\n    this.#source = source")
    if "#validator" in check:
        source = source.replace(
            "  #factor: number", "  #factor: number\n  #validator = { validateMeterFactor }"
        )
    if "#checks" in check:
        source = source.replace(
            "  #factor: number", "  #factor: number\n  #checks = { test: validateMeterFactor }"
        )
    st, hits = _pool(source + _VALIDATOR, early=("validateMeterFactor",), early_start=rank)
    previous, _ = budget_units([hits[0], *hits[2:9]], budget)
    assert "factor too large" in previous[rank - 1].body
    assert check in previous[6].body
    ranked = await _order(st, hits, _QUERY, k=8)
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        ranked,
        top_k=8,
        bodies="auto",
        token_budget=budget,
        track_path="",
        embedder=None,
        question=_QUERY,
    )
    assert "factor too large" in st.result.units[rank - 1].body
    assert check in st.result.units[6].body
    if rank > 5:
        assert ranked[1].symbol.endswith("::record")


@pytest.mark.parametrize(
    "declaration",
    [
        "#checks: {test: (n: number) => void; log: boolean} = "
        "{test: validateMeterFactor, log: false}",
        "#checks = { test: checks['validateMeterFactor'] }",
        "#checks = {\n    test: checks.validateMeterFactor\n  }",
    ],
)
async def test_a_validator_in_a_field_value_can_reject_the_option(declaration: str) -> None:
    check = "this.#checks.test(factor)"
    source = _SOURCE.replace("this.#source = source", f"{check}\n    this.#source = source")
    source = source.replace("  #factor: number", f"  #factor: number\n  {declaration}")
    if "checks." in declaration or "checks[" in declaration:
        source = "import * as checks from './checks'\n" + source
        imported = _VALIDATOR
    else:
        source += _VALIDATOR
        imported = ""
    st, hits = _pool(source, early=("validateMeterFactor",), split_class=True, imported=imported)
    ranked = await _order(st, hits, _QUERY, k=8)
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        ranked,
        top_k=8,
        bodies="auto",
        token_budget=2048,
        track_path="",
        embedder=None,
        question=_QUERY,
    )
    assert "factor too large" in st.result.units[1].body
    assert check in st.result.units[6].body


@pytest.mark.parametrize(
    "value",
    [
        "checkedFactor(this.#factor)",
        "checks[key](this.#factor)",
    ],
)
async def test_an_installer_can_validate_an_omitted_argument(value: str) -> None:
    validator = _VALIDATOR.replace("validateMeterFactor", "checkedFactor").replace(
        "\n}\n", "\n  return factor\n}\n"
    )
    if "key" in value:
        source = "import * as checks from './checks'\n" + _SOURCE.replace(
            "const factor = this.#factor", f"const key = 'checkedFactor'; const factor = {value}"
        )
        imported = validator
    else:
        source = (
            _SOURCE.replace(
                "#install() {\n    const factor = this.#factor", f"#install(factor = {value}) {{"
            )
            + validator
        )
        imported = ""
    st, hits = _pool(source, early=("checkedFactor",), split_class=True, imported=imported)
    ranked = await _order(st, hits, _QUERY)
    assert "factor too large" in ranked[1].body


@pytest.mark.parametrize("header", [False, True])
async def test_only_runtime_reads_in_an_outline_need_a_helper(header: bool) -> None:
    source = _SOURCE.replace(
        "  #factor: number",
        "  #factor: number\n  #unused?: ReturnType<typeof validateMeterFactor>",
    )
    st, hits = _pool(source + _VALIDATOR, early=("validateMeterFactor",), split_class=True)
    if header:
        hits.append(
            CodeUnit(
                unit_id="header",
                kind="file_header",
                path="src/meter.ts",
                symbol="",
                start_line=1,
                end_line=1,
                body="// " + "a" * 8192,
            )
        )
    ranked = await _order(st, hits, _QUERY)
    assert ranked[1].symbol.endswith("::record")


@pytest.mark.parametrize("limit", [2, 4])
@pytest.mark.parametrize(("rank", "budget"), [(2, 2048), (6, 704)])
async def test_a_constructor_or_its_option_can_read_an_exported_limit(
    limit: int, rank: int, budget: int
) -> None:
    check = "this.#source = source"
    query, source = _QUERY, _SOURCE
    if rank == 2:
        check = "if (factor > meterLimits.maxFactor) throw new RangeError()"
        source = source.replace("this.#source = source", f"{check}\n    this.#source = source")
    else:
        query = query.replace("() => count", "() => count + meterLimits.maxFactor")
    source += (
        f"export const meterLimits = {{ maxFactor: {limit}, maxBucket: 128, "
        "maxEntries: 1024, maxSamples: 128 }\n"
    )
    st, hits = _pool(source, early=("meterLimits",), early_start=rank)
    assert hits[rank].kind == "class_skeleton"
    ranked = await _order(st, hits, query, k=8)
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        ranked,
        top_k=8,
        bodies="auto",
        token_budget=budget,
        track_path="",
        embedder=None,
        question=query,
    )
    assert f"maxFactor: {limit}" in st.result.units[rank - 1].body
    assert check in st.result.units[6].body


@pytest.mark.parametrize(
    "before",
    ["if (factor !== 0)", "const result =", "const previous =", "const scaled ="],
)
@pytest.mark.parametrize(
    ("binding", "check"),
    [
        ("{validateMeterFactor}", "validateMeterFactor"),
        ("* as checks", "checks.validateMeterFactor"),
        ("* as checks", "checks['validateMeterFactor']"),
        ("{validateMeterFactor as check}", "check"),
    ],
)
async def test_an_imported_check_on_the_call_path_stays_visible(
    before: str, binding: str, check: str
) -> None:
    source = f"import {binding} from './checks'\n" + _SOURCE.replace(
        before, f"{check}(this.#factor)\n    {before}"
    )
    st, hits = _pool(source, early=("validateMeterFactor",), imported=_VALIDATOR)
    ranked = await _order(st, hits, _QUERY)
    assert ranked[1].path == "src/checks.ts"
    assert "factor too large" in ranked[1].body


@pytest.mark.parametrize("binding", ["check", "{default as check}"])
async def test_a_default_import_can_have_a_different_local_name(binding: str) -> None:
    source = f"import {binding} from './checks'\n" + _SOURCE.replace(
        "this.#source = source", "check(factor)\n    this.#source = source"
    )
    validator = _VALIDATOR.replace("export function", "export default function")
    st, hits = _pool(source, early=("validateMeterFactor",), imported=validator)
    ranked = await _order(st, hits, _QUERY, k=8)
    assert "factor too large" in ranked[1].body
    assert "check(factor)" in ranked[6].body


@pytest.mark.parametrize("split_class", [False, True])
async def test_a_field_initializer_supplies_the_starting_value(split_class: bool) -> None:
    source = (
        _SOURCE.replace("new Map<string, number>()", "seed()")
        + """
export function seed() { return new Map<string, number>([['red', 5]]) }
"""
    )
    st, hits = _pool(source, early=("#record", "seed"), split_class=split_class)
    ranked = await _order(st, hits, _QUERY, k=9)
    assert "['red', 5]" in ranked[2].body


async def test_an_affordable_class_outline_can_hold_the_starting_value() -> None:
    source = _SOURCE.replace("new Map<string, number>()", "new Map<string, number>([['red', 5]])")
    st, hits = _pool(source, early=("#record",))
    previous, _ = budget_units([hits[0], *hits[2:11]], 1220)
    assert "['red', 5]" in previous[3].body
    ranked = await _order(st, hits, _QUERY, k=10)
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        ranked,
        top_k=10,
        bodies="auto",
        token_budget=1220,
        track_path="",
        embedder=None,
        question=_QUERY,
    )
    assert "['red', 5]" in st.result.units[3].body
    assert any("this.total =" in u.body for u in st.result.units)
    assert st.result.tokens_returned <= 1220


async def test_a_named_option_factory_can_reject_the_input_before_construction() -> None:
    source = (
        _SOURCE
        + """
export function makeSource(n: number) {
  if (n > 2) throw new RangeError("source")
  return {read: () => n}
}
"""
    )
    query = _QUERY.replace("{read: () => count}", "makeSource(3)")
    st, hits = _pool(source, early=("makeSource",), early_start=6)
    previous, _ = budget_units([hits[0], *hits[2:8]], 768)
    assert 'RangeError("source")' in previous[5].body
    ranked = await _order(st, hits, query, k=7)
    assert ranked[1].symbol.endswith("::record")
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        ranked,
        top_k=7,
        bodies="auto",
        token_budget=768,
        track_path="",
        embedder=None,
        question=query,
    )
    assert 'RangeError("source")' in st.result.units[5].body
    assert st.result.tokens_returned <= 768


async def test_an_unused_import_alias_leaves_room_for_the_installed_method() -> None:
    source = "import {validateMeterFactor as check} from './checks'\n" + _SOURCE
    st, hits = _pool(source, early=("validateMeterFactor",), imported=_VALIDATOR)
    ranked = await _order(st, hits, _QUERY)
    assert ranked[4].symbol.endswith("::#install")


@pytest.mark.parametrize(
    "mention",
    [
        "// validateMeterFactor(factor)",
        "type Check = typeof validateMeterFactor",
        'const message = "validateMeterFactor"',
    ],
)
async def test_a_non_runtime_reference_does_not_reserve_an_unrelated_check(mention: str) -> None:
    source = _SOURCE.replace("this.#source = source", f"{mention}\n    this.#source = source")
    st, hits = _pool(source + _VALIDATOR, early=("validateMeterFactor",))
    ranked = await _order(st, hits, _QUERY)
    assert ranked[1].symbol.endswith("::record")
    assert ranked[4].symbol.endswith("::#install")


@pytest.mark.parametrize("call", ["this.#disable()", "(this.#disable)()", "this.#disable?.()"])
async def test_a_private_worker_can_undo_the_installation_through_a_helper(call: str) -> None:
    source = _SOURCE.replace(
        "  #install() {",
        '  #disable() { this.#adjust = v => v; Reflect.deleteProperty(this, "total") }\n\n'
        "  #install() {",
    ).replace("    const previous =", f"    {call}\n    const previous =")
    st, hits = _pool(source, split_class=True)
    assert any(u.symbol.endswith("::#disable") for u in hits[6:])
    assert await _order(st, hits, _QUERY) == [hits[0], *hits[2:-1]]
    assert not st.body_group


@pytest.mark.parametrize("top_k", [8, 10])
@pytest.mark.parametrize("budget", [600, 700, 768, 2048])
async def test_a_larger_page_keeps_the_constructor_validation(top_k: int, budget: int) -> None:
    source = _SOURCE.replace(
        "if (factor !== 0)",
        'if (factor > 2) throw new RangeError("factor too large")\n    if (factor !== 0)',
    )
    st, hits = _pool(source, short_cards=True)
    previous = [hits[0], *hits[2:]]
    ranked = await _order(st, hits, _QUERY)
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        ranked,
        top_k=top_k,
        bodies="auto",
        token_budget=budget,
        track_path="",
        embedder=None,
        question=_QUERY,
    )
    index = next(i for i, u in enumerate(previous) if u.symbol.endswith("::constructor"))
    assert "factor too large" in st.result.units[index].body


async def test_extra_card_cost_cannot_hide_a_constructor_transformation() -> None:
    source = _SOURCE.replace("this.#factor = factor", "this.#factor = factor * 2")
    st, hits = _pool(source, short_cards=True)
    ranked = await _order(st, hits, _QUERY)
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        ranked,
        top_k=8,
        bodies="auto",
        token_budget=680,
        track_path="",
        embedder=None,
        question=_QUERY,
    )
    assert any("factor * 2" in u.body for u in st.result.units)
    assert any("return this.#values.get" in u.body for u in st.result.units)


@pytest.mark.parametrize("call", ["this.#disable()", "this.#disable?.()"])
async def test_the_installed_arrow_can_call_a_helper_that_changes_the_result(call: str) -> None:
    source = _SOURCE.replace(
        "  #install() {",
        '  #disable() { Reflect.deleteProperty(this, "total") }\n\n  #install() {',
    ).replace("      const scaled", f"      {call}\n      const scaled")
    st, hits = _pool(source, split_class=True)
    assert await _order(st, hits, _QUERY) == [hits[0], *hits[2:-1]]
    assert not st.body_group


@pytest.mark.parametrize("visible", [False, True])
async def test_a_worker_predicate_can_be_outside_the_pool(visible: bool) -> None:
    source = _SOURCE.replace(
        "  #install() {",
        "  #busy(key: string) { return this.#values.has(key) }\n\n  #install() {",
    ).replace("    const previous =", "    if (this.#busy(key)) return 0\n    const previous =")
    st, hits = _pool(source, split_class=True)
    if not visible:
        hits = [u for u in hits if not u.symbol.endswith("::#busy")]
    ranked = await _order(st, hits, _QUERY)
    assert ranked[1].symbol.endswith("::record")
    assert ranked[4].symbol.endswith("::#install")


async def test_a_second_class_can_supply_the_same_instance_methods() -> None:
    st, hits = _pool()
    hits.append(
        hits[4].model_copy(
            update={"unit_id": "other", "path": "src/other.ts", "symbol": "src.other::Meter"}
        )
    )
    assert await _order(st, hits, _QUERY) == [hits[0], *hits[2:]]
    assert not st.body_group


async def test_a_class_continuation_cannot_establish_ownership_on_its_own() -> None:
    st, hits = _pool(split_class=True)
    hits.pop()
    assert await _order(st, hits, _QUERY) == [hits[0], *hits[2:]]
    assert not st.body_group
