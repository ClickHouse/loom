"""Two questions can reuse an open preview without committing to a file."""

from __future__ import annotations

import ast
from collections import ChainMap
from dataclasses import replace
from typing import Any
from unittest.mock import Mock

import pytest
from loom import file_behaviors, file_passages
from loom import file_preview_evidence as evidence
from loom.file_selection import PreviewEvidence

from tests.unit.test_sdk_file_handoffs import _catalog as _calls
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
_QUERY = (
    "A parcel amount turned negative. Where is the value checked? Which operation returns zero?"
)


@pytest.mark.parametrize(
    "observation",
    [
        "The parcel weighs too much outside Europe.",
        "The parcel amount is omitted from the result.",
        "A parcel amount turned negative when ignoring an override.",
        "A parcel amount turned negative after leaving out the shipping fee.",
    ],
)
async def test_runtime_context_preserves_the_supplied_preview(observation: str) -> None:
    query = observation + " " + _QUERY.partition(". ")[2]
    choice = await _choice(query)
    inputs = dict(sources=_catalog(), texts=_FILES, expected_commit=_HEAD)
    assert not choice.candidate_lines(query, **inputs)
    hints = choice.preview_evidence(query, **inputs)
    assert tuple(hit.path for hit in hints) == (_ORIGIN, _TARGET)


@pytest.mark.parametrize(
    "operand",
    [
        "parcel.weight",
        "handling_charge",
        "`parcel.weight`",
        "weight / amount",
        "parcel.weight = 0",
        "weight - amount",
        "amounts[i + 1]",
        "parcel.weight (in kg)",
    ],
)
async def test_named_operands_can_still_describe_existing_preview_hits(operand: str) -> None:
    query = _QUERY.replace("the value", operand)
    choice = await _choice(query)
    inputs = dict(sources=_catalog(), texts=_FILES, expected_commit=_HEAD)
    assert not choice.shortlist
    assert not choice.candidate_lines(query, **inputs)
    hints = choice.preview_evidence(query, **inputs)
    assert [(h.path, h.names) for h in hints] == [(_ORIGIN, ("submit",)), (_TARGET, ("tariff",))]
    assert all(h.lines for h in hints)


@pytest.mark.parametrize("reverse", (False, True))
async def test_names_and_lines_preserve_the_preview_order(reverse: bool) -> None:
    paths = (_TARGET, _ORIGIN) if reverse else (_ORIGIN, _TARGET)
    choice = await _choice(_QUERY, paths=paths)
    catalog = _catalog()
    assert not choice.shortlist and not catalog.shortlist(_QUERY, expected_commit=_HEAD)
    assert choice.inspect_preview(_QUERY, sources=catalog, texts=_FILES, expected_commit=_HEAD) == (
        None,
        (),
    )
    before = repr(choice)
    hints = choice.preview_evidence(_QUERY, sources=catalog, texts=_FILES, expected_commit=_HEAD)
    expected = (
        PreviewEvidence(_ORIGIN, ("submit",), (1, 3, 4)),
        PreviewEvidence(_TARGET, ("tariff",), (1, 2, 4)),
    )
    assert hints == (expected[::-1] if reverse else expected)
    assert repr(choice) == before
    for h in hints:
        text = _FILES[h.path].splitlines()
        assert sum(len(text[i - 1].strip().encode()) for i in h.lines) <= 124


@pytest.mark.parametrize(
    "kwargs",
    [
        {"org": "elsewhere"},
        {"results": [_row(_ORIGIN)]},
        {"results": [_row(_ORIGIN), dict(_row(_TARGET), tier="overlay")]},
        {"results": [_row(_ORIGIN), dict(_row(_TARGET), org="elsewhere")]},
        {"results": [_row(_ORIGIN), dict(_row(_TARGET), body="1\tdifferent\n")]},
        {"as_of": {"status": "stale", "commit": _HEAD}},
        {"as_of": {"status": "fresh", "commit": "b" * 40}},
        {"retrieval_risk": "high"},
        {"coverage": {"complete": False}},
        {"partial_reason": "truncated"},
        {"has_more": True},
    ],
)
async def test_unverified_preview_has_no_evidence(kwargs: dict[str, Any]) -> None:
    choice = await _choice(_QUERY, **kwargs)
    assert not choice.preview_evidence(
        _QUERY, sources=_catalog(), texts=_FILES, expected_commit=_HEAD
    )


async def test_evidence_requires_the_original_request_and_every_source() -> None:
    choice = await _choice(_QUERY)
    catalog = _catalog()
    for replacement in (
        replace(catalog.catalog, namespace="different"),
        replace(catalog.catalog, org="different"),
        replace(catalog.catalog, extension=".go"),
        replace(catalog.catalog, commit="b" * 40),
        replace(catalog.catalog, path_prefix="src/"),
    ):
        assert not choice.preview_evidence(
            _QUERY,
            sources=replace(catalog, catalog=replacement),
            texts=_FILES,
            expected_commit=_HEAD,
        )
    for texts in (
        {_ORIGIN: _FILES[_ORIGIN]},
        _FILES | {_TARGET: _FILES[_TARGET] + "# modified\n"},
        _FILES | {_ORIGIN: "\udfff"},
    ):
        assert not choice.preview_evidence(
            _QUERY, sources=catalog, texts=texts, expected_commit=_HEAD
        )
    assert not choice.preview_evidence(
        _QUERY.replace("zero", "ten"), sources=catalog, texts=_FILES, expected_commit=_HEAD
    )
    assert not choice.preview_evidence(
        _QUERY, sources=catalog, texts=_FILES, expected_commit="b" * 40
    )
    assert not replace(choice, shortlist=(_ORIGIN,)).preview_evidence(
        _QUERY, sources=catalog, texts=_FILES, expected_commit=_HEAD
    )


@pytest.mark.parametrize(
    "question",
    [
        "Where is the value checked? Which operation returns zero?",
        "Do not return names. " + _QUERY,
        "Search in billing. " + _QUERY,
        _QUERY.replace("A parcel amount turned negative.", "Please output only line numbers."),
        _QUERY.replace("negative.", "negative, output only line numbers."),
        _QUERY.replace("A parcel amount turned negative.", "Hide all method names."),
        _QUERY.replace("zero?", "zero, lines only?"),
        "Don't return method names. " + _QUERY,
        _QUERY.replace("A parcel amount turned negative.", "Don't return any names."),
        _QUERY.replace("A parcel amount turned negative.", "Search in billing records."),
        _QUERY.replace("checked?", "checked and"),
        _QUERY.replace("zero?", "zero? Why?"),
        _QUERY.replace("zero?", "zero"),
        _QUERY.replace("the value", "the test value"),
        _QUERY.replace("the value", "one file"),
        _QUERY.replace("Which operation returns zero?", "Where is the value checked?"),
        _QUERY.replace("Which operation returns zero?", "Output the full text?"),
    ],
)
async def test_limits_and_requests_for_other_material_keep_the_original_preview(
    question: str,
) -> None:
    choice = await _choice(question)
    assert not choice.preview_evidence(
        question, sources=_catalog(), texts=_FILES, expected_commit=_HEAD
    )


@pytest.mark.parametrize("join", [" and ", ", and ", " AND "])
async def test_joined_locations_keep_the_original_preview(join: str) -> None:
    query = f"A parcel amount turned negative. Where is the value checked{join}where does it return zero?"
    joined = await _choice(query)
    assert not joined.shortlist
    assert not joined.preview_evidence(
        query, sources=_catalog(), texts=_FILES, expected_commit=_HEAD
    )


async def test_the_catalog_can_still_join_two_location_questions() -> None:
    first = "A parcel amount turned negative. Where is the value checked"
    second = "where does it return zero?"
    separate = first + "? " + second
    choice = await _choice(separate)
    assert choice.preview_evidence(
        separate, sources=_catalog(), texts=_FILES, expected_commit=_HEAD
    )
    parts = file_passages.questions(separate)
    assert parts and file_passages.questions(first + " and " + second) == parts


async def test_only_verified_names_and_files_are_considered() -> None:
    choice = await _choice(_QUERY)
    index = _catalog()
    owners = {
        k: tuple(replace(row, name="sub", start=1) for row in g)
        for k, g in index.catalog._owners.items()
    }
    other = replace(index, catalog=replace(index.catalog, _owners=owners))
    assert not choice.preview_evidence(_QUERY, sources=other, texts=_FILES, expected_commit=_HEAD)
    hidden = Mock(side_effect=AssertionError("read outside preview"))
    data = ChainMap({_ORIGIN: _FILES[_ORIGIN], _TARGET: _FILES[_TARGET]}, hidden)
    assert choice.preview_evidence(_QUERY, sources=index, texts=data, expected_commit=_HEAD)
    hidden.assert_not_called()


async def test_missing_opening_on_a_card_keeps_the_full_comparison_open() -> None:
    card = dict(_row(_TARGET), body="", elided=True, granularity="card")
    choice = await _choice(_QUERY, results=[_row(_ORIGIN), card])
    assert not choice.preview_evidence(
        _QUERY, sources=_catalog(), texts=_FILES, expected_commit=_HEAD
    )


async def test_only_matching_sections_contribute_short_readable_lines() -> None:
    extra = (
        "\n" * 24
        + '    amount = "é" * 3\n'
        + "    # "
        + "amount " * 300
        + "\n    return zero(value)\n"
    )
    files = _FILES | {_ORIGIN: _FILES[_ORIGIN] + extra}
    index = _catalog(text=files)
    choice = await _choice(_QUERY)
    hints = choice.preview_evidence(_QUERY, sources=index, texts=files, expected_commit=_HEAD)
    lead = hints[0]
    text = files[lead.path].splitlines()
    assert lead.path == _ORIGIN and len(text) in lead.lines
    assert len(text) - 1 not in lead.lines
    assert (
        len(lead.lines) <= 3 and sum(len(text[n - 1].strip().encode()) for n in lead.lines) <= 124
    )


async def test_many_overlapping_declarations_cannot_multiply_the_work() -> None:
    index = _catalog()
    owners = {key: rows * 20 for key, rows in index.catalog._owners.items()}
    other = replace(index, catalog=replace(index.catalog, _owners=owners))
    choice = await _choice(_QUERY)
    assert not choice.preview_evidence(_QUERY, sources=other, texts=_FILES, expected_commit=_HEAD)


async def test_an_unrelated_routine_cannot_inherit_a_previous_match() -> None:
    files = _FILES | {_TARGET: _FILES[_TARGET] + "\ndef unrelated(): return 1\n"}
    catalog = replace(_calls(files), org="org", namespace="code-a").with_sources(
        files, expected_commit=_HEAD
    )
    assert catalog
    choice = await _choice(_QUERY)
    hints = choice.preview_evidence(_QUERY, sources=catalog, texts=files, expected_commit=_HEAD)
    assert hints[1].names == ("tariff",)


async def test_a_parameter_or_local_variable_cannot_substitute_for_a_declared_name() -> None:
    other = _FILES | {
        _ORIGIN: _FILES[_ORIGIN].replace("submit", "charge"),
        _TARGET: _FILES[_TARGET].replace("tariff", "amount"),
    }
    catalog = replace(_calls(other), org="org", namespace="code-a").with_sources(
        _FILES, expected_commit=_HEAD
    )
    assert catalog
    choice = await _choice(_QUERY)
    assert not choice.preview_evidence(_QUERY, sources=catalog, texts=_FILES, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("ext", "module", "declaration"),
    [
        ("rs", "rust", "pub fn credit(amount: i32) -> i32 { amount }"),
        ("go", "go", "package accounts\nfunc credit(amount int) int { return amount }"),
        ("ts", "typescript", "export function credit(amount:number) { return amount; }"),
        ("js", "javascript", "export function credit(amount) { return amount; }"),
        ("java", "java", "class Ledger { int credit(int amount) { return amount; } }"),
    ],
)
async def test_only_names_with_a_matching_parser_span_count(
    ext: str, module: str, declaration: str
) -> None:
    pytest.importorskip("tree_sitter_" + module)
    line = 1 + declaration.count("\n")
    assert evidence._syntax("ledger." + ext, declaration, declaration.split("\n")).functions == {
        ("credit", line, line)
    }


async def test_missing_or_invalid_syntax_offers_no_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_behaviors, "_parser", lambda ext: None)
    assert not evidence._syntax(
        "ledger.ts", "function credit() {}", ["function credit() {}"]
    ).functions
    assert not evidence._syntax("ledger.py", "def credit(", ["def credit("]).functions


@pytest.mark.parametrize("negative", ["didn't", "doesn’t"])
async def test_a_negative_observation_can_still_describe_a_symptom(negative: str) -> None:
    query = _QUERY.replace("turned negative", f"{negative} change")
    choice = await _choice(query)
    hints = choice.preview_evidence(query, sources=_catalog(), texts=_FILES, expected_commit=_HEAD)
    assert hints[1].names == ("tariff",)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('r"""start\nbalance\nend"""\n', {1, 2, 3}),
        ('class Bill:\r\n    "hello" "amount"  # explanation\r\n', {2}),
        ('async def adjust():\n    ("value"\n     "zero")\n    return 0\n', {2, 3}),
        ('def f():\n    "amount"; # note\n    return 2\n', {2}),
        ('"amount";\n', {1}),
        ('def change(): "amount"; return 2\n', set()),
        ('def change():\n    "têst"; amount = 1\n', set()),
        ('def change():\n    """têst\n    amount"""; return 2\n', {2}),
        ('price = """start\namount\nend"""\n', set()),
        ('class Bill:\n    pass\n    "amount"\n', set()),
        ('def change():\n    f"amount"\n', set()),
        ('def change(:\n    "amount"\n', set()),
        ('pass\r"amount"\n', set()),
    ],
)
async def test_only_whole_python_docstring_lines_are_prose(text: str, expected: set[int]) -> None:
    syntax = evidence._syntax("fees.py", text, text.split("\n"))
    assert {i for i, flag in enumerate(syntax.docstrings) if flag} == expected


def _opening(text: str) -> dict[str, Any]:
    lines = text.splitlines()
    body = "".join(f"{i}\t{line}\n" for i, line in enumerate(lines[:3], 1))
    return dict(_row(_ORIGIN), end_line=len(lines), body=body)


async def test_code_beats_docstring_continuations_without_another_parse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = _FILES[_ORIGIN].split("\n")
    original[1:1] = [
        '    """Notes.',
        "    Check the negative parcel amount and return zero.",
        '    """',
        "    # check the value",
    ]
    files = _FILES | {_ORIGIN: "\n".join(original)}
    index = _catalog(text=files)
    opening = _opening(files[_ORIGIN])
    choice = await _choice(_QUERY, results=[opening, _row(_TARGET)])
    parse = Mock(wraps=ast.parse)
    monkeypatch.setattr(ast, "parse", parse)
    hints = choice.preview_evidence(_QUERY, sources=index, texts=files, expected_commit=_HEAD)
    assert hints[0].path == _ORIGIN
    assert hints[0].lines
    assert not set(hints[0].lines) & {2, 3, 4, 5}
    assert parse.call_count == len(hints)


@pytest.mark.parametrize("suffix", ["", "    parcel_amount = " + "value + " * 17 + "1\n"])
async def test_docstrings_still_help_when_no_matching_code_fits(suffix: str) -> None:
    text = (
        'def submit(data):\n    """Notes.\n    Check the parcel amount.\n    """\n'
        + suffix
        + "    pass\n"
    )
    files = _FILES | {_ORIGIN: text}
    choice = await _choice(_QUERY, results=[_opening(text), _row(_TARGET)])
    hints = choice.preview_evidence(
        _QUERY, sources=_catalog(text=files), texts=files, expected_commit=_HEAD
    )
    assert hints[0].lines == (3,)


async def test_a_trailing_semicolon_does_not_make_a_docstring_code() -> None:
    text = (
        "def submit(data):\n"
        '    """Check the negative parcel amount and return zero if value is missing."""; # note\n'
        "    return checked_value(data or default_parcel_with_an_expensive_name)\n"
    )
    files = _FILES | {_ORIGIN: text}
    choice = await _choice(_QUERY, results=[_opening(text), _row(_TARGET)])
    hints = choice.preview_evidence(
        _QUERY, sources=_catalog(text=files), texts=files, expected_commit=_HEAD
    )
    assert hints[0].lines == (3,)
