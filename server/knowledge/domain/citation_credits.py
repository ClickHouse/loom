"""Citation credits: the items a citing call cited and checked, credited to its run.

One credit is one item (a document or a memory) that a call cited and a check stood
behind: a quote an assistant answer carried that its reads verified (`quote_verified`),
a `found` answer of `knowledge.citations.check` (`citation_check`), or a person's
`correct` or `partly_correct` label on an answer (`person_label`). A credit holds
identifiers and versions, never text (docs/architecture/read-receipts.md, "Citation
credits"). Pure: the store builds the rows, the app layer decides who cited.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final, Literal, get_args

Basis = Literal["quote_verified", "citation_check", "person_label"]
CreditKind = Literal["document", "memory"]
# The kinds of item a credit can name: a run served other kinds too, which none credits.
CREDIT_KINDS: Final[tuple[CreditKind, ...]] = get_args(CreditKind)

# The op each basis is written by: a count of credits by basis is a count by op.
BASIS_OPERATION: Final[Mapping[Basis, str]] = {
    "quote_verified": "assistant.ask",
    "citation_check": "knowledge.citations.check",
    "person_label": "assistant.feedback.submit",
}


@dataclass(frozen=True, slots=True)
class CreditItem:
    """One cited item: where it is, the version cited and the chunk."""

    kind: CreditKind
    namespace: str
    item_key: str  # the document's source URI, or the memory key
    version: int  # the cited revision or memory version; 0 is unknown and takes no credit
    doc_version: int = 0  # the stored version of the document row a check compared; 0 none
    chunk_idx: int = -1  # -1 for a whole item or a memory


def distinct(items: Iterable[CreditItem]) -> list[CreditItem]:
    """One item per (kind, namespace, item_key), the first seen kept, in order. An item of
    an unknown version takes no credit: nothing says which revision was cited."""
    kept: dict[tuple[str, str, str], CreditItem] = {}
    for item in items:
        if item.version > 0:
            kept.setdefault((item.kind, item.namespace, item.item_key), item)
    return list(kept.values())
