"""Trace values used in a guarded failure through a local TypeScript import."""

from typing import Any
from unittest.mock import Mock

import pytest
from loom.file_catalog import FileCatalog, from_files

_REV = "a" * 40
_PATHS = ("src/submit.ts", "src/lib/token.ts")
_GENERATE = (
    "A parcel scanner receives an unfamiliar ticket. "
    "Which function creates a random key for this ticket, "
    "and where does an undefined result trigger a scanner error?"
)
_FORMAT = (
    "The parcel reader suggests a conversion when I pass null. "
    "Where is the type included in the error and how does the environment change its description?"
)
_SCAN = """import tokens from './lib/token'
function scanParcel(scanners: Scanner[]) {
  scanners.forEach(scanner => {
    if (typeof scanner({ key: tokens.createTicket() }) === 'undefined') {
      throw new Error('Parcel scanner returned undefined')
    }
  })
}
"""
_TOKEN = """const serial = () => Math.random().toString(16)
const factory = {
  createTicket: () => `ticket-${serial()}`
}
export default factory
"""
_ROUTE = (
    _SCAN
    + """export function routeParcels(scanners: Scanner[]) {
  try {
    scanParcel(scanners)
  } catch (error) {
    report(error)
  }
}
"""
)
_RECEIPT = (
    "Using routeParcels, every scanner gets a fresh ticket key. "
    "Which helper creates these keys and where is the scanner's response validated?"
)
_FILTER = """  const names = Object.keys(scanners)
  const chosen: Record<string, Scanner> = {}
  for (let i = 0; i < names.length; i++) {
    const name = names[i]
    if (typeof scanners[name] === 'function') {
      chosen[name] = scanners[name]
    }
  }
"""
_KEYED = (
    _ROUTE.replace("scanners: Scanner[]", "scanners: Record<string, Scanner>")
    .replace(
        "scanners.forEach(scanner => {",
        "Object.keys(scanners).forEach(name => {\n    const scanner = scanners[name]",
    )
    .replace(
        "'Parcel scanner returned undefined'",
        '`The station scanner for key "${name}" returned undefined`',
    )
    .replace("  try {", _FILTER + "  try {")
    .replace("    scanParcel(scanners)", "    scanParcel(chosen)")
)
_READ = """import { classify as label } from './lib/token'
export function readParcel(parcel: unknown) {
  if (typeof parcel !== 'object' || parcel === null) {
    throw new Error(`Parcel reader received ${label(parcel)}. ` + 'Try a conversion.')
  }
}
"""
_LABEL = """function detail(value: unknown) { return value === null ? 'null' : typeof value }
export function classify(value: unknown) {
  let result: string = typeof value
  if (process.env.NODE_ENV !== 'production') {
    result = detail(value)
  }
  return result
}
"""


def _catalog(sources: dict[str, str], *, linked: bool = True, offset: int = 0) -> FileCatalog:
    files: list[dict[str, Any]] = []
    for n, (path, text) in enumerate(sources.items()):
        scan = "function scanParcel" in text
        if n % 2 == 0:
            name = "scanParcel" if scan else "readParcel"
            start, end = 2, text.partition("export function routeParcels")[0].count("\n")
        elif "const factory =" in text:
            name = "factory::" + text.splitlines()[2].partition(":")[0].strip()
            start = end = 3
        else:
            name = "classify"
            start, end = 2, text.count("\n")
        declarations = [(name, start, end)]
        if "const diagnostics =" in text:
            declarations = [("diagnostics::scanParcel", start, end - 1), ("scanParcel", end, end)]
        if "export function routeParcels" in text:
            declarations.append(("routeParcels", end + 1, text.count("\n")))
        files.append(
            dict(
                path=path,
                indexed_commit=_REV,
                size_bytes=len(text.encode()),
                loc=text.count("\n") + 1,
                declarations=[
                    dict(
                        name=name.split("::")[-1],
                        qualified_name=path[:-3].replace("/", ".") + "::" + name,
                        kind="function",
                        tier="treesitter",
                        start_line=start + offset,
                        end_line=end + offset,
                    )
                    for name, start, end in declarations
                ],
                links=[[0, n + 1, 0, "calls"]] if linked and n % 2 == 0 else [],
            )
        )
    result = from_files(
        "main",
        "code-parcel",
        dict(
            files=files,
            total=len(files),
            truncated=False,
            as_of={"status": "fresh", "commit": _REV},
        ),
        include_links=True,
    )
    assert result
    return result


def _check(
    texts: tuple[str, str],
    query: str,
    expected: tuple[str, ...] = (),
    *,
    duplicate: bool = False,
    **kwargs: Any,
) -> None:
    sources = dict(zip(_PATHS, texts, strict=True))
    if duplicate:
        sources.update({"other/" + k: v for k, v in sources.items()})
    catalog = _catalog(sources, **kwargs)
    local = catalog.with_sources(sources, expected_commit=_REV)
    read = Mock(return_value=sources)
    lazy = catalog.defer_sources(read, expected_commit=_REV)
    assert local and lazy
    assert not lazy.shortlist(query, expected_commit="c" * 40)
    read.assert_not_called()
    assert local.shortlist(query, expected_commit=_REV) == expected
    assert lazy.shortlist(query, expected_commit=_REV) == expected
    if expected:
        assert catalog.source_paths_for(query, expected_commit=_REV) == tuple(sources)
        read.assert_called_once_with(_REV, tuple(sources))


def test_generator_is_an_argument_to_the_call_whose_result_is_checked():
    _check((_SCAN, _TOKEN), _GENERATE, _PATHS[::-1])


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (_RECEIPT, _PATHS[::-1]),
        (
            "With routeParcels each parcel scanner receives a random ticket key at setup. "
            "What checks its return value and where are the ticket keys generated?",
            _PATHS,
        ),
        (
            "When we call routeParcels, a scanner sees a different ticket key. "
            "Where does that key come from, and what verifies the scanner’s result for this call?",
            _PATHS[::-1],
        ),
        (
            "Each scanner receives a new ticket key when I use routeParcels. "
            "Which function validates what the scanner returns and what builds each key?",
            _PATHS,
        ),
    ],
)
def test_the_report_can_supply_the_generated_field_and_the_checked_receiver(query, expected):
    _check((_ROUTE, _TOKEN), query, expected)


def test_the_named_entry_can_check_the_result_directly_or_return_the_check():
    exported = _SCAN.replace("function scanParcel", "export function scanParcel")
    _check((exported, _TOKEN), _RECEIPT.replace("routeParcels", "scanParcel"), _PATHS[::-1])
    delegated = _ROUTE.replace("    scanParcel(", "    return scanParcel(")
    _check((delegated, _TOKEN), _RECEIPT, _PATHS[::-1])


def test_a_qualifier_cannot_replace_the_receiver_in_either_role():
    _check((_ROUTE, _TOKEN), _RECEIPT.replace("scanner", "parcel"))
    report = _RECEIPT.replace("every scanner", "every parcel scanner")
    _check((_ROUTE, _TOKEN), report.replace("scanner's", "parcel's"))
    _check((_ROUTE, _TOKEN), report.replace("parcel scanner", "scanner parcel"))
    _check((_ROUTE, _TOKEN), report, _PATHS[::-1])


@pytest.mark.parametrize("exit_step", ["return;", "throw new Error('done');"])
@pytest.mark.parametrize("target", ["scanners.forEach", "if (typeof scanner"])
def test_a_guard_after_an_exit_is_unreachable(exit_step, target):
    caller = _ROUTE.replace(target, f"{exit_step} {target}")
    _check((caller, _TOKEN), _RECEIPT)
    _check((caller, _TOKEN), _GENERATE)


def test_a_return_exits_only_the_block_that_contains_it():
    earlier = "  scanners.forEach(scanner => { return })\n"
    caller = _ROUTE.replace("  scanners.forEach", earlier + "  scanners.forEach")
    _check((caller, _TOKEN), _RECEIPT, _PATHS[::-1])
    caller = _ROUTE.replace("  })\n}", "  })\n  return\n}")
    _check((caller, _TOKEN), _RECEIPT, _PATHS[::-1])


def test_a_delegate_cannot_substitute_a_different_collection():
    other = _ROUTE.replace("  try {", "  const empty: Scanner[] = []; try {")
    _check((other.replace("    scanParcel(scanners)", "    scanParcel(empty)"), _TOKEN), _RECEIPT)
    changed = _ROUTE.replace("  try {", "  scanners = []; try {")
    _check((changed, _TOKEN), _RECEIPT)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("scanners.forEach", "scanners = []; scanners.forEach"),
        ("scanners.forEach", "[].forEach"),
        ("scanner => {", "scanner => { scanner = other;"),
        ("scanner => {", "ignored => {"),
    ],
)
def test_the_guard_must_check_the_supplied_callback(before, after):
    _check((_ROUTE.replace(before, after), _TOKEN), _RECEIPT)


@pytest.mark.parametrize(
    "prior",
    [
        "const pending = scanners.splice(0)",
        "drain(scanners)",
        "scanners.forEach((item, i, all) => all.pop())",
        "scanners.forEach(item => scanners.shift())",
    ],
)
def test_an_earlier_use_may_empty_the_collection(prior):
    caller = _ROUTE.replace("  scanners.forEach", f"  {prior}; scanners.forEach")
    _check((caller, _TOKEN), _RECEIPT)


def test_a_nested_iteration_cannot_rebind_the_supplied_collection():
    caller = _ROUTE.replace(
        "  scanners.forEach", "  batches.forEach(scanners => {\n  scanners.forEach"
    )
    caller = caller.replace("  })\n}", "  })\n  })\n}")
    _check((caller, _TOKEN), _RECEIPT)


@pytest.mark.parametrize(
    "prior",
    [
        "Reflect.deleteProperty(scanners, name)",
        "drain(scanners)",
        "drain(names)",
        "overwrite(chosen)",
        "if (typeof scanners[other] === 'undefined') warn(name)",
    ],
)
def test_a_copy_loop_must_preserve_its_inputs(prior):
    caller = _KEYED.replace(
        "    if (typeof scanners[name]", f"    {prior}; if (typeof scanners[name]"
    )
    _check((caller, _TOKEN), _RECEIPT)


def test_a_diagnostic_may_read_the_item_before_copying_it():
    caller = _KEYED.replace(
        "    if (typeof scanners[name]",
        "    if (typeof scanners[name] === 'undefined') warn(name);\n    if (typeof scanners[name]",
    )
    _check((caller, _TOKEN), _RECEIPT, _PATHS[::-1])


def test_a_keyed_collection_can_forward_its_entries_to_the_check():
    _check((_KEYED, _TOKEN), _RECEIPT, _PATHS[::-1])
    item = _RECEIPT.replace("scanner", "station")
    _check((_KEYED, _TOKEN), item, _PATHS[::-1])
    _check((_KEYED.replace("${name}", "${other}"), _TOKEN), item)
    _check(
        (
            _KEYED.replace("const scanner = scanners[name]", "const scanner = scanners[other]"),
            _TOKEN,
        ),
        item,
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("Object.keys(scanners)\n", "Object.keys(others)\n"),
        ("Object.keys(scanners).forEach", "Object.keys(others).forEach"),
        ("const scanner = scanners[name]", "const scanner = scanners[other]"),
        ("chosen[name] = scanners[name]", "chosen[name] = others[name]"),
        ("chosen[name] = scanners[name]", "chosen[name] = scanners[other]"),
        ("chosen[name] = scanners[name]", "// chosen[name] = scanners[name]"),
        ("if (typeof scanners[name] === 'function')", "if (false)"),
        ("i < names.length", "i > names.length"),
        ("const name = names[i]", "return; const name = names[i]"),
        ("  try {", "  delete chosen[name]; try {"),
    ],
)
def test_the_forwarded_values_must_come_from_the_entry_argument(before, after):
    caller = _KEYED.replace(before, after)
    assert caller != _KEYED
    _check((caller, _TOKEN), _RECEIPT)


def test_a_same_named_member_is_not_the_called_guard():
    caller = _ROUTE.replace(
        "function scanParcel(scanners: Scanner[]) {",
        "const diagnostics = { scanParcel: (scanners: Scanner[]) => {",
    ).replace(
        "\n}\nexport function",
        "\n} }\nfunction scanParcel(scanners: Scanner[]) { log(scanners) }\nexport function",
    )
    _check((caller, _TOKEN), _RECEIPT)
    _check((caller, _TOKEN), _GENERATE, _PATHS[::-1])


def test_an_unfamiliar_input_needs_evidence_from_the_factory():
    query = _RECEIPT.replace("fresh ticket", "different unfamiliar ticket")
    _check((_ROUTE, _TOKEN), query)
    caller, target = (s.replace("createTicket", "createUnknownTicket") for s in (_ROUTE, _TOKEN))
    _check((caller, target), query, _PATHS[::-1])
    _check((caller, target), query.replace("different unfamiliar", "unknown"), _PATHS[::-1])


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("routeParcels", "routeLetters"),
        ("routeParcels", "RouteParcels"),
        ("scanner gets", "printer gets"),
        ("scanner's", "printer's"),
        ("scanner's", "method's"),
        ("fresh", "fixed"),
        ("ticket key", "key ticket"),
        ("ticket key", "label key"),
        ("these keys", "these labels"),
        ("these keys", "the key ticket"),
        ("these keys", "these keys and gets them"),
        ("these keys", "these keys and those methods"),
        ("these keys", "the ticket keys and the tickets"),
        ("creates", "never creates"),
        ("validated", "not validated"),
        ("validated", "cached"),
        ("response", "input"),
        ("validated?", "validated and logged?"),
        ("validated?", "validated? Where is it logged?"),
    ],
)
def test_the_entry_field_receiver_and_two_requested_actions_must_agree(before, after):
    _check((_ROUTE, _TOKEN), _RECEIPT.replace(before, after))


@pytest.mark.parametrize(
    "replacement",
    [
        "other(scanners)",
        "// scanParcel(scanners)",
        "function later() { scanParcel(scanners) }",
        "const scanParcel = other; scanParcel(scanners)",
        "scanParcel()",
        "scanParcel([])",
        "scanParcel(unbound)",
        "return; scanParcel(scanners)",
    ],
)
def test_the_named_entry_must_invoke_the_guard(replacement):
    caller = _ROUTE.replace("    scanParcel(scanners)", "    " + replacement)
    _check((caller, _TOKEN), _RECEIPT)


def test_the_named_request_needs_the_same_verified_generator_and_guard():
    _check((_ROUTE, _TOKEN), _RECEIPT, linked=False)
    _check((_ROUTE, _TOKEN), _RECEIPT, duplicate=True)
    _check((_ROUTE, _TOKEN), _RECEIPT, offset=1)
    _check((_ROUTE.replace("=== 'undefined'", "!== 'undefined'"), _TOKEN), _RECEIPT)
    _check((_ROUTE, _TOKEN.replace("Math.random()", "1")), _RECEIPT)
    _check((_ROUTE.replace("typeof scanner(", "typeof printer("), _TOKEN), _RECEIPT)


def test_formatter_gets_the_rejected_value_and_returns_the_mode_dependent_type():
    _check((_READ, _LABEL), _FORMAT, _PATHS)


@pytest.mark.parametrize(
    ("caller", "target"),
    [
        (_SCAN.replace("tokens.createTicket()", "'fixed' /* tokens.createTicket() */"), _TOKEN),
        (_SCAN.replace("tokens.createTicket()", "cache.createTicket()"), _TOKEN),
        (_SCAN.replace("scanner =>", "(scanner, tokens) =>"), _TOKEN),
        (_SCAN.replace("=== 'undefined'", "!== 'undefined'"), _TOKEN),
        (_SCAN.replace("throw new Error", "return new Error"), _TOKEN),
        (_SCAN.replace("lib/token", "lib/other"), _TOKEN),
        (_SCAN, _TOKEN.replace("Math.random()", "1")),
        (_SCAN, _TOKEN.replace("serial()", "serial")),
        (_SCAN, _TOKEN.replace("default factory", "default another")),
    ],
)
def test_the_factory_must_supply_a_fresh_value_to_the_guard(caller, target):
    _check((caller, target), _GENERATE)


@pytest.mark.parametrize(
    ("caller", "target"),
    [
        (_READ.replace("label(parcel)", "label(other)"), _LABEL),
        (_READ.replace("label(parcel)", "other(parcel)"), _LABEL),
        (
            _READ.replace("throw new", "label(parcel); throw new").replace(
                "${label(parcel)}", "it"
            ),
            _LABEL,
        ),
        (_READ.replace("import {", "import type {"), _LABEL),
        (_READ.replace("=== null", "!== null"), _LABEL),
        (_READ.replace("parcel: unknown", "parcel: unknown, label: any"), _LABEL),
        (_READ, _LABEL.replace("process.env.NODE_ENV", "currentUser")),
        (_READ, _LABEL.replace("result = detail(value)", "other = detail(value)")),
        (_READ, _LABEL.replace("return result", "return typeof value")),
        (_READ, _LABEL.replace("detail(value)", "detail(other)")),
        (_READ, _LABEL.replace("export function", "function")),
    ],
)
def test_environment_check_and_message_must_describe_the_same_value(caller, target):
    _check((caller, target), _FORMAT)


@pytest.mark.parametrize("kwargs", [dict(linked=False), dict(offset=1), dict(duplicate=True)])
def test_only_a_unique_pair_with_matching_declarations_and_a_call_can_win(kwargs):
    _check((_SCAN, _TOKEN), _GENERATE, **kwargs)
    _check((_READ, _LABEL), _FORMAT, **kwargs)


@pytest.mark.parametrize(
    "query",
    [
        _GENERATE.replace("key", "date"),
        _GENERATE.replace("ticket,", "receipt,"),
        _GENERATE.replace("undefined", "null"),
        _GENERATE.replace("scanner error", "pricing error"),
        _GENERATE.replace("function", "test"),
        _GENERATE.replace("creates", "deletes"),
        _GENERATE.replace("creates", "never creates"),
        _GENERATE + " Where is the entry point?",
    ],
)
def test_each_request_must_match_the_confirmed_behavior(query):
    _check((_SCAN, _TOKEN), query)


def test_either_stage_can_be_requested_first_and_a_direct_return_can_choose_the_type():
    direct = _LABEL.split("  let result", 1)[0] + (
        "  return process.env.STAGE === 'production' ? typeof value : detail(value)\n}\n"
    )
    error_first = (
        "Where does an undefined result trigger a scanner error "
        "and which function generates a fresh key for this ticket?"
    )
    mode_first = (
        "The parcel reader suggests a conversion when I pass null. "
        "How does the build mode affect the description and where is the type added to this error?"
    )
    _check((_SCAN, _TOKEN), error_first, _PATHS)
    _check((_READ, direct), mode_first, _PATHS[::-1])


def test_a_parse_error_only_rules_out_the_affected_calls():
    sources = dict(zip(_PATHS, (_READ, _LABEL), strict=True))
    sources.update({"other/scan.ts": _SCAN + "}\n", "other/lib/token.ts": _TOKEN})
    catalog = _catalog(sources)
    local = catalog.with_sources(sources, expected_commit=_REV)
    assert local
    assert local.shortlist(_FORMAT, expected_commit=_REV) == _PATHS
    assert local.shortlist(_GENERATE, expected_commit=_REV) == ()


@pytest.mark.parametrize(
    ("caller", "target"),
    [
        (
            _SCAN.replace("key: tokens.createTicket()", "key: tokens.createTicket(), key: 'fixed'"),
            _TOKEN,
        ),
        (
            _SCAN.replace("scanner =>", "(scanner, TypeError) =>").replace(
                "new Error", "new TypeError"
            ),
            _TOKEN,
        ),
        (_SCAN, _TOKEN.replace("const serial", "const Math = {random: () => 1}; const serial")),
        (_SCAN, _TOKEN.replace("serial = ()", "serial = (Math: any)")),
        (_SCAN, _TOKEN.replace("() => `ticket", "async () => `ticket")),
        (
            _SCAN,
            _TOKEN.replace("export default", "factory.createTicket = () => 'old'; export default"),
        ),
    ],
)
def test_overrides_and_shadowed_producers_do_not_establish_generation(caller, target):
    _check((caller, target), _GENERATE)


@pytest.mark.parametrize(
    ("caller", "target"),
    [
        (_READ.replace("typeof parcel !== 'object'", "true"), _LABEL),
        (_READ.replace("typeof parcel !== 'object'", "typeof other !== 'object'"), _LABEL),
        (_READ, _LABEL.replace("return value === null ? 'null' : typeof value", "return 'always'")),
        (_READ, _LABEL.replace("let result:", "const result:")),
        (_READ, _LABEL.replace("function classify", "async function classify")),
    ],
)
def test_unrelated_checks_and_constant_labels_do_not_support_type_formatting(caller, target):
    _check((caller, target), _FORMAT)


@pytest.mark.parametrize(
    "query",
    [
        _FORMAT.replace("null", "undefined"),
        _FORMAT.replace("conversion", "retry"),
        _FORMAT.replace("included", "removed"),
        _FORMAT.replace("type", "price"),
        _FORMAT.replace("environment", "localization"),
        _FORMAT.replace("description", "routing"),
        _FORMAT.replace("reader", "writer"),
    ],
)
def test_the_type_and_reported_failure_need_their_own_evidence(query):
    _check((_READ, _LABEL), query)


def test_the_generated_field_and_its_purpose_are_not_interchangeable():
    swapped = _GENERATE.replace("key for this ticket", "ticket for this key")
    _check((_SCAN, _TOKEN), swapped)
    passive = _GENERATE.replace(
        "Which function creates a random key", "Where is a fresh key generated"
    )
    _check((_SCAN, _TOKEN), passive, _PATHS[::-1])


def test_conflicting_import_aliases_and_a_shadowed_runtime_do_not_establish_a_call():
    conflict = _READ.replace("import {", "import label from './other'; import {")
    _check((conflict, _LABEL), _FORMAT)
    _check((_READ, "import process from './other'; " + _LABEL), _FORMAT)


def test_the_check_must_run_inside_the_callback_that_is_invoked():
    _check((_SCAN.replace("forEach(scanner", "forEach(noop, scanner"), _TOKEN), _GENERATE)


def test_unindexed_generator_field_cannot_look_like_a_formatter():
    question = (
        "The parcel scanner returned undefined. Where is the type included in the error "
        "and how does the environment change its description?"
    )
    caller = _SCAN.replace("key:", "k:")
    assert caller != _SCAN
    _check((caller, _TOKEN), question)
    _check((caller, _TOKEN), _GENERATE)


_EXAMPLE = (
    "When I pass null to readParcel, the reported type changes between development and production. "
    "Where is the error with the conversion hint built, and where is that type chosen?"
)
_CHAINED = (
    "Calling readParcel(null) reports a different type in production and development. "
    "Where is the type determined, and where is the exception with a conversion suggestion created?"
)


@pytest.mark.parametrize(("query", "expected"), [(_EXAMPLE, _PATHS), (_CHAINED, _PATHS[::-1])])
def test_rejected_parameter_can_name_the_entry_and_the_message(query, expected):
    _check((_READ, _LABEL), query, expected)
    # An earlier return for a different type cannot intercept null.
    alternate = _READ.replace(
        "  if (", "  if (typeof parcel === 'string') { return parcel }\n  if ("
    )
    _check((alternate, _LABEL), query, expected)
    _check((_READ, _LABEL), query, duplicate=True)
    _check((_READ, _LABEL), query, offset=1)
    _check((_READ, _LABEL), query, linked=False)


@pytest.mark.parametrize(
    ("source", "replacement"),
    [
        ("readParcel", "ReadParcel"),
        ("readParcel", "readLetter"),
        ("null", "undefined"),
        ("null", "an object"),
        ("conversion hint", "packaging hint"),
        ("development and production", "test and development"),
        ("type chosen", "type hidden"),
        ("error with", "error without"),
        ("chosen?", "chosen and where is it logged?"),
    ],
)
def test_all_roles_of_the_failure_must_agree(source, replacement):
    _check((_READ, _LABEL), _EXAMPLE.replace(source, replacement))


@pytest.mark.parametrize(
    ("caller", "helper"),
    [
        (_READ.replace("parcel: unknown", "other: unknown, parcel: unknown"), _LABEL),
        (_READ.replace("export function", "function"), _LABEL),
        (_READ.replace("if (", "parcel = other; if ("), _LABEL),
        (_READ.replace("if (", "if (parcel === null) return; if ("), _LABEL),
        (_READ.replace("label(parcel)", "label(other)"), _LABEL),
        (_READ.replace("Try a conversion.", "Conversion failed."), _LABEL),
        (_READ.replace("Try a conversion.", "Try a different value."), _LABEL),
        (_READ, _LABEL.replace("'production'", "'test'")),
        (_READ, _LABEL.replace("detail(value)", "detail(other)")),
        (_READ, _LABEL.replace("return value ===", "value = other; return value ===")),
        (_READ, _LABEL.replace("return value ===", "if (!value) return 'other'; return value ===")),
        (_READ, _LABEL.replace("return value ===", "return other ===")),
    ],
)
def test_an_example_needs_the_first_argument_and_a_mode_dependent_hint(caller, helper):
    _check((caller, helper), _EXAMPLE)


def test_literal_call_must_agree_with_the_supported_parameters():
    extra = _READ.replace("parcel: unknown", "parcel: unknown, count: number")
    _check((extra, _LABEL), _CHAINED)
    _check((extra, _LABEL), _EXAMPLE, _PATHS)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("Try a conversion.", "Do not try a conversion."),
        ("Try a conversion.", "Try a different value. Conversion failed."),
        ("${label(parcel)}", "${parcel = other} ${label(parcel)}"),
    ],
)
def test_an_unrelated_hint_or_assignment_is_not_proof(before, after):
    _check((_READ.replace(before, after), _LABEL), _EXAMPLE)


def test_a_parameter_cannot_stand_in_for_the_environment():
    local = (
        _LABEL.replace("classify(value: unknown)", "classify(process: unknown)")
        .replace("typeof value\n", "typeof process\n")
        .replace("detail(value)", "detail(process)")
    )
    _check((_READ, local), _EXAMPLE)


@pytest.mark.parametrize("query", [_FORMAT, _EXAMPLE])
def test_a_static_template_literal_can_name_the_build_mode(query):
    _check((_READ, _LABEL.replace("'production'", "`production`")), query, _PATHS)
    _check((_READ, _LABEL.replace("'production'", "`${mode}`")), query)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("'Try a ' + 'conversion.'", _PATHS),
        ("'Try a con' + 'version.'", _PATHS),
        ("'Do not ' + 'try a conversion.'", ()),
        ("'Try a different value instead of a conversion.'", ()),
        ("'Try a conversion instead of a different value.'", _PATHS),
        ("'Try a different value rather than a conversion.'", ()),
        ("'Try a different value, not a conversion.'", ()),
    ],
)
def test_suggestions_keep_the_order_of_the_literals_and_the_alternatives(value, expected):
    _check((_READ.replace("'Try a conversion.'", value), _LABEL), _EXAMPLE, expected)


@pytest.mark.parametrize(
    "hint",
    [
        r"Try a\nconversion.",
        r"Try a\tconversion.",
        r"Try a\u0020conversion.",
        r"Try a con\x76ersion.",
    ],
)
def test_an_escaped_hint_preserves_the_words(hint):
    caller = _READ.replace("Try a conversion.", hint)
    for query in _FORMAT, _EXAMPLE:
        _check((caller, _LABEL), query, _PATHS)


@pytest.mark.parametrize(
    "hint",
    [
        r"Don\'t try a conversion.",
        r"Don\u0027t try a conversion.",
        r"Do\tnot try a conversion.",
        r"Don\u{2019}t try a conversion.",
        r"Do n\x6ft try a conversion.",
        "Don’t try a conversion.",
    ],
)
def test_an_escaped_negative_remains_negative(hint):
    _check((_READ.replace("Try a conversion.", hint), _LABEL), _EXAMPLE)
