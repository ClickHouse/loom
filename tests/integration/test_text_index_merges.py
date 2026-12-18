"""`loom.chunks`' two text indexes through merges, on a live ClickHouse: with
`knowledge_text_index_merges` on, the table-settings step of `loom migrate`
(`server.core.schema.table_settings`) lets merges keep both indexes, so a literal filter
skips the granules of a merged part that hold none of its tokens and the literal path
reads `index`; off, a merged part lacks both, the filter reads all of its granules and
the path reads `scan`. The ranked lexical leg answers the same page in both states, and
no org's search returns another's chunks of the merged part.

Destructive: it changes the shared table's setting, merges a partition with `OPTIMIZE`
and builds the indexes into every part out of band; the setting is restored at teardown.
The rows sit in a month of their own, so the merge rewrites only them. Skips without
LOOM_CH_HOST."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest

from scripts.ops import materialize_partitions
from server.core.schema import build_check, table_settings
from server.knowledge.domain.docset import DocSetFilter, docset_sql
from tests.integration._resources import unique_org

pytestmark = pytest.mark.destructive

NS = "docs"
MODEL = "merge-fixture"
DIM = 3072
# The month the rows are written in, and its partition: no other test writes it.
CREATED_AT = "2001-02-10 00:00:00"
PARTITION = "200102"
ROWS = 2000
NEEDLE = "zebranarwhal"
# A literal whose one whole inner token is the needle, between the spaces around it.
LITERAL = f" {NEEDLE} "


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import CHClient

    client = CHClient()
    await client.connect()
    yield client
    await client.disconnect()


@pytest.fixture
def merges(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[bool], None]]:
    """Set `knowledge_text_index_merges` and run the step as `loom migrate` does; the
    table's own value comes back at teardown."""
    from server.settings import settings

    (engine,) = ch_client.query(
        table_settings.ENGINE_SQL, parameters=table_settings.engine_params()
    ).result_rows[0]
    before = table_settings.current(str(engine))

    def set_merges(on: bool) -> None:
        monkeypatch.setattr(settings, "knowledge_text_index_merges", on)
        assert table_settings.apply(ch_client, lambda stmt: {"alter_sync": 2}) == 0
        (now,) = ch_client.query(
            table_settings.ENGINE_SQL, parameters=table_settings.engine_params()
        ).result_rows[0]
        assert table_settings.current(str(now)) == table_settings.wanted()

    yield set_merges
    ch_client.command(table_settings.statement(before), settings={"alter_sync": 2})


async def _write(ch: Any, org: str, batch: str, *, needle_rows: int) -> None:
    """`ROWS` chunks of one batch, one insert: one part. The first `needle_rows` by key
    hold the needle, so they sit in the first granule of the batch."""
    await ch.execute(
        f"""
        INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context,
            doc_version, embedding_model, embedding_dim, embedding, created_at)
        SELECT {{org:String}}, {{ns:String}},
            concat('kb://', {{batch:String}}, '/', leftPad(toString(number), 5, '0')), 0,
            concat('alpha ', if(number < {int(needle_rows)}, {{needle:String}}, 'hay'),
                   ' word', toString(number)),
            'Runbook', 1, {{model:String}}, {DIM},
            arrayWithConstant({DIM}, toBFloat16(0.1)), {{at:DateTime}}
        FROM numbers({ROWS})
        """,
        params={
            "org": org,
            "ns": NS,
            "batch": batch,
            "needle": NEEDLE,
            "model": MODEL,
            "at": CREATED_AT,
        },
        settings={"async_insert": 0},
    )


def _merge(ch_client: Any) -> None:
    """One part for the month."""
    ch_client.command(
        f"OPTIMIZE TABLE loom.chunks PARTITION ID '{PARTITION}' FINAL", settings={"alter_sync": 2}
    )
    parts = ch_client.query(
        "SELECT count() FROM system.parts WHERE active AND database = currentDatabase() "
        "AND table = 'chunks' AND partition_id = {p:String}",
        parameters={"p": PARTITION},
    ).result_rows[0][0]
    assert parts == 1


def _lacking_in_month(ch_client: Any) -> dict[str, int]:
    out = {}
    for name, column in table_settings.CHUNKS_TEXT_INDEXES.items():
        sql = build_check.index_probe_sql("loom.chunks", column, in_partition=True)
        plan = "\n".join(
            str(r[0]) for r in ch_client.query(sql, parameters={"partition": PARTITION}).result_rows
        )
        out[name] = build_check.parts_lacking_index(plan, name)
    return out


async def _literal_granules(ch: Any, org: str) -> tuple[int, int]:
    """(initial, selected) granules of the `content_text` step in the plan of the
    literal filter `contains: LITERAL` over the org's namespace."""
    terms, params = docset_sql(DocSetFilter(contains=LITERAL))
    where = " AND ".join(["org = {org:String}", "namespace = {ns:String}", *terms])
    rows = await ch.query_all(
        f"EXPLAIN json = 1, indexes = 1 SELECT source_uri FROM loom.chunks WHERE {where}",
        {**params, "org": org, "ns": NS},
    )
    stack = [p["Plan"] for p in json.loads("\n".join(str(v) for r in rows for v in r.values()))]
    while stack:
        node = stack.pop()
        for step in node.get("Indexes") or []:
            if step.get("Type") == "Skip" and step.get("Name") == "content_text":
                return int(step["Initial Granules"]), int(step["Selected Granules"])
        stack.extend(node.get("Plans") or [])
    raise AssertionError("the plan reads no content_text step")


async def _page(ch: Any, org: str) -> list[str]:
    """The addresses of the ranked lexical leg's page for the needle, under the literal
    and `match: "all"`, in its order."""
    from server.knowledge.app import bm25 as knowledge_bm25
    from server.knowledge.app import lexical_leg
    from server.knowledge.app.search import HybridSearchQuery

    tokens = [NEEDLE]
    avgdl, idfs = await knowledge_bm25.lexical_stats(
        ch, org=org, namespaces=[NS], embedding_model=MODEL, tokens=tokens
    )
    q = HybridSearchQuery(
        org=org,
        namespaces=(NS,),
        embedding_model=MODEL,
        query_vec=[0.1] * DIM,
        top_k=50,
        tokens=tokens,
        idfs=idfs,
        avgdl=avgdl,
        every_token=["alpha"],
        docset=DocSetFilter(contains=LITERAL),
    )
    page = await lexical_leg.rank(q, ch=ch)
    return [h.source_uri for h in page.hits]


async def _literal_path(ch: Any) -> str | None:
    from server.knowledge.app import literal_path

    literal_path._CACHE.clear()
    return await literal_path.for_search(DocSetFilter(contains=LITERAL), [], ch)


async def test_merges_keep_both_indexes_only_with_the_setting_on(
    ch: Any, ch_client: Any, merges: Callable[[bool], None]
) -> None:
    """Fails when a merge with the setting on leaves out an index, when a literal filter
    reads every granule of the merged part there, when the path reads `scan` once every
    part holds both indexes, when the setting off leaves an index on a merged part, or
    when the ranked page differs between the two states or holds another org's chunk."""
    org, other = unique_org("text-merges"), unique_org("text-merges-other")
    merges(True)
    for batch in ("b0", "b1", "b2"):
        await _write(ch, org, batch, needle_rows=20 if batch == "b0" else 0)
    await _write(ch, other, "other", needle_rows=ROWS)
    _merge(ch_client)
    assert _lacking_in_month(ch_client) == {"content_text": 0, "context_text": 0}
    initial, selected = await _literal_granules(ch, org)
    assert 0 < selected < initial
    # The turn-on procedure's builds, for the parts merged before the change.
    args = ["--table", "chunks", "--poll-s", "0.2", "--yes"]
    for index in table_settings.CHUNKS_TEXT_INDEXES:
        assert materialize_partitions.main([*args, "--index", index], ch=ch_client) == 0
    assert await _literal_path(ch) == "index"
    kept = await _page(ch, org)
    assert len(kept) == 20 and all(uri.startswith("kb://b0/") for uri in kept)

    merges(False)
    await _write(ch, org, "b3", needle_rows=0)
    _merge(ch_client)
    assert _lacking_in_month(ch_client) == {"content_text": 1, "context_text": 1}
    initial, selected = await _literal_granules(ch, org)
    assert selected == initial
    assert await _literal_path(ch) == "scan"
    assert await _page(ch, org) == kept
    theirs = await _page(ch, other)
    assert len(theirs) == 50 and all(uri.startswith("kb://other/") for uri in theirs)
