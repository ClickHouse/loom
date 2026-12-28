"""The capacity class on a running server. A platform admin declares it through
`settings.set`, and the `capacity_class` check of ops.health shows the org admin of any
org the same deployment-wide block, which names no org and judges the counts it carries.
A viewer is refused ops.health and an org admin the setting, and ops.incidents lists no
class incident while the deployment is within its class. The counts are the whole
deployment's, which other tests grow, so the state is judged from them, not assumed.

Needs a running server (LOOM_BASE_URL) that checks bearers; skips otherwise.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from server.core import capacity_class
from tests.integration._eventually import eventually
from tests.integration._resources import auth_on_sync, unique_org

NAME = "capacity_class"
SETTINGS_SET = "/v1/admin/settings.set"
# The block's fields that hold between two reads: the counts move with other tests' writes.
STABLE = ("class", "state", "bound_used", "bound", "next_class", "next_run", "classes", "slos")


async def _post(base: str, token: str, path: str, body: dict[str, Any]) -> httpx.Response:
    async with httpx.AsyncClient(base_url=base, timeout=60.0) as c:
        return await c.post(path, json=body, headers={"Authorization": f"Bearer {token}"})


@pytest.fixture
async def declared(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> AsyncIterator[str]:
    """`capacity_class` declared `10m` by a platform admin, and cleared after the test."""
    if not auth_on_sync(control_plane_url):
        pytest.skip("the roles under test are refused only by a server that checks bearers")
    operator = mint_test_token(org="*", roles=["platform_admin"], subject="class-operator")
    body = {"name": NAME, "value": "10m", "expected": ""}
    r = await _post(control_plane_url, operator, SETTINGS_SET, body)
    assert r.status_code == 200, r.text[:300]
    try:
        yield control_plane_url
    finally:
        body = {"name": NAME, "clear": True, "expected": "10m"}
        r = await _post(control_plane_url, operator, SETTINGS_SET, body)
        assert r.status_code == 200, r.text[:300]


async def _class_check(base: str, org: str, token: str) -> dict[str, Any]:
    """The `capacity_class` check an org admin of `org` reads, once the process that
    answers has adopted the declared class."""

    async def adopted() -> dict[str, Any] | None:
        r = await _post(base, token, "/v1/ops.health", {"org": org})
        assert r.status_code == 200, r.text[:300]
        (check,) = [c for c in r.json()["checks"] if c["name"] == NAME]
        return check if check["data"].get("class") == "10m" else None

    return await eventually(adopted, max_wait=30, description=f"{NAME} 10m in ops.health")


def _judged(data: dict[str, Any]) -> capacity_class.Judgement:
    """`10m` judged against the counts a `capacity_class` block carries."""
    seen = capacity_class.Observed(data["vectors"], data["documents"], data["namespaces"])
    return capacity_class.judge("10m", seen)


@pytest.mark.asyncio
async def test_org_admins_of_two_orgs_read_the_same_deployment_block(
    declared: str, mint_test_token: Callable[..., str]
) -> None:
    orgs = (unique_org("class-a"), unique_org("class-b"))
    checks = [
        await _class_check(
            declared, org, mint_test_token(org=org, namespaces=["*"], roles=["org_admin"])
        )
        for org in orgs
    ]
    first, second = (c["data"] for c in checks)
    assert all(isinstance(first[k], int) for k in ("vectors", "documents", "namespaces"))
    # The block, its state and every mark included, is the judgement of its own counts.
    j = _judged(first)
    assert first == capacity_class.summary(j), checks[0]
    assert checks[0]["status"] == ("warn" if capacity_class.warns(j) else "ok"), checks[0]
    assert {k: first[k] for k in STABLE} == {k: second[k] for k in STABLE}
    # A deployment-wide aggregate: neither answer names either org.
    text = json.dumps(checks)
    assert not [org for org in orgs if org in text]


@pytest.mark.asyncio
async def test_a_viewer_is_refused_the_check_and_an_org_admin_the_setting(
    declared: str, mint_test_token: Callable[..., str]
) -> None:
    org = unique_org("class-roles")
    viewer = mint_test_token(org=org, namespaces=["*"], roles=["viewer"], subject="vera")
    r = await _post(declared, viewer, "/v1/ops.health", {"org": org})
    assert r.status_code == 403, r.text[:300]
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin"], subject="ann")
    body = {"name": NAME, "value": "100m", "expected": "10m"}
    r = await _post(declared, admin, SETTINGS_SET, body)
    assert r.status_code == 403, r.text[:300]


@pytest.mark.asyncio
async def test_no_class_incident_while_the_deployment_is_within_its_class(
    declared: str, mint_test_token: Callable[..., str]
) -> None:
    org = unique_org("class-incidents")
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin"])
    check = await _class_check(declared, org, admin)
    if capacity_class.warns(_judged(check["data"])):
        pytest.skip("the deployment is past 80% of 10m's bound: its incident is due")
    r = await _post(declared, admin, "/v1/ops.incidents", {"org": org})
    assert r.status_code == 200, r.text[:300]
    assert not [i for i in r.json()["incidents"] if i["subject"] == NAME], r.text[:600]
