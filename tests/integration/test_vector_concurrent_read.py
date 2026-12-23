"""The vector-ranked statements of a memory search ask ClickHouse to read on several
threads from `vector_scan_concurrent_read_min_rows` rows, and send nothing at 0, against a
running server and its ClickHouse. Read from system.query_log by the answer's request id;
skips without LOOM_CH_HOST.

The setting goes on each statement whatever the scope holds, so two facts written through
`memory.set`, under the server's own embedding model, stand for a scope of any size. A
change of the setting through the route is adopted by every process of the server within
`overrides_adopted`, and the case removes its override when it ends."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from tests.integration._eventually import overrides_adopted_sync
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

SETTING = "vector_scan_concurrent_read_min_rows"
KEY = "merge_tree_min_rows_for_concurrent_read"
NS = "concurrent"
AGENT = "bot"
# A statement ranked by distance: an ORDER BY that starts with one. A search's other
# statements that select a distance, to filter or to score rows another order takes,
# scan nothing by it and send no vector settings.
_RANKED = r"ORDER BY\s+((value_)?distance\s+ASC|cosineDistance\()"


def _vector_settings(ch_client: Any, request_id: str) -> list[dict[str, str]]:
    """The settings of each vector-ranked statement the request sent."""
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    rows = ch_client.query(
        "SELECT Settings FROM system.query_log"
        " WHERE event_date >= yesterday() AND type = 'QueryFinish' AND query_kind = 'Select'"
        " AND splitByChar(' ', log_comment)[2] = {rid:String}"
        " AND has(tables, 'loom.memory_embeddings') AND match(query, {ranked:String})",
        parameters={"rid": request_id, "ranked": _RANKED},
    ).result_rows
    return [dict(row[0]) for row in rows]


def test_a_scopes_vector_reads_lower_the_concurrent_read_threshold(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when a vector-ranked statement of the search leaves ClickHouse's own
    threshold in place, or still sends one once the setting is 0."""
    org = unique_org("concurrent-read")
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

    for key, value in (
        ("lantern", "the harbor lantern glows amber at dusk"),
        ("ferry", "the harbor ferry leaves at noon"),
    ):
        body = {"org": org, "namespace": NS, "agent": AGENT, "memory_key": key, "value": value}
        post("/v1/memory.set", body, token)

    def searched() -> list[dict[str, str]]:
        body = {"org": org, "namespace": NS, "agent": AGENT, "query": "harbor lantern"}
        r = post("/v1/memory.search", body, token)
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
