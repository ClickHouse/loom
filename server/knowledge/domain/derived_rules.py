"""Derived relation rules (docs/architecture/links.md#derived-rules): a relation computed at
read from a path of stored relations, with a facet of the linked items to return.

A rule is a relation_verb entry whose `derived_json` holds its path and facet
(`namespace.register_ontology` with `derived`). Each step names a stored relation and the
way it is followed; a path ends at its last step, or before any of the optional steps
that may close it (`end_steps`). Nothing a rule derives is stored: `server/knowledge/app/
links_derived.py` walks it on each read. Pure.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

from server.core.errors import ValidationError
from server.identity.domain.relations import RelationIndex, fold

# schemas/migrations/383_namespace_ontology_derived.sql: a rule is stored only once every
# live replica runs it.
DERIVED_RULES_MIGRATION: Final = 383

Direction = Literal["out", "in"]
_FLIP: Final[dict[Direction, Direction]] = {"out": "in", "in": "out"}
_STEP_KEYS: Final = frozenset({"relation", "direction", "optional"})
_RULE_KEYS: Final = frozenset({"path", "project"})

_TEXT: Final = {
    "derived_path_too_long": (
        "Not registered: the path has {n} steps; knowledge_derived_rule_max_path allows {max}."
    ),
    "first_step_optional": "Not registered: the first step of a path cannot be optional.",
    "optional_before_required": (
        "Not registered: derived.path[{i}] is optional but a required step follows it; "
        "only the last steps of a path can be optional."
    ),
    "unknown_relation": (
        "Not registered: derived.path[{i}].relation names no accepted relation in this "
        "namespace: {spelling}."
    ),
    "derived_of_derived": (
        "Not registered: derived.path[{i}].relation names the derived rule {name}; a path "
        "uses stored relations only."
    ),
}


@dataclass(frozen=True, slots=True)
class Step:
    """One step of a path: a relation followed out from the current item or in to it."""

    relation: str
    direction: Direction
    optional: bool = False


@dataclass(frozen=True, slots=True)
class DerivedRule:
    name: str
    path: tuple[Step, ...]
    # a facet field of the linked items; '' for none
    project: str = ""


def parse(
    name: str, steps: Sequence[Step], project: str, relations: RelationIndex, *, max_path: int
) -> DerivedRule:
    """The rule `name` stores for `steps` as sent, each relation by any spelling, over
    `relations`, the namespace's other relations and the seed. Refused, first match: a
    path past `max_path`, an optional first step, an optional step a required one follows
    (it would change nothing: a path ends only before its optional last steps), then per
    step a spelling that names no accepted relation and one that names a derived rule. An
    inverse spelling stores its relation with the direction flipped."""
    if len(steps) > max_path:
        text = _TEXT["derived_path_too_long"].format(n=len(steps), max=max_path)
        raise ValidationError(text, reason="derived_path_too_long", field="derived.path")
    if steps[0].optional:
        raise ValidationError(
            _TEXT["first_step_optional"],
            reason="first_step_optional",
            field="derived.path[0].optional",
        )
    if (i := _optional_before_required(steps)) is not None:
        raise ValidationError(
            _TEXT["optional_before_required"].format(i=i),
            reason="optional_before_required",
            field=f"derived.path[{i}].optional",
        )
    path: list[Step] = []
    for i, step in enumerate(steps):
        at = f"derived.path[{i}].relation"
        hit = relations.spellings.get(fold(step.relation))
        definition = relations.get(hit[0]) if hit is not None else None
        if hit is None or definition is None or definition.status != "accepted":
            text = _TEXT["unknown_relation"].format(i=i, spelling=step.relation)
            raise ValidationError(text, reason="unknown_relation", field=at)
        if definition.derived:
            text = _TEXT["derived_of_derived"].format(i=i, name=definition.name)
            raise ValidationError(text, reason="derived_of_derived", field=at)
        direction = _FLIP[step.direction] if hit[1] else step.direction
        path.append(Step(definition.name, direction, step.optional))
    return DerivedRule(name, tuple(path), project)


def _optional_before_required(steps: Sequence[Step]) -> int | None:
    """The first optional step a required one follows; None when only the last steps
    are optional."""
    tail = len(steps)
    while tail and steps[tail - 1].optional:
        tail -= 1
    return next((i for i in range(tail) if steps[i].optional), None)


def end_steps(rule: DerivedRule) -> frozenset[int]:
    """The step indices a path may end at: the last, and each one every step after which
    is optional. `[a, b?]` ends at 0 and 1; `[a, b]` at 1 alone."""
    ends = {len(rule.path) - 1}
    for i in range(len(rule.path) - 2, -1, -1):
        if not rule.path[i + 1].optional:
            break
        ends.add(i)
    return frozenset(ends)


def to_json(rule: DerivedRule) -> str:
    """The stored `derived_json` of a rule: its path and facet, keys sorted."""
    return json.dumps(
        {
            "path": [
                {"relation": s.relation, "direction": s.direction, "optional": s.optional}
                for s in rule.path
            ],
            "project": rule.project,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def from_json(name: str, raw: str) -> DerivedRule | None:
    """The rule `name` stores as `raw`; None for a value this build cannot read, such as
    a later build's format, so it is never walked as some other rule."""
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(doc, dict) or set(doc) != _RULE_KEYS:
        return None
    steps, project = doc["path"], doc["project"]
    if not isinstance(steps, list) or not steps or not isinstance(project, str):
        return None
    path: list[Step] = []
    for raw_step in steps:
        if (step := _step(raw_step)) is None:
            return None
        path.append(step)
    return DerivedRule(name, tuple(path), project)


def _step(raw: Any) -> Step | None:
    if not isinstance(raw, dict) or set(raw) != _STEP_KEYS:
        return None
    relation, direction, optional = raw["relation"], raw["direction"], raw["optional"]
    if not (isinstance(relation, str) and relation and isinstance(optional, bool)):
        return None
    if direction not in _FLIP:
        return None
    return Step(relation, direction, optional)
