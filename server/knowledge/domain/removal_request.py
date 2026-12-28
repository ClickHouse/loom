"""Who asked for a removal: the requester a privacy removal records beside its reason
(docs/architecture/source-governance.md). Pure: no I/O.

A requester is an email address or a Loom principal, never free text, so a user erasure
finds every row that names the user and blanks it."""

from __future__ import annotations

import re
from typing import Final

from server.core.errors import BadConfigError

MAX_REQUESTER: Final = 320  # not a setting: the wire contract, an address's longest form
# The refusal of any other requester; it quotes none of the text it refuses.
REQUESTER_REFUSED: Final = "a requester is an email address or a Loom principal (user:<id>)"
_EMAIL = re.compile(r"[^@\s]{1,64}@[^@\s.]{1,63}(\.[^@\s.]{1,63})+")
_PRINCIPAL = re.compile(r"(human|process|user):\S{1,256}", re.IGNORECASE)


def requester_of(given: str, caller: str) -> str:
    """The requester to store: `given` stripped, an email address or a principal (`human:`,
    `process:`, `user:`), else `caller` when `given` is empty; case-folded, as a user
    erasure spells the user (`steps_ledgers.requester_forms`). Any other text is refused
    with the 422 every op that records a requester answers, BadConfigError with reason
    `requester_invalid`, so a client branches on one code."""
    text = given.strip()
    if not text:
        return caller.casefold()
    if len(text) <= MAX_REQUESTER and (_EMAIL.fullmatch(text) or _PRINCIPAL.fullmatch(text)):
        return text.casefold()
    raise BadConfigError(REQUESTER_REFUSED, reason="requester_invalid")


def names_an_address(requester: str) -> bool:
    """Whether a stored requester (`requester_of`) is an email address, not a principal."""
    return bool(_EMAIL.fullmatch(requester))
