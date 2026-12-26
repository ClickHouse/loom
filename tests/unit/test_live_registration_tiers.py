# ruff: noqa: F811 — the `store` fixture is imported and named in signatures
"""A live source's environment tier against the deployment's: an add of another tier
needs a namespace admin's override reason, which binds to the pair of tiers; a source held
for its tier serves no leg, is neither checked, rotated nor approved, and a cards run
reads nothing from it (`test_live_cards_step`, `test_live_query_handler`,
`test_live_sql_leg`); every other writer of the row keeps the tier and its override; the
add's answer, the list and the audit row show the check."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import environment_tier
from server.core.errors import OverloadedError, ValidationError
from server.live.api.models_sources import (
    LiveSourceApproveInput,
    LiveSourceCheckInput,
    LiveSourceListInput,
    LiveSourceRemoveInput,
    LiveSourceRow,
)
from server.live.app import broker, engines, registration_tiers, registrations
from server.live.app import sources as handlers
from server.live.domain.model import Registration, SourceRow, Spec
from server.settings import settings
from tests.fixtures.live.engine import ScriptedEngine
from tests.fixtures.live.registrations import (
    leg,
    operation,
    reach,
    registration,
    stored_override,
)
from tests.unit.test_live_sources import (  # noqa: F401 — fixture reuse
    Store,
    _add,
    _first,
    _refusal,
    _rotate,
    store,
)
from tests.unit.test_live_spec_ops import (  # noqa: F401 — fixture reuse
    _PASSED,
    Golden,
    SpecCH,
    _approve,
    _set,
    ch,
    golden,
)

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def staging(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment whose tier is staging."""
    monkeypatch.setattr(settings, "environment_tier", "staging")


@pytest.fixture
def reached(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What the broker's legs reached on the way to their upstream, in order: a slot of
    the registration's in-flight cap (`slot`), the scope of its upstream budget
    (`budget`) and an `obo` source's sealed key (`sealed key`). Each still runs."""
    seen: list[str] = []
    caps = broker._Caps()
    take, scope, sealed = caps.take, broker.budget_scope, registrations.sealed_key

    async def take_slot(reg: Registration, *, until: float) -> bool:
        seen.append("slot")
        return await take(reg, until=until)

    def open_budget(*args: Any, **kwargs: Any) -> Any:
        seen.append("budget")
        return scope(*args, **kwargs)

    async def read_key(reg: Registration) -> str:
        seen.append("sealed key")
        return await sealed(reg)

    monkeypatch.setattr(broker, "_CAPS", caps)
    monkeypatch.setattr(caps, "take", take_slot)
    monkeypatch.setattr(broker, "budget_scope", open_budget)
    monkeypatch.setattr(registrations, "sealed_key", read_key)
    return seen


def test_the_gate_names_the_migration_that_adds_the_columns() -> None:
    """Fails when the gate waits for another migration than the one that adds the two
    columns, so an older build could still rewrite a row without them."""
    [path] = (ROOT / "schemas" / "migrations").glob(
        f"{registration_tiers.LIVE_TIER_MIGRATION}_*.sql"
    )
    text = path.read_text(encoding="utf-8")
    assert "loom.live_sources" in text and "`tier`" in text and "`tier_override`" in text


# The broker and the other paths that reach the upstream.


async def test_a_held_leg_is_unavailable_and_reaches_nothing(
    staging: None, reached: list[str]
) -> None:
    """Fails when a source whose tier differs from the deployment's, with no override for
    the pair, runs its leg, or first takes a slot, opens its budget or reads an `obo`
    source's sealed key; a held source whose check went stale still says why it is
    held."""
    engine = ScriptedEngine()
    held = replace(registration(), tier="production")
    stale = replace(registration(check_ok_at=datetime(2000, 1, 1)), tier="production")
    obo = replace(registration("signed", credential_mode="obo"), tier="production")
    legs = [leg(held, engine), leg(stale, engine, leg_id="stale"), leg(obo, engine)]
    # A person's own sign-in, which an `obo` source runs for.
    signed_in = reach(signed_in_subject="alice@example.com")
    results = await broker.run(legs, time.monotonic() + 2, signed_in)
    assert [(r.state, r.reason) for r in results] == [("unavailable", "tier_mismatch")] * 3
    assert (reached, engine.calls) == ([], {})


async def test_a_service_run_on_a_held_source_reaches_nothing(
    staging: None, reached: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when Loom's own call of a held source's operation (a probe, a catalogue
    refresh) takes a slot, opens its budget or runs."""
    engine = ScriptedEngine()
    held, op = replace(registration(), tier="production"), operation()

    async def head(org: str, namespace: str, name: str, *, fresh: bool = False) -> Registration:
        return held

    async def active_spec(reg: Registration) -> Spec:
        return Spec(reg.active_spec, reg.namespace, reg.source_name, {op.id: op})

    monkeypatch.setattr(registrations, "head", head)
    monkeypatch.setattr(registrations, "active_spec", active_spec)
    monkeypatch.setattr(engines, "adapter", lambda name: SimpleNamespace(runner=engine))
    result = await broker.run_service("acme", "team", "docs", op.id, {}, time.monotonic() + 2)
    assert (result.state, result.reason) == ("unavailable", "tier_mismatch")
    assert (reached, engine.calls) == ([], {})


@pytest.mark.parametrize(
    ("tier", "tier_override"),
    [("", ""), ("staging", ""), ("production", stored_override())],
    ids=["inherited", "match", "override"],
)
async def test_a_leg_whose_tier_checks_runs(
    staging: None, reached: list[str], tier: str, tier_override: str
) -> None:
    """Fails when an inherited, matching or overridden tier holds the source, or when
    `reached` no longer sees what a leg takes on the way to its upstream."""
    engine = ScriptedEngine()
    reg = replace(registration(), tier=tier, tier_override=tier_override)
    [result] = await broker.run([leg(reg, engine)], time.monotonic() + 2, reach())
    assert result.state == "searched" and engine.calls["live:docs"] == 1
    assert reached == ["slot", "budget"]


async def test_an_override_for_another_pair_holds_the_source(staging: None) -> None:
    """Fails when an override recorded on a deployment of another tier serves this one."""
    engine = ScriptedEngine()
    reg = replace(
        registration(),
        tier="production",
        tier_override=stored_override(deployment_tier="development"),
    )
    [result] = await broker.run([leg(reg, engine)], time.monotonic() + 2, reach())
    assert (result.state, result.reason) == ("unavailable", "tier_mismatch")


async def test_a_deployment_with_no_tier_holds_nothing() -> None:
    engine = ScriptedEngine()
    reg = replace(registration(), tier="production")
    [result] = await broker.run([leg(reg, engine)], time.monotonic() + 2, reach())
    assert result.state == "searched"


async def test_a_held_source_is_not_checked_again(store: Store, staging: None) -> None:
    """Fails when the check of a held source contacts its upstream, writes a row or answers
    a row as though it wrote one, or an admin's check answers as though it ran."""
    store.seed(tier="production", check_state="ready", active_spec="d1")
    assert await handlers.recheck("acme", "team", "events", notify=True) is None
    e = await _refusal(
        handlers.handle_check(LiveSourceCheckInput(org="acme", namespace="team", name="events"))
    )
    assert isinstance(e, ValidationError) and e.extra["reason"] == "tier_mismatch"
    assert store.connects == [] and len(store.rows) == 1


async def test_a_held_source_is_neither_rotated_nor_approved(store: Store, staging: None) -> None:
    """Fails when a rotate's checklist or an approval's golden check reaches the upstream
    of a source held for its tier."""
    digest = "d2" * 32
    store.seed(tier="production", pending_spec=digest)
    approve = LiveSourceApproveInput(org="acme", namespace="team", name="events", digest=digest)
    rotated = await _refusal(handlers.handle_rotate(_rotate(credential="new-secret")))
    approved = await _refusal(handlers.handle_approve(approve))
    for e in (rotated, approved):
        assert isinstance(e, ValidationError)
        assert e.extra == {
            "reason": "tier_mismatch",
            "tier": "production",
            "deployment_tier": "staging",
        }
    assert store.connects == [] and len(store.rows) == 1


# The add.


async def test_an_add_of_another_tier_is_refused_before_the_checklist(
    store: Store, staging: None
) -> None:
    """Fails when an add whose tier differs from the deployment's runs its checklist or
    stores a row without an override reason, or when the refusal leaves out either tier."""
    e = await _refusal(handlers.handle_add(_first(tier="production")))
    assert isinstance(e, ValidationError)
    assert e.extra == {
        "reason": "tier_mismatch",
        "tier": "production",
        "deployment_tier": "staging",
    }
    assert "'production'" in e.message and "'staging'" in e.message
    assert store.connects == [] and store.rows == []
    e = await _refusal(handlers.handle_add(_first(tier="production", tier_override_reason="  ")))
    assert e.extra["reason"] == "tier_mismatch" and store.rows == []


async def test_an_override_is_stored_with_who_gave_it_and_audited_as_a_digest(
    store: Store, staging: None
) -> None:
    """Fails when an add with an override reason stores no override, an override bound to
    another pair, or an audit row that holds the reason's text."""
    add = _first(tier="production", tier_override_reason="  a read-only replica  ")
    out = await handlers.handle_add(add)
    [row] = store.rows
    stored = environment_tier.override_from_json(row["tier_override"])
    assert row["tier"] == "production" and stored is not None
    assert (stored.reason, stored.tier, stored.deployment_tier) == (
        "a read-only replica",
        "production",
        "staging",
    )
    assert out.tier == "production" and out.tier_check is not None
    assert out.tier_check.state == "override"
    assert out.tier_check.override is not None
    assert out.tier_check.override.reason == "a read-only replica"
    subject = handlers.audit_subject(add, out.model_dump())
    assert subject["tier"] == {"before": "", "after": "production"}
    assert subject["tier_check"] == "override"
    assert "a read-only replica" not in json.dumps(subject, default=str)
    assert subject["tier_override"]["reason"]["chars"] == len("a read-only replica")


async def test_a_reason_sent_while_the_tiers_agree_stores_nothing(
    store: Store, staging: None
) -> None:
    """Fails when a reason sent with a tier that matches the deployment's is stored or
    audited as an override, so an admin's words outlive any need for them."""
    add = _first(tier="staging", tier_override_reason="a read-only replica")
    out = await handlers.handle_add(add)
    [row] = store.rows
    assert (row["tier"], row["tier_override"]) == ("staging", "")
    assert out.tier_check is not None and out.tier_check.state == "match"
    assert out.tier_check.override is None
    subject = handlers.audit_subject(add, out.model_dump())
    assert subject["tier_check"] == "match" and "tier_override" not in subject
    assert "a read-only replica" not in json.dumps(subject, default=str)


async def test_a_readd_without_a_tier_keeps_the_tier_and_its_override(
    store: Store, staging: None
) -> None:
    """Fails when a re-add that leaves the tier out drops the stored tier or override,
    which would hold a source an admin let serve."""
    store.seed(tier="production", tier_override=stored_override())
    await handlers.handle_add(_add(objects=["db.events"]))
    head = store.newest("acme", "team", "events")
    assert head is not None
    assert (head["tier"], head["tier_override"]) == ("production", stored_override())


async def test_an_empty_tier_takes_the_deployment_s_and_drops_the_override(
    store: Store, staging: None
) -> None:
    store.seed(tier="production", tier_override=stored_override())
    out = await handlers.handle_add(_add(tier=""))
    head = store.newest("acme", "team", "events")
    assert head is not None and (head["tier"], head["tier_override"]) == ("", "")
    assert out.tier is None and out.tier_check is not None
    assert out.tier_check.state == "inherited"


async def test_a_tier_waits_for_every_process_to_run_the_migration(
    store: Store, staging: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a tier or override is stored while an older build, whose rewrite of the
    row drops both, may still serve; an add that keeps both waits for nothing."""

    async def fleet_at(ch: Any, migration: int) -> bool:
        return migration != registration_tiers.LIVE_TIER_MIGRATION

    monkeypatch.setattr(registration_tiers.machines, "fleet_at", fleet_at)
    e = await _refusal(handlers.handle_add(_first(tier="staging")))
    assert isinstance(e, OverloadedError) and e.extra["reason"] == "rollout_incomplete"
    assert store.connects == [] and store.rows == []
    store.seed(tier="production", tier_override=stored_override())
    await handlers.handle_add(_add(objects=["db.events"]))
    head = store.newest("acme", "team", "events")
    assert head is not None and head["version"] == 2
    assert (head["tier"], head["tier_override"]) == ("production", stored_override())


async def test_an_untiered_add_waits_for_no_tier_migration(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    gates: list[int] = []

    async def fleet_at(ch: Any, migration: int) -> bool:
        gates.append(migration)
        return migration != registration_tiers.LIVE_TIER_MIGRATION

    monkeypatch.setattr(registration_tiers.machines, "fleet_at", fleet_at)
    out = await handlers.handle_add(_first())
    assert registration_tiers.LIVE_TIER_MIGRATION not in gates
    assert out.tier is None and out.tier_check is not None
    assert out.tier_check.state == "unchecked"
    [row] = store.rows
    assert (row["tier"], row["tier_override"]) == ("", "")
    assert handlers.audit_subject(_first(), out.model_dump()).keys().isdisjoint({"tier"})


async def test_a_readd_that_clears_the_tier_is_audited_on_a_deployment_with_none(
    store: Store,
) -> None:
    """Fails when an add that drops a stored tier and its override leaves no trace in the
    audit row because the deployment checks no tier, or when an add that changes neither
    records one."""
    store.seed(tier="production", tier_override=stored_override())
    cleared = _add(tier="")
    out = await handlers.handle_add(cleared)
    subject = handlers.audit_subject(cleared, out.model_dump())
    assert subject["tier"] == {"before": "production", "after": ""}
    assert subject["tier_check"] == "unchecked" and "tier_override" not in subject
    again = _add(tier="")
    out = await handlers.handle_add(again)
    assert handlers.audit_subject(again, out.model_dump()).keys().isdisjoint({"tier"})


async def test_a_removed_source_keeps_no_override_reason(store: Store, staging: None) -> None:
    """Fails when the row a remove writes keeps the override, whose reason is an admin's
    own words, past the source it was given for: only a namespace erasure deletes the
    rows."""
    store.seed(tier="production", tier_override=stored_override())
    await handlers.handle_remove(
        LiveSourceRemoveInput(org="acme", namespace="team", name="events", apply=True)
    )
    head = store.newest("acme", "team", "events")
    assert head is not None and head["deleted"] == 1
    assert (head["tier"], head["tier_override"], head["credential_enc"]) == ("production", "", "")


async def test_every_other_writer_keeps_the_tier_and_its_override(
    store: Store, staging: None, ch: SpecCH, golden: Golden
) -> None:
    """Fails when a spec set, an approval, a rotate or a check writes the row without the
    tier or the override a namespace admin recorded, which would hold a source that
    serves."""
    store.seed(check_items=_PASSED, tier="production", tier_override=stored_override())
    steps = {
        "set_spec": lambda: handlers.handle_set_spec(_set()),
        "approve": lambda: handlers.handle_approve(_approve()),
        "rotate": lambda: handlers.handle_rotate(_rotate(credential="fresh")),
        "check": lambda: handlers.handle_check(
            LiveSourceCheckInput(org="acme", namespace="team", name="events")
        ),
    }
    for step, write in steps.items():
        written = len(store.rows)
        await write()
        head = store.newest("acme", "team", "events")
        assert len(store.rows) > written and head is not None, step
        assert (head["tier"], head["tier_override"]) == ("production", stored_override()), step


async def test_an_override_stays_while_the_deployment_sets_no_tier(store: Store) -> None:
    """Fails when a re-add on a deployment that checks no tier drops the override of the
    tier the source still has, which would hold it once the deployment sets its tier
    again."""
    store.seed(tier="production", tier_override=stored_override())
    await handlers.handle_add(_add(objects=["db.events"], tier="production"))
    head = store.newest("acme", "team", "events")
    assert head is not None and head["tier_override"] == stored_override()


# The list.


async def test_the_list_shows_each_tier_and_the_reason_to_admins_alone(
    store: Store, staging: None
) -> None:
    store.seed(tier="production", tier_override=stored_override())
    store.seed(source_name="other", source_id="src-2", tier="development")
    store.seed(source_name="plain", source_id="src-3")
    rows = {r.name: r for r in (await handlers.handle_list(_list())).sources}
    assert {name: (r.tier, r.tier_check and r.tier_check.state) for name, r in rows.items()} == {
        "events": ("production", "override"),
        "other": ("development", "mismatch"),
        "plain": (None, "inherited"),
    }
    events = rows["events"].tier_check
    assert events is not None and events.override is not None
    assert events.override.reason == "a read-only replica"
    reader = handlers.view(SourceRow.of(store.heads("acme", "team")[0]), admin=False)
    assert reader.tier_check is not None and reader.tier_check.override is not None
    assert reader.tier_check.override.reason is None


async def test_a_row_with_no_tier_on_a_deployment_with_none_carries_neither_key(
    store: Store,
) -> None:
    store.seed()
    [row] = (await handlers.handle_list(_list())).sources
    dumped = row.model_dump()
    assert "tier" not in dumped and "tier_check" not in dumped
    assert "tier" not in LiveSourceRow.model_validate(dumped).model_dump()


def _list() -> LiveSourceListInput:
    return LiveSourceListInput(org="acme", namespace="team")
