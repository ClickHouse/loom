"""What holds a code-index entry for the pass without failing it, its watermark unmoved: a
held model call (`customer.HOLDS`), or a held file-row write (`FileRowsHeld`): the insert
of a row of a file a compiler tier owns whose file-rows fence is held, or one the fence
admitted that failed as a later one may not (a deadline, no answer from ClickHouse, a
server state that clears)."""

from __future__ import annotations

from server.code.store.index.base import FileRowsHeld
from server.llm import customer

INGEST_HOLDS: tuple[type[Exception], ...] = (*customer.HOLDS, FileRowsHeld)
