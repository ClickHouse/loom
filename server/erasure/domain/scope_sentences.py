"""The fixed words of a person (speaker) erasure: the same bytes on every preview and
receipt, on the dashboard, the CLI and `loom call`, whatever the person holds or whoever
reads them. Pure.
"""

from __future__ import annotations

from typing import Final, Literal

# The requester's kind of view, which decides what the erasure covers.
View = Literal["namespace_admin", "org_admin", "platform_admin"]

# The receipts and ledger rows no person erasure erases, which every view's words end with.
SCOPE_TAIL: Final = (
    " Read receipts and ledger rows naming a Loom user id, in every namespace, are erased by"
    " a user erasure, not by this erasure; where none runs, and for those naming anyone else"
    " in namespaces the preview did not search, the receipts leave when the receipt"
    " retention expires and the ledger rows with the ledger's retention, never while it is"
    " 0, as it is by default."
)

SCOPE_SENTENCES: Final[dict[View, str]] = {
    "namespace_admin": (
        "This erasure covers the namespaces its preview searched among those this admin"
        " administers; the person's items and the copies of their words in any other"
        " namespace are erased only by a preview and confirmation of an admin of that"
        " namespace or of an org-wide admin." + SCOPE_TAIL
    ),
    "org_admin": (
        "This erasure covers the namespaces its preview searched in this org-wide admin's"
        " view, which leaves out the restricted namespaces without this admin's direct admin"
        " grant and literal claim and the collections without an admin grant in their tree;"
        " the person's items there are erased only by an admin who holds them." + SCOPE_TAIL
    ),
    "platform_admin": (
        "This erasure covers the namespaces its preview searched in this platform admin's"
        " view, which leaves out the restricted namespaces other than repositories without"
        " this admin's direct admin grant and literal claim; the person's items there are"
        " erased only by an admin who holds them." + SCOPE_TAIL
    ),
}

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

# On every person receipt and export, in the same bytes whatever the person holds and
# whether or not the person is a Loom user: what only a user erasure erases.
USER_ERASURE_SENTENCE: Final = (
    "A user erasure (an org-wide admin's `erasure.request` with the `user_id` scope) erases"
    " everything Loom files under the user's id, the memories, documents and agent"
    " conversations they wrote in every namespace, their personal collection, the requests"
    " they filed and the read receipts and ledger rows naming them included, and revokes"
    " their grants and group memberships, removing the access those gave (a person the"
    " identity provider still provisions, or a grant to everyone, is admitted again)."
)
# On every person export, after its view's words, whether or not such copies exist: the
# copies of the person's words the requester's view leaves out.
EXPORT_OUTSIDE_SENTENCE: Final = (
    "Copies of the person's quoted words in namespaces outside this requester's view are"
    " only counted on the preview, are erased by an org-wide confirmation or by the"
    " confirmation of a later preview by an admin of their namespace, and are not in this"
    " export."
)

__all__ = [
    "ADDED_NAMESPACES_LABEL",
    "DERIVED_LINE",
    "EXPORT_OUTSIDE_SENTENCE",
    "HELD_SENTENCE",
    "OUTSIDE_LINE",
    "SCOPE_SENTENCES",
    "SCOPE_TAIL",
    "USER_ERASURE_SENTENCE",
    "View",
]
