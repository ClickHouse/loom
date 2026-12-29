"""A content search on a Postgres database and content shards of the test's own
(LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-shards.md#a-content-search): written
documents come back by both legs with their passages opened from the shard's segments under
their source keys, never another org's on the same shard, whose documents at the same
addresses match the query too; a document narrowed to one reader leaves everyone else's
page at the head check, its stale code and posting rows still in the legs; the search
sends one candidate statement to the shard; and a hedge's kill of a statement already
ended is done on one server."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any

import numpy as np
import pytest

from server.core import content_directory
from server.embedding import content as content_embedding
from server.knowledge.app import content_search
from server.knowledge.app import content_writer as cw
from server.knowledge.domain.access_groups import namespace_group, principals
from server.knowledge.domain.content_batch import Embedded
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.store import content_search as store
from server.settings import settings
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from tests.integration._content_shards import Shards, writer_shards
from tests.integration.test_content_writers_pg import _heads, _namespace, _narrow, _write
from tests.integration.test_vector_leg_pg import CLUSTERS, _group, _query, _values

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

    async def documents_vector(text: str, model: str) -> list[float]:
        assert model == entry.models[0]
        return [float(x) for x in _query(entry, ZEBRA % CLUSTERS, 1)]

    monkeypatch.setattr(content_embedding, "documents_vector", documents_vector)


def _sent(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The shards each candidate statement went to, as they are sent."""
    sent: list[int] = []
    real = store.candidates

    async def candidates(
        client: Any, shard: int, org_id: int, sql: str, params: Any, s: Any
    ) -> Any:
        sent.append(shard)
        return await real(client, shard, org_id, sql, params, s)

    monkeypatch.setattr(store, "candidates", candidates)
    return sent


async def _search(
    entry: content_directory.Entry, readers: Sequence[bytes] = ()
) -> content_search.ContentAnswer:
    caller = principals() | frozenset(readers)
    return await content_search.search(
        entry.org, [entry.namespace], "zebra crossing", caller, limit=5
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
