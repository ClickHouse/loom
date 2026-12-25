"""The dashboard's item preview over the agent surface, for a binding on Loom's store
(the record: tests/integration/_tracker_store_binding.py), through the real HTTP and MCP
transports in this process on a server that requires a token: `loom_tracker_item` in the
`tracker` toolset carries every field the preview renders (`TRACKER_PREVIEW_FIELDS` in
frontend/src/lib/trackerSources.ts), equal to `POST /v1/tracker.item`'s."""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any

import pytest

from tests.integration import _in_process
from tests.integration._tracker_store_binding import (
    NUMBERS,
    Binding,
    switch,
    to_loom,
)

pytestmark = [
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs("creates ClickHouse users; chDB runs every statement as its one user"),
]

_TRACKER_SOURCES = Path(__file__).parents[2] / "frontend" / "src" / "lib" / "trackerSources.ts"


def _preview_fields() -> list[str]:
    found = re.search(
        r"export const TRACKER_PREVIEW_FIELDS = \[([^\]]*)\]", _TRACKER_SOURCES.read_text()
    )
    assert found, f"TRACKER_PREVIEW_FIELDS is not declared in {_TRACKER_SOURCES}"
    return re.findall(r'"([a-z_]+)"', found.group(1))


async def test_the_tracker_toolset_serves_every_preview_field(
    tracker_store_binding: Binding, monkeypatch: pytest.MonkeyPatch, mint_test_token: Any
) -> None:
    b = tracker_store_binding
    await switch(b, "loom", **to_loom(b))
    fields = _preview_fields()
    assert "number" in fields and "url" in fields
    token = mint_test_token(
        org=b.org,
        namespaces=[b.tracker_ns, b.read_ns],
        roles=["viewer"],
        subject="preview-reader",
        is_service_account=False,
    )
    body = {"org": b.org, "namespace": b.tracker_ns, "numbers": NUMBERS}
    async with _in_process.served(monkeypatch) as c:
        r = await c.post(
            "/v1/tracker.item", json=body, headers={"Authorization": f"Bearer {token}"}
        )
        assert r.status_code == 200, r.text[:400]
        http = r.json()
        call = {"name": "loom_tracker_item", "arguments": body}
        r = await c.post(
            "/mcp?toolset=tracker",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
            headers={
                "Authorization": f"Bearer {token}",
                "Mcp-Session-Id": uuid.uuid4().hex,
                "Accept": "application/json, text/event-stream",
            },
        )
        assert r.status_code == 200, r.text[:400]
        result: dict[str, Any] = r.json()["result"]
    assert not result.get("isError"), result
    mcp = result["structuredContent"]
    assert [i["number"] for i in http["items"]] == NUMBERS
    assert [i["number"] for i in mcp["items"]] == NUMBERS
    for over_http, over_mcp in zip(http["items"], mcp["items"], strict=True):
        assert {f: over_mcp.get(f) for f in fields} == {f: over_http.get(f) for f in fields}
        assert all(over_http.get(f) for f in fields), over_http
