"""The capacity class on a running server. A platform admin declares it through
`settings.set`. The `capacity_class` check of ops.health shows a platform admin a
deployment-wide block that names no org and judges the counts it carries, and shows the
org admin of one org among several the same judgement without the counts, which cover
every org's rows. A viewer is refused ops.health and an org admin the setting, and
ops.incidents lists a class incident only past 80% of the class. The counts are the whole
deployment's, which other tests grow, so the state is judged from them, not assumed. The
`clickhouse_parts` check of the same answer reads the insert limits ClickHouse applies.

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
# How long a process's `capacity_class` readiness answer can lag the setting: the check's
# five-minute cache (`server/boot.py`), and the probe that replaces a lapsed answer.
READINESS_LAG_S = 300.0 + 30.0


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
    """The `capacity_class` check the holder of `token` reads in `org`, once the process
    that answers has adopted the declared class."""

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


def _operator_check(base: str, mint_test_token: Callable[..., str]) -> Any:
    """The `capacity_class` check a platform admin reads, with the counts."""
    org = unique_org("class-operator")
    token = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin", "platform_admin"], subject="olga"
    )
    return _class_check(base, org, token)


@pytest.mark.asyncio
async def test_a_platform_admin_reads_the_counts_and_org_admins_the_same_judgement_without(
    declared: str, mint_test_token: Callable[..., str]
) -> None:
    operator = await _operator_check(declared, mint_test_token)
    counted = operator["data"]
    assert all(isinstance(counted[k], int) for k in ("vectors", "documents", "namespaces"))
    # The block, its state and every mark included, is the judgement of its own counts.
    j = _judged(counted)
    assert counted == capacity_class.summary(j), operator
    assert operator["status"] == ("warn" if capacity_class.warns(j) else "ok"), operator
    orgs = (unique_org("class-a"), unique_org("class-b"))
    admins = [mint_test_token(org=org, namespaces=["*"], roles=["org_admin"]) for org in orgs]
    # Each org in the namespace directory, whatever else the deployment holds.
    for org, admin in zip(orgs, admins, strict=True):
        body = {"org": org, "namespace": "class", "owner_email": ""}
        r = await _post(declared, admin, "/v1/namespace.register", body)
        assert r.status_code == 200, r.text[:300]
    checks = [await _class_check(declared, org, a) for org, a in zip(orgs, admins, strict=True)]
    first, second = (c["data"] for c in checks)
    # Each org admin shares the deployment with the other org: no count or share.
    assert first == {**capacity_class.uncounted_summary(j), "figures": "withheld"}, checks[0]
    assert first == second and checks[0]["status"] == operator["status"], checks
    assert checks[0]["detail"].endswith("the figures that count every org's rows are withheld")
    # A deployment-wide aggregate: no answer names either org.
    text = json.dumps([operator, *checks])
    assert not [org for org in orgs if org in text]


@pytest.mark.asyncio
async def test_the_parts_check_reads_the_insert_limits_clickhouse_applies(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when the statement that reads each judged table's parts_to_throw_insert and
    max_parts_in_total fails on ClickHouse, which the check shows only as `limits_read`
    false and a judgement at the engine's defaults."""
    org = unique_org("parts-limits")
    token = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin", "platform_admin"], subject="petra"
    )
    r = await _post(control_plane_url, token, "/v1/ops.health", {"org": org})
    assert r.status_code == 200, r.text[:300]
    (parts,) = [c for c in r.json()["checks"] if c["name"] == "clickhouse_parts"]
    assert parts["data"]["limits_read"] is True, parts
    assert "not read" not in parts["detail"], parts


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
async def test_a_class_incident_is_listed_only_past_80_percent_of_the_class(
    declared: str, mint_test_token: Callable[..., str]
) -> None:
    """The readiness check behind the incident caches its answer for five minutes, so
    ops.incidents may still list the answer from before the class was declared: within
    the class no incident is listed either way, and past 80% of it the incident is listed
    once that answer lapses. `tests/unit/test_readiness.py` judges the check itself."""
    org = unique_org("class-incidents")
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin"])
    check = await _operator_check(declared, mint_test_token)

    async def listed() -> list[dict[str, Any]]:
        r = await _post(declared, admin, "/v1/ops.incidents", {"org": org})
        assert r.status_code == 200, r.text[:300]
        return [i for i in r.json()["incidents"] if i["subject"] == NAME]

    if not capacity_class.warns(_judged(check["data"])):
        assert not await listed()
        return
    [incident] = await eventually(
        listed, max_wait=READINESS_LAG_S, interval=5.0, description=f"the {NAME} incident"
    )
    assert incident["severity"] == "warn", incident
    assert incident["detail"].startswith("capacity class 10m: past "), incident
