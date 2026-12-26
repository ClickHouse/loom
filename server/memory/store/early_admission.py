"""The commit's admission (`admission.admit`), asked by a handler before its commit, over
the versions of the key its request is served."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.core.repo_base import _CHClient
from server.memory.domain.admission import admit
from server.memory.domain.labels import Pair
from server.memory.domain.proposal_review import row_identity, served_sha256
from server.memory.store import protection_gate, review_gate, suite_gate


async def admit_served(
    row: Mapping[str, Any], pair: Pair[Any], *, ch: _CHClient | None = None
) -> None:
    """Admit `row` over the live versions of its key the request is served (`pair`), or
    raise the refusal its commit would."""
    writer = review_gate.writer()
    rules = await review_gate.rules_for([row], writer=writer, ch=ch)
    suite = await suite_gate.read([row], ch)
    async with protection_gate.refusals():
        admit(
            [row],
            {row_identity(h): h for h in pair.admitted(pair.live)},
            writer=writer,
            rules=rules.review,
            protection=rules.protection,
            suite=suite,
        )


async def refuse_hidden_text(
    row: Mapping[str, Any], pair: Pair[Any], *, ch: _CHClient | None = None
) -> None:
    """Refuse `row` as its commit refuses any other text, where a version of its key the
    request is not served says the same. The commit lets a row through that keeps the text of
    the head it lands over, whoever may read that head, so its answer would tell that the text
    is that version's. A protected version, hidden or not, refuses every text alike first
    (`refuse_row`). Reads nothing where no hidden version says what `row` does."""
    if any(served_sha256(h) == served_sha256(row) for h in pair.hidden):
        await protection_gate.refuse_row(row, pair.live, ch=ch)
        await admit_served(row, pair, ch=ch)
