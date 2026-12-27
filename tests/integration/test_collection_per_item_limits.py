"""A collection's per-item limits over HTTP against a server that requires sign-in, on a
mirrored copy of the collection's own source whose list names one person. A pack that
asks for per-item content serves the passage to that person while the recall limit
admits them; `people` refuses an agent, and the agent's answer names the limit with
nothing it may read left out; `off` refuses the person too, whose answer counts the
passage left out, but never their dashboard session, which takes no limit and answers no
entry; '' takes the deployment default again.

A row whose label carries a copy's item, served in this process (`per_item_writes`), is
read by the readers the copy's list admits under `any`. Under `off` a reader's
`memory.list` and automatic `memory.get` leave it out, except for the person who wrote it
and for a dashboard session; `people` serves it to a person again.

A defect these fail on: a limit a read does not apply, one that binds a dashboard session
or a caller's own rows, an entry that does not name the limit that refused the call, a
count of what the caller may not read, and a cleared limit that keeps refusing."""

from __future__ import annotations

import os
from typing import Any
from uuid import uuid4

import httpx
import pytest

from tests.integration._resources import unique_org
from tests.integration.per_item_writes import AGENT as WRITER_AGENT
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    ENG,
    R1,
    Writes,
    labelled_reads,
    per_item,
    served,
    writes,
)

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


# The rows the row case reads, each with what its `memory.get` names beside the key: bot w's
# row and x's labelled row carry `P`'s item, and x's kept row carries it with x's own entry.
ROWS = {"pricing": {}, "labelled-note": {}, "kept-note": {"user_id": "x"}}
NOTE = "The list price rises four percent next quarter."


async def test_a_limit_leaves_out_the_rows_that_carry_its_items_except_their_writers(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """x read the copy `P`, whose list names x and l, then wrote `labelled-note`, labelled
    for `P`'s readers, and `kept-note`, kept for x. `P`'s mirror mirrors `eng`, which sets
    no limit, so the deployment defaults bind it: the bulk one on `memory.list`, the recall
    one on a `memory.get` marked automatic. Fails when a refused limit serves such a row,
    when it hides a row from the person who wrote it, or when it binds a dashboard
    session."""
    from server.auth import sign_in_client
    from server.auth.jwt import mint_token
    from server.settings import settings

    w = writes.w
    await writes.read(w.item_p)
    await writes.ok("labelled-note", NOTE, per_item_outcome="labelled")
    await writes.ok("kept-note", NOTE)
    w.tokens["l-dashboard"] = mint_token(
        "l",
        w.org,
        [ENG, R1],
        ["viewer"],
        ttl_seconds=600,
        is_service_account=False,
        session_id=f"s-{uuid4().hex[:8]}",
        first_party=True,
        sign_in_client=sign_in_client.DASHBOARD,
    )

    def limit(value: str) -> None:
        monkeypatch.setattr(settings, "knowledge_bulk_per_item_default", value)
        monkeypatch.setattr(settings, "knowledge_recall_per_item_default", value)

    async def got(who: str) -> set[str]:
        """The rows `who`'s automatic `memory.get` of each key serves."""
        found = set()
        for key, more in ROWS.items():
            body = {"namespace": ENG, "agent": WRITER_AGENT, "memory_key": key, **more}
            answer = await w.ok(
                who,
                "memory.get",
                {**body, "include_per_item": True},
                **{"X-Loom-Read": "automatic"},
            )
            if answer["found"]:
                found.add(key)
        return found

    async def listed(who: str) -> set[str]:
        """The rows of `ROWS` `who`'s `memory.list` serves."""
        body = {"namespace": ENG, "agent": WRITER_AGENT, "include_per_item": True}
        entries = (await w.ok(who, "memory.list", body))["entries"]
        return {e["memory_key"] for e in entries} & set(ROWS)

    labelled = {"pricing", "labelled-note"}
    limit("any")
    assert await got("xw") == set(ROWS)
    assert await got("l") == labelled
    assert labelled <= await listed("l")

    # `off` refuses every caller: l reads none of the rows, and x only the two it wrote.
    limit("off")
    assert await got("xw") == {"labelled-note", "kept-note"}
    assert "pricing" not in await listed("xw")
    assert "labelled-note" in await listed("xw")
    assert await got("l") == set()
    assert not await listed("l")
    # A dashboard session takes no limit.
    assert await got("l-dashboard") == labelled
    assert labelled <= await listed("l-dashboard")

    # `people` admits a person.
    limit("people")
    assert await got("l") == labelled
    assert labelled <= await listed("l")
