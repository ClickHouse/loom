"""A content search on a Postgres database and content shards of the test's own
(LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-shards.md#a-content-search): written
documents come back by both legs with their passages opened from the shard's segments under
their source keys, never another org's on the same shard, whose documents at the same
addresses match the query too; the memory stack's read is the page by the vector leg alone,
as chunk hits, never a document with no vector; a document narrowed to one reader leaves
everyone else's page at the head check, its stale code and posting rows still in the legs,
and so does every superseded, deleted, erased or withdrawn version, whose postings the
masking pass leaves to its daily step; the search sends one candidate statement to the
shard; a whole-org search over two shards sends one to each, every namespace's lexical reads
cut at its own boundary and named, its tag naming the namespaces it reads; a candidate
statement of both legs for a query of 1,000 words and a definition of 100, over one
namespace or 240, a copy source withheld in each, at the cut-ranges setting's default and
its cap, and one of 40 words cut and 40 read to a limit in each of 240, answer over HTTP
under the server's default parse and request limits with the words the search keeps; a
hedge's kill of a statement already ended is done on one server; and the glossary leg finds
a passage that says only another name of a governed definition the query names, within the
page's quarter and with its name, adds nothing for a name two namespaces define differently,
never serves a passage the caller cannot read, and sends its names in the shard's one
candidate statement. The definitions are the term leg's match, faked here as it serves them;
the cell's glossary tests cover the match. A chunk that only the query's pair reaches within
the budget is a lexical candidate with pairs, and comes first, and none without them."""

from __future__ import annotations

import functools
import hashlib
import json
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from itertools import batched
from typing import Any

import numpy as np
import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import ch, content_directory
from server.embedding import content as content_embedding
from server.erasure.app import content_masking
from server.knowledge.app import content_erasure, content_glossary, content_search, glossary_search
from server.knowledge.app import content_writer as cw
from server.knowledge.domain.access_groups import namespace_group, principals
from server.knowledge.domain.content_batch import Embedded, Entry, Op, Read
from server.knowledge.domain.content_postings import doc_key8, term_id
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.store import content_search as store
from server.memory.app import stack_knowledge
from server.memory.app.search.term_leg import NamedDefinitions
from server.memory.domain.definition_check import SharedDefinition
from server.settings import settings
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from tests.integration._content_shards import Shards, refresh_term_stats, writer_shards
from tests.integration._resources import ch_client_from_env
from tests.integration.test_content_passes_pg import _fail_heads
from tests.integration.test_content_writers_pg import _heads, _namespace, _narrow, _write
from tests.integration.test_vector_leg_pg import CLUSTERS, _group, _query, _values
from tests.unit.test_content_search import (
    LEXICAL,
    WIDEST,
    cut_everywhere,
    cut_ranges_bounds,
    fitted,
    pair_reads_cap,
    widest_names,
    widest_plan,
    widest_query,
    widest_scope,
    widest_stats,
)

pytestmark = pytest.mark.asyncio

ZEBRA = 3


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        yield found


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Batches sent at once, slices read whole, and a budget no local statement reaches:
    the answer is complete unless a case cuts it."""
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    monkeypatch.setattr(settings, "content_exhaustive_rows", 10**9)
    monkeypatch.setattr(settings, "content_retrain_growth", 1e9)
    monkeypatch.setattr(settings, "content_training_check_seconds", 3600.0)
    for shape in (content_search.ONE, content_search.SOME):
        monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[content_search.OP], shape, 60_000)
    content_search.reset()


def _uri(i: int) -> str:
    return f"doc://search-{i}"


def _text(i: int) -> str:
    return "the zebra crossing" if i == ZEBRA else f"plain text number {i}"


def _elsewhere(i: int) -> str:
    """Another org's text at the same address: every one of them matches the query."""
    return f"a zebra crossing elsewhere {i}"


async def _docs(
    entry: content_directory.Entry, count: int, text: Callable[[int], str] = _text
) -> None:
    """Documents 0 to `count - 1` of `text` written with their vectors, document `i` in
    cluster `i % CLUSTERS`."""
    writes = [_write(entry, text(i), uri=_uri(i)) for i in range(count)]
    assert await cw.write(entry.org, entry.namespace, 0, writes) == [None] * count
    vectors = []
    for i in range(count):
        [head] = await _heads(entry, _uri(i))
        vectors.append(
            Embedded(
                doc_key=doc_address(_uri(i)),
                content_version=head.content_version,
                chunk=0,
                model=entry.models[0],
                values=_values(entry, i),
                scale=0.01,
                input_hmac=b"\x01" * 32,
                hidden=False,
                hidden_passage=0,
            )
        )
    assert await cw.submit_vectors(entry, vectors) == [True] * count


def _embeds(monkeypatch: pytest.MonkeyPatch, entry: content_directory.Entry) -> None:
    """The query's vector: near the zebra document's cluster."""

    async def documents_vector(text: str, model: str, *, reads: Any) -> list[float]:
        assert model == entry.models[0]
        return [float(x) for x in _query(entry, ZEBRA % CLUSTERS, 1)]

    monkeypatch.setattr(content_embedding, "documents_vector", documents_vector)


def _sent(monkeypatch: pytest.MonkeyPatch, params: list[Any] | None = None) -> list[int]:
    """The shards each candidate statement went to, as they are sent, and each one's values
    into `params`."""
    sent: list[int] = []
    real = store.candidates

    async def candidates(
        client: Any, shard: int, org_id: int, sql: str, values: Any, s: Any
    ) -> Any:
        sent.append(shard)
        if params is not None:
            params.append(values)
        return await real(client, shard, org_id, sql, values, s)

    monkeypatch.setattr(store, "candidates", candidates)
    return sent


async def _search(
    entry: content_directory.Entry, readers: Sequence[bytes] = ()
) -> content_search.ContentAnswer:
    caller = principals() | frozenset(readers)
    return await content_search.search(
        entry.org, [entry.namespace], "zebra crossing", caller, limit=5, lexical_weight=LEXICAL
    )


async def test_a_written_passage_comes_back_by_both_legs_with_its_text(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "cs-read")
    other = await _namespace(shards, "cs-other")
    assert other.shard_of_bucket(0) == entry.shard_of_bucket(0)
    await _docs(entry, 12)
    await _docs(other, 12, _elsewhere)
    _embeds(monkeypatch, entry)
    sent = _sent(monkeypatch)
    answer = await _search(entry)
    assert (answer.shards, answer.answered, answer.coverage) == (1, 1, [])
    assert sent == [entry.shard_of_bucket(0)]
    top = answer.hits[0]
    assert (top.namespace, top.source_uri, top.text) == ("docs", _uri(ZEBRA), _text(ZEBRA))
    assert top.lexical_rank == 1 and top.vector_rank is not None
    # Every hit is a passage of the org's own documents, opened whole, and none is the
    # other org's, though each of its documents holds the query's words.
    texts = {_uri(i): _text(i) for i in range(12)}
    assert all(h.text == texts[h.source_uri] for h in answer.hits)
    assert not {h.text for h in answer.hits} & {_elsewhere(i) for i in range(12)}
    assert len(answer.hits) == 5


async def test_the_memory_stacks_knowledge_read_is_the_vector_legs_page_as_chunk_hits(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The memory stack's knowledge read of a content namespace is a content search's page
    ranked by the vector leg alone, in its order, each passage a chunk hit of its
    document's version at its head's revision, with the class its text is read by and its
    noise label: a document with no vector is never served, though its words are the
    query's, and no glossary leg runs. The search's coverage comes with the page."""
    entry = await _namespace(shards, "cs-stack")
    await _docs(entry, 4)
    unembedded, external = "doc://unembedded", "doc://external"
    words_only = _write(entry, "the zebra crossing again", uri=unembedded)
    # A copy of the zebra document's text, of the external class, its section noise.
    copied = _write(entry, _text(ZEBRA), uri=external)
    noise = (replace(copied.segments[0], noise=True),)
    copied = replace(copied, segments=noise, head={"source_class": "external"})
    assert await cw.write(entry.org, entry.namespace, 0, [words_only, copied]) == [None, None]
    [head] = await _heads(entry, external)
    vector = Embedded(
        doc_key=doc_address(external),
        content_version=head.content_version,
        chunk=0,
        model=entry.models[0],
        values=_values(entry, ZEBRA),
        scale=0.01,
        input_hmac=b"\x01" * 32,
        hidden=False,
        hidden_passage=0,
    )
    assert await cw.submit_vectors(entry, [vector]) == [True]
    _embeds(monkeypatch, entry)
    matched: list[str] = []
    monkeypatch.setattr(content_glossary, "matching", _no_glossary(matched))
    caller = principals()
    hits, coverage = await stack_knowledge.content_ranked(
        entry.org, entry.namespace, "zebra crossing", 10, caller
    )
    assert matched == []
    # The five documents with a vector, the two at the query's vector first, each ranked
    # lower scored lower; a search of both legs finds the one with no vector by its words.
    assert {h.source_uri for h in hits} == {_uri(i) for i in range(4)} | {external}
    assert {h.source_uri for h in hits[:2]} == {_uri(ZEBRA), external}
    assert all(a.score > b.score for a, b in zip(hits, hits[1:], strict=False))
    both = await content_search.search(
        entry.org, [entry.namespace], "zebra crossing", caller, limit=10, lexical_weight=LEXICAL
    )
    assert unembedded in {h.source_uri for h in both.hits}
    by_uri = {h.source_uri: h for h in hits}
    top = by_uri[_uri(ZEBRA)]
    [zebra] = await _heads(entry, _uri(ZEBRA))
    assert (top.namespace, top.content, top.distance) == ("docs", _text(ZEBRA), 1.0)
    assert (top.doc_version, top.revision) == (zebra.content_version, 1)
    # A head that names no class is read as copied text, as `search._provenance` reads it.
    assert (top.source_class, by_uri[external].source_class) == ("imported", "external")
    assert [h.source_uri for h in hits if h.noise] == [external]
    # The document still waiting for its vector is named; nothing else is partial.
    assert [(c.reason, c.namespaces) for c in coverage] == [
        (content_search.UNEMBEDDED, [entry.namespace])
    ]


def _no_glossary(matched: list[str]) -> Any:
    """`content_glossary.matching` that records each search that asks for the glossary leg,
    and runs none."""
    real = content_glossary.matching

    def matching(*args: Any, glossary: bool | None, **kwargs: Any) -> Any:
        if glossary is not False:
            matched.append(str(args[2]))
        return real(*args, glossary=False, **kwargs)

    return matching


async def test_a_narrowed_document_leaves_every_other_readers_page_at_the_head_check(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "cs-narrow")
    await _docs(entry, 12)
    _embeds(monkeypatch, entry)
    narrow = _narrow(entry)
    await _group(entry, _uri(ZEBRA), narrow)
    ana = narrow.members[0].principal
    # The chunk's code row under the namespace-wide group stays until a merge: the leg may
    # still return it, and the head, now ana's, refuses it.
    found = await _search(entry)
    assert _uri(ZEBRA) not in {h.source_uri for h in found.hits} and found.coverage == []
    found = await _search(entry, [ana])
    assert found.hits[0].source_uri == _uri(ZEBRA)
    # Widened back, everyone reads it again.
    await _group(entry, _uri(ZEBRA), namespace_group(entry.ns_id, DIRECT))
    found = await _search(entry)
    assert found.hits[0].source_uri == _uri(ZEBRA)
    assert np.isfinite(found.hits[0].score)


async def test_the_head_check_keeps_the_postings_of_every_ended_version_off_the_page(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a posting of a superseded, deleted, erased or withdrawn version, which the
    masking pass leaves to its daily step, reaches a search's page."""
    monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.001)
    entry = await _namespace(shards, "cs-ended")
    org, namespace = entry.org, entry.namespace
    await _docs(entry, 12)
    _embeds(monkeypatch, entry)
    # Each holds the query's words, as the zebra document does.
    ended = {s: f"doc://ended-{s}" for s in ("superseded", "deleted", "erased", "withdrawn")}
    writes = [
        replace(_write(entry, f"a zebra crossing {s}", uri=uri), head={"user_id": "ann"})
        if s == "erased"
        else _write(entry, f"a zebra crossing {s}", uri=uri)
        for s, uri in ended.items()
        if s != "withdrawn"
    ]
    assert await cw.write(org, namespace, 0, writes) == [None] * 3
    versions = {s: (await _heads(entry, ended[s]))[-1] for s in ("superseded", "deleted")}
    old, gone = versions["superseded"], versions["deleted"]
    over = Read(old.content_version, old.head_version)
    again = _write(entry, "plain words again", over, uri=ended["superseded"])
    delete = Entry(
        ended["deleted"],
        Op.DELETE,
        over=Read(gone.content_version, gone.head_version),
        content_version=gone.content_version,
    )
    assert await cw.write(org, namespace, 0, [again, delete]) == [None, None]
    assert await content_erasure.erase_user(org, "ann", ["ann"]) == 1
    versions["erased"] = (await _heads(entry, ended["erased"]))[-1]
    withdrawn = _write(entry, "a zebra crossing withdrawn", uri=ended["withdrawn"])
    await _fail_heads(entry, withdrawn, monkeypatch)
    versions["withdrawn"] = (await _heads(entry, ended["withdrawn"]))[-1]
    assert versions["withdrawn"].state == "withdrawn"

    shard_id = entry.shard_of_bucket(0)
    result = content_masking.Result()
    await content_masking.mask_shard(shard_id, result)
    assert result.staged >= len(ended)
    # The run left every ended version's postings to the daily step.
    client = await content_directory.writer_client(shard_id)
    sql = (
        "SELECT count() AS n FROM postings WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64} "
        "AND doc_key8 = {k:UInt64} AND content_version = {v:UInt64}"
    )
    for s, head in versions.items():
        key = {"k": doc_key8(doc_address(ended[s])), "v": head.content_version}
        row = await client.query_one(sql, {"o": entry.org_id, "n": entry.ns_id, **key})
        assert row and int(row["n"]) > 0, s
    answer = await _search(entry)
    assert answer.hits[0].source_uri == _uri(ZEBRA)
    assert not {h.source_uri for h in answer.hits} & set(ended.values())


async def test_a_whole_org_search_sends_one_candidate_statement_to_each_shard(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "cs-org")
    other = await directory_cases.place(entry.org, "more", shards.pooled[1])
    assert other.shard_of_bucket(0) != entry.shard_of_bucket(0)
    await _docs(entry, 12)
    await _docs(other, 12)
    await refresh_term_stats(shards.pooled)
    _embeds(monkeypatch, entry)
    # "plain" is in eleven chunks of each namespace, past a target of two: each namespace's
    # list is cut at its own boundary, inside its shard's one statement.
    monkeypatch.setattr(settings, "knowledge_content_lexical_postings_per_term", 1)
    monkeypatch.setattr(settings, "knowledge_content_lexical_df_share_cap", 1.0)
    monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[content_search.OP], content_search.ORG, 60_000)
    tag = f"it-cs-org-{uuid.uuid4().hex[:12]}"
    with ch.query_tag(tag):
        answer = await content_search.search(
            entry.org,
            [entry.namespace, other.namespace],
            "zebra crossing plain",
            principals(),
            limit=5,
            lexical_weight=LEXICAL,
            whole_org=True,
        )
    assert (answer.shards, answer.answered) == (2, 2)
    assert [(c.reason, c.lexical, c.namespaces) for c in answer.coverage] == [
        ("lexical_capped", "capped", ["docs", "more"])
    ]
    client = ch_client_from_env()
    try:
        client.command("SYSTEM FLUSH LOGS query_log")
        # The log cuts the statement's text: the candidate statement is the search's one
        # read of a shard's postings. Its tag names the namespaces it read, which the
        # metering worker splits its CPU over.
        found = client.query(
            "SELECT current_database, extract(log_comment, '(?:^| )ns=([0-9,]+)') "
            "FROM system.query_log "
            "WHERE type = 'QueryFinish' AND splitByChar(' ', log_comment)[1] = {tag:String} "
            "AND has(tables, current_database || '.postings') AND event_date >= yesterday()",
            parameters={"tag": tag},
        ).result_rows
    finally:
        client.close()
    held = [
        (shards.databases[shards.pooled.index(e.shard_of_bucket(0))], str(e.ns_id))
        for e in (entry, other)
    ]
    assert sorted(found) == sorted(held)


def _united(i: int) -> str:
    """Doc 0 says "united states" once; docs 1 to 4 say united three times and docs 5 to 8
    states, in chunks whose postings outweigh doc 0's."""
    if i == 0:
        return "the united states"
    return f"united united united rivers {i}" if i < 5 else f"states states states lakes {i}"


async def test_a_chunk_only_its_pair_reaches_is_a_lexical_candidate_with_pairs_and_comes_first(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "cs-pairs")
    await _docs(entry, 9, _united)
    await refresh_term_stats(shards.pooled)
    # A target of two postings a word, a third less beside the pair: each word's read stops
    # at its heavier postings, before doc 0's.
    monkeypatch.setattr(settings, "knowledge_content_lexical_postings_per_term", 1)
    monkeypatch.setattr(settings, "knowledge_content_lexical_df_share_cap", 1.0)

    async def documents_vector(text: str, model: str, *, reads: Any) -> list[float]:
        return [float(x) for x in _query(entry, 0, 1)]

    monkeypatch.setattr(content_embedding, "documents_vector", documents_vector)
    params: list[Any] = []
    _sent(monkeypatch, params)

    async def search() -> content_search.ContentAnswer:
        return await content_search.search(
            entry.org, [entry.namespace], "united states", principals(), limit=5,
            lexical_weight=LEXICAL,
        )  # fmt: skip

    answer = await search()
    top = answer.hits[0]
    assert (top.source_uri, top.text, top.lexical_rank) == (_uri(0), _united(0), 1)
    assert params[-1]["x_pair_terms"] == [term_id("united states")]
    # The words' reads alone, at their whole target, do not reach it.
    monkeypatch.setattr(settings, "knowledge_content_lexical_pair_reads", 0)
    answer = await search()
    assert "x_pair_terms" not in params[-1]
    assert all(h.lexical_rank is None for h in answer.hits if h.source_uri == _uri(0))
    assert {h.source_uri for h in answer.hits if h.lexical_rank is not None} <= {
        _uri(i) for i in range(1, 9)
    }


async def _answers(entry: content_directory.Entry, sql: str, params: dict[str, Any]) -> None:
    """Send the candidate statement `sql` with `params` to the namespace's shard through the
    server's own client, a request of the statement's values and settings whose field and
    value limits clickhouse-local has none of, and check it answers without a row but the
    namespace's placement."""
    shard = entry.shard_of_bucket(0)
    client = await content_directory.search_client(shard)
    candidate = store.candidate_settings(threads=4, min_rows=0, query_id="")
    found = await store.candidates(client, shard, entry.org_id, sql, params, candidate)
    assert not found.vector and not found.lexical and set(found.placed) == {entry.ns_id}


@pytest.mark.parametrize("ranges", cut_ranges_bounds())
@pytest.mark.parametrize("namespaces", [1, WIDEST])
async def test_the_widest_statement_of_a_thousand_words_answers_over_http(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, namespaces: int, ranges: int
) -> None:
    monkeypatch.setattr(settings, "knowledge_content_lexical_cut_ranges", ranges)
    monkeypatch.setattr(settings, "knowledge_content_lexical_pair_reads", pair_reads_cap())
    entry = await _namespace(shards, "cs-wide")
    # A query of 1,000 words and a definition of 100 over the namespaces, a copy source
    # withheld in each and each spread over shards: the search reads the rarest words, cut
    # in the shard's ranges in four namespaces of five and read to a limit in the fifth,
    # beside the pair reads that fit. One namespace reads every word; 240 drop the
    # commonest.
    ns_ids = list(range(entry.ns_id, entry.ns_id + namespaces))
    query, names = widest_query(1000), widest_names(100)
    access = widest_scope(principals(), ns_ids)
    make, leg = widest_plan(widest_stats(ns_ids, query, names), query, names, access)
    plan, (sql, params, run_with) = fitted(entry.org_id, access, make, leg, _query(entry, 0, 1))
    assert bool(plan.dropped) == (namespaces > 1)
    assert run_with == {}
    await _answers(entry, sql, params)


async def test_forty_words_cut_in_each_of_the_widest_namespaces_answer_over_http(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "cs-cut")
    # 40 words cut in each namespace and 40 read to a limit in each: the search drops the
    # words whose reads would pass a value's bound.
    ns_ids = list(range(entry.ns_id, entry.ns_id + WIDEST))
    stats, words = cut_everywhere(ns_ids)
    access = widest_scope(principals(), ns_ids)
    make = functools.partial(content_search._lexical_plan, stats, words, [], None, {}, access)
    plan, (sql, params, _) = fitted(entry.org_id, access, make, None, _query(entry, 0, 1))
    assert plan.dropped > 0 and plan.bound == "value"
    await _answers(entry, sql, params)


# A `ch_cluster` of '', and one the test ClickHouse lists no cluster of: both kill on the
# server alone.
@pytest.mark.parametrize("cluster", ["", "no_such_cluster"])
async def test_a_kill_of_a_statement_already_ended_is_done(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, cluster: str
) -> None:
    monkeypatch.setattr(settings, "ch_cluster", cluster)
    client = await content_directory.search_client(shards.pooled[0])
    # No statement runs under the id: the server answers NOTHING_TO_KILL.
    await store.cancel(client, uuid.uuid4().hex)


# -- the glossary leg -----------------------------------------------------------------------

PHOENIX = {"term": "Phoenix", "aliases": ["payment migration"]}


def _defines(monkeypatch: pytest.MonkeyPatch, defined: dict[tuple[str, str], Any]) -> None:
    """The governed definitions of each (org, namespace) of `defined`, served by the term
    leg's match to a query that holds one of their names, as it serves them."""

    async def named_definitions(org: str, namespace: str, query: str) -> NamedDefinitions:
        value = defined.get((org, namespace))
        names = [value["term"], *value["aliases"]] if value else []
        if not glossary_search.held_names(query, names):
            return NamedDefinitions("complete")
        sha = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
        key = f"definition/{value['term'].lower()}"
        found = SharedDefinition(key, value, (org, namespace), datetime.now(UTC), "ev", 2, sha)
        return NamedDefinitions("complete", [found], {key: names})

    monkeypatch.setattr(glossary_search, "named_definitions", named_definitions)


async def _vectors(entry: content_directory.Entry, texts: dict[int, str]) -> None:
    """Documents `texts` (index to text) written with their vectors, document `i` in cluster
    `i % CLUSTERS`."""
    # Each document sends a term-count insert alongside the other tables.
    # Keep the 90-document fixture within the writer's connection pool.
    writes = (_write(entry, text, uri=_uri(i)) for i, text in texts.items())
    for batch in batched(writes, 32):
        assert await cw.write(entry.org, entry.namespace, 0, batch) == [None] * len(batch)
    vectors = []
    for i in texts:
        [head] = await _heads(entry, _uri(i))
        vectors.append(
            Embedded(
                doc_key=doc_address(_uri(i)),
                content_version=head.content_version,
                chunk=0,
                model=entry.models[0],
                values=_values(entry, i),
                scale=0.01,
                input_hmac=b"\x01" * 32,
                hidden=False,
                hidden_passage=0,
            )
        )
    assert await cw.submit_vectors(entry, vectors) == [True] * len(texts)


def _far(i: int) -> bool:
    """Whether document `i` lies outside the query's cluster (`_embeds`)."""
    return i % CLUSTERS != ZEBRA % CLUSTERS


def _near(count: int) -> list[int]:
    """The first `count` documents in the query's cluster."""
    return [i for i in range(count * CLUSTERS) if not _far(i)]


async def _glossary_search(
    entry: content_directory.Entry,
    query: str,
    *,
    limit: int = 5,
    readers: Sequence[bytes] = (),
    **kw: Any,
) -> content_search.ContentAnswer:
    caller = principals() | frozenset(readers)
    # Give both legs equal weight so a glossary-only hit can reach the page
    # among the near vector matches in these fixtures.
    return await content_search.search(
        entry.org, [entry.namespace], query, caller, limit=limit, lexical_weight=1.0, **kw
    )


async def test_an_alias_finds_a_passage_that_says_only_the_term_within_the_quarter(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A governed definition of Phoenix with the other name `payment migration`: a query for
    payment migration finds a passage that says only Phoenix, glossary-only, with its name,
    and one shard statement carries the name; without the leg it does not. The vector leg
    fuses its 20 best, all in the query's cluster, so a far passage is in neither leg's
    candidates without the names."""
    monkeypatch.setattr(settings, "knowledge_content_fusion_depth", 20)
    entry = await _namespace(shards, "cs-alias")
    texts = {i: f"plain text number {i}" for i in _near(20)}
    texts[6] = "Phoenix ships to every region next week"
    assert _far(6)
    await _vectors(entry, texts)
    _embeds(monkeypatch, entry)
    _defines(monkeypatch, {(entry.org, entry.namespace): PHOENIX})
    params: list[Any] = []
    sent = _sent(monkeypatch, params)
    off = await _glossary_search(entry, "payment migration status", glossary=False)
    assert _uri(6) not in {h.source_uri for h in off.hits} and off.glossary is None
    sent.clear()
    params.clear()
    on = await _glossary_search(entry, "payment migration status", glossary=True)
    assert sent == [entry.shard_of_bucket(0)]
    assert params[0]["x_sought"] == [[term_id("phoenix")]]
    assert params[0]["x_names"] == [[term_id("payment"), term_id("migration")]]
    named = [h for h in on.hits if h.glossary_name]
    assert [(h.source_uri, h.glossary_name, h.text) for h in named] == [
        (_uri(6), "Phoenix", texts[6])
    ]
    assert named[0].vector_rank is None and named[0].lexical_rank == 1
    assert on.glossary is not None and on.glossary.status == "expanded"
    assert [d.namespace for d in on.glossary.definitions] == [entry.namespace]
    assert on.coverage == []


async def test_a_name_two_namespaces_in_scope_define_differently_adds_nothing(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = f"cs-atlas-{uuid.uuid4().hex[:8]}"
    entries = [
        await directory_cases.place(org, name, shards.pooled[0]) for name in ("docs", "team")
    ]
    for entry in entries:
        await _vectors(entry, {i: f"Atlas notes number {i}" for i in range(4)})
    _embeds(monkeypatch, entries[0])
    _defines(
        monkeypatch,
        {
            (org, "docs"): {"term": "event loop", "aliases": ["Atlas"]},
            (org, "team"): {"term": "thread pool", "aliases": ["Atlas"]},
        },
    )

    async def readable_namespaces(org: str, namespace: str, names: list[str]) -> list[str]:
        return [namespace, *(n for n in names if n != namespace)]

    # The read check of each compared namespace is the cell's, which the leakage tests run.
    monkeypatch.setattr(glossary_search, "readable_namespaces", readable_namespaces)
    params: list[Any] = []
    _sent(monkeypatch, params)
    answer = await content_search.search(
        org, ["docs", "team"], "how does Atlas work", principals(), limit=5,
        lexical_weight=LEXICAL, glossary=True, glossary_namespaces=["docs", "team"],
    )  # fmt: skip
    assert answer.glossary is not None and answer.glossary.status == "ambiguous"
    assert sorted(d.namespace for d in answer.glossary.definitions) == ["docs", "team"]
    assert params and all("x_names" not in p for p in params)
    assert not any(h.glossary_name for h in answer.hits)


async def test_a_page_of_twenty_serves_at_most_five_glossary_only_passages(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Thirty far passages say only Phoenix; the vector leg fuses the sixty near ones, three
    times the page. A page of 20 serves 5 of the thirty, at their fused ranks."""
    monkeypatch.setattr(settings, "knowledge_content_fusion_depth", 60)
    entry = await _namespace(shards, "cs-quarter")
    near = _near(60)
    far = [i for i in range(160) if _far(i)][:30]
    texts = {i: f"plain text number {i}" for i in near}
    texts |= {i: f"Phoenix status report {i}" for i in far}
    await _vectors(entry, texts)
    _embeds(monkeypatch, entry)
    _defines(monkeypatch, {(entry.org, entry.namespace): PHOENIX})
    answer = await _glossary_search(entry, "payment migration", limit=20, glossary=True)
    assert len(answer.hits) == 20
    places = [i for i, h in enumerate(answer.hits) if h.glossary_name == "Phoenix"]
    assert len(places) == 5
    assert all(answer.hits[i].source_uri in {_uri(j) for j in far} for i in places)
    # At their fused ranks: each one's score orders it among the ordinary hits.
    scores = [h.score for h in answer.hits]
    assert scores == sorted(scores, reverse=True)


async def test_a_glossary_only_passage_the_caller_cannot_read_is_never_served(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_content_fusion_depth", 20)
    entry = await _namespace(shards, "cs-alias-narrow")
    texts = {i: f"plain text number {i}" for i in _near(20)}
    texts[6] = "Phoenix ships to every region next week"
    await _vectors(entry, texts)
    _embeds(monkeypatch, entry)
    _defines(monkeypatch, {(entry.org, entry.namespace): PHOENIX})
    narrow = _narrow(entry)
    await _group(entry, _uri(6), narrow)
    ana = narrow.members[0].principal
    found = await _glossary_search(entry, "payment migration status", glossary=True)
    assert _uri(6) not in {h.source_uri for h in found.hits}
    assert not any(h.glossary_name for h in found.hits)
    # Its reader is served it, with its name.
    found = await _glossary_search(entry, "payment migration status", readers=[ana], glossary=True)
    assert [h.source_uri for h in found.hits if h.glossary_name == "Phoenix"] == [_uri(6)]
