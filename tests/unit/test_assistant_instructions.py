"""The built-in assistant's instruction text names the rules its answers must keep."""

from __future__ import annotations

from server.assistant.domain.instructions import (
    INSTRUCTIONS,
    INSTRUCTIONS_WITHOUT_SQL,
    SQL_INSTRUCTION,
)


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
