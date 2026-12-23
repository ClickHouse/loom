"""What a search serves of the copies among its ranked hits: each passage once, the
hit kept listing its other copies as `alternates` (`dedupe`); no hit the caller has
already seen, nor a copy of one (`exclude`); one hit per document
(`collapse_documents`). They run on the ranking's head, the rows the legs fetched past
the page (`knowledge_search.page_rows`), so the page still fills.

Only hits the search admitted take part: a copy the caller cannot read was never a
candidate, so it is neither listed nor counted. The copies are told from what the head
already read (`hit_documents.fill`, the archives' grades) and from the replaces links
naming its documents, which the head reads once (`replaced_among_hits`). Two searches
whose hits one answer serves together, a code scope's repository documents beside the
search, fold the copies across them too (`serve_joined`), and neither serves a copy of
a hit the caller saw that the other found (`seen_copies`, `drop_seen`). What an answer
serves of them is counted from its served hits (`folds`, `record_folds`).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from datetime import datetime
from typing import Any

from server.core.evidence import Alternate, Authority, FoldReason, clean_time
from server.core.hashing import sha256_document_text
from server.knowledge.api.models_knowledge import KnowledgeSearchInput, _SearchHit
from server.knowledge.app import links_read
from server.knowledge.app.hit_documents import stored_at
from server.knowledge.app.hit_evidence import authority_of
from server.knowledge.domain.hit_folding import (
    AUTHORITY_RANK,
    CopyKey,
    CopyRank,
    Document,
    FoldItem,
    canonical_link,
    collapse_per_document,
    fold,
)
from server.knowledge.domain.lifecycle import LifecycleMap
from server.knowledge.store.document_links import LinkRow
from server.memory.domain.assistant_rules import serves_every_agent
from server.observability import metrics


def replaced_among_hits(
    hits: Sequence[_SearchHit], edges: Sequence[LinkRow]
) -> dict[Document, Document]:
    """The document, as served, that another of `hits` replaces by one of `edges`, the
    live edges naming their stored documents (`links_read.replaces_naming`): that
    other's document (`links_read.replaced_among`)."""
    served = {stored_at(h): (h.namespace, h.source_uri) for h in hits}
    pairs = links_read.replaced_among(served, edges)
    return {served[old]: served[new] for old, new in pairs.items()}


def serve(
    input: KnowledgeSearchInput,
    hits: list[_SearchHit],
    *,
    seen: frozenset[CopyKey],
    replaced: Mapping[Document, Document],
    lifecycles: LifecycleMap | None,
    takes_part: Callable[[_SearchHit], bool] | None = None,
) -> list[_SearchHit]:
    """`hits`, ranked and in served order, as `input`'s `dedupe`, `exclude` and
    `collapse_documents` serve them. `seen` is what the seen hits among `hits` share
    with their copies (`seen_copies`), `replaced` names the replacer among `hits` of each
    replaced document (`replaced_among_hits`), and `lifecycles` the sources' grades; a
    hit `takes_part` refuses is no copy of another."""
    if input.dedupe:
        hits = fold_copies(
            hits, replaced=replaced, lifecycles=lifecycles, ranked=True, takes_part=takes_part
        )
    if input.exclude:
        hits = drop_seen(hits, input.exclude, seen)
    if input.collapse_documents:
        hits = one_per_document(hits)
    return hits


def serve_page(input: KnowledgeSearchInput, page: list[_SearchHit]) -> list[_SearchHit]:
    """A page of a search ordered by date, cut after its seen hits were dropped
    (`drop_seen`), as `input`'s `dedupe` and `collapse_documents` serve it: the newest
    copy is kept in its place, and only the same text and the same link fold."""
    if input.dedupe:
        page = fold_copies(page, replaced={}, lifecycles=None, ranked=False)
    return one_per_document(page) if input.collapse_documents else page


def serve_joined(
    input: KnowledgeSearchInput, hits: list[_SearchHit]
) -> tuple[list[_SearchHit], list[_SearchHit]]:
    """The page of `input` that `hits` serve, the served hits of two of its ranked
    searches in one served order (a code scope's repository documents beside the search,
    `repo_docs`), with the copies across the two searches served as `input` asks; and
    the hits of `hits` the page serves: as a hit or an alternate, or as a passage of a
    document served once.

    Each search folded, excluded and collapsed its own hits. Here a hit that is a copy of
    the other search's, by text or by link, folds into the hit kept with the alternates
    it lists, by the grades the hits carry, in the group's best place; and a document
    both serve is served once, before the cut, so the page still fills. A replaced
    document folds within its own search alone, which read the replaces links. The hits
    it changes are copies: each search's answer keeps its hits as it served them."""
    size = max(1, int(input.top_k))
    if not (input.dedupe or input.collapse_documents):
        return hits[:size], hits[:size]
    copies = [hit.model_copy() for hit in hits]
    origin = {id(copy): hit for copy, hit in zip(copies, hits, strict=True)}
    if input.dedupe:
        copies = fold_copies(copies, replaced={}, lifecycles=None, ranked=True)
    if input.collapse_documents:
        copies = one_per_document(copies)
    page = copies[:size]
    kept = {id(origin[id(hit)]) for hit in page}
    listed = {alt.ref for hit in page for alt in hit.alternates}
    documents: set[Document] = set()
    if input.collapse_documents:
        documents = {(hit.namespace, hit.source_uri) for hit in page}

    def served(hit: _SearchHit) -> bool:
        return id(hit) in kept or hit.ref in listed or (hit.namespace, hit.source_uri) in documents

    return page, [hit for hit in hits if served(hit)]


def fold_copies(
    hits: list[_SearchHit],
    *,
    replaced: Mapping[Document, Document],
    lifecycles: LifecycleMap | None,
    ranked: bool,
    takes_part: Callable[[_SearchHit], bool] | None = None,
) -> list[_SearchHit]:
    """`hits` with each group of copies (`hit_folding.fold`) served as its keeper in the
    group's best place, listing after its own `alternates` the others, in served order,
    each followed by those it listed, each copy once (`_listing`). A keeper whose text is
    that place's copy's takes its ranking (`_ranked_as`); one with other text, such as a
    replacement, keeps its own, so its `matched_by` describes the text it serves, and
    every copy's rank rides on it (`_copy_ranks`) for `search.query`'s similarity floor.
    `lifecycles` grades the sources, None for the grade each hit carries (`unrated` until
    `hit_evidence.fill`). `ranked` false keeps the first copy and leaves the replaced rule
    out. A rule promoted for some agents alone is no copy of another: the agent filter
    after the search would take its whole group with it."""
    items = [
        FoldItem(
            position=i,
            document=(hit.namespace, hit.source_uri),
            chunk=hit.chunk_idx,
            digest=_text_digest(hit),
            link=canonical_link(hit.source_link),
            replaced_by=replaced.get((hit.namespace, hit.source_uri)) if ranked else None,
            authority=AUTHORITY_RANK[_authority(hit, lifecycles)] if ranked else 0,
            fresh_at=fresh_at(hit) if ranked else None,
        )
        for i, hit in enumerate(hits)
        if serves_every_agent(hit.tags) and (takes_part is None or takes_part(hit))
    ]
    groups = fold(items)
    if not groups:
        return hits
    digests = {item.position: item.digest for item in items}
    at = {g.at: g for g in groups}
    gone = {p for g in groups for p, _ in g.others} | {g.keeper for g in groups}
    out: list[_SearchHit] = []
    for i, hit in enumerate(hits):
        if (group := at.get(i)) is not None:
            keeper = hits[group.keeper]
            others = [(hits[p], why) for p, why in group.others]
            members = (keeper, *(other for other, _ in others))
            keeper._copy_ranks = tuple(rank for h in members for rank in _ranks(h))
            if keeper is not hit and digests[group.keeper] == digests[i]:
                _ranked_as(keeper, hit)
            keeper.alternates = _listing(
                keeper,
                (a for other, why in others for a in (alternate(other, why), *other.alternates)),
            )
            out.append(keeper)
        elif i not in gone:
            out.append(hit)
    return out


def _listing(hit: _SearchHit, more: Iterable[Alternate]) -> list[Alternate]:
    """`hit`'s alternates, then each of `more` whose ref neither `hit` nor an alternate
    before it has. Two searches may each fold one copy into a different hit, or one may
    serve as its own hit a copy the other folded: when those hits join, the copy is listed
    once, and never on its own hit."""
    listed = {hit.ref, *(alt.ref for alt in hit.alternates)}
    out = list(hit.alternates)
    for alt in more:
        if alt.ref not in listed:
            listed.add(alt.ref)
            out.append(alt)
    return out


def _ranks(hit: _SearchHit) -> tuple[CopyRank, ...]:
    """The ranks of `hit` and of the copies an earlier fold folded into it."""
    return hit._copy_ranks or ((hit.similarity, tuple(hit.matched_by)),)


def _authority(hit: _SearchHit, lifecycles: LifecycleMap | None) -> Authority:
    """The grade of `hit`'s source: its card's in `lifecycles`, else the one it carries."""
    return hit.authority if lifecycles is None else authority_of(hit, lifecycles)


def _ranked_as(keeper: _SearchHit, best: _SearchHit) -> None:
    """Give `keeper` the ranking of `best`, a copy of its text in whose place it is
    served, so that what judges a hit by its rank after the fold (the literal matches
    that lead the page and its literal coverage) judges the passage as the search ranked
    it."""
    keeper.distance, keeper.similarity = best.distance, best.similarity
    keeper.score, keeper.lexical_score = best.score, best.lexical_score
    keeper.matched_by = list(best.matched_by)
    keeper.rerank_score, keeper.ranked_by = best.rerank_score, best.ranked_by


def seen_copies(input: KnowledgeSearchInput, hits: Iterable[_SearchHit]) -> frozenset[CopyKey]:
    """What each of `hits` whose `ref` `input` excludes shares with its copies
    (`copy_keys`), under `dedupe`: a hit that shares one is a copy of a passage the
    caller saw, though no fold lists the two together (an order by date folds within a
    page; a code scope's two searches each drop their own seen hits). None without
    `dedupe` or `exclude`."""
    if not (input.dedupe and input.exclude):
        return frozenset()
    refs = frozenset(input.exclude)
    return frozenset(key for hit in hits if hit.ref in refs for key in copy_keys(hit))


def drop_seen(
    hits: list[_SearchHit], refs: Iterable[str], keys: frozenset[CopyKey]
) -> list[_SearchHit]:
    """`hits` without those whose `ref`, or one of whose `alternates`' refs, is in
    `refs`, nor those that share one of `keys` (`seen_copies`): a copy of a passage the
    caller saw does not come back."""
    seen = frozenset(refs)
    return [
        h
        for h in hits
        if h.ref not in seen
        and not any(alt.ref in seen for alt in h.alternates)
        and (not keys or keys.isdisjoint(copy_keys(h)))
    ]


def one_per_document(hits: list[_SearchHit]) -> list[_SearchHit]:
    """The first of `hits` of each document, listing after its own `alternates` those of
    the others it folded (`_listing`): a copy of any passage of the document served is
    named, and counted once, whichever passage the fold kept it with. Each other counts
    in the first's `siblings_folded` with the chunks it stood for (its own
    `siblings_folded`), and in `_documents_folded`, which the answer's count reads, with
    the passages an earlier collapse folded into it."""
    kept = collapse_per_document([(h.namespace, h.source_uri) for h in hits])
    for position, folded in kept:
        first = hits[position]
        first.siblings_folded += sum(1 + hits[p].siblings_folded for p in folded)
        first._documents_folded += sum(1 + hits[p]._documents_folded for p in folded)
        if copies := [alt for p in folded for alt in hits[p].alternates]:
            first.alternates = _listing(first, copies)
    return [hits[position] for position, _ in kept]


def copy_keys(hit: _SearchHit) -> set[CopyKey]:
    """What `hit` shares with each of its copies (`fold_copies`): its text's digest and
    its link with its chunk; none for a hit with neither, nor for a rule promoted for
    some agents alone, which is no copy of another."""
    if not serves_every_agent(hit.tags):
        return set()
    keys: set[CopyKey] = set()
    if digest := _text_digest(hit):
        keys.add(digest)
    if link := canonical_link(hit.source_link):
        keys.add((link, hit.chunk_idx))
    return keys


def _text_digest(hit: _SearchHit) -> str:
    """What two copies of one text share (`same_text`): the digest of the whole passage
    (`passage_text`, which a snippet does not change) as Loom deduplicates documents; ''
    for a hit with no text, which is no copy."""
    text = hit.passage_text
    return sha256_document_text(text) if text.strip() else ""


def alternate(hit: _SearchHit, why: FoldReason) -> Alternate:
    """`hit` as an alternate of the hit it folded into, for `why`."""
    copy = Alternate(
        ref=hit.ref,
        namespace=hit.namespace,
        source_uri=hit.source_uri,
        chunk_idx=hit.chunk_idx,
        revision=hit.revision,
        title=hit.title,
        synced_from=hit.synced_from,
        why=why,
    )
    copy._stored_at = hit._stored_at
    return copy


def folds(hits: Iterable[_SearchHit]) -> dict[FoldReason, int]:
    """How many copies folded into the alternates of `hits`, by why: the answer's
    `dedupe_collapsed` when `hits` are those it serves."""
    return dict(Counter(alt.why for hit in hits for alt in hit.alternates))


def dumped_folds(hits: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """`folds` of hits as an answer dumps them."""
    return dict(Counter(alt["why"] for hit in hits for alt in hit.get("alternates") or ()))


def record_folds(hits: Sequence[_SearchHit]) -> None:
    """Count in `loom.search.collapsed_total` what the served `hits` of one answer folded:
    each alternate by why, and the passages `collapse_documents` folded into a hit."""
    # A copy keyed by `str`, which the `document` count joins: a dict is invariant in its
    # key type, so `folds`'s, keyed by `FoldReason`, cannot take it.
    folded: dict[str, int] = dict(folds(hits).items())
    folded["document"] = sum(hit._documents_folded for hit in hits)
    metrics.record_search_collapsed(folded)


def fresh_at(hit: _SearchHit) -> datetime | None:
    """When the hit's source last changed it, else when Loom wrote it; None when neither
    is known."""
    if hit.source_modified_at:
        with suppress(ValueError):
            return clean_time(datetime.fromisoformat(hit.source_modified_at))
    return clean_time(hit.ingested_at)


__all__ = [
    "alternate",
    "copy_keys",
    "drop_seen",
    "dumped_folds",
    "fold_copies",
    "folds",
    "fresh_at",
    "one_per_document",
    "record_folds",
    "replaced_among_hits",
    "seen_copies",
    "serve",
    "serve_joined",
    "serve_page",
]
