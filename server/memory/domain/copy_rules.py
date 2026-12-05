"""What a copy rule selects, and how a stored rule's conditions are read.

A copy rule belongs to the namespace it writes into and names a source namespace of
the same org. Its conditions are typed and all of them must hold. A condition this
build does not know makes the rule unreadable, never wider: reading it as the
conditions that remain would select more than its owner saved.
"""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

# A rule's id names it in the audit subject and on a command line.
# not a setting: an id stored under one pattern must stay addressable under the next
RULE_ID_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}$"
# Live rules a namespace holds, at most: one list answer reads them all.
# not a setting: a namespace is fed by a handful of rules; a higher ceiling tunes nothing
MAX_RULES = 100
# Types whose rows are not copied one by one: a profile is one person's, and a
# definition is published through its own review.
_UNCOPIED_TYPES = frozenset({"profile", "definition"})

_Text = Annotated[str, Field(min_length=1, max_length=256)]


class CopyRuleConditions(BaseModel):
    """Predicates over the source namespace's live memories; every one given must hold.

    `memory_type`, `key_prefix`, `tags_all` and `tags_any` select as the same fields of
    a `memory.apply` filter do. `pinned` and `verified` select rows that are pinned or
    verified. `updated_within_days` and `agent` only narrow: a rule needs one of the
    other six, so it never selects a whole namespace or everything one agent wrote.
    """

    model_config = ConfigDict(extra="forbid")

    # Memories of this type; `profile` and `definition` are refused.
    memory_type: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    # Memories whose key starts with this prefix, at most 256 characters.
    key_prefix: _Text | None = None
    # Memories carrying every tag listed, at most 50 tags.
    tags_all: list[_Text] = Field(default_factory=list, max_length=50)
    # Memories carrying at least one tag listed, at most 50 tags.
    tags_any: list[_Text] = Field(default_factory=list, max_length=50)
    # Pinned memories; true is the only value.
    pinned: Literal[True] | None = None
    # Verified memories; true is the only value.
    verified: Literal[True] | None = None
    # Memories updated within this many days, 1 to 3650; it only narrows a rule.
    updated_within_days: int | None = Field(default=None, ge=1, le=3650)
    # Memories one agent label of the source namespace wrote; it only narrows a rule.
    agent: _Text | None = None

    @model_validator(mode="after")
    def _selects(self) -> CopyRuleConditions:
        if self.memory_type in _UNCOPIED_TYPES:
            raise ValueError(f"a copy rule does not select memory_type {self.memory_type!r}")
        if not (
            self.memory_type
            or self.key_prefix
            or self.tags_all
            or self.tags_any
            or self.pinned
            or self.verified
        ):
            raise ValueError(
                "conditions need one of memory_type, key_prefix, tags_all, tags_any, "
                "pinned or verified"
            )
        return self


def canonical(conditions: CopyRuleConditions) -> str:
    """The conditions as stored: set fields only, tags sorted without repeats, keys in
    order. Two bodies that select the same rows store the same text, so a revision
    number names one selection."""
    body = conditions.model_dump(exclude_none=True)
    for field in ("tags_all", "tags_any"):
        tags = sorted(set(body.pop(field)))
        if tags:
            body[field] = tags
    return json.dumps(body, sort_keys=True, separators=(",", ":"))


def stored_conditions(text: str) -> tuple[dict[str, Any], bool]:
    """A stored rule's conditions and whether this build can evaluate them. Text that
    is not a JSON object reads as no conditions, unreadable."""
    try:
        body = json.loads(text)
    except ValueError:
        return {}, False
    if not isinstance(body, dict):
        return {}, False
    try:
        CopyRuleConditions.model_validate(body)
    except ValidationError:
        return body, False
    return body, True
