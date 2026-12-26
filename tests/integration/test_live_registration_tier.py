# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A live source's environment tier against the deployment's, on the test's own
ClickHouse, through the real HTTP router in this process, the deployment's tier set as
`LOOM_ENVIRONMENT_TIER` sets it: an add of another tier is refused before its checklist
and stores nothing; one with a namespace admin's override reason stores the override,
whose reason the list shows that namespace's admins alone and the audit row holds as a
digest; a change of the deployment's tier holds the source with no rewrite, so a call
answers `unavailable` with `tier_mismatch` and sends its target nothing, and a check and a
rotate are refused with nothing written; the source serves again once the tiers agree;
and a re-add that sends only the empty tier takes the deployment's again."""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration._eventually import eventually
from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    live_targets,
    live_user,
    served,
    store,
)
from tests.integration._live_targets import head as _head
from tests.integration._live_targets import post as _post
from tests.integration._live_targets import token as _token
from tests.integration._resources import unique_org
from tests.integration.test_live_registration_ready import _approved, _registered, _spec
from tests.integration.test_source_tier import _digest_only, _subject

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

REASON = "A read-only replica for the release checks."
_CALL = {
    "op": "analytics/events/errors_by_service",
    "params": {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T12:00:00Z"},
}
# The audit rows of an add may land after its answer.
_LANDED_S = 25.0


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


async def test_a_held_source_answers_tier_mismatch_and_sends_its_target_nothing(
    served: Any, live_targets: LiveTargets, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a call of a source held for its tier answers anything but `unavailable`
    with `tier_mismatch` or sends its target a statement, when the source does not serve
    again once the tiers agree, with no rewrite or after a re-add that takes the
    deployment's tier, or when the add's audit row holds the override's reason rather than
    its digest."""
    from server.settings import settings

    monkeypatch.setattr(settings, "environment_tier", "staging")
    org, admin, _ = await _registered(served, mint_test_token, live_targets, "readonly_one")
    _, approved = await _approved(served, admin, org, _spec(live_targets))
    assert approved.status_code == 200, approved.text[:800]
    named = {"org": org, "namespace": "analytics", "name": "events"}
    sent = {**named, "tier": "production", "tier_override_reason": REASON}
    overridden = await _post(served, admin, "live.source.add", sent)
    assert overridden.status_code == 200, overridden.text[:500]
    assert overridden.json()["tier_check"]["state"] == "override"
    _digest_only(await _override_row(served, admin, org), "production", "staging", REASON)

    async def called() -> tuple[str, str | None, bool]:
        """The call's status and reason, read from the upstream (`max_age_s` 0), and
        whether the target logged a statement of it."""
        body = {"org": org, "calls": [_CALL], "max_age_s": 0}
        answer = await _post(served, admin, "live.query", body)
        assert answer.status_code == 200, answer.text[:800]
        [call] = answer.json()["calls"]
        logged = _logged(live_targets, answer.json()["request_id"])
        return call["status"], call.get("reason"), logged

    assert await called() == ("ok", None, True)
    monkeypatch.setattr(settings, "environment_tier", "development")
    assert await called() == ("unavailable", "tier_mismatch", False)
    monkeypatch.setattr(settings, "environment_tier", "staging")
    assert await called() == ("ok", None, True)
    monkeypatch.setattr(settings, "environment_tier", "development")
    inherited = await _post(served, admin, "live.source.add", {**named, "tier": ""})
    assert inherited.status_code == 200, inherited.text[:500]
    assert inherited.json()["tier_check"]["state"] == "inherited"
    assert await called() == ("ok", None, True)


async def _override_row(client: Any, bearer: str, org: str) -> dict[str, Any]:
    """The one `live.source.add` audit row of the namespace that records an override."""

    async def landed() -> list[dict[str, Any]]:
        body = {"org": org, "namespace": "analytics", "event_type": "live.source.add"}
        r = await _post(client, bearer, "audit.list", {**body, "limit": 50})
        assert r.status_code == 200, r.text[:300]
        return [row for row in r.json()["rows"] if "tier_override" in _subject(row)]

    (row,) = await eventually(
        landed, max_wait=_LANDED_S, interval=0.5, description="the add's override row"
    )
    return row


def _logged(targets: LiveTargets, request_id: str) -> bool:
    """Whether the target's query log holds a statement the request sent."""
    targets.ch.command("SYSTEM FLUSH LOGS query_log")
    rows = targets.ch.query(
        "SELECT count() FROM system.query_log WHERE query_id LIKE {prefix:String}",
        parameters={"prefix": f"loom\\_{request_id}\\_%"},
    ).result_rows
    return bool(rows[0][0])
