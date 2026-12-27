"""The knowledge text ranking (`lexical.ranked`) of a long query on a live ClickHouse: a
query of 350 tokens over a namespace of 10,000 chunks of 180 to 259 words ranks within a
stated peak memory, read from `system.query_log` by the statement's query tag. Skips without
LOOM_CH_HOST."""

from __future__ import annotations

import secrets
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.integration.test_lexical_ranked_parity_ch import (
    NS,
    _logged,
    _words_sql,
    ch,  # noqa: F401 — the fixture
)

# The peak depends on how the ClickHouse release runs a lambda.
pytestmark = pytest.mark.oldest_clickhouse

CHUNKS = 10_000
TOKENS = 350
# The ranking's peak bound: it measured about 75-100 MiB, and a statement that copies a
# chunk's words once per token needs gigabytes.
PEAK_BYTES = 512 * 2**20


async def test_a_350_token_query_ranks_within_the_peak_memory(ch: Any) -> None:  # noqa: F811
    """Fails when the ranking statement of a query of `TOKENS` tokens holds more than
    `PEAK_BYTES`, as one that counts each token in a copy of the chunk's words does, or when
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
    logged = await _logged(ch, tag)
    assert len(logged) == 1
    peak = int(logged[0]["memory_usage"])
    print(
        f"\n{TOKENS} tokens over {CHUNKS} chunks: peak {peak / 2**20:.1f} MiB, "
        f"{logged[0]['read_rows']} rows, {int(logged[0]['cpu_us']) // 1000} ms CPU"
    )
    assert peak < PEAK_BYTES
