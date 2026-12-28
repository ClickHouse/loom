"""ascii_lower folds ASCII letters alone, as ClickHouse's and Postgres's "C" lower() do."""

from __future__ import annotations

from server.core.ascii_case import ascii_lower


def test_ascii_letters_are_lowered_and_every_other_character_is_kept() -> None:
    assert ascii_lower("ÉCOLE Ab@Example.COM") == "École ab@example.com"
    assert ascii_lower("ΣΊΣΥΦΟΣ İ") == "ΣΊΣΥΦΟΣ İ"
    assert ascii_lower("") == ""
