"""A facet rule's field class: checked against the deployment's classes and the
namespace's other declarations, written once every live replica masks, stored only when
set, and never a reason to derive an item again."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import field_access
from server.core import grant_cache
from server.core.errors import OverloadedError, ValidationError
from server.core.field_classes import Declaration
from server.knowledge.api.models_sources import KnowledgeSourceAddInput, KnowledgeSourceAddOutput
from server.knowledge.app import field_masking, source_profile, sources
from server.knowledge.domain import source_profile as profiles
from server.knowledge.domain.source_profile import SourceProfile
from tests.unit.source_profile_world import SOURCE, ProfileWorld
from tests.unit.source_profile_world import profile_world as profile_world  # the fixture

CUSTOMER: dict[str, Any] = {
    "id": "customer",
    "field": "customer",
    "type": "keyword",
    "rule": {"kind": "field", "path": "customer"},
}


def _profile(*facets: dict[str, Any]) -> SourceProfile:
    return SourceProfile.model_validate({"facets": list(facets)})


class _Gate:
    def __init__(self) -> None:
        self.rollout_checks = 0
        self.fleet_ready = True
        self.checked: list[tuple[list[Declaration], str]] = []
        self.changed: list[tuple[str, str]] = []


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> _Gate:
    g = _Gate()

    async def require_rollout() -> None:
        g.rollout_checks += 1
        if not g.fleet_ready:
            raise OverloadedError("not yet", retry_after_s=30, reason="rollout_incomplete")

    async def check_declarations(org: str, adding: Any, *, replacing: str) -> None:
        g.checked.append((list(adding), replacing))

    async def changed(org: str, subjects: Any = None, *, kind: str = "") -> None:
        g.changed.append((org, kind))

    monkeypatch.setattr(field_access, "require_rollout", require_rollout)
    monkeypatch.setattr(field_masking, "check_declarations", check_declarations)
    monkeypatch.setattr(grant_cache, "changed", changed)
    return g


def test_an_undefined_class_or_two_classes_for_one_field_are_refused() -> None:
    with pytest.raises(ValidationError) as undefined:
        source_profile.validate_facets(_profile({**CUSTOMER, "field_class": "payroll"}))
    assert undefined.value.extra["reason"] == "field_class_undefined"
    assert undefined.value.extra["field"] == "profile.facets"
    second = {**CUSTOMER, "id": "customer2", "field_class": "contact"}
    with pytest.raises(ValidationError) as conflict:
        source_profile.validate_facets(_profile({**CUSTOMER, "field_class": "customer_id"}, second))
    assert conflict.value.extra["reason"] == "field_class_conflict"
    assert conflict.value.extra["field"] == "profile.facets[1].field_class"
    assert conflict.value.extra["classes"] == ["contact", "customer_id"]


def test_a_class_is_stored_only_when_set_and_derives_no_item_again() -> None:
    plain, classed = _profile(CUSTOMER), _profile({**CUSTOMER, "field_class": "customer_id"})
    assert "field_class" not in plain.model_dump(mode="json")["facets"][0]
    ((_, _, stored),) = profiles.encode(classed, 1, extra={})[-1:]
    assert stored["field_class"] == "customer_id"
    assert profiles.digest(plain) != profiles.digest(classed)

    def facets_digest(p: SourceProfile) -> str:
        return profiles.class_digests(p, [profiles.FACETS_CLASS])[profiles.FACETS_CLASS]

    assert facets_digest(plain) == facets_digest(classed)


async def test_an_apply_that_adds_a_class_waits_for_the_fleet_and_checks_the_namespace(
    profile_world: ProfileWorld, gate: _Gate
) -> None:
    profile_world.store(_profile(CUSTOMER), 1)
    answer = await source_profile.apply(SOURCE, _profile({**CUSTOMER, "field_class": "contact"}))
    assert answer.changed and gate.rollout_checks == 1
    ((adding, replacing),) = gate.checked
    assert adding == [
        Declaration(SOURCE.namespace, "customer", "contact", f"facet:{SOURCE.name}/customer")
    ]
    assert replacing == f"facet:{SOURCE.name}/"
    assert gate.changed == [(SOURCE.org, grant_cache.FIELD_CLASSES)]
    assert profile_world.values()["p_facet_customer"]["field_class"] == "contact"


async def test_an_added_source_whose_profile_declares_a_class_moves_the_watermark(
    profile_world: ProfileWorld, gate: _Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`knowledge.source.add` stores its profile through an apply, which moves the
    watermark once it wrote the declaring rule; a dry run moves nothing."""

    async def add(input: KnowledgeSourceAddInput) -> KnowledgeSourceAddOutput:
        return KnowledgeSourceAddOutput(name=input.name, kind=input.kind, namespace=input.namespace)

    monkeypatch.setattr(sources, "_add", add)
    sent = {
        "org": SOURCE.org,
        "namespace": SOURCE.namespace,
        "name": SOURCE.name,
        "kind": SOURCE.kind,
        "profile": {"facets": [{**CUSTOMER, "field_class": "contact"}]},
    }
    await sources.handle_knowledge_source_add(
        KnowledgeSourceAddInput.model_validate(sent | {"dry_run": True})
    )
    assert gate.changed == []
    out = await sources.handle_knowledge_source_add(KnowledgeSourceAddInput.model_validate(sent))
    assert out.profile is not None and out.profile.changed
    assert gate.changed == [(SOURCE.org, grant_cache.FIELD_CLASSES)]
    assert profile_world.values()["p_facet_customer"]["field_class"] == "contact"


async def test_an_apply_that_only_removes_a_class_does_not_wait_and_says_so(
    profile_world: ProfileWorld, gate: _Gate
) -> None:
    profile_world.store(_profile({**CUSTOMER, "field_class": "contact"}), 1)
    gate.fleet_ready = False
    answer = await source_profile.apply(SOURCE, _profile(CUSTOMER))
    assert answer.changed and gate.rollout_checks == 0 and gate.checked == []
    assert gate.changed == [(SOURCE.org, grant_cache.FIELD_CLASSES)]


async def test_an_apply_with_no_class_change_moves_no_watermark(
    profile_world: ProfileWorld, gate: _Gate
) -> None:
    profile_world.store(_profile(CUSTOMER), 1)
    other = {**CUSTOMER, "id": "team", "field": "team"}
    assert (await source_profile.apply(SOURCE, _profile(CUSTOMER, other))).changed
    assert gate.rollout_checks == 0 and gate.changed == []


async def test_a_class_before_every_replica_masks_writes_nothing(
    profile_world: ProfileWorld, gate: _Gate
) -> None:
    profile_world.store(_profile(CUSTOMER), 1)
    gate.fleet_ready = False
    written = len(profile_world.inserts)
    with pytest.raises(OverloadedError):
        await source_profile.apply(SOURCE, _profile({**CUSTOMER, "field_class": "contact"}))
    assert len(profile_world.inserts) == written and profile_world.audits == []


async def test_a_class_removed_from_the_deployment_refuses_only_a_new_use(
    profile_world: ProfileWorld, gate: _Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "field_classes_custom", "billing")
    classed = {**CUSTOMER, "field_class": "billing"}
    profile_world.store(_profile(classed), 1)
    monkeypatch.setattr(settings, "field_classes_custom", "")
    other = {**CUSTOMER, "id": "team", "field": "team"}
    # An apply that leaves the stored rule's class as it is goes through.
    assert (await source_profile.apply(SOURCE, _profile(classed, other))).changed
    again = {**other, "id": "team2", "field": "owner", "field_class": "billing"}
    with pytest.raises(ValidationError) as refused:
        await source_profile.apply(SOURCE, _profile(classed, other, again))
    assert refused.value.extra["reason"] == "field_class_undefined"
