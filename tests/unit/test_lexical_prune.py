"""The postings ranking of knowledge.search aggregates a token in more than half the
chunks only at the candidates its rarer tokens rank best, and keeps that window only when
a bound proves it the full ranking's first window. The leg's statements run on
clickhouse-local over the production table definitions, with the postings the
migration's view wrote, and each page is held to the one the full statement gives."""

from __future__ import annotations

import dataclasses
import math
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import bm25
from server.core.vectors import quantized_setting
from server.core.vectors.index import state as index_state
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import lexical_leg, search
from server.knowledge.store import chunk_terms
from tests.unit import clickhouse_local
from tests.unit.test_lexical_postings_rank import (
    POSTINGS_RANKING,
    _chunk,
    _db,
    _filters,
    _Kept,
    _q,
    _retire,
    _vector,
)

pytestmark = pytest.mark.skipif(
    not clickhouse_local.CLICKHOUSE, reason="clickhouse binary not installed"
)

# Words by the share of the chunks that hold each: most, some, few.
COMMON = ("common", "usual", "plain")
MIDDLE = ("deploy", "window", "rollback", "ledger", "quorum")
RARE = tuple(f"rare{i:02d}" for i in range(10))


@pytest.fixture(autouse=True)
def _a_process_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing kept from another test, and the statement that orders a tie group runs
    as a plain scan, whose order is exact."""
    index_state.reset_cache()
    knowledge_bm25.reset_cache()
    monkeypatch.setattr(quantized_setting, "_quantized_codes_supported", False)


@pytest.fixture
def outcomes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The `outcome` of each `loom.knowledge.lexical_prune` count the leg made."""
    seen: list[str] = []

    def add(name: str, n: int, attributes: dict[str, str] | None = None) -> None:
        if name == "lexical_prune":
            seen.append((attributes or {})["outcome"])

    monkeypatch.setattr(lexical_leg, "_add", add)
    return seen


def _pruned(ch: _Kept) -> list[tuple[str, dict[str, Any]]]:
    """Each pruned ranking sent, with its parameters."""
    return [(sql, params) for sql, params in ch.sent if "AS outside" in sql]


def _full(ch: _Kept) -> list[tuple[str, dict[str, Any]]]:
    """Each full ranking sent, with its parameters."""
    return [
        (sql, params)
        for sql, params in ch.sent
        if POSTINGS_RANKING in sql and "lexical_bits FROM" in sql
    ]


async def _full_page(
    monkeypatch: pytest.MonkeyPatch, q: search.HybridSearchQuery, ch: _Kept
) -> lexical_leg.LexicalPage:
    """The page the full statement alone ranks: no token is skipped."""
    with monkeypatch.context() as patch:
        patch.setattr(lexical_leg, "_SKIPPED_BELOW", -math.inf)
        return await lexical_leg._postings_page(q, ch)


def _words(rng: random.Random) -> list[str]:
    """One chunk's words: each common word mostly, a middle word sometimes, a rare one
    seldom, filler that varies the length, and each of the two words the `every_token`
    and `contains` filters name in half the chunks."""
    words: list[str] = []
    for word in COMMON:
        words += [word] * (rng.randint(1, 3) if rng.random() < 0.8 else 0)
    for word in MIDDLE:
        words += [word] * (rng.randint(1, 4) if rng.random() < 0.25 else 0)
    if rng.random() < 0.35:
        words += [rng.choice(RARE)] * rng.randint(1, 3)
    words += ["filler"] * rng.randint(0, 12)
    words += ["alpha"] * (rng.random() < 0.5)
    words += ["beta"] * (rng.random() < 0.5)
    rng.shuffle(words)
    return words


def _corpus(rng: random.Random) -> tuple[list[str], list[list[str]]]:
    """Ninety chunks in thirty documents with what each filter of a search tells apart,
    nine of them one text, so their scores tie; and each live chunk's words. A second
    namespace holds the rarest words more often than any chunk of the first."""
    stamp = datetime.now(UTC).replace(microsecond=0)
    chunks, held = [], []
    tied = ["deploy", "common", "rare00", "filler", "filler"]
    for i in range(90):
        doc = i // 3
        words = tied if i % 11 == 0 else _words(rng)
        held.append(words)
        chunks.append(
            _chunk(
                f"{'guides' if doc % 2 else 'notes'}/doc{doc:02d}",
                " ".join(words),
                idx=i % 3,
                user_id="-" if doc % 3 else "alice",
                session_id="s1" if doc % 4 == 0 else "-",
                tags=(("red",), ("blue",), ("red", "blue"), ())[doc % 4],
                fmt=("markdown", "sql", "")[doc % 3],
                block_type=("sql_statement", "")[doc % 2],
                source_class=("", "imported")[doc % 2],
                age_days=doc,
                dated=(stamp - timedelta(days=doc)).isoformat(),
                vector=_vector(rng),
            )
        )
    foreign = [
        _chunk(f"other/doc{i}", " ".join([*RARE, *MIDDLE] * 3), ns="m", vector=_vector(rng))
        for i in range(4)
    ]
    return chunks + foreign, held


def _idfs(tokens: list[str], held: list[list[str]], *, n: int) -> list[float]:
    """Each token's weight from its document frequency over `held` and a corpus of `n`."""
    return [bm25.idf(sum(token in words for words in held), n) for token in tokens]


@pytest.mark.parametrize("seed", [1232, 1189])
async def test_pruned_pages_equal_the_full_ranking_s(
    seed: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcomes: list[str]
) -> None:
    """A random corpus with a few words in most chunks, searched for random mixes of
    common, middle and rare words under each filter of a search, with: statistics read
    before a third of the documents were retired, so a frequency is above the corpus
    size; a corpus size half and twice the true one; candidates fewer than the limit
    and cut by it; and six live chunks of one score. Fails when a page ranked through the
    candidates differs from the full statement's in a hit, its order or a score's bits,
    or holds a chunk of another namespace; when a filter keeps no chunk; when no case
    kept a pruned window; or when none fell back."""
    rng = random.Random(seed)
    chunks, held = _corpus(rng)
    ch = _db(tmp_path, after=chunks)
    # A third of the documents are retired after their postings were written.
    ch.create(*[_retire(f"{'guides' if d % 2 else 'notes'}/doc{d:02d}") for d in range(0, 30, 3)])
    live = [words for i, words in enumerate(held) if (i // 3) % 3]
    filters = _filters()
    rng.shuffle(filters)
    compared = 0
    for case, narrowed in enumerate([*filters, {}, {}, {}, {}, {}, {}]):
        tokens = rng.sample(COMMON, rng.randint(1, 2)) + rng.sample(MIDDLE, rng.randint(1, 2))
        tokens += rng.sample(RARE, rng.randint(0, 2))
        rng.shuffle(tokens)
        if "every_token" in narrowed:
            tokens = ["alpha", *tokens]
        # The statistics a search holds: of this moment, of before the retirements
        # (every common word is then in more chunks than the corpus counts), or with a
        # corpus size that is stale either way.
        idfs = (
            _idfs(tokens, live, n=len(live)),
            _idfs(tokens, held, n=len(live)),
            _idfs(tokens, live, n=len(live) // 2),
            _idfs(tokens, live, n=2 * len(live)),
        )[case % 4]
        monkeypatch.setattr(chunk_terms, "CANDIDATES", (6, 12, 40)[case % 3])
        q = _q(tokens, top_k=(2, 3)[case % 2], idfs=idfs, **narrowed)
        page = await lexical_leg._postings_page(q, ch)
        full = await _full_page(monkeypatch, q, ch)
        assert page.hits and page.hits == full.hits, (narrowed, tokens, idfs)
        assert [h.lexical_score.hex() for h in page.hits] == [
            h.lexical_score.hex() for h in full.hits
        ]
        assert all(h.namespace == "n" for h in page.hits)
        compared += len(page.hits)
    # The cases together scored chunks, kept pruned windows and fell back.
    kept = [o for o in outcomes if o != "full"]
    assert compared > 20 and kept.count("pruned") >= 3 and kept.count("fallback") >= 2, outcomes


def _fixed(word: str, count: int, *more: str, length: int = 12) -> str:
    """A chunk of `length` words that holds `word` `count` times and `more`."""
    return " ".join([word] * count + list(more) + ["filler"] * (length - count - len(more)))


async def test_the_fallback_runs_when_the_bound_does_not_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcomes: list[str]
) -> None:
    """The two candidates fill the window of a page of one, and a chunk that is not a
    candidate holds the common word often enough to outrank both. Fails when the
    window read from the candidates is returned: the page would lack that chunk. The
    full statement runs in the same request, after the pruned one, for the same
    window, and the search is counted as a fallback."""
    chunks = [
        _chunk("first", _fixed("rare00", 6)),
        _chunk("second", _fixed("rare00", 4)),
        _chunk("outside", _fixed("rare00", 3, *["common"] * 6)),
        _chunk("low", _fixed("rare00", 1)),
    ]
    ch = _db(tmp_path, after=chunks)
    monkeypatch.setattr(chunk_terms, "CANDIDATES", 2)
    q = _q(["rare00", "common"], top_k=1, idfs=[2.0, 0.5], avgdl=12.0)
    page = await lexical_leg._postings_page(q, ch)
    assert [h.source_uri for h in page.hits] == ["outside"]
    assert outcomes == ["fallback"]
    [(_, pruned)], [(_, full)] = _pruned(ch), _full(ch)
    assert pruned["window"] == full["window"] == 2 and "after_bits" not in full
    sent = [sql for sql, _ in ch.sent if "lexical_bits" in sql]
    assert "AS outside" in sent[0] and "AS outside" not in sent[1]
    assert page.hits == (await _full_page(monkeypatch, q, ch)).hits


async def test_a_term_with_a_negative_idf_adds_nothing_to_the_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcomes: list[str]
) -> None:
    """A skipped word of negative weight lowers the two candidates that hold it below a
    chunk that is not a candidate and lacks it. Fails when the word's weight is taken
    off the bound: the window of the candidates would then pass for the ranking's and
    the page would lack that chunk. The bound is the lowest candidate's score by the
    essential word, and with a positive weight it is that plus 2.2 times the weight."""
    chunks = [
        _chunk("a", _fixed("rare00", 6)),
        _chunk("b", _fixed("rare00", 4, *["common"] * 5)),
        _chunk("c", _fixed("rare00", 3, *["common"] * 5)),
        _chunk("d", _fixed("rare00", 2)),
    ]
    ch = _db(tmp_path, after=chunks)
    monkeypatch.setattr(chunk_terms, "CANDIDATES", 3)
    q = _q(["rare00", "common"], top_k=1, idfs=[2.0, -0.5], avgdl=12.0)
    params = (
        {"org": "o", "nss": ["n"], "model": q.embedding_model}
        | chunk_terms.token_params(q.tokens)
        | {"idfs": q.idfs, "avgdl": q.avgdl}
    )
    # The candidates' scores by the essential word alone: the third is the bound.
    by_rare = await chunk_terms.ranked(
        ch, params | chunk_terms.token_params(["rare00"]) | {"idfs": [2.0]}, tokens=1, window=3
    )
    lowest = float(by_rare[-1]["lexical"])
    rows = await chunk_terms.ranked_pruned(ch, params, tokens=2, skipped=[1], window=2)
    assert len(rows) == 2
    assert all(lowest <= float(r["outside"]) <= lowest * (1 + 1e-8) for r in rows)
    weighted = await chunk_terms.ranked_pruned(
        ch, params | {"idfs": [2.0, 0.25]}, tokens=2, skipped=[1], window=2
    )
    assert float(weighted[0]["outside"]) == pytest.approx(lowest + 2.2 * 0.25, rel=1e-6)

    page = await lexical_leg._postings_page(q, ch)
    assert [h.source_uri for h in page.hits] == ["a"]
    two = dataclasses.replace(q, top_k=2)
    monkeypatch.setattr(chunk_terms, "CANDIDATES", 4)
    assert [h.source_uri for h in (await lexical_leg._postings_page(two, ch)).hits] == ["a", "d"]
    assert outcomes[0] == "fallback"


async def test_a_query_of_common_terms_only_runs_the_full_statement_once(
    tmp_path: Path, outcomes: list[str]
) -> None:
    """A query whose every word is in more than half the chunks, one whose every word
    is rarer, and one whose window is larger than the candidates. Fails when any of
    them sends the pruned statement, whose bound cannot hold or saves nothing, or sends
    the full statement twice."""
    rng = random.Random(5)
    chunks, held = _corpus(rng)
    ch = _db(tmp_path, after=chunks)
    cases = [
        (["common", "usual"], 3),
        (["deploy", "rare01"], 3),
        (["common", "deploy"], chunk_terms.CANDIDATES),
    ]
    for tokens, top_k in cases:
        ch.sent.clear()
        q = _q(tokens, top_k=top_k, idfs=_idfs(tokens, held, n=len(held)))
        page = await lexical_leg._postings_page(q, ch)
        assert page.hits and not _pruned(ch) and len(_full(ch)) == 1, tokens
    assert outcomes == ["full"] * 3


async def test_the_skipped_terms_are_aggregated_only_at_the_candidates_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcomes: list[str]
) -> None:
    """Twelve chunks hold the common word alone and three hold the rare one. Fails when
    the pruned statement aggregates a posting of the common word outside the three
    candidates' ids, when its candidates are chosen by a skipped word, or when either
    of its reads lacks the request's scope, `shared_only` or key set."""
    chunks = [_chunk(f"only{i:02d}", _fixed("common", 3 + i % 4)) for i in range(12)]
    chunks += [
        _chunk(f"held{i}", _fixed("rare00", 3 - i, "common"), tags=("red",)) for i in range(3)
    ]
    ch = _db(tmp_path, after=chunks)
    q = _q(["common", "rare00"], top_k=1, idfs=[0.1, 3.0], avgdl=12.0)
    page = await lexical_leg._postings_page(q, ch)
    assert [h.source_uri for h in page.hits] == ["held0"] and outcomes == ["pruned"]
    [(sql, params)] = _pruned(ch)
    assert not _full(ch)
    assert params["essential"] == ["rare00"] and params["essential_idfs"] == [3.0]
    assert params["skipped_idfs"] == [0.1] and params["candidates"] == chunk_terms.CANDIDATES
    scope = "org = {org:String} AND namespace IN {nss:Array(String)} AND term IN "
    # One read names every token, and it is cut to the candidates' ids; the candidates
    # are read by the essential tokens alone.
    assert sql.count("FROM loom.chunk_terms") == 2
    assert (
        f"WHERE {scope}{{toks:Array(String)}} AND (version_id, chunk_idx) IN ("
        f"SELECT version_id, chunk_idx FROM loom.chunk_terms WHERE {scope}"
        "{essential:Array(String)} AND version_id NOT IN (SELECT version_id "
        "FROM loom.chunk_supersessions"
    ) in sql
    assert sql.count("{toks:Array(String)}") == 1
    rows = await chunk_terms.ranked_pruned(ch, params, tokens=2, skipped=[0], window=20)
    held = await chunk_terms.keys(ch, "o", ["n"], [lexical_leg._id(r) for r in rows])
    assert sorted(key[1] for key in held.values()) == ["held0", "held1", "held2"]

    # `shared_only` is on both reads; a filter is a key set of the candidates' read.
    ch.sent.clear()
    narrowed = dataclasses.replace(q, shared_only=True, tags=["red"])
    assert (await lexical_leg._postings_page(narrowed, ch)).hits == page.hits
    [(sql, params)] = _pruned(ch)
    assert sql.count("AND shared = 1") == 2 and sql.count("hasAny(tags, {tags:Array(String)})") == 1
    assert "{essential:Array(String)} AND version_id NOT IN" in sql
