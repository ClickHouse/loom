"""The fixed words of a person (speaker) erasure: the same bytes on every preview and
receipt, on the dashboard, the CLI and `loom call`, whatever the person holds or whoever
reads them. Pure.
"""

from __future__ import annotations

from typing import Final

# On every preview and every receipt: how the erasure decides a derived document, memory
# or shadow row, and what it does to a kept one's earlier versions.
DERIVED_LINE: Final = (
    "A derived record is judged against the person's words in the items it records as its "
    "sources, never against their other items or a left-out one: it is erased with every "
    "version while its current text quotes them, or names them when names are included. "
    "The confirmation also scrubs the earlier versions of kept derived records that quote "
    "the person, or that name them when names are included."
)
# On every receipt: what a legal hold keeps of the derived documents, whether the person
# had any there or not.
HELD_SENTENCE: Final = (
    "Derived documents under a legal hold, erased or kept, are cleared of the person's words "
    "when the hold is released; this receipt's residue census does not cover them until then."
)
# On every preview and every person receipt, beside a count of copies left outside an
# erasure's reach: who erases them later. A namespace admin's confirmation leaves the
# copies in other namespaces and records them, so a later preview finds them.
OUTSIDE_LINE: Final = (
    "An org-wide admin's confirmation erases these; otherwise they stay until a later "
    "preview by an admin of their namespace or an org-wide admin."
)

__all__ = ["DERIVED_LINE", "HELD_SENTENCE", "OUTSIDE_LINE"]
