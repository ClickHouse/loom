"""The built-in assistant's instruction text names the rules its answers must keep."""

from __future__ import annotations

from server.assistant.domain.instructions import INSTRUCTIONS
from server.assistant.domain.quotes import QUOTE_MAX_CHARS, QUOTE_MIN_CHARS


def test_the_instruction_says_to_state_each_definition_of_a_disputed_name() -> None:
    text = " ".join(INSTRUCTIONS.split())
    assert (
        "When a memory result's use_guidance holds definition_dispute, state each definition "
        "of the name with the team, product or period it applies to, prefer none, and say "
        "they disagree unless dispute is none; a later date does not make one definition "
        "replace another." in text
    )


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
