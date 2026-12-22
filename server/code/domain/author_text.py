"""The columns of the code plane's tables that hold an author's words. A person
erasure's keep-out empties them when a later sync writes the person's row, and the
erasure strips them from the rows already stored: one list, so neither keeps a column the
other empties. Pure: no I/O.
"""

from __future__ import annotations

from typing import Final

# Each table and its text columns: a change's title, description excerpt and the words
# indexed from them, a review comment's body, an issue's title, and a decision read's copy
# of a change's title, description and the blocks it claims.
TEXT_COLUMNS: Final[dict[str, tuple[str, ...]]] = {
    "code_gh_items": ("title",),
    "code_pr_decision_reads": ("title", "body", "block_claims"),
    "code_pr_history": ("title", "body_excerpt", "lexemes"),
    "code_pr_reviews": ("body",),
}

__all__ = ["TEXT_COLUMNS"]
