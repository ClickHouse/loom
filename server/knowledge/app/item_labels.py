"""The information-flow label of each document hit and fetched document (`server.core.ifc`),
from what the read already holds: the audience label of the namespace that stores the
row, never the name the reply shows, so a mirrored copy is labelled from its mirror and a
derived shadow's row from the shadow; and whether a program wrote its text, as the stored
author kind of the passage or document says (`ifc.machine_authored`) or its meeting's or
chat's turn map stores the author of a turn (`TurnMap.author_of`). One label lookup per
reply, from caches; nothing is read from the item's text. An item served from a per-item
copy the read admitted for a group audience is noted as its label names it, for a caller
that checks the labels again (`audience_label.note_labelled_item`).
"""

from __future__ import annotations

from collections.abc import Sequence

from server.auth import audience_label
from server.core import ifc
from server.knowledge.api.models_knowledge import KnowledgeGetOutput, _SearchHit
from server.knowledge.app.hit_documents import stored_at


async def label_hits(org: str, hits: Sequence[_SearchHit]) -> None:
    """Set the audience label of each of `hits`, and mark machine-authored a hit whose
    passage's stored author kind is a bot's or an agent's; `discussion_hits.attach_discussion`
    marks one that cites a turn a program wrote."""
    if not hits:
        return
    labels = await audience_label.audience_labels(org, {stored_at(h)[0] for h in hits})
    for h in hits:
        h.audience_label = labels[stored_at(h)[0]]
        h.machine_authored = h.machine_authored or ifc.machine_authored(h.author_kind)
        audience_label.note_labelled_item(stored_at(h), h.namespace, h.ref)


async def label_answer(
    org: str, output: KnowledgeGetOutput, stored: str, address: str = ""
) -> None:
    """Set the audience label of `output`, the answer of a read of the row `stored`
    holds, at `address` for a row that may be a mirrored copy; an answer that found no
    document carries none."""
    if output.found:
        output.audience_label = await audience_label.audience_label(org, stored)
        audience_label.note_labelled_item(
            (stored, address), output.namespace or "", output.source_uri
        )


def served_by_machine(output: KnowledgeGetOutput) -> bool:
    """Whether a program wrote text the answer serves: the document's stored author kind is
    a bot's or an agent's and `machine_authored: exclude` left none of its text out, or a
    turn of a meeting or chat that shares a character with the text served was written by
    a program. Only a read with `include_turns` reads the turns' authors: without it the
    turns are not known to be machine-authored."""
    if ifc.machine_authored(output.author_kind or "") and not output.machine_omitted:
        return True
    discussion, served = output.discussion, output.range
    if discussion is None or served is None:
        return False
    return any(
        start < served.char_end and served.char_start < end
        for start, end in discussion._machine_spans
    )
