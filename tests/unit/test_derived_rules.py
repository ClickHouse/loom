"""A derived rule's pure rules: the registration refusals in order, inverse spellings,
where a path may end (only its last steps optional), and the stored form."""

from __future__ import annotations

import pytest

from server.core.errors import ValidationError
from server.identity.domain.relations import RelationDef, index
from server.knowledge.domain import derived_rules
from server.knowledge.domain.derived_rules import DerivedRule, Step, end_steps, parse

_RULE = derived_rules.to_json(DerivedRule("affects", (Step("fixes", "out"),)))
IX = index(
    [
        RelationDef("fixes", inverse="fixed_by", direction=("item:change", "item:issue")),
        RelationDef("deploys", direction=("item:change", "item:service")),
        RelationDef("closes", status="tombstoned"),
        RelationDef("shuts", status="pending", direction=("item", "item")),
        RelationDef("affects", derived=_RULE),
    ]
)


def _parse(*steps: Step, project: str = "", max_path: int = 3) -> DerivedRule:
    return parse("reaches", steps, project, IX, max_path=max_path)


def _refused(*steps: Step, max_path: int = 3) -> tuple[str, str, str]:
    with pytest.raises(ValidationError) as refused:
        _parse(*steps, max_path=max_path)
    return refused.value.extra["reason"], refused.value.extra["field"], refused.value.message


def test_a_path_is_stored_by_relation_name_with_each_direction() -> None:
    rule = _parse(Step("Fixes", "out"), Step("deploys", "in", optional=True), project="team")
    assert rule == DerivedRule(
        "reaches", (Step("fixes", "out"), Step("deploys", "in", optional=True)), "team"
    )


def test_an_inverse_spelling_flips_the_direction() -> None:
    assert _parse(Step("fixed_by", "out")).path == (Step("fixes", "in"),)
    assert _parse(Step("Fixed by", "in")).path == (Step("fixes", "out"),)


def test_a_path_past_the_setting_is_refused_before_any_step_is_read() -> None:
    four = [Step("frobs", "out")] * 4
    assert _refused(*four) == (
        "derived_path_too_long",
        "derived.path",
        "Not registered: the path has 4 steps; knowledge_derived_rule_max_path allows 3.",
    )
    steps = [Step("fixes", "out"), Step("fixes", "in"), Step("fixes", "out"), Step("fixes", "in")]
    assert len(_parse(*steps, max_path=4).path) == 4


def test_an_optional_first_step_is_refused() -> None:
    reason, field, message = _refused(Step("frobs", "out", optional=True))
    assert (reason, field) == ("first_step_optional", "derived.path[0].optional")
    assert message == "Not registered: the first step of a path cannot be optional."


def test_an_optional_step_a_required_one_follows_is_refused_before_its_relations() -> None:
    # `[a, b?, c]` could end only after c: the optional b would change nothing.
    steps = (Step("fixes", "out"), Step("frobs", "out", True), Step("deploys", "out"))
    assert _refused(*steps) == (
        "optional_before_required",
        "derived.path[1].optional",
        "Not registered: derived.path[1] is optional but a required step follows it; only "
        "the last steps of a path can be optional.",
    )
    tail = (Step("fixes", "out"), Step("deploys", "out", True), Step("fixes", "in", True))
    assert _parse(*tail).path == tail


@pytest.mark.parametrize("relation", ["frobs", "closes", "shuts"])
def test_a_step_naming_no_accepted_relation_is_refused(relation: str) -> None:
    assert _refused(Step("fixes", "out"), Step(relation, "out")) == (
        "unknown_relation",
        "derived.path[1].relation",
        "Not registered: derived.path[1].relation names no accepted relation in this "
        f"namespace: {relation}.",
    )


def test_a_step_naming_a_derived_rule_is_refused() -> None:
    assert _refused(Step("Affects", "out")) == (
        "derived_of_derived",
        "derived.path[0].relation",
        "Not registered: derived.path[0].relation names the derived rule affects; a path "
        "uses stored relations only.",
    )


@pytest.mark.parametrize(
    ("optional", "ends"),
    [
        ((False,), {0}),
        ((False, True), {0, 1}),
        ((False, True, True), {0, 1, 2}),
        ((False, False), {1}),
        ((False, True, False), {2}),
        ((False, False, True), {1, 2}),
    ],
)
def test_a_path_ends_at_its_last_step_or_before_its_optional_tail(
    optional: tuple[bool, ...], ends: set[int]
) -> None:
    rule = DerivedRule("r", tuple(Step("fixes", "out", o) for o in optional))
    assert end_steps(rule) == ends


def test_the_stored_form_round_trips_with_sorted_keys() -> None:
    rule = DerivedRule("reaches", (Step("fixes", "out"), Step("deploys", "in", True)), "team")
    raw = derived_rules.to_json(rule)
    assert raw == (
        '{"path":[{"direction":"out","optional":false,"relation":"fixes"},'
        '{"direction":"in","optional":true,"relation":"deploys"}],"project":"team"}'
    )
    assert derived_rules.from_json("reaches", raw) == rule


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not json",
        "[]",
        '{"path":[]}',
        '{"path":[],"project":""}',
        '{"path":[{"relation":"fixes","direction":"out","optional":false}],"project":"","limit":3}',
        '{"path":[{"relation":"fixes","direction":"up","optional":false}],"project":""}',
        '{"path":[{"relation":"fixes","direction":"out"}],"project":""}',
        '{"path":[{"relation":"","direction":"out","optional":false}],"project":""}',
        '{"path":[{"relation":"fixes","direction":"out","optional":"no"}],"project":""}',
        '{"path":[{"relation":"fixes","direction":"out","optional":false}],"project":7}',
    ],
)
def test_a_stored_form_this_build_cannot_read_is_none(raw: str) -> None:
    assert derived_rules.from_json("reaches", raw) is None
