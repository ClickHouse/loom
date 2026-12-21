"""A namespace admin's contract fields against a real ClickHouse, through the real HTTP and
MCP transports in this process on a server that requires a token: a rung a source has
not proven is refused over both with the same reason, missing words and data set, and
nothing is stored; a rung its words prove is stored on its card, and list, inspect and
the update's answer show it as the admin's choice; a reserved rung, an unknown data set
and a looser lag bound are refused; and a caller who is no admin is refused."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from tests.integration._catalog import served as served  # the fixture
from tests.integration._resources import unique_org

UPDATE = "knowledge.source.update"
DOCUMENTS = "documents"


async def _seed(org: str, ns: str, name: str, kind: str, credential_mode: str) -> None:
    """An active source of `kind`, as an add stores it (an add needs a reachable store)."""
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources

    await sources.insert_source(
        KnowledgeSource(
            org=org,
            namespace=ns,
            name=name,
            kind=kind,
            source_id=str(uuid.uuid4()),
            credential_mode=credential_mode,
            created_at=datetime.now(UTC).replace(microsecond=0),
            active=True,
        )
    )


def _token(mint: Any, org: str, ns: str, role: str) -> str:
    return str(
        mint(
            org=org,
            namespaces=[ns],
            roles=[role],
            subject=f"{role}@example.com",
            is_service_account=False,
            session_id=str(uuid.uuid4()),
        )
    )


async def _http(client: Any, bearer: str, op: str, body: dict[str, Any]) -> Any:
    return await client.post(
        f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"}, timeout=60.0
    )


async def _mcp(client: Any, bearer: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    """The result of `op` called through `loom_op`."""
    r = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "loom_op", "arguments": {"op": op, "arguments": body}},
        },
        headers={"Authorization": f"Bearer {bearer}", "Accept": "application/json"},
        timeout=60.0,
    )
    assert r.status_code == 200 and "error" not in r.json(), r.text[:500]
    return dict(r.json()["result"])


@pytest.fixture
def scope() -> tuple[str, str]:
    return unique_org("contract"), f"ct-{uuid.uuid4().hex[:8]}"


# Fails when HTTP and MCP refuse an unproven rung differently, or either stores it.
async def test_an_unproven_rung_is_refused_alike_over_http_and_mcp(
    served: Any, mint_test_token: Any, scope: tuple[str, str]
) -> None:
    org, ns = scope
    await _seed(org, ns, "team-chat", "slack", "shared")
    admin = _token(mint_test_token, org, ns, "admin")
    body = {
        "org": org,
        "namespace": ns,
        "name": "team-chat",
        "modes": {DOCUMENTS: {"name": "rolling", "days": 28}},
    }
    r = await _http(served, admin, UPDATE, body)
    assert r.status_code == 422, r.text[:500]
    detail = r.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("BAD_CONFIG", "rung_unproven")
    assert (detail["data_set"], detail["missing"]) == (DOCUMENTS, ["service_auth"])
    result = await _mcp(served, admin, UPDATE, body)
    assert result["isError"] is True
    refused = result["structuredContent"]
    assert (refused["reason"], refused["data_set"], refused["missing"]) == (
        "rung_unproven",
        DOCUMENTS,
        ["service_auth"],
    )
    inspected = await _http(
        served,
        admin,
        "knowledge.source.inspect",
        {"org": org, "namespace": ns, "name": "team-chat"},
    )
    (data_set,) = inspected.json()["contract"]["data_sets"]
    assert data_set["mode"]["admin_choice"] is None


async def test_a_proven_rung_is_stored_and_shown_as_the_admins_choice(
    served: Any, mint_test_token: Any, scope: tuple[str, str]
) -> None:
    org, ns = scope
    await _seed(org, ns, "team-chat", "slack", "shared")
    await _seed(org, ns, "wiki", "notion", "connected")
    admin = _token(mint_test_token, org, ns, "admin")
    at = {"org": org, "namespace": ns}
    # A person's notion connection proves index; a team's chat source proves `none` alone.
    for name, rung in (("wiki", "index"), ("team-chat", "none")):
        r = await _http(
            served, admin, UPDATE, {**at, "name": name, "modes": {DOCUMENTS: {"name": rung}}}
        )
        assert r.status_code == 200, r.text[:500]
        (data_set,) = r.json()["contract"]["data_sets"]
        assert data_set["mode"]["admin_choice"]["name"] == rung
        assert data_set["mode"]["computed"]["name"] == rung
    listed = (await _http(served, admin, "knowledge.source.list", at)).json()
    chat = next(s for s in listed["sources"] if s["name"] == "team-chat")
    assert chat["contract"]["data_sets"][0]["mode"]["admin_choice"]["name"] == "none"
    inspected = await _http(served, admin, "knowledge.source.inspect", {**at, "name": "wiki"})
    assert inspected.json()["contract"]["data_sets"][0]["mode"]["admin_choice"]["name"] == "index"


@pytest.mark.parametrize(
    ("sent", "reason"),
    [
        ({"modes": {DOCUMENTS: {"name": "delegated"}}}, "mode_not_built"),
        ({"modes": {"tickets": {"name": "none"}}}, "unknown_data_set"),
        ({"lag_bounds": {"permissions_s": 10_000_000}}, "lag_bound_looser"),
    ],
)
async def test_a_change_the_contract_does_not_allow_is_refused(
    served: Any, mint_test_token: Any, scope: tuple[str, str], sent: dict[str, Any], reason: str
) -> None:
    org, ns = scope
    await _seed(org, ns, "team-chat", "slack", "shared")
    admin = _token(mint_test_token, org, ns, "admin")
    r = await _http(
        served, admin, UPDATE, {"org": org, "namespace": ns, "name": "team-chat", **sent}
    )
    assert r.status_code == 422 and r.json()["detail"]["reason"] == reason, r.text[:500]


async def test_a_caller_who_is_no_admin_is_refused(
    served: Any, mint_test_token: Any, scope: tuple[str, str]
) -> None:
    org, ns = scope
    await _seed(org, ns, "team-chat", "slack", "shared")
    writer = _token(mint_test_token, org, ns, "writer")
    body = {
        "org": org,
        "namespace": ns,
        "name": "team-chat",
        "modes": {DOCUMENTS: {"name": "none"}},
    }
    r = await _http(served, writer, UPDATE, body)
    assert r.status_code == 403, r.text[:500]
