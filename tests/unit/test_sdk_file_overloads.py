"""Tie an overload report to a checked parameter and a returned call."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_sources import _catalog

_PATH = "src/factory.ts"
_SOURCE = """\
export function buildQueue(feed: Feed, initialBuffer?: Data | Wrap, wrapper?: Wrap) {
  if (typeof feed !== 'function') { throw new Error('feed') }
  if (typeof initialBuffer === 'function' && typeof wrapper === 'undefined') {
    wrapper = initialBuffer as Wrap
    initialBuffer = undefined
  }
  if (typeof wrapper !== 'undefined') {
    if (typeof wrapper !== 'function') { throw new Error('wrapper') }
    return wrapper(buildQueue)(feed, initialBuffer as Data | undefined)
  }
  return new Queue(feed, initialBuffer)
}
"""
_ACTIVE = (
    "If I invoke buildQueue with a wrapper as the second argument, "
    "how does it know at runtime which overload to use? "
    "Show how it delegates queue construction without treating the wrapper as initial buffer."
)
_PASSIVE = (
    "With buildQueue, why does a wrapper in argument two work without becoming the initial buffer? "
    "Explain how the overload is selected at runtime and how queue construction is delegated."
)


_DIRECT = (
    "How does buildQueue pick the overload at runtime when I pass a wrapper as parameter 2? "
    "Describe how it delegates queue construction without using the wrapper as the initial buffer."
)


def _check(source=_SOURCE, query=_ACTIVE, *, rival=False, stale=False, reads=1, prefix=""):
    source = prefix + source
    sources = {_PATH: source, "src/notes.ts": "export const notes = 'runtime overload'"}
    name = source.removeprefix(prefix).partition("(")[0].split()[-1]
    row = dict(
        name=name,
        qualified_name="src.factory::" + name,
        kind="function",
        tier="treesitter",
        start_line=1 + prefix.count("\n"),
        end_line=len(source.splitlines()) - int(stale),
    )
    catalog = _catalog(sources, declarations=[row, row] if rival else [row])
    rev = catalog.commit
    assert not catalog.shortlist(query, expected_commit=rev)
    read = Mock(return_value=sources)
    eager = catalog.with_sources(sources, expected_commit=rev)
    lazy = catalog.defer_sources(read, expected_commit=rev)
    assert eager and lazy
    assert not lazy.shortlist(query, expected_commit="e" * 40)
    result = eager.shortlist(query, expected_commit=rev)
    assert lazy.shortlist(query, expected_commit=rev) == result
    assert read.call_count == reads
    assert catalog.source_paths_for(query, expected_commit=rev) == (tuple(sources) if reads else ())
    return result


@pytest.mark.parametrize("query", [_ACTIVE, _PASSIVE, _DIRECT])
def test_the_second_argument_is_transferred_and_cleared_before_delegation(query):
    assert _check(query=query) == (_PATH,)
    source = _SOURCE.replace("buildQueue", "createPool").replace("wrapper", "plugin")
    source = source.replace("initialBuffer", "preloadedData").replace(" as Wrap", "")
    query = query.replace("buildQueue", "createPool").replace("wrapper", "plugin")
    query = query.replace("queue construction", "pool creation").replace(
        "initial buffer", "initial data"
    )
    assert _check(source, query) == (_PATH,)


@pytest.mark.parametrize(
    "before, after",
    [
        ("second", "third"),
        ("buildQueue", "buildStack"),
        ("queue construction", "queue deletion"),
        ("queue construction", "pool construction"),
        ("the wrapper as", "the plugin as"),
        ("at runtime", "in the tests"),
        ("delegates", "never delegates"),
        ("initial buffer.", "initial buffer. Where is the caller?"),
    ],
)
def test_other_slots_names_and_additional_requests_do_not_open_source(before, after):
    assert before in _ACTIVE
    assert not _check(query=_ACTIVE.replace(before, after), reads=0)


@pytest.mark.parametrize(
    "before, after",
    [
        ("wrapper", "plugin"),
        ("initialBuffer", "initialData"),
        ("feed: Feed, initialBuffer?: Data | Wrap", "initialBuffer: Data | Wrap, feed: Feed"),
        ("&&", "||"),
        ("wrapper === 'undefined'", "wrapper !== 'undefined'"),
        ("typeof initialBuffer", "typeof feed"),
        ("wrapper = initialBuffer", "wrapper = feed"),
        ("initialBuffer = undefined", "// initialBuffer = undefined"),
        ("initialBuffer = undefined", "initialBuffer = wrapper"),
        ("if (typeof feed", "return; if (typeof feed"),
        ("typeof feed !== 'function'", "typeof initialBuffer === 'function'"),
        ("typeof feed !== 'function'", "typeof wrapper === 'undefined'"),
        ("typeof feed !== 'function'", "changeBindings()"),
        ("return new Queue", "function wrapper() {} return new Queue"),
        ("return new Queue", "function* undefined() {} return new Queue"),
        ("return new Queue", "for (var undefined of items) {} return new Queue"),
        ("return new Queue", "function* wrapper() {} return new Queue"),
        ("feed: Feed", "this: Feed"),
        ("wrapper?: Wrap", "wrapper: Wrap = other"),
        ("wrapper(buildQueue)", "wrapper(buildQueue)?."),
        ("typeof initialBuffer", "typeofinitialBuffer"),
        (
            "if (typeof wrapper !== 'undefined'",
            "wrapper = other; if (typeof wrapper !== 'undefined'",
        ),
        ("wrapper !== 'function'", "wrapper === 'function'"),
        ("return wrapper", "return other"),
        ("return wrapper", "return () => wrapper"),
        ("wrapper(buildQueue)", "wrapper(makeQueue)"),
        ("(feed, initialBuffer as", "(feed, wrapper as"),
        ("(feed, initialBuffer as", "(other, initialBuffer as"),
    ],
)
def test_each_operation_needs_the_same_parameters_in_order(before, after):
    assert before in _SOURCE
    assert not _check(_SOURCE.replace(before, after))


def test_strict_undefined_checks_can_test_the_optional_parameter_directly():
    text = _SOURCE.replace("typeof wrapper === 'undefined'", "wrapper === undefined")
    text = text.replace("typeof wrapper !== 'undefined'", "wrapper !== undefined")
    assert _check(text) == (_PATH,)
    assert not _check(text.replace("=== undefined", "== undefined"))


def test_without_the_typescript_grammar_the_lookup_stays_cold(monkeypatch):
    from loom import file_behaviors

    monkeypatch.setattr(file_behaviors, "_parser", lambda _: None)
    assert not _check(reads=0)


def test_only_one_matching_declaration_can_supply_the_runtime_branch():
    assert not _check(rival=True, reads=0)
    assert not _check(stale=True)


def test_a_competing_callback_check_can_fail_only_for_a_longer_call(monkeypatch):
    from loom import file_behaviors

    parser = Mock(wraps=file_behaviors._parser(".ts"))
    monkeypatch.setattr(file_behaviors, "_parser", lambda _: parser)
    check = """  if (
    (typeof initialBuffer === "function" && typeof wrapper === "function") ||
    (typeof wrapper === "function" && typeof arguments[3] === "function")
  ) {
    throw new Error("two callbacks")
  }
"""
    text = _SOURCE.replace("  if (typeof initialBuffer", check + "  if (typeof initialBuffer")
    assert _check(text) == (_PATH,)
    assert parser.parse.call_count == 2  # Once per eager and deferred catalog.
    assert not _check(
        text.replace('typeof wrapper === "function"', 'typeof wrapper === "undefined"')
    )


@pytest.mark.parametrize(
    "prefix",
    [
        "const undefined = 42",
        "function* undefined() {}",
        "abstract class undefined {}",
        "for (var undefined of [42]) {}",
        "for (var {undefined} of values) {}",
        "module undefined { export const x = 1 }",
        "import { value as undefined } from './values'",
        "import undefined from './values'",
        "export const { undefined } = values",
        "if (enabled) { var undefined = 42 }",
    ],
)
def test_the_cleared_value_cannot_refer_to_a_module_binding(prefix):
    direct = _SOURCE.replace("typeof wrapper === 'undefined'", "wrapper === undefined")
    assert not _check(prefix=prefix + "\n")
    assert not _check(direct, prefix=prefix + "\n")


def test_a_comment_and_an_overload_signature_do_not_bind_undefined():
    prefix = "// undefined means no initial value\nexport function buildQueue(x: Feed, y?: Data | undefined): Queue\n"
    assert _check(prefix=prefix) == (_PATH,)
