"""A diagnostic can name a helper, or lead to adjacent callers of an unnamed helper."""

from __future__ import annotations

import ast
from dataclasses import replace
from typing import Any

import pytest
from loom.file_catalog import from_files
from loom.file_selection import LinkedPair
from loom.file_sources import SourceCatalog

from tests.unit.test_sdk_file_linked_preview import (
    _FILES,
    _HEAD,
    _ORIGIN,
    _TARGET,
    _catalog,
    _choice,
    _row,
)

pytestmark = pytest.mark.asyncio
_SPARE = "src/spare.py"
_QUERY = (
    "We see unexpected tariff amounts in the printed output but not when output is saved. "
    "When does a handling charge change? Which output amounts round up?"
)
_PREVIEW = (_TARGET, _SPARE)


async def _pair(
    query: str = _QUERY,
    *,
    files: dict[str, str] = _FILES,
    texts: dict[str, str] | None = None,
    linked: bool = True,
    **reply: Any,
) -> LinkedPair | None:
    choice = await _choice(query, paths=_PREVIEW, **reply)
    sources = _catalog(text=files, linked=linked)
    pair, _ = choice.inspect_preview(
        query,
        sources=sources,
        texts=texts if texts is not None else files,
        expected_commit=_HEAD,
    )
    return pair


@pytest.mark.parametrize("linked", [False, True])
async def test_a_call_with_independent_support_at_both_ends(linked: bool) -> None:
    pair = await _pair(linked=linked)
    assert pair == LinkedPair(_ORIGIN, _TARGET, "indexed_call" if linked else "unique_name")
    choice = await _choice(_QUERY, paths=_PREVIEW)
    assert not choice.candidate_lines(
        _QUERY, sources=_catalog(linked=linked), texts=_FILES, expected_commit=_HEAD
    )


@pytest.mark.parametrize("path", [_ORIGIN, _TARGET, _SPARE])
async def test_verify_both_sources_and_the_displaced_preview(path: str) -> None:
    assert not await _pair(texts=_FILES | {path: _FILES[path] + "# changed\n"})


async def test_verify_the_displaced_opening() -> None:
    rows = [_row(_TARGET), dict(_row(_SPARE), body="1\tdifferent\n")]
    assert not await _pair(results=rows)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("but not when", "but not where"),
        _QUERY.replace("but not when output is saved", "but not in the ledger"),
        _QUERY.replace("output is saved", "you read the ledger"),
        _QUERY.replace("printed output", "printed output, output filenames"),
        _QUERY.replace("Which output", "Output only which"),
        _QUERY.replace("Which output amounts", "Which output names"),
        _QUERY.replace("output is saved", "the module is excluded"),
        _QUERY.replace("output is saved", "the ledger is ignored"),
        _QUERY.replace("round up?", "round up, output names?"),
    ],
)
async def test_a_limit_on_the_answer_or_search_still_applies(query: str) -> None:
    assert not await _pair(query)


async def test_the_called_name_cannot_break_a_tie() -> None:
    duplicate = _FILES | {"src/alt.py": _FILES[_ORIGIN].replace("submit", "repeat")}
    assert not await _pair(files=duplicate)


async def test_mentions_outside_code_do_not_corroborate_a_call() -> None:
    files = _FILES | {
        _ORIGIN: "def submit(total):\n    # handling charge\n    return tariff(total)\n"
    }
    assert not await _pair(files=files, linked=False)


async def test_one_action_cannot_prove_both_ends_of_a_call() -> None:
    query = _QUERY.replace("a handling charge change", "a tariff amount change")
    files = _FILES | {
        _ORIGIN: "def submit(item):\n    amount = item.amount\n    return tariff(amount)\n"
    }
    assert not await _pair(query, files=files)


async def test_a_parameter_alone_is_not_an_action() -> None:
    files = _FILES | {_ORIGIN: "def submit(handling_charge):\n    return tariff(1)\n"}
    assert not await _pair(files=files)


async def test_a_parameter_can_shadow_a_unique_name() -> None:
    files = _FILES | {_ORIGIN: _FILES[_ORIGIN].replace("submit(parcel)", "submit(parcel, tariff)")}
    assert not await _pair(files=files, linked=False)


@pytest.mark.parametrize(
    "body",
    [
        "    return (lambda: tariff(parcel.handling_charge))()\n",
        "    def cost():\n        return tariff(parcel.handling_charge)\n    return cost()\n",
        "    class Price:\n        def cost(self):\n"
        "            return tariff(parcel.handling_charge)\n    return Price().cost()\n",
    ],
)
async def test_a_nested_call_can_capture_a_parameter(body: str) -> None:
    files = _FILES | {_ORIGIN: "def submit(parcel, tariff):\n" + body}
    assert not await _pair(files=files, linked=False)


@pytest.mark.parametrize(
    "body",
    [
        "    return tariff(1)\n\ndef other(parcel):\n    return parcel.handling_charge\n",
        "    return tariff(lambda: parcel.handling_charge)\n",
    ],
)
async def test_a_nearby_routine_cannot_supply_the_callers_action(body: str) -> None:
    files = _FILES | {_ORIGIN: "def submit(parcel):\n" + body}
    assert not await _pair(files=files, linked=False)


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("ext", ["go", "ts"])
@pytest.mark.parametrize(
    "value,result,expected",
    [
        ("1", "roundAmount", False),
        ("handlingCharge", "1", False),
        ("handlingCharge", "roundAmount", True),
    ],
)
async def test_the_actions_must_appear_in_both_bodies(
    ext: str, linked: bool, value: str, result: str, expected: bool
) -> None:
    origin, target, spare = (f"src/{name}.{ext}" for name in ("submit", "collect", "spare"))
    if ext == "go":
        files = {
            origin: f"func submit(handlingCharge int) int {{\n    return tariff({value})\n}}\n",
            target: (
                "func tariff(roundAmount int) int {\n"
                "    if isClosed() { return 0 }\n"
                f"    return {result}\n}}\n"
            ),
            spare: "func history() int {\n    return 42\n}\n",
        }
    else:
        files = {
            origin: f"function submit(handlingCharge: number) {{\n    return tariff({value});\n}}\n",
            target: (
                "function tariff(roundAmount: number) {\n"
                "    if (isClosed()) return 0;\n"
                f"    return {result};\n}}\n"
            ),
            spare: "function history() {\n    return 42;\n}\n",
        }
    rows = [
        dict(
            _row(previous),
            path=path,
            end_line=len(files[path].splitlines()),
            body="1\t" + files[path].splitlines()[0] + "\n",
        )
        for previous, path in ((_TARGET, target), (_SPARE, spare))
    ]
    pair = await _pair(files=files, linked=linked, results=rows)
    match = LinkedPair(origin, target, "indexed_call" if linked else "unique_name")
    assert pair == (match if expected else None)


_REPORT = (
    "Our normal export succeeds but the strict export complains about unsafe input. "
    "Why does an export complain about unsafe input? How are both modes handled?"
)
_CHECK = "src/policy.py"
_ROUTER = "src/exporter.py"
_EXPORTS = {
    _ROUTER: (
        "def export_safe(item):\n"
        "    if allowed(item):\n"
        "        return item\n"
        "\n"
        "def export_strict(item):\n"
        "    if not allowed(item):\n"
        "        raise ValueError('unsafe input')\n"
        "    return item\n"
    ),
    _CHECK: "def allowed(item):\n    return item.valid\n",
    _SPARE: _FILES[_SPARE],
}


def _exports(files: dict[str, str], links: list[list[Any]]) -> SourceCatalog:
    records = []
    for path, text in files.items():
        lines = text.splitlines()
        declarations = []
        for fn in ast.parse(text).body:
            if isinstance(fn, ast.FunctionDef):
                name = fn.name
                declarations.append(
                    dict(
                        name=name,
                        qualified_name=path[:-3].replace("/", ".") + "::" + name,
                        kind="function",
                        tier="treesitter",
                        start_line=fn.lineno,
                        end_line=fn.end_lineno,
                    )
                )
        records.append(
            dict(
                path=path,
                size_bytes=len(text.encode()),
                indexed_commit=_HEAD,
                loc=len(lines) + 1,
                declarations=declarations,
                links=links if path == _ROUTER else [],
            )
        )
    reply = dict(
        files=records,
        total=len(records),
        truncated=False,
        as_of={"commit": _HEAD, "status": "fresh"},
    )
    catalog = from_files("org", "code-a", reply, include_links=True)
    assert catalog
    result = catalog.with_sources(files, expected_commit=_HEAD)
    assert result
    return result


async def _guards(
    files: dict[str, str] = _EXPORTS,
    *,
    links: list[list[Any]] | None = None,
    omitted: bool = False,
    query: str = _REPORT,
) -> LinkedPair | None:
    row = dict(
        _row(_ORIGIN),
        path=_ROUTER,
        end_line=len(files[_ROUTER].splitlines()),
        body="1\t" + files[_ROUTER].splitlines()[0] + "\n",
    )
    choice = await _choice(query, results=[row, _row(_SPARE)])
    sources = _exports(
        files, links if links is not None else [[0, 1, 0, "calls"], [1, 1, 0, "calls"]]
    )
    if omitted:
        sources = replace(sources, catalog=replace(sources.catalog, _links_omitted=True))
    pair, _ = choice.inspect_preview(query, sources=sources, texts=files, expected_commit=_HEAD)
    return pair


async def test_two_adjacent_callers_can_explain_an_unnamed_check() -> None:
    assert await _guards() == LinkedPair(_ROUTER, _CHECK, "indexed_call")


@pytest.mark.parametrize("receiver", ["item", "self", "rules"])
async def test_an_unrelated_member_cannot_supply_a_missing_predicate(receiver: str) -> None:
    text = _EXPORTS[_ROUTER].replace(
        "if allowed(item):", f"allowed(item)\n    if {receiver}.allowed():"
    )
    assert not await _guards(_EXPORTS | {_ROUTER: text})


@pytest.mark.parametrize(
    "expression,expected",
    [
        ("item if allowed(item) else None", True),
        ("None if not allowed(item) else item", True),
        ("allowed(item) if item else None", False),
        ("None if not item else allowed(item)", False),
    ],
)
async def test_only_the_condition_of_a_conditional_expression_counts(
    expression: str, expected: bool
) -> None:
    text = _EXPORTS[_ROUTER].replace(
        "if allowed(item):\n        return item", "return " + expression
    )
    assert bool(await _guards(_EXPORTS | {_ROUTER: text})) == expected


async def test_an_unrelated_second_question_cannot_claim_a_shared_check() -> None:
    query = _REPORT.replace("How are both modes handled?", "How is a receipt printed?")
    assert not await _guards(query=query)


async def test_a_missing_identifier_cannot_choose_a_different_call() -> None:
    assert not await _guards(query=_REPORT.replace("Our normal", "Our log_record for the normal"))


async def test_a_single_caller_or_incomplete_links_do_not_identify_the_check() -> None:
    assert not await _guards(links=[[1, 1, 0, "calls"]])
    assert not await _guards(omitted=True)


async def test_a_second_check_keeps_the_choice_open() -> None:
    files = _EXPORTS | {
        _ROUTER: _EXPORTS[_ROUTER].replace(
            "not allowed(item)", "not allowed(item) or blocked(item)"
        ),
        "src/rules.py": "def blocked(item):\n    return False\n",
    }
    assert not await _guards(
        files, links=[[0, 1, 0, "calls"], [1, 1, 0, "calls"], [1, 3, 0, "calls"]]
    )


async def test_an_incidental_call_in_both_functions_is_not_a_shared_check() -> None:
    files = _EXPORTS | {
        _ROUTER: _EXPORTS[_ROUTER]
        .replace("if allowed(item):", "allowed(item)\n    if item:")
        .replace("if not allowed(item):", "allowed(item)\n    if not item:")
    }
    assert not await _guards(files)


async def test_a_missing_call_in_one_caller_is_not_corroboration() -> None:
    files = _EXPORTS | {_ROUTER: _EXPORTS[_ROUTER].replace("if allowed(item):", "if item:")}
    assert not await _guards(files)


@pytest.mark.parametrize("statement", ["return allowed(item)", "if +allowed(item): return item"])
async def test_each_caller_must_test_the_value(statement: str) -> None:
    files = _EXPORTS | {
        _ROUTER: _EXPORTS[_ROUTER].replace(
            "if allowed(item):\n        return item", statement + "\n"
        )
    }
    assert not await _guards(files)


async def test_a_nested_guard_does_not_belong_to_its_enclosing_function() -> None:
    files = _EXPORTS | {
        _ROUTER: _EXPORTS[_ROUTER].replace(
            "    if allowed(item):\n        return item",
            "    def check():\n        if allowed(item):\n            return item",
        )
    }
    assert not await _guards(files)


async def test_an_apparent_call_in_a_pattern_cannot_connect_two_files() -> None:
    files = _FILES | {
        _ORIGIN: (
            "def submit(total):\n"
            "    match total.handling_charge:\n"
            "        case tariff():\n"
            "            return total\n"
        ),
    }
    assert not await _pair(files=files, linked=False)


_PHASE = (
    "Our export retries a failed shipment after checkout. "
    "How are repeated shipments handled? If the export retries, which value survives?"
)
_STAGE_FILES = {
    _ROUTER: (
        "def export_first(shipment):\n"
        "    if shipment.failed:\n"
        "        return perform(shipment, True)\n"
        "    return shipment\n"
        "def export_retry(shipment):\n"
        "    if shipment.retries:\n"
        "        return perform(shipment, False)\n"
        "    return shipment\n"
    ),
    _CHECK: (
        "def perform(shipment, before_checkout: bool):\n"
        "    if before_checkout:\n"
        "        return shipment\n"
        "    shipment.retries += 1\n"
        "    return shipment\n"
    ),
    _SPARE: _FILES[_SPARE],
}


async def _phase(
    files: dict[str, str] = _STAGE_FILES,
    *,
    texts: dict[str, str] | None = None,
    query: str = _PHASE,
) -> LinkedPair | None:
    first = files[_ROUTER].splitlines()[0]
    row = dict(
        _row(_ORIGIN), path=_ROUTER, body=f"1\t{first}\n", end_line=len(files[_ROUTER].splitlines())
    )
    choice = await _choice(query, results=[row, _row(_SPARE)])
    sources = _exports(files, [[0, 1, 0, "calls"], [1, 1, 0, "calls"]])
    pair, _ = choice.inspect_preview(
        query, sources=sources, texts=texts if texts is not None else files, expected_commit=_HEAD
    )
    return pair


async def test_opposite_values_of_the_same_parameter_explain_two_stages() -> None:
    assert await _phase() == LinkedPair(_ROUTER, _CHECK, "indexed_call")


async def test_a_contrast_in_the_observation_does_not_exclude_a_stage() -> None:
    query = _PHASE.replace("after checkout.", "after checkout but not when output is saved.")
    assert await _phase(query=query) == LinkedPair(_ROUTER, _CHECK, "indexed_call")
    assert not await _phase(query=query.replace("output is saved", "the module is excluded"))


async def test_a_destructured_parameter_can_shadow_a_stage_call() -> None:
    from loom.file_call_flags import _arguments
    from loom.file_passage_terms import _root

    source = b"function first({perform}, item: Item) { return perform(item, true); }"
    root = _root("src/executor.ts", source)
    assert root
    assert not _arguments(root.named_children[0], "perform")


async def test_two_stages_cannot_explain_an_unrelated_question() -> None:
    query = _PHASE.replace("If the export retries, which value survives?", "What prints a receipt?")
    assert not await _phase(query=query)


async def test_a_stale_stage_is_not_evidence() -> None:
    changed = _STAGE_FILES | {_CHECK: _STAGE_FILES[_CHECK] + "# changed\n"}
    assert not await _phase(texts=changed)


@pytest.mark.parametrize(
    ("file", "old", "new"),
    [
        (_ROUTER, "False", "True"),
        (_ROUTER, "shipment, True", "record, True"),
        (_CHECK, "before_checkout", "before_payment"),
        (_CHECK, "if before_checkout:", "if shipment:"),
        (_CHECK, "if before_checkout:", "before_checkout = True\n    if before_checkout:"),
        (_CHECK, "if before_checkout:", "if shipment.before_checkout:"),
        (_CHECK, "if before_checkout:", "if audit(before_checkout):"),
        (_CHECK, "if before_checkout:", "if shipment or before_checkout:"),
        (
            _CHECK,
            "if before_checkout:",
            "def nested(before_checkout):\n        if before_checkout:\n"
            "            return 0\n    if shipment:",
        ),
        (_ROUTER, "export_first(shipment)", "export_first(shipment, perform)"),
        (_ROUTER, "return perform(shipment, True)", "return (lambda: perform(shipment, True))()"),
        (_CHECK, ": bool", ": str"),
        (_ROUTER, "perform(shipment, True)", "perform(*args, True)"),
    ],
)
async def test_both_calls_and_a_matching_condition_are_required(
    file: str, old: str, new: str
) -> None:
    changed = _STAGE_FILES | {file: _STAGE_FILES[file].replace(old, new)}
    assert not await _phase(changed)


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("stage.beforeCheckout !== beforeCheckout", True),
        ("stage.beforeCheckout === beforeCheckout", True),
        ("stage.beforeCheckout", False),
        ("stage.beforeCheckout !== other", False),
        ("beforeCheckout !== null", False),
        ("beforeCheckout === 3", False),
        ("beforeCheckout !== undefined", False),
        ("beforeCheckout === false", True),
        ("beforeCheckout !== (2 + 2)", False),
        ("handler(beforeCheckout)", False),
    ],
)
async def test_a_returned_callback_can_capture_the_stage_flag(
    expression: str, expected: bool
) -> None:
    from loom.file_call_flags import _verified_flag
    from loom.file_catalog import _Declaration

    source = (
        "function first(item: Item) {\n"
        "    return perform(item, true);\n"
        "}\n"
        "function second(item: Item) {\n"
        "    return perform(item, false);\n"
        "}\n"
    )
    code = (
        "export function perform(item: Item, beforeCheckout: boolean) {\n"
        "    return item.stages.map((stage) => {\n"
        f"        if ({expression}) return stage;\n"
        "        return stage.check(item);\n"
        "    });\n"
        "}\n"
    )
    caller = "src/executor.ts"
    first = _Declaration(caller, "function", "executor::first", "first", 1, 3)
    second = _Declaration(caller, "function", "executor::second", "second", 4, 6)
    target = _Declaration("src/policy.ts", "function", "policy::perform", "perform", 1, 6)
    assert _verified_flag(source, code, first, second, target, _PHASE) is expected


@pytest.mark.parametrize(
    "values,expected",
    [
        ("item Item, alt Item", True),
        ("item, alt Item", True),
        ("item, alt, extra Item", False),
        ("item Item", False),
    ],
)
async def test_a_go_parameter_group_has_one_argument_per_name(values: str, expected: bool) -> None:
    from loom.file_call_flags import _verified_flag
    from loom.file_catalog import _Declaration

    source = (
        "func first(item, alt Item) Item {\n"
        "    return perform(item, alt, true)\n"
        "}\n"
        "func second(item, alt Item) Item {\n"
        "    return perform(item, alt, false)\n"
        "}\n"
    )
    code = (
        f"func perform({values}, beforeCheckout bool) Item {{\n"
        "    if beforeCheckout { return item }\n"
        "    return alt\n"
        "}\n"
    )
    caller = "src/executor.go"
    first = _Declaration(caller, "function", "executor::first", "first", 1, 3)
    second = _Declaration(caller, "function", "executor::second", "second", 4, 6)
    target = _Declaration("src/policy.go", "function", "policy::perform", "perform", 1, 4)
    assert _verified_flag(source, code, first, second, target, _PHASE) is expected
