"""The extraction reply's second key (`FactsAndCorrections`) and the merge of a window's
segments. CH-free."""

from __future__ import annotations

import json

import pytest

from server.llm.client import LLMResult
from server.memory.app.extract.corrections_parse import FactsAndCorrections
from server.memory.app.extract.models import ExtractionError, ExtractionResult
from server.memory.app.extract.parse import _parse_fact_list
from server.memory.domain import user_corrections as uc
from server.memory.domain.extracted_facts import _merge_extractions

FACT = {"key": "package_manager", "value": "The repo uses pnpm."}
ITEM = {"turn": 1, "subject": "package_manager", "claim": "npm", "instruction": "Use pnpm."}


def _reply(**payload: object) -> str:
    return json.dumps(payload)


def test_parse_reads_both_keys() -> None:
    parse = FactsAndCorrections()
    facts = parse("```json\n" + _reply(facts=[FACT, "junk"], user_corrections=[ITEM]) + "\n```")
    assert [f.memory_key for f in facts] == ["package_manager"]
    assert parse.user_corrections == [ITEM]
    assert parse.discards  # the non-dict fact, as `_parse_fact_list` counts it
    assert [f.memory_key for f in _parse_fact_list(_reply(facts=[FACT]))] == ["package_manager"]


@pytest.mark.parametrize(
    "reply",
    [_reply(facts=[FACT]), _reply(facts=[FACT], user_corrections={"turn": 1}), "{}"],
)
def test_missing_key_is_none(reply: str) -> None:
    parse = FactsAndCorrections()
    parse(reply)
    assert parse.user_corrections is None


def test_empty_list_is_examined() -> None:
    parse = FactsAndCorrections()
    assert parse(_reply(facts=[], user_corrections=[])) == []
    assert parse.user_corrections == []


def test_items_capped_and_non_dicts_dropped() -> None:
    parse = FactsAndCorrections()
    parse(_reply(facts=[], user_corrections=["x", 3, *[ITEM] * (uc.MAX_ITEMS + 5)]))
    assert parse.user_corrections == [ITEM] * uc.MAX_ITEMS


def test_retry_takes_the_first_reply_that_carries_the_list() -> None:
    parse = FactsAndCorrections()
    with pytest.raises(ExtractionError):
        parse('{"facts": [ {"key": "a", "value"')  # cut off: retried
    assert parse.user_corrections is None
    # A reply whose facts are no list raises before its corrections are read.
    with pytest.raises(ExtractionError):
        parse(_reply(facts="none", user_corrections=[ITEM]))
    assert parse.user_corrections is None
    parse(_reply(facts=[FACT], user_corrections=[ITEM]))
    # A later call (the zero-fact retry, the coverage sweep) keeps the first list.
    parse(_reply(facts=[], user_corrections=[]))
    assert parse.user_corrections == [ITEM]
    assert parse.discards == []


def _result(items: list[dict[str, object]] | None) -> ExtractionResult:
    llm = LLMResult(text="", tokens_in=1, tokens_out=1, provider="p", model="m")
    return ExtractionResult(facts=[], llm_result=llm, user_corrections=items)


def test_merge_moves_turns_to_the_window() -> None:
    merged = _merge_extractions([(6, _result([ITEM])), (0, _result([{**ITEM, "turn": 3}]))])
    assert [i["turn"] for i in merged.user_corrections] == [3, 7]


def test_merge_none_if_any_segment_none() -> None:
    merged = _merge_extractions([(0, _result([ITEM])), (4, _result(None)), (8, _result([]))])
    assert merged.user_corrections is None
    # One segment: the reply's own list, unshifted.
    assert _merge_extractions([(0, _result([ITEM]))]).user_corrections == [ITEM]
