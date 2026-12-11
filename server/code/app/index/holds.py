"""What holds a code-index entry for the pass without failing it, its watermark unmoved: a
held model call (`customer.HOLDS`), or a Go file row's insert whose Go-rows fence is held
(`GoRowsHeld`)."""

from __future__ import annotations

from server.code.store.index.base import GoRowsHeld
from server.llm import customer

INGEST_HOLDS: tuple[type[Exception], ...] = (*customer.HOLDS, GoRowsHeld)
