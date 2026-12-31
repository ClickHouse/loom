"""What a knowledge search serves of the copies among its hits: each passage once with
its other copies as `alternates` (`dedupe`), nothing the caller has seen (`exclude`),
one hit per document (`collapse_documents`), and the rows asked for so the page fills."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.evidence import SyncedFrom, hit_ref
from server.knowledge.api.models_knowledge import (
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
    _SearchHit,
)
from server.knowledge.app import hit_copies, knowledge_search
from server.knowledge.domain.lifecycle import LifecycleMap
from server.knowledge.domain.search_cursor import PageEdge
from server.observability import metrics
from tests.unit.fusion_fake import DEFAULT_FUSION

LINK = "https://wiki.example.com/handbook/deploys"


def _input(**fields: Any) -> KnowledgeSearchInput:
    return KnowledgeSearchInput.model_validate(
        {"org": "acme", "namespace": "team", "query": "q", **fields}
    )


def _hit(
    uri: str,
    content: str,
    *,
    chunk: int = 0,
    namespace: str = "team",
    link: str | None = None,
    source: str = "",
    modified: str | None = None,
    created: str | None = "2026-01-01T00:00:00Z",
    tags: list[str] | None = None,
) -> _SearchHit:
    return _SearchHit(
        source_uri=uri,
        chunk_idx=chunk,
        content=content,
        tags=tags or [],
        distance=0.1,
        similarity=0.9,
        namespace=namespace,
        title=uri.title(),
        source_link=link,
        synced_from=SyncedFrom(name=source) if source else None,
        source_modified_at=modified,
        created_at=created,
        ref=hit_ref(namespace, uri, chunk, 1),
    )


def _serve(
    hits: list[_SearchHit],
    *,
    replaced: dict[tuple[str, str], tuple[str, str]] | None = None,
    lifecycles: LifecycleMap | None = None,
    **fields: Any,
) -> tuple[list[_SearchHit], dict[str, int]]:
    """The hits served and the folds they show (`dedupe_collapsed`)."""
    asked = _input(**fields)
    served = hit_copies.serve(
        asked,
        hits,
        seen=hit_copies.seen_copies(asked, hits),
        replaced=replaced or {},
        lifecycles=lifecycles,
    )
    return served, dict(hit_copies.folds(served))


def _uris(hits: list[_SearchHit]) -> list[str]:
    return [h.source_uri for h in hits]


def test_one_passage_in_two_sources_is_one_hit_naming_the_other() -> None:
    # Fails when a copy is served as its own hit, or the hit does not say where else the
    # passage lives.
    copy = _hit("mirror", "Deploys run on Tuesdays.", namespace="shared", source="drive")
    served, folded = _serve(
        [_hit("handbook", "Deploys run on Tuesdays."), _hit("faq", "Other text."), copy],
        dedupe=True,
    )
    assert _uris(served) == ["handbook", "faq"]
    assert folded == {"same_text": 1}
    [alt] = served[0].alternates
    assert alt.model_dump() == {
        "ref": copy.ref,
        "namespace": "shared",
        "source_uri": "mirror",
        "chunk_idx": 0,
        "revision": 0,
        "title": "Mirror",
        "synced_from": copy.synced_from.model_dump() if copy.synced_from else None,
        "why": "same_text",
    }


def test_without_dedupe_both_copies_are_served() -> None:
    hits = [_hit("a", "same"), _hit("b", "same")]
    served, folded = _serve(hits, dedupe=False)
    assert _uris(served) == ["a", "b"]
    assert folded == {}
    assert all(not h.alternates for h in served)


def test_one_link_at_one_chunk_folds_and_the_link_form_is_compared() -> None:
    served, folded = _serve(
        [_hit("a", "one wording", link=LINK), _hit("b", "another", link=LINK.upper() + "/#x")],
        dedupe=True,
    )
    # The upper-cased path is another page: only the host compares without case.
    assert folded == {}
    served, folded = _serve(
        [
            _hit("a", "one wording", link=LINK),
            _hit("b", "another", link="HTTPS://Wiki.Example.COM/handbook/deploys/#x"),
        ],
        dedupe=True,
    )
    assert _uris(served) == ["a"]
    assert folded == {"same_link": 1}


def test_the_replacement_is_kept_in_the_old_documents_place() -> None:
    # Fails when the replaced document outranks the one that replaces it.
    served, folded = _serve(
        [_hit("old", "Old steps."), _hit("other", "Other."), _hit("new", "New steps.")],
        replaced={("team", "old"): ("team", "new")},
        dedupe=True,
    )
    assert _uris(served) == ["new", "other"]
    assert [(a.source_uri, a.why) for a in served[0].alternates] == [("old", "replaced")]
    assert folded == {"replaced": 1}


def test_the_kept_copy_is_the_one_of_the_higher_graded_source() -> None:
    grades = LifecycleMap(authorities={("team", "wiki"): "primary"})
    served, _ = _serve(
        [_hit("chat", "Same."), _hit("page", "Same.", source="wiki")],
        lifecycles=grades,
        dedupe=True,
    )
    assert _uris(served) == ["page"]
    assert [a.source_uri for a in served[0].alternates] == ["chat"]


def test_the_kept_copy_is_the_fresher_at_its_source() -> None:
    served, _ = _serve(
        [
            _hit("first", "Same.", modified="2026-01-01T00:00:00Z"),
            _hit("second", "Same.", modified="2026-03-01T00:00:00Z"),
        ],
        dedupe=True,
    )
    assert _uris(served) == ["second"]


def test_in_an_order_by_date_the_first_copy_stays_and_nothing_is_replaced() -> None:
    # Fails when a recent page is reordered by grade or freshness, which would move its
    # cursor, or when a document folds into another as its replacement.
    page = [
        _hit("newest", "Same.", modified="2026-01-01T00:00:00Z"),
        _hit("old", "Other."),
        _hit("older", "Same.", modified="2026-03-01T00:00:00Z"),
    ]
    served = hit_copies.serve_page(_input(dedupe=True, order="recent"), page)
    assert _uris(served) == ["newest", "old"]
    assert hit_copies.folds(served) == {"same_text": 1}


def test_a_hit_that_takes_no_part_is_no_copy() -> None:
    hits = [_hit("a", "Same.", created=None), _hit("b", "Same.")]
    served = hit_copies.serve(
        _input(dedupe=True),
        hits,
        seen=frozenset(),
        replaced={},
        lifecycles=None,
        takes_part=lambda h: h.created_at is not None,
    )
    assert _uris(served) == ["a", "b"]
    assert hit_copies.folds(served) == {}


def test_a_rule_promoted_for_one_agent_is_no_copy() -> None:
    # Fails when one bot's rule and another's, of one text, fold into one hit: the agent
    # filter after the search would then drop the other bot's rule with the first.
    rule = ["source-kind:assistant_turn"]
    served, folded = _serve(
        [
            _hit("rule-a", "Answer in English.", tags=[*rule, "agent:a"]),
            _hit("rule-b", "Answer in English.", tags=[*rule, "agent:b"]),
            _hit("rule-all", "Answer in English.", tags=rule),
            _hit("page", "Answer in English."),
        ],
        dedupe=True,
    )
    assert _uris(served) == ["rule-a", "rule-b", "rule-all"]
    assert folded == {"same_text": 1}


def test_whitespace_alone_does_not_tell_two_copies_apart() -> None:
    # Two syncs of one page that differ in line endings, spacing or Unicode form fold;
    # chunks with no text fold into nothing.
    served, folded = _serve(
        [
            _hit("a", "Deploys run\r\non  Tuesdays. "),
            _hit("b", "Deploys run on Tuesdays."),
            _hit("c", "Deploys\u00a0run on Tuesdays."),
            _hit("d", ""),
            _hit("e", "  \n"),
            _hit("f", ""),
        ],
        dedupe=True,
    )
    assert _uris(served) == ["a", "d", "e", "f"]
    assert folded == {"same_text": 2}


def test_a_kept_copy_of_the_same_text_takes_the_ranking_of_its_place() -> None:
    # Fails when the hit kept keeps its own lower ranking in the best copy's place: the
    # literal matches that lead the page and its literal coverage would judge the text
    # by it.
    best = _hit("chat", "Deploys need two approvals.")
    best.similarity, best.distance, best.score, best.lexical_score = 0.62, 0.38, 0.9, 4.0
    best.matched_by, best.rerank_score, best.ranked_by = ["literal", "meaning"], 0.8, "rerank:x"
    page = _hit("page", "Deploys need two approvals.", modified="2026-03-01T00:00:00Z")
    page.similarity, page.matched_by = 0.18, ["words"]
    [kept, _other] = _serve([best, _hit("other", "Other."), page], dedupe=True)[0]
    assert kept.source_uri == "page"
    assert (kept.similarity, kept.distance, kept.score, kept.lexical_score) == (
        0.62,
        0.38,
        0.9,
        4.0,
    )
    assert (kept.matched_by, kept.rerank_score, kept.ranked_by) == (
        ["literal", "meaning"],
        0.8,
        "rerank:x",
    )


def test_a_kept_replacement_keeps_its_own_ranking_and_the_ranks_of_its_copies() -> None:
    # Fails when the replacement, served in the replaced document's place, takes that
    # document's match kinds: `matched_by` and the literal coverage would then speak of
    # a text the hit does not serve. Its copies' ranks ride on it for the floor.
    old = _hit("old", "Deploys need two approvals.")
    old.similarity, old.matched_by, old.ranked_by = 0.62, ["literal", "meaning"], "rerank:x"
    new = _hit("new", "Approvals are listed on the release page.")
    new.similarity, new.matched_by = 0.18, ["words"]
    [kept, _other] = _serve(
        [old, _hit("other", "Other."), new],
        replaced={("team", "old"): ("team", "new")},
        dedupe=True,
    )[0]
    assert kept.source_uri == "new" and kept.content.startswith("Approvals")
    assert (kept.similarity, kept.matched_by, kept.ranked_by) == (0.18, ["words"], None)
    assert kept._copy_ranks == ((0.18, ("words",)), (0.62, ("literal", "meaning")))


def test_a_seen_hit_and_a_seen_copy_do_not_come_back() -> None:
    # Fails when a caller who read a copy is served the same passage at another address.
    hits = [_hit("a", "Same."), _hit("b", "Same."), _hit("c", "Other."), _hit("d", "Third.")]
    seen = [hit_ref("team", "b", 0, 1), hit_ref("team", "d", 0, 1)]
    served, folded = _serve(hits, dedupe=True, exclude=seen)
    assert _uris(served) == ["c"]
    # The copy folded into a hit left out is not served, so it is not counted.
    assert folded == {}


def test_exclude_without_dedupe_drops_only_the_seen_hit() -> None:
    hits = [_hit("a", "Same."), _hit("b", "Same.")]
    served, _ = _serve(hits, exclude=[hit_ref("team", "b", 0, 1), "not-a-ref"])
    assert _uris(served) == ["a"]
    assert hit_copies.seen_copies(_input(exclude=[hits[1].ref]), hits) == frozenset()


def test_what_a_seen_hit_shares_with_its_copies_is_its_text_and_its_link() -> None:
    # Fails when a hit of a seen hit's text, or of its link at the same chunk, is not
    # left out though no fold lists the two together, or a hit sharing neither is.
    seen = _hit("seen", "Same.", link=LINK)
    hits = [
        seen,
        _hit("text", "Same."),
        _hit("link", "Other wording.", link=LINK + "/"),
        _hit("link-elsewhere", "More.", chunk=2, link=LINK),
        _hit("other", "Other."),
    ]
    asked = _input(dedupe=True, exclude=[seen.ref])
    keys = hit_copies.seen_copies(asked, hits)
    assert keys == hit_copies.copy_keys(seen) and len(keys) == 2
    kept = hit_copies.drop_seen(hits, asked.exclude, keys)
    assert _uris(kept) == ["link-elsewhere", "other"]


def test_one_hit_per_document_counts_the_rest_on_it() -> None:
    hits = [
        _hit("a", "one", chunk=0),
        _hit("b", "two"),
        _hit("a", "three", chunk=2),
        _hit("a", "four", chunk=1, namespace="other"),
    ]
    # From collapse_sections: the chunks of each passage's section folded into it, which
    # the hit that one passage per document keeps stands for too.
    hits[0].siblings_folded, hits[2].siblings_folded = 1, 2
    served, folded = _serve(hits, collapse_documents=True)
    assert [(h.namespace, h.source_uri, h.siblings_folded) for h in served] == [
        ("team", "a", 4),
        ("team", "b", 0),
        ("other", "a", 0),
    ]
    assert [h._documents_folded for h in served] == [1, 0, 0]
    assert folded == {}


def test_a_copy_folded_into_a_passage_one_per_document_leaves_out_stays_listed() -> None:
    # Fails when the copies of a document's later passage go with it: another document's
    # copy of that passage is then neither served, nor listed, nor counted.
    hits = [
        _hit("a", "Intro."),
        _hit("a", "Steps.", chunk=3, modified="2026-03-01T00:00:00Z"),
        _hit("b", "Steps.", modified="2026-01-01T00:00:00Z"),
    ]
    served, folded = _serve(hits, dedupe=True, collapse_documents=True)
    assert [(h.source_uri, h.chunk_idx, h.siblings_folded) for h in served] == [("a", 0, 1)]
    assert [(a.source_uri, a.why) for a in served[0].alternates] == [("b", "same_text")]
    assert folded == {"same_text": 1}


def test_a_joined_page_names_the_hits_it_serves_and_leaves_them_as_they_were() -> None:
    # Fails when a hit folded into a served one is not named among those served, whose
    # search's proofs the answer must hold, when a hit past the page is, or when joining
    # changes a hit of either search's own answer.
    hits = [
        _hit("a", "Same."),
        _hit("copy", "Same.", namespace="repo"),
        _hit("b", "B."),
        _hit("c", "C.", namespace="repo"),
    ]
    page, sources = hit_copies.serve_joined(_input(dedupe=True, top_k=2), hits)
    assert _uris(page) == ["a", "b"]
    assert [alt.source_uri for alt in page[0].alternates] == ["copy"]
    assert _uris(sources) == ["a", "copy", "b"]
    assert not hits[0].alternates
    page, sources = hit_copies.serve_joined(_input(top_k=2), hits)
    assert _uris(page) == _uris(sources) == ["a", "copy"]


def test_a_hit_past_a_joined_page_listing_a_served_copy_is_not_served() -> None:
    # Fails when a hit past the page counts as served because both searches found the
    # same copy: the answer would hold its search's proofs though it serves none of it.
    copy = _hit("copy", "Synced.", namespace="shared")
    base = _hit("a", "One wording.")
    repo = _hit("r", "Another wording.", namespace="repo")
    base.alternates = [hit_copies.alternate(copy, "same_link")]
    repo.alternates = [hit_copies.alternate(copy, "same_text")]
    hits = [base, _hit("b", "B."), repo]
    page, sources = hit_copies.serve_joined(_input(dedupe=True, top_k=2), hits)
    assert _uris(page) == _uris(sources) == ["a", "b"]


@pytest.mark.parametrize("repo_first", [False, True])
def test_a_copy_one_search_folded_and_the_other_served_is_listed_once(repo_first: bool) -> None:
    # Fails when a copy the base search folded into its hit, which the repository search
    # serves as its own hit, is listed twice on the joined hit kept, or listed on itself
    # when the repository's hit is kept: the answer and its counts would name it twice.
    copy = _hit("copy", "Same.", namespace="repo")
    served = _hit("copy", "Same.", namespace="repo")  # the repository search's hit of it
    base = _hit("a", "Same.")
    base.alternates = [hit_copies.alternate(copy, "same_text")]
    hits = [served, base] if repo_first else [base, served]
    page, sources = hit_copies.serve_joined(_input(dedupe=True), hits)
    [kept] = page
    assert kept is not base and kept is not served
    assert [alt.ref for alt in kept.alternates] == [base.ref if repo_first else copy.ref]
    assert kept.ref not in {alt.ref for alt in kept.alternates}
    assert _uris(sources) == _uris(hits)
    assert hit_copies.folds(page) == {"same_text": 1}


def test_a_copy_two_passages_of_one_document_list_is_listed_once_on_it() -> None:
    # Fails when, under `collapse_documents`, a copy each search folded into another
    # passage of one document is listed, and counted, twice on the passage served.
    copy = _hit("copy", "Synced.", namespace="repo", link=LINK)
    first, second = _hit("a", "Intro."), _hit("a", "Steps.", chunk=3)
    first.alternates = [hit_copies.alternate(copy, "same_text")]
    second.alternates = [hit_copies.alternate(copy, "same_link")]
    asked = _input(dedupe=True, collapse_documents=True)
    page, _ = hit_copies.serve_joined(asked, [first, second])
    assert [(alt.ref, alt.why) for alt in page[0].alternates] == [(copy.ref, "same_text")]
    assert hit_copies.folds(page) == {"same_text": 1}


def test_the_folds_counted_are_those_of_the_hits_served(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fails when a fold or a collapse past the page is counted, or one served is not.
    counted: list[dict[str, int]] = []
    monkeypatch.setattr(metrics, "record_search_collapsed", lambda folded: counted.append(folded))
    hits = [
        _hit("a", "Same."),
        _hit("b", "Same."),
        _hit("c", "one"),
        _hit("c", "two", chunk=1),
        _hit("d", "Past the page."),
        _hit("e", "Past the page."),
        _hit("f", "three"),
        _hit("f", "four", chunk=1),
    ]
    served, _ = _serve(hits, dedupe=True, collapse_documents=True)
    hit_copies.record_folds(served[:2])
    assert counted == [{"same_text": 1, "document": 1}]


def _renderer(**fields: Any) -> Any:
    """A renderer of a search of `fields`, for its page alone."""
    return knowledge_search._SearchRenderer(
        input=_input(**fields),
        embedder=None,  # type: ignore[arg-type]
        query_vec=[],
        endpoint="",
        pool=0,
        skipped=[],
        marked=False,
        document_fields=True,
        fusion=DEFAULT_FUSION,
    )


def _page_of(
    renderer: knowledge_search._SearchRenderer, hits: list[_SearchHit]
) -> tuple[list[_SearchHit], str | None, int]:
    """The page `renderer` serves of the head `hits`, which read no replaces link."""
    seen = hit_copies.seen_copies(renderer.input, hits)
    top, _, position, no_created_at = renderer._served_page(hits, PageEdge(), {}, None, seen)
    return top, position, no_created_at


def test_a_ranked_page_folds_over_the_head_and_counts_its_own_folds() -> None:
    # Fails when a fold past the page is counted in the page's `dedupe_collapsed`, or a
    # copy past the page is served on it.
    hits = [
        _hit("a", "A."),
        _hit("b", "B."),
        _hit("c", "C."),
        _hit("a-copy", "A."),
        _hit("d", "D."),
        _hit("c-copy", "C."),
    ]
    top, cursor, _ = _page_of(_renderer(dedupe=True, top_k=2), hits)
    assert (_uris(top), cursor) == (["a", "b"], None)
    assert [alt.source_uri for alt in top[0].alternates] == ["a-copy"]
    assert hit_copies.folds(top) == {"same_text": 1}


def test_a_page_by_date_folds_within_itself_and_leaves_a_later_copy_to_its_page() -> None:
    # Fails when a copy past the cursor is folded into this page: the next page, which
    # reads past the cursor, would serve it again as its own hit.
    def dated(uri: str, content: str, day: int) -> _SearchHit:
        hit = _hit(uri, content)
        hit._dated_at = datetime(2026, 1, day, tzinfo=UTC)
        return hit

    def page(top_k: int, **fields: Any) -> tuple[list[_SearchHit], str | None]:
        hits = [dated("a", "Same.", 9), dated("b", "Other.", 8), dated("c", "Same.", 7)]
        fields = {"dedupe": True, **fields}
        top, cursor, _ = _page_of(_renderer(order="recent", top_k=top_k, **fields), hits)
        return top, cursor

    top, cursor = page(2)
    assert _uris(top) == ["a", "b"] and not top[0].alternates and cursor is not None
    top, cursor = page(3)
    assert (_uris(top), cursor) == (["a", "b"], None)
    assert [alt.source_uri for alt in top[0].alternates] == ["c"]
    # A seen hit leaves its place to the next before the cut, and so does a copy of it
    # on a later page, which no fold within the page lists.
    seen = [hit_ref("team", "a", 0, 1)]
    top, _ = page(2, exclude=seen)
    assert _uris(top) == ["b"]
    top, _ = page(2, exclude=seen, dedupe=False)
    assert _uris(top) == ["b", "c"]


async def test_a_replaced_pair_under_the_floor_is_served_once_by_the_unified_search() -> None:
    # Fails when the replacing document, kept in the old one's place, is judged by its
    # own lower similarity: `search.query`'s floor would drop the passage the search
    # ranked first, which the old document served before copies folded.
    from server.memory.app.loom_search import fanout
    from tests.unit._search_plan import knowledge_plan

    old = _hit("old", "Deploys need two approvals.")
    old.similarity, old.matched_by = 0.62, ["meaning"]
    new = _hit("new", "Approvals are listed on the release page.")
    new.similarity, new.matched_by = 0.18, ["meaning"]
    other = [_hit("other", "One.", chunk=0), _hit("other", "Two.", chunk=1)]
    served = hit_copies.serve(
        _input(dedupe=True, collapse_documents=True),
        [old, *other, new],
        seen=frozenset(),
        replaced={("team", "old"): ("team", "new")},
        lifecycles=None,
    )
    first = KnowledgeSearchOutput(results=served, embedding_model="m")

    async def unwidened(k: int) -> Any:
        raise AssertionError("no hit asks for a wider search")

    got = await fanout._filtered_knowledge(first, unwidened, knowledge_plan(), 5)
    assert [h["source_uri"] for h in got.section["results"]] == ["new", "other"]
    assert "below_floor_dropped" not in got.section
    # The passages one hit per document folded, by ref, for the answer's count.
    assert got.documents_folded == {other[0].ref: 1}


def test_the_floor_keeps_a_hit_one_of_whose_copies_clears_it() -> None:
    # Fails when a folded hit is judged by its own rank alone, or a hit none of whose
    # copies clears the floor is kept.
    from server.memory.app.loom_search import fanout

    low = (0.1, ("meaning",))
    hits = [{"ref": ref, "similarity": 0.1, "matched_by": ["meaning"]} for ref in "abcd"]
    copies = {
        "a": (low, (0.6, ("meaning",))),
        "b": (low, (0.2, ("meaning",))),
        "c": (low, (0.1, ("literal",))),
    }
    section, dropped = fanout.knowledge_above_floor(
        {"results": hits}, 0.3, literal="off", copies=copies
    )
    assert [h["ref"] for h in section["results"]] == ["a", "c"] and dropped == 2


def test_the_unified_search_counts_the_folds_of_the_hits_it_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a copy of a hit the trims after the search left out is counted, or the
    # passages folded into a served hit by document are not.
    from server.core.read_envelope import LegCoverage
    from server.memory.app.loom_search import fanout
    from server.memory.app.loom_search.sections import SectionResult

    counted: list[dict[str, int]] = []
    monkeypatch.setattr(metrics, "record_search_collapsed", counted.append)
    knowledge: dict[str, Any] = {
        "results": [{"ref": "doc:a", "alternates": [{"why": "same_text"}]}, {"ref": "doc:b"}],
        "dedupe_collapsed": {"same_text": 3, "replaced": 1},
    }
    leg = LegCoverage(leg="knowledge", state="searched")
    result = SectionResult(
        "knowledge", knowledge, leg, documents_folded={"doc:b": 2, "doc:trimmed": 4}
    )
    fanout._note_folds_of_served(knowledge, result)
    assert knowledge["dedupe_collapsed"] == {"same_text": 1}
    assert counted == [{"same_text": 1, "document": 2}]
    unfolded: dict[str, Any] = {"results": [{"ref": "doc:b"}], "dedupe_collapsed": {"same_text": 1}}
    fanout._note_folds_of_served(unfolded, None)
    assert "dedupe_collapsed" not in unfolded


def test_the_page_fills_when_every_passage_has_two_copies() -> None:
    # Three copies of each of top_k passages fit in the rows the legs are asked for.
    top_k = 4
    asked = _input(top_k=top_k, dedupe=True)
    rows = knowledge_search.page_rows(asked, 0)
    hits = [
        _hit(f"doc-{i}-{c}", f"passage {i}", namespace=f"ns-{c}")
        for i in range(top_k)
        for c in range(3)
    ][:rows]
    served, folded = _serve(hits, dedupe=True)
    assert len(served) == top_k
    assert all(len(h.alternates) == 2 for h in served)
    assert folded == {"same_text": 2 * top_k}


@pytest.mark.parametrize(
    ("fields", "pool", "rows"),
    [
        ({}, 0, 5),
        ({}, 40, 40),
        ({"dedupe": True}, 0, 15),
        ({"collapse_documents": True}, 0, 15),
        ({"collapse_sections": True}, 0, 15),
        ({"dedupe": True}, 40, 40),
        ({"exclude": ["doc:a", "doc:b"]}, 0, 17),
        ({"dedupe": True, "exclude": ["doc:a"]}, 40, 41),
        ({"order": "recent", "exclude": ["doc:a"]}, 0, 16),
        (
            {"dedupe": True, "date": "created", "since": "2026-01-01T00:00:00Z", "exclude": ["x"]},
            0,
            31,
        ),
    ],
)
def test_the_legs_are_asked_for_rows_past_what_folds(
    fields: dict[str, Any], pool: int, rows: int
) -> None:
    # Fails when a fold, a collapse or a seen ref can leave the page short.
    asked = _input(top_k=5, **{"collapse_sections": False, **fields})
    assert knowledge_search.page_rows(asked, pool) == rows


def test_an_empty_answer_names_no_folds_and_a_folded_one_counts_them() -> None:
    empty = KnowledgeSearchOutput(results=[], embedding_model="m")
    assert "dedupe_collapsed" not in empty.model_dump()
    folded = KnowledgeSearchOutput(
        results=[], embedding_model="m", dedupe_collapsed={"same_text": 2}
    )
    assert folded.model_dump()["dedupe_collapsed"] == {"same_text": 2}


def test_a_hit_with_no_alternates_names_none() -> None:
    assert "alternates" not in _hit("a", "x").model_dump()


def test_fresh_at_reads_the_source_time_then_the_write_time() -> None:
    hit = _hit("a", "x", modified="not a time")
    hit.ingested_at = datetime(2026, 2, 1, tzinfo=UTC)
    assert hit_copies.fresh_at(hit) == datetime(2026, 2, 1, tzinfo=UTC)
    hit.source_modified_at = "2026-03-01T00:00:00+02:00"
    assert hit_copies.fresh_at(hit) == datetime(2026, 2, 28, 22, tzinfo=UTC)


async def test_a_search_folds_copies_by_what_the_head_read(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fails when the fold runs before the documents are read (the link and the title come
    # from the row), or the answer does not count the folds.
    from tests.unit.test_knowledge_search_evidence import _chunk, _row, _search

    rows = [
        _row("docs/a.md", {}, source_link=LINK),
        _row("docs/b.md", {}, source_link=LINK + "/"),
        _row("docs/c.md", {}),
    ]
    chunks = [_chunk("docs/a.md"), _chunk("docs/b.md", at=5), _chunk("docs/c.md", at=9)]
    out = await _search(monkeypatch, rows, chunks, dedupe=True)
    assert [h.source_uri for h in out.results] == ["docs/a.md", "docs/c.md"]
    [alt] = out.results[0].alternates
    assert (alt.source_uri, alt.title, alt.why) == ("docs/b.md", "Doc docs/b.md", "same_link")
    assert out.dedupe_collapsed == {"same_link": 1}

    out = await _search(monkeypatch, rows, chunks)
    assert [h.source_uri for h in out.results] == ["docs/a.md", "docs/b.md", "docs/c.md"]
    assert "dedupe_collapsed" not in out.model_dump()


async def test_a_search_serves_the_replacement_of_a_replaced_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import links_read
    from tests.unit.test_knowledge_search_evidence import _chunk, _row, _search
    from tests.unit.test_links_read_replaces import _link

    asked: list[list[tuple[str, str]]] = []

    async def replaces_naming(org: str, docs: list[tuple[str, str]]) -> list[Any]:
        asked.append(sorted(docs))
        return [_link(("team", "docs/new.md"), ("team", "docs/old.md"), version=1)]

    monkeypatch.setattr(links_read, "replaces_naming", replaces_naming)
    rows = [_row("docs/old.md", {}), _row("docs/new.md", {})]
    chunks = [_chunk("docs/old.md"), _chunk("docs/new.md", at=5)]
    out = await _search(monkeypatch, rows, chunks, dedupe=True)
    assert [h.source_uri for h in out.results] == ["docs/new.md"]
    assert [(a.source_uri, a.why) for a in out.results[0].alternates] == [
        ("docs/old.md", "replaced")
    ]
    assert asked == [[("team", "docs/new.md"), ("team", "docs/old.md")]]
    # Ordered by date, the links are not read.
    await _search(monkeypatch, rows, chunks, dedupe=True, order="recent")
    assert len(asked) == 1


async def test_a_replacer_withheld_since_the_legs_ranked_replaces_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the replaces links read on the head before `fill` took a copy off it name
    # a replacer that is no hit: the replaced document would rank as replaced and lose the
    # keep to a later copy of its text.
    from server.knowledge.app import copy_freshness, links_read
    from tests.unit.test_knowledge_search_evidence import _chunk, _row, _search
    from tests.unit.test_links_read_replaces import _link

    async def replaces_naming(org: str, docs: list[tuple[str, str]]) -> list[Any]:
        return [_link(("team", "docs/new.md"), ("team", "docs/old.md"), version=1)]

    class _ReplacerHeld(copy_freshness.Withheld):
        """Hides the replacer alone; with every field empty, `kept` reads no tags and asks
        only `hides_address`."""

        def hides_address(self, namespace: str, source_uri: str, *, tags: Collection[str]) -> bool:
            return source_uri == "docs/new.md"

    async def withheld_for(org: str, pairs: Any, **_k: Any) -> copy_freshness.Withheld:
        return _ReplacerHeld()

    monkeypatch.setattr(links_read, "replaces_naming", replaces_naming)
    # What `fill` reads, and `kept_at` too should the page read rows through it.
    monkeypatch.setattr(copy_freshness, "withheld_for", withheld_for)
    uris = ("docs/old.md", "docs/new.md", "docs/copy.md")
    rows = [_row(uri, {}) for uri in uris]
    chunks = [_chunk("docs/old.md"), _chunk("docs/new.md", at=5), _chunk("docs/copy.md")]
    out = await _search(monkeypatch, rows, chunks, dedupe=True)
    assert [h.source_uri for h in out.results] == ["docs/old.md"]
    assert [(a.source_uri, a.why) for a in out.results[0].alternates] == [
        ("docs/copy.md", "same_text")
    ]


async def test_a_page_by_date_reads_no_grades_of_its_head_to_fold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when an order by date reads the archives of the whole head for `dedupe`: its
    # fold keeps the first copy and compares no grade, so only the page's are read.
    from server.knowledge.app import lifecycle
    from tests.unit.test_knowledge_search_evidence import _chunk, _row, _search

    uris = ("docs/a.md", "docs/b.md", "docs/c.md")
    rows = [_row(uri, {}) for uri in uris]
    chunks = [_chunk("docs/a.md"), _chunk("docs/b.md"), _chunk("docs/c.md", at=5)]
    out = await _search(monkeypatch, rows, chunks, dedupe=True, order="recent", lifecycle="include")
    assert [h.source_uri for h in out.results] == ["docs/a.md", "docs/c.md"]
    read = lifecycle.read
    assert isinstance(read, AsyncMock)
    assert [len(call.args[1]) for call in read.await_args_list] == [2]
