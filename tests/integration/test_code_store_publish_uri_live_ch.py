"""A publication whose batch binds more than ClickHouse's URL accepts still lands (real
ClickHouse).

The statements that copy rows run through the driver's command path, which sends every
bound parameter in the URL; ClickHouse refuses a URL over `http_max_uri_size` (1 MiB) with
"HTTP request URI invalid or too long". A member whose chunk ids are numbered with its own
seed (an index of a branch that existed before the store did) binds, for a batch of its
paths, every id and the store's id for it: 14,000 chunks are 1.1 MB of ids, over the limit.
The deployment raises `http_max_field_value_size` (32 MiB), so the same lists pass the
form-encoded reads that count the rows first and fail only the copy; a stock ClickHouse
refuses them one step earlier ("Field value too long"). Either way, none of it is sent whole.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import id_seed, store_publish
from server.code.domain.index import stores
from server.code.domain.index.stores import MEMBERS_TABLE
from server.code.store.index import CodeRepo
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

FILES = 14
FUNCTIONS = 1_000  # one chunk each: FILES * FUNCTIONS = 14,000 ids a side, 1.1 MB
STORE_SEED = "store-seed-" + "b" * 8


def _source(file: int) -> bytes:
    lines: list[str] = []
    for i in range(FUNCTIONS):
        lines += [
            f"def fn_{file}_{i}(a, b):",
            f'    """Doc {file} {i}."""',
            f"    total = a + b + {file * 100_000 + i}",
            "    for k in range(10):",
            f"        total += k * {i + 1}",
            "    return total",
            "",
            "",
        ]
    return "\n".join(lines).encode()


@pytest.fixture
async def env(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    from server.code.app.index.ingest import ingest_file
    from server.core.ch import get_client
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    await get_client().connect()
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    org, tag = unique_org("store-uri"), os.urandom(4).hex()
    member, store = f"code-dev-{tag}", "crs-" + os.urandom(12).hex()
    id_seed.reset()
    repo = CodeRepo()
    paths = [f"src/mod_{i:02d}.py" for i in range(FILES)]
    gate = asyncio.Semaphore(4)

    async def ingest(i: int) -> None:
        async with gate:
            await ingest_file(
                repo,
                org,
                member,
                path=paths[i],
                source=_source(i),
                commit_sha="a" * 40,
                embedding_model=embedder.model_name,
                embedder=embedder,
            )

    # The member is indexed on its own, its ids numbered with its own name; the store it
    # is published into takes another seed, so every id of its paths is remapped.
    await asyncio.gather(*(ingest(i) for i in range(FILES)))
    monkeypatch.setattr(stores, "store", lambda o, s: SimpleNamespace(id_seed=STORE_SEED))
    try:
        yield repo, org, member, store, paths
    finally:
        id_seed.reset()
        for table in (*await repo.store_chunk_tables(), MEMBERS_TABLE):
            for ns in (member, store):
                ch_client.command(
                    f"ALTER TABLE {table} DELETE WHERE org = {{o:String}} AND namespace = {{n:String}}"
                    " SETTINGS mutations_sync = 1",
                    parameters={"o": org, "n": ns},
                )


async def _count(repo: Any, table: str, org: str, ns: str) -> int:
    row = await repo._ch.query_one(
        f"SELECT count() AS n FROM {table} FINAL WHERE org = {{o:String}} AND namespace = {{n:String}}"
        " AND tombstoned_at IS NULL",
        {"o": org, "n": ns},
    )
    return int((row or {}).get("n") or 0)


async def test_a_batch_whose_remap_passes_the_url_limit_is_published(env: Any) -> None:
    repo, org, member, store, paths = env
    served = store_publish._served_table()
    tables = await repo.store_chunk_tables()
    own = await _count(repo, served, org, member)
    assert own == FILES * FUNCTIONS
    out = store_publish.Published()

    # One batch, as `publish` cuts it: every path of the member, 14,000 ids to remap.
    await store_publish._publish_batch(repo, org, member, store, paths, served, tables, out)

    assert out.store_rows >= own and out.member_rows == own and out.tombstoned == 0
    assert await _count(repo, served, org, store) == own, "every chunk is the store's"
    assert await _count(repo, MEMBERS_TABLE, org, member) == own, "the member names each one"
