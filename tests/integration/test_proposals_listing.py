"""`memory.proposals` answers each returned proposal's own preview, whatever page is cut:
the text is read after the page is located, by the located row. `order` names the end of
the queue the listing and its page start from."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx

from tests.integration._eventually import eventually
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
    """Fails when a page of one or two holds other rows than the newest, or when a page's
    preview is another row's, is missing, or is cut elsewhere than the first 400 bytes of
    the stored value."""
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

        # A page of one or two rows from the newest end, each with its own text.
        for limit in (1, 2):
            page = await post("memory.proposals", {**scope, "limit": limit})
            assert page["total"] == 3
            assert [p["memory_key"] for p in page["proposals"]] == list(_TEXTS)[::-1][:limit]
            for p in page["proposals"]:
                assert p["value_preview"] == previews[p["memory_key"]]

        named = await post("memory.proposals", {**scope, "memory_keys": ["runbook"]})
        assert [(p["memory_key"], p["value_preview"]) for p in named["proposals"]] == [
            ("runbook", previews["runbook"])
        ]


async def test_order_oldest_lists_the_longest_waiting_first(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when `order="oldest"` answers another end of the queue than its oldest rows,
    cuts a page from the newest end, or changes what `count_only` counts."""
    who = minted_identity(mint_test_token, "proposals-order")
    scope = {"org": who["org"], "namespace": who["namespace"]}
    headers = {"Authorization": f"Bearer {who['token']}"}
    written = list(_TEXTS)

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as client:

        async def post(op: str, body: dict[str, Any]) -> dict[str, Any]:
            r = await client.post(f"/v1/{op}", json=body, headers=headers)
            assert r.status_code == 200, r.text
            answer: dict[str, Any] = r.json()
            return answer

        # Written within a second or so: `created_at` counts seconds, and the writes'
        # versions order the ones it ties.
        for key in written:
            wrote = await post(
                "memory.set",
                {
                    **scope,
                    "agent": "release-bot",
                    "memory_key": key,
                    "value": _TEXTS[key],
                    "proposed": True,
                },
            )
            assert wrote["status"] == "proposed", wrote

        async def every_proposal_listed() -> bool:
            counted = await post("memory.proposals", {**scope, "count_only": True})
            return bool(counted["total"] == len(written))

        # Under the Postgres authority a proposal is listed once its write is published.
        await eventually(every_proposal_listed, description="the three proposals listed")

        oldest = await post("memory.proposals", {**scope, "order": "oldest"})
        assert [p["memory_key"] for p in oldest["proposals"]] == written
        assert oldest["total"] == 3 and "ignored_args" not in oldest
        newest = await post("memory.proposals", {**scope, "order": "newest"})
        assert [p["memory_key"] for p in newest["proposals"]] == written[::-1]
        # The same rows either way, and the default is the newest end.
        assert newest["proposals"] == oldest["proposals"][::-1]
        assert (await post("memory.proposals", scope))["proposals"] == newest["proposals"]

        # A page is cut from the end the order names, each row with its own text.
        page = await post("memory.proposals", {**scope, "order": "oldest", "limit": 2})
        assert page["total"] == 3
        assert page["proposals"] == oldest["proposals"][:2]

        for order in ("newest", "oldest"):
            counted = await post("memory.proposals", {**scope, "count_only": True, "order": order})
            assert counted["total"] == 3 and counted["proposals"] == []

        unknown = await client.post(
            "/v1/memory.proposals", json={**scope, "order": "key"}, headers=headers
        )
        assert unknown.status_code == 422, unknown.text
