"""The fields of a `knowledge.get` an entity address refuses: those of a read of a
document's text, its past, its drafts, its turns or its hidden text, which an entity
record has none of (docs/features/knowledge.md#reading-an-entity). Pure: no I/O."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from server.core.errors import ValidationError

ENTITY_REFUSED: Final = (
    "lines",
    "chars",
    "revision",
    "known_as_of",
    "include_superseded",
    "include_turns",
    "turns_cursor",
    "draft",
    "draft_id",
    "include_hidden",
    "explain",
)
# Those an item of a call of several names itself; the call's own are meant for its
# documents.
ITEM_REFUSED: Final = ("lines", "chars")


def refuse_document_fields(read: object, names: Sequence[str] = ENTITY_REFUSED) -> None:
    """ValidationError 422 `entity_option` naming each field of `names` that `read`, a
    `knowledge.get` of an entity address, sends."""
    if sent := [name for name in names if getattr(read, name) not in (None, False)]:
        raise ValidationError(
            f"an entity address has no text or revisions; send {', '.join(sent)} on a "
            "document address",
            reason="entity_option",
            fields=sent,
        )
