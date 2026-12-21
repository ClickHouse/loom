"""The fixed words a person erasure's receipt carries: what it leaves inside a unit
another author is credited with. Every receipt carries the same bytes, whatever the
person holds and whether the person is a Loom user, so the words tell nobody what the
person holds. Pure: no I/O.
"""

from __future__ import annotations

from typing import Final

# A unit is what the source credits to one author: a message, a comment, a wiki block. The
# code host and the tracker keep no editor of a comment, so another author's comment the
# person edited is not found.
UNATTRIBUTED_CLAUSE: Final = (
    "The person's words inside a message, comment or block that the source attributes to"
    " another author are not erased; for code-host and tracker items, edits by others not"
    " checked."
)

__all__ = ["UNATTRIBUTED_CLAUSE"]
