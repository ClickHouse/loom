"""knowledge.get with `items`: several documents in one call, each authorized alone.

A viewer of one namespace reads a document there beside one of a namespace it holds no
grant on, which answers exactly as an address that holds no document; and the count of
items is bounded by a live setting a platform admin raises.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from tests.integration._eventually import overrides_adopted
from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.asyncio

SETTING = "knowledge_fetch_max_items"


async def _post(c: httpx.AsyncClient, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"}
    return await past_rate_limit(lambda: c.post(f"/v1/{op}", json=body, headers=headers))


@pytest.fixture
async def http(control_plane_url: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as c:
        yield c


async def test_each_item_is_authorized_alone(
    http: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """The viewer of namespace A reads A's document, and B's document answers as A's
    absent address does: not found, with nothing of B's text."""
    org = unique_org("kget-items")
    ns_a, ns_b = f"items-a-{uuid.uuid4().hex[:6]}", f"items-b-{uuid.uuid4().hex[:6]}"
    writer = mint_test_token(org=org, namespaces=[ns_a, ns_b], roles=["writer"])
    viewer = mint_test_token(org=org, namespaces=[ns_a], roles=["viewer"], subject="vera")
    texts = {ns_a: "The east gate opens at seven.", ns_b: "The west gate closes at nine."}
    for ns, text in texts.items():
        body = {"org": org, "namespace": ns, "source_uri": "gates.md", "content": text}
        r = await _post(http, writer, "knowledge.add", body)
        assert r.status_code == 200, r.text[:300]

    items = [
        {"source_uri": "gates.md"},
        {"source_uri": "gates.md", "namespace": ns_b},
        {"source_uri": "absent.md"},
    ]
    r = await _post(http, viewer, "knowledge.get", {"org": org, "namespace": ns_a, "items": items})
    assert r.status_code == 200, r.text[:300]
    out = r.json()
    assert texts[ns_b] not in r.text
    first, unreadable, absent = out["items"]
    assert (first["found"], first["namespace"], first["content"]) == (True, ns_a, texts[ns_a])
    assert absent["found"] is False and absent["namespace"] == ns_a
    assert unreadable == {**absent, "source_uri": "gates.md", "namespace": ns_b}
    assert (out["found"], out["source_uri"], out["truncated"]) == (True, "", False)


async def test_the_item_count_is_a_live_setting(
    http: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """21 items are refused at the default, naming the setting; once a platform admin
    raises it to 50, 50 are served, one item each."""
    org = unique_org("kget-items-bound")
    ns = f"items-{uuid.uuid4().hex[:6]}"
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"])

    def body(n: int) -> dict[str, Any]:
        items = [{"source_uri": f"doc-{i}.md"} for i in range(n)]
        return {"org": org, "namespace": ns, "items": items}

    r = await _post(http, viewer, "knowledge.get", body(21))
    assert r.status_code == 422, r.text[:300]
    detail = r.json()["detail"]
    assert (detail["reason"], detail["field"], detail["setting"]) == (
        "limit_exceeded",
        "items",
        SETTING,
    )
    assert (detail["limit"], detail["sent"]) == (20, 21)

    admin_key = os.environ.get("LOOM_API_KEY")
    admin = {"Authorization": f"Bearer {admin_key}"} if admin_key else {}
    raised = await http.post(
        "/v1/admin/settings.set", json={"name": SETTING, "value": 50}, headers=admin
    )
    assert raised.status_code == 200, raised.text
    await overrides_adopted()
    try:
        r = await _post(http, viewer, "knowledge.get", body(50))
        assert r.status_code == 200, r.text[:300]
        assert [i["source_uri"] for i in r.json()["items"]] == [f"doc-{i}.md" for i in range(50)]
    finally:
        cleared = await http.post(
            "/v1/admin/settings.set", json={"name": SETTING, "clear": True}, headers=admin
        )
        assert cleared.status_code == 200, cleared.text
        await overrides_adopted()
