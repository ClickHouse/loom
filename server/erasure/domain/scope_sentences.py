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

# On every person receipt, beside the namespaces an erasure reached only to erase rows its
# requester added from the identifier search: what it did not do there.
ADDED_NAMESPACES_LABEL: Final = (
    "reached only for the rows added here and the derived records quoting the person: the "
    "person's other items here, and the read receipts and ledger rows naming them by an "
    "identifier that is not a Loom user id, are erased, and their later turns kept out, only "
    "by a confirmation whose preview searched this namespace, which no preview does where "
    "the namespace holds no document of a kind it searches; a user erasure, never a person "
    "erasure, erases the read receipts and ledger rows naming a Loom user id; where none "
    "does, the receipts leave when the receipt retention expires and the ledger rows with "
    "the ledger's retention, never while it is 0, as it is by default"
)

__all__ = ["ADDED_NAMESPACES_LABEL", "DERIVED_LINE", "HELD_SENTENCE", "OUTSIDE_LINE"]
