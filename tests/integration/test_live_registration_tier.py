# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A live source's environment tier against the deployment's, on the test's own
ClickHouse, through the real HTTP router in this process, the deployment's tier set as
`LOOM_ENVIRONMENT_TIER` sets it: an add of another tier is refused before its checklist
and stores nothing; one with a namespace admin's override reason stores the override,
whose reason the list shows that namespace's admins alone; a change of the deployment's
tier holds the source with no rewrite, so a check and a rotate are refused with
nothing written; and a re-add that sends only the empty tier takes the deployment's again."""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration._live_targets import head as _head
from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    live_targets,
    live_user,
    served,
    store,
)
from tests.integration._live_targets import post as _post
from tests.integration._live_targets import token as _token
from tests.integration._resources import unique_org

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

REASON = "A read-only replica for the release checks."


async def test_a_live_source_of_another_tier_needs_an_override_and_is_held_without_one(
    served: Any, live_user: dict[str, Any], mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import environment_tier
    from server.settings import settings

    monkeypatch.setattr(settings, "environment_tier", "staging")
    org, ns = unique_org("live-tier"), "analytics"
    admin, viewer = (
        _token(mint_test_token, org, ns, "admin"),
        _token(mint_test_token, org, ns, "viewer"),
    )
    named = {"org": org, "namespace": ns, "name": "events"}
    body = {**named, **live_user, "tier": "production"}

    refused = await _post(served, admin, "live.source.add", body)
    assert refused.status_code == 422, refused.text[:500]
    detail = refused.json()["detail"]
    assert (detail["reason"], detail["tier"], detail["deployment_tier"]) == (
        "tier_mismatch",
        "production",
        "staging",
    )
    assert await _head(org, ns, "events") is None

    added = await _post(served, admin, "live.source.add", {**body, "tier_override_reason": REASON})
    assert added.status_code == 200, added.text[:500]
    check = added.json()["tier_check"]
    assert (check["state"], check["override"]["reason"]) == ("override", REASON)
    row = await _head(org, ns, "events")
    assert row is not None and row["tier"] == "production"
    stored = environment_tier.override_from_json(row["tier_override"])
    assert stored is not None
    assert (stored.reason, stored.tier, stored.deployment_tier) == (REASON, "production", "staging")

    async def listed(bearer: str) -> dict[str, Any]:
        answer = await _post(served, bearer, "live.source.list", {"org": org, "namespace": ns})
        assert answer.status_code == 200, answer.text[:500]
        [source] = answer.json()["sources"]
        return dict(source)

    own, theirs = await listed(admin), await listed(viewer)
    assert own["tier_check"]["override"]["reason"] == REASON
    assert theirs["tier"] == "production" and theirs["tier_check"]["state"] == "override"
    assert theirs["tier_check"]["override"].get("reason") is None
    assert REASON not in str(theirs)

    # Another deployment tier: the override binds to its own pair, so the source is held,
    # with nothing rewritten.
    monkeypatch.setattr(settings, "environment_tier", "development")
    held = await listed(admin)
    assert (held["tier_check"]["state"], held["tier_check"]["deployment_tier"]) == (
        "mismatch",
        "development",
    )
    rotate = {**named, "credential": live_user["credential"]}
    for op, sent in (("live.source.check", named), ("live.source.rotate", rotate)):
        answer = await _post(served, admin, op, sent)
        assert answer.status_code == 422, (op, answer.text[:500])
        assert answer.json()["detail"]["reason"] == "tier_mismatch"
    after = await _head(org, ns, "events")
    assert after is not None and after["version"] == row["version"]

    # A re-add that sends only the empty tier takes the deployment's, with no credential.
    inherited = await _post(served, admin, "live.source.add", {**named, "tier": ""})
    assert inherited.status_code == 200, inherited.text[:500]
    assert inherited.json()["tier_check"]["state"] == "inherited"
    last = await _head(org, ns, "events")
    assert last is not None and (last["tier"], last["tier_override"]) == ("", "")
    assert last["host"] == row["host"] and last["objects"] == row["objects"]
