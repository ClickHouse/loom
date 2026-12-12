"""What holds a code-index entry for the pass without failing it, its watermark unmoved: a
held model call (`customer.HOLDS`), or a held Go-row write (`GoRowsHeld`): a Go file row's
insert whose Go-rows fence is held, or one the fence admitted that failed as a later one
may not (a deadline, no answer from ClickHouse, a server state that clears)."""

from __future__ import annotations

from server.code.store.index.base import GoRowsHeld
from server.llm import customer

INGEST_HOLDS: tuple[type[Exception], ...] = (*customer.HOLDS, GoRowsHeld)
