"""A linked pair is a reading suggestion for an otherwise open preview."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from loom.code import CodeClient
from loom.file_catalog import from_files
from loom.file_selection import FileSelection, LinkedPair
from loom.file_sources import SourceCatalog

pytestmark = pytest.mark.asyncio
_HEAD = "a" * 40
_QUERY = (
    "A parcel has a weight and a handling charge. Where does checkout add the weight, "
    "and how does the tariff calculation round the amount?"
)
_ORIGIN = "src/submit.py"
_TARGET = "src/collect.py"
_FILES = {
    _ORIGIN: (
        "def submit(parcel):\n"
        "    charge = parcel.handling_charge\n"
        "    if parcel.weight:\n"
        "        charge += parcel.weight\n"
        "    return tariff(charge)\n"
    ),
    _TARGET: (
        "def tariff(amount):\n    if amount < 0:\n        return 0\n    return round(amount)\n"
    ),
    "src/spare.py": "def history():\n    return 42\n",
}


def _catalog(*, linked: bool = True, text: dict[str, str] | None = None) -> SourceCatalog:
    sources = text or _FILES
    files = []
    for i, (path, source) in enumerate(sources.items()):
        lines = source.count("\n")
        name = source.split("(", 1)[0].split()[-1]
        files.append(
            dict(
                path=path,
                size_bytes=len(source.encode()),
                indexed_commit=_HEAD,
                loc=lines + 1,
                links=[[0, 1, 0, "calls"]]
                if linked and (not i or "return tariff(charge)" in source)
                else [],
                declarations=[
                    dict(
                        name=name,
                        kind="function",
                        tier="treesitter",
                        qualified_name=path[:-3].replace("/", ".") + "::" + name,
                        start_line=1,
                        end_line=lines,
                    )
                ],
            )
        )
    reply = dict(
        files=files, total=len(files), truncated=False, as_of={"commit": _HEAD, "status": "fresh"}
    )
    catalog = from_files("org", "code-a", reply, include_links=True)
    assert catalog
    result = catalog.with_sources(sources, expected_commit=_HEAD)
    assert result
    return result


def _row(path: str) -> dict[str, Any]:
    source = _FILES[path].splitlines()
    return dict(
        path=path,
        start_line=1,
        end_line=len(source),
        symbol="",
        kind="function",
        body="".join(f"{i}\t{s}\n" for i, s in enumerate(source[:3], 1)),
        granularity="preview",
        elided=False,
        via="both",
        next=f"code.read expected_commit={_HEAD}",
    )


async def _choice(
    query: str = _QUERY,
    *,
    paths: tuple[str, ...] = (_ORIGIN, _TARGET),
    org: str = "org",
    **changes: Any,
) -> FileSelection:
    reply: dict[str, Any] = dict(
        as_of={"status": "fresh", "commit": _HEAD},
        retrieval_risk="low",
        results=[_row(p) for p in paths],
    )
    reply.update(changes)
    agent = Mock(org=org)
    agent.transport.post = AsyncMock(return_value=reply)
    choice = await CodeClient(agent).file_selection(query, namespace="code-a")
    agent.transport.post.assert_awaited_once()
    assert choice.preview is reply
    return choice


@pytest.mark.parametrize("linked", [False, True])
async def test_pair_distinguishes_an_indexed_call_from_a_unique_spelling(linked: bool) -> None:
    selection = await _choice()
    assert not selection.shortlist
    catalog = _catalog(linked=linked)
    before = deepcopy(selection)
    assert selection.linked_pair(_QUERY, sources=catalog, expected_commit=_HEAD) == LinkedPair(
        _ORIGIN, _TARGET, "indexed_call" if linked else "unique_name"
    )
    assert selection == before and _QUERY not in repr(selection)


async def test_pair_may_step_outside_the_preview_along_an_indexed_call() -> None:
    selection = await _choice(paths=(_ORIGIN,))
    assert selection.linked_pair(_QUERY, sources=_catalog(), expected_commit=_HEAD) == LinkedPair(
        _ORIGIN, _TARGET, "indexed_call"
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"org": "other"},
        {"as_of": {"status": "stale", "commit": _HEAD}},
        {"as_of": {"status": "fresh", "commit": "b" * 40}},
        {"degraded": True},
        {"truncated": True},
        {"coverage": {"complete": False}},
        {"namespace": "code-b"},
        {"results": [dict(_row(_ORIGIN), org="other")]},
        {"retrieval_risk": "high"},
        {"pick_confidence": "low"},
        {"paths": ("src/spare.py",)},
        {"results": [dict(_row(_ORIGIN), namespace="private")]},
    ],
)
async def test_require_matching_current_scope_and_a_preview_hit(overrides: dict[str, Any]) -> None:
    choice = await _choice(**overrides)
    assert choice.linked_pair(_QUERY, sources=_catalog(), expected_commit=_HEAD) is None


async def test_an_answer_or_a_different_question_cannot_seed_another_pair() -> None:
    catalog = _catalog()
    choice = await _choice()
    assert choice.linked_pair(_QUERY, sources=catalog, expected_commit="b" * 40) is None
    assert (
        choice.linked_pair(
            _QUERY.replace("parcel", "package"), sources=catalog, expected_commit=_HEAD
        )
        is None
    )
    for changed in (
        replace(choice, path=_ORIGIN),
        replace(choice, shortlist=(_TARGET,)),
        replace(choice, _namespace="other"),
        replace(choice, definition={}),
    ):
        assert changed.linked_pair(_QUERY, sources=catalog, expected_commit=_HEAD) is None


@pytest.mark.parametrize(
    "query",
    [
        "Where does checkout add the parcel weight and handling charge?",
        _QUERY.replace("A parcel", "Only search one file. A parcel"),
        "Please return a single file. " + _QUERY,
        "Give me just one path. " + _QUERY,
        "Inspect a single file. " + _QUERY,
        "I need both in the same file. " + _QUERY,
        _QUERY[:-1] + " in one file?",
        _QUERY.replace("Where does", "Which single file shows where"),
        _QUERY.replace("A parcel", "A parcel in src/submit.py"),
        _QUERY[:-1] + ", but skip collect.py?",
        _QUERY[:-1] + " in submit.py only?",
        _QUERY[:-1] + " and ignore the other files?",
        _QUERY.replace("amount?", "amount? And where does it return?"),
    ],
)
async def test_conflicting_scope_or_question_count_stays_open(query: str) -> None:
    choice = await _choice(query)
    assert choice.linked_pair(query, sources=_catalog(), expected_commit=_HEAD) is None


async def test_no_relationship_from_a_comment_or_an_unrelated_file() -> None:
    choice = await _choice()
    text = {
        **_FILES,
        _ORIGIN: _FILES[_ORIGIN].replace(
            "return tariff(charge)", "return charge  # tariff(charge)"
        ),
    }
    assert choice.linked_pair(_QUERY, sources=_catalog(text=text), expected_commit=_HEAD) is None


async def test_pair_needs_a_repository_catalog_and_matching_scope() -> None:
    choice = await _choice()
    sources = _catalog()
    for catalog in (
        replace(sources.catalog, path_prefix="src/"),
        replace(sources.catalog, extension=".ts"),
        replace(sources.catalog, namespace="code-b"),
    ):
        assert (
            choice.linked_pair(
                _QUERY, sources=replace(sources, catalog=catalog), expected_commit=_HEAD
            )
            is None
        )
    assert choice.preview
    for preview in (dict(choice.preview, org="other"), None):
        assert (
            replace(choice, preview=preview).linked_pair(
                _QUERY, sources=sources, expected_commit=_HEAD
            )
            is None
        )


async def test_complete_language_catalog_covers_the_preview() -> None:
    choice = await _choice()
    sources = _catalog()
    index = replace(sources, catalog=replace(sources.catalog, extension=".py"))
    pair = choice.linked_pair(_QUERY, sources=index, expected_commit=_HEAD)
    assert pair and pair.caller == _ORIGIN
    other = await _choice(results=[_row(_ORIGIN), dict(_row(_TARGET), path="other.py")])
    assert other.linked_pair(_QUERY, sources=index, expected_commit=_HEAD) is None


async def test_equally_supported_calls_do_not_pick_a_winner_by_file_name() -> None:
    query = _QUERY.replace("tariff calculation", "rounding calculation")
    files = {
        _ORIGIN: _FILES[_ORIGIN].replace("tariff(charge)", "a_fee(charge) + b_fee(charge)"),
        _TARGET: _FILES[_TARGET].replace("tariff", "a_fee"),
        "src/spare.py": _FILES[_TARGET].replace("tariff", "b_fee"),
    }
    choice = await _choice(query, paths=tuple(files))
    catalog = _catalog(linked=False, text=files)
    assert len(catalog._passage_links) == 2
    assert choice.linked_pair(query, sources=catalog, expected_commit=_HEAD) is None


async def test_other_clause_must_have_evidence_near_the_call_or_declaration() -> None:
    query = (
        "A parcel amount is rounded. Where does checkout add the weight, "
        "and where is the history retained?"
    )
    choice = await _choice(query, paths=tuple(_FILES))
    assert not choice.shortlist
    assert choice.linked_pair(query, sources=_catalog(), expected_commit=_HEAD) is None


@pytest.mark.parametrize("alternate", ["src/extra.py", "src/zeta.py"])
async def test_tied_callers_outside_the_preview_do_not_inherit_file_order(alternate: str) -> None:
    files = {
        **_FILES,
        alternate: _FILES[_ORIGIN].replace("submit", "begin"),
        "src/mass.py": _FILES[_ORIGIN]
        .replace("submit", "total")
        .replace("tariff(charge)", "charge"),
    }
    query = _QUERY.replace("the amount?", "the price?").replace("a handling charge", "a charge")
    choice = await _choice(query, paths=("src/spare.py", _TARGET))
    index = _catalog(text=files)
    assert len(index.catalog._links) == 2
    assert choice.linked_pair(query, sources=index, expected_commit=_HEAD) is None
