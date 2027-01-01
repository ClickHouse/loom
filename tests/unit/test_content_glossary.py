"""The glossary leg of a content search (server/knowledge/{domain,app}/content_glossary.py
and its parts of server/knowledge/{domain,store,app}/content_search.py). On
clickhouse-local: the candidate statement scores a matched definition's other names as the
term's words, keeps a passage the names alone found only when it holds a whole name the
query does not, and returns at most the page's quarter of those apart; completion scores as
the statement does. On fakes: the settings and when the leg runs, the match beside scope
resolution and the embeds and its wait, the query's term statistics read at once and the
names' words once the match settles, the first `content_glossary_names_max` names, the
governed definitions alone, a disputed name, completion's share of glossary-only rows, the
page's quarter and its refill when a glossary-only passage holds no whole name, one
statement a shard, and the decision the cell's glossary pass shares.
tests/integration/test_content_search_pg.py runs the leg on ClickHouse and Postgres."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import time
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import bm25, pg
from server.core.errors import AuthInsufficientError, BackendUnavailableError
from server.knowledge.app import content_bm25, content_glossary, glossary_search
from server.knowledge.app import content_search as app
from server.knowledge.domain import content_glossary as leg_domain
from server.knowledge.domain import content_postings as postings
from server.knowledge.domain import content_search as domain
from server.knowledge.domain.content_postings import (
    Hit,
    PairRead,
    ScopeStats,
    Summed,
    TermRead,
    TermStats,
)
from server.knowledge.domain.content_search import Fused
from server.knowledge.domain.segments import Segment
from server.knowledge.store import content_search as store
from server.knowledge.store import source_keys
from server.knowledge.store.content_search import HeadCheck, ShardAnswer
from server.memory.app.search.term_leg import NamedDefinitions
from server.memory.domain.definition_check import SharedDefinition
from server.observability import degradations
from server.settings import settings
from server.settings.catalog import KnowledgeSettings
from tests.unit import clickhouse_local
from tests.unit.test_content_search import (
    LEXICAL,
    NS,
    ORG,
    SearchShard,
    _entry,
    _insert,
    _scope,
    _Search,
)
from tests.unit.test_live_settings import LIVE_FIELDS
from tests.unit.test_vector_leg import ANA, _doc, _wide

needs_ch = pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs clickhouse")

ERASURE, LEDGER = postings.term_id("erasure"), postings.term_id("ledger")
QUILL, OTHER = postings.term_id("quillfeather"), postings.term_id("other")
TERM = {"term": "erasure ledger", "aliases": ["Quillfeather"]}


@pytest.fixture
def shard(tmp_path: Any) -> SearchShard:
    return SearchShard(tmp_path)


def _definition(key: str, value: dict[str, Any], sha: str = "a" * 64) -> SharedDefinition:
    return SharedDefinition(key, value, ("acme", "docs"), datetime.now(UTC), "event-1", 3, sha)


def _named(*definitions: SharedDefinition) -> NamedDefinitions:
    names = {d.memory_key: [d.value["term"], *d.value.get("aliases", [])] for d in definitions}
    return NamedDefinitions("complete", list(definitions), names)


# -- settings -------------------------------------------------------------------------------


def test_the_leg_and_its_names_cap_are_live_catalog_settings() -> None:
    fields = KnowledgeSettings.model_fields
    assert fields["content_search_glossary"].default is True
    assert fields["content_glossary_names_max"].default == 8
    assert {"content_search_glossary", "content_glossary_names_max"} <= LIVE_FIELDS


# -- the names ------------------------------------------------------------------------------


def test_a_name_the_query_holds_is_scored_as_the_terms_words() -> None:
    by_term = leg_domain.synonyms(
        "erasure ledger", ["erasure ledger", "Quillfeather"], ["erasure ledger"], ["Quillfeather"]
    )
    by_alias = leg_domain.synonyms(
        "Quillfeather", ["erasure ledger", "Quillfeather"], ["Quillfeather"], ["erasure ledger"]
    )
    assert by_term is not None and by_alias is not None
    # Either way the leg scores the term's words, and an occurrence of the alias counts as
    # one of each; a passage the names alone found must hold a name the query does not.
    assert by_term.scored == by_alias.scored == (ERASURE, LEDGER)
    assert by_term.names == by_alias.names == ((QUILL,),)
    assert (by_term.sought, by_term.plain) == ((("Quillfeather", (QUILL,)),), (ERASURE, LEDGER))
    assert by_alias.sought == (("erasure ledger", (ERASURE, LEDGER)),)
    assert by_alias.plain == (QUILL,)
    # Nothing left to look for adds nothing.
    assert leg_domain.synonyms("erasure ledger", ["erasure ledger", "EL"], [], []) is None


PROJECT, PHOENIX = postings.term_id("project"), postings.term_id("phoenix")
MIGRATION = (postings.term_id("payment"), postings.term_id("migration"))


def _one_namespace(chunks: int, length: int, held: dict[int, TermStats]) -> ScopeStats:
    """A scope of namespace NS alone, of `chunks` chunks of `length` words, holding `held`."""
    terms = {t: {NS: s} for t, s in held.items()}
    return ScopeStats(chunks, length, terms, (NS,), {(NS, 1): chunks})


@pytest.mark.parametrize(
    ("kept", "query"),
    [
        (["Project Phoenix", "Phoenix", "payment migration"], "Phoenix"),
        (["Project Phoenix", "Phoenix", "payment migration"], "payment migration"),
        (["Phoenix", "Project Phoenix", "payment migration"], "payment migration"),
    ],
)
def test_a_name_that_shares_a_word_with_the_term_adds_nothing(kept: list[str], query: str) -> None:
    """A short form inside the term, or a long form around it, is already counted by the
    word it shares: adding its occurrences would count a passage that says the term twice,
    and its document frequency would count the word's twice. "payment migration", which
    shares no word, still adds both."""
    held = glossary_search.held_names(query, kept)
    leg = leg_domain.synonyms(query, kept, held, glossary_search.other_names(kept, held))
    assert leg is not None
    assert leg.names == (MIGRATION,)
    held_terms = {t: TermStats(n, ((0, 0, n),)) for t, n in ((PROJECT, 4), (PHOENIX, 6))}
    held_terms |= {t: TermStats(1, ((0, 0, 1),)) for t in MIGRATION}
    base = Summed(10, 10.0, {t: 9.0 for t in leg.terms()})
    idfs = leg_domain.summed(base, _one_namespace(10, 100, held_terms), leg).idfs
    dfs = {PROJECT: 4, PHOENIX: 6}
    assert {t: idfs[t] for t in leg.words} == {t: bm25.idf(dfs[t] + 1, 10) for t in leg.words}
    # A passage that says "Project Phoenix" once holds no other name.
    counts = {PROJECT: 1, PHOENIX: 1}
    assert leg.occurrences(lambda t: counts.get(t, 0)) == 0


ARR, ANNUAL = postings.term_id("arr"), postings.term_id("annual")
RECURRING = (postings.term_id("recurring"), postings.term_id("revenue"))


@pytest.mark.parametrize("query", ["ARR growth", "annual recurring revenue growth"])
def test_a_name_that_holds_another_names_words_adds_nothing(query: str) -> None:
    """A passage that says "annual recurring revenue" says "recurring revenue" too: the
    long form would count it twice, in its occurrences, in the term's document frequency
    and in the statement's names. The shorter name alone counts it, once."""
    kept = ["ARR", "annual recurring revenue", "recurring revenue"]
    held = glossary_search.held_names(query, kept)
    leg = leg_domain.synonyms(query, kept, held, glossary_search.other_names(kept, held))
    assert leg is not None
    assert leg.words == (ARR,) and leg.names == (RECURRING,)
    counts = {ANNUAL: 1, RECURRING[0]: 1, RECURRING[1]: 1}
    assert leg.occurrences(lambda t: counts.get(t, 0)) == 1
    held_terms = {ARR: TermStats(2, ((0, 0, 2),))}
    held_terms |= {t: TermStats(3, ((0, 0, 3),)) for t in (ANNUAL, *RECURRING)}
    base = Summed(10, 10.0, {t: 9.0 for t in leg.terms()})
    idfs = leg_domain.summed(base, _one_namespace(10, 100, held_terms), leg).idfs
    assert idfs[ARR] == bm25.idf(2 + 3, 10)
    assert leg_domain.statement_names(leg.names, leg.terms()) == [list(RECURRING)]


def _stats() -> ScopeStats:
    """Five chunks, erasure in two, ledger in two, Quillfeather in one, none in two of them."""
    held = {t: TermStats(n, ((0, 0, n),)) for t, n in ((ERASURE, 2), (LEDGER, 2), (QUILL, 1))}
    return _one_namespace(5, 50, held)


def test_a_words_document_frequency_counts_the_chunks_of_the_word_or_another_name() -> None:
    leg = leg_domain.synonyms(
        "erasure ledger", ["erasure ledger", "Quillfeather"], ["erasure ledger"], ["Quillfeather"]
    )
    assert leg is not None
    base = Summed(5, 10.0, {t: 9.0 for t in leg.terms()})
    found = leg_domain.summed(base, _stats(), leg)
    assert found.idfs == {ERASURE: bm25.idf(3, 5), LEDGER: bm25.idf(3, 5)}
    assert (found.n, found.avgdl) == (5, 10.0)


# -- the candidate statement ----------------------------------------------------------------


def _chunk(doc: int, counts: dict[int, int]) -> list[Any]:
    """Doc `doc`'s chunk of 10 words holding each term of `counts` that many times."""
    return [
        postings.Posting(ORG, NS, t, 0, doc, 100 + doc, 0, n, 10, 1, 0, 0)
        for t, n in counts.items()
    ]


async def _scores(shard: SearchShard, leg: leg_domain.Synonyms, room: int = 5) -> dict[int, Any]:
    """Each lexical row of a statement with `leg`, by document: (score, named)."""
    idfs = leg_domain.summed(Summed(5, 10.0, {t: 0.0 for t in leg.terms()}), _stats(), leg).idfs
    reads = [TermRead(NS, t) for t in leg.terms()]
    sql, params, _ = store.candidate_sql(
        ORG, [NS], [], {}, _scope(ANA), reads, idfs, 10.0,
        keep=10, lexical=10, coarse=8, synonyms=leg, room=room,
    )  # fmt: skip
    client: Any = shard
    found = await store.candidates(client, 1, ORG, sql, params, {})
    return {h.doc_key8: (h.score, h.named) for h in found.lexical}


@needs_ch
async def test_another_names_occurrences_score_as_the_terms_words(shard: SearchShard) -> None:
    _wide(shard, [1], 5)
    rows = [
        _chunk(1, {ERASURE: 2, LEDGER: 2}),
        _chunk(2, {QUILL: 2}),
        _chunk(3, {ERASURE: 1}),
        _chunk(4, {LEDGER: 1}),
        _chunk(5, {OTHER: 1}),
    ]
    _insert(shard, "postings", [p for chunk in rows for p in chunk])
    kept = ["erasure ledger", "Quillfeather"]
    by_term = leg_domain.synonyms("erasure ledger", kept, ["erasure ledger"], ["Quillfeather"])
    by_alias = leg_domain.synonyms("Quillfeather", kept, ["Quillfeather"], ["erasure ledger"])
    assert by_term is not None and by_alias is not None
    term = await _scores(shard, by_term)
    # Doc 2, which says Quillfeather twice, scores as doc 1, which says erasure and ledger
    # twice each, and only the names found it.
    want = 2 * bm25.term(2.0, bm25.idf(3, 5), dl=10, avgdl=10.0)
    assert term[1] == (pytest.approx(want), 0) and term[2] == (pytest.approx(want), 1)
    assert sorted(term) == [1, 2, 3, 4]
    # Naming the alias scores every passage the term finds alike, but those the names alone
    # found that hold no whole name the query does not: docs 3 and 4 hold one word each.
    alias = await _scores(shard, by_alias)
    assert sorted(alias) == [1, 2]
    assert alias[1][0] == pytest.approx(term[1][0]) and alias[2][0] == pytest.approx(term[2][0])
    assert (alias[1][1], alias[2][1]) == (1, 0)
    # Completion from each chunk's terms scores the same.
    words = [ERASURE & 0xFFFFFFFF, LEDGER & 0xFFFFFFFF, QUILL & 0xFFFFFFFF]
    idfs = {ERASURE: bm25.idf(3, 5), LEDGER: bm25.idf(3, 5)}
    hit = Hit(NS, 2, 102, 0, 1, 0, 0, 0.0)
    done = domain.complete(hit, 1, _doc(2), words, [0, 0, 2], 10, idfs=idfs, avgdl=10.0,
                           synonyms=by_term)  # fmt: skip
    assert done.score == pytest.approx(want) and done.named
    lone = domain.complete(hit, 1, _doc(3), words, [1, 0, 0], 10, idfs=idfs, avgdl=10.0,
                           synonyms=by_alias)  # fmt: skip
    assert lone.score == 0.0 and lone.named


@needs_ch
async def test_the_statement_returns_at_most_the_quarter_of_the_names_alone_apart(
    shard: SearchShard,
) -> None:
    _wide(shard, [1], 30)
    # Twelve chunks say only Quillfeather, three times each, and outscore the eight that say
    # erasure once.
    rows = [_chunk(d, {QUILL: 3}) for d in range(1, 13)]
    rows += [_chunk(d, {ERASURE: 1}) for d in range(13, 21)]
    _insert(shard, "postings", [p for chunk in rows for p in chunk])
    leg = leg_domain.synonyms(
        "erasure ledger", ["erasure ledger", "Quillfeather"], ["erasure ledger"], ["Quillfeather"]
    )
    assert leg is not None
    found = await _scores(shard, leg, room=5)
    named = sorted(d for d, (_, n) in found.items() if n)
    assert named == [1, 2, 3, 4, 5] and sorted(d for d, (_, n) in found.items() if not n) == list(
        range(13, 21)
    )


@needs_ch
async def test_a_passage_a_query_pair_found_is_not_found_by_the_names_alone(
    shard: SearchShard,
) -> None:
    _wide(shard, [1], 5)
    pair = postings.term_id("erasure ledger")
    # Doc 1 holds the query's pair, its words' postings past their reads; doc 2 says only
    # Quillfeather.
    _insert(shard, "pair_postings", _chunk(1, {pair: 2}))
    _insert(shard, "postings", _chunk(2, {QUILL: 2}))
    leg = leg_domain.synonyms(
        "erasure ledger", ["erasure ledger", "Quillfeather"], ["erasure ledger"], ["Quillfeather"]
    )
    assert leg is not None
    idfs = leg_domain.summed(Summed(5, 10.0, {t: 0.0 for t in leg.terms()}), _stats(), leg).idfs
    reads = [TermRead(NS, t) for t in leg.terms()]
    sql, params, _ = store.candidate_sql(
        ORG, [NS], [], {}, _scope(ANA), reads, idfs, 10.0, keep=10, lexical=10, coarse=8,
        synonyms=leg, room=5, pair_reads=[PairRead(NS, pair, 10)], rarer_idfs={pair: 1.0},
        n=5, pair_chunks={pair: 5},
    )  # fmt: skip
    assert params["x_plain"] == [*leg.plain, pair]
    client: Any = shard
    found = {h.doc_key8: (h.score, h.named) for h in (await store.candidates(
        client, 1, ORG, sql, params, {})).lexical}  # fmt: skip
    # The pair, read whole, weighs with its one row against the shard's 5 chunks, its own
    # count alone: the names' occurrences add to the words.
    want = bm25.term(2.0, bm25.idf(1, 5), dl=10, avgdl=10.0)
    assert found[1] == (pytest.approx(want), 0) and found[2][1] == 1


def test_a_statement_without_the_leg_carries_no_second_term_set() -> None:
    sql, params, _ = store.candidate_sql(
        ORG, [NS], [], {}, _scope(ANA), [TermRead(NS, ERASURE)], {ERASURE: 1.0}, 10.0,
        keep=10, lexical=10, coarse=8,
    )  # fmt: skip
    assert "x_names" not in params and "x_names" not in sql and "named" not in params


# -- the search on fakes --------------------------------------------------------------------


class _Glossary:
    """The definitions each namespace names (`defined`), matched by `named_definitions`
    after `delay` seconds, recording each match and when it started; and the namespaces the
    caller may not read (`unread`), refused by the read check."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, fakes: _Search) -> None:
        self.defined: dict[str, NamedDefinitions] = {}
        self.delay = 0.0
        self.matched: list[tuple[str, str, str]] = []
        self.started: list[float] = []
        self.unread: set[str] = set()
        self.withheld: list[str] = []
        self.fakes = fakes

        async def named_definitions(org: str, namespace: str, query: str) -> NamedDefinitions:
            self.started.append(time.monotonic())
            self.matched.append((org, namespace, query))
            await asyncio.sleep(self.delay)
            return self.defined.get(namespace, NamedDefinitions("complete"))

        async def readable_namespaces(org: str, namespace: str, names: list[str]) -> list[str]:
            for name in names:
                if name in self.unread:
                    raise AuthInsufficientError(f"no read of {name}")
            return [namespace, *(n for n in names if n != namespace)]

        def partial(provider: str, effect: str, reason: object = "") -> None:
            self.withheld.append(effect)

        monkeypatch.setattr(glossary_search, "named_definitions", named_definitions)
        monkeypatch.setattr(glossary_search, "readable_namespaces", readable_namespaces)
        monkeypatch.setattr(degradations, "partial", partial)

    def define(self, namespace: str, value: dict[str, Any], sha: str = "a" * 64) -> None:
        self.defined[namespace] = _named(_definition(f"definition/{namespace}", value, sha))

    def statement(self) -> dict[str, Any]:
        """The one candidate statement's parameters."""
        [(_, params)] = self.fakes.sent
        return params


@pytest.fixture
def glossary(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Glossary]:
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1)])
    found = _Glossary(monkeypatch, fakes)
    found.define("docs", TERM)
    yield found


async def _search(g: _Glossary, query: str = "erasure ledger", **kw: Any) -> app.ContentAnswer:
    g.fakes.sent.clear()
    return await app.search(
        "acme", ["docs"], query, frozenset({ANA}), limit=20, lexical_weight=LEXICAL, **kw
    )


@pytest.mark.parametrize(
    ("setting", "asked", "runs"),
    [(False, None, False), (False, True, True), (True, None, True), (True, False, False)],
)
async def test_the_leg_runs_when_asked_or_when_the_setting_is_on(
    glossary: _Glossary, monkeypatch: pytest.MonkeyPatch, setting: bool, asked: Any, runs: bool
) -> None:
    monkeypatch.setattr(settings, "content_search_glossary", setting)
    answer = await _search(glossary, glossary=asked)
    assert bool(glossary.matched) == runs
    assert ("x_names" in glossary.statement()) == runs
    if runs:
        assert answer.glossary is not None and answer.glossary.status == "expanded"
        assert glossary.statement()["x_sought"] == [[QUILL]]
    else:
        assert answer.glossary is None


async def test_the_match_starts_beside_scope_resolution_and_waits_after_the_embeds(
    glossary: _Glossary, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolved: list[float] = []
    real = app.content_directory.resolve

    async def resolve(org: str, namespaces: Sequence[str]) -> Any:
        await asyncio.sleep(0.05)
        resolved.append(time.monotonic())
        return await real(org, namespaces)

    monkeypatch.setattr(app.content_directory, "resolve", resolve)
    monkeypatch.setattr(settings, "memory_term_leg_wait_ms", 100)
    # A match that ends within the wait after a slow embed adds its names.
    glossary.delay, glossary.fakes.delays["embed"] = 0.25, 0.2
    answer = await _search(glossary)
    assert glossary.started[0] < resolved[0]
    assert answer.glossary is not None and answer.glossary.status == "expanded"
    assert glossary.statement()["x_sought"] == [[QUILL]] and answer.coverage == []
    # One that does not is cut: no names, `timed_out`, withheld and a deadline note.
    glossary.delay, glossary.fakes.delays["embed"] = 5.0, 0.0
    started = time.monotonic()
    answer = await _search(glossary)
    assert time.monotonic() - started < 2.0
    assert "x_names" not in glossary.statement()
    assert answer.glossary is not None and answer.glossary.status == "timed_out"
    assert glossary.withheld == ["glossary_withheld"]
    assert [(c.leg, c.reason) for c in answer.coverage] == [("knowledge", "deadline")]


async def test_the_query_terms_statistics_wait_for_neither_the_embeds_nor_the_match(
    glossary: _Glossary,
) -> None:
    """With the embeds and the match both hung past the cut-off, the query's own term
    statistics are read at once: the statement keeps its lexical leg and only the names are
    cut."""
    glossary.delay, glossary.fakes.delays["embed"] = 30.0, 30.0
    started = time.monotonic()
    answer = await _search(glossary)
    assert time.monotonic() - started < 2.0
    params = glossary.statement()
    assert params["x_terms"] and "x_names" not in params
    assert answer.glossary is not None and answer.glossary.status == "timed_out"


@pytest.mark.parametrize(
    ("cut", "how"),
    [(None, None), ("names", "failed"), ("names", "late"), ("query", "failed"), ("query", "late")],
)
async def test_the_names_words_are_read_apart_once_the_match_settles(
    glossary: _Glossary, monkeypatch: pytest.MonkeyPatch, cut: str | None, how: str | None
) -> None:
    """The query's terms are read beside the match and the words the names add once it
    settles. When either read fails or runs past the cut-off, the names are withheld:
    `failed`, or `timed_out` with a deadline note. Without the names' words the statement
    keeps the query's terms; without the query's own it has no lexical leg, and the names'
    words are not read."""
    read: list[list[int]] = []
    fake = content_bm25.scope_stats

    async def scope_stats(org_id: int, scope: Any, terms: Sequence[int], **kw: Any) -> Any:
        read.append(list(terms))
        if (QUILL if cut == "names" else ERASURE) in terms:
            if how == "failed":
                raise BackendUnavailableError("the statistics failed")
            if how == "late":
                await asyncio.sleep(5)
        return await fake(org_id, scope, terms, **kw)

    monkeypatch.setattr(content_bm25, "scope_stats", scope_stats)
    answer = await _search(glossary)
    params = glossary.statement()
    assert answer.glossary is not None
    if cut is None:
        assert read == [[ERASURE, LEDGER], [QUILL]]
        assert params["x_terms"] == [ERASURE, LEDGER] and params["x_names"] == [[QUILL]]
        assert answer.glossary.status == "expanded" and answer.coverage == []
        return
    assert "x_names" not in params and glossary.withheld == ["glossary_withheld"]
    status = "failed" if how == "failed" else "timed_out"
    assert answer.glossary.status == status and answer.glossary.definitions == []
    if cut == "names":
        assert read == [[ERASURE, LEDGER], [QUILL]]
        assert params["x_terms"] == [ERASURE, LEDGER]
        reasons = [] if how == "failed" else [("knowledge", "deadline")]
    else:
        assert read == [[ERASURE, LEDGER]] and "x_terms" not in params
        reason = "input_unavailable" if how == "failed" else "deadline"
        reasons = [("knowledge", reason)]
    assert [(c.leg, c.reason) for c in answer.coverage] == reasons


async def test_completion_takes_at_most_the_pages_quarter_and_margin_of_glossary_only_rows(
    glossary: _Glossary, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each shard sends its best quarter of the page found by the names alone; across the
    shards the completion list keeps that quarter and the page margin, so they take no
    ordinary passage's place."""
    monkeypatch.setattr(settings, "content_page_margin", 2)
    fake = store.candidates

    async def candidates(*a: Any) -> ShardAnswer:
        answer = await fake(*a)
        named = [Hit(NS, d, 1, 0, 1, 0, 0, 10.0 - d / 100, 1) for d in range(2, 32)]
        plain = [Hit(NS, d, 1, 0, 1, 0, 0, 1.0) for d in range(32, 40)]
        return dataclasses.replace(answer, lexical=[*named, *plain])

    taken: list[Hit] = []

    async def complete(org_id: int, hits: Sequence[tuple[int, Hit]], *a: Any) -> list[Any]:
        taken.extend(h for _, h in hits)
        return []

    monkeypatch.setattr(store, "candidates", candidates)
    monkeypatch.setattr(app, "_complete", complete)
    await _search(glossary)
    # A page of 20 serves at most 5 glossary-only passages; 2 more cover those it drops.
    assert [h.doc_key8 for h in taken if h.named] == list(range(2, 9))
    assert [h.doc_key8 for h in taken if not h.named] == list(range(32, 40))


async def test_a_definition_adds_its_first_eight_other_names_a_posting_can_hold(
    glossary: _Glossary,
) -> None:
    aliases = ["EL", *(f"codename{i}" for i in range(12))]
    glossary.define("docs", {"term": "erasure ledger", "aliases": aliases})
    await _search(glossary, "erasure ledger codename3")
    params = glossary.statement()
    # The query holds codename3, and EL is too short to index: neither is looked for.
    kept = [0, 1, 2, 4, 5, 6, 7, 8]
    assert params["x_sought"] == [[postings.term_id(f"codename{i}")] for i in kept]
    # The query's own alias counts as the term's words too.
    names = [[postings.term_id(f"codename{i}")] for i in [3, *kept]]
    assert params["x_names"] == names
    assert params["x_words"] == [ERASURE, LEDGER]


async def test_a_definition_adds_no_name_until_it_is_governed(glossary: _Glossary) -> None:
    """The match reads governed definitions alone, at each search: a drafted one names
    nothing, and the search after its promotion adds its names."""
    glossary.defined["docs"] = NamedDefinitions("complete")
    answer = await _search(glossary)
    assert answer.glossary is not None and answer.glossary.status == "no_match"
    assert "x_names" not in glossary.statement()
    glossary.define("docs", TERM)
    answer = await _search(glossary)
    assert answer.glossary is not None and answer.glossary.status == "expanded"
    assert glossary.statement()["x_sought"] == [[QUILL]]


async def test_a_name_two_namespaces_define_differently_adds_nothing_and_lists_both(
    glossary: _Glossary,
) -> None:
    glossary.define("docs", {"term": "event loop", "aliases": ["Atlas"]}, "a" * 64)
    glossary.define("team", {"term": "thread pool", "aliases": ["Atlas"]}, "b" * 64)
    answer = await _search(glossary, "how does Atlas work", glossary_namespaces=["docs", "team"])
    assert "x_names" not in glossary.statement()
    assert answer.glossary is not None and answer.glossary.status == "ambiguous"
    receipts = [(d.namespace, d.content_sha256) for d in answer.glossary.definitions]
    assert receipts == [("docs", "a" * 64), ("team", "b" * 64)]


async def test_an_unreadable_glossary_namespace_is_refused_before_anything_is_read(
    glossary: _Glossary,
) -> None:
    glossary.unread.add("secret")
    with pytest.raises(AuthInsufficientError):
        await _search(glossary, glossary_namespaces=["docs", "secret"])
    assert not glossary.matched and glossary.fakes.resolved == 0 and not glossary.fakes.sent


async def test_one_candidate_statement_a_shard_with_or_without_the_leg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = [_entry(f"docs{i}", NS + i, 1 + i % 3) for i in range(5)]
    fakes = _Search(monkeypatch, entries)
    g = _Glossary(monkeypatch, fakes)
    g.define("docs0", TERM)
    for asked in (False, True):
        fakes.sent.clear()
        await app.search("acme", [e.namespace for e in entries], "erasure ledger",
                         frozenset({ANA}), limit=20, lexical_weight=LEXICAL,
                         glossary=asked)  # fmt: skip
        assert sorted(s for s, _ in fakes.sent) == [1, 2, 3]
        assert all(("x_names" in p) == asked for _, p in fakes.sent)


async def test_both_searches_take_their_names_from_one_decision(
    glossary: _Glossary, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cell's glossary pass looks for the names the content leg looks for."""
    aliases = [f"codename{i}" for i in range(3)]
    defined = _named(_definition("definition/docs", {"term": "erasure ledger", "aliases": aliases}))
    looked: list[list[str]] = []

    async def added(input: Any, output: Any, names: list[str], room: int) -> Any:
        looked.append(names)
        return [], None

    monkeypatch.setattr(glossary_search, "_added", added)
    input = glossary_search.KnowledgeSearchInput.model_validate(
        {"org": "acme", "namespace": "docs", "query": "codename1 notes", "glossary": True}
    )
    output = glossary_search.KnowledgeSearchOutput(results=[], embedding_model="fake")
    await glossary_search.with_glossary(input, ["docs"], [defined], output)
    match = content_glossary.Match("codename1 notes", ["docs"], [])
    match.decision = glossary_search.decide("codename1 notes", ["docs"], [defined])
    leg = await content_glossary.settle(match, asyncio.get_running_loop().create_future(), 0.0)
    assert leg is not None
    labels = [label for label, _ in leg.sought]
    assert looked == [labels] == [["erasure ledger", "codename0", "codename2"]]


# -- the page -------------------------------------------------------------------------------


def _fused(n: int, *, glossary: bool = False) -> Fused:
    return Fused(1, (NS, _doc(n), 100 + n, 0), 1.0 / (n + 1), None, n + 1, False, 0, glossary)


def _n(f: Fused) -> int:
    return int.from_bytes(f.key[1], "big")


def test_the_walk_serves_at_most_the_quarter_glossary_only_at_their_fused_ranks() -> None:
    fused = [_fused(n, glossary=n < 12) for n in range(40)]
    walk = domain.walk(fused, [f.key for f in fused], checked=40, size=20, room=5)
    assert [_n(f) for f in walk.page] == [0, 1, 2, 3, 4, *range(12, 27)] and not walk.short


async def test_a_refill_never_takes_glossary_only_passages_past_the_quarter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "content_page_margin", 4)
    monkeypatch.setattr(settings, "content_refill_heads", 10)
    fused = [_fused(n, glossary=n < 12) for n in range(60)]
    # The head check refuses two glossary-only candidates and most ordinary ones.
    refused = {1, 3, *range(12, 30)}

    async def check(org_id: int, batch: Sequence[Fused], wanted: int, *a: Any) -> dict[Any, Any]:
        return {f.key: app._Checked(1, {}, ["s"]) for f in batch if _n(f) not in refused}

    async def read_segments(*a: Any) -> None:
        return None

    monkeypatch.setattr(app, "_check", check)
    monkeypatch.setattr(app, "_read_segments", read_segments)
    by_ns = {NS: _entry("docs", NS, 1)}
    found = await app._page(
        ORG, fused, 20, _scope(ANA), HeadCheck(), frozenset(), by_ns, {}, app._Lost(),
        time.monotonic() + 60, room=5,
    )  # fmt: skip
    assert [_n(f) for f in found.page if f.glossary] == [0, 2, 4, 5, 6]
    assert [_n(f) for f in found.page if not f.glossary] == list(range(30, 45))


@contextlib.asynccontextmanager
async def _no_connection() -> Any:
    yield None


def _page_fakes(monkeypatch: pytest.MonkeyPatch, texts: dict[int, str], opened: list[int]) -> None:
    """Head checks that pass every candidate with one segment, source keys that all open,
    and each passage's text by its document from `texts`, recorded in `opened`."""

    async def check(org_id: int, batch: Sequence[Fused], wanted: int, *a: Any) -> dict[Any, Any]:
        head = {"wrapped_key": "00", "source_id": "s", "key_no": 1, "source_uri": "u",
                "title": "t", "tags": [], "source_class": "", "revision": 1}  # fmt: skip
        return {f.key: app._Checked(1, head, [(_n(f), 0, 1, 1, "", 0, "", 0)]) for f in batch}

    async def read_keys(conn: Any, org: str, refs: Any) -> dict[Any, Any]:
        return {ref: "key" for ref in refs}

    def segments_of(rows: Any, *a: Any) -> list[Segment]:
        return [
            Segment(r["chunk"], r["chunk_count"], r["window_start"], r["window_end"], "")
            for r in rows
        ]

    def window_text(rows: Sequence[Segment], i: int) -> str:
        opened.append(rows[0].chunk)
        return texts[rows[0].chunk]

    monkeypatch.setattr(app, "_check", check)
    monkeypatch.setattr(pg, "connection", _no_connection)
    monkeypatch.setattr(source_keys, "read_keys", read_keys)
    monkeypatch.setattr(app.content_seal, "subkeys", lambda source: (source, source))
    monkeypatch.setattr(app.content_seal, "unwrap", lambda key, wrapped: b"k")
    monkeypatch.setattr(app.segments, "opened", segments_of)
    monkeypatch.setattr(app.segments, "window_text", window_text)


def _glossary_scope() -> Any:
    leg = leg_domain.synonyms(
        "erasure ledger", ["erasure ledger", "Quillfeather"], ["erasure ledger"], ["Quillfeather"]
    )
    return app._Scope([_entry("docs", NS, 1)], _scope(ANA), {}, app._NO_LEXICAL, app.ONE,
                      time.monotonic() + 60, leg)  # fmt: skip


async def test_a_glossary_only_passage_holding_no_whole_name_leaves_and_the_page_refills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Passage 0, found by the names alone, says `quill feather`: no whole name. It leaves
    the page, which refills from where its walk stopped, and passage 1, which says
    Quillfeather, is served with its name."""
    monkeypatch.setattr(settings, "content_page_margin", 0)
    texts = {0: "the quill feather", 1: "the Quillfeather notes", 2: "erasure", 3: "ledger"}
    fused = [_fused(0, glossary=True), _fused(1, glossary=True), _fused(2), _fused(3)]
    opened: list[int] = []
    _page_fakes(monkeypatch, texts, opened)
    page, hits = await app._page_stage(
        "acme", fused, 2, _glossary_scope(), HeadCheck(), frozenset(), {}, app._Lost()
    )
    assert [(h.text, h.glossary_name) for h in hits] == [
        ("the Quillfeather notes", "Quillfeather"),
        ("erasure", None),
    ]
    # The refill opens only the passage it adds, and the page is not short.
    assert opened == [0, 2, 1] and not page.short


async def test_a_refilled_glossary_only_passage_holding_no_whole_name_leaves_the_page_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The page refills once: when the passage it adds holds no whole name either, it
    leaves too, and the page, short while the fused list holds more, says so."""
    monkeypatch.setattr(settings, "content_page_margin", 0)
    monkeypatch.setattr(settings, "content_refill_heads", 1)
    texts = {0: "the quill feather", 1: "a quill", 2: "erasure", 3: "ledger", 4: "more"}
    fused = [_fused(0, glossary=True), _fused(1, glossary=True), _fused(2), _fused(3), _fused(4)]
    _page_fakes(monkeypatch, texts, [])
    page, hits = await app._page_stage(
        "acme", fused, 2, _glossary_scope(), HeadCheck(), frozenset(), {}, app._Lost()
    )
    assert [h.text for h in hits] == ["erasure"] and page.short


async def test_a_page_walking_on_runs_only_the_refill_rounds_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "content_refill_rounds", 2)
    checked: list[int] = []

    async def check(org_id: int, batch: Sequence[Fused], wanted: int, *a: Any) -> dict[Any, Any]:
        checked.append(len(batch))
        return {f.key: app._Checked(1, {}, ["s"]) for f in batch}

    async def read_segments(*a: Any) -> None:
        return None

    monkeypatch.setattr(app, "_check", check)
    monkeypatch.setattr(app, "_read_segments", read_segments)
    fused = [_fused(n) for n in range(10)]
    earlier = app._Page([], {}, walked=0, rounds=2)
    by_ns = {NS: _entry("docs", NS, 1)}
    found = await app._page(
        ORG, fused, 5, _scope(ANA), HeadCheck(), frozenset(), by_ns, {}, app._Lost(),
        time.monotonic() + 60, room=1, earlier=earlier,
    )  # fmt: skip
    assert checked == [] and found.short and found.rounds == 2
