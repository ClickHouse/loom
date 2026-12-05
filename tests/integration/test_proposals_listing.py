"""`memory.proposals` answers each returned proposal's own preview, whatever page is cut:
the text is read after the page is located, by the located row."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx

from tests.integration._resources import minted_identity

_TEXTS = {
    "deploy_window": "Deploys run on Tuesday mornings before ten",
    "standup_time": "The weekly planning call starts at half past nine",
    # Longer than the preview: the listing answers its first 400 bytes as stored.
    "runbook": "Restart the ingest workers one zone at a time. " * 20,
}


async def test_each_page_carries_the_previews_of_its_own_rows(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a page's preview is another row's, is missing, or is cut elsewhere than
    the first 400 bytes of the stored value."""
    who = minted_identity(mint_test_token, "proposals-listing")
    scope = {"org": who["org"], "namespace": who["namespace"]}
    headers = {"Authorization": f"Bearer {who['token']}"}
    # The value is stored as JSON, and the preview is cut from what is stored.
    previews = {key: json.dumps(text)[:400] for key, text in _TEXTS.items()}
    assert len(json.dumps(_TEXTS["runbook"])) > 400

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as client:

        async def post(op: str, body: dict[str, Any]) -> dict[str, Any]:
            r = await client.post(f"/v1/{op}", json=body, headers=headers)
            assert r.status_code == 200, r.text
            answer: dict[str, Any] = r.json()
            return answer

        for key, text in _TEXTS.items():
            wrote = await post(
                "memory.set",
                {
                    **scope,
                    "agent": "release-bot",
                    "memory_key": key,
                    "value": text,
                    "proposed": True,
                },
            )
            assert wrote["status"] == "proposed", wrote

        every = await post("memory.proposals", scope)
        assert every["total"] == 3
        assert {p["memory_key"]: p["value_preview"] for p in every["proposals"]} == previews

        # A page of one or two rows: each with its own text. Which rows is not asserted,
        # since proposals written in one second have no order among them.
        for limit in (1, 2):
            page = await post("memory.proposals", {**scope, "limit": limit})
            assert page["total"] == 3
            assert len({p["memory_key"] for p in page["proposals"]}) == limit
            for p in page["proposals"]:
                assert p["value_preview"] == previews[p["memory_key"]]

        named = await post("memory.proposals", {**scope, "memory_keys": ["runbook"]})
        assert [(p["memory_key"], p["value_preview"]) for p in named["proposals"]] == [
            ("runbook", previews["runbook"])
        ]
