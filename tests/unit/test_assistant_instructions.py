"""The built-in assistant's instruction text names the rules its answers must keep."""

from __future__ import annotations

from server.assistant.domain.instructions import INSTRUCTIONS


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
