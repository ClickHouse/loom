"""A linked pair is a reading suggestion for an otherwise open preview."""

from __future__ import annotations

from collections import ChainMap
from copy import deepcopy
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from loom import file_linked_preview, file_passage_terms
from loom.code import CodeClient
from loom.file_candidate_lines import _compare
from loom.file_catalog import from_files
from loom.file_passages import Match
from loom.file_selection import FileSelection, LinkedPair
from loom.file_sources import SourceCatalog

from tests.unit.test_sdk_file_handoffs import _catalog as _calls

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
    assert selection.inspect_preview(
        _QUERY, sources=catalog, texts=_FILES, expected_commit=_HEAD
    ) == (LinkedPair(_ORIGIN, _TARGET, "indexed_call" if linked else "unique_name"), ())
    assert selection == before and _QUERY not in repr(selection)


async def test_pair_may_step_outside_the_preview_along_an_indexed_call() -> None:
    selection = await _choice(paths=(_ORIGIN,))
    assert selection.linked_pair(_QUERY, sources=_catalog(), expected_commit=_HEAD) == LinkedPair(
        _ORIGIN, _TARGET, "indexed_call"
    )


@pytest.mark.parametrize("caller", [_ORIGIN, "src/begin.py"])
@pytest.mark.parametrize(
    "question",
    [
        "Where does checkout apply the tariff, and how does the calculation round the amount?",
        "How does the calculation round the amount, and where does checkout apply the tariff?",
    ],
)
async def test_a_caller_outside_the_preview_has_evidence_of_its_own(
    caller: str, question: str
) -> None:
    query = "A parcel has a weight and a handling charge. " + question
    files = {
        caller: _FILES[_ORIGIN].replace(
            "    return tariff", "    charge = checkout.apply(charge)\n    return tariff"
        ),
        _TARGET: _FILES[_TARGET],
        "src/spare.py": _FILES["src/spare.py"],
    }
    choice = await _choice(query, paths=(_TARGET,))
    pair = choice.linked_pair(query, sources=_catalog(text=files), expected_commit=_HEAD)
    assert pair == LinkedPair(caller, _TARGET, "indexed_call")


@pytest.mark.parametrize(
    "detail",
    ["# checkout applies the tariff", 'note = "checkout applies the tariff"', "pass"],
)
async def test_repeating_the_called_name_cannot_nominate_an_unseen_caller(detail: str) -> None:
    query = (
        "A parcel has a weight and a handling charge. Where does checkout apply the tariff, "
        "and how does the calculation round the amount?"
    )
    files = {
        **_FILES,
        _ORIGIN: _FILES[_ORIGIN].replace("    return tariff", f"    {detail}\n    return tariff"),
    }
    choice = await _choice(query, paths=(_TARGET,))
    assert choice.linked_pair(query, sources=_catalog(text=files), expected_commit=_HEAD) is None


async def test_a_distant_action_cannot_nominate_an_unseen_caller() -> None:
    query = (
        "A parcel tariff rounds a handling charge. Where does checkout add the weight "
        "to the amount, and how is the receipt saved?"
    )
    files = {
        **_FILES,
        _ORIGIN: _FILES[_ORIGIN].replace(
            "    charge =", "    parcel.save_receipt()\n" + "\n" * 24 + "    charge ="
        ),
    }
    choice = await _choice(query, paths=(_TARGET,))
    assert choice.linked_pair(query, sources=_catalog(text=files), expected_commit=_HEAD) is None


@pytest.mark.parametrize(
    "variant",
    [
        "indexed",
        "different owner",
        "missing symbol",
        "different work",
        "rival",
        "indexed rival",
        "shared noun",
        "helper only",
        "wrapped rival",
        "interpolation",
        "normalized rival",
        "long combining sequence",
        "long rival",
        "nearby noun",
        "split rival",
        "report noun",
        "name only",
        "comment",
        "literal",
    ],
)
async def test_a_previewed_operation_can_identify_its_caller_by_a_shared_operand(
    variant: str,
) -> None:
    query = (
        "A parcel carries a handling charge. What triggers rounding, and who sets the precision?"
    )
    files = {
        _ORIGIN: (
            "class Scale:\n"
            "    def parcel_weight(self, parcel):\n"
            "        if parcel.charge:\n"
            "            return round_parcel_weight(parcel, self.digits)\n"
            "        return parcel.weight\n" + "\n" * 24 + "    def set_precision(self, digits):\n"
            "        self.digits = digits\n"
        ),
        _TARGET: (
            "def round_parcel_weight(parcel, digits):\n"
            "    if parcel.charge:\n"
            "        return round(parcel.weight, digits)\n"
            "    return parcel.weight\n"
        ),
    }
    if variant == "report noun":
        query = "A parcel carries a handling charge. What triggers rounding, and who encrypts the charge?"
        files[_ORIGIN] = (
            files[_ORIGIN]
            .replace("if parcel.charge:", "if parcel.weight:")
            .partition("def set_precision")[0]
            + "def inspect(self, charge): return charge\n"
        )
    if variant == "normalized rival":
        files["src/spare.py"] = (
            "from . import collect\n\ndef other(box): return collect.\uff52ound_parcel_weight(box, 1)\n"
        )
    if variant == "long combining sequence":
        files["src/spare.py"] = "def history(): return 42\n# " + "\u0300" * 512 + "\n"
    if variant == "interpolation":
        files["src/spare.py"] = (
            "from . import collect\n\ndef other(box): return f'{collect.round_parcel_weight(box, 1)}'\n"
        )
    if variant == "long rival":
        files["src/spare.py"] = (
            "def other(box): return " + " " * 2100 + "(round_parcel_weight)(box, 1)\n"
        )
    if variant == "nearby noun":
        query = "A parcel carries a handling charge. What triggers rounding, and who encrypts the charge?"
    if variant == "wrapped rival":
        files["src/spare.py"] = "def other(box): return (round_parcel_weight)(box, 1)\n"
    if variant == "split rival":
        files["src/spare.py"] = "def other(box): return (round_parcel_weight\n    (box, 1))\n"
    if variant == "shared noun":
        query = "A parcel carries a handling charge. What triggers parcel rounding, and who encrypts the parcel?"
    if variant == "helper only":
        query = "A parcel carries a handling charge. What triggers rounding, and who records the weight?"
        files[_ORIGIN] = (
            files[_ORIGIN]
            .replace("def parcel_weight", "def process_parcel")
            .replace("return parcel.weight", "return 0")
        )
    symbol = "src.collect.round_parcel_weight"
    if variant == "different owner":
        symbol = "src.collect.Other.round_parcel_weight"
    if variant == "missing symbol":
        symbol = ""
    if variant == "different work":
        files[_ORIGIN] = files[_ORIGIN].replace("def parcel_weight", "def parcel_cost")
    if variant in ("comment", "literal"):
        detail = "# set precision" if variant == "comment" else 'note = "set precision"'
        files[_ORIGIN] = files[_ORIGIN].partition("def set_precision")[0] + detail + "\n"
    if variant in ("rival", "indexed rival"):
        files["src/spare.py"] = "def other(box): return round_parcel_weight(box, 1)\n"
    links: tuple[tuple[int, int, int, int], ...] = () if variant == "name only" else ((0, 1, 1, 0),)
    if variant == "indexed rival":
        links += ((2, 0, 1, 0),)
    sources = _calls(files, links).with_sources(files, expected_commit=_HEAD)
    assert sources and sources._passage_links
    pair = file_linked_preview.Assessment(query, sources, {_TARGET: symbol}).pair
    assert pair == (LinkedPair(_ORIGIN, _TARGET, "indexed_call") if variant == "indexed" else None)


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


_COMPARE = "A parcel carries a handling charge. Where does the tariff round the weight and amount?"


@pytest.mark.parametrize(
    ("first", "other", "keep"),
    [
        ({"vector_rank": 1}, 4, True),
        ({"vector_rank": 1, "body": "1\tdef tariff(\ud800):\n"}, 4, False),
        ({"vector_rank": 2}, 1, False),
        ({"vector_rank": 1}, 1, False),
        ({"vector_rank": 1, "via": "vector"}, 4, False),
        ({"vector_rank": True}, 4, False),
        ({"vector_rank": 1, "lexical_rank": 0}, 4, False),
    ],
)
async def test_only_a_shared_search_and_vector_leader_keeps_a_comparison_slot(
    first: dict[str, Any], other: int, keep: bool
) -> None:
    query = "A parcel carries a handling charge. How does parcel weight affect the final amount?"
    files = _FILES | {
        "src/price.py": "def price(parcel, amount):\n    return amount + parcel.handling_charge + parcel.weight\n",
        "src/estimate.py": "def estimate(parcel, amount):\n    return amount + parcel.handling_charge\n",
    }
    catalog = _catalog(linked=False, text=files)
    ordinary = await _choice(query, paths=(_TARGET, _ORIGIN))
    local = ordinary.candidate_lines(query, sources=catalog, texts=files, expected_commit=_HEAD)
    assert len(local) == 3 and _TARGET not in dict(local)
    rows = [
        dict(_row(_TARGET), lexical_rank=7) | first,
        dict(_row(_ORIGIN), lexical_rank=2, vector_rank=other),
    ]
    choice = await _choice(query, results=rows)
    before = deepcopy(choice)
    pair, lines = choice.inspect_preview(query, sources=catalog, texts=files, expected_commit=_HEAD)
    assert pair is None and not choice.shortlist and choice == before
    if keep:
        assert lines[:2] == local[:2] and lines[2][0] == _TARGET and 4 in lines[2][1]
        stale = files | {_TARGET: files[_TARGET].replace("round", "floor")}
        assert not choice.candidate_lines(
            query, sources=catalog, texts=stale, expected_commit=_HEAD
        )
    else:
        assert lines == local


@pytest.mark.parametrize(("compound", "third"), [(False, 0.8), (True, 0.6)])
async def test_vector_leader_cannot_split_a_tie_or_displace_a_compound_match(
    compound: bool, third: float
) -> None:
    local = _catalog(linked=False, text=_FILES | {"src/value.py": "def value(): return 1\n"})
    request = file_linked_preview.Assessment(
        _ACTIONS if compound else _COMPARE, local, {_TARGET: ""}
    )
    ranked = [
        Match(_ORIGIN, 1, 3),
        Match("src/value.py", 0.8, 2),
        Match("src/spare.py", third, 1),
        Match(_TARGET, 0.2, 1, {0: 0.2}),
    ]
    assert _compare(request, ranked, compound=compound, vector_head=_TARGET) == (ranked[:3], "")


@pytest.mark.parametrize(
    ("comment", "reserve"),
    [
        ("", False),
        (" # amount " + "x" * 125, True),
    ],
)
async def test_leading_vector_hit_does_not_empty_the_comparison(
    comment: str, reserve: bool
) -> None:
    query = "A parcel carries a handling charge. How does parcel weight affect the final amount?"
    path = "src/adjust_amount.py"
    body = "def tariff(value):\n    return round(value)" + comment + "\n"
    files = _FILES | {
        path: body,
        "src/price.py": "def price(parcel, amount):\n    return amount + parcel.handling_charge + parcel.weight\n",
        "src/estimate.py": "def estimate(parcel, amount):\n    return amount + parcel.handling_charge\n",
    }
    del files[_TARGET]
    index = _catalog(linked=False, text=files)
    row = dict(
        _row(_TARGET),
        path=path,
        end_line=2,
        lexical_rank=7,
        vector_rank=1,
        body="1\tdef tariff(value):\n",
    )
    choice = await _choice(query, results=[row, _row(_ORIGIN)])
    lines = choice.candidate_lines(query, sources=index, texts=files, expected_commit=_HEAD)
    assert len(lines) == 3
    if reserve:
        assert lines[2] == (path, (1,))
        stale = await _choice(
            query, results=[dict(row, body=row["body"].replace("value", "money")), _row(_ORIGIN)]
        )
        assert not stale.candidate_lines(query, sources=index, texts=files, expected_commit=_HEAD)
    else:
        assert path not in dict(lines)


async def test_compare_one_question_in_the_verified_catalog() -> None:
    choice = await _choice(_COMPARE)
    assert not choice.shortlist
    catalog = _catalog()
    before = deepcopy(choice)
    lines = choice.candidate_lines(_COMPARE, sources=catalog, texts=_FILES, expected_commit=_HEAD)
    assert {path for path, _ in lines} == {_ORIGIN, _TARGET}
    assert 4 in dict(lines)[_TARGET]
    for path, numbers in lines:
        assert numbers == tuple(sorted(set(numbers)))
        assert 1 <= len(numbers) <= 3
        assert sum(len(_FILES[path].splitlines()[n - 1].strip().encode()) for n in numbers) <= 124
    assert before == choice
    assert _COMPARE not in repr(choice)


@pytest.mark.parametrize(
    "source", ["", _FILES[_TARGET].replace("round", "floor"), "\ud800", "a" * 262145]
)
async def test_compare_rejects_changed_text_even_with_the_same_length(source: str) -> None:
    choice = await _choice(_COMPARE)
    texts = {**_FILES, _TARGET: source}
    assert not choice.candidate_lines(
        _COMPARE, sources=_catalog(), texts=texts, expected_commit=_HEAD
    )


@pytest.mark.parametrize(
    "query",
    [
        _QUERY,
        _COMPARE.replace("Where", "Skip collect.py. Where"),
        _COMPARE.replace("Where", "Give me a single file. Where"),
        "I need one file. " + _COMPARE,
        "I want a single path. " + _COMPARE,
        _COMPARE.replace("Where", "Only consider one path. Where"),
        _COMPARE[:-1] + " in a single file?",
        _COMPARE.replace("Where", "Inspect only the first file. Where"),
        _COMPARE.replace("round", "round in src/collect.py"),
        _COMPARE.replace("Where", "Show the documentation. Where"),
    ],
)
async def test_compare_skips_other_intents(query: str) -> None:
    choice = await _choice(query)
    assert not choice.candidate_lines(
        query, sources=_catalog(), texts=_FILES, expected_commit=_HEAD
    )


async def test_compare_checks_scope_before_requesting_any_text() -> None:
    choice = await _choice(_COMPARE)
    index = _catalog()

    class Unavailable(dict[str, str]):
        def __getitem__(self, path: str) -> str:
            raise AssertionError(path)

    texts = ChainMap(Unavailable(_FILES))
    for changed in (
        replace(choice, shortlist=(_ORIGIN,)),
        replace(choice, _namespace="other"),
        replace(choice, preview=None),
        await _choice(_COMPARE, org="elsewhere"),
    ):
        assert not changed.candidate_lines(
            _COMPARE, sources=index, texts=texts, expected_commit=_HEAD
        )
    assert not choice.candidate_lines(
        _COMPARE + "?", sources=index, texts=texts, expected_commit=_HEAD
    )
    assert not choice.candidate_lines(
        _COMPARE, sources=index, texts=texts, expected_commit="b" * 40
    )


async def test_reported_absence_is_distinct_from_a_request_exclusion() -> None:
    query = _COMPARE.replace("handling charge.", "handling charge and no label.")
    choice = await _choice(query)
    assert choice.candidate_lines(query, sources=_catalog(), texts=_FILES, expected_commit=_HEAD)
    skip = query.replace("and no label.", "but skip the second file.")
    blocked = await _choice(skip)
    assert not blocked.candidate_lines(
        skip, sources=_catalog(), texts=_FILES, expected_commit=_HEAD
    )


async def test_matching_passage_can_add_a_file_to_a_single_hit() -> None:
    query = "A parcel carries a handling charge. Which charge does the parcel round based on its weight and amount?"
    choice = await _choice(query, paths=(_TARGET,))
    result = choice.candidate_lines(query, sources=_catalog(), texts=_FILES, expected_commit=_HEAD)
    assert set(dict(result)) == {_ORIGIN, _TARGET}
    assert not choice.shortlist
    assert not choice.candidate_lines(
        query, sources=_catalog(), texts={_TARGET: _FILES[_TARGET]}, expected_commit=_HEAD
    )


async def test_compare_rejects_a_tie_at_the_last_display_slot() -> None:
    files = {
        **_FILES,
        "src/spare.py": "def spare():\n    return amount\n",
        "src/other.py": "def spare():\n    return amount\n",
    }
    choice = await _choice(_COMPARE)
    assert not choice.candidate_lines(
        _COMPARE, sources=_catalog(text=files), texts=files, expected_commit=_HEAD
    )


async def test_candidate_opening_must_agree_with_the_catalog_text() -> None:
    row = _row(_ORIGIN)
    body = row["body"]
    row["body"] = body.replace("parcel.handling_charge", "parcel.shipping_charge")
    assert row["body"] != body and len(row["body"]) == len(body)
    choice = await _choice(_COMPARE, results=[row, _row(_TARGET)])
    assert not choice.candidate_lines(
        _COMPARE, sources=_catalog(), texts=_FILES, expected_commit=_HEAD
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"as_of": {"status": "fresh", "commit": _HEAD, "org": "other"}},
        {"as_of": {"status": "fresh", "commit": _HEAD, "namespace": "other"}},
        {"results": [dict(_row(_ORIGIN), tier="overlay"), _row(_TARGET)]},
        {"ambiguous": True},
        {"has_more": True},
        {"next_cursor": "opaque"},
        {"abstain_code": "incomplete"},
    ],
)
async def test_uncertain_preview_cannot_expand_a_catalog(overrides: dict[str, Any]) -> None:
    class Blocked(dict[str, str]):
        def __getitem__(self, path: str) -> str:
            raise AssertionError(path)

    choice = await _choice(_COMPARE, **overrides)
    assert not choice.candidate_lines(
        _COMPARE, sources=_catalog(), texts=ChainMap(Blocked(_FILES)), expected_commit=_HEAD
    )
    linked = await _choice(_QUERY, **overrides)
    assert linked.linked_pair(_QUERY, sources=_catalog(), expected_commit=_HEAD) is None


async def test_catalog_and_text_can_share_the_same_uncommitted_change() -> None:
    edited = {**_FILES, _ORIGIN: _FILES[_ORIGIN].replace("handling_charge", "handling_amount")}
    catalog = _catalog().catalog.with_sources(edited, expected_commit=_HEAD)
    assert catalog
    choice = await _choice(_COMPARE)
    assert not choice.candidate_lines(
        _COMPARE, sources=catalog, texts=edited, expected_commit=_HEAD
    )


_TEST_QUERY = "A parcel has an extra handling charge. Where is that charge added if the parcel has a weight and a monetary amount?"


def _test_hit(path: str) -> dict[str, Any]:
    return dict(_row(_ORIGIN), path=path)


async def test_only_tests_in_the_preview_can_support_a_local_comparison() -> None:
    choice = await _choice(_TEST_QUERY, results=[_test_hit("tests/test_submit.py")])
    assert choice.shortlist == ()
    assert not choice.preview_lines(
        _TEST_QUERY, namespace="code-a", sources=_FILES, expected_commit=_HEAD
    )
    candidates = choice.candidate_lines(
        _TEST_QUERY, sources=_catalog(), texts=_FILES, expected_commit=_HEAD
    )
    assert choice.inspect_preview(
        _TEST_QUERY, sources=_catalog(), texts=_FILES, expected_commit=_HEAD
    ) == (None, candidates)
    assert candidates and candidates[0][0] == _ORIGIN
    assert all(p in _FILES for p, _ in candidates)
    assert not choice.shortlist


@pytest.mark.parametrize(
    "extra",
    [
        {"results": [_test_hit("tests/test_unknown.py")]},
        {"results": [_test_hit("tests/test_submit.rs")]},
        {"results": [_test_hit("tests/test_submit.py"), _test_hit("notes/run.md")]},
        {"results": [dict(_test_hit("tests/test_submit.py"), tier="overlay")]},
        {"results": [dict(_test_hit("tests/test_submit.py"), namespace="elsewhere")]},
        {"results": [_test_hit("tests/test_submit.py"), _test_hit("tests/repeat.js")]},
        {"results": [dict(_test_hit("tests/test_submit.py"), next="code.read")]},
        {"results": [_test_hit("tests/test_submit.py")], "truncated": True},
    ],
)
async def test_no_unverified_or_cross_language_test_hints(extra: dict[str, Any]) -> None:
    choice = await _choice(_TEST_QUERY, **extra)
    assert not choice.candidate_lines(
        _TEST_QUERY, sources=_catalog(), texts=_FILES, expected_commit=_HEAD
    )


async def test_repeated_stem_in_another_package_is_not_a_witness() -> None:
    files = {**_FILES, "other/submit.py": "def unrelated():\n    return 5\n"}
    choice = await _choice(_TEST_QUERY, results=[_test_hit("tests/test_submit.py")])
    assert not choice.candidate_lines(
        _TEST_QUERY, sources=_catalog(text=files), texts=files, expected_commit=_HEAD
    )


async def test_script_test_can_point_to_a_typed_implementation() -> None:
    files = {
        "src/submit.ts": (
            "function submit(parcel: Parcel) {\n"
            "  const charge = parcel.handlingCharge;\n"
            "  if (parcel.weight) return charge + parcel.weight;\n"
            "  return charge;\n}\n"
        ),
        "src/collect.ts": "function collect(amount: number) { return Math.round(amount); }\n",
        "src/spare.ts": "function spare() { return 42; }\n",
    }
    choice = await _choice(_TEST_QUERY, results=[_test_hit("__tests__/submit.js")])
    candidates = choice.candidate_lines(
        _TEST_QUERY, sources=_catalog(linked=False, text=files), texts=files, expected_commit=_HEAD
    )
    assert candidates and candidates[0][0] == "src/submit.ts"
    assert not choice.shortlist


@pytest.mark.parametrize(
    "extra",
    [
        {"src/other.py": "def unrelated():\n    return 7\n"},
        {"src/collect.ts": "function tariff(amount: number) { return Math.round(amount); }\n"},
    ],
)
async def test_ineligible_files_never_fill_or_block_the_last_slot(extra: dict[str, str]) -> None:
    choice = await _choice(_TEST_QUERY, results=[_test_hit("tests/test_submit.py")])
    candidates = choice.candidate_lines(
        _TEST_QUERY,
        sources=_catalog(text=_FILES | extra),
        texts=_FILES,
        expected_commit=_HEAD,
    )
    assert [p for p, _ in candidates] == [_ORIGIN, _TARGET]


_ACTIONS = (
    "A parcel charge changes when I enter a weight. How is the amount rounded, "
    "and where is the weight added to the charge?"
)


async def test_compare_two_actions_without_a_verified_pair() -> None:
    files = _FILES | {
        _ORIGIN: _FILES[_ORIGIN].replace("tariff(charge)", "charge"),
    }
    choice = await _choice(_ACTIONS, paths=(_TARGET,))
    local = _catalog(linked=False, text=files)
    assert not choice.linked_pair(_ACTIONS, sources=local, expected_commit=_HEAD)
    comparison = choice.candidate_lines(_ACTIONS, sources=local, texts=files, expected_commit=_HEAD)
    assert set(dict(comparison)) == {_ORIGIN, _TARGET}
    assert not choice.shortlist


async def test_a_sole_hit_that_already_leads_the_report_keeps_its_place() -> None:
    choice = await _choice(_ACTIONS, paths=(_ORIGIN,))
    local = _catalog(linked=False)
    assert not choice.candidate_lines(_ACTIONS, sources=local, texts=_FILES, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "query",
    [
        _ACTIONS[:-1] + " without any helper?",
        _ACTIONS.replace("where", "which files describe where"),
        _ACTIONS.replace("I enter", "I only inspect src/submit.py to enter"),
        _ACTIONS[:-1] + ", and which part checks the price?",
    ],
)
async def test_comparison_still_skips_restricted_or_unrelated_questions(query: str) -> None:
    choice = await _choice(query, paths=(_TARGET,))
    assert not choice.candidate_lines(
        query, sources=_catalog(linked=False), texts=_FILES, expected_commit=_HEAD
    )


async def test_a_literal_only_leader_leaves_room_for_code() -> None:
    files = {
        **_FILES,
        "src/events.py": 'def record():\n    return "Parcel weight handling charge"\n',
    }
    # Earlier search hits plus a quoted diagnostic use all three slots.
    preview = {_TARGET: "", "src/spare.py": ""}
    ranked = [
        Match("src/events.py", 1, 0, literals=4),
        Match(_ORIGIN, 0.94, 3),
        Match(_TARGET, 0.9, 2),
        Match("src/spare.py", 0.8, 1),
    ]
    local = _catalog(text=files)
    comparison, code_path = _compare(
        file_linked_preview.Assessment(_TEST_QUERY, local, preview), ranked, compound=False
    )
    assert code_path == _ORIGIN
    assert comparison[0].path == _ORIGIN
    assert comparison[0].local > 0
    assert len(comparison) == 3
    assert len({m.path for m in comparison}) == 3
    ranked[0] = Match("src/events.py", 1, 1, literals=3)
    assert _ORIGIN not in {
        m.path
        for m in _compare(
            file_linked_preview.Assessment(_TEST_QUERY, local, preview), ranked, compound=False
        )[0]
    }


@pytest.mark.parametrize("tail", ["where are expired discounts revoked?", "who cleans the ledger?"])
async def test_two_actions_need_evidence_for_each_question(tail: str) -> None:
    query = _ACTIONS.split(", and")[0] + ", and " + tail
    files = _FILES | {_ORIGIN: _FILES[_ORIGIN].replace("tariff(charge)", "charge")}
    choice = await _choice(query, paths=(_TARGET,))
    assert not choice.candidate_lines(
        query, sources=_catalog(linked=False, text=files), texts=files, expected_commit=_HEAD
    )


@pytest.mark.parametrize("alternative", ["src/aaa.py", "src/zzz.py"])
async def test_a_sole_preview_tied_for_the_lead_has_no_compound_comparison(
    alternative: str,
) -> None:
    query = _ACTIONS.replace("the amount rounded", "the handling charge calculated")
    src = _FILES[_ORIGIN].replace("tariff(charge)", "charge")
    files = _FILES | {_ORIGIN: src, alternative: src}
    choice = await _choice(query, paths=(_ORIGIN,))
    assert not choice.candidate_lines(
        query, sources=_catalog(linked=False, text=files), texts=files, expected_commit=_HEAD
    )


def _messages(message: str) -> dict[str, str]:
    return _FILES | {
        "src/errors.py": f'def log():\n    return "{_TEST_QUERY}"\n',
        "src/aaa.py": 'def info():\n    return "extra handling charge added weight and a monetary amount"\n',
        "src/bbb.py": f'def warn():\n    return "{message}"\n',
    }


async def test_reserving_a_code_match_must_not_split_a_tie() -> None:
    files = _messages("extra handling charge added weight and a monetary amount")
    choice = await _choice(_TEST_QUERY, paths=(_TARGET,))
    comparison = choice.candidate_lines(
        _TEST_QUERY, sources=_catalog(linked=False, text=files), texts=files, expected_commit=_HEAD
    )
    assert not comparison or {"src/aaa.py", "src/bbb.py"} <= set(dict(comparison))


@pytest.mark.parametrize("ranks", [{}, {"lexical_rank": 3, "vector_rank": 1}])
async def test_the_reserved_slot_must_show_the_code_even_when_a_comment_scores_higher(
    ranks: dict[str, int],
) -> None:
    files = _messages("A parcel has an extra handling charge and a weight and a monetary amount")
    files[_ORIGIN] = (
        "def total():\n"
        "    # parcel weight handling charge added amount\n"
        "    return parcel.weight + parcel.amount + parcel.handling_charge + order.shipping_and_insurance\n"
    )
    choice = await _choice(_TEST_QUERY, results=[_row(_TARGET) | ranks])
    comparison = choice.candidate_lines(
        _TEST_QUERY, sources=_catalog(linked=False, text=files), texts=files, expected_commit=_HEAD
    )
    assert dict(comparison)[_ORIGIN] == (3,)


@pytest.mark.parametrize("linked", [True, False])
async def test_a_report_detail_or_name_only_match_cannot_choose_between_callers(
    linked: bool,
) -> None:
    query = _QUERY.replace("a weight and a handling charge", "a handling charge").replace(
        "tariff calculation", "invoice calculation"
    )
    # Only the report mentions charge. The invoice spelling lacks an indexed call.
    helper = "charge_review" if linked else "invoice_review"
    field = "invoice_amount" if linked else "calculation_amount"
    files = {
        _ORIGIN: _FILES[_ORIGIN].replace(
            "    return tariff(charge)\n",
            "\n" * 24 + f"    factor = parcel.weight\n    return {helper}(charge)\n",
        ),
        _TARGET: (
            f"def {helper}(amount):\n"
            f"    {field} = round(amount)\n"
            f"    if {field} < 0:\n"
            "        return 0\n"
            f"    return round({field})\n"
        ),
        "src/spare.py": f"def history(charge):\n    return {helper}(charge)\n",
    }
    catalog = _catalog(text=files, linked=linked)
    choice = await _choice(query)
    assert choice.linked_pair(query, sources=catalog, expected_commit=_HEAD) is None


async def test_a_repeated_report_noun_alone_cannot_support_the_other_action() -> None:
    query = "A parcel has a weight and a handling charge. Where is the charge encrypted, and how does the tariff round the amount?"
    choice = await _choice(query, paths=(_TARGET,))
    assert choice.linked_pair(query, sources=_catalog(), expected_commit=_HEAD) is None


@pytest.mark.parametrize("adverb", ["how", "when"])
async def test_a_weaker_name_match_cannot_add_a_second_answer(adverb: str) -> None:
    query = _QUERY.replace("how does", f"{adverb} does")
    files = _FILES | {
        _ORIGIN: _FILES[_ORIGIN].replace(
            "    return tariff", "    charge += parcel.amount\n    return tariff"
        ),
        _TARGET: "def tariff(amount):\n    return amount + parcel.weight\n",
    }
    choice = await _choice(query)
    sources = _catalog(text=files, linked=False)
    assert choice.linked_pair(query, sources=sources, expected_commit=_HEAD) is None


async def test_one_inspection_ranks_the_question_and_each_action_once() -> None:
    files = {
        **_FILES,
        _ORIGIN: _FILES[_ORIGIN].replace("tariff(charge)", "charge"),
        "src/record.py": "def idle():\n    return history()\n",
    }
    local = _catalog(linked=False, text=files)
    assert local._passage_links
    choice = await _choice(_ACTIONS, paths=(_TARGET,))
    earlier = deepcopy(choice)
    ranking = file_passage_terms.ranked
    with patch.object(file_passage_terms, "ranked", wraps=ranking) as calls:
        pair, lines = choice.inspect_preview(
            _ACTIONS, sources=local, texts=files, expected_commit=_HEAD
        )
        assert pair is None and set(dict(lines)) == {_ORIGIN, _TARGET}
        assert calls.call_count == 3
        assert len({c.args[1] for c in calls.call_args_list}) == 3
        assert not choice.linked_pair(_ACTIONS, sources=local, expected_commit=_HEAD)
        assert calls.call_count == 6
        assert (
            choice.candidate_lines(_ACTIONS, sources=local, texts=files, expected_commit=_HEAD)
            == lines
        )
        assert calls.call_count == 9
    assert choice == earlier
    edited = files | {_ORIGIN: "def submit(parcel):\n    return 0\n"}
    assert choice.inspect_preview(_ACTIONS, sources=local, texts=edited, expected_commit=_HEAD) == (
        None,
        (),
    )


async def test_a_shared_inspection_still_requires_the_same_query_scope_and_revision() -> None:
    choice = await _choice()
    sources = _catalog()
    for question, local, commit in (
        (_ACTIONS, sources, _HEAD),
        (_QUERY, sources, "b" * 40),
        (_QUERY, replace(sources, catalog=replace(sources.catalog, namespace="code-b")), _HEAD),
        (_QUERY, replace(sources, catalog=replace(sources.catalog, org="elsewhere")), _HEAD),
    ):
        assert choice.inspect_preview(
            question, sources=local, texts=_FILES, expected_commit=commit
        ) == (None, ())
    only_tests = await _choice(_QUERY, results=[_test_hit("tests/test_submit.py")])
    assert only_tests.inspect_preview(
        _QUERY, sources=sources, texts=_FILES, expected_commit=_HEAD
    ) == (None, ())


@pytest.mark.parametrize(
    ("note", "supported"),
    [
        ('message = "invoice amount"', False),
        ("# invoice amount", False),
        ("amount = round(parcel.invoice)", True),
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("repeated", ["amount", "parcel amount", "handling charge"])
async def test_unrelated_call_cannot_borrow_a_distant_implementation(
    note: str, supported: bool, reverse: bool, repeated: str
) -> None:
    query = (
        "I see a handling charge when I submit a parcel. Where does checkout add the weight, "
        f"and how does the invoice calculation round the {repeated}?"
    )
    value = "amount + read_weight(parcel)" if supported else "read_weight(parcel)"
    files = {
        "src/client.py": (
            "def submit(parcel):\n"
            f"    {note}\n"
            "    if parcel.handling_charge:\n"
            f"        return {value}\n"
            "    return 0\n"
        ),
        _TARGET: (
            "def read_weight(parcel):\n"
            "    if parcel.handling_charge is None:\n"
            "        return 0\n"
            "    return parcel.weight\n" + "\n" * 24 + "def checkout(parcel):\n"
            "    amount = parcel.handling_charge + read_weight(parcel)\n"
            "    return round(amount)\n"
        ),
        "src/spare.py": _FILES["src/spare.py"],
    }
    catalog = replace(_calls(files), org="org", namespace="code-a")
    sources = catalog.with_sources(files, expected_commit=_HEAD)
    results = []
    for path in (_TARGET, "src/client.py") if reverse else ("src/client.py", _TARGET):
        lines = files[path].splitlines()[:3]
        body = "".join(f"{i}\t{s}\n" for i, s in enumerate(lines, 1))
        results.append({**_row(_TARGET), "path": path, "body": body, "end_line": len(lines)})
    choice = await _choice(query, results=results)
    assert sources and sources._passage_links
    assert not choice.shortlist
    expected = LinkedPair("src/client.py", _TARGET, "indexed_call") if supported else None
    assert choice.linked_pair(query, sources=sources, expected_commit=_HEAD) == expected
    assert (
        choice.inspect_preview(query, sources=sources, texts=files, expected_commit=_HEAD)[0]
        == expected
    )
