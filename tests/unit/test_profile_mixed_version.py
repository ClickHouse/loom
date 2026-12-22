"""Builds that run different profile kinds serve side by side: neither undoes what the
other wrote. A defect these fail on: a derive with fewer contributors that tombstones the
rows of the ones it lacks, or rewrites records it cannot bring current; an apply that
drops the rows or profile keys of kinds it does not run; a profile key this build does
not know stored half; and a body of one key that clears another."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
from server.knowledge.app import item_links_write, source_profile
from server.knowledge.app.item_links_write import on_wave
from server.knowledge.domain import source_profile as profiles
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.store import source_rules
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
    links.profiles = [
        {"namespace": NS, "source_name": "docs", "kind": k, "rule_id": i, "value": json.dumps(v)}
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
        SourceProfile.model_validate({"links": [FIXED_BY]}), 1, {"extractors": [{"default": "x"}]}
    )
    later = source_rules.profile_row(
        SOURCE, "reference", "p_reference_a", {"id": "a"}, created_by="x", created_at=AT, version=1
    )
    profile_world.rows.append(later)
    answer = await source_profile.apply(
        SOURCE, SourceProfile.model_validate({"person_edges": True})
    )
    assert answer.changed and answer.profile_version == 2
    values = profile_world.values()
    assert values["p_profile"]["extractors"] == [{"default": "x"}]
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
    assert values["p_reference_a"] == {"id": "a"}


def test_unknown_profile_field_is_refused_with_nothing_written() -> None:
    with pytest.raises(PydanticValidationError) as e:
        KnowledgeSourceUpdateInput.model_validate(
            {"org": "acme", "namespace": NS, "name": "tickets", "profile": {"extractors": []}}
        )
    (error,) = e.value.errors()
    assert (error["type"], error["loc"]) == ("extra_forbidden", ("profile", "extractors"))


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
