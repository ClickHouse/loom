"""Each requested class must own the operation on the named operands."""

from __future__ import annotations

import ast
from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_hooks import _HELPER
from tests.unit.test_sdk_file_scoped_pairs import _COMMIT, _PAIR, _catalog, _listing

_CASE = """class Label:
    def __init__(self, city, country):
        self._city = city.upper()
        self._country = country.upper()
"""
_FALLBACK = """from dataclasses import dataclass

@dataclass
class Resolver:
    def choose(self, item):
        best_mirror = next((mirror for mirror in item.mirrors if mirror.ready), None)
        if best_mirror:
            yield item, best_mirror
        elif item.local_copy is not None:
            yield item, item.local_copy
        else:
            raise ValueError()
"""
_PREFIX = """class FileMask:
    def __init__(self, path):
        if not path:
            self.name = None
        elif path.startswith('#.'):
            self.name = path[2:]
"""
_MATCH = """class Router:
    def choose(self, path):
        for mask, handler in self._routes.items():
            if mask.matches(path):
                return self._handler if handler is None else handler
        return self._handler
"""
_CASE_ASK = "Which fields does Label uppercase during initialization"
_FALLBACK_ASK = "Where does Resolver fall back to the local copy when no mirror matches"
_PREFIX_ASK = "How does FileMask handle the leading hash and dot"
_MATCH_ASK = "Which handler does Router choose when that route matches"
_PASSIVE = "Which parts of a Label are converted to uppercase when it's created"
_SWITCH = "Where does Resolver switch to the local copy when none of the mirrors match"
_MEANING = "What does the initial star followed by a dot mean to FileMask"
_AVAILABLE = "Several mirrors were listed, yet our reader went with a local copy. "
_ROUTED = "We've routed *.internal.invalid with a value of None and it only applies to children. "


def _pair(first: str, second: str) -> str:
    return f"{first}, and {second[0].lower()}{second[1:]}?"


def _select(query: str, first: str, second: str) -> tuple[str, ...]:
    sources = dict(zip(_PAIR, (first, second), strict=True))
    local = _catalog(_listing(sources)).with_sources(sources, expected_commit=_COMMIT)
    assert local
    return local.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("first", "second", "report", "left", "right"),
    [
        (
            _CASE,
            _FALLBACK,
            "The download used a local copy despite several mirrors being available. ",
            _CASE_ASK,
            _FALLBACK_ASK,
        ),
        (_PREFIX, _MATCH, "Our route maps to None. ", _PREFIX_ASK, _MATCH_ASK),
        (_CASE, _FALLBACK, _AVAILABLE, _PASSIVE, _SWITCH),
        (_CASE, _FALLBACK, _AVAILABLE.replace("Several mirrors", "Mirrors"), _PASSIVE, _SWITCH),
        (
            _CASE.replace("upper", "lower"),
            _FALLBACK.replace("local_copy", "sdist"),
            _AVAILABLE.replace("local copy", "source archive"),
            _PASSIVE.replace("upper", "lower"),
            _SWITCH.replace("local copy", "source archive"),
        ),
        (
            _CASE,
            _FALLBACK,
            _AVAILABLE.replace("went with", "selected"),
            _CASE_ASK.replace("during initialization", "when it is constructed"),
            _FALLBACK_ASK,
        ),
        (_PREFIX.replace("#.", "*."), _MATCH, _ROUTED, _MEANING, _MATCH_ASK),
        (
            _PREFIX.replace("#.", "*."),
            _MATCH.replace("routes", "mounts"),
            _ROUTED.replace("We've routed", "I have mounted"),
            _PREFIX_ASK.replace("leading hash", "initial asterisk"),
            "Which handler is used by Router when the mount matches",
        ),
    ],
)
def test_constructor_and_selection_in_question_order(
    first: str, second: str, report: str, left: str, right: str
) -> None:
    sources = dict(zip(_PAIR, (first, second), strict=True))
    catalog = _catalog(_listing(sources))
    reader = Mock(return_value=sources)
    local = catalog.defer_sources(reader, expected_commit=_COMMIT)
    assert local
    query = report + _pair(left, right)
    assert not local.shortlist(query, expected_commit="b" * 40)
    reader.assert_not_called()
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == catalog.source_paths
    assert local.shortlist(query, expected_commit=_COMMIT) == _PAIR
    assert local.shortlist(_pair(right, left), expected_commit=_COMMIT) == _PAIR[::-1]
    assert local.shortlist(report + _pair(right, left), expected_commit=_COMMIT) == _PAIR[::-1]
    reader.assert_called_once_with(_COMMIT, catalog.source_paths)


def test_compound_class_names_cannot_supply_the_operation() -> None:
    query = _pair(
        _PASSIVE.replace("Label", "CityLabel"), _SWITCH.replace("Resolver", "MirrorResolver")
    )
    first = _CASE.replace("Label", "CityLabel")
    second = _FALLBACK.replace("Resolver", "MirrorResolver")
    assert _select(query, first, second) == _PAIR
    assert not _select(query, first.replace("upper", "lower"), second)
    assert not _select(_AVAILABLE.replace("local", "shared") + query, first, second)


@pytest.mark.parametrize(
    "query",
    [
        _AVAILABLE.replace("mirrors", "caches") + _pair(_PASSIVE, _SWITCH),
        _AVAILABLE.replace("local", "shared") + _pair(_PASSIVE, _SWITCH),
        _AVAILABLE.replace("went with", "needs") + _pair(_PASSIVE, _SWITCH),
        _pair(_PASSIVE.replace("are converted", "are never converted"), _SWITCH),
        _pair(_PASSIVE, _SWITCH.replace("none", "some")),
        _pair(_PASSIVE, _SWITCH.replace("Resolver", "a caller of Resolver")),
        _ROUTED.replace("routed", "mounted") + _pair(_MEANING, _MATCH_ASK),
        _ROUTED.replace("None", "False") + _pair(_MEANING, _MATCH_ASK),
        _ROUTED.replace("it only applies to children", "show the caller")
        + _pair(_MEANING, _MATCH_ASK),
        _ROUTED + _pair(_MEANING.replace("star", "hash"), _MATCH_ASK),
        _ROUTED + _pair(_MEANING, _MATCH_ASK + " in another branch"),
    ],
)
def test_a_different_report_or_extra_request_prevents_a_read(query: str) -> None:
    sources = {
        _PAIR[0]: _CASE + _PREFIX.replace("#.", "*."),
        _PAIR[1]: _FALLBACK + _MATCH,
    }
    reader = Mock(side_effect=AssertionError)
    local = _catalog(_listing(sources)).defer_sources(reader, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(query, expected_commit=_COMMIT)
    reader.assert_not_called()


def test_a_wildcard_in_a_report_must_agree_with_the_requested_prefix() -> None:
    source = _PREFIX.replace("#.", "*.")
    query = "Our route for *.internal.invalid maps to None and only affects children. " + _pair(
        _PREFIX_ASK.replace("hash", "star"), _MATCH_ASK
    )
    assert _select(query, source, _MATCH) == _PAIR
    assert not _select(query.replace("star", "hash"), _PREFIX, _MATCH)


def test_a_distribution_abbreviation_only_matches_the_source_operand() -> None:
    code = _FALLBACK.replace("local_copy", "sdist")
    for noun in ("source distribution", "source archive"):
        query = _pair(_CASE_ASK, _FALLBACK_ASK.replace("local copy", noun))
        assert _select(query, _CASE, code) == _PAIR
        assert not _select(query, _CASE, code.replace("sdist", "archive"))
    assert not _select(_pair(_CASE_ASK, _FALLBACK_ASK), _CASE, code)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_CASE.replace("country.upper", "city.upper"), _FALLBACK),
        (_CASE.replace("country.upper", "country.lower"), _FALLBACK),
        (_CASE.replace("def __init__", "def convert"), _FALLBACK),
        (_CASE.replace("self._country", "self._city"), _FALLBACK),
        (_CASE, _FALLBACK.replace("if best_mirror", "if not best_mirror")),
        (_CASE, _FALLBACK.replace("yield item, best_mirror", "yield item, item.local_copy")),
        (_CASE, _FALLBACK.replace("item.local_copy is not", "item.local_copy is")),
        (_CASE, _FALLBACK.replace("yield item, item.local_copy", "yield item, backup.local_copy")),
        (_CASE, _FALLBACK.replace("item.mirrors", "item.nodes")),
    ],
)
def test_the_same_arguments_and_guarded_fallback_must_supply_the_results(
    first: str, second: str
) -> None:
    assert not _select(_pair(_CASE_ASK, _FALLBACK_ASK), first, second)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_PREFIX.replace("#.", ".#"), _MATCH),
        (_PREFIX.replace("#.", r"\ud800."), _MATCH),
        (_PREFIX.replace("startswith", "endswith"), _MATCH),
        (_PREFIX.replace("path[2:]", "path[1:]"), _MATCH),
        (_PREFIX.replace("path[2:]", "path[2.0:]"), _MATCH),
        (_PREFIX.replace("if not path:", "if True:"), _MATCH),
        (_PREFIX.replace("path[2:]", "other[2:]"), _MATCH),
        (_PREFIX, _MATCH.replace("mask.matches", "other.matches")),
        (_PREFIX, _MATCH.replace("self._routes", "self._aliases")),
        (_PREFIX, _MATCH.replace("handler is None", "handler is not None")),
        (_PREFIX, _MATCH.replace("else handler", "else mask")),
    ],
)
def test_the_prefix_and_matching_mapping_entry_must_govern_the_result(
    first: str, second: str
) -> None:
    assert not _select(_pair(_PREFIX_ASK, _MATCH_ASK), first, second)


@pytest.mark.parametrize(
    "query",
    [
        "I require the function that logs mirror failures. " + _pair(_CASE_ASK, _FALLBACK_ASK),
        "The function that parses mirrors is needed. " + _pair(_CASE_ASK, _FALLBACK_ASK),
        "Our requirements include the mirror validator. " + _pair(_CASE_ASK, _FALLBACK_ASK),
        "The mirror selection helper is mandatory. " + _pair(_CASE_ASK, _FALLBACK_ASK),
        "Our team wants the function that logs mirror failures. " + _pair(_CASE_ASK, _FALLBACK_ASK),
        "My request is for the function that logs mirror failures. "
        + _pair(_CASE_ASK, _FALLBACK_ASK),
        "The mirror validator is sought. " + _pair(_CASE_ASK, _FALLBACK_ASK),
        "Our reader chose the shared copy with several mirrors. " + _pair(_CASE_ASK, _FALLBACK_ASK),
        "Open the helper. " + _pair(_CASE_ASK, _FALLBACK_ASK),
        "Our request needs three files. " + _pair(_CASE_ASK, _FALLBACK_ASK),
        "The mirrors in another module are unavailable. " + _pair(_CASE_ASK, _FALLBACK_ASK),
        _pair(_CASE_ASK, _FALLBACK_ASK) + " Find the caller.",
        _pair(_CASE_ASK, _FALLBACK_ASK.replace("no mirror", "a mirror")),
        _pair(_CASE_ASK, _FALLBACK_ASK.replace("Resolver", "Label")),
        _pair(_CASE_ASK.replace("uppercase", "never uppercase"), _FALLBACK_ASK),
    ],
)
def test_other_requests_and_negated_operations_do_not_read_sources(query: str) -> None:
    catalog = _catalog(_listing(dict(zip(_PAIR, (_CASE, _FALLBACK), strict=True))))
    reader = Mock(side_effect=AssertionError)
    local = catalog.defer_sources(reader, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(query, expected_commit=_COMMIT)
    reader.assert_not_called()


@pytest.mark.parametrize("index", [0, 1])
def test_mismatched_method_spans_cannot_confirm_operations(index: int) -> None:
    sources = dict(zip(_PAIR, (_CASE, _FALLBACK), strict=True))
    rows = _listing(sources)
    rows[index]["declarations"][1]["end_line"] -= 1
    local = _catalog(rows).with_sources(sources, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(_pair(_CASE_ASK, _FALLBACK_ASK), expected_commit=_COMMIT)


def test_constructor_and_selection_forms_can_be_combined_independently() -> None:
    assert _select(_pair(_CASE_ASK, _MATCH_ASK), _CASE, _MATCH) == _PAIR
    code = _FALLBACK.replace("yield item, ", "return ")
    assert _select(_pair(_PREFIX_ASK, _FALLBACK_ASK), _PREFIX, code) == _PAIR


def test_a_selector_must_receive_candidates_from_the_guarded_collection() -> None:
    code = _FALLBACK.replace(
        "(mirror for mirror in item.mirrors if mirror.ready)",
        "select_ready((mirror, mirror.priority) for mirror in item.mirrors)",
    )
    query = _pair(_CASE_ASK, _FALLBACK_ASK)
    assert _select(query, _CASE, code) == _PAIR
    for wrong in (
        code.replace("mirror, mirror.priority", "item, mirror.priority"),
        code.replace("mirror.priority", "(item := mirror.parent).priority"),
        code.replace("item.mirrors", "other.mirrors"),
        code.replace("select_ready", "report_status"),
        code.replace("def choose(self, item)", "def choose(self, item, next)"),
    ):
        assert not _select(query, _CASE, wrong)


def test_a_transformed_prefix_must_come_from_the_argument() -> None:
    code = (
        _PREFIX.replace("if not path:", "parsed = parse(path)\n        if not parsed.name:")
        .replace("path.startswith", "parsed.name.startswith")
        .replace("path[2:]", "clean(parsed.name[2:])")
    )
    query = _pair(_PREFIX_ASK, _MATCH_ASK)
    assert _select(query, code, _MATCH) == _PAIR
    for wrong in (
        code.replace("parse(path)", "parse(other)"),
        code.replace("parse(path)", "parse(path)\n        parsed.name = self.default"),
        code.replace("parsed.name[2:]", "parsed.root[2:]"),
        code.replace("parsed.name[2:]", "path[2:]"),
    ):
        assert not _select(query, wrong, _MATCH)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_CASE + "        self._country = country\n", _FALLBACK),
        (_CASE.replace("self._country =", "country = value\n        self._country ="), _FALLBACK),
        (_CASE.replace("self._country =", "line = 'self._country ='  #"), _FALLBACK),
        (_CASE, _FALLBACK.replace("@dataclass", "@replace")),
        (_CASE, _FALLBACK.replace("def choose", "@property\n    def choose")),
        (_CASE, _FALLBACK.replace("best_mirror = next", "return\n        best_mirror = next")),
        (_CASE, _FALLBACK.replace("if mirror.ready", "if item.ready")),
        (_CASE, _FALLBACK.replace("mirror.ready", "any(mirror.ready for mirror in item.nodes)")),
        (_CASE, _FALLBACK.replace("mirror.ready", "(lambda mirror: mirror.ready)(item)")),
        (_CASE, _FALLBACK.replace("mirror.ready", "(item := mirror.parent).ready")),
        (_CASE, _FALLBACK.replace("yield item, item.local_copy", "return item.local_copy")),
        (_CASE, _FALLBACK + "    choose = another\n"),
    ],
)
def test_unrelated_and_replaced_evidence_does_not_support_an_operation(
    first: str, second: str
) -> None:
    assert not _select(_pair(_CASE_ASK, _FALLBACK_ASK), first, second)


@pytest.mark.parametrize("problem", ["duplicate", "same-file", "missing-method"])
def test_an_ambiguous_or_missing_owner_does_not_trigger_a_read(problem: str) -> None:
    sources = dict(zip(_PAIR, (_CASE, _FALLBACK), strict=True))
    if problem == "duplicate":
        sources["src/other.py"] = _FALLBACK
    if problem == "same-file":
        sources = {_PAIR[0]: _CASE + _FALLBACK, _PAIR[1]: "class Other: pass\n"}
    rows = _listing(sources)
    if problem == "missing-method":
        rows[1]["declarations"].pop()
    catalog = _catalog(rows)
    query = _pair(_CASE_ASK, _FALLBACK_ASK)
    assert not catalog.source_paths_for(query, expected_commit=_COMMIT)
    reader = Mock(side_effect=AssertionError)
    local = catalog.defer_sources(reader, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(query, expected_commit=_COMMIT)
    reader.assert_not_called()


def test_a_verified_state_decorator_leaves_the_selection_method_intact() -> None:
    choice = _FALLBACK.replace("@dataclass", "from .restore import install\n\n@install\n@dataclass")
    sources = {_PAIR[0]: _CASE, _PAIR[1]: choice, "src/restore.py": _HELPER}
    rows = _listing(sources)
    for fn in ast.parse(_HELPER).body:
        if isinstance(fn, ast.FunctionDef):
            rows[-1]["declarations"].append(
                {
                    "name": fn.name,
                    "qualified_name": f"src.restore::{fn.name}",
                    "kind": "function",
                    "start_line": fn.lineno,
                    "end_line": fn.end_lineno,
                    "tier": "treesitter",
                }
            )
    catalog = _catalog(rows)
    query = _pair(_CASE_ASK, _FALLBACK_ASK)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local and local.shortlist(query, expected_commit=_COMMIT) == _PAIR
    rows[-1]["declarations"].pop()
    incomplete = _catalog(rows).with_sources(sources, expected_commit=_COMMIT)
    assert incomplete and not incomplete.shortlist(query, expected_commit=_COMMIT)


def test_the_observation_must_identify_the_matching_fallback() -> None:
    report = "Our reader selected the local copy with several mirrors. "
    query = report + _pair(_CASE_ASK, _FALLBACK_ASK)
    assert _select(query, _CASE, _FALLBACK) == _PAIR
    assert not _select(query.replace("several mirrors", "several caches"), _CASE, _FALLBACK)


@pytest.mark.parametrize(
    "guard",
    [
        "if True:\n            return",
        "if self.done:\n            return\n        elif True:\n            return",
        "if self.done:\n            if True:\n                return\n        else:\n            return",
        "if ready:\n            if done:\n                return\n            else:\n                raise LookupError\n            pass\n        else:\n            return",
        "if 1 == 1:\n            raise ValueError",
        "if ready:\n            return\n        else:\n            raise LookupError",
        "if self.ready:\n            return\n        elif self.done:\n            return\n        else:\n            raise LookupError",
    ],
)
def test_the_operation_cannot_follow_an_unconditional_exit(guard: str) -> None:
    prefix = guard + "\n        "
    assert not _select(
        _pair(_PREFIX_ASK, _MATCH_ASK),
        _PREFIX.replace("if not path:", prefix + "if not path:"),
        _MATCH,
    )
    query = _pair(_CASE_ASK, _FALLBACK_ASK)
    assert not _select(query, _CASE.replace("self._city =", prefix + "self._city ="), _FALLBACK)
    assert not _select(
        query, _CASE, _FALLBACK.replace("best_mirror = next", prefix + "best_mirror = next")
    )


@pytest.mark.parametrize(
    "end",
    ["return", "return None", "if True:\n            return", "if False:\n            return"],
)
def test_a_normal_return_preserves_the_fields_already_stored(end: str) -> None:
    assert _select(_pair(_CASE_ASK, _FALLBACK_ASK), _CASE + f"        {end}\n", _FALLBACK) == _PAIR


@pytest.mark.parametrize("extra", [0, 1])
def test_constructor_checks_share_a_one_mib_source_budget(extra: int) -> None:
    sources = dict(zip(_PAIR, (_CASE, _FALLBACK), strict=True))
    remaining = 1024 * 1024 + extra - sum(len(v.encode()) for v in sources.values())
    for i in range(4):
        size = remaining // (4 - i)
        sources[f"src/notes{i}.py"] = "#" * size
        remaining -= size
    catalog = _catalog(_listing(sources))
    query = _pair(_CASE_ASK, _FALLBACK_ASK)
    assert bool(catalog.source_paths_for(query, expected_commit=_COMMIT)) == (extra == 0)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local
    assert local.shortlist(query, expected_commit=_COMMIT) == (() if extra else _PAIR)


def test_a_mixed_catalog_keeps_declaration_matches_without_reading() -> None:
    sources = {
        _PAIR[0]: _CASE.replace("Label", "CityLabel"),
        _PAIR[1]: _FALLBACK.replace("Resolver", "MirrorResolver"),
        "src/index.js": "",
    }
    catalog = _catalog(_listing(sources))
    reader = Mock(side_effect=AssertionError)
    eager = catalog.with_sources(sources, expected_commit=_COMMIT)
    lazy = catalog.defer_sources(reader, expected_commit=_COMMIT)
    assert eager and lazy
    for first, second in ((_CASE_ASK, _FALLBACK_ASK), (_PASSIVE, _SWITCH)):
        question = _pair(
            first.replace("Label", "CityLabel"), second.replace("Resolver", "MirrorResolver")
        )
        assert catalog.shortlist(question, expected_commit=_COMMIT) == _PAIR
        assert not catalog.source_paths_for(question, expected_commit=_COMMIT)
        assert eager.shortlist(question, expected_commit=_COMMIT) == _PAIR
        assert lazy.shortlist(question, expected_commit=_COMMIT) == _PAIR
    reader.assert_not_called()


@pytest.mark.parametrize(
    "condition",
    [
        'not (country or "").isalpha()',
        'len(city) > (64 if country == "US" else 48)',
    ],
)
def test_validation_with_a_default_can_reach_both_assignments(condition: str) -> None:
    source = _CASE.replace(
        "        self._city", f"        if {condition}: raise ValueError()\n        self._city"
    )
    assert _select(_pair(_CASE_ASK, _FALLBACK_ASK), source, _FALLBACK) == _PAIR
