"""knowledge.search's lexical leg over a namespace whose postings are complete, on a
live ClickHouse: its pages equal the text statement's on real text, with and without
the pruned read of the first window, the ranking reads the ranges of the query's terms
and no column of loom.chunks, the key read and the row read stay at the keys, the
retired versions cost their own rows, and ten searches a second beside writes, a
delete, an erasure and a merge return no row they should not.

A defect these fail on: a posting that scores another number than the chunk's text, a
pruned window that differs from the full ranking's, a ranking that scans a namespace's
postings or its chunks, a key read that is not one, a retired set read by address, and
a search that returns a retired, erased or foreign chunk while the postings and the
chunks change under it.

Each test writes an org of its own. Skips without LOOM_CH_HOST; the soak also needs
LOOM_BASE_URL."""

from __future__ import annotations

import asyncio
import dataclasses
import math
import random
import re
import secrets
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from server.core.ch import CHClient, set_query_tag
from server.core.vectors.index import state as index_state
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import lexical_leg
from server.knowledge.store import chunks as chunks_repo
from tests.integration import _postings, lexical_reference
from tests.integration._resources import past_rate_limit, unique_org
from tests.integration.test_chunk_terms_ch import (
    USER_STEPS,
    _erase,
    _rows,
    ch,  # noqa: F401 — the fixture: the process's client, which reads the state
)
from tests.integration.test_lexical_ranked_parity_ch import (
    DIM,
    NS,
    _query,
    _real_rows,
    _vector,
    _vector_sql,
    _words_sql,
    exact_group_order,  # noqa: F401 — the fixture
)

pytestmark = [pytest.mark.oldest_clickhouse, pytest.mark.usefixtures("ch_target_required")]

# Rows a granule of loom.chunk_terms and of loom.chunk_supersessions holds.
TERMS_GRANULE, RETIRED_GRANULE = 1024, 8192
# The chunks of the namespace the read bounds and the soak are measured on.
CHUNKS = 20_000


def _forget() -> None:
    """Drop what this process keeps of the orgs' state and statistics."""
    index_state.reset_cache()
    knowledge_bm25.reset_cache()


@pytest.fixture(autouse=True)
def _nothing_kept() -> Iterator[None]:
    _forget()
    yield
    _forget()


@pytest.fixture
def ranked_by(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """`(method, namespaces)` of each `loom.knowledge.lexical_rank` count the leg made,
    and `("short", 1)` for a page it returned short."""
    seen: list[tuple[str, int]] = []

    def add(name: str, n: int, attributes: dict[str, str] | None = None) -> None:
        if name == "lexical_rank":
            seen.append(((attributes or {})["method"], n))
        if name == "lexical_page_short":
            seen.append(("short", n))

    monkeypatch.setattr(lexical_leg, "_add", add)
    return seen


async def _complete(ch: CHClient, org: str, model: str, ns: str = NS) -> None:  # noqa: F811
    """The postings worker's check of the namespace, which the view filled as its
    chunks were written, so its `terms` row says `complete`; and this process reads
    the state again."""
    await _postings.complete(org, ns, model=model, ch=ch)
    _forget()


async def _seed_words(ch: CHClient, org: str, model: str, *, n: int, first: int = 0) -> None:  # noqa: F811
    """`n` chunks of 30 to 39 words out of 2,000, one a document, in one block, so in
    one part of each table."""
    await ch.execute(
        f"""
        INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context,
            doc_version, embedding_model, embedding_dim, embedding)
        SELECT {{org:String}}, {{ns:String}},
            concat('kb://words/', leftPad(toString(number), 6, '0')), 0,
            {_words_sql("number", "30 + number % 10")}, 'Runbook', 1,
            {{model:String}}, {DIM}, {_vector_sql("number")}
        FROM numbers({int(first)}, {int(n)})
        """,
        params={"org": org, "ns": NS, "model": model},
        settings={
            "async_insert": 0,
            "min_insert_block_size_rows": 1_048_576,
            "min_insert_block_size_bytes": 0,
        },
    )


async def _tagged(ch: CHClient, tag: str) -> list[dict[str, Any]]:  # noqa: F811
    """The finished reads a query tag sent, oldest first."""
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    return await ch.query_all(
        """
        SELECT query, read_rows, read_bytes, tables, columns, memory_usage,
            ProfileEvents['SelectedMarks'] AS marks, ProfileEvents['SelectedParts'] AS parts,
            ProfileEvents['OSCPUVirtualTimeMicroseconds'] AS cpu_us
        FROM system.query_log
        WHERE type = 'QueryFinish' AND query_kind = 'Select'
          AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))
          AND event_time > now() - INTERVAL 1 HOUR
        ORDER BY event_time_microseconds
        """,
        params={"tag": tag, "tag_sp": f"{tag} "},
    )


def _kinds(statements: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """The leg's statements by what each is: the ranking, the key read, the row read,
    and the reads of the org's state beside them."""
    kinds: dict[str, list[dict[str, Any]]] = {"ranking": [], "keys": [], "rows": [], "state": []}
    for s in statements:
        if "loom.chunk_terms" in s["tables"]:
            kinds["ranking" if "lexical_bits" in s["query"] else "keys"].append(s)
        elif "loom.chunks" in s["tables"]:
            kinds["rows"].append(s)
        else:
            kinds["state"].append(s)
    return kinds


def _columns(statement: dict[str, Any], table: str) -> set[str]:
    prefix = f"{table}."
    return {c.removeprefix(prefix) for c in statement["columns"] if c.startswith(prefix)}


async def _leg(ch: CHClient, q: Any, tag: str) -> tuple[Any, dict[str, list[dict[str, Any]]]]:  # noqa: F811
    """One search of the leg and the statements it sent, by kind."""
    set_query_tag(tag)
    page = await lexical_leg.rank(q, ch=ch)
    set_query_tag("")
    return page, _kinds(await _tagged(ch, tag))


async def test_the_real_text_replay_gives_the_text_statement_s_pages(
    ch: CHClient,  # noqa: F811
    exact_group_order: None,  # noqa: F811
    ranked_by: list[tuple[str, int]],
) -> None:
    """Pages of this repository's `docs/`, chunked and embedded as a write does, with
    the postings the view wrote, asked for their own headings and for one and two words
    of them. Fails when a page ranked from postings differs from the page one statement
    over the chunks' text orders by `(BM25 DESC, distance ASC)`, in a row, its order, a
    score, a distance or a hit column."""
    org, model = unique_org("postings-real"), "fake-ngram-fixture"
    set_query_tag("test.lexical_postings.real")
    rows, headings = _real_rows(org, model)
    assert len(rows) > 200 and len(headings) > 60
    for at in range(0, len(rows), 250):
        await chunks_repo.insert_chunks(rows[at : at + 250], ch=ch)
    await _complete(ch, org, model)

    from server.embedding.fake import FakeNGramEmbedder

    worded = [(h, knowledge_bm25.tokenize(h)) for h in headings]
    many = [tokens for _h, tokens in worded if len(tokens) >= 3][::3][:30]
    one = [[t] for t in dict.fromkeys(t for _h, tokens in worded for t in tokens[:1])][:30]
    two = [
        list(pair)
        for pair in dict.fromkeys(tuple(tokens[:2]) for _h, tokens in worded if len(tokens) >= 2)
    ][:30]
    embedder = FakeNGramEmbedder(dim=DIM)
    pages = 0
    for tokens in [*one, *two, *many]:
        vector = [round(x, 4) for x in embedder._embed_raw(" ".join(tokens))]
        for top_k in (5, 20):
            q = await _query(ch, org, model, tokens, vector=vector, top_k=top_k)
            page = await lexical_leg.rank(q, ch=ch)
            assert page.hits == await lexical_reference.page(q, ch=ch), (tokens, top_k)
            pages += 1
    assert pages >= 120 and ranked_by == [("postings", 1)] * pages


def _replay_queries(rows: list[dict[str, Any]], headings: list[str], n: int) -> list[list[str]]:
    """`n` queries of two to eight words, each a run of the tokens of one heading or
    one sentence of the chunks, drawn by a seeded rule."""
    rng = random.Random(1232)
    sentences = [s for row in rows for s in re.split(r"(?<=[.:;])\s+|\n+", row["content"])]
    sources = [
        tokens
        for text in [*headings, *sentences]
        if len(tokens := knowledge_bm25.tokenize(text)) >= 2
    ]
    queries: dict[tuple[str, ...], None] = {}
    for _ in range(20 * n):
        tokens = rng.choice(sources)
        length = rng.randint(2, min(8, len(tokens)))
        at = rng.randrange(len(tokens) - length + 1)
        queries[tuple(tokens[at : at + length])] = None
        if len(queries) == n:
            break
    return [list(tokens) for tokens in queries]


def _ranking_cpu_us(statements: list[dict[str, Any]]) -> int:
    return sum(int(s["cpu_us"]) for s in _kinds(statements)["ranking"])


async def test_the_real_text_replay_gives_the_same_pages_with_pruning(
    ch: CHClient,  # noqa: F811
    exact_group_order: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chunks of this repository's `docs/` pages, asked 240 queries of two to
    eight words out of their headings and sentences. Each is ranked twice: with the
    first window read from the candidates of its rarer words, and by the full statement
    alone. Fails when the two pages differ in a row, its order, a score, a distance or
    a hit column, when a page differs from the one statement over the chunks' text,
    when no query kept a pruned window, or when the full statement ran after the
    pruned one for more than a tenth of the queries."""
    org, model, run = unique_org("postings-prune"), "fake-ngram-fixture", secrets.token_hex(4)
    set_query_tag("test.lexical_postings.seed")
    rows, headings = _real_rows(org, model)
    for at in range(0, len(rows), 250):
        await chunks_repo.insert_chunks(rows[at : at + 250], ch=ch)
    await _complete(ch, org, model)
    queries = _replay_queries(rows, headings, 240)
    assert len(queries) >= 200 and all(2 <= len(tokens) <= 8 for tokens in queries)

    outcomes: list[str] = []

    def add(name: str, n: int, attributes: dict[str, str] | None = None) -> None:
        if name == "lexical_prune":
            outcomes.append((attributes or {})["outcome"])

    monkeypatch.setattr(lexical_leg, "_add", add)
    from server.embedding.fake import FakeNGramEmbedder

    embedder = FakeNGramEmbedder(dim=DIM)
    pruned_tag, full_tag = (f"test.lexical_postings.{run}.{arm}" for arm in ("pruned", "full"))
    for i, tokens in enumerate(queries):
        vector = [round(x, 4) for x in embedder._embed_raw(" ".join(tokens))]
        q = await _query(ch, org, model, tokens, vector=vector, top_k=10)
        set_query_tag(pruned_tag)
        page = await lexical_leg.rank(q, ch=ch)
        with monkeypatch.context() as every_token_essential:
            every_token_essential.setattr(lexical_leg, "_SKIPPED_BELOW", -math.inf)
            every_token_essential.setattr(lexical_leg, "_add", lambda *_a, **_k: None)
            set_query_tag(full_tag)
            full = await lexical_leg.rank(q, ch=ch)
        set_query_tag("")
        assert page.hits == full.hits, tokens
        if i % 4 == 0:
            assert page.hits == await lexical_reference.page(q, ch=ch), tokens
    kept, fell_back = outcomes.count("pruned"), outcomes.count("fallback")
    assert len(outcomes) == len(queries) and kept >= len(queries) // 10, outcomes
    assert fell_back <= len(queries) // 10, outcomes
    with_pruning = _ranking_cpu_us(await _tagged(ch, pruned_tag))
    alone = _ranking_cpu_us(await _tagged(ch, full_tag))
    print(
        f"\n{len(queries)} queries over {len(rows)} chunks: {kept} pruned, {fell_back} fell "
        f"back, {outcomes.count('full')} not split; mean CPU of the ranking "
        f"{with_pruning / len(queries) / 1000:.2f} ms with pruning, "
        f"{alone / len(queries) / 1000:.2f} ms by the full statement"
    )


async def test_the_ranking_reads_only_the_query_terms_ranges(
    ch: CHClient,  # noqa: F811
    ranked_by: list[tuple[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace of `CHUNKS` chunks, about 35 postings each, searched for a word in
    nearly every chunk and one in few: the first window is read through the candidates
    of the rare word, and the same search is then ranked by the full statement alone.
    Fails when either ranking reads more postings than 1.2 times the two words' document
    frequencies and the granules at the ends of their ranges in each part, which a scan
    of the namespace's postings exceeds 25 times over; when either reads a column of
    loom.chunks; or when a filter makes a ranking read a chunk's text or vector."""
    org, model, run = unique_org("postings-ranges"), "ranges-fixture", secrets.token_hex(4)
    set_query_tag("test.lexical_postings.seed")
    await _seed_words(ch, org, model, n=CHUNKS)
    await _complete(ch, org, model)
    tokens = ["wd1", "wd1990"]
    q = await _query(ch, org, model, tokens, vector=_vector(1.7), top_k=5)
    page, sent = await _leg(ch, q, f"test.lexical_postings.{run}.plain")
    assert len(page.hits) == 5 and ranked_by == [("postings", 1)]
    [pruned] = sent["ranking"]
    # The full statement ranks every query that is not split, every fallback and every
    # later window: it is held to the bounds of the pruned one.
    with monkeypatch.context() as every_token_essential:
        every_token_essential.setattr(lexical_leg, "_SKIPPED_BELOW", -math.inf)
        alone_page, alone = await _leg(ch, q, f"test.lexical_postings.{run}.full")
    [full] = alone["ranking"]
    assert alone_page.hits == page.hits
    assert "AS outside" in pruned["query"] and "AS outside" not in full["query"]

    scope = {"org": org, "ns": NS}
    held = await ch.query_one(
        "SELECT countIf(term IN {toks:Array(String)}) AS df, count() AS postings, "
        "uniqExact(_part) AS parts FROM loom.chunk_terms "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        scope | {"toks": tokens},
    )
    retired = await ch.query_one(
        "SELECT sum(least(rows, {granule:UInt32})) AS rows FROM system.parts "
        "WHERE database = currentDatabase() AND table = 'chunk_supersessions' AND active",
        {"granule": RETIRED_GRANULE},
    )
    assert held is not None and retired is not None
    df, postings, parts = int(held["df"]), int(held["postings"]), int(held["parts"])
    assert df > CHUNKS * 0.8 and postings > 25 * df
    # A range that starts or ends inside a granule reads the whole granule, and one
    # that starts at a granule's first row reads the granule before it: three a term
    # in each part that holds the namespace. The retired set is its own read.
    ends = 3 * TERMS_GRANULE * len(tokens) * parts
    print(f"\n{tokens} over {CHUNKS} chunks, {postings} postings in {parts} part(s): df {df}")
    for name, ranking in (("pruned", pruned), ("full", full)):
        assert int(ranking["read_rows"]) <= 1.2 * df + ends + int(retired["rows"] or 0), ranking
        assert "loom.chunks" not in ranking["tables"] and not _columns(ranking, "loom.chunks")
        assert _columns(ranking, "loom.chunk_supersessions") == {
            "org",
            "namespace",
            "embedding_model",
            "version_id",
        }
        print(
            f"the {name} ranking read {ranking['read_rows']} rows, {ranking['read_bytes']} B, "
            f"{ranking['cpu_us']} us CPU, {ranking['memory_usage']} B memory"
        )

    # A filter is a key set of loom.chunks inside the ranking: the filter's columns and
    # the key's, never the text or the vector.
    narrowed = dataclasses.replace(q, uri_prefixes=["kb://words/0000"])
    page, sent = await _leg(ch, narrowed, f"test.lexical_postings.{run}.prefix")
    assert page.hits == await lexical_reference.page(narrowed, ch=ch)
    assert page.hits and all(h.source_uri.startswith("kb://words/0000") for h in page.hits)
    # Fewer chunks under the prefix hold the rare word than the window has rows: the
    # pruned ranking, then the full one.
    rankings = sent["ranking"]
    assert len(rankings) == 2
    for ranking in rankings:
        assert "loom.chunks" in ranking["tables"]
        assert not _columns(ranking, "loom.chunks") & {
            "embedding",
            "content",
            "context",
            "content_lc",
            "context_lc",
            "chunk_metadata",
        }
    print(
        "the same under a source prefix of 100 chunks: read "
        f"{sum(int(r['read_rows']) for r in rankings)} rows, "
        f"{sum(int(r['read_bytes']) for r in rankings)} B, "
        f"{sum(int(r['cpu_us']) for r in rankings)} us CPU in two statements"
    )


async def test_the_key_read_and_the_row_read_are_bounded_by_the_keys(
    ch: CHClient,  # noqa: F811
    ranked_by: list[tuple[str, int]],
) -> None:
    """The same namespace, searched for a page of one. Fails when the read that names
    the ranked ids, or the read of their rows, selects more granules than two a key in
    each part it touches (a key's rows can lie across the edge of two), or when the key
    read reads a tenth of the namespace's chunk rows: either would be a scan that grows
    with the namespace."""
    org, model, run = unique_org("postings-keys"), "keys-fixture", secrets.token_hex(4)
    set_query_tag("test.lexical_postings.seed")
    await _seed_words(ch, org, model, n=CHUNKS)
    await _complete(ch, org, model)
    # A rare word in the query makes the best chunk's score its own: no tie at the cut.
    q = await _query(ch, org, model, ["wd1990", "wd3"], vector=_vector(0.9), top_k=1)
    page, sent = await _leg(ch, q, f"test.lexical_postings.{run}.keys")
    assert len(page.hits) == 1 and ranked_by == [("postings", 1)]
    assert page.hits == await lexical_reference.page(q, ch=ch)
    # One ranking, one key read and one row read, and no other read of either table.
    assert [len(sent[kind]) for kind in ("ranking", "keys", "rows")] == [1, 1, 1]
    [keys], [rows] = sent["keys"], sent["rows"]
    read = 1  # the page's one id
    assert keys["tables"] == ["loom.chunk_terms"]
    assert 0 < int(keys["marks"]) <= 2 * read * int(keys["parts"]), keys
    assert int(keys["read_rows"]) <= TERMS_GRANULE * int(keys["marks"])
    assert int(keys["read_rows"]) < CHUNKS / 10
    assert "loom.chunks" in rows["tables"] and "loom.chunk_terms" not in rows["tables"]
    assert 0 < int(rows["marks"]) <= 2 * read * int(rows["parts"]), rows
    print(
        f"\nkey read of {read} id: {keys['marks']} granule(s) of {keys['parts']} part(s), "
        f"{keys['read_rows']} rows, {keys['read_bytes']} B, {keys['cpu_us']} us CPU\n"
        f"row read of {read} key: {rows['marks']} granule(s) of {rows['parts']} part(s), "
        f"{rows['read_rows']} rows, {rows['read_bytes']} B, {rows['cpu_us']} us CPU"
    )


async def test_the_retired_set_costs_its_own_rows(
    ch: CHClient,  # noqa: F811
    exact_group_order: None,  # noqa: F811
    ranked_by: list[tuple[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace of 4,000 documents with 5%, then 20%, then 50% of them retired, each
    search ranked through the candidates of its rarer word and then by the full
    statement alone. Fails when a page holds a retired document or differs from the
    text statement's, when either ranking reads the retired versions by their address
    in place of their stored 8-byte id, or when what either reads grows by more than
    the retirements added."""
    org, model, run = unique_org("postings-retired"), "retired-fixture", secrets.token_hex(4)
    set_query_tag("test.lexical_postings.seed")
    documents = 4000
    await _seed_words(ch, org, model, n=documents)
    await _complete(ch, org, model)
    tokens = ["wd2", "wd40"]
    # What each ranking read at the share before: rows and bytes.
    before: dict[str, tuple[int, int]] = {}
    was = 0
    for share in (5, 20, 50):
        # Document `number` is retired at `share` when `number % 100 < share`.
        await ch.execute(
            """
            INSERT INTO loom.chunk_supersessions
                (org, namespace, embedding_model, source_uri, doc_version, superseded_at)
            SELECT {org:String}, {ns:String}, {model:String},
                concat('kb://words/', leftPad(toString(number), 6, '0')), 1, now()
            FROM numbers({documents:UInt32})
            WHERE number % 100 >= {was:UInt32} AND number % 100 < {share:UInt32}
            """,
            params={"org": org, "ns": NS, "model": model, "documents": documents}
            | {"was": was, "share": share},
            settings={"async_insert": 0},
        )
        _forget()
        q = await _query(ch, org, model, tokens, vector=_vector(0.4), top_k=10)
        page, sent = await _leg(ch, q, f"test.lexical_postings.{run}.retired{share}")
        assert page.hits == await lexical_reference.page(q, ch=ch), share
        assert len(page.hits) == 10
        assert all(int(h.source_uri.rsplit("/", 1)[1]) % 100 >= share for h in page.hits)
        with monkeypatch.context() as every_token_essential:
            every_token_essential.setattr(lexical_leg, "_SKIPPED_BELOW", -math.inf)
            alone_page, alone = await _leg(ch, q, f"test.lexical_postings.{run}.full{share}")
        assert alone_page.hits == page.hits
        [pruned], [full] = sent["ranking"], alone["ranking"]
        assert "AS outside" in pruned["query"] and "AS outside" not in full["query"]
        parts = await ch.query_one(
            "SELECT count() AS n FROM system.parts WHERE database = currentDatabase() "
            "AND table = 'chunk_supersessions' AND active"
        )
        assert parts is not None
        retired = documents * share // 100
        # What a read grew by since the share before is the retirements added, at the
        # 8 bytes of the id and the key columns the scope is tested on, and the granule
        # of the retired set's table each of its parts may add.
        added = retired - documents * was // 100
        spare = RETIRED_GRANULE * int(parts["n"])
        for name, ranking in (("pruned", pruned), ("full", full)):
            assert _columns(ranking, "loom.chunk_supersessions") == {
                "org",
                "namespace",
                "embedding_model",
                "version_id",
            }
            read, read_bytes = int(ranking["read_rows"]), int(ranking["read_bytes"])
            if name in before:
                rows_before, bytes_before = before[name]
                assert read - rows_before <= added + spare, (share, name, read)
                assert read_bytes - bytes_before <= 16 * (added + spare), (share, name, read_bytes)
            before[name] = (read, read_bytes)
            print(
                f"\n{share}% retired ({retired} versions): the {name} ranking read {read} "
                f"rows, {read_bytes} B, {ranking['cpu_us']} us CPU"
            )
        was = share
    assert ranked_by == [("postings", 1)] * 6


async def _send(c: httpx.AsyncClient, op: str, **body: Any) -> dict[str, Any]:
    """The op's answer, past the namespace's rate limit."""
    got = await past_rate_limit(lambda: c.post(f"/v1/{op}", json=body))
    assert got.status_code == 200, got.text
    return dict(got.json())


async def _merged(ch: CHClient, org: str, deadline_s: float = 120.0) -> None:  # noqa: F811
    """Merge the partition of the postings that holds the org's namespace. Another
    test's merge or mutation of the partition refuses the statement: it is sent again
    until it is taken or the deadline passes."""
    row = await ch.query_one(
        "SELECT toString(cityHash64({org:String}, {ns:String}) % 16) AS id",
        {"org": org, "ns": NS},
    )
    assert row is not None
    end = time.monotonic() + deadline_s
    while True:
        try:
            await ch.execute(f"OPTIMIZE TABLE loom.chunk_terms PARTITION ID '{row['id']}' FINAL")
            return
        except Exception:  # a concurrent merge refuses it; the deadline bounds the wait
            if time.monotonic() > end:
                raise
            await asyncio.sleep(0.5)


async def test_ten_searches_a_second_beside_writes_and_deletes(
    ch: CHClient,  # noqa: F811
    control_plane_url: str,
    ranked_by: list[tuple[str, int]],
) -> None:
    """Sixty seconds of ten searches a second over a namespace of `CHUNKS` chunks,
    while documents are added and replaced through `knowledge.bulk_add`, one is
    deleted, a user is erased and the postings are merged. Fails when a search raises,
    when a page holds a replaced version, the deleted document after its delete was
    answered, the erased user's chunk after the erasure ended, or a chunk of the
    neighbouring namespace or org; and when, once the writes stop, a live chunk that
    holds the searched word is not found."""
    org, other_org, run = unique_org("postings-soak"), unique_org("postings-soak-other"), 0
    scope = {"org": org, "namespace": NS}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as c:
        first = await _send(
            c,
            "knowledge.bulk_add",
            **scope,
            entries=[{"source_uri": "kb://soak/0", "title": "Soak", "content": "zebra round 0"}],
        )
        model = str(first["embedding_model"])
        assert int(first["embedding_dim"]) == DIM
        set_query_tag("test.lexical_postings.soak.seed")
        await _seed_words(ch, org, model, n=CHUNKS, first=1)
        # A user's chunks, a neighbouring namespace and another org, each with the word.
        await chunks_repo.insert_chunks(
            _rows(org, NS, "notes/alice", ["zebra alice private"], user_id="alice", model=model),
            ch=ch,
        )
        await chunks_repo.insert_chunks(
            _rows(org, "neighbour", "kb://n", ["zebra neighbour"], model=model), ch=ch
        )
        await chunks_repo.insert_chunks(
            _rows(other_org, NS, "kb://o", ["zebra other org"], model=model), ch=ch
        )
        await _complete(ch, org, model)

        # What a page may hold changes as the writes are answered.
        gone: dict[str, float] = {}  # address -> when its removal was answered
        live_round: dict[str, int] = {"kb://soak/0": 0}
        errors: list[BaseException] = []
        wrong: list[str] = []
        searches = 0

        async def search(started: float) -> None:
            nonlocal searches
            floor = live_round["kb://soak/0"]
            try:
                q = await _query(ch, org, model, ["zebra", "wd7"], vector=_vector(0.2), top_k=40)
                page = await lexical_leg.rank(q, ch=ch)
            except BaseException as e:  # noqa: BLE001 — every failure of a search is a finding
                errors.append(e)
                return
            searches += 1
            for hit in page.hits:
                if hit.namespace != NS or hit.source_uri in ("kb://n", "kb://o"):
                    wrong.append(f"foreign chunk {hit.namespace} {hit.source_uri}")
                if hit.source_uri in gone and gone[hit.source_uri] < started:
                    wrong.append(f"{hit.source_uri} served after its removal")
                if hit.source_uri == "kb://soak/0" and int(hit.content.rsplit(" ", 1)[1]) < floor:
                    wrong.append(f"round {hit.content} served after round {floor} was answered")
            versions: dict[str, set[int]] = {}
            for hit in page.hits:
                versions.setdefault(hit.source_uri, set()).add(hit.doc_version)
            wrong.extend(
                f"two versions of {uri}" for uri, held in versions.items() if len(held) > 1
            )

        async def writes() -> None:
            nonlocal run
            for run in range(1, 13):
                entries = [
                    {"source_uri": "kb://soak/0", "title": "Soak", "content": f"zebra round {run}"},
                    {"source_uri": f"kb://soak/{run}", "title": "Soak", "content": "zebra added"},
                ]
                await _send(c, "knowledge.bulk_add", **scope, entries=entries, replace=True)
                live_round["kb://soak/0"] = run
                live_round[f"kb://soak/{run}"] = run
                if run == 4:
                    await _send(c, "knowledge.delete", **scope, source_uri="kb://soak/2")
                    gone["kb://soak/2"] = time.monotonic()
                    live_round.pop("kb://soak/2")
                if run == 6:
                    assert await _erase(USER_STEPS, org, "alice", False) >= 1
                    gone["notes/alice"] = time.monotonic()
                if run == 8:
                    await _merged(ch, org)
                await asyncio.sleep(4)

        writer = asyncio.create_task(writes())
        began = time.monotonic()
        running: list[asyncio.Task[None]] = []
        for tick in range(600):
            running.append(asyncio.create_task(search(time.monotonic())))
            await asyncio.sleep(max(0.0, began + (tick + 1) * 0.1 - time.monotonic()))
        await asyncio.gather(*running)
        await writer

        assert not errors, errors[:3]
        assert not wrong, sorted(set(wrong))[:10]
        assert searches == 600
        # Once the writes stop: every live chunk that holds the word, each once, at its
        # newest version.
        _forget()
        q = await _query(ch, org, model, ["zebra"], vector=_vector(0.2), top_k=60)
        page = await lexical_leg.rank(q, ch=ch)
        assert sorted(h.source_uri for h in page.hits) == sorted(live_round)
        newest = next(h for h in page.hits if h.source_uri == "kb://soak/0")
        assert newest.content == "zebra round 12"
        assert set(ranked_by) == {("postings", 1)}
