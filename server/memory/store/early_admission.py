"""The commit's admission (`admission.admit`), asked by a dry run that commits nothing, over
the heads its commit would judge."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.core.repo_base import _CHClient
from server.memory.domain.admission import admit, unserved
from server.memory.domain.labels import Pair
from server.memory.domain.proposal_review import other_name
from server.memory.store import protection_gate, review_gate, suite_gate
from server.memory.store.reads import memory_rows_by_identity_keys
from server.memory.store.rows import MemoryRow, identity_key


async def admit_early(
    row: Mapping[str, Any],
    pair: Pair[MemoryRow],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Admit `row` over the heads of its key under both names, a deleted one included, or
    raise the refusal its commit would. A version of `pair` the request is not served counts
    as one of another text (`admission.unserved`), as in the commit, so the answer is the
    same whether or not `row` repeats it."""
    rows = [row]
    writer = review_gate.writer()
    rules = await review_gate.rules_for(rows, writer=writer, ch=ch)
    suite = await suite_gate.read(rows, ch)
    key = identity_key(row)
    current = await memory_rows_by_identity_keys(
        [key, other_name(key)], ch=ch, sequential=True, include_tombstoned=True
    )
    async with protection_gate.refusals():
        with unserved(pair.hidden):
            admit(
                rows,
                current,
                writer=writer,
                rules=rules.review,
                protection=rules.protection,
                suite=suite,
            )
