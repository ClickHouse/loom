"""What a copy rule selects, and how a stored rule's conditions are read.

A copy rule belongs to the namespace it writes into and names a source namespace of
the same org. Its conditions are typed and all of them must hold. A condition this
build does not know makes the rule unreadable, never wider: reading it as the
conditions that remain would select more than its owner saved.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from server.core.datetimes import to_naive_utc_second
from server.memory.domain import trust

# A rule's id names it in the audit subject and on a command line.
# not a setting: an id stored under one pattern must stay addressable under the next
RULE_ID_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}$"
# Live rules a namespace holds, at most: one list answer reads them all.
# not a setting: a namespace is fed by a handful of rules; a higher ceiling tunes nothing
MAX_RULES = 100
# Source memories one evaluation judges, at most; the answer says when more matched.
# An evaluation is one bounded read of the source, and a higher bound makes every call
# read more.
# not a setting: a rule that selects more is narrowed by its owner
MAX_CANDIDATES = 1000
# Undecided proposals one rule holds in its destination, at most: a run writes up to
# the room left and defers the rest, so the review queue a rule feeds stays one a
# person can read, and a run stays inside its latency budget.
# not a setting: the owner narrows a rule that proposes more than its reviewers decide
MAX_PENDING = 25
# Copies whose source stopped matching that one answer lists; all of them are counted.
# not a setting: the list is a sample for the reader, the count is exact
STOPPED_LISTED = 100
# Types whose rows are not copied one by one: a profile is one person's, and a
# definition is published through its own review.
UNCOPIED_TYPES = frozenset({"profile", "definition"})

# The event type of the audit row a preview or a run of a rule leaves in the
# destination namespace.
RUN_EVENT = "memory.copy_rule.run"
# The fields of that row's subject that record a write into the destination, and who
# and what made the run: every reader of the destination reads them.
RUN_SUBJECT_KEPT = (
    "rule_id",
    "revision",
    "conditions_sha256",
    "from_namespace",
    "dry_run",
    "applied",
    "failed",
    "pending",
    "applied_rows",
    "trigger",
    "executed_as",
    "authorized_by",
)
# The fields that count the source namespace's memories: read only by a caller who
# reads the source.
RUN_SUBJECT_WITHHELD = (
    "matched",
    "would_apply",
    "noop",
    "refused",
    "already_copied",
    "truncated",
    "reasons",
)


def scoped_run_subject(subject: Mapping[str, Any]) -> dict[str, Any]:
    """A run's audit subject for a caller who does not read the rule's source: the kept
    fields it holds, as stored, and the mark that the source counts are withheld. A
    field in neither tuple is dropped, so one a later change adds is withheld until it
    is classed."""
    kept = {name: subject[name] for name in RUN_SUBJECT_KEPT if name in subject}
    return {**kept, "source_counts": "withheld"}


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
        if self.memory_type in UNCOPIED_TYPES:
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


def schedule_live(row: Mapping[str, Any]) -> bool:
    """Whether the stored rule `row` may run unattended: it holds a schedule its owner
    consented to at the revision the rule is at, and the rule is enabled and not
    deleted. A row with hours and no consent time holds no schedule."""
    return (
        int(row["schedule_hours"]) > 0
        and int(row["schedule_revision"]) == int(row["revision"])
        and row["schedule_consented_at"] is not None
        and bool(row["enabled"])
        and row["tombstoned_at"] is None
    )


def updated_since(conditions: CopyRuleConditions, now: datetime) -> datetime | None:
    """The oldest `updated_at` that `updated_within_days` selects, to the second as the
    column holds it; None when the rule does not state the condition. `now` is naive
    UTC."""
    if conditions.updated_within_days is None:
        return None
    return to_naive_utc_second(now) - timedelta(days=conditions.updated_within_days)


def verified_by_another(row: Any) -> bool:
    """Whether a person other than the row's writer attested the row's current content:
    the one signal a writer cannot produce alone. A service account's attestation, the
    writer's own and one bound to an earlier hash do not count."""
    by = row.verified_by or ""
    return (
        trust.attests(by, row.verified_sha256, row.content_sha256)
        and by.startswith(trust.HUMAN_PREFIX)
        and by != (row.actor or "")
    )


def matches(conditions: CopyRuleConditions, row: Any, now: datetime) -> bool:
    """Whether `row` meets every condition stated, as
    `server.memory.store.copy_rules.conditions_where` selects it in ClickHouse. `now`
    is naive UTC."""
    c = conditions
    tags = set(row.tags or [])
    since = updated_since(c, now)
    return (
        (c.memory_type is None or row.memory_type == c.memory_type)
        and (c.key_prefix is None or row.memory_key.startswith(c.key_prefix))
        and set(c.tags_all) <= tags
        and (not c.tags_any or bool(tags & set(c.tags_any)))
        and (not c.pinned or bool(row.pinned))
        and (not c.verified or verified_by_another(row))
        and (since is None or to_naive_utc_second(row.updated_at) >= since)
        and (c.agent is None or row.agent == c.agent)
    )
