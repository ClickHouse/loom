"""The vector-ranked statements of a memory search over a 100,000-row scope ask ClickHouse
to read on several threads from `vector_scan_concurrent_read_min_rows` rows, and send
nothing at 0, against a running server and its ClickHouse. Read from system.query_log by
the answer's request id; skips without LOOM_CH_HOST.

A change of the setting through the route is adopted by every process of the server
within `overrides_adopted`, and the case removes its override when it ends."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from server.settings import settings
from tests.integration._eventually import overrides_adopted_sync
from tests.integration._resources import unique_org

pytestmark = [pytest.mark.usefixtures("ch_target_required"), pytest.mark.slow]

SETTING = "vector_scan_concurrent_read_min_rows"
KEY = "merge_tree_min_rows_for_concurrent_read"
NS = "concurrent"
_ROWS = 100_000
_DIM = settings.embedding_dim


def _seed(ch_client: Any, org: str) -> None:
    """`_ROWS` vector rows in one scope, from the generator of the conflict cost test."""
    vec = f"arrayMap(j -> toFloat32((cityHash64(number, j) % 2000) / 1000.0 - 1.0), range({_DIM}))"
    ch_client.command(
        f"""
        INSERT INTO loom.memory_embeddings
            (org, namespace, agent, user_id, session_id, memory_key, memory_type, scope,
             content_excerpt, embedding_model, embedding_dim, embedding, memory_key_embedding)
        SELECT {{org:String}}, {{ns:String}}, 'bot', '-', '-', concat('k', toString(number)),
               'semantic', 'private', concat('fact ', toString(number)), 'fake', {_DIM},
               {vec}, arrayWithConstant({_DIM}, 0)
        FROM numbers({_ROWS})
        """,
        parameters={"org": org, "ns": NS},
    )


def _vector_settings(ch_client: Any, request_id: str) -> list[dict[str, str]]:
    """The settings of each vector-ranked statement the request sent."""
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    rows = ch_client.query(
        "SELECT Settings FROM system.query_log"
        " WHERE event_date >= yesterday() AND type = 'QueryFinish' AND query_kind = 'Select'"
        " AND splitByChar(' ', log_comment)[2] = {rid:String}"
        " AND has(tables, 'loom.memory_embeddings') AND position(query, 'Distance(') > 0",
        parameters={"rid": request_id},
    ).result_rows
    return [dict(row[0]) for row in rows]


def test_a_large_scopes_vector_reads_lower_the_concurrent_read_threshold(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when a vector-ranked statement of the search leaves ClickHouse's own
    threshold in place, or still sends one once the setting is 0."""
    org = unique_org("concurrent-read")
    _seed(ch_client, org)
    token = mint_test_token(org=org, namespaces=[NS], roles=["writer"], subject="vera")
    operator = mint_test_token(org="*", roles=["platform_admin"], subject="concurrent-operator")

    def post(path: str, body: dict[str, Any], bearer: str) -> httpx.Response:
        r = httpx.post(
            f"{control_plane_url}{path}",
            json=body,
            headers={"Authorization": f"Bearer {bearer}"},
            timeout=60.0,
        )
        assert r.status_code == 200, r.text[:300]
        return r

    def searched() -> list[dict[str, str]]:
        r = post("/v1/memory.search", {"org": org, "namespace": NS, "query": "fact 7"}, token)
        read = _vector_settings(ch_client, r.headers["X-Request-Id"])
        assert read, "the search sent no vector-ranked statement"
        return read

    def changed(**body: Any) -> None:
        post("/v1/admin/settings.set", {"name": SETTING, **body}, operator)
        overrides_adopted_sync()

    try:
        changed(value=4096)
        assert {s.get(KEY) for s in searched()} == {"4096"}
        changed(value=0)
        assert all(KEY not in s for s in searched())
    finally:
        changed(clear=True)
