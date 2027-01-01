"""The code class's graph count, which the vector method watch, a dry run and a build send,
reads each array's size and not its vectors on the configured ClickHouse: under FINAL,
releases 26.11 and older do not rewrite `length()` to the size subcolumn. Measured from
system.query_log; skips without LOOM_CH_HOST.

A defect this fails on: the count reads a tenth of the bytes of the vectors it passes or
more, or counts a stub. tests/unit/test_vector_counts_read_no_vectors_local_ch.py pins
every count's answer on clickhouse-local."""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator

import pytest

from server.core.ch import CHClient, query_tag
from server.core.vectors.index.class_store import ClassIndexStore
from server.settings import settings
from tests.integration._resources import unique_org

# `oldest_clickhouse`: the oldest release Loom runs on reads every vector for `length()`
# under FINAL.
pytestmark = [pytest.mark.usefixtures("ch_target_required"), pytest.mark.oldest_clickhouse]

_NS = "counts"
# The configured width: a coded vector column takes vectors of exactly it.
_DIM = settings.embedding_dim
# By key number, in each table: heads of the model at the width, then stubs (width 0 and
# the zero placeholder an insert pads an empty vector to).
_HEADS, _STUBS = 2000, 200
_STUB = f"number >= {_HEADS}"
_FULL = f"arrayMap(j -> toFloat32(cityHash64(number, j) % 1000 / 1000 + 0.001), range({_DIM}))"
_VECTOR = f"if({_STUB}, arrayWithConstant({_DIM}, toFloat32(0)), {_FULL})"
_WIDTH = f"if({_STUB}, 0, {_DIM})"
_INSERTS = (
    "INSERT INTO loom.code_chunks (org, namespace, embedding_model, path, chunk_id, content, "
    "embedding, embedding_dim) "
    f"SELECT {{org:String}}, '{_NS}', 'm', concat('p', toString(number)), "
    f"toUUID('00000000-0000-0000-0000-000000000001'), 'text', {_VECTOR}, {_WIDTH} "
    f"FROM numbers({_HEADS + _STUBS})",
    # File cards with a summary, which the class counts beside the chunks.
    "INSERT INTO loom.code_summaries (org, namespace, embedding_model, scope_type, "
    "scope_path, summary, embedding, embedding_dim) "
    f"SELECT {{org:String}}, '{_NS}', 'm', 'file', concat('p', toString(number)), 'a file', "
    f"{_VECTOR}, {_WIDTH} FROM numbers({_HEADS + _STUBS})",
)


@pytest.fixture
async def ch() -> AsyncIterator[CHClient]:
    c = CHClient()
    await c.connect()
    yield c
    await c.disconnect()


async def _read_bytes(ch: CHClient, tag: str) -> list[int]:
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    rows = await ch.query_all(
        "SELECT read_bytes FROM system.query_log WHERE type = 'QueryFinish' "
        "AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))",
        params={"tag": tag, "tag_sp": f"{tag} "},  # a statement digest may follow the tag
    )
    return [int(r["read_bytes"]) for r in rows]


async def test_the_code_graph_count_reads_the_sizes_not_the_vectors(ch: CHClient) -> None:
    org = unique_org("vector-count")
    for sql in _INSERTS:
        await ch.execute(sql, {"org": org})
    tag = f"test.vector_count_reads.{secrets.token_hex(4)}"
    with query_tag(tag):
        n = await ClassIndexStore("code", ch=ch).graph_rows(org, _NS, model="m", dim=_DIM)
    (stored,) = await ch.query_all(
        "SELECT (SELECT sum(length(embedding)) FROM loom.code_chunks WHERE org = {org:String})"
        " + (SELECT sum(length(embedding)) FROM loom.code_summaries WHERE org = {org:String})"
        " AS n",
        {"org": org},
    )
    vector_bytes = 2 * int(stored["n"])  # BFloat16
    assert n == 2 * _HEADS
    (read,) = await _read_bytes(ch, tag)
    assert read < vector_bytes / 10, (read, vector_bytes)
