"""The evidence fields of a page of search hits (`server.core.evidence`) that its ranking,
its document rows and its lifecycle read give: what ordered each hit, its source's grade,
where its text sits in the document's default text, and the read that opens its
document. When its item was created and who wrote it come with the document's other
fields (`hit_documents.fill`). Last, a snippet cuts each hit's text to the part a request
asks (`snip`, of the part `place_snippets` set before the hit's discussion was read), the
range and the read following it.

Computed from what the page already read (`hit_documents.fill`, `lifecycle.read`): no
statement of its own, and nothing is refused. A value the reads do not give is null, and
a grade is read per request, so an admin's change shows on the next search.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from server.auth import reach
from server.core.evidence import Authority
from server.core.read_envelope import NextCall
from server.knowledge.api.models_knowledge import _SearchHit
from server.knowledge.app.hit_documents import stored_at
from server.knowledge.domain import hit_range, snippet
from server.knowledge.domain.lifecycle import LifecycleMap
from server.knowledge.store.documents import PageDocument


def label_ranking(
    hits: Sequence[_SearchHit], reranker: str, reranked: Sequence[_SearchHit]
) -> None:
    """Set `ranked_by` on each of `hits`, in relevance order: `rerank:<reranker>` on the
    ones the reranker ordered (`reranked`, none when it was skipped), `fusion` on every
    other."""
    by = f"rerank:{reranker}"
    ordered = {id(hit) for hit in reranked}
    for hit in hits:
        hit.ranked_by = by if id(hit) in ordered else "fusion"


def default_next(hit: _SearchHit, known_as_of: datetime | None = None) -> NextCall:
    """The read of the hit's whole document, for the audience the search named
    (`reach.sent_argument`); as it stood at `known_as_of` for a hit of a search about
    another time."""
    arguments: dict[str, str] = {
        "source_uri": hit.source_uri,
        "namespace": hit.namespace,
        **reach.sent_argument(),
    }
    if known_as_of is not None:
        arguments["known_as_of"] = known_as_of.isoformat()
    return NextCall(op="knowledge.get", arguments=arguments)


def is_default_next(call: object, hit: Mapping[str, Any]) -> bool:
    """Whether `call`, a dumped continuation, is the `default_next` of the dumped `hit` for
    a search about now and for no audience: the read of its whole document as it stands,
    by the `source_uri` and `namespace` the hit carries. A read that names an audience is
    kept, so the reader's next call is cut to it too."""
    own = {"source_uri": hit.get("source_uri"), "namespace": hit.get("namespace")}
    return call == {"op": "knowledge.get", "arguments": own}


def authority_of(hit: _SearchHit, lifecycles: LifecycleMap | None) -> Authority:
    """The grade of the source that wrote `hit`, from its card in `lifecycles`; `unrated`
    with no source, no card or no lifecycle read."""
    name = hit.synced_from.name if hit.synced_from else ""
    return (
        lifecycles.authority(hit.namespace, name) if lifecycles is not None and name else "unrated"
    )


def fill(
    hits: Sequence[_SearchHit],
    documents: Mapping[tuple[str, str], PageDocument],
    lifecycles: LifecycleMap | None,
) -> None:
    """Set on each of `hits` what its document row in `documents` (by stored address) and
    `lifecycles` say: `authority` from its source's card (`unrated` with no source, no
    card or no lifecycle read), `text_range` from the chunk's place, and `next`. The
    range is null with no row, whose hidden passages are unknown, and for a chunk cut
    from another revision of the text than the row's (an older version's chunk not yet
    retired, one of several live versions), whose place in the row's text is unknown.
    Each row's hidden spans are parsed once. Run on the whole chunk text, before any
    cut."""
    cuts = {
        at: hit_range.first_cut(row["hidden_json"], row["hidden_visible"])
        for at, row in documents.items()
    }
    for hit in hits:
        at = stored_at(hit)
        row = documents.get(at)
        hit.authority = authority_of(hit, lifecycles)
        hit.text_range = (
            hit_range.text_range(hit._char_start, hit.content, hit._line_start, cuts[at])
            if row is not None and row["revision"] == hit.revision
            else None
        )
        hit.next = default_next(hit)


def place_snippets(
    hits: Sequence[_SearchHit],
    *,
    chars: int | None,
    contains: str | None,
    whole: bool,
    terms: Sequence[str],
) -> None:
    """Set on each of `hits` the part of its passage a snippet of at most `chars`
    characters serves (`snippet.window`): around the literal `contains` (a whole
    identifier when `whole`), else the part holding the most of `terms`, the query's words
    as the search matched them, else its head; None for a hit that fits. Nothing when
    `chars` is None. Run on the whole passage, before the hits' discussion is read, which
    then describes that part; `snip` cuts it."""
    if chars is None:
        return
    needles = (contains,) if contains else ()
    for hit in hits:
        text = hit.content
        start, end = snippet.window(text, chars=chars, needles=needles, whole=whole, terms=terms)
        hit._snippet = None if (start, end) == (0, len(text)) else (start, end)


def snip(hits: Sequence[_SearchHit]) -> None:
    """Cut each of `hits` to the part of its passage `place_snippets` set. A cut hit is
    marked `snippet_truncated` and keeps its whole passage (`_SearchHit.passage_text`),
    and a hit placed in its document (`text_range`) has its range moved to the cut text
    and a `next` that reads the whole passage; one with no place keeps the read of its
    whole document. Run after `fill`, on the whole passage."""
    for hit in hits:
        if hit._snippet is None:
            continue
        start, end = hit._snippet
        text = hit._passage = hit.content
        hit.content, hit.snippet_truncated = text[start:end], True
        passage = hit.text_range
        if passage is None:
            continue
        first = passage.line_start
        hit.text_range = hit_range.text_range(
            passage.char_start + start,
            hit.content,
            None if first is None else first + text.count("\n", 0, start),
            None,
        )
        hit.next = NextCall(
            op="knowledge.get",
            arguments={
                "source_uri": hit.source_uri,
                "namespace": hit.namespace,
                "chars": {"start": passage.char_start, "end": passage.char_end},
                **reach.sent_argument(),
            },
        )


__all__ = [
    "authority_of",
    "default_next",
    "fill",
    "is_default_next",
    "label_ranking",
    "place_snippets",
    "snip",
]
