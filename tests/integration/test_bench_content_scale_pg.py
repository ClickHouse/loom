"""The content scale ladder's loader and searches (`bench/content_scale_load.py`) on a
Postgres database and content shards of the test's own (LOOM_PG_DSN, LOOM_CH_*): the
generator's documents written through the content writers in each reader's access group,
every vector of record landing; a search over them, its query embedded as the generator's
vector, answering the same page warm, with the shards' file caches dropped and fully cold,
every cache-drop statement accepted by the server; each search's statements found in the
query log under its own tag; and, the term statistics refreshed, the exact hybrid truth's
top 10 met by the search."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from bench import content_scale_corpus as corpus
from bench import content_scale_load as load
from bench import content_scale_rig as rig
from bench import content_scale_run as run
from server.core import ch
from server.knowledge.app import content_search
from server.settings import settings
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from tests.integration._content_shards import Shards, settle_term_changes, writer_shards
from tests.integration.test_content_writers_pg import _namespace

pytestmark = pytest.mark.asyncio

DOCUMENTS = 60
GROUPS = 4


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        yield found


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Batches sent at once, slices read whole, every vector candidate rescored in one
    round, and a budget no local statement reaches: both legs rank every row exactly, as
    the truth does."""
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    monkeypatch.setattr(settings, "content_exhaustive_rows", 10**9)
    monkeypatch.setattr(settings, "content_rescore_round", 10**4)
    monkeypatch.setattr(settings, "content_rescore_limit", 10**4)
    monkeypatch.setattr(settings, "content_retrain_growth", 1e9)
    monkeypatch.setattr(settings, "content_training_check_seconds", 3600.0)
    for shape in (content_search.ONE, content_search.SOME):
        monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[content_search.OP], shape, 60_000)
    content_search.reset()


async def test_loaded_documents_answer_their_truth_alike_warm_and_cold(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "ladder")
    monkeypatch.setattr(load, "ORG", entry.org)
    spec = corpus.Spec(seed=3, dims=load.width(entry), topics=8, words=40)
    layout = corpus.Layout("fixed", DOCUMENTS, fixed_groups=GROUPS)
    docs = list(corpus.documents(spec, 0, DOCUMENTS))

    loaded = await load.write_batch(entry, docs, layout)

    chunks = sum(len(d.texts) for d in docs)
    assert loaded == load.Loaded(documents=DOCUMENTS, chunks=chunks)

    # The hour of term changes settled, as a rung waits for it, then the refresh.
    shard = entry.shard_of_bucket(0)
    await settle_term_changes([shard])
    await load.term_statistics(shard, wait_s=0)

    queries = corpus.queries(spec, 4)
    readers = {"all": list(range(GROUPS)), "half": [0, 2]}
    truth_chunks = [
        rig.Chunk(
            load.chunk_id(d.index, c),
            entry.namespace,
            layout.group_of(d.index),
            d.vectors[c],
            d.texts[c],
            load.chunk_key(entry, d, c),
            counted=False,  # access-listed, as every ladder document is
        )
        for d in docs
        for c in range(len(d.texts))
    ]
    scopes = {"one": frozenset({entry.namespace})}
    terms = [t for q in queries for t in rig.query_terms(q.text)]
    stats = rig.frequencies([truth_chunks], scopes, terms)
    cases = [rig.Case(name, "one", frozenset(g)) for name, g in readers.items()]
    truth = rig.hybrid_truth(
        [truth_chunks], [(q.vector, q.text) for q in queries], cases, scopes, stats
    )
    servers = await run.reached(shard, ch.get_client())
    assert len(servers) == 1  # the test's one ClickHouse, under two endpoints

    for name, groups in readers.items():
        readable = {c.id for c in truth_chunks if c.group in groups}
        for q, want in zip(queries, truth[name], strict=True):
            with load.generator_embeds(queries):
                pages = {
                    cache: await load.measured(
                        load.search_of(
                            [entry.namespace], q.text, groups, whole_org=False, early=False
                        ),
                        servers,
                        cache,
                    )
                    for cache in load.Cache
                }
            warm = pages[load.Cache.WARM]
            assert len(warm.page) == rig.TOP and warm.coverage == 0
            assert set(warm.page) <= readable
            assert pages[load.Cache.COLD_DATA].page == warm.page
            assert pages[load.Cache.COLD].page == warm.page
            assert rig.recall_at(warm.page, want) == 1.0, (name, q.text)
            for found in pages.values():
                assert found.reads.statements >= 1
                assert found.reads.bytes > 0
