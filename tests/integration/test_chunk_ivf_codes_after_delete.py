"""A codes-first read of `loom.chunk_ivf` stays codes-first after an erasure's lightweight
delete, on a real ClickHouse, through the server's own client: the delete writes no patch
part, the read still takes the codes, returns none of the deleted rows, and reads about
the bytes it read before.

50,000 rows of one org at the width the migrator declared the table's codec at, a tenth
of them one user's; a read of the ten nearest rows to one of that user's vectors, before
and after a user erasure deletes them (`steps_memory.delete_chunk_ivf_by_user`). Skips on
a ClickHouse whose table carries no `Quantized` codec.

A defect these fail on: a delete that writes a patch part (ClickHouse then skips the lazy
rescore and the read takes more bytes than a plain scan), a read that returns a deleted
row, and a delete that makes the codes-first read read more than a tenth more.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core.ch import get_client, query_tag
from server.core.schema.vector_codec_ddl import codec_width
from server.core.vectors import codes_state
from server.core.vectors.search_settings import vector_search_settings
from server.erasure.store import steps_memory
from tests.integration import _in_process
from tests.integration._resources import unique_org

pytestmark = pytest.mark.slow

ROWS = 50_000
BATCH = 5_000  # rows an insert writes: a whole batch of wide vectors is one block
ERASED = "erased"  # the user of every tenth row
TABLE = "loom.chunk_ivf"
# Each row's vector is a pseudo-random function of its number, so the test can name one;
# row 0 is the erased user's.
_VECTOR = "arrayMap(i -> toFloat32(cityHash64(number, i) % 2001) / 1000 - 1, range({width:UInt32}))"
_FILL = (
    f"INSERT INTO {TABLE} (org, namespace, embedding_model, source_uri, chunk_idx, "
    "doc_version, user_id, embed_input_sha256, embedding) "
    "SELECT {org:String}, 'docs', 'it-model', concat('doc://', toString(intDiv(number, 100))), "
    f"toUInt32(number % 100), 1, if(number % 10 = 0, '{ERASED}', 'kept'), toString(number), "
    f"{_VECTOR} FROM numbers({{start:UInt64}}, {BATCH})"
)
_REFERENCE = f"SELECT {_VECTOR} AS v FROM numbers(1)"


@pytest.fixture(autouse=True)
async def _stores_connected() -> AsyncIterator[None]:
    async with _in_process.stores():
        yield


async def _width() -> int | None:
    row = await get_client().query_one(
        "SELECT compression_codec FROM system.columns WHERE database = currentDatabase() "
        "AND table = 'chunk_ivf' AND name = 'embedding'"
    )
    return codec_width(str((row or {}).get("compression_codec") or ""))


async def _nearest(org: str, reference: list[float], tag: str) -> tuple[list[str], int]:
    """The ten nearest rows' embedding inputs, and the bytes the read read."""
    ch = get_client()
    settings = vector_search_settings(limit=10, table=TABLE)
    assert "vector_search_use_quantized_codes = 1" in settings
    with query_tag(tag):
        rows = await ch.query_all(
            f"SELECT embed_input_sha256 FROM {TABLE} "
            "WHERE org = {org:String} AND namespace = 'docs' AND embedding_model = 'it-model' "
            "ORDER BY cosineDistance(embedding, {ref:Array(Float32)}) ASC LIMIT 10 "
            f"{settings}",
            {"org": org, "ref": reference},
        )
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    logged = await ch.query_one(
        "SELECT read_bytes FROM system.query_log WHERE type = 'QueryFinish' "
        "AND log_comment LIKE {tag:String} AND has(tables, {table:String}) "
        "ORDER BY event_time_microseconds DESC LIMIT 1",
        {"tag": f"{tag}%", "table": TABLE},
    )
    assert logged is not None
    return [str(r["embed_input_sha256"]) for r in rows], int(logged["read_bytes"])


async def _patch_parts() -> int:
    row: dict[str, Any] = dict(
        await get_client().query_one(
            "SELECT count() AS n FROM system.parts WHERE database = currentDatabase() "
            "AND table = 'chunk_ivf' AND active AND startsWith(name, 'patch')"
        )
        or {}
    )
    return int(row.get("n") or 0)


async def test_a_codes_first_read_stays_codes_first_after_a_users_erasure() -> None:
    width = await _width()
    if width is None:
        pytest.skip("loom.chunk_ivf carries no Quantized codec on this ClickHouse")
    org, ch = unique_org("ivf-codes"), get_client()
    for start in range(0, ROWS, BATCH):
        await ch.execute(_FILL, params={"org": org, "width": width, "start": start})
    reference = list((await ch.query_one(_REFERENCE, {"width": width}) or {})["v"])
    tag = f"test.chunk-ivf-codes.{uuid.uuid4().hex[:8]}"

    before, read_before = await _nearest(org, reference, f"{tag}.before")
    assert before[0] == "0"  # the erased user's row is the nearest

    assert await steps_memory.delete_chunk_ivf_by_user(org, ERASED) == ROWS // 10
    await codes_state.probe(ch)
    assert codes_state.codes_apply(TABLE, "embedding")
    assert await _patch_parts() == 0

    after, read_after = await _nearest(org, reference, f"{tag}.after")
    assert len(after) == 10
    assert not [sha for sha in after if int(sha) % 10 == 0], after
    assert read_after <= 1.1 * read_before, (read_before, read_after)
