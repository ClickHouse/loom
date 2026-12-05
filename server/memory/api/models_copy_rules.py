"""Wire models for a namespace's copy rules: `memory.copy_rule.set`, `list` and
`delete`. Handlers are in server/memory/app/copy_rules.py."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from server.memory.domain.copy_rules import RULE_ID_PATTERN, CopyRuleConditions


class CopyRule(BaseModel):
    # The rule's id within its namespace.
    rule_id: str
    # The namespace of the same org the rule reads; fixed for the rule's life.
    from_namespace: str
    # The stored conditions, every one of which a copied memory meets.
    conditions: dict[str, Any]
    # False while the rule is paused.
    enabled: bool
    # Counted from 1; rises by one each time the conditions change, so a revision
    # number names one set of conditions for the life of the id.
    revision: int
    # The subject of the person who saved the rule.
    owner: str
    # When the rule was saved first, anew after a delete, and when it last changed (UTC).
    created_at: datetime
    updated_at: datetime
    # False when the stored conditions hold one this build does not know: the rule
    # is listed as stored and selects nothing here.
    readable: bool = True


class MemoryCopyRuleSetInput(BaseModel):
    """Save a copy rule in the namespace it writes into; a field left out stores its default."""

    org: str
    # The destination: the namespace that keeps the rule.
    namespace: str
    # Lowercase letters, digits, `_` and `-`, at most 64 characters, starting with a
    # letter or a digit.
    rule_id: str = Field(pattern=RULE_ID_PATTERN)
    # The namespace of the same org to read; the caller must be able to read it, and a
    # saved rule keeps it.
    from_namespace: str = Field(min_length=1)
    conditions: CopyRuleConditions
    # A rule is saved paused unless this is true.
    enabled: bool = False


class MemoryCopyRuleSetOutput(BaseModel):
    # The rule as stored after the call.
    rule: CopyRule
    # True when this call stored a new revision: a new rule, or changed conditions.
    revised: bool


class MemoryCopyRuleListInput(BaseModel):
    """List the namespace's copy rules by id, or the one named."""

    org: str
    namespace: str
    # Read this rule alone; an id the namespace does not hold answers an empty list.
    rule_id: str | None = None


class MemoryCopyRuleListOutput(BaseModel):
    rules: list[CopyRule] = Field(default_factory=list)


class MemoryCopyRuleDeleteInput(BaseModel):
    """Delete a copy rule. No memory is deleted."""

    org: str
    namespace: str
    rule_id: str


class MemoryCopyRuleDeleteOutput(BaseModel):
    rule_id: str
    # False when the rule was deleted already.
    deleted: bool
