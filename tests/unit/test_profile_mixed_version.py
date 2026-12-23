"""Builds that run different profile kinds serve side by side: neither undoes what the
other wrote. A defect these fail on: a derive with fewer contributors that tombstones the
rows of the ones it lacks, or rewrites records it cannot bring current; an apply that
drops the rows or profile keys of kinds it does not run; a profile key this build does
not know stored half; and a body of one key that clears another."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel, create_model
from pydantic import ValidationError as PydanticValidationError

from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import item_links_write, source_profile
from server.knowledge.app.item_links_write import on_wave
from server.knowledge.domain import source_profile as profiles
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.store import source_rules
from server.transport import arg_check
from tests.unit.source_profile_world import AT, SOURCE, ProfileWorld
from tests.unit.source_profile_world import profile_world as profile_world  # the fixture
from tests.unit.test_item_links_write import NS, Store, doc, stored
from tests.unit.test_item_links_write import links as links  # the fixture

CHANGE = "https://code.example.com/acme/app/changes/9"
FIXED_BY = {"id": "fixed_by", "field": "fixed_by", "relation": "fixed_by"}
OWN = {"id": "own", "rule": "fixed_by"}


async def test_n_minus_1_derive_over_n_rows_writes_zero_rows(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = SourceProfile.model_validate({"links": [FIXED_BY]})
    links.registered[(NS, "docs")] = SOURCE.source_id
    links.profiles = [
        {"namespace": NS, "source_name": "docs", "source_id": SOURCE.source_id}
        | {"kind": k, "rule_id": i, "value": json.dumps(v)}
        for k, i, v in profiles.encode(p, 1, extra={})
    ]
    row = doc("https://tracker.example.com/acme/41", content=f"see {CHANGE}/x")
    row = row.model_copy(update={"metadata": json.dumps({"fixed_by": CHANGE})})
    await on_wave([stored(row)])
    assert {k[0] for k in links.live(row.source_uri)} == {"field:fixed_by", "stated:text"}
    registered = item_links_write._CONTRIBUTORS
    mark = links.mark()
    monkeypatch.setattr(item_links_write, "_CONTRIBUTORS", ())
    assert item_links_write.owned_classes() == () and item_links_write.derive_classes() == ()
    await on_wave([stored(row)])
    assert links.since(mark) == []
    monkeypatch.setattr(item_links_write, "_CONTRIBUTORS", registered)
    await on_wave([stored(row)])
    assert links.since(mark) == []


async def test_apply_keeps_rows_of_kinds_it_does_not_run(profile_world: ProfileWorld) -> None:
    profile_world.store(
        SourceProfile.model_validate({"links": [FIXED_BY]}), 1, {"facets": [{"field": "x"}]}
    )
    later = source_rules.profile_row(
        SOURCE, "facet", "p_facet_a", {"id": "a"}, created_by="x", created_at=AT, version=1
    )
    profile_world.rows.append(later)
    answer = await source_profile.apply(
        SOURCE, SourceProfile.model_validate({"person_edges": True})
    )
    assert answer.changed and answer.profile_version == 2
    values = profile_world.values()
    assert values["p_profile"]["facets"] == [{"field": "x"}]
    assert values["p_profile"]["person_edges"] is True and values["p_profile"]["links"] == [
        FIXED_BY
        | {
            "to": "address",
            "template": "{value}",
            "entity_kind": None,
            "reverse": False,
            "attributes": {},
        }
    ]
    assert values["p_facet_a"] == {"id": "a"}


def test_unknown_profile_field_is_refused_with_nothing_written() -> None:
    with pytest.raises(PydanticValidationError) as e:
        KnowledgeSourceUpdateInput.model_validate(
            {"org": "acme", "namespace": NS, "name": "tickets", "profile": {"facets": []}}
        )
    (error,) = e.value.errors()
    assert (error["type"], error["loc"]) == ("extra_forbidden", ("profile", "facets"))


def _older(name: str, model: type[BaseModel], *dropped: str) -> Any:
    """The op `name` as a build whose `model` predates the fields `dropped` reads it."""
    fields: Any = {f: (i.annotation, i) for f, i in model.model_fields.items() if f not in dropped}
    older = create_model(f"Older{model.__name__}", __config__=model.model_config, **fields)
    return SimpleNamespace(name=name, read_only=False, input_model=older)


def test_a_build_before_profiles_writes_nothing_a_profile_call_asks() -> None:
    """A dry run is refused before any handler; an apply reaches the update handler as a
    call that names no change, which it refuses; an add stores the source and names
    `profile` as not applied."""
    update = _older("knowledge.source.update", KnowledgeSourceUpdateInput, "profile", "dry_run")
    add = _older("knowledge.source.add", KnowledgeSourceAddInput, "profile")
    body = {"org": "acme", "namespace": NS, "name": "tickets", "profile": {"links": [FIXED_BY]}}
    dry = arg_check.refusal(update, arg_check.ignored_block(update, {**body, "dry_run": True}))
    assert dry is not None and dry["code"] == "UNKNOWN_ARGUMENT"
    assert dry["ignored_args"] == ["dry_run", "profile"]
    applied = arg_check.ignored_block(update, body)
    assert applied == {"ignored_args": ["profile"]} and arg_check.refusal(update, applied) is None
    added = arg_check.ignored_block(add, {**body, "kind": "gdrive"})
    assert added == {"ignored_args": ["profile"]} and arg_check.refusal(add, added) is None


async def test_links_only_body_keeps_trust(profile_world: ProfileWorld) -> None:
    profile_world.store(SourceProfile.model_validate({"links": [FIXED_BY], "trust": [OWN]}), 1)
    rule = {**FIXED_BY, "id": "fixes", "relation": "fixes", "reverse": True}
    sent: dict[str, Any] = {"links": [rule]}
    await source_profile.apply(SOURCE, SourceProfile.model_validate(sent))
    values = profile_world.values()
    assert [r["id"] for r in values["p_profile"]["links"]] == ["fixes"]
    assert values["p_trust_own"] == {
        **OWN,
        "field": None,
        "container": None,
        "author": None,
        "position": 0,
    }
    (rows,) = profile_world.inserts
    assert sorted(r["rule_id"] for r in rows) == ["p_profile", "p_trust_own"]


TICKET = {
    "id": "ticket_refs",
    "pattern": r"\b(?P<project>[A-Z]{2,5})-(?P<number>[0-9]{1,6})\b",
    "address": {"template": "https://tracker.example.com/{project}/{number}", "context": "none"},
    "output": [{"type": "link", "relation": "references"}],
}
CONTAINER = {
    "pattern": r"^https://tracker\.example\.com/(?P<project>[A-Z]+)/(?P<number>[0-9]+)$",
    "prefix": "https://tracker.example.com/{project}/",
}


async def test_a_body_without_extractors_keeps_them_and_an_empty_list_clears_them(
    profile_world: ProfileWorld,
) -> None:
    """A body a build before extractors sends names only the keys it knows: the stored
    extractors and container rule stay. `extractors: []` removes every reference row and
    `container: null` the container rule."""
    profile_world.store(
        SourceProfile.model_validate(
            {"links": [FIXED_BY], "extractors": [TICKET], "container": CONTAINER}
        ),
        1,
    )
    await source_profile.apply(SOURCE, SourceProfile.model_validate({"links": [], "trust": []}))
    values = profile_world.values()
    assert values["p_reference_ticket_refs"]["position"] == 0
    assert values["p_profile"]["container"] == CONTAINER and values["p_profile"]["links"] == []
    await source_profile.apply(SOURCE, SourceProfile.model_validate({"extractors": []}))
    values = profile_world.values()
    assert "p_reference_ticket_refs" not in values
    assert values["p_profile"]["container"] == CONTAINER
    await source_profile.apply(SOURCE, SourceProfile.model_validate({"container": None}))
    assert profile_world.values()["p_profile"]["container"] is None
