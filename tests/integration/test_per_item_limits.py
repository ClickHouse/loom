"""A collection's per-item limits over HTTP against a server that requires sign-in, on a
mirrored copy of the collection's own source whose list names one person. A pack that
asks for per-item content serves the passage to that person while the recall limit
admits them; `people` refuses an agent, and the agent's answer names the limit with
nothing it may read left out; `off` refuses the person too, whose answer counts the
passage left out, but never their dashboard session, which takes no limit and answers no
entry; '' takes the deployment default again.

A defect these fail on: a limit a read does not apply, one that binds a dashboard session,
an entry that does not name the limit that refused the call, a count of what the caller
may not read, and a cleared limit that keeps refusing."""

from __future__ import annotations

import os
from typing import Any
from uuid import uuid4

import httpx
import pytest

from tests.integration._resources import unique_org

OWNER = "source-owner"
AGENT = "agent-reader"


def _per_item(answer: dict[str, Any]) -> dict[str, Any] | None:
    """The answer's `include_per_item` entry of `applied`; None when it has none."""
    found = [e for e in answer.get("applied") or [] if e["field"] == "include_per_item"]
    assert len(found) <= 1, found
    return found[0] if found else None


async def test_a_recall_limit_binds_agents_and_people_and_never_a_dashboard_session() -> None:
    base = os.environ.get("LOOM_BASE_URL") or pytest.skip("LOOM_BASE_URL not set")
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.auth import sign_in_client
    from server.auth.jwt import mint_token
    from server.core import pg
    from server.core.ch import get_client, set_query_tag
    from server.knowledge.domain.access_list import AccessList
    from server.settings import settings
    from tests.integration import _mirrored_copy

    assert settings.auth_actually_required(), "Run signed mirror HTTP cases in the auth-on profile"

    org, collection = unique_org("per-item-limits"), f"col-docs-{uuid4().hex[:6]}"
    secret = f"the vault code {uuid4().hex} opens the west archive"

    def token(subject: str, role: str, **claims: Any) -> str:
        return mint_token(
            subject,
            org,
            [collection],
            [role],
            ttl_seconds=600,
            session_id=str(uuid4()),
            **claims,
        )

    admin = token("curator@example.com", "admin", is_service_account=False)
    # The copy's list names the person; the agent reads the collection and not the copy.
    person = token(OWNER, "viewer", is_service_account=False)
    dashboard = token(
        OWNER, "viewer", is_service_account=False, sign_in_client=sign_in_client.DASHBOARD
    )
    agent = token(AGENT, "viewer")
    ch = get_client()
    set_query_tag("test.per_item_limits")
    try:
        await ch.connect()
        async with httpx.AsyncClient(base_url=base, timeout=30) as client:

            async def call(bearer: str, op: str, **fields: Any) -> dict[str, Any]:
                response = await client.post(
                    f"/v1/{op}",
                    json={"org": org, "namespace": collection, **fields},
                    headers={"Authorization": "Bearer " + bearer},
                )
                assert response.status_code == 200, f"{op}: {response.text[:400]}"
                return response.json()

            async def limit(value: str) -> None:
                stored = await call(admin, "collection.settings_set", recall_per_item=value)
                assert stored["recall_per_item"] == value, stored

            async def pack(bearer: str) -> dict[str, Any]:
                return await call(
                    bearer,
                    "context.pack",
                    agent="reader",
                    query=secret,
                    include_knowledge=True,
                    include_per_item=True,
                )

            # A collection admits a reader by its grant, beside the token's claim.
            await call(admin, "collection.create")
            for subject in (OWNER, AGENT):
                await call(admin, "grants.create", subject=subject, role="viewer")
            await _mirrored_copy.install(
                org, collection, secret, AccessList(owner=OWNER), embed=secret
            )
            served = {
                "field": "include_per_item",
                "requested": True,
                "served": {"items": "admitted", "rows": "admitted"},
                "setting": None,
                "reason": "left_out",
                "left_out": 0,
            }
            clamped = {**served, "setting": "recall_per_item", "reason": "clamped"}

            # `people` admits the person and refuses the agent, which may read nothing.
            await limit("people")
            asked = await pack(person)
            assert secret in asked["rendered"]
            assert _per_item(asked) == served
            refused = await pack(agent)
            assert secret not in refused["rendered"]
            assert _per_item(refused) == clamped

            # `off` refuses the person too, and counts the passage they may read.
            await limit("off")
            refused = await pack(person)
            assert secret not in refused["rendered"]
            assert _per_item(refused) == {**clamped, "left_out": 1}
            # A dashboard session takes no limit, so it counts nothing.
            unlimited = await pack(dashboard)
            assert secret in unlimited["rendered"]
            assert _per_item(unlimited) is None

            # '' reads the deployment default, `any` unless a platform admin narrows it.
            await limit("")
            again = await pack(person)
            assert secret in again["rendered"]
            assert _per_item(again) == served
    finally:
        try:
            await ch.disconnect()
        finally:
            await pg.close_pool()
