"""Wire models of `memory.delete_unreadable`: the delete, by its id, of a memory that reads
for nobody, by a person the worklist lists it to (docs/architecture/labels.md, "When items
leave")."""

from __future__ import annotations

from pydantic import BaseModel, Field

from server.memory.api.models_declassify import NamespaceName


class MemoryDeleteUnreadableInput(BaseModel):
    """Delete a memory that reads for nobody, by its id, without reading its content.
    The memory's person deletes one kept for them whose label carries an item that left
    Loom; an admin of the namespace deletes such a labelled memory, such a memory kept for
    a writer identity, or any memory kept for a person who left. The worklist lists them
    (`label_item_gone`, `kept_person_inactive`). Any other id is answered as a missing
    memory."""

    org: str = Field(..., description="The org.")
    namespace: NamespaceName = Field(
        ...,
        description="The namespace the worklist listed the memory in: its target, or the "
        "personal collection it was kept in.",
    )
    memory_id: str = Field(..., min_length=1, max_length=64, description="The memory.")


class MemoryDeleteUnreadableOutput(BaseModel):
    deleted: bool = Field(
        ...,
        description="True when the memory was deleted; false, with nothing changed, for a "
        "memory that is not there or that you may not delete.",
    )


__all__ = ["MemoryDeleteUnreadableInput", "MemoryDeleteUnreadableOutput"]
