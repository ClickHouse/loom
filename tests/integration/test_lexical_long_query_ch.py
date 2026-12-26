"""The knowledge text ranking (`lexical.ranked`) of a long query on a live ClickHouse: a
query of 350 tokens over a namespace of 10,000 chunks of 180 to 259 words ranks within a
stated peak memory, read from `system.query_log` by the statement's query tag. Skips without
LOOM_CH_HOST."""

from __future__ import annotations

import os
import secrets
from collections.abc import AsyncIterator
from typing import Any

import pytest

from tests.integration._resources import unique_org

# The peak depends on how the ClickHouse release runs a lambda.
pytestmark = pytest.mark.oldest_clickhouse

NS = "docs"
CHUNKS = 10_000
TOKENS = 350
# The ranking's peak bound. Counting the tokens in one pass held about 75 MiB here; a lambda
# over the tokens that copied each chunk's words held about 16 MiB a token, 1.6 GiB for 100
# tokens, and a query of 350 failed asking for more than 3.8 GiB.
PEAK_BYTES = 512 * 2**20


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import CHClient

    client = CHClient()
    await client.connect()
    yield client
    await client.disconnect()


def _words_sql(row: str, n: str) -> str:
    """`n` words for `row` (SQL), `wd1` to `wd2000` with a long tail: the low numbers are
    the common words."""
    return (
        "arrayStringConcat(arrayMap(i -> concat('wd', toString(toUInt32(pow(2000, "
        f"(cityHash64({row}, i) % 10000) / 10000.)))), range({n})), ' ')"
    )


async def test_a_350_token_query_ranks_within_the_peak_memory(ch: Any) -> None:
    """Fails when the ranking statement of a query of `TOKENS` tokens holds more than
    `PEAK_BYTES`, as one that counted each token in a copy of the chunk's words did, or when
    it fails or returns a short page."""
    from server.core.ch import set_query_tag
    from server.knowledge.app import bm25 as knowledge_bm25
    from server.knowledge.store import lexical

    org, model, run = unique_org("lexical-long"), "long-query-fixture", secrets.token_hex(4)
    set_query_tag("test.lexical_long.seed")
    await ch.execute(
        f"""
        INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, doc_version,
            embedding_model)
        SELECT {{org:String}}, {{ns:String}}, concat('kb://long/', toString(number)), 0,
            {_words_sql("number", "180 + number % 80")}, 1, {{model:String}}
        FROM numbers({CHUNKS})
        """,
        params={"org": org, "ns": NS, "model": model},
        settings={"async_insert": 0},
    )
    tokens = [f"wd{i}" for i in range(1, TOKENS + 1)]
    avgdl, idfs = await knowledge_bm25.lexical_stats(
        ch, org=org, namespaces=[NS], embedding_model=model, tokens=tokens
    )
    assert avgdl > 0 and len(idfs) == TOKENS
    tag = f"test.lexical_long.{run}"
    set_query_tag(tag)
    try:
        rows = await lexical.ranked(
            ch,
            ["org = {org:String}", "namespace IN {nss:Array(String)}"],
            {"org": org, "nss": [NS], "toks": tokens, "idfs": idfs, "avgdl": avgdl},
            window=20,
        )
    finally:
        set_query_tag("")
    assert len(rows) == 20
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    logged = await ch.query_all(
        """
        SELECT memory_usage, read_rows, query_duration_ms
        FROM system.query_log
        WHERE type = 'QueryFinish' AND query_kind = 'Select' AND has(tables, 'loom.chunks')
          AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))
          AND event_time > now() - INTERVAL 1 HOUR
        """,
        params={"tag": tag, "tag_sp": f"{tag} "},
    )
    assert len(logged) == 1
    peak = int(logged[0]["memory_usage"])
    print(
        f"\n{TOKENS} tokens over {CHUNKS} chunks: peak {peak / 2**20:.1f} MiB, "
        f"{logged[0]['read_rows']} rows, {logged[0]['query_duration_ms']} ms"
    )
    assert peak < PEAK_BYTES
