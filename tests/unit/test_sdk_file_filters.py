"""Locate an object-entry filter from a report about a nonfunction value."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_sources import _catalog

_PATH = "src/setup.ts"
_SOURCE = """\
export function collectHandlers(handlers: Record<string, unknown>) {
  const names = Object.keys(handlers)
  const active: Record<string, unknown> = {}
  for (let i = 0; i < names.length; i++) {
    const key = names[i]
    if (typeof handlers[key] === 'function') {
      active[key] = handlers[key]
    }
  }
  return active
}
"""
_REPORT = (
    "One entry in the object I passed to collectHandlers is a plain object. "
    "Where is it filtered out of the set of event handlers?"
)
_INCLUDED = (
    "I included a settings object alongside the event handlers in the object I gave collectHandlers. "
    "At what point does it drop that entry from the handlers it uses?"
)
_REVERSED = (
    "Where does collectHandlers decide which entries to keep as event handlers? "
    "I included a number in the object I supplied, and it was left out."
)


def _check(
    query: str,
    source: str = _SOURCE,
    *,
    name: str = "collectHandlers",
    prefix: str = "",
    stale: bool = False,
    rival: bool = False,
    reads: int = 1,
) -> tuple[str, ...]:
    files = {_PATH: prefix + source, "src/report.ts": "function report() { return 'handlers' }"}
    row = dict(
        name=name,
        qualified_name="src.setup::" + name,
        kind="function",
        tier="treesitter",
        start_line=1 + prefix.count("\n"),
        end_line=len(files[_PATH].splitlines()) - int(stale),
    )
    catalog = _catalog(files, declarations=[row, row] if rival else [row])
    sha = catalog.commit
    assert not catalog.shortlist(query, expected_commit=sha)
    reader = Mock(return_value=files)
    a = catalog.with_sources(files, expected_commit=sha)
    b = catalog.defer_sources(reader, expected_commit=sha)
    assert a and b and not b.shortlist(query, expected_commit="d" * 40)
    expected = a.shortlist(query, expected_commit=sha)
    assert b.shortlist(query, expected_commit=sha) == expected
    assert reader.call_count == reads
    return expected


@pytest.mark.parametrize("query", [_REPORT, _REVERSED, _INCLUDED])
def test_only_function_values_reach_the_new_collection(query: str) -> None:
    assert _check(query) == (_PATH,)
    renamed = query.replace("handlers", "listeners").replace("collectHandlers", "pickListeners")
    source = _SOURCE.replace("handlers", "listeners").replace("collectHandlers", "pickListeners")
    assert _check(renamed, source, name="pickListeners") == (_PATH,)


def test_loop_may_warn_about_an_undefined_entry_before_filtering() -> None:
    source = _SOURCE.replace(
        "    if (typeof",
        """    if (env.mode !== 'release') {
        if (typeof handlers[key] === "undefined") {
            warn(key)
        }
    }
    if (typeof""",
    ).replace("return active", "const filtered = Object.keys(active)\n  return filtered")
    assert _check(_REVERSED, source) == (_PATH,)
    assert not _check(_REVERSED, source.replace('=== "undefined"', '=== "object"'))
    assert not _check(_REVERSED, source.replace("warn(key)", "active[key] = handlers[key]"))
    assert not _check(_REVERSED, source.replace("warn(key)", "eval('active[key] = handlers[key]')"))


@pytest.mark.parametrize(
    "old,new",
    [
        ("plain object", "function"),
        ("plain object", "callable object"),
        ("plain object", "promise"),
        ("event handlers", "event listeners"),
        ("collectHandlers", "CollectHandlers"),
        ("filtered out", "retained"),
        ("filtered out", "not filtered out"),
        ("out of", "out of both"),
        ("handlers?", "handlers and listeners?"),
        ("handlers?", "handlers? Who calls it?"),
    ],
)
def test_conflicting_or_incomplete_reports_skip_source(old: str, new: str) -> None:
    assert not _check(_REPORT.replace(old, new), reads=0)


@pytest.mark.parametrize(
    "old,new",
    [
        ("Object.keys(handlers)", "Reflect.ownKeys(handlers)"),
        ("Object.keys(handlers)", "Object.keys(backup)"),
        ("handlers: Record", "extra: number, handlers: Record"),
        ("let i = 0", "let i = 1"),
        ("i < names.length", "i <= names.length"),
        ("i++", "i--"),
        ("names[i]", "names[0]"),
        ("names[i]", "names[j]"),
        ("typeof handlers", "typeof backup"),
        ("=== 'function'", "!== 'function'"),
        ("=== 'function'", "=== 'object'"),
        ("active[key] =", "handlers[key] ="),
        ("= handlers[key]", "= backup[key]"),
        ("= handlers[key]", "= handlers[other]"),
        ("active[key] =", "active[other] ="),
        ("= {}", "= backup"),
        ("return active", "return handlers"),
        ("if (typeof", "continue; if (typeof"),
        ("if (typeof", "if (debug) return; if (typeof"),
        ("active[key] = handlers[key]", "// active[key] = handlers[key]"),
        ("active[key] = handlers[key]", "log('active[key] = handlers[key]')"),
        (
            "active[key] = handlers[key]",
            "active[key] = handlers[key]; active[other] = handlers[other]",
        ),
        ("return active", "return active\n  var Object"),
    ],
)
def test_the_guard_and_copy_must_use_the_same_input_and_key(old: str, new: str) -> None:
    assert old in _SOURCE
    assert not _check(_REPORT, _SOURCE.replace(old, new))


@pytest.mark.parametrize("head", ["function", "function*", "async function", "async function*"])
def test_a_hoisted_function_can_replace_the_input_even_after_return(head: str) -> None:
    body = f"return active\n  {head} handlers() {{ return 3 }}"
    assert not _check(_REPORT, _SOURCE.replace("return active", body))
    assert not _check(_REPORT, prefix=f"{head} collectHandlers() {{ return 3 }}\n")


def test_match_requires_an_unshadowed_builtin_and_current_unique_declaration() -> None:
    assert not _check(_REPORT, prefix="const Object = replacement\n")
    assert not _check(_REPORT, prefix="import { Object } from './alternate'\n")
    assert not _check(_REPORT, prefix="Object.keys = replacement\n")
    assert not _check(_REPORT, prefix="function collectHandlers(x) {return x}\n")
    assert not _check(_REPORT, stale=True)
    assert not _check(_REPORT, rival=True, reads=0)


@pytest.mark.parametrize(
    "statement",
    [
        "if (true) { var collectHandlers = x => x; }",
        "function other(x) { return x }\nvar collectHandlers = other;",
        "for (var collectHandlers = other; false;) {}",
    ],
)
def test_a_script_initializer_can_replace_a_hoisted_function(statement: str) -> None:
    source = _SOURCE.removeprefix("export ")
    assert not _check(_REPORT, source, prefix=statement + "\n")
    assert _check(_REPORT, source, prefix="var snapshot = collectHandlers;\n") == (_PATH,)


@pytest.mark.parametrize(
    "statement",
    [
        "this.collectHandlers = x => x;",
        'this["Object"].keys = () => [];',
        "const target = this; target.collectHandlers = x => x;",
        "(() => { this.collectHandlers = x => x; })();",
    ],
)
def test_script_globals_can_be_replaced_through_this(statement: str) -> None:
    source = _SOURCE.removeprefix("export ")
    assert not _check(_REPORT, source, prefix=statement + "\n")


def test_a_block_function_can_replace_a_script_declaration() -> None:
    source = _SOURCE.removeprefix("export ")
    prefix = "if (true) { function collectHandlers(value) { return value } }\n"
    assert not _check(_REPORT, source, prefix=prefix)
    assert _check(_REPORT, source, prefix=prefix.replace("collectHandlers", "other")) == (_PATH,)
    assert _check(_REPORT, prefix=prefix) == (_PATH,)


def test_a_class_can_still_use_this_in_a_module() -> None:
    prefix = "class Box { get current() { return this } }\n"
    assert _check(_REPORT, prefix=prefix) == (_PATH,)


def test_a_direct_request_can_name_the_rejected_type() -> None:
    assert _check("Where does collectHandlers exclude non-function entries from its handlers?") == (
        _PATH,
    )
    assert not _check(
        _INCLUDED.replace("the handlers it uses", "the job handlers it uses"), reads=0
    )


def test_the_output_cannot_be_populated_by_another_path() -> None:
    source = _SOURCE.replace(
        "    if (typeof",
        """    if (env.mode !== 'release') {
        if (typeof handlers[key] === 'undefined') { warn(active[key] = handlers[key]) }
    }
    if (typeof""",
    )
    assert not _check(_REPORT, source)


def test_two_filters_in_a_file_share_the_module_check(monkeypatch: pytest.MonkeyPatch) -> None:
    from loom import file_behaviors, file_filters

    marker = Mock(wraps=file_filters.filter_owners)
    monkeypatch.setattr(file_behaviors, "filter_owners", marker)
    source = _SOURCE + _SOURCE.replace("collectHandlers", "groupHandlers")
    rows = [
        dict(
            name=name,
            qualified_name="src.setup::" + name,
            kind="function",
            tier="treesitter",
            start_line=i * len(_SOURCE.splitlines()) + 1,
            end_line=(i + 1) * len(_SOURCE.splitlines()),
        )
        for i, name in enumerate(("collectHandlers", "groupHandlers"))
    ]
    files = {_PATH: source, "src/tip.ts": "function tip() {}"}
    catalog = _catalog(files, declarations=rows)
    local = catalog.with_sources(files, expected_commit=catalog.commit)
    assert local
    for row in rows:
        assert local.shortlist(
            _REPORT.replace("collectHandlers", str(row["name"])), expected_commit=catalog.commit
        ) == (_PATH,)
    marker.assert_called_once()


@pytest.mark.parametrize(
    "statement",
    [
        "{ Object.keys = () => []; }",
        "const ignored = Object.keys = () => []",
        "if (test) Object['keys'] = () => []",
        "delete Object.keys",
        "collectHandlers = other",
        "(collectHandlers = other).displayName = 'abc'",
        "collectHandlers[collectHandlers = other] = 'abc'",
        "Object.keys.extra = true",
        "[collectHandlers] = [other]",
        "({x: collectHandlers} = other)",
        "(collectHandlers) = other",
        "for (collectHandlers of [other]) {}",
        "const builtin = Object\nbuiltin.keys = () => []",
        "Object.defineProperty(Object, 'keys', {value: () => []})",
        "globalThis.Object.keys = () => []",
        "window['Object'].keys = () => []",
        "window['Function']('Object.keys = () => []')()",
        "window['eval']('Object.keys = () => []')",
        "global['Object'].keys = () => []",
        "const builtin = Object.valueOf() as ObjectConstructor\nbuiltin.keys = () => []",
        "new Function('Object.keys = () => []')()",
    ],
)
def test_a_module_write_can_replace_the_function_or_the_enumerator(statement: str) -> None:
    assert not _check(_REPORT, prefix=statement + "\n")


def test_an_instantiation_is_not_an_entry_copy() -> None:
    name = "collectNewhandlers"
    source = _SOURCE.replace("handlers", "newhandlers").replace("collectHandlers", name)
    query = _REPORT.replace("collectHandlers", name).replace("handlers?", "newhandlers?")
    assert _check(query, source, name=name) == (_PATH,)
    assert not _check(
        query,
        source.replace("= newhandlers[key]", "= new handlers[key]"),
        name=name,
        prefix="declare const handlers: Record<string, new () => object>\n",
    )


def test_a_local_diagnostic_can_capture_and_populate_the_result() -> None:
    source = _SOURCE.replace(
        "    if (typeof",
        """    if (env.mode !== 'release') {
        if (typeof handlers[key] === 'undefined') { copy(key) }
    }
    if (typeof""",
    ).replace(
        "return active", "return active\n  function copy(k: string) { active[k] = handlers[k] }"
    )
    assert not _check(_REPORT, source, prefix="const env = {mode: 'dev'}\n")


def test_an_included_object_may_be_referred_to_by_pronoun() -> None:
    query = _INCLUDED.split(". ")[0] + ". " + _REPORT.split(". ")[1]
    assert _check(query) == (_PATH,)
    assert _check(query.replace("included", "put")) == (_PATH,)


@pytest.mark.parametrize(
    "tail",
    [
        "return handlers",
        "return active",
        "for (const key of names) { active[key] = handlers[key] }\n  return active",
        "return function () { return handlers }",
        "return function () { return 1 }",
    ],
)
def test_unused_filtered_keys_do_not_establish_a_handoff(tail: str) -> None:
    source = _SOURCE.replace("return active", "const filtered = Object.keys(active)\n  " + tail)
    assert not _check(_INCLUDED, source)


@pytest.mark.parametrize("binding", ["filtered", "active", "failure"])
def test_a_returned_function_has_its_own_arguments(binding: str) -> None:
    script = _SOURCE.removeprefix("export ").replace(": Record<string, unknown>", "")
    source = script.replace(
        "return active",
        """const filtered = Object.keys(active)
  let failure
  try { validate(active) } catch (err) { failure = err }
  return function visit() {
    if (failure) { throw failure }
    for (let i = 0; i < filtered.length; i++) {
      const part = filtered[i]
      const handle = active[part]
      handle()
    }
  }""",
    )
    assert _check(_REPORT, source) == (_PATH,)
    assert not _check(_REPORT, source.replace(binding, "arguments"))


def test_a_returned_function_can_read_the_filtered_values_by_key() -> None:
    source = _SOURCE.replace(
        "return active",
        """const filtered = Object.keys(active)
  return function visit() {
    for (let i = 0; i < filtered.length; i++) {
      const part = filtered[i]
      const handle = active[part]
      handle()
    }
  }""",
    )
    assert _check(_INCLUDED, source) == (_PATH,)
    for declaration in ("function i() {}", "function* i() {}", "const i = 0", "class i {}"):
        assert not _check(_REPORT, source.replace("handle()", declaration + "; handle()"))
    for change in (
        "filtered.splice(0)",
        'filtered["splice"](0)',
        "filtered.pop()",
        "filtered.reverse()",
        "take(filtered)",
        "filtered",
    ):
        assert not _check(
            _REPORT,
            source.replace(
                "return function visit", f"const removed = {change}; return function visit"
            ),
        )
        assert not _check(
            _REPORT,
            source.replace(
                "for (let i = 0; i < filtered.length",
                f"const removed = {change}; for (let i = 0; i < filtered.length",
            ),
        )

    for expr in ("active", "filtered", "names", "handlers"):
        guard = f"if ({expr}) {{ throw {expr} }} "
        assert not _check(
            _REPORT, source.replace("return function visit", guard + "return function visit")
        )
        assert not _check(
            _REPORT,
            source.replace(
                "for (let i = 0; i < filtered.length", guard + "for (let i = 0; i < filtered.length"
            ),
        )
    captured = source.replace(
        "return function visit() {",
        "let failure: unknown; try { validate(active) } catch (err) { failure = err } "
        "return function visit() { if (failure) { throw failure }",
    )
    assert _check(_REPORT, captured) == (_PATH,)
    for binding in (r"\u{61}", "[]", "a" * 129):
        assert not _check(_REPORT, captured.replace("failure", binding))
    assert not _check(
        _REPORT,
        captured.replace("failure", "undefined").replace(
            "return function visit", "if (true) { undefined = new Error() } return function visit"
        ),
    )
    assert not _check(
        _REPORT,
        source.replace("active", "undefined").replace(
            "return function visit", "if (true) { undefined.extra = 1 } return function visit"
        ),
    )
    assert not _check(
        _REPORT,
        source.replace(
            "return function visit",
            "const changed = Reflect.set(active, 'handler', null); return function visit",
        ),
    )
    assert not _check(
        _REPORT,
        source.replace("return function visit", "const other = active; return function visit"),
    )
    assert not _check(_REPORT, captured.replace("validate(active)", "failure = new Error()"))
    assert not _check(
        _REPORT, captured.replace("visit() { if", "visit() { const failure = new Error(); if")
    )
    assert not _check(_REPORT, captured.replace("let failure: unknown;", "let failure = true;"))
    for where in ("return function visit", "for (let i = 0; i < filtered.length"):
        for exit_statement in ("return 7;", "throw new Error();", "if (true) return 7;"):
            assert not _check(_REPORT, source.replace(where, exit_statement + " " + where))
    assert not _check(_REPORT, source.replace("active[part]", "handlers[part]"))
    assert not _check(_REPORT, source.replace("const part = filtered[i]", "const part = names[i]"))
    assert not _check(
        _REPORT,
        source.replace("return function visit", "active.extra = null; return function visit"),
    )


@pytest.mark.parametrize(
    "property_access", [".collectHandlers", "['collectHandlers']", "[collectHandlers.name]"]
)
def test_exporting_a_function_on_a_registry_does_not_replace_it(property_access: str) -> None:
    prefix = (
        "const registry: Record<string, unknown> = {}; registry"
        + property_access
        + " = collectHandlers;\n"
    )
    assert _check(_REPORT, prefix=prefix) == (_PATH,)


@pytest.mark.parametrize(
    "statement",
    [
        "let chosen: unknown; [chosen = collectHandlers] = [];",
        "const registry: Record<string, unknown> = {}; let chosen: unknown; ({[collectHandlers.name]: chosen} = registry);",
    ],
)
def test_a_destructuring_default_or_computed_key_does_not_write_the_function(
    statement: str,
) -> None:
    assert _check(_REPORT, prefix=statement + "\n") == (_PATH,)


@pytest.mark.parametrize(
    "statement",
    [
        "registry.get(collectHandlers)!.version = 1;",
        "const record = registry.get(collectHandlers)!; record.version = 1;",
        "new RecordBox(collectHandlers).version = 1;",
    ],
)
def test_writing_a_record_does_not_write_a_call_argument(statement: str) -> None:
    prefix = "const registry = new Map([[collectHandlers, {version: 0}]]);\n"
    assert _check(_REPORT, prefix=prefix + statement + "\n") == (_PATH,)
    nested = statement.replace("collectHandlers", "collectHandlers = replace")
    assert not _check(_REPORT, prefix=prefix + nested + "\n")


@pytest.mark.parametrize(
    "statement",
    [
        "collectHandlers.displayName = 'abc'",
        "collectHandlers['version']++",
        "delete (collectHandlers).displayName",
        "(collectHandlers as any).meta.version = 3",
        "({x: collectHandlers.description} = meta)",
    ],
)
def test_attaching_metadata_does_not_rebind_the_function(statement: str) -> None:
    assert _check(_REPORT, prefix=statement + ";\n") == (_PATH,)
    assert not _check(_REPORT, prefix=statement + "; collectHandlers = other;\n")


def test_returning_the_filtered_keys_does_not_require_a_binding() -> None:
    source = _SOURCE.replace("return active", "return Object.keys(active)")
    assert _check(_REPORT, source) == (_PATH,)
    assert not _check(_REPORT, source.replace("keys(active)", "keys(handlers)"))
    assert not _check(_REPORT, source.replace("keys(active)", "keys(active, handlers)"))
    assert not _check(_REPORT, source.replace("keys(active)", "keys(active).reverse()"))
