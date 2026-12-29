"""Two questions can reuse an open preview without committing to a file."""

from __future__ import annotations

from collections import ChainMap
from dataclasses import replace
from typing import Any
from unittest.mock import Mock

import pytest
from loom.file_selection import PreviewEvidence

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
