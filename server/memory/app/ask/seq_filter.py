"""Apply a position a question names, when the namespace stores positions."""

from __future__ import annotations

import logging

from server.memory.api.models_search import MemorySearchInput
from server.memory.domain.seq_ref import position_asked, seq_filter_for
from server.memory.store.seq_reads import any_numbered

log = logging.getLogger(__name__)


async def with_seq_filter(search: MemorySearchInput, question: str) -> MemorySearchInput:
    """The search, plus the position the question names.

    A caller that already set a position is left as sent. A namespace with no
    stored position, or a probe that fails, is searched without one: the
    question is still retrieved as written.
    """
    parsed = seq_filter_for(question)
    if parsed is None or not parsed.asked() or position_asked(search):
        return search
    try:
        numbered = await any_numbered(search.org, search.namespace)
    except Exception as exc:  # noqa: BLE001 — a failed probe searches without a position
        log.warning("memory.ask position probe failed: %s", exc)
        return search
    if not numbered:
        return search
    return search.model_copy(
        update={"seq": parsed.seq, "seq_from": parsed.seq_from, "seq_to": parsed.seq_to}
    )
