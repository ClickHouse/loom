"""knowledge.search's lexical leg ranks a namespace whose postings are complete from
`loom.chunk_terms` and every other namespace from its chunks' text. The leg's own
statements run on clickhouse-local over the production table definitions, with the
postings written by the migration's view, and its pages are held to the ones the text
statement gives over the same chunks."""

from __future__ import annotations

import dataclasses
import random
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import bm25, pg
from server.core.past_time import record_bound_ns
from server.core.vectors import quantized_setting
from server.core.vectors.index import state as index_state
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import copy_freshness, lexical_leg
from server.knowledge.app.search import ChunkHit, HybridSearchQuery
from server.knowledge.domain.chunk_terms import TERM_MAX_BYTES
from server.knowledge.domain.date_range import DateRange
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import KeptCH, ddl
from tests.unit.test_chunk_terms_view import (
    _WORDS,
    _chunks_table,
    _hex,
    _random_text,
    _statements,
)

pytestmark = pytest.mark.skipif(
    not clickhouse_local.CLICKHOUSE, reason="clickhouse binary not installed"
)

MODEL = "m"
# The text statement, by the split only it sends.
TEXT_STATEMENT = "splitByNonAlpha(context_lc)"
POSTINGS_RANKING = "FROM loom.chunk_terms WHERE org = {org:String} AND namespace IN"
_INSERT = (
    "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context, "
    "embedding_model, embedding_dim, embedding, doc_version, user_id, session_id, tags, "
    "chunk_metadata, source_class, ingested_at, doc_metadata) VALUES "
)
_COMPLETE = (
    "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value) "
    "VALUES ('o', '{ns}', 'terms', 'complete')"
)


class _Kept(KeptCH):
    """The kept database, recording every statement it is sent."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.sent: list[tuple[str, dict[str, Any]]] = []
        # A write between two reads: `(marker, statement)` runs the statement once,
        # after a read that holds the marker has answered. Each such read takes the
        # first write that names it, so two writes of one marker follow two reads.
        self.then: list[tuple[str, str]] = []

    async def query_all(self, sql: str, params: Any = None, *, settings: Any = None) -> list[Any]:
        flat = " ".join(sql.split())
        self.sent.append((flat, dict(params or {})))
        rows = await super().query_all(sql, params, settings=settings)
        for due in [write for write in self.then if write[0] in flat][:1]:
            self.then.remove(due)
            self.create(due[1])
        return rows

    def rankings(self) -> list[dict[str, Any]]:
        """The parameters of each postings ranking sent, in order."""
        return [
            params
            for sql, params in self.sent
            if POSTINGS_RANKING in sql and "lexical_bits FROM" in sql
        ]

    def text_statements(self) -> list[str]:
        return [sql for sql, _params in self.sent if TEXT_STATEMENT in sql]

    def text_rankings(self) -> list[dict[str, Any]]:
        """The parameters of each ranking over the chunks' text sent, in order."""
        return [
            params for sql, params in self.sent if TEXT_STATEMENT in sql and "lexical_bits" in sql
        ]


def _chunk(
    uri: str,
    text: str,
    *,
    idx: int = 0,
    ns: str = "n",
    context: str = "",
    version: int = 7,
    user_id: str = "-",
    session_id: str = "-",
    tags: tuple[str, ...] = (),
    fmt: str = "",
    block_type: str = "",
    source_class: str = "",
    age_days: int = 0,
    dated: str = "",
    model: str = MODEL,
    vector: tuple[float, float, float, float] = (0.1, 0.2, 0.3, 0.4),
) -> str:
    """One loom.chunks row as VALUES text; the text goes as hex, so a control byte is
    stored as written."""
    meta = "{" + f'"format": "{fmt}", "block_type": "{block_type}"' + "}"
    doc = "{" + (f'"source_modified_at": "{dated}"' if dated else "") + "}"
    tag_list = "[" + ", ".join(f"'{t}'" for t in tags) + "]"
    return (
        f"('o', '{ns}', '{uri}', {idx}, unhex('{_hex(text)}'), unhex('{_hex(context)}'), "
        f"'{model}', 4, {list(vector)}, {version}, '{user_id}', '{session_id}', {tag_list}, "
        f"'{meta}', '{source_class}', now() - INTERVAL {age_days} DAY, '{doc}')"
    )


def _db(
    tmp_path: Path, *, before: list[str] | None = None, after: list[str] | None = None
) -> _Kept:
    """The chunk table holding `before`, then the postings table and its view, the
    retirements and the state table, then `after`: the first chunks have no posting,
    the second the view's."""
    parts = _statements()
    setup = [_chunks_table(), *([_INSERT + ", ".join(before)] if before else [])]
    setup += [parts["table"], parts["view"], ddl("chunk_supersessions")]
    setup += [ddl("chunk_vector_state")]
    setup += [_INSERT + ", ".join(after)] if after else []
    return _Kept(tmp_path, *setup)


@pytest.fixture(autouse=True)
def _a_process_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing kept from another test, and the statement that orders a tie group runs
    as a plain scan, whose order is exact."""
    index_state.reset_cache()
    knowledge_bm25.reset_cache()
    monkeypatch.setattr(quantized_setting, "_quantized_codes_supported", False)


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """What the leg counted: the namespaces each statement ranked (`lexical_rank`, by
    method) and the short pages (`lexical_page_short`)."""
    seen: dict[str, list[Any]] = {"ranked": [], "short": []}

    def add(name: str, n: int, attributes: dict[str, str] | None = None) -> None:
        if name == "lexical_rank":
            seen["ranked"].append(((attributes or {})["method"], n))
        if name == "lexical_page_short":
            seen["short"].append(n)

    monkeypatch.setattr(lexical_leg, "_add", add)
    return seen


def _serve(monkeypatch: pytest.MonkeyPatch, ch: _Kept) -> None:
    """The process's client is `ch`: the state of an org is read through it."""
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)


def _q(tokens: list[str], *, top_k: int = 5, idfs: list[float] | None = None, **more: Any) -> Any:
    base: dict[str, Any] = {
        "org": "o",
        "namespaces": ("n",),
        "embedding_model": MODEL,
        "query_vec": [0.3, 0.1, 0.4, 0.2],
        "top_k": top_k,
        "tokens": tokens,
        "idfs": idfs or [bm25.idf(3 + i, 60) for i in range(len(tokens))],
        "avgdl": 11.5,
    }
    return HybridSearchQuery(**(base | more))


def _retire(uri: str, version: int = 7, ns: str = "n") -> str:
    return (
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        f"doc_version, superseded_at) VALUES ('o', '{ns}', '{MODEL}', '{uri}', {version}, now())"
    )


def _keys(hits: list[ChunkHit]) -> list[tuple[str, int, int]]:
    return [(h.source_uri, h.chunk_idx, h.doc_version) for h in hits]


def _vector(rng: random.Random) -> tuple[float, float, float, float]:
    return (rng.random(), rng.random(), rng.random(), rng.random())


def _corpus(rng: random.Random) -> list[str]:
    """Sixty chunks of the parity alphabet in twenty documents, with what each filter
    of a search tells apart: two writers, two sessions, tags, formats, block types,
    classes, ages and dates, and addresses under two folders."""
    stamp = datetime.now(UTC).replace(microsecond=0)
    chunks = []
    for i in range(60):
        doc = i // 3
        chunks.append(
            _chunk(
                f"{'guides' if doc % 2 else 'notes'}/doc{doc:02d}",
                _random_text(rng, rng.randint(1, 40)),
                context=_random_text(rng, rng.randint(0, 4)),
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
    return chunks


# Every filter `search._common_where` renders, one a case, and none.
def _filters() -> list[dict[str, Any]]:
    now = datetime.now(UTC).replace(tzinfo=None)
    return [
        {},
        {"shared_only": True},
        {"tags": ["red"]},
        {"tags": ["red", "blue"], "tags_every": True},
        {"since_seconds": 6 * 86400},
        {"dated": DateRange(since=now - timedelta(days=9), until=None)},
        {"dated": DateRange(since=None, until=now - timedelta(days=4))},
        {"uri_prefixes": ["guides/"]},
        {"session_ids": ["s1"]},
        {"source_classes": ["imported"]},
        {"formats": ["sql", ""]},
        {"block_types": ["sql_statement"]},
        {"every_token": ["alpha"]},
        {"contains": "Beta"},
        {"shared_only": True, "uri_prefixes": ["notes/"], "tags": ["blue"]},
    ]


async def test_pages_and_score_bits_equal_the_text_statement_s(tmp_path: Path) -> None:
    """Random chunks and queries of the parity alphabet, under each filter of a search,
    over a namespace that holds retired, restored and erased versions, chunks of
    another model, postings stored twice and a term whose document frequency is above
    the corpus size. Fails when the postings rank a chunk the text statement does not
    or leave one out, when a score differs in a bit, or when a page differs in a hit,
    its order, a distance or a column."""
    rng = random.Random(1232)
    ch = _db(tmp_path, after=_corpus(rng))
    # A retired document; one retired and restored; one an erasure stamped after its
    # postings were written; a chunk stored under another model; every posting of two
    # documents stored a second time.
    ch.create(_retire("guides/doc01"), _retire("notes/doc02"))
    await ch.execute(
        "DELETE FROM loom.chunk_supersessions WHERE source_uri = 'notes/doc02' "
        "SETTINGS lightweight_deletes_sync = 2"
    )
    await ch.execute(
        "ALTER TABLE loom.chunks UPDATE doc_superseded_at = now() "
        "WHERE source_uri = 'guides/doc03' SETTINGS mutations_sync = 2"
    )
    ch.create(_INSERT + _chunk("notes/other", "alpha beta gamma delta", model="other"))
    ch.create(
        "INSERT INTO loom.chunk_terms SELECT * FROM loom.chunk_terms "
        "WHERE source_uri IN ('notes/doc04', 'guides/doc05') OR version_id IN ("
        "SELECT version_id FROM loom.chunk_terms "
        "WHERE source_uri IN ('notes/doc04', 'guides/doc05'))"
    )
    # Two documents hold a second version and no retirement of the first, as between a
    # replacing write's chunk insert and its retirement. The second version of one is
    # under every filter its first is; that of the other is one chunk with no tag, no
    # session and another block type, so four filters hold its first version alone.
    stamp = datetime.now(UTC).replace(microsecond=0)
    again = [
        _chunk(
            "guides/doc07",
            _random_text(rng, 40),
            idx=i,
            version=8,
            fmt="sql",
            source_class="imported",
            dated=(stamp - timedelta(days=7)).isoformat(),
            vector=_vector(rng),
        )
        for i in range(3)
    ]
    again.append(_chunk("notes/doc08", _random_text(rng, 40), version=8, vector=_vector(rng)))
    ch.create(_INSERT + ", ".join(again))
    words = [w for w in knowledge_bm25.tokenize(" ".join(_WORDS)) if w]
    compared, found = 0, set()
    served: set[tuple[str, int]] = set()
    for case, narrowed in enumerate(_filters()):
        tokens = rng.sample(words, rng.randint(1, 4))
        if "every_token" in narrowed:
            tokens = ["alpha", *[t for t in tokens if t != "alpha"]]
        # The last token's frequency is above the corpus size: its weight is the
        # smallest a term can have, never a negative one.
        idfs = [bm25.idf(rng.randint(1, 40), 57) for _ in tokens[:-1]] + [bm25.idf(90, 57)]
        for top_k in (200, 3) if case % 2 == 0 else (200,):
            q = _q(tokens, top_k=top_k, idfs=idfs, **narrowed)
            text = await lexical_leg._text_page(q, ch)
            posted = await lexical_leg._postings_page(q, ch)
            assert posted.hits == text.hits, (narrowed, tokens, top_k)
            assert [h.lexical_score.hex() for h in posted.hits] == [
                h.lexical_score.hex() for h in text.hits
            ]
            compared += len(text.hits)
            found |= {h.source_uri for h in posted.hits}
            versions = {(h.source_uri, h.doc_version) for h in posted.hits}
            assert len(versions) == len({uri for uri, _version in versions}), (narrowed, tokens)
            # A filter on a chunk's words can leave every chunk of the second version out.
            if not narrowed.keys() & {"every_token", "contains"}:
                assert ("guides/doc07", 7) not in versions, (narrowed, tokens)
            served |= versions
    # The cases together scored chunks: an alphabet no chunk matched would prove nothing.
    assert compared > 150
    assert "notes/doc02" in found and not found & {"guides/doc01", "guides/doc03", "notes/other"}
    # Each second version was served, and the first of the document whose second a
    # filter leaves out.
    assert {("guides/doc07", 8), ("notes/doc08", 8), ("notes/doc08", 7)} <= served


async def test_a_request_over_a_complete_and_an_incomplete_namespace_merges_both_rankings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: dict[str, list[Any]]
) -> None:
    """Two namespaces of one request: `n`, whose postings are complete, and `old`,
    written before the view. Fails when the page is not the best chunks of both by
    score, then distance, when `old` is ranked from postings it does not hold, or when
    `n` is ranked from its text."""
    rng = random.Random(7)
    old = [
        _chunk(f"old/doc{i}", "deploy " * (i % 5 + 1) + "filler", ns="old", vector=_vector(rng))
        for i in range(8)
    ]
    new = [
        _chunk(f"new/doc{i}", "deploy " * (i % 4 + 1) + "filler filler", vector=_vector(rng))
        for i in range(8)
    ]
    ch = _db(tmp_path, before=old, after=new)
    ch.create(_COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    q = _q(["deploy"], top_k=6, namespaces=("n", "old"))
    page = await lexical_leg.rank(q, ch=ch)
    [ranking], [text] = ch.rankings(), ch.text_rankings()
    assert ranking["nss"] == ["n"] and text["nss"] == ["old"]
    assert counted["ranked"] == [("postings", 1), ("text", 1)]
    assert page.methods == ("postings", "text")

    single = await lexical_leg._text_page(dataclasses.replace(q, top_k=16), ch)
    assert page.hits == single.hits[:6]
    assert {h.namespace for h in page.hits} == {"n", "old"}


async def test_a_state_row_ahead_of_its_postings_is_not_trusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: dict[str, list[Any]]
) -> None:
    """A namespace whose `terms` row says `complete` while two of its five chunks hold
    no posting, as on a replica the state row reached first. Fails when the leg ranks
    it from postings: the two chunks would never be found."""
    before = [_chunk(f"old/doc{i}", "deploy window opens") for i in range(2)]
    after = [_chunk(f"new/doc{i}", "deploy window") for i in range(3)]
    ch = _db(tmp_path, before=before, after=after)
    ch.create(_COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    q = _q(["deploy"], top_k=5)
    page = await lexical_leg.rank(q, ch=ch)
    assert sorted(h.source_uri for h in page.hits) == sorted(
        [f"old/doc{i}" for i in range(2)] + [f"new/doc{i}" for i in range(3)]
    )
    assert counted["ranked"] == [("text", 1)] and page.methods == ("text",)
    assert not ch.rankings() and len(ch.text_statements()) == 1
    # A state that cannot be read ranks from text too.
    index_state.reset_cache()
    monkeypatch.setattr(index_state, "read_state", _unreadable)
    assert len((await lexical_leg.rank(q, ch=ch)).hits) == 5
    assert counted["ranked"][-1] == ("text", 1) and not ch.rankings()


async def _unreadable(*_args: Any, **_kwargs: Any) -> Any:
    raise ConnectionError("the state table does not answer")


async def test_a_search_at_a_past_time_ranks_from_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: dict[str, list[Any]]
) -> None:
    """A complete namespace read at a record time before one of its versions was
    retired. Fails when the leg ranks it from postings, which leave out every version
    retired by now: the version live at that time is not found."""
    ch = _db(tmp_path, after=[_chunk("retired", "deploy window"), _chunk("kept", "deploy")])
    ch.create(_retire("retired"), _COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    an_hour_ago = record_bound_ns(datetime.now(UTC) - timedelta(hours=1))
    page = await lexical_leg.rank(_q(["deploy"], record_ns=an_hour_ago), ch=ch)
    assert sorted(h.source_uri for h in page.hits) == ["kept", "retired"]
    assert counted["ranked"] == [("text", 1)] and page.methods == ("text",) and not ch.rankings()
    # Read now, the same namespace ranks from its postings and the version is retired.
    now = await lexical_leg.rank(_q(["deploy"]), ch=ch)
    assert [h.source_uri for h in now.hits] == ["kept"]
    assert counted["ranked"][-1] == ("postings", 1) and len(ch.rankings()) == 1


class _Walked(list[dict[str, Any]]):
    """An org's state rows, counting each walk of them."""

    walks = 0

    def __iter__(self) -> Iterator[dict[str, Any]]:
        self.walks += 1
        return super().__iter__()


class _Counts:
    """Each namespace asked holds two live chunks with a vector and their chunk rows."""

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        counted = {"n": 2, "avgdl": 3.0, "rankable": 2, "chunk_rows": 2}
        return [{"namespace": ns} | counted for ns in params["nss"]]


async def test_a_search_looks_its_namespaces_up_and_walks_no_state_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An org's state is read once and kept, and a search asks it for its own
    namespaces. Fails when each search walks every state row of the org to learn which
    namespaces are complete: a search would cost more with each namespace of the org."""
    rows = _Walked(
        {"namespace": ns, "slot": "terms", "value": value}
        for ns, value in (("n", "complete"), ("old", "filling"), ("other", "complete"))
    )

    async def read_state(*_args: Any, **_kwargs: Any) -> _Walked:
        return rows

    monkeypatch.setattr(index_state, "read_state", read_state)
    monkeypatch.setattr("server.core.ch.get_client", lambda: object())
    asked: dict[str, Any] = {"org": "o", "namespaces": ["n", "old", "absent"]}
    asked["embedding_model"] = MODEL
    assert await knowledge_bm25.postings_namespaces(_Counts(), **asked) == frozenset({"n"})
    walked = rows.walks
    assert walked > 0
    assert await knowledge_bm25.postings_namespaces(_Counts(), **asked) == frozenset({"n"})
    assert rows.walks == walked


def _dead_postings(n: int, *, count: int = 9) -> str:
    """Postings of `n` chunks that no chunk row and no row of loom.chunks stands
    behind, each holding `deploy` `count` times in ten words: they outrank a chunk that
    holds it less often."""
    rows = ", ".join(f"('o', 'n', 'deploy', {1000 + i}, 0, {count}, 10, 1)" for i in range(n))
    return (
        "INSERT INTO loom.chunk_terms (org, namespace, term, version_id, chunk_idx, "
        f"term_count, doc_len, shared) VALUES {rows}"
    )


async def test_a_dead_key_is_skipped_and_the_next_window_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: dict[str, list[Any]]
) -> None:
    """Five postings without a chunk rank above three live chunks, and the page asks
    for two. Fails when a dead id takes a place of the page, when the page is returned
    short while live chunks follow, or when the second window starts anywhere but
    after the last row of the first."""
    live = [_chunk(f"doc{i}", "deploy " * (3 - i) + "filler " * (7 + i)) for i in range(3)]
    ch = _db(tmp_path, after=live)
    ch.create(_dead_postings(5), _COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    page = await lexical_leg.rank(_q(["deploy"], top_k=2), ch=ch)
    assert _keys(page.hits) == [("doc0", 0, 7), ("doc1", 0, 7)]
    first, again, second = ch.rankings()
    assert first["window"] == 4 and "after_bits" not in first
    # An id of the page has no row: the first window is ranked once more, and holds
    # the same ids.
    assert again == first
    # The first window held four dead ids: the fifth and the live chunks follow it.
    assert second["window"] == 8 and (second["after_id"], second["after_idx"]) == (1003, 0)
    assert not counted["short"] and not ch.text_statements()


async def test_a_page_holds_the_newest_version_of_an_address_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: dict[str, list[Any]]
) -> None:
    """An address holds two versions and no retirement of the older, as between a
    replacing write's chunk insert and its retirement; the older version's two chunks
    outscore every other. Fails when a page of either ranking holds a chunk of the
    older version, alone or beside the newer; when the two rankings differ; when the
    page is short of the chunks that follow the older version's; and when the page
    changes once the older version is retired. A request whose scope leaves the newer
    version out is served the older."""
    chunks = [
        _chunk("doc", "deploy deploy window", version=7),
        _chunk("doc", "deploy window", idx=1, version=7),
        _chunk("doc", "deploy window opens", version=8, user_id="alice"),
        _chunk("other", "deploy filler filler filler"),
        _chunk("third", "deploy filler filler filler filler"),
    ]
    ch = _db(tmp_path, after=chunks)
    ch.create(_COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    newest = [("doc", 0, 8), ("other", 0, 7), ("third", 0, 7)]

    async def pages(**more: Any) -> dict[int, list[tuple[str, int, int]]]:
        """The page of each size, which both rankings return."""
        held = {}
        for top_k in (1, 2, 5):
            q = _q(["deploy"], top_k=top_k, **more)
            posted = await lexical_leg.rank(q, ch=ch)
            assert posted.methods == ("postings",)
            assert posted.hits == (await lexical_leg._text_page(q, ch)).hits, top_k
            held[top_k] = _keys(posted.hits)
        return held

    assert await pages() == {1: newest[:1], 2: newest[:2], 5: newest}
    # The page of one: the first window held the older version's two ids, is ranked
    # once more with the same ids, and the second, twice as large, starts after them.
    first, again, second = ch.rankings()[:3]
    assert first["window"] == 2 and "after_bits" not in first and again == first
    assert second["window"] == 4 and second["after_idx"] == 1
    assert not counted["short"]

    older = [("doc", 0, 7), ("doc", 1, 7), ("other", 0, 7), ("third", 0, 7)]
    assert await pages(shared_only=True) == {1: older[:1], 2: older[:2], 5: older}

    # Under the Postgres authority the heads say which version is served, and it can
    # be the older one: the leg returns both.
    with monkeypatch.context() as heads:
        heads.setattr(pg, "enabled", lambda: True)
        assert (await pages())[5] == [*older[:2], *newest]

    ch.create(_retire("doc", 7))
    knowledge_bm25.reset_cache()
    assert await pages() == {1: newest[:1], 2: newest[:2], 5: newest}
    assert await pages(shared_only=True) == {1: newest[1:2], 2: newest[1:], 5: newest[1:]}


def _replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ranking: str) -> _Kept:
    """A namespace `ranking` ranks, whose best two chunks for `deploy` are one address's."""
    chunks = [
        _chunk("doc", "deploy deploy window"),
        _chunk("doc", "deploy window", idx=1),
        _chunk("other", "deploy filler filler filler"),
        _chunk("third", "deploy filler filler filler filler"),
        _chunk("fourth", "deploy filler filler filler filler filler"),
    ]
    ch = _db(tmp_path, after=chunks)
    if ranking == "postings":
        ch.create(_COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    return ch


def _stored(version: int) -> str:
    """The write of the address's next version: one chunk, the best for `deploy`."""
    return _INSERT + _chunk("doc", "deploy deploy window", version=version)


@pytest.mark.parametrize("ranking", ["postings", "text"])
async def test_a_version_stored_after_the_ranking_is_served_by_one_more_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: dict[str, list[Any]], ranking: str
) -> None:
    """A replacing write's chunks are stored after a search's ranking statement and
    before its row read, and the older version is not retired. The row read keeps the
    newest version stored when it runs, so it returns no row of the older version's
    keys, and the ranking held none of the newer one's. The leg then builds the page
    once more, and the second ranking holds the newer version. Fails when that search
    returns no chunk of the address, a chunk of its older version or a short page, and
    when a search over rows that do not change builds its page twice."""
    ch = _replaced(tmp_path, monkeypatch, ranking)
    ch.then.append(("lexical_bits", _stored(8)))
    q = _q(["deploy"], top_k=2)
    page = await lexical_leg.rank(q, ch=ch)
    assert page.methods == (ranking,) and not ch.then
    assert _keys(page.hits) == [("doc", 0, 8), ("other", 0, 7)]
    assert not counted["short"]
    # Postings: the first window, the same again with other ids, then the second
    # pass's two windows. Text: one ranking a pass.
    passes = [r["window"] for r in ch.rankings()] or len(ch.text_rankings())
    assert passes == ([4, 4, 4, 8] if ranking == "postings" else 2)
    ch.sent.clear()
    after = await lexical_leg.rank(q, ch=ch)
    assert after.hits == page.hits
    # Both versions are live: the postings rank the older one's ids, which have no
    # row, so the first window is ranked again and holds the same ids.
    passes = [r["window"] for r in ch.rankings()] or len(ch.text_rankings())
    assert passes == ([4, 4, 8] if ranking == "postings" else 1)


@pytest.mark.parametrize("ranking", ["postings", "text"])
async def test_a_page_is_built_twice_at_most(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: dict[str, list[Any]], ranking: str
) -> None:
    """A version of one address is stored after the ranking of the first pass and the
    next after the ranking of the second. Fails when the search builds its page a
    third time: a search beside writes that do not stop would not answer. The second
    pass's page is served: it holds no chunk of the address, the postings page is
    filled from the ids that follow and the text page is short by the address's row."""
    ch = _replaced(tmp_path, monkeypatch, ranking)
    ch.then.append(("lexical_bits", _stored(8)))
    if ranking == "postings":
        # The first window ranked again is the second ranking sent.
        ch.then.append(("lexical_bits", "SELECT 1"))
    ch.then.append(("lexical_bits", _stored(9)))
    q = _q(["deploy"], top_k=2)
    page = await lexical_leg.rank(q, ch=ch)
    assert page.methods == (ranking,) and not ch.then
    rest = [("other", 0, 7), ("third", 0, 7)]
    assert _keys(page.hits) == (rest if ranking == "postings" else rest[:1])
    passes = [r["window"] for r in ch.rankings()] or len(ch.text_rankings())
    assert passes == ([4, 4, 4, 8] if ranking == "postings" else 2)
    assert not counted["short"]
    after = await lexical_leg.rank(q, ch=ch)
    assert _keys(after.hits) == [("doc", 0, 9), ("other", 0, 7)]


async def test_a_version_stored_before_the_tie_group_s_statement_is_served_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A postings page reads its head's rows, then a replacing write stores the next
    version of the head's address, then the statement that orders the tie group runs.
    The older version's second chunk is the group's nearest row; the statement keeps
    the newest version stored when it runs and returns the newer one's. The page then
    holds the head's row of the older version beside the group's row of the newer, so
    the leg builds it once more and serves the newer version alone. Fails when the
    group's statement returns a row of the older version (the row read drops it and
    the page is short), and when a page of two versions of one address is served."""
    rng = random.Random(5)
    tied = [_chunk(f"tied{i:02d}", "deploy window opens", vector=_vector(rng)) for i in range(9)]
    older = [
        _chunk("doc", "deploy deploy window"),
        # The vector of the query: the nearest row of the tie group.
        _chunk("doc", "deploy window opens", idx=1, vector=(0.3, 0.1, 0.4, 0.2)),
    ]
    ch = _db(tmp_path, after=[*older, *tied])
    ch.create(_COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    q = _q(["deploy"], top_k=2)
    newer = [
        _chunk("doc", "deploy deploy window", version=8),
        # The nearest row of the group among the newest versions.
        _chunk("doc", "deploy window opens", idx=1, version=8, vector=(0.31, 0.1, 0.4, 0.2)),
    ]
    ch.then.append(("{keys:Array(Tuple(", _INSERT + ", ".join(newer)))
    page = await lexical_leg.rank(q, ch=ch)
    assert page.shortlisted and not ch.then
    assert _keys(page.hits) == [("doc", 0, 8), ("doc", 1, 8)]
    # The first pass: the head's read returned the older version and the read at the
    # group's key the newer.
    read = [params["keys"] for sql, params in ch.sent if "{keys:Array(Tuple(" in sql]
    assert read[:2] == [[("n", "doc", 0, 7)], [("n", "doc", 1, 8)]]
    after = await lexical_leg.rank(q, ch=ch)
    assert after.hits == page.hits


async def test_a_tie_group_s_statement_gives_no_place_to_an_older_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: dict[str, list[Any]]
) -> None:
    """Nine chunks of one score, three of them stored again at a newer version with the
    same text, and the older rows of those three are the nearest to the query. The cut
    of a page of two splits the group, so the statement that orders it by distance
    fills both places. Fails when that statement of either ranking returns an older
    row: the row read drops it and the page is short."""
    rng = random.Random(3)
    near = [(0.3, 0.1, 0.4, 0.2), (0.31, 0.1, 0.4, 0.2), (0.3, 0.11, 0.4, 0.2)]
    tied = [
        _chunk(f"tied{i:02d}", "deploy window opens", vector=near[i] if i < 3 else _vector(rng))
        for i in range(9)
    ]
    again = [
        _chunk(f"tied{i:02d}", "deploy window opens", version=8, vector=_vector(rng))
        for i in range(3)
    ]
    ch = _db(tmp_path, after=[*tied, *again])
    ch.create(_COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    q = _q(["deploy"], top_k=2)
    posted = await lexical_leg.rank(q, ch=ch)
    text = await lexical_leg._text_page(q, ch)
    for page in (posted, text):
        assert len(page.hits) == 2 and page.shortlisted
        assert not [h for h in page.hits if h.source_uri < "tied03" and h.doc_version == 7]
    assert posted.hits == text.hits and posted.methods == ("postings",)
    assert not counted["short"]


async def test_the_text_statement_is_never_issued_for_a_complete_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: dict[str, list[Any]]
) -> None:
    """A complete namespace searched with and without a filter, for a term no chunk
    holds, for a page a tie group overflows and for one dead ids leave short. Fails
    when any of them sends the statement that splits the text of every chunk."""
    rng = random.Random(3)
    tied = [_chunk(f"tied{i:02d}", "deploy window opens", vector=_vector(rng)) for i in range(9)]
    ch = _db(tmp_path, after=[*tied, _chunk("guide", "rollback window", tags=("red",))])
    ch.create(_dead_postings(3), _COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    tied_page = await lexical_leg.rank(_q(["deploy"], top_k=2), ch=ch)
    assert len(tied_page.hits) == 2 and tied_page.shortlisted
    nearest = await lexical_leg._text_page(_q(["deploy"], top_k=2), ch)
    assert tied_page.hits == nearest.hits
    ch.sent.clear()
    absent = await lexical_leg.rank(_q(["absent"], top_k=3), ch=ch)
    assert absent == lexical_leg.LexicalPage([], methods=("postings",))
    filtered = await lexical_leg.rank(_q(["window"], top_k=3, tags=["red"]), ch=ch)
    assert _keys(filtered.hits) == [("guide", 0, 7)]
    assert len((await lexical_leg.rank(_q(["rollback", "deploy"], top_k=20), ch=ch)).hits) == 10
    assert not ch.text_statements()
    assert set(counted["ranked"]) == {("postings", 1)}


async def test_a_page_past_five_windows_is_returned_short_and_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: dict[str, list[Any]]
) -> None:
    """Seventy postings without a chunk rank above the one live chunk, and the page
    asks for one: five windows hold 62 ids. Fails when a sixth window is read, when the
    first window is ranked again more than once, when the text statement stands in, or
    when the short page is not counted."""
    ch = _db(tmp_path, after=[_chunk("doc", "deploy filler filler")])
    ch.create(_dead_postings(70), _COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    page = await lexical_leg.rank(_q(["deploy"], top_k=1), ch=ch)
    assert page.hits == []
    assert [r["window"] for r in ch.rankings()] == [2, 2, 4, 8, 16, 32]
    assert counted["short"] == [1] and not ch.text_statements()

    # Sixty dead ids: the live chunk is the 61st row, inside the fifth window.
    ch.create("DELETE FROM loom.chunk_terms WHERE version_id BETWEEN 1060 AND 1069")
    ch.sent.clear()
    page = await lexical_leg.rank(_q(["deploy"], top_k=1), ch=ch)
    assert _keys(page.hits) == [("doc", 0, 7)]
    assert len(ch.rankings()) == 6 and counted["short"] == [1]


async def test_a_token_above_128_bytes_is_dropped_on_both_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chunk holds a word of 129 bytes, which is no term of the postings. Fails when
    the text statement counts that word where the postings cannot, so one chunk scores
    two numbers by the state of its namespace, or when a query of that word alone
    sends a statement."""
    long = "x" * (TERM_MAX_BYTES + 1)
    edge = "y" * TERM_MAX_BYTES

    def chunks(ns: str) -> list[str]:
        return [
            _chunk("long", f"deploy {long} {edge}", ns=ns),
            _chunk("plain", "deploy window", ns=ns),
        ]

    ch = _db(tmp_path, before=chunks("old"), after=chunks("n"))
    ch.create(_COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    tokens, idfs = ["deploy", long, edge], [0.5, 2.0, 3.0]
    posted = await lexical_leg.rank(_q(tokens, idfs=idfs), ch=ch)
    text = await lexical_leg.rank(_q(tokens, idfs=idfs, namespaces=("old",)), ch=ch)
    assert ch.rankings()[0]["toks"] == ["deploy", edge]
    [sent] = ch.text_rankings()
    assert sent["toks"] == ["deploy", edge] and sent["idfs"] == [0.5, 3.0]
    assert [(h.source_uri, h.lexical_score) for h in posted.hits] == [
        (h.source_uri, h.lexical_score) for h in text.hits
    ]
    # The word of 128 bytes is a term: it lifts the chunk that holds it above the other.
    assert [h.source_uri for h in posted.hits] == ["long", "plain"]
    ch.sent.clear()
    for namespace in ("n", "old"):
        alone = await lexical_leg.rank(_q([long], idfs=[2.0], namespaces=(namespace,)), ch=ch)
        assert alone.hits == []
    assert ch.sent == []


async def test_shared_only_reads_the_flag_and_no_row_of_loom_chunks_in_the_ranking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search for the shared chunks of a namespace that also holds a user's. Fails
    when the ranking returns the user's chunk, or reads loom.chunks to learn which
    chunks are shared, which the posting's flag says; any other filter is a key set of
    loom.chunks inside the ranking."""
    chunks = [
        _chunk("shared", "deploy window"),
        _chunk("private", "deploy deploy window", user_id="alice"),
        _chunk("tagged", "deploy", tags=("red",)),
    ]
    ch = _db(tmp_path, after=chunks)
    ch.create(_COMPLETE.format(ns="n"))
    _serve(monkeypatch, ch)
    page = await lexical_leg.rank(_q(["deploy"], shared_only=True), ch=ch)
    assert sorted(h.source_uri for h in page.hits) == ["shared", "tagged"]
    [ranking] = [sql for sql, _params in ch.sent if "lexical_bits FROM" in sql]
    assert "AND shared = 1 GROUP BY version_id, chunk_idx" in ranking
    assert "loom.chunks" not in ranking and not re.search(
        r"\b(content|context|embedding)\b", ranking
    )
    everyone = await lexical_leg.rank(_q(["deploy"]), ch=ch)
    assert [h.source_uri for h in everyone.hits][0] == "private"

    ch.sent.clear()
    page = await lexical_leg.rank(_q(["deploy"], shared_only=True, tags=["red"]), ch=ch)
    assert [h.source_uri for h in page.hits] == ["tagged"]
    [ranking] = [sql for sql, _params in ch.sent if "lexical_bits FROM" in sql]
    assert (
        "AND shared = 1 AND (version_id, chunk_idx) IN (SELECT sipHash64(namespace, "
        "source_uri, doc_version), chunk_idx FROM loom.chunks WHERE org = {org:String}"
    ) in ranking
    assert "hasAny(tags, {tags:Array(String)})" in ranking


async def test_a_filter_or_a_withheld_source_makes_the_ranking_take_a_key_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a request with a filter beside `shared_only`, or one over a namespace
    in which the copies of a source are withheld, ranks its postings with no key set:
    the window would hold the ids of chunks the request's scope leaves out."""
    held = [copy_freshness.Withheld()]

    async def withheld(org: str, namespaces: Any, *, ch: Any = None) -> copy_freshness.Withheld:
        return held[0]

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    assert not await lexical_leg._narrowed(_q(["deploy"]), None)
    assert not await lexical_leg._narrowed(_q(["deploy"], shared_only=True), None)
    assert await lexical_leg._narrowed(_q(["deploy"], tags=["team"]), None)
    assert await lexical_leg._narrowed(_q(["deploy"], uri_prefixes=["guides/"]), None)
    source = "11111111-1111-4111-8111-111111111111"
    held[0] = copy_freshness.Withheld(pairs=frozenset({("n", source)}))
    assert await lexical_leg._narrowed(_q(["deploy"]), None)
