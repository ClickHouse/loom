"""The code class's graph count, which the vector method watch, a dry run and a build send,
reads each array's size and not its vectors on the configured ClickHouse: under FINAL,
releases 26.11 and older do not rewrite `length()` to the size subcolumn. Measured from
system.query_log; skips without LOOM_CH_HOST.

A defect this fails on: the count reads a tenth of the bytes of the vectors it passes or
more, or counts a stub, another model's row, a tombstoned row, a key's older version, a
module card or a file card without a summary."""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core.ch import CHClient, set_query_tag
from server.core.vectors.index.class_store import ClassIndexStore
from server.settings import settings
from tests.integration._resources import unique_org

# `oldest_clickhouse`: the oldest release Loom runs on reads every vector for `length()`
# under FINAL.
pytestmark = [pytest.mark.usefixtures("ch_target_required"), pytest.mark.oldest_clickhouse]

_NS = "counts"
# The configured width: a coded vector column takes vectors of exactly it.
_DIM = settings.embedding_dim
# By key number: heads of the model at the width, stubs (width 0, the zero placeholder an
# insert pads to), heads of another model, tombstoned heads. The first _REWRITTEN keys also
# hold an older version, written first.
_HEADS, _STUBS, _OTHER, _TOMBSTONED = 2000, 200, 100, 100
_REWRITTEN = 200
_ROWS = _HEADS + _STUBS + _OTHER + _TOMBSTONED
# code_summaries also holds module cards and file cards without a summary.
_MODULES, _UNSUMMARIZED = 100, 100


def _within(lo: int, n: int) -> str:
    return f"number >= {lo} AND number < {lo + n}"


_STUB = _within(_HEADS, _STUBS)
_FULL = f"arrayMap(j -> toFloat32(cityHash64(number, j) % 1000 / 1000 + 0.001), range({_DIM}))"
_NEWER = {
    "model": f"if({_within(_HEADS + _STUBS, _OTHER)}, 'other', 'm')",
    "dim": f"if({_STUB}, 0, {_DIM})",
    "vector": f"if({_STUB}, arrayWithConstant({_DIM}, toFloat32(0)), {_FULL})",
    "tomb": f"if({_within(_HEADS + _STUBS + _OTHER, _TOMBSTONED)}, now(), NULL)",
}
_OLDER = {"model": "'m'", "dim": str(_DIM), "vector": _FULL, "tomb": "NULL"}


def _inserts(rows: int, summaries: int, version: int, v: dict[str, str]) -> list[str]:
    return [
        "INSERT INTO loom.code_chunks (org, namespace, embedding_model, path, chunk_id, "
        "content, embedding, embedding_dim, tombstoned_at, version) "
        f"SELECT {{org:String}}, '{_NS}', {v['model']}, concat('p', toString(number)), "
        "toUUID('00000000-0000-0000-0000-000000000001'), 'text', "
        f"{v['vector']}, {v['dim']}, {v['tomb']}, {version} FROM numbers({rows})",
        "INSERT INTO loom.code_summaries (org, namespace, embedding_model, scope_type, "
        "scope_path, summary, embedding, embedding_dim, tombstoned_at, version) "
        f"SELECT {{org:String}}, '{_NS}', {v['model']}, "
        f"if({_within(_ROWS, _MODULES)}, 'module', 'file'), concat('p', toString(number)), "
        f"if({_within(_ROWS + _MODULES, _UNSUMMARIZED)}, '', 'a file'), "
        f"{v['vector']}, {v['dim']}, {v['tomb']}, {version} FROM numbers({summaries})",
    ]


@pytest.fixture
async def ch() -> AsyncIterator[CHClient]:
    c = CHClient()
    await c.connect()
    yield c
    await c.disconnect()


async def _read_bytes(ch: Any, tag: str) -> list[int]:
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    rows = await ch.query_all(
        "SELECT read_bytes FROM system.query_log WHERE type = 'QueryFinish' "
        "AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))",
        params={"tag": tag, "tag_sp": f"{tag} "},  # a statement digest may follow the tag
    )
    return [int(r["read_bytes"]) for r in rows]


async def test_the_code_graph_count_reads_the_sizes_not_the_vectors(ch: CHClient) -> None:
    org = unique_org("vector-count")
    older = _inserts(_REWRITTEN, _REWRITTEN, 1, _OLDER)
    newer = _inserts(_ROWS, _ROWS + _MODULES + _UNSUMMARIZED, 2, _NEWER)
    for sql in [*older, *newer]:
        await ch.execute(sql, {"org": org})
    tag = f"test.vector_count_reads.{secrets.token_hex(4)}"
    set_query_tag(tag)
    try:
        n = await ClassIndexStore("code", ch=ch).graph_rows(org, _NS, model="m", dim=_DIM)
    finally:
        set_query_tag("")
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
