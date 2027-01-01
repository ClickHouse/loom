"""Keep calls using the options named in a behavior question."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from server.code.app.search.related_methods import place_related
from server.code.app.search.serve import _serve_page
from server.code.app.search.window import _saturation_skip_reason
from server.code.domain.units import CodeUnit, budget_units
from tests.unit.test_code_related_methods import _order, _state
from tests.unit.test_code_script_factories import _unit

_SETUP = """constructor(input, options) {
    const {sortOrder} = options;
    const list = collect(input, options.pageSize);
    arrange(list, sortOrder);
    this.list = list;
}"""
_QUERY = "I load 'https://shop.example/items' with pageSize 3 and sortOrder descending. What values will appear?"


def _menu(path: str = "src/menu.ts") -> list[CodeUnit]:
    caller = _unit("Menu::constructor", _SETUP, path=path, start=30)
    first = _unit(
        "collect", "const collect = (items, pageSize) => items.slice(0, pageSize);", path=path
    )
    second = _unit(
        "arrange",
        "const arrange = (data, config) => data.sort(config.sortOrder);",
        path=path,
        start=5,
    )
    doc = _unit("pageSize", "Page size", path="docs/guide.md")
    doc.kind = "comment_block"
    fillers = [_unit(f"item{i}", "function item() {}", path=f"other/{i}.ts") for i in range(4)]
    rows = [caller, *fillers[:2], doc, *fillers[2:], first, second]
    for i, unit in enumerate(rows):
        unit.score = 1 / (i + 1)
        unit.vector_rank = i + 1
    return rows


@pytest.mark.parametrize("path", ["src/menu.ts", "src/menu.js"])
async def test_options_keep_the_local_helpers_across_page_depths(path: str) -> None:
    rows = _menu(path)
    original = [u.model_copy() for u in rows]
    for depth in (1, 3, 5, len(rows)):
        st = _state()
        ranked = await _order(st, rows, _QUERY, k=depth)
        assert [u.unit_id for u in ranked[:4]] == [
            "Menu::constructor",
            "collect",
            "arrange",
            "pageSize",
        ]
        assert [u.vector_rank for u in ranked[:4]] == [1, 7, 8, 4]
        assert st.result.pool == ranked
        assert [u.score for u in ranked] == sorted((u.score for u in ranked), reverse=True)
        assert rows == original


async def test_a_tight_page_serves_the_helpers_instead_of_filling_it_with_setup() -> None:
    rows = _menu()
    rows[0].body = rows[0].body.replace("{sortOrder}", "/*" + "input " * 400 + "*/ {sortOrder}")
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    cap = budget_units(ranked[:5], 0)[1] - 1
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        st,
        ranked,
        top_k=5,
        token_budget=cap,
        bodies="auto",
        track_path="",
        embedder=None,
        question=_QUERY,
    )
    units = st.result.units
    assert [u.body for u in units[1:3]] == [u.body for u in rows[-2:]]
    assert st.result.tokens_returned <= cap


async def test_one_helper_uses_the_input_and_computes_the_requested_result() -> None:
    rows = _menu()
    rows[0] = _unit(
        "process", "export const process = job => inspect(job.fileCount, job.onEvent);", start=30
    )
    rows[0].score = 1
    rows[-1] = _unit(
        "inspect", "const inspect = (fileCount, fn) => fn({doneCount: fileCount});", start=5
    )
    query = "I pass onEvent and fileCount is 7. What doneCount does the callback receive?"
    st = _state()
    ranked = await _order(st, rows, query)
    assert [u.unit_id for u in ranked[:2]] == ["process", "inspect"]
    assert st.body_group == ("process", "inspect")


@pytest.mark.parametrize(
    "query",
    [
        "Where is pageSize defined? What does sortOrder do?",
        "Which examples use pageSize with sortOrder?",
        "What does collect() do with pageSize and sortOrder?",
        "What tests cover pageSize and sortOrder?",
        "What does the documentation say about pageSize and sortOrder?",
        "What happens in src/menu.ts when I set pageSize and sortOrder?",
        "What does the pageSize heading say about sortOrder?",
        "How does pageSize affect the menu?",
    ],
)
async def test_lookups_and_explicit_targets_keep_the_ranked_order(query: str) -> None:
    rows = _menu()
    assert await place_related(_state(), rows, query, []) is rows
    assert _saturation_skip_reason(route="hybrid", path_prefix="", query=query, head=rows)


@pytest.mark.parametrize(
    "call",
    [
        "other.collect(input, options.pageSize);",
        "const collect = other; collect(input, options.pageSize);",
        "const f = () => collect(input, options.pageSize);",
        "/* collect(input, options.pageSize); */",
        "const s = 'collect(input, options.pageSize)';",
        "const s = `collect(input, options.pageSize)`;",
        "const s = /collect(input, options.pageSize)/;",
        "collect(input, options.sortOrder);",
        "collect(input, 'pageSize');",
        "collect(input, options.pageSizeExtra);",
    ],
)
async def test_the_caller_must_pass_the_named_option_to_a_local_binding(call: str) -> None:
    rows = _menu()
    rows[0].body = _SETUP.replace("const list = collect(input, options.pageSize);", call)
    assert await place_related(_state(), rows, _QUERY, []) is rows


_PRIVATE = "I set menu.allowedKeys and prefer X-Main over X-Backup. What is used if menu.limit exceeds maxItems?"


def _private() -> list[CodeUnit]:
    caller = _unit("Menu::#run", "#run(item) { return this.#choose(item); }", start=20)
    first = _unit(
        "Menu::#choose",
        "#choose(item) { const key = readKey(item); if (menu.allowedKeys.includes(key)) return this.#cap(menu); }",
        start=30,
    )
    second = _unit(
        "Menu::#cap", "#cap(menu) { return Math.min(menu.maxItems, menu.limit); }", start=40
    )
    key = _unit(
        "readKey", "export const readKey = x => x['X-Main'] ?? x['X-Backup'];", path="src/key.ts"
    )
    key.symbol = "src.key::readKey"
    fillers = [_unit(f"item{i}", "function item() {}", path=f"other/{i}.ts") for i in range(4)]
    rows = [fillers[0], caller, fillers[1], fillers[2], key, fillers[3], first, second]
    for i, unit in enumerate(rows):
        unit.score = 1 / (i + 1)
        unit.vector_rank = i + 1
    return rows


async def test_private_methods_use_the_fields_and_keep_the_ranked_literal_source() -> None:
    rows = _private()
    st = _state()
    ranked = await _order(st, rows, _PRIVATE)
    assert st.body_group == ("Menu::#choose", "Menu::#cap", "readKey")
    assert ranked[0] == rows[0]
    assert [u.unit_id for u in ranked[1:4]] == list(st.body_group)
    assert ranked[4].unit_id == "Menu::#run"


@pytest.mark.parametrize(
    "change",
    [
        "parameter",
        "elided",
        "duplicate",
        "other_file",
        "overlap",
        "oversize",
        "lexical",
        "named",
        "namespace",
        "competing",
    ],
)
async def test_ambiguous_or_incomplete_helpers_keep_the_order(change: str) -> None:
    rows = _menu()
    st = _state()
    extra = []
    if change == "parameter":
        rows[0].body = _SETUP.replace("input, options)", "input, options, collect)")
    elif change == "elided":
        rows[-1].elided = True
    elif change == "duplicate":
        extra.append(_unit("arrange#2", "const arrange = x => x;"))
    elif change == "other_file":
        rows[-1].path = "other/menu.ts"
    elif change == "overlap":
        rows[-1].start_line = rows[-1].end_line = rows[-2].start_line
    elif change == "oversize":
        rows[0].body += " " * 8192
    elif change == "lexical":
        rows[-2].via = "lexical"
    elif change == "named":
        st.definition_rows = [dict(chunk_id=rows[0].unit_id, symbol_ids=["m"])]
        st.work["named_definitions"] = 1
    elif change == "namespace":
        rows[-1].namespace = "other"
    elif change == "competing":
        rows[1] = _unit("sortOrder", "const sortOrder = x => x;", path="lib/sort.ts")
    assert await place_related(st, rows, _QUERY, extra) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "change", ["class", "file", "receiver", "callback", "duplicate", "string", "static"]
)
async def test_private_calls_require_the_same_class_and_receiver(change: str) -> None:
    rows = _private()
    extra = []
    if change == "class":
        rows[-1].symbol = "src.menu::Other::#cap"
    elif change == "file":
        rows[-1].path = "src/other.ts"
    elif change == "receiver":
        rows[-2].body = rows[-2].body.replace("this.#cap", "other.#cap")
    elif change == "callback":
        rows[-2].body = rows[-2].body.replace("return this.#cap", "return () => this.#cap")
    elif change == "duplicate":
        extra.append(_unit("Menu::#run#2", "#run() {}"))
    elif change == "string":
        rows[-1].body = "#cap(menu) { return 'maxItems'; }"
    elif change == "static":
        rows[-1].body = "static " + rows[-1].body
    assert await place_related(_state(), rows, _PRIVATE, extra) is rows


@pytest.mark.parametrize(
    "change",
    ["comment", "unexported", "ambiguous", "other_directory", "shadow", "signature", "annotation"],
)
async def test_unsupported_exports_do_not_join_the_group(change: str) -> None:
    rows = _private()
    if change == "comment":
        rows[4].body = "export const readKey = x => x['X-Main']; // X-Backup"
    elif change == "signature":
        rows[4].body = "export const readKey = (x: Record<'X-Main' | 'X-Backup', string>) => x.alt;"
    elif change == "annotation":
        rows[
            4
        ].body = (
            "export const readKey = x => { const y: 'X-Main' | 'X-Backup' = x.alt; return y; };"
        )
    elif change == "unexported":
        rows[4].body = rows[4].body.removeprefix("export ")
    elif change == "ambiguous":
        rows.append(
            _unit("readKey", "export const readKey = item => item.key;", path="src/extra.ts")
        )
        rows[-1].unit_id = "alternate"
    elif change == "other_directory":
        rows[4].path = "other/key.ts"
    elif change == "shadow":
        rows[-2].body = rows[-2].body.replace("#choose(item)", "#choose(item, readKey)")
    st = _state()
    await place_related(st, rows, _PRIVATE, [])
    assert st.body_group == ("Menu::#choose", "Menu::#cap")


async def test_deadline_stops_before_another_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.search import script_options
    from server.code.app.search.script_evidence import parse_script
    from server.code.domain.deadline import Budget

    st = _state()
    deadline = st.result.budget = Budget(10_000)

    def expire(path: str, data: bytes) -> object:
        deadline.ms = 0
        return parse_script(path, data)

    parser = Mock(side_effect=expire)
    monkeypatch.setattr(script_options, "parse_script", parser)
    rows = _menu()
    assert await place_related(st, rows, _QUERY, []) is rows
    parser.assert_called_once()
    assert st.result.partial
    assert not st.body_group


def test_only_a_document_heading_matching_options_in_the_lead_can_be_ignored() -> None:
    rows = _menu()
    assert not _saturation_skip_reason(route="hybrid", path_prefix="", query=_QUERY, head=rows)
    rows[3].kind = "function"
    assert (
        _saturation_skip_reason(route="hybrid", path_prefix="", query=_QUERY, head=rows)
        == "named_symbol"
    )
    rows[3].kind = "comment_block"
    rows[0].body = "constructor() {}"
    assert (
        _saturation_skip_reason(route="hybrid", path_prefix="", query=_QUERY, head=rows)
        == "named_symbol"
    )


@pytest.mark.parametrize(
    ("heading", "body"),
    [
        ("DataTable", _SETUP),
        ("DataTable::pageSize", _SETUP),
        ("extraField", _SETUP),
        ("pageSize", "constructor(pageSize, sortOrder) {}"),
        ("pageSize", "constructor() { this.listen((pageSize, sortOrder) => pageSize * 2); }"),
        ("pageSize", "constructor() { function f(pageSize, sortOrder) { return pageSize; } }"),
        ("pageSize", "constructor() { const f = (pageSize, sortOrder) => pageSize; }"),
        ("pageSize", "constructor() { const values = [item, pageSize, sortOrder, 1]; }"),
        ("pageSize", "constructor() { /* render(pageSize, sortOrder) */ }"),
        ("pageSize", "constructor() { render('pageSize', 'sortOrder'); }"),
        ("pageSize", "constructor() { return `render(pageSize, sortOrder)`; }"),
        ("pageSize", "constructor() { // render(pageSize, sortOrder)\n}"),
    ],
)
async def test_unrelated_headings_and_noncode_keep_the_same_file_together(
    heading: str,
    body: str,
) -> None:
    rows = _menu()[:4]
    rows[0] = _unit("Menu::constructor", body, start=30)
    rows[1] = _unit("Menu::render", "render() {}", start=60)
    rows[3].symbol = f"docs.guide::{heading}"
    for unit, score in zip(rows, [1.0, 0.94, 0.93, 0.90], strict=True):
        unit.score = score
    query = "I set pageSize, sortOrder and extraField in DataTable. What values will appear?"
    assert await _order(_state(), rows, query, k=4) == rows
    assert (
        _saturation_skip_reason(route="hybrid", path_prefix="", query=query, head=rows)
        == "named_symbol"
    )


@pytest.mark.parametrize(
    "declaration",
    [
        "const defaults: {pageSize: number, sortOrder: string} = getDefaults();",
        "type Defaults = {pageSize: number, sortOrder: string};",
        "interface Defaults { pageSize: number; sortOrder: string; }",
        "type Defaults = typeof options.pageSize | typeof options.sortOrder;",
        "const defaults = getDefaults<{pageSize: number, sortOrder: string}>();",
        "const defaults = getDefaults() as {pageSize: number, sortOrder: string};",
    ],
)
async def test_type_only_fields_do_not_qualify_a_helper(declaration: str) -> None:
    rows = _menu()[:-1]
    rows[-1].body = (
        "const collect = (items, size) => { " + declaration + " return items.slice(0, size); };"
    )
    st = _state()
    assert await place_related(st, rows, _QUERY, []) is rows
    assert not st.body_group
