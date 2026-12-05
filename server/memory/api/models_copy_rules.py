"""Wire models for a namespace's copy rules: `memory.copy_rule.set`, `list`, `delete`
and `run`. Handlers are in server/memory/app/copy_rules.py."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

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
    # What the rule selects: every condition given must hold, and one of `memory_type`,
    # `key_prefix`, `tags_all`, `tags_any`, `pinned` or `verified` is given;
    # `updated_within_days` and `agent` only narrow it.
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
    # The namespace's live rules ordered by `rule_id`, or the one named; empty when the
    # namespace holds none.
    rules: list[CopyRule] = Field(default_factory=list)


class MemoryCopyRuleDeleteInput(BaseModel):
    """Delete a copy rule. No memory is deleted."""

    org: str
    namespace: str
    # The rule to delete; an id the namespace never held answers 404.
    rule_id: str


class MemoryCopyRuleDeleteOutput(BaseModel):
    # The id the call named.
    rule_id: str
    # False when the rule was deleted already.
    deleted: bool


class CopyRuleRow(BaseModel):
    # The source memory's key.
    memory_key: str
    # The agent label the source memory is filed under.
    agent: str
    # The session the source memory is filed under; `-` for none.
    session_id: str
    # The source memory's id in the source namespace.
    memory_id: str
    # The source memory's content hash; blank for a memory graded `high`.
    content_sha256: str
    # `would_apply`: a run would propose the memory; `noop`: the destination holds this
    # memory's copy and a run leaves it as it is; `refused`: a run does not copy it.
    status: Literal["would_apply", "noop", "refused"]
    # Why the memory is `noop` (`pending`, `diverged`) or `refused` (`collision`,
    # `removed`, `rejected`, `pending_review`, `not_served`, `sensitive`, `redacted`,
    # `type_not_copied`, `is_a_copy`); blank for `would_apply`.
    reason: str = ""
    # The id of this memory's copy in the destination, a deleted one included; blank
    # when the destination holds none.
    target_memory_id: str = ""


class MemoryCopyRuleRunInput(BaseModel):
    """Preview what a copy rule would propose, memory by memory; nothing is written."""

    org: str
    # The destination: the namespace that keeps the rule.
    namespace: str
    # The rule to evaluate; an id the namespace does not hold, or a deleted rule,
    # answers 404.
    rule_id: str
    # The most rows in the answer, 1 to 1000, default 100; the counts cover every
    # memory evaluated, whatever the limit.
    limit: int = Field(default=100, ge=1, le=1000)


class MemoryCopyRuleRunOutput(BaseModel):
    # The rule evaluated.
    rule_id: str
    # The revision of the rule's conditions that was evaluated.
    revision: int
    # The namespace the rule reads.
    from_namespace: str
    # The sha256 of the stored conditions that were evaluated.
    conditions_sha256: str
    # Source memories the conditions select that the caller reads, at most 1000; the
    # four counts below add up to it.
    matched: int
    # Memories a run would propose.
    would_apply: int
    # Memories whose copy the destination holds and a run leaves as it is.
    noop: int
    # Memories a run does not copy.
    refused: int
    # Memories whose copy the destination already holds with the same content, in any
    # status but `proposed` or `rejected`; counted here and left out of `rows`.
    already_copied: int
    # True when more than 1000 memories matched: the first 1000 by key, agent and
    # session were evaluated.
    truncated: bool
    # How many memories each `reason` names.
    reasons: dict[str, int] = Field(default_factory=dict)
    # The evaluated memories that are not already copied, ordered by key, agent and
    # session, at most `limit`.
    rows: list[CopyRuleRow] = Field(default_factory=list)
