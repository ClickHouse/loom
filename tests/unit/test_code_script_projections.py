"""A wrapper can pass only part of a validated options object to a worker."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from server.code.app.search.related_methods import place_related
from server.code.app.search.result_windows import fit_result_windows
from server.code.app.search.script_projections import select_projection
from server.code.app.search.serve import _serve_page
from server.code.domain.deadline import Budget
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from tests.unit.test_code_related_methods import _order, _state
from tests.unit.test_code_script_factories import _unit

_QUERY = "Our service uses tools.menu(data, {fold: true, seed: 7}). What does it return? When will it throw?"
_OPTIONS = "var defaults = { fold: false, seed: 0, max: 8 };"
_VALIDATE = """var check = function (opts) {
    if (!opts) return defaults;
    /* first */
    if (typeof opts.fold !== 'boolean') throw TypeError();
    var seed = opts.seed;
    if (opts.max && seed > opts.max) throw RangeError();
    return { fold: opts.fold === true, seed: seed };
};"""
_WORKER = """var menu = function menu(value, index, mode) {
    /* middle */
    if (mode.lower && value === mode.target) {
        return index;
    }
    if (value === null) return -1;
    return value;
};"""
_ENTRY = """module.exports = function (data, options) {
    var settings = check(options);
    /* last */
    var mode = { lower: settings.fold, target: settings.seed };
    var out = [];
    for (var i=0; i<data.length; ++i) {
        out.push(menu(data[i], i, mode));
    }
    return out;
};"""


def _rows(*, large: bool = False) -> list[CodeUnit]:
    def source(name: str, text: str, line: int) -> CodeUnit:
        if large:
            text = text.replace("/*", "/*" + " fill" * 250)
        return _unit(name, text, start=line, path="src/menu.js")

    defaults = source("defaults", _OPTIONS, 4)
    defaults.kind = "class_skeleton"
    rows = [
        source("check", _VALIDATE, 10),
        *[_unit(f"extra{i}", "function extra() {}", path=f"lib/{i}.js") for i in range(6)],
        source("default", _ENTRY, 50),
        defaults,
        source("menu", _WORKER, 30),
    ]
    for rank, row in enumerate(rows, 1):
        row.score = 1 / rank
        row.vector_rank = rank
    return rows


@pytest.mark.parametrize(
    "query",
    [
        _QUERY,
        _QUERY.replace("Our service uses", "I call"),
        _QUERY.replace("data,", "{x: 1},"),
    ],
)
async def test_one_call_keeps_the_validation_wrapper_and_matching_condition(query: str) -> None:
    rows = _rows()
    before = [r.model_copy() for r in rows]
    prefix = []
    for k in (1, 3, 5, 10):
        st = _state()
        ranked = await _order(st, rows, query, k=k)
        assert st.body_group == ("check", "menu", "default")
        assert st.supporting_ids == ("defaults",)
        assert [u.unit_id for u in ranked[:4]] == list(st.body_group + st.supporting_ids)
        assert [u.vector_rank for u in ranked[:4]] == [1, 10, 8, 9]
        assert not prefix or prefix == ranked
        prefix = ranked
        assert st.result.pool == ranked
        assert rows == before


@pytest.mark.parametrize("large", [False, True])
async def test_fit_only_verified_physical_ranges_and_keep_the_cursor_pool(large: bool) -> None:
    rows = _rows(large=large)
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    # Neither the example nor its follow-up supplies max.
    checks = frozenset({10, 13, 14, 16, 17})
    assert st.result_windows == {"menu": (32, 36), "check": checks, "default": (53, 59)}
    before = [u.model_copy() for u in ranked]
    cap = budget_units(ranked[:5], 0)[1] if not large else 650
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        st,
        ranked,
        top_k=5,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=_QUERY,
    )
    page = st.result.units
    assert [u.unit_id for u in page] == [u.unit_id for u in ranked[:5]]
    assert st.result.tokens_returned <= cap
    assert all(u.body and not u.elided for u in page[:4])
    for unit, original in zip(page[:4], ranked, strict=False):
        if not large or unit.unit_id == "defaults":
            assert unit.body == original.body and unit.granularity == "unit"
        elif unit.unit_id == "check":
            assert unit.granularity == "preview"
            assert (unit.start_line, unit.end_line) == (original.start_line, original.end_line)
            assert unit.next == f"code.symbol name={original.symbol}"
            assert unit.body == "".join(
                f"{line}\t{text}"
                for line, text in enumerate(
                    original.body.splitlines(keepends=True), original.start_line
                )
                if line in checks
            )
        else:
            assert unit.granularity == "window"
            assert (unit.start_line, unit.end_line) == st.result_windows[unit.unit_id]
            assert (
                unit.body.splitlines()
                == original.body.splitlines()[
                    unit.start_line - original.start_line : unit.end_line - original.start_line + 1
                ]
            )
    assert ranked == before == st.result.pool


def _replace(unit: CodeUnit, old: str, new: str) -> None:
    assert old in unit.body
    unit.body = unit.body.replace(old, new)
    unit.end_line = unit.start_line + len(unit.body.splitlines()) - 1


def _conditional_exit(worker: CodeUnit, guard: str) -> None:
    _replace(
        worker,
        "return value;",
        f"""let child = value;
    if (value.ready) child = value.child;
    {guard}
    return menu(child, index, mode);""",
    )


@pytest.mark.parametrize("fallback", ["return value;", "throw RangeError();"])
async def test_earlier_guards_and_the_final_alternative_stay_visible(fallback: str) -> None:
    rows = _rows(large=True)
    _replace(
        rows[0],
        "if (typeof",
        "if (opts.max == null) throw TypeError();\n    if (typeof",
    )
    _replace(rows[7], "var mode", "if (settings.fold) return [];\n    var mode")
    _replace(rows[9], "if (mode.lower", "if (!value) throw RangeError();\n    if (mode.lower")
    _replace(rows[9], "return value;", fallback)
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    page = fit_result_windows(ranked[:5], st.result_windows, (0, 1, 2, 3), 790)
    assert page
    check, worker, wrapper = page[0][:3]
    assert "if (opts.max == null) throw TypeError();" in check.body
    assert "if (!value) throw RangeError();" in worker.body
    assert worker.body.rstrip().endswith(fallback)
    assert "if (settings.fold) return [];" in wrapper.body


async def test_only_guards_on_absent_options_can_leave_the_preview() -> None:
    rows = _rows(large=True)
    check = rows[0]
    check.signature = "check(opts)"
    _replace(
        check,
        "if (typeof",
        """if (typeof opts.other !== 'undefined' && opts.other < 0) throw RangeError();
    if (opts.hidden && opts.hidden !== true) throw TypeError();
    if (opts.extra || opts.fold) throw RangeError();
    if (opts.foo) log(); else throw RangeError();
    if (opts.toString) throw RangeError();
    var ceiling = opts.limit;
    if (ceiling == null) throw TypeError();
    if (opts.max && opts.max !== 8) throw TypeError();
    if (typeof""",
    )
    _replace(check, "seed: seed };", "seed: seed,\n        max: opts.max,\n        extra: 0 };")
    query = _QUERY + " What if I also set max: 5?"
    projection = await select_projection(_state(), rows, query, [])
    assert projection
    trial = [rows[i] for i in projection.selected]
    page = fit_result_windows(trial, projection.windows, (0, 1, 2, 3), 700)
    assert page
    excerpt = page[0][0]
    assert excerpt.granularity == "preview" and excerpt.signature == check.signature
    assert "opts.other" not in excerpt.body and "opts.hidden" not in excerpt.body
    for evidence in (
        "opts.extra || opts.fold",
        "else throw RangeError()",
        "if (opts.toString)",
        "var ceiling = opts.limit",
        "if (ceiling == null)",
        "if (opts.max && opts.max !== 8)",
        "max: opts.max",
    ):
        assert evidence in excerpt.body


async def test_a_follow_up_can_reach_a_renamed_result_through_a_local() -> None:
    rows = _rows(large=True)
    _replace(rows[0], "var seed", "var limit = opts.max;\n    var seed")
    _replace(
        rows[0],
        "seed: seed };",
        "seed: seed,\n        ceiling: limit,\n        unrelated: true\n    };",
    )
    projection = await select_projection(_state(), rows, _QUERY + " What if I set max: 8?", [])
    assert projection
    trial = [rows[i] for i in projection.selected]
    page = fit_result_windows(trial, projection.windows, (0, 1, 2, 3), 650)
    assert page
    excerpt = page[0][0]
    assert "var limit = opts.max" in excerpt.body
    assert "ceiling: limit" in excerpt.body
    assert "unrelated: true" not in excerpt.body


async def test_the_named_body_keeps_its_original_budget_even_if_a_window_fits() -> None:
    rows = _rows(large=True)
    rows.insert(1, rows.pop())
    _replace(rows[0], "/*", "/*" + " extra" * 200)
    st = _state()
    query = _QUERY.replace("Our service uses", "I call")
    ranked = await place_related(st, rows, query, [])
    cards, cost = budget_units(rows[:5], 0, bodies="none")
    budget = cost + estimate_unit_tokens(rows[1]) - estimate_unit_tokens(cards[1])
    assert budget_units(rows[:5], budget)[0][1].body == rows[1].body
    assert st.body_group == ("check", "menu", "default")
    assert st.supporting_ids == ("defaults",)
    compact = fit_result_windows(ranked[:5], st.result_windows, (0, 1, 2, 3), budget)
    assert compact and compact[0][1].granularity == "window"
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        st,
        ranked,
        top_k=5,
        bodies="auto",
        token_budget=budget,
        track_path="",
        embedder=None,
        question=query,
    )
    assert st.result.units[1].body == rows[1].body
    assert st.result.tokens_returned <= budget


async def test_a_short_validator_stays_whole_when_the_rest_of_the_page_fits() -> None:
    rows = _rows(large=True)
    rows[0].body = _VALIDATE
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    page = fit_result_windows(ranked[:5], st.result_windows, (0, 1, 2, 3), 650)
    assert page
    assert page[0][0].body == _VALIDATE
    assert page[0][2].granularity == "window"


@pytest.mark.parametrize("conditional", [False, True])
async def test_unused_annotation_space_can_restore_the_verified_table(conditional: bool) -> None:
    from server.code.app.search.handler import _charge_annotations

    rows = _rows(large=True)
    if conditional:
        _conditional_exit(rows[9], "if (!mode.lower) return child;")
    _replace(rows[8], "max: 8", "max: 8" + "".join(f", field{i}: 0" for i in range(60)))
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        st,
        ranked,
        top_k=5,
        bodies="auto",
        token_budget=540,
        track_path="",
        embedder=None,
        question=_QUERY,
        defer_body=True,
    )
    res = st.result
    assert res.units[3].elided
    assert all(u.body for u in res.units[:3])
    if conditional:
        assert res.units[1].body.rstrip().endswith("if (value === null) return -1;")
    pending = res.deferred_source
    assert pending and pending.changes == ((res.units[3], ranked[3]),)
    total = res.tokens_returned + pending.extra_tokens + 1
    _charge_annotations(res, spent=1, reserve=340, token_budget=total)
    assert res.tokens_returned == total
    assert res.units[3].body == rows[8].body
    assert res.pool == ranked


@pytest.mark.parametrize(
    "statement",
    [
        "assert.ok(opts.max != null);",
        "if (!opts.max) fail();",
        "const checked = verify(opts.max);",
        "new Guard(opts.max);",
    ],
)
async def test_a_call_can_reject_an_absent_key(statement: str) -> None:
    rows = _rows(large=True)
    _replace(rows[0], "var seed", f"{statement}\n    var seed")
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    page = fit_result_windows(ranked[:5], st.result_windows, (0, 1, 2, 3), 660)
    assert page and statement in page[0][0].body


@pytest.mark.parametrize(
    ("binding", "expression"),
    [
        ("", "opts.format.key"),
        ("", "opts.format[0]"),
        ("var format = opts.format;", "format.key"),
        ("const { key } = opts.format;", "key"),
    ],
)
async def test_evaluating_an_unused_property_can_throw(binding: str, expression: str) -> None:
    rows = _rows(large=True)
    if binding:
        _replace(rows[0], "var seed", f"{binding}\n    var seed")
    _replace(rows[0], "return { fold:", f"return {{\n        format: {expression},\n        fold:")
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        st,
        ranked,
        top_k=5,
        bodies="auto",
        token_budget=740,
        track_path="",
        embedder=None,
        question=_QUERY,
    )
    check = st.result.units[0]
    assert binding in check.body and f"format: {expression}," in check.body
    assert st.result.tokens_returned <= 740


@pytest.mark.parametrize(
    "statement",
    [
        "if (isCompact) defaults.max = 1;",
        "defaults['max'] = 1;",
        "delete defaults.max;",
        "defaults.max--;",
        "const limits = defaults; limits.max = 1;",
        "Object.assign(defaults, { max: 1 });",
        "reset({ defaults });",
        "defaults.reset();",
    ],
)
async def test_a_mutable_limit_keeps_the_original_validator(statement: str) -> None:
    rows = _rows(large=True)
    _replace(
        rows[0],
        "if (opts.max && seed > opts.max)",
        f"{statement}\n    if (seed > defaults.max)",
    )
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        st,
        ranked,
        top_k=5,
        bodies="auto",
        token_budget=765,
        track_path="",
        embedder=None,
        question=_QUERY,
    )
    assert st.result.units[0].body == rows[0].body
    assert [u.unit_id for u in st.result.units] == [u.unit_id for u in rows[:5]]
    assert st.result.tokens_returned <= 765


async def test_a_guard_can_read_a_limit_from_the_options_table() -> None:
    rows = _rows(large=True)
    _replace(rows[0], "opts.max && seed > opts.max", "seed > defaults.max")
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    page = fit_result_windows(ranked[:5], st.result_windows, (0, 1, 2, 3), 650)
    assert page
    check, worker, wrapper, table = page[0][:4]
    assert check.granularity == "preview" and "if (seed > defaults.max)" in check.body
    assert worker.body and wrapper.body and table.body == _OPTIONS


@pytest.mark.parametrize(
    ("binding", "guard"),
    [
        ("const max = 6;", "if (isOutOfRange(opts.seed, { max })) throw RangeError();"),
        ("const { max = 6 } = limits;", "if (opts.seed > max) throw RangeError();"),
    ],
)
async def test_preview_keeps_limits_passed_or_bound_by_shorthand(binding: str, guard: str) -> None:
    rows = _rows(large=True)
    _replace(rows[0], "var seed", f"const fold = false;\n    {binding}\n    {guard}\n    var seed")
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    page = fit_result_windows(ranked[:5], st.result_windows, (0, 1, 2, 3), 650)
    assert page
    check = page[0][0]
    assert check.granularity == "preview"
    assert guard in check.body and binding in check.body
    assert "const fold" not in check.body


@pytest.mark.parametrize(
    ("original", "consumer"),
    [
        ("var mode", "if (settings.max < 7) return [];\n    var mode"),
        ("var mode", "data = data.slice(0, settings.max);\n    var mode"),
        (
            "var mode",
            "data = data.filter(function (item) { return item < settings.max; });\n    var mode",
        ),
        ("i<data.length", "i<settings.max"),
        ("return out;", "return out.slice(0, settings.max);"),
    ],
)
async def test_a_wrapper_can_use_an_option_even_when_the_caller_omits_it(
    original: str,
    consumer: str,
) -> None:
    rows = _rows(large=True)
    _replace(rows[0], "return { fold:", "return {\n        max: opts.max || 5,\n        fold:")
    _replace(rows[7], original, consumer)
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    page = fit_result_windows(ranked[:5], st.result_windows, (0, 1, 2, 3), 690)
    assert page
    assert "max: opts.max || 5," in page[0][0].body
    assert consumer in page[0][2].body


@pytest.mark.parametrize(
    "loop",
    [
        "for (const n of opts.weights) total += n;",
        "while (total !== opts.limit) total++;",
        "if (!opts.limit) { do { total++; } while (total !== opts.limit); }",
    ],
)
async def test_iteration_can_prevent_the_worker_from_running(loop: str) -> None:
    rows = _rows(large=True)
    _replace(rows[0], "var seed", f"var total = 0;\n    {loop}\n    var seed")
    _replace(rows[0], "return { fold:", "return {\n        total: total,\n        fold:")
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        st,
        ranked,
        top_k=5,
        bodies="auto",
        token_budget=770,
        track_path="",
        embedder=None,
        question=_QUERY,
    )
    check, worker, wrapper = st.result.units[:3]
    assert check.granularity == "preview"
    assert "var total = 0;" in check.body and loop in check.body
    assert worker.body and wrapper.body
    assert st.result.tokens_returned <= 770


@pytest.mark.parametrize(
    ("setting", "visible"),
    [
        ("typeof opts.limit === 'number' ? opts.limit : defaults.limit", False),
        ("typeof opts.limit === 'undefined' ? defaults.limit : opts.limit", False),
        ("opts.limit || defaults.limit", False),
        ("opts.limit || defaults.max", True),
        ("opts.max || 1", True),
        ("!!opts.limit", False),
        ("!!opts.fold", True),
        ("opts.limit === false ? defaults.limit : 9", True),
    ],
)
async def test_an_omitted_option_can_reuse_only_its_own_default(
    setting: str, visible: bool
) -> None:
    rows = _rows(large=True)
    _replace(rows[8], "max: 8", "limit: false, max: 8")
    _replace(rows[0], "return { fold:", f"return {{\n        limit: {setting},\n        fold:")
    _replace(rows[7], "return out;", "return out.slice(0, settings.limit);")
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    fitted = fit_result_windows(ranked[:5], st.result_windows, (0, 1, 2, 3), 650)
    assert fitted
    assert (f"limit: {setting}," in fitted[0][0].body) == visible


@pytest.mark.parametrize("top_k", [3, 5])
@pytest.mark.parametrize(
    ("binding", "value"),
    [
        ("", "opts.max || defaults.max"),
        ("var max = opts.max || defaults.max;", "max"),
        ("", "!!opts.max"),
    ],
)
async def test_a_hidden_table_keeps_the_assignment_that_sets_a_limit(
    top_k: int, binding: str, value: str
) -> None:
    from server.code.app.search.handler import _charge_annotations

    rows = _rows(large=True)
    _replace(rows[8], "max: 8", "max: false" + "".join(f", field{i}: 0" for i in range(60)))
    if binding:
        _replace(rows[0], "var seed", f"{binding}\n    var seed")
    _replace(rows[0], "return { fold:", f"return {{\n        max: {value},\n        fold:")
    _replace(rows[7], "return out;", "return out.slice(0, settings.max);")
    st = _state()
    ranked = await _order(st, rows, _QUERY, k=top_k)
    cap = 650 if top_k == 3 else 540
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        st,
        ranked,
        top_k=top_k,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=_QUERY,
        defer_body=True,
    )
    res = st.result
    assert res.tokens_returned <= cap
    assert all(u.body for u in res.units[:3])
    assert "settings.max" in res.units[2].body
    assert binding in res.units[0].body and f"max: {value}," in res.units[0].body
    if top_k == 5:
        assert res.units[3].elided
        pending = res.deferred_source
        assert pending
        total = res.tokens_returned + pending.extra_tokens + 1
        _charge_annotations(res, spent=1, reserve=340, token_budget=total)
        assert res.units[3].body == rows[8].body
        assert res.tokens_returned <= total
    assert res.pool == ranked


@pytest.mark.parametrize("fits", [False, True])
async def test_a_table_and_the_shorter_checks_must_fit_together(fits: bool) -> None:
    from server.code.app.search.handler import _charge_annotations

    rows = _rows(large=True)
    _replace(rows[8], "max: 8", "max: 8" + "".join(f", field{i}: 0" for i in range(60)))
    setting = "max: opts.max || defaults.max,"
    _replace(
        rows[0], "return { fold:", f"return {{\n        {setting} //{' note' * 100}\n        fold:"
    )
    _replace(rows[7], "return out;", "return out.slice(0, settings.max);")
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        st,
        ranked,
        top_k=5,
        bodies="auto",
        token_budget=540,
        track_path="",
        embedder=None,
        question=_QUERY,
        defer_body=True,
    )
    res = st.result
    assert setting in res.units[0].body and res.units[3].elided
    assert any(u.elided for u in res.units[1:3])
    pending = res.deferred_source
    assert pending
    total = res.tokens_returned + pending.extra_tokens + int(fits)
    _charge_annotations(res, spent=1, reserve=340, token_budget=total)
    assert res.tokens_returned <= total
    if fits:
        assert setting not in res.units[0].body
        assert res.units[3].body == rows[8].body
        assert all(u.body for u in res.units[:4])
    else:
        assert setting in res.units[0].body and res.units[3].elided
    assert res.pool == ranked


async def test_numbered_statements_preserve_code_and_strip_only_whole_comment_lines() -> None:
    rows = _rows(large=True)
    _replace(
        rows[9],
        "if (mode.lower",
        "value = String(value); // conversion\n    // explanatory note\n    if (mode.lower",
    )
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    fitted = fit_result_windows(ranked[:5], st.result_windows, (0, 1, 2, 3), 650)
    assert fitted
    worker = fitted[0][1]
    assert worker.granularity == "preview"
    assert "explanatory note" not in worker.body
    assert "value = String(value); // conversion" in worker.body
    for line in worker.body.splitlines():
        number, text = line.split("\t", 1)
        original = rows[9].body.splitlines()[int(number) - rows[9].start_line]
        spaces = len(original) - len(original.lstrip(" "))
        assert text == " " * ((spaces + 3) // 4) + original.lstrip(" ")


@pytest.mark.parametrize("literal", ["`one\n\n    two`", "'one\\\n    two'"])
async def test_an_option_branch_keeps_spaces_and_blank_lines_in_values(literal: str) -> None:
    rows = _rows(large=True)
    _replace(rows[9], "if (mode.lower", "// explanation\n    if (mode.lower")
    _replace(rows[9], "return index;", f"return {literal};")
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    fitted = fit_result_windows(ranked[:5], st.result_windows, (0, 1, 2, 3), 680)
    assert fitted
    worker = fitted[0][1]
    assert worker.granularity == "window"
    assert literal in worker.body


async def test_the_data_transformation_and_computed_fallback_stay_visible() -> None:
    rows = _rows(large=True)
    _replace(rows[7], "var mode", "data = data.filter(Boolean);\n    var mode")
    _replace(rows[9], "return value;", "const parsed = String(value);\n    return parsed;")
    st = _state()
    ranked = await _order(st, rows, _QUERY.replace("fold: true", "fold: false"))
    page = fit_result_windows(ranked[:5], st.result_windows, (0, 1, 2, 3), 670)
    assert page
    assert "data = data.filter(Boolean);" in page[0][2].body
    assert "const parsed = String(value);" in page[0][1].body
    assert page[0][1].body.rstrip().endswith("return parsed;")


@pytest.mark.parametrize(
    ("binding", "write"),
    [
        ("", "currentLimit = opts.max || 2;"),
        ("var increment = opts.max || 2;", "currentLimit += increment;"),
        ("", "if (!opts.max) currentLimit++;"),
    ],
)
async def test_a_validator_can_set_a_limit_read_only_by_the_wrapper(
    binding: str, write: str
) -> None:
    rows = _rows(large=True)
    _replace(rows[0], "var seed", f"{binding}\n    {write}\n    var seed")
    _replace(rows[7], "return out;", "return out.slice(0, currentLimit);")
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        st,
        ranked,
        top_k=5,
        bodies="auto",
        token_budget=765,
        track_path="",
        embedder=None,
        question=_QUERY,
    )
    check, worker, wrapper = st.result.units[:3]
    assert check.granularity == "preview" and worker.body
    assert binding in check.body and write in check.body
    assert "return out.slice(0, currentLimit);" in wrapper.body
    assert st.result.tokens_returned <= 765


@pytest.mark.parametrize(
    "guard",
    [
        "if (!isNaN(scalar)) return scalar * 2;",
        "if (!mode.lower) return scalar;",
        "if (!mode.lower) throw RangeError(scalar);",
    ],
)
async def test_a_scalar_conversion_can_precede_recursive_descent(guard: str) -> None:
    rows = _rows(large=True)
    _replace(
        rows[9],
        "return value;",
        f"""const scalar = Number(value);
    {guard}
    const child = value.child;
    return menu(child, index, mode);""",
    )
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    page = fit_result_windows(ranked[:5], st.result_windows, (0, 1, 2), 715)
    assert page
    worker = page[0][1]
    assert "const scalar = Number(value);" in worker.body
    assert worker.body.rstrip().endswith(guard)


async def test_an_early_exit_can_be_independent_of_a_preceding_local() -> None:
    rows = _rows(large=True)
    _replace(
        rows[9],
        "return value;",
        """const child = value.child;
    if (!mode.lower) return value;
    return menu(child, index, mode);""",
    )
    st = _state()
    ranked = await _order(st, rows, _QUERY.replace("fold: true", "fold: false"))
    page = fit_result_windows(ranked[:5], st.result_windows, (0, 1, 2), 710)
    assert page
    assert page[0][1].body.rstrip().endswith("if (!mode.lower) return value;")


@pytest.mark.parametrize(
    ("guard", "cap", "expand"),
    [
        ("if (!mode.lower) return child;", 595, True),
        ("// conversion failed\n    if (!child) throw RangeError();", 595, True),
        ("if (!mode.lower) return child;", 442, False),
        ("if (!mode.lower) child = value.map(item => { return item; });", 595, False),
    ],
)
async def test_a_conditional_assignment_can_precede_a_worker_exit(
    guard: str, cap: int, expand: bool
) -> None:
    rows = _rows(large=True)
    _conditional_exit(rows[9], guard)
    query = _QUERY.replace("fold: true", "fold: false")
    st = _state()
    ranked = await _order(st, rows, query)
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        st,
        ranked,
        top_k=5,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=query,
    )
    page = st.result.units
    assert all(u.body and not u.elided for u in page[:4])
    assert page[3:] == ranked[3:5]
    assert [u.unit_id for u in page] == [u.unit_id for u in ranked[:5]]
    assert st.result.tokens_returned == sum(map(estimate_unit_tokens, page)) <= cap
    assert st.result.pool == ranked
    worker = page[1]
    if expand:
        assert "let child = value;" in worker.body
        assert "if (value.ready) child = value.child;" in worker.body
        assert worker.body.rstrip().endswith(guard.splitlines()[-1].strip())
        assert "conversion failed" not in worker.body
    else:
        assert worker.body.rstrip().endswith("if (value === null) return -1;")


@pytest.mark.parametrize("cap", [513, 518])
async def test_a_complete_worker_can_cost_less_than_numbered_lines(cap: int) -> None:
    rows = _rows(large=True)
    worker = rows[9] = _rows()[9]
    worker.start_line = 1203
    _replace(worker, "    /* middle */\n", "")
    _conditional_exit(worker, "// skip\n    if (!mode.lower) return child;")
    guards = "".join(f"if (value === {n}) return {n};\n    " for n in range(4))
    _replace(worker, "let child", guards + "let child")
    _replace(worker, "    ", "  ")
    query = _QUERY.replace("fold: true", "fold: false")
    st = _state()
    ranked = await _order(st, rows, query)
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        st,
        ranked,
        top_k=5,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=query,
    )
    assert st.result.units[1] == ranked[1]
    assert st.result.tokens_returned == sum(map(estimate_unit_tokens, st.result.units)) <= cap
    assert st.result.pool == ranked


async def test_a_result_buffer_for_recursion_leaves_the_scalar_answer_visible() -> None:
    rows = _rows(large=True)
    _replace(
        rows[9],
        "return value;",
        """var children;
    if (value.ready) {
        children = value.children;
    } else {
        children = [];
    }
    return menu(children, index, mode);""",
    )
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    page = fit_result_windows(ranked[:5], st.result_windows, (0, 1, 2), 715)
    assert page
    assert page[0][1].body.rstrip().endswith("if (value === null) return -1;")


async def test_a_check_after_a_call_still_precedes_the_recursive_step() -> None:
    rows = _rows(large=True)
    _replace(
        rows[9],
        "return value;",
        """validate(value);
    if (!value.child) throw RangeError();
    return menu(value.child, index, mode);""",
    )
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    page = fit_result_windows(ranked[:5], st.result_windows, (0, 1, 2), 715)
    assert page
    worker = page[0][1]
    assert "validate(value);" in worker.body
    assert worker.body.rstrip().endswith("if (!value.child) throw RangeError();")


async def test_a_write_through_an_alias_keeps_its_input_on_a_short_page() -> None:
    rows = _rows()
    _replace(rows[7], "check(options);", "check(options);\n    var out = data;")
    _replace(rows[7], "var out = [];\n    ", "")
    _replace(rows[7], "out.push(menu(data[i], i, mode));", "out[i] = menu(data[i], i, mode);")
    rows.insert(1, rows.pop(7))
    for rank, row in enumerate(rows, 1):
        row.score = 1 / rank
        row.vector_rank = rank
    query = _QUERY.replace("When will it throw?", "Does it modify the input array?")
    st = _state()
    ranked = await _order(st, rows, query)
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        st,
        ranked,
        top_k=5,
        bodies="auto",
        token_budget=451,
        track_path="",
        embedder=None,
        question=query,
    )
    check, worker, wrapper = st.result.units[:3]
    assert check.body and worker.body
    assert "var out = data;" in wrapper.body
    assert "out[i] = menu(data[i], i, mode);" in wrapper.body
    assert "return out;" in wrapper.body
    assert st.result.tokens_returned <= 451


async def test_the_returned_alias_can_precede_the_validator_call() -> None:
    rows = _rows(large=True)
    _replace(rows[7], "var settings = check(options);\n    ", "")
    _replace(
        rows[7],
        "var mode",
        "const original = data;\n    var settings = check(options);\n    var mode",
    )
    _replace(rows[7], "return out;", "return out.length ? out : original;")
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    page = fit_result_windows(ranked[:5], st.result_windows, (0, 1, 2), 650)
    assert page
    wrapper = page[0][2]
    assert "const original = data;" in wrapper.body
    assert "return out.length ? out : original;" in wrapper.body


@pytest.mark.parametrize("test", ["opts.max", "!opts", "opts.max && opts.seed"])
async def test_a_skipped_branch_can_declare_a_variable_read_afterward(test: str) -> None:
    rows = _rows(large=True)
    _replace(
        rows[0],
        "var seed",
        f"if ({test}) {{ var limit = opts.max; }}\n    "
        "if (limit === undefined) throw RangeError();\n    var seed",
    )
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    page = fit_result_windows(ranked[:5], st.result_windows, (0, 1, 2), 765)
    assert page
    validator = page[0][0]
    assert validator.granularity == "preview"
    assert f"if ({test}) {{ var limit = opts.max; }}" in validator.body
    assert "if (limit === undefined) throw RangeError();" in validator.body


@pytest.mark.parametrize(
    ("limit", "count"),
    [
        ("", ""),
        ("if (opts.max) limit = opts.max;", "if (data.length) count = data.length;"),
        ("limit = limit || 0;", "count = count || 0;"),
    ],
)
async def test_a_read_before_assignment_needs_the_local_declaration(limit: str, count: str) -> None:
    rows = _rows(large=True)
    _replace(
        rows[0],
        "var seed",
        f"var limit;\n    {limit}\n    if (!limit) throw RangeError();\n    var seed",
    )
    _replace(
        rows[7], "var mode", f"var count;\n    {count}\n    if (!count) return [];\n    var mode"
    )
    st = _state()
    ranked = await _order(st, rows, _QUERY)
    page = fit_result_windows(ranked[:5], st.result_windows, (0, 1, 2), 650)
    assert page
    check, _, wrapper = page[0][:3]
    assert "var limit;" in check.body and "if (!limit) throw RangeError();" in check.body
    assert "var count;" in wrapper.body and "if (!count) return [];" in wrapper.body


@pytest.mark.parametrize(
    ("index", "name", "cap"),
    [
        (1, "tools", 600),
        (1, "$data", 650),
        (1, "items$", 650),
        (1, "_Input$Rows2", 650),
        (3, "data", 300),
        (5, "data", 450),
    ],
)
async def test_named_sources_keep_their_prefix_even_with_costlier_helpers(
    index: int, name: str, cap: int
) -> None:
    rows = _rows()
    query = _QUERY if name == "tools" else _QUERY.replace("data", name)
    rows[index] = rows[index].model_copy(
        update={
            "symbol": f"src.index::{name}",
            "body": f"var {name} = {{}};",
            "kind": "class_skeleton",
        }
    )
    rows[7].description = rows[9].description = "Large" * 25
    st = _state()
    ranked = await place_related(st, rows, query, [])
    assert ranked[: index + 1] == rows[: index + 1]
    if index == 1:
        assert ranked[2].unit_id == "menu"
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        st,
        ranked,
        top_k=2 if index == 1 else max(index + 1, 5),
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=query,
    )
    assert st.result.tokens_returned <= cap
    assert st.result.units[index].body == rows[index].body


@pytest.mark.parametrize("numbers", [frozenset(), frozenset({9, 10}), frozenset({10, 18})])
def test_unmappable_lines_cannot_produce_a_preview(numbers: frozenset[int]) -> None:
    unit = _rows()[0]
    assert fit_result_windows([unit], {unit.unit_id: numbers}, (0,), 650) is None


@pytest.mark.parametrize(
    ("row", "old", "new"),
    [
        (0, "function", "async function"),
        (7, "function", "async function"),
        (9, "function", "async function"),
        (0, "opts.fold", "other.fold"),
        (0, "fold: opts.fold", "other: opts.fold"),
        (0, "return defaults", "return fallback"),
        (0, "var seed", "opts = other; var seed"),
        (0, "var seed", "Object.assign(opts, defaults); var seed"),
        (0, "var seed", "arguments[0].max = 3; var seed"),
        (7, "check(options)", "check(data)"),
        (7, "var settings", "var check = other; var settings"),
        (7, "var mode", "settings.fold = true; var mode"),
        (7, "var mode", "const copy = settings; copy.fold = false; var mode"),
        (7, "var mode", "Object.assign(settings, defaults); var mode"),
        (7, "var mode", "mutate({settings}); var mode"),
        (7, "var mode", "settings.reset(); var mode"),
        (7, "var mode", "var menu = other; var mode"),
        (7, "target: settings.seed", "target: config.seed"),
        (7, "target: settings.seed", "target: settings.fold"),
        (7, "target: settings.seed", "lower: settings.seed"),
        (7, "target: settings.seed", "target: settings.seed, ...more"),
        (7, "var out", "mode.target = 0; var out"),
        (7, "var out", "mode = other; var out"),
        (7, "var out", "mutate({mode}); var out"),
        (7, "i, mode", "mode, i"),
        (7, "i, mode", "...items, mode"),
        (7, "out.push(menu(data[i], i, mode))", "out.push(() => menu(data[i], i, mode))"),
        (8, "fold: false", "folded: false"),
        (9, "mode.lower", "other.lower"),
        (9, "mode.lower", "mode.other"),
        (9, "if (mode.lower", "mode['lower'] = false; if (mode.lower"),
        (9, "if (mode.lower", "const copy = mode; copy.lower = false; if (mode.lower"),
        (9, "if (mode.lower", "Object.assign(mode, other); if (mode.lower"),
        (9, "if (mode.lower", "mutate({mode}); if (mode.lower"),
        (9, "if (mode.lower", "mode.reset(); if (mode.lower"),
        (9, "if (mode.lower", "arguments[2].lower = false; if (mode.lower"),
        (9, "return index", "throw TypeError()"),
    ],
)
async def test_field_names_do_not_imply_a_value_path(row: int, old: str, new: str) -> None:
    rows = _rows()
    assert old in rows[row].body
    rows[row].body = rows[row].body.replace(old, new)
    st = _state()
    assert not await select_projection(st, rows, _QUERY, [])
    assert not st.body_group and not st.result_windows


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("tools.menu", "tools.sort"),
        _QUERY.replace("tools.menu", "menu"),
        _QUERY.replace("seed: 7", "size: 3"),
        _QUERY.replace("seed: 7", "...more"),
        _QUERY.replace("seed: 7", "seed: 7, ...more"),
        _QUERY.replace("seed: 7", "seed: 7, [key]: true"),
        _QUERY.replace("seed: 7", "seed: 7, seed: 0"),
        _QUERY.replace("data, ", ""),
        _QUERY.replace("data", "other()"),
        _QUERY.split(". What")[0] + ". Which function calls menu?",
        _QUERY.split(". What")[0] + ". Where is menu defined?",
        _QUERY + " What tests use these flags?",
        "Point me to the tests. " + _QUERY,
        _QUERY.replace("What does", "Point me to the tests. What does"),
    ],
)
async def test_location_and_unrelated_calls_keep_their_own_results(query: str) -> None:
    rows = _rows()
    assert not await select_projection(_state(), rows, query, [])


@pytest.mark.parametrize(
    "fault",
    [
        "another file",
        "another export",
        "overload",
        "truncated",
        "prefix",
        "named",
        "no budget",
        "namespace",
        "unconfirmed",
        "incomplete",
    ],
)
async def test_all_parts_must_identify_one_local_implementation(fault: str) -> None:
    rows = _rows()
    st = _state()
    hidden = []
    match fault:
        case "another file":
            rows[-1].path = "other/menu.js"
        case "another export":
            hidden = [rows[7].model_copy(update={"unit_id": "other"})]
        case "overload":
            rows.append(
                rows[-1].model_copy(update={"unit_id": "overload", "symbol": "src.menu::menu#2"})
            )
        case "truncated":
            rows[7].end_line += 1
        case "prefix":
            st.result.path_prefix = "src/"
        case "named":
            st.definition_rows = [{"chunk_id": "check"}]
        case "no budget":
            st.result.budget = Budget(1, 0)
        case "namespace":
            rows[7].namespace = "other"
        case "unconfirmed":
            rows[-1].via = "lexical"
        case "incomplete":
            rows[7].elided = True
    assert not await select_projection(st, rows, _QUERY, hidden)
    assert not st.body_group and not st.result_windows
