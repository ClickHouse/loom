"""An indexed failure and its partial value must survive the same item loop."""

from dataclasses import replace
from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_validators import _FILES, _SHA, _catalog

_SOURCE = """class PacketBatch:
    def decode(self, packets):
        values = []
        issues = {}
        for offset, packet in enumerate(packets):
            try:
                values.append(self.child.decode(packet))
            except BadPacket as failure:
                if failure.partial is not None:
                    values.append(failure.partial)
                issues[offset] = failure.details
        if issues:
            raise BadPacket(issues, partial=values)
        return values
"""
_REPORT = (
    "When decoding a PacketBatch, multiple items fail. "
    "Explain how the loop maps each failure to its input position "
    "while keeping partial results from the child decoder."
)
_DIRECT = "How does PacketBatch record errors by index and preserve partial values?"


def _check(
    expected=(),
    *,
    source=_SOURCE,
    question=_REPORT,
    other="class Header: pass\n",
    reads=None,
    stale="",
):
    catalog, files = _catalog(other, source, mode="absent")
    if stale:
        (row,) = catalog._owners[stale]
        before = replace(row, end=row.end - 1)
        catalog = replace(catalog, _owners={**catalog._owners, stale: (before,)})
    assert not catalog.shortlist(question, expected_commit=_SHA)
    read = Mock(return_value=files)
    for client in (
        catalog.with_sources(files, expected_commit=_SHA),
        catalog.defer_sources(read, expected_commit=_SHA),
    ):
        assert client
        assert not client.shortlist(question, expected_commit="a" * 40)
        assert client.shortlist(question, expected_commit=_SHA) == expected
    if reads is not None:
        assert read.call_count == reads


def test_item_errors_and_partial_results_reach_the_aggregate_exception():
    _check((_FILES[1],), reads=1)
    _check((_FILES[1],), question=_DIRECT, reads=1)
    _check(
        (_FILES[1],),
        source=_SOURCE.replace("failure.details", "failure"),
        question="Some entries fail while decoding PacketBatch. Where does it retain partial data and link each exception to its original input index?",
    )


_CAST = """import typing

class Parcel:
    def _deserialize(self, parts, **options):
        if not is_sequence(parts):
            raise Invalid()
        failures = {}
        kept = []
        for pos, part in enumerate(parts):
            try:
                kept.append(self.component.deserialize(part, **options))
            except Invalid as exc:
                failures.update({pos: exc.reason})
                if exc.recovered is not None:
                    kept.append(typing.cast("Item", exc.recovered))
        if failures:
            raise Invalid(failures, recovered=kept)
        return kept
"""
_LOAD = (
    "While loading a Parcel, some entries fail. "
    "Show me how the loop links errors to their original indices "
    "while retaining any partial data returned by the nested field."
)


def test_dictionary_update_and_a_type_cast_preserve_both_values():
    _check((_FILES[1],), source=_CAST, question=_LOAD, reads=1)
    for old, new in (
        ("typing.cast", "convert"),
        ("import typing", "import other as typing"),
        ("pos: exc.reason", "pos + 1: exc.reason"),
        ("pos: exc.reason", "pos: other.reason"),
    ):
        assert old in _CAST
        _check(source=_CAST.replace(old, new), question=_LOAD)


@pytest.mark.parametrize(
    "old,new",
    [
        ("enumerate(packets)", "enumerate(packets, 1)"),
        ("enumerate(packets)", "enumerate(reversed(packets))"),
        ("self.child.decode(packet)", "self.child.decode(packets)"),
        ("self.child", "self.parent"),
        ("self.child", "self.parent_item"),
        ("self.child", "self.ownerItem"),
        ("partial", "partial_count"),
        ("partial", "partial2"),
        ("failure.details", "failure.error_count"),
        ("failure.details", "failure.errorId"),
        ("self.child.decode(packet)", "self.child.encode(packet)"),
        ("issues[offset]", "issues[packet]"),
        ("issues[offset]", "issues[offset + 1]"),
        ("failure.details", "other.details"),
        ("failure.details", "failure.partial"),
        ("failure.partial is not None", "failure.partial is None"),
        ("failure.partial is not None", "failure.partial"),
        ("failure.partial is not None", "other.partial is not None"),
        ("values.append(failure.partial)", "values.append(failure.details)"),
        ("values.append(failure.partial)", "other.append(failure.partial)"),
        ("issues = {}", "issues = {}\n        return values"),
        ("if issues:", "if not issues:"),
        ("BadPacket(issues", "BadPacket({}"),
        ("partial=values", "partial=[]"),
        ("partial=values", "context=values"),
        ("return values", "return []"),
        ("def decode", "@wrap\n    def decode"),
        ("class PacketBatch", "enumerate = reorder\nclass PacketBatch"),
    ],
)
def test_inconsistent_or_unreachable_data_flow_abstains(old, new):
    _check(source=_SOURCE.replace(old, new), other=_SOURCE.replace("PacketBatch", "Header"))


@pytest.mark.parametrize(
    "old,new",
    [
        ("decoding", "encoding"),
        ("decoding", "parsing"),
        ("PacketBatch", "Header"),
        ("PacketBatch", "Unknown"),
        ("items fail", "items never fail"),
        ("input position", "output position"),
        ("keeping", "discarding"),
        ("partial results", "complete results"),
        ("child decoder", "parent decoder"),
        ("child decoder.", "child decoder. Where is it called?"),
    ],
)
def test_a_conflicting_claim_cannot_select_the_only_loop(old, new):
    _check(question=_REPORT.replace(old, new))


def test_duplicate_or_replaced_declarations_do_not_choose_a_loop():
    _check(other=_SOURCE, reads=0)
    _check(stale="PacketBatch")
    _check(stale="decode")
    _check(source=_SOURCE + "\nPacketBatch.decode = replacement\n")
    _check(source=_SOURCE + "\nPacketBatch = Header\n")
    _check(
        source=_SOURCE + _SOURCE[_SOURCE.index("    def") :].replace("decode", "parse"),
        question=_DIRECT,
    )


@pytest.mark.parametrize(
    "question",
    [
        _DIRECT.replace("by index", "by output index"),
        _DIRECT.replace("preserve", "discard"),
        _DIRECT.replace("PacketBatch", "Unknown"),
        _DIRECT.replace("record", "never record"),
        _DIRECT.replace("record", "ignore"),
        _DIRECT.replace("preserve", "drop"),
        _DIRECT.replace("preserve", "skip"),
    ],
)
def test_a_comment_cannot_supply_a_false_premise(question):
    _check(question=question, source=_SOURCE + "# " + question + "\n", reads=0)


@pytest.mark.parametrize(
    "old,new",
    [
        ("exc.reason", "exc.timestamp"),
        ("recovered", "trace_id"),
        ("is_sequence(parts)", "reorder(parts)"),
        ("is_sequence(parts)", "(parts.reverse() or checks).is_sequence(parts)"),
        ("is_sequence(parts)", "checks.reset(parts).is_sequence(parts)"),
        ('"Item"', "failures.clear()"),
        ("import typing", "import typing\ntyping.cast = convert"),
    ],
)
def test_incidental_metadata_and_mutating_calls_do_not_count(old, new):
    assert old in _CAST
    _check(question=_LOAD, source=_CAST.replace(old, new))


def test_role_names_can_include_relevant_qualifiers():
    source = (
        _SOURCE.replace("self.child", "self.item_decoder")
        .replace("failure.details", "failure.errorMessages")
        .replace("partial", "recovered_values")
    )
    _check((_FILES[1],), source=source)


def test_an_error_position_in_a_log_is_not_an_indexed_collection():
    source = """class PacketBatch:
    def parse(self, parser, partial_results):
        parser.log_error_position(partial_results)
"""
    _check(
        (_FILES[1],),
        source=source,
        reads=1,
        question="Where does the parser log the error position for partial results?",
    )
