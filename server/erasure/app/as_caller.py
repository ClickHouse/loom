"""The erasure receipts another plane reads as the current caller: `erasure.list` pages and
`erasure.status` answers, each authorized as its op authorizes it, and the field names of
the status answer and of its nested rows, for a reader that keeps only named fields. Also
the namespaces an org holds rows in, as an org deletion finds them, for a reader that keeps
those the caller's org-wide scope admits."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Final

from pydantic import BaseModel

from server.erasure.api.erasure import (
    ErasureListInput,
    ErasureStatusInput,
    ErasureStatusOutput,
    MemoriesWrittenLeft,
    SourceWithoutReader,
    WaitingOnHold,
)
from server.erasure.store.org_deletions import org_namespaces

# The status answer's fields, and those of each nested list of rows by its field name.
STATUS_FIELDS: Final = frozenset(ErasureStatusOutput.model_fields)
_NESTED: Final[dict[str, type[BaseModel]]] = {
    "sources_without_reader": SourceWithoutReader,
    "memories_written_left": MemoriesWrittenLeft,
    "waiting_on_holds": WaitingOnHold,
}
NESTED_FIELDS: Final[dict[str, frozenset[str]]] = {
    name: frozenset(model.model_fields) for name, model in _NESTED.items()
}
# The status answer's maps of a table or store to a count of rows.
COUNT_MAPS: Final = frozenset({"residue", "census"})


async def requested_page(
    org: str, *, cursor: str | None, limit: int
) -> tuple[list[tuple[str, datetime]], str | None]:
    """One `erasure.list` page of the org as the caller reads it, newest first: each
    erasure's id and request time, and the cursor of the next page (None after the last)."""
    # Imported here: the handlers' module imports the knowledge plane, which imports
    # erasure modules back while it loads.
    from server.erasure.app.handlers import handle_erasure_list

    out = await handle_erasure_list(ErasureListInput(org=org, limit=limit, cursor=cursor))
    return [(r.erasure_id, r.requested_at) for r in out.rows], out.next_cursor


async def status(erasure_id: str) -> dict[str, Any] | None:
    """`erasure.status` of one erasure as the caller reads it, as its JSON answer; None
    when it is not found or not readable to the caller (the two look alike)."""
    from server.erasure.app.handlers import handle_erasure_status

    out = await handle_erasure_status(ErasureStatusInput(erasure_id=erasure_id))
    return out.model_dump(mode="json") if out.found else None


__all__ = [
    "COUNT_MAPS",
    "NESTED_FIELDS",
    "STATUS_FIELDS",
    "org_namespaces",
    "requested_page",
    "status",
]
