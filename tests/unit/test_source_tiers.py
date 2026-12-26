"""A document source's environment tier against the deployment's: the add's admission, an
update of the tier, the audit rows and what list and inspect answer of it. The registry,
the leases, the fleet and the caller's roles are fakes."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Callable
from typing import Any

import pytest

from server.auth import authz, machines, reach
from server.core import environment_tier, request_work
from server.core.errors import LoomServerError
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceSync,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import source_tiers
from server.knowledge.app import sources as app
from server.knowledge.domain import sources as domain
from server.knowledge.domain.source_controls import TIER_MISMATCH
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as sources_store
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_source_store_tier import OVERRIDE, _assigned, _registration

KEY = (ORG, NS, "design-decks")
REASON = "staging copy kept for the migration drill"


@pytest.fixture
def tiers(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A production deployment whose fleet runs the tier columns; each fleet read and each
    admin check is recorded, and `admin` decides the latter."""
    state: dict[str, Any] = {"ready": True, "asked": [], "admin": True, "checked": 0}

    async def fleet_at(_ch: Any, migration: int) -> bool:
        state["asked"].append(migration)
        return bool(state["ready"]) or migration != domain.TIER_MIGRATION

    async def row_reach(_org: str, _ns: str, _role: Any = None) -> bool:
        state["checked"] += 1
        return bool(state["admin"])

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(source_tiers, "store", fake)
    monkeypatch.setattr(settings, "environment_tier", "production")
    return state


def _refused(call: Any) -> LoomServerError:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(call)
    return e.value


def _noted(call: Any) -> tuple[Any, dict[str, Any]]:
    async def run() -> tuple[Any, dict[str, Any]]:
        with request_work.bind(request_work.RequestWork()):
            return await call, request_work.audit_notes()

    return asyncio.run(run())


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", **kw)


def _added(fake: _Store, **kw: Any) -> KnowledgeSource:
    asyncio.run(app.handle_knowledge_source_add(_add(**kw)))
    return fake.rows[KEY]


# ---- knowledge.source.add ----


def test_an_add_of_another_tier_without_a_reason_is_refused_and_writes_nothing(
    fake: _Store, tiers: dict[str, Any]
) -> None:
    e = _refused(app.handle_knowledge_source_add(_add(tier="staging")))
    assert (e.status_code, e.to_detail()["code"]) == (422, "VALIDATION_FAILED")
    assert e.extra["reason"] == "tier_mismatch"
    assert (e.extra["tier"], e.extra["deployment_tier"]) == ("staging", "production")
    assert "source 'design-decks' has tier 'staging'" in str(e)
    assert KEY not in fake.rows and tiers["asked"] == []


def test_only_a_namespace_admin_records_the_override_of_an_add(
    fake: _Store, tiers: dict[str, Any]
) -> None:
    tiers["admin"] = False
    e = _refused(app.handle_knowledge_source_add(_add(tier="staging", tier_override_reason=REASON)))
    assert (e.status_code, e.extra["reason"]) == (403, "admin_required")
    assert KEY not in fake.rows and tiers["asked"] == []


def test_an_admins_add_of_another_tier_stores_the_override_and_audits_its_digest(
    fake: _Store, tiers: dict[str, Any]
) -> None:
    body = _add(tier="staging", tier_override_reason=f"  {REASON} ")
    out, notes = _noted(app.handle_knowledge_source_add(body))
    stored = fake.rows[KEY]
    o = environment_tier.override_from_json(stored.tier_override or "")
    assert stored.tier == "staging" and o is not None
    assert (o.reason, o.tier, o.deployment_tier) == (REASON, "staging", "production")
    assert out.tier_check is not None and out.tier_check.state == "override"
    assert out.tier_check.override is not None and out.tier_check.override.reason == REASON
    assert tiers["asked"] == [domain.TIER_MIGRATION]
    assert not source_tiers.held(stored)
    with request_work.bind(request_work.RequestWork()):
        request_work.note_audit(**notes)
        subject = app.source_add_audit_subject(body, out.model_dump())
    assert subject["tier"] == "staging"
    assert subject["tier_override"] == environment_tier.override_audit(o)
    assert REASON not in json.dumps(subject, default=str)


@pytest.mark.parametrize("tier", ["production", None])
def test_an_add_that_agrees_with_the_deployment_stores_no_override(
    fake: _Store, tiers: dict[str, Any], tier: str | None
) -> None:
    out = asyncio.run(app.handle_knowledge_source_add(_add(tier=tier, tier_override_reason=REASON)))
    stored = fake.rows[KEY]
    assert (stored.tier, stored.tier_override) == (tier or "", "")
    assert out.tier_check is not None
    assert out.tier_check.state == ("match" if tier else "inherited")
    # Only a stored tier waits for the fleet.
    assert tiers["asked"] == ([domain.TIER_MIGRATION] if tier else [])


def test_a_tier_waits_for_every_process_and_a_dry_run_does_not(
    fake: _Store, tiers: dict[str, Any]
) -> None:
    tiers["ready"] = False
    e = _refused(app.handle_knowledge_source_add(_add(tier="production")))
    assert (e.status_code, e.extra["reason"]) == (503, "rollout_incomplete")
    assert KEY not in fake.rows
    body = _add(tier="staging", tier_override_reason=REASON, dry_run=True)
    out, notes = _noted(app.handle_knowledge_source_add(body))
    assert KEY not in fake.rows and "tier_override" not in notes
    assert out.tier_check is not None and out.tier_check.state == "override"


def test_an_unset_deployment_tier_checks_nothing(
    fake: _Store, tiers: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "environment_tier", "")
    out = asyncio.run(app.handle_knowledge_source_add(_add(tier="staging")))
    assert (fake.rows[KEY].tier, fake.rows[KEY].tier_override) == ("staging", "")
    assert out.tier_check is not None and out.tier_check.state == "unchecked"


# ---- knowledge.source.update ----


def test_a_tier_is_sent_alone(fake: _Store, tiers: dict[str, Any]) -> None:
    before = _added(fake)
    e = _refused(app.handle_knowledge_source_update(_update(tier="staging", paused=True)))
    assert (e.status_code, e.extra["reason"]) == (422, "tier_alone")
    assert e.extra["fields"] == ["paused"]
    assert fake.rows[KEY] is before and tiers["asked"] == []


def test_a_caller_who_is_no_namespace_admin_cannot_change_a_tier(
    fake: _Store, tiers: dict[str, Any]
) -> None:
    before = _added(fake)
    tiers["admin"] = False
    e = _refused(app.handle_knowledge_source_update(_update(tier="staging")))
    assert e.status_code == 403
    assert fake.rows[KEY] is before and tiers["asked"] == []


def test_a_mismatch_is_stored_held_then_overridden_then_cleared_by_a_match(
    fake: _Store, tiers: dict[str, Any]
) -> None:
    _added(fake)
    out = asyncio.run(app.handle_knowledge_source_update(_update(tier="staging")))
    assert out.name == "design-decks"
    assert out.tier_check is not None and out.tier_check.state == "mismatch"
    assert (fake.rows[KEY].tier, fake.rows[KEY].tier_override) == ("staging", "")
    assert source_tiers.held(fake.rows[KEY])
    assert tiers["asked"] == [domain.TIER_MIGRATION]

    out, notes = _noted(app.handle_knowledge_source_update(_update(tier_override_reason=REASON)))
    assert out.tier_check is not None and out.tier_check.state == "override"
    assert not source_tiers.held(fake.rows[KEY])
    assert (notes["tier_before"], notes["tier_after"]) == ("staging", "staging")
    o = environment_tier.override_from_json(fake.rows[KEY].tier_override or "")
    assert o is not None and notes["tier_override"] == environment_tier.override_audit(o)

    written = fake.rows[KEY]
    asyncio.run(app.handle_knowledge_source_update(_update(tier="staging")))
    assert fake.rows[KEY] is written  # the same tier keeps its override and writes nothing

    out = asyncio.run(app.handle_knowledge_source_update(_update(tier="production")))
    assert out.tier_check is not None and out.tier_check.state == "match"
    assert (fake.rows[KEY].tier, fake.rows[KEY].tier_override) == ("production", "")


def test_an_override_binds_its_pair_so_a_new_deployment_tier_holds_the_source_again(
    fake: _Store, tiers: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _added(fake)
    asyncio.run(
        app.handle_knowledge_source_update(_update(tier="staging", tier_override_reason=REASON))
    )
    written = fake.rows[KEY]
    assert not source_tiers.held(written)
    monkeypatch.setattr(settings, "environment_tier", "development")
    assert source_tiers.held(written) and fake.rows[KEY] is written
    # A deployment that checks nothing keeps the override for the next check.
    monkeypatch.setattr(settings, "environment_tier", "")
    asyncio.run(app.handle_knowledge_source_update(_update(tier="staging")))
    assert fake.rows[KEY] is written


def test_a_tier_change_waits_for_every_process(fake: _Store, tiers: dict[str, Any]) -> None:
    before = _added(fake)
    tiers["ready"] = False
    e = _refused(app.handle_knowledge_source_update(_update(tier="staging")))
    assert (e.status_code, e.extra["reason"]) == (503, "rollout_incomplete")
    assert fake.rows[KEY] is before


def test_a_source_replaced_since_it_was_read_is_not_written(
    fake: _Store, tiers: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a tier meant for one source lands on the source added again under its
    name between the first read and the lease."""
    before = _added(fake)
    replaced = dataclasses.replace(before, source_id="99999999-2222-4333-8444-555555555555")
    real = app.sources_lease

    def lease(org: str, namespace: str, **kw: Any) -> Any:
        fake.rows[KEY] = replaced
        return real(org, namespace, **kw)

    monkeypatch.setattr(app, "sources_lease", lease)
    e = _refused(app.handle_knowledge_source_update(_update(tier="staging")))
    assert e.status_code == 409 and fake.rows[KEY] is replaced


@pytest.mark.parametrize(
    "registered",
    [
        _assigned,
        _registration,
        lambda: KnowledgeSource(org=ORG, namespace=NS, name="docs", kind="gdrive", source_id="s1"),
    ],
    ids=["assigned", "worker", "native"],
)
def test_each_kind_of_row_is_stored_with_its_tier_and_its_registration(
    monkeypatch: pytest.MonkeyPatch, registered: Callable[[], KnowledgeSource]
) -> None:
    """Fails when a tier write sends a row through a writer its kind does not take, which
    refuses it, or stores it without its tier or its worker's registration."""
    ch = RecordingCH(strict=False)
    monkeypatch.setattr(sources_store, "_default_client", lambda: ch)
    row = dataclasses.replace(registered(), tier="staging", tier_override=OVERRIDE)

    asyncio.run(source_tiers._write(row))

    (written,) = ch.inserted("loom.knowledge_sources")
    stored = sources_store._source(written)
    assert (stored.tier, stored.tier_override, stored.active) == ("staging", OVERRIDE, True)
    assert stored.worker_history == row.worker_history


def test_the_update_audit_row_names_the_tier_change_and_only_then(
    fake: _Store, tiers: dict[str, Any]
) -> None:
    _added(fake)
    body = _update(tier="staging", tier_override_reason=REASON)
    out, notes = _noted(app.handle_knowledge_source_update(body))
    with request_work.bind(request_work.RequestWork()):
        request_work.note_audit(**notes)
        subject = app.source_update_audit_subject(body, out.model_dump())
        assert "tier" not in app.source_update_audit_subject(_update(), out.model_dump())
    assert subject["tier"] == {"before": "", "after": "staging"}
    assert subject["tier_check"] == "override"
    assert subject["tier_override"]["reason"]["chars"] == len(REASON)
    assert REASON not in json.dumps(subject, default=str)


def test_a_request_narrowed_to_an_audience_records_no_override_and_reads_no_reason(
    fake: _Store, tiers: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an admin's request narrowed to an audience records an override, which
    an add refuses it, or is answered the reason list and inspect withhold from it."""
    _added(fake, tier="staging", tier_override_reason=REASON)
    written = fake.rows[KEY]
    monkeypatch.setattr(reach, "narrowed", lambda: True)

    out = asyncio.run(app.handle_knowledge_source_update(_update(tier="staging")))
    assert out.tier_check is not None and out.tier_check.state == "override"
    assert out.tier_check.override is not None and out.tier_check.override.reason is None
    e = _refused(
        app.handle_knowledge_source_update(_update(tier="development", tier_override_reason=REASON))
    )
    assert (e.status_code, e.extra["reason"]) == (403, "admin_required")
    assert fake.rows[KEY] is written


def test_a_retired_source_keeps_its_tier_and_drops_its_override() -> None:
    """Fails when retirement keeps an admin's override reason on the inactive row."""
    src = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="docs",
        kind="gdrive",
        source_id="s1",
        tier="staging",
        tier_override=OVERRIDE,
    )
    retired = domain.retired(src, False)
    assert (retired.active, retired.tier, retired.tier_override) == (False, "staging", "")


# ---- list and inspect ----


def _listed(fake: _Store) -> Any:
    listing = KnowledgeSourceListInput(org=ORG, namespace=NS)
    return asyncio.run(app.handle_knowledge_source_list(listing)).sources[0]


def _inspected() -> Any:
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
    return asyncio.run(app.handle_knowledge_source_inspect(body))


def test_a_source_with_no_tier_on_a_deployment_with_none_answers_no_tier(
    fake: _Store, tiers: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "environment_tier", "")
    _added(fake)
    for answer in (_listed(fake), _inspected()):
        assert answer.tier is None and answer.tier_check is None
        dumped = answer.model_dump()
        assert "tier" not in dumped and "tier_check" not in dumped


def test_an_overrides_reason_reaches_a_namespace_admin_only(
    fake: _Store, tiers: dict[str, Any]
) -> None:
    _added(fake, tier="staging", tier_override_reason=REASON)
    for answer in (_listed(fake), _inspected()):
        assert answer.tier == "staging" and answer.tier_check.state == "override"
        assert answer.tier_check.override.reason == REASON
    tiers["admin"] = False
    for answer in (_listed(fake), _inspected()):
        assert answer.tier_check.state == "override"
        assert answer.tier_check.override.reason is None


def test_a_held_source_reads_blocked_with_the_tier_reason(
    fake: _Store, tiers: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _added(fake)
    fake.rows[KEY] = dataclasses.replace(fake.rows[KEY], tier="staging")
    fake.states["design-decks"] = {
        "state_value": "stamp",
        "detail": json.dumps({"status": "ok", "last_synced_at": "2020-01-01T00:00:00+00:00"}),
    }
    monkeypatch.setattr(settings, "knowledge_source_sync_enabled", True)
    for answer in (_listed(fake), _inspected()):
        assert answer.tier_check.state == "mismatch"
        assert (answer.sync.status, answer.sync.reason) == ("blocked", TIER_MISMATCH)


def test_the_view_leaves_a_source_that_syncs_as_its_state_says() -> None:
    src = KnowledgeSource(org=ORG, namespace=NS, name="docs", kind="gdrive", source_id="s1")
    sync = KnowledgeSourceSync(status="ok")
    tier, check = source_tiers.tier_view(src, source_tiers.check_of(src), sync, admin=False)
    assert (tier, check, sync.status) == (None, None, "ok")
