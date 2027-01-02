"""The exact-key leg of a content search against main's, on a Postgres database and content
shards of the test's own (LOOM_PG_DSN, LOOM_CH_*)
(docs/architecture/content-shards.md#the-exact-key-leg): main's documents, one chunk each
with its keys, are copied to their shard with `cutover_org`, and the leg's page of a search
naming keys holds main's leg's hits (`lexical_leg.keys_page`) in main's order, with the same
keys held and the same distances, within the int8 vectors' rounding: for one key held by
more chunks than the ranking's window, or by more than the page within the window, several
keys where the count held decides, a key no chunk holds, a chunk a user erasure ended,
before and after the masking pass, and a reader main's label scope narrows. Each chunk's
vector lies at its own angle to the query, a fiftieth of a cosine from the next, so no order
rests on the rounding."""

from __future__ import annotations

import json
import math
import time
from collections.abc import AsyncIterator, Sequence
from typing import Any

import numpy as np
import pytest

from server.core import ch, content_directory
from server.core.label_scope import LabelScope, judged_as
from server.core.vectors.prefix import parse_prefix_label, project
from server.embedding import content as content_embedding
from server.erasure.app import content_masking
from server.knowledge.app import content_cutover, content_erasure, content_search, lexical_leg
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.app.search_legs import fused_rows
from server.knowledge.domain import content_search as search_domain
from server.knowledge.domain.access_groups import principals
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.domain.vector_copy import copy_rows
from server.settings import settings
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import unique_org
from tests.integration.test_content_cutover_pg import NS, _document, _main_head, _now

pytestmark = pytest.mark.asyncio

MORE = "more"
DAILY, HOURLY, WEEKLY = "orders_daily", "orders_hourly", "orders_weekly"
# A page of 5: the leg fetches 20 rows from a window of 40 (`fused_rows`).
LIMIT = 5


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        content_search.reset()
        yield found


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """A masking pass that takes every head written so far, and a budget no local statement
    reaches: the answer is whole."""
    monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.001)
    for shape in (content_search.ONE, content_search.SOME):
        monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[content_search.OP], shape, 60_000)


def _model() -> tuple[int, str]:
    parsed = parse_prefix_label(settings.content_provider_model())
    assert parsed is not None
    return parsed


def _at(cosine: float) -> list[float]:
    """A unit vector at `cosine` to the query, which lies along the first axis."""
    out = np.zeros(settings.embedding_dim)
    out[0], out[1] = cosine, math.sqrt(1 - cosine * cosine)
    return [float(x) for x in out]


QUERY = _at(1.0)


async def _doc(
    org: str, uri: str, keys: Sequence[str], cosine: float, *, ns: str = NS, user: str = "ana"
) -> None:
    """A document as main keeps it, live, of one chunk holding `keys` whose vector lies at
    `cosine` to the query: its `loom.documents` row, its chunk row with its vector in its
    `loom.chunk_ivf` row, and its Postgres head, written by `user`."""
    v = time.time_ns()
    text = f"text of {uri}\n"
    await _document(org, ns, uri, v, text, revision=1, title=f"title of {uri}")
    row = {
        "org": org,
        "namespace": ns,
        "source_uri": uri,
        "chunk_idx": 0,
        "content": text,
        "chunk_metadata": json.dumps({"char_start": 0, "revision": 1}),
        "embedding_model": _model()[1],
        "embedding_dim": settings.embedding_dim,
        "embedding": _at(cosine),
        "doc_version": v,
        "ingested_at": _now(),
        "created_at": _now(),
        "agent": "importer",
        "user_id": user,
        "session_id": "-",
        "keys": list(keys),
    }
    cell = ch.get_client()
    await cell.insert("chunk_ivf", copy_rows([row]))
    await cell.insert("chunks", [{**row, "embedding": []}])
    await _main_head(org, uri, v, text, revision=1, chunks=v, ns=ns, user_id=user)


Hit = tuple[bytes, int, int, tuple[str, ...]]


async def _main(org: str, keys: Sequence[str], namespaces: Sequence[str] = (NS,)) -> list[Any]:
    """Main's exact-key leg's page for a search of `LIMIT` over `namespaces`."""
    q = HybridSearchQuery(
        org=org,
        namespaces=tuple(namespaces),
        embedding_model=_model()[1],
        query_vec=QUERY,
        top_k=fused_rows(LIMIT),
        keys=list(keys),
    )
    return (await lexical_leg.keys_page(q)).hits


def _of_main(hits: Sequence[Any]) -> list[Hit]:
    return [
        (doc_address(h.source_uri), h.doc_version, h.chunk_idx, tuple(sorted(h.keys_matched)))
        for h in hits
    ]


class _Leg:
    """Each key page a content search fuses, recorded."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.pages: list[list[search_domain.Keyed]] = []
        fuse = search_domain.fuse

        def fused(*args: Any, keys: Sequence[search_domain.Keyed] = (), **kw: Any) -> Any:
            self.pages.append(list(keys))
            return fuse(*args, keys=keys, **kw)

        async def documents_vector(text: str, model: str, *, reads: Any) -> list[float]:
            parsed = parse_prefix_label(model)
            assert parsed is not None
            return project(QUERY, parsed[0])

        monkeypatch.setattr(search_domain, "fuse", fused)
        monkeypatch.setattr(content_embedding, "documents_vector", documents_vector)

    async def search(
        self, org: str, keys: Sequence[str], namespaces: Sequence[str] = (NS,), **kw: Any
    ) -> tuple[content_search.ContentAnswer, list[search_domain.Keyed]]:
        answer = await content_search.search(
            org,
            list(namespaces),
            "which table holds the daily orders",
            principals(),
            limit=LIMIT,
            lexical_weight=1.0,
            keys=list(keys),
            **kw,
        )
        assert answer.coverage == []
        return answer, self.pages[-1]


def _of_leg(page: Sequence[search_domain.Keyed]) -> list[Hit]:
    return [(r.key[1], r.key[2], r.key[3], tuple(sorted(r.matched))) for r in page]


def _same_distances(main: Sequence[Any], page: Sequence[search_domain.Keyed]) -> None:
    assert [r.distance for r in page] == pytest.approx([h.distance for h in main], abs=0.005)


async def test_one_key_held_past_the_window_fills_its_places_as_mains_group(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """45 chunks hold the one key, more than the window of 40, so both legs order the
    group by distance in one statement; the nearest 20 are not the first by address."""
    org = unique_org("key-group")
    for i in range(45):
        await _doc(org, f"doc://{i:02d}", [DAILY], 0.11 + 0.02 * i)
    assert await content_cutover.cutover_org(org) == [NS]
    main = await _main(org, [DAILY, "Orders_Daily"])
    leg = _Leg(monkeypatch)
    answer, page = await leg.search(org, [DAILY, "Orders_Daily"])
    assert len(main) == 20 and [h.source_uri for h in main][:2] == ["doc://44", "doc://43"]
    assert _of_leg(page) == _of_main(main)
    _same_distances(main, page)
    # The page's passages say which of the query's keys they hold.
    assert answer.hits and all(h.keys_matched == (DAILY,) for h in answer.hits if h.keys_rank)


async def test_one_key_held_within_the_window_keeps_its_nearest_as_main(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """30 chunks hold the one key, more than the page's 20 and fewer than the window of 40,
    so both legs read the whole group with its distances and keep the nearest 20."""
    org = unique_org("key-rows")
    for i in range(30):
        await _doc(org, f"doc://{i:02d}", [DAILY], 0.11 + 0.02 * i)
    assert await content_cutover.cutover_org(org) == [NS]
    main = await _main(org, [DAILY])
    leg = _Leg(monkeypatch)
    _, page = await leg.search(org, [DAILY])
    assert len(main) == 20 and [h.source_uri for h in main][:2] == ["doc://29", "doc://28"]
    assert _of_leg(page) == _of_main(main)
    _same_distances(main, page)


async def test_the_count_of_keys_held_ranks_first_then_distance_as_mains(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("key-count")
    await _doc(org, "doc://three", [DAILY, HOURLY, WEEKLY], 0.1)
    await _doc(org, "doc://two-far", [DAILY, HOURLY], 0.5)
    await _doc(org, "doc://two-near", [DAILY, HOURLY], 0.9)
    await _doc(org, "doc://one-near", [DAILY], 0.99)
    await _doc(org, "doc://one-far", [WEEKLY, "orders_yearly"], 0.3)
    await _doc(org, "doc://one-farther", [HOURLY], 0.2)
    await _doc(org, "doc://none", ["orders_monthly"], 0.95)
    assert await content_cutover.cutover_org(org) == [NS]
    keys = [DAILY, HOURLY, WEEKLY]
    main = await _main(org, keys)
    leg = _Leg(monkeypatch)
    _, page = await leg.search(org, keys)
    assert [h.source_uri for h in main] == [
        "doc://three",
        "doc://two-near",
        "doc://two-far",
        "doc://one-near",
        "doc://one-far",
        "doc://one-farther",
    ]
    assert _of_leg(page) == _of_main(main)
    _same_distances(main, page)
    # A key no chunk holds finds nothing in either.
    assert await _main(org, ["orders_never"]) == []
    _, page = await leg.search(org, ["orders_never"])
    assert page == []


async def test_a_chunk_a_user_erasure_ended_leaves_the_page_before_and_after_the_mask(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("key-erased")
    await _doc(org, "doc://kept", [DAILY], 0.5)
    await _doc(org, "doc://erased", [DAILY], 0.9, user="ann")
    await _doc(org, "doc://other", [DAILY], 0.3)
    assert await content_cutover.cutover_org(org) == [NS]
    main = await _main(org, [DAILY])
    assert [h.source_uri for h in main] == ["doc://erased", "doc://kept", "doc://other"]
    kept = [h for h in main if h.source_uri != "doc://erased"]
    leg = _Leg(monkeypatch)
    _, page = await leg.search(org, [DAILY])
    assert _of_leg(page) == _of_main(main)
    assert await content_erasure.erase_user(org, "ann", ["ann"]) == 1
    _, page = await leg.search(org, [DAILY])
    assert _of_leg(page) == _of_main(kept)
    entry = (await content_directory.resolve(org, [NS])).placed[NS]
    shard = entry.shard_of(doc_address("doc://erased"))
    await content_masking.mask_shard(shard, content_masking.Result())
    _, page = await leg.search(org, [DAILY])
    assert _of_leg(page) == _of_main(kept)
    _same_distances(kept, page)


async def test_a_reader_mains_label_scope_narrows_reads_the_keys_main_serves_it(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("key-labels")
    await _doc(org, "doc://docs", [DAILY], 0.5)
    await _doc(org, "doc://more", [DAILY], 0.9, ns=MORE)
    assert await content_cutover.cutover_org(org) == sorted([NS, MORE])
    labels = LabelScope(targets=(NS,))

    async def loader(org: str, targets: Any) -> LabelScope:
        return labels

    with judged_as(loader):
        main = await _main(org, [DAILY], [NS, MORE])
    assert [h.source_uri for h in main] == ["doc://docs"]
    leg = _Leg(monkeypatch)
    _, page = await leg.search(org, [DAILY], [NS, MORE], labels=labels)
    assert _of_leg(page) == _of_main(main)
    _, whole = await leg.search(org, [DAILY], [NS, MORE])
    assert len(whole) == 2
