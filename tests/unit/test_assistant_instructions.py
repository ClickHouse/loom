"""The built-in assistant's instruction text names the rules its answers must keep."""

from __future__ import annotations

import re

from server.assistant.domain import corpus
from server.assistant.domain.instructions import (
    INSTRUCTIONS,
    INSTRUCTIONS_WITHOUT_SQL,
    SQL_INSTRUCTION,
    corpus_block,
)
from server.assistant.domain.quotes import QUOTE_MAX_CHARS, QUOTE_MIN_CHARS
from server.operations.registry import OPERATIONS_BY_NAME


def test_the_instruction_says_to_state_each_definition_of_a_disputed_name() -> None:
    text = " ".join(INSTRUCTIONS.split())
    assert (
        "When a memory result's use_guidance holds definition_dispute, state each definition "
        "of the name with the team, product or period it applies to, prefer none, and say "
        "they disagree unless dispute is none; a later date does not make one definition "
        "replace another." in text
    )


def test_the_sql_instruction_says_to_cite_the_statement_the_result_returns() -> None:
    text = " ".join(SQL_INSTRUCTION.split())
    assert "cite the statement its result returns, comment lines included" in text
    assert "or the SQL you sent when it returns none" in text
    assert SQL_INSTRUCTION in INSTRUCTIONS and SQL_INSTRUCTION not in INSTRUCTIONS_WITHOUT_SQL


def test_the_corpus_block_names_only_corpus_tools_and_the_identifier_rule() -> None:
    names = {op: OPERATIONS_BY_NAME[op].mcp_tool_name for op in ("search.query", "knowledge.get")}
    text = " ".join(corpus_block(names).split())
    offered = {OPERATIONS_BY_NAME[op].mcp_tool_name for op in corpus.ROSTER}
    named = set(re.findall(r"\bloom_[a-z_]+\b", text))
    assert named == {"loom_search", "loom_fetch"} and named <= offered
    assert "with contains set to it and contains_whole true" in text
    assert "never cite a hit whose only match is a longer identifier that contains it" in text
    assert "while a read returns complete false, read again with its next arguments" in text


def test_the_instruction_says_to_cite_live_rows_with_their_marker() -> None:
    text = " ".join(INSTRUCTIONS.split())
    assert "Cite a live operation's rows with the cite marker its result gives, as written." in text


def test_the_instruction_says_how_a_citation_carries_a_quote() -> None:
    text = " ".join(INSTRUCTIONS.split())
    assert (
        'A doc, memory or live citation may end with | "<exact words>" before its closing '
        "bracket, after any revision: words copied from a result you read, "
        f"{QUOTE_MIN_CHARS} to {QUOTE_MAX_CHARS} characters, without double quotes or square "
        "brackets, as in "
        '[doc:<source_uri> § <section> | "<quote>"].' in text
    )
