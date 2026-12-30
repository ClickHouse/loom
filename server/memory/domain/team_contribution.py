"""Explicitly shared lessons. A topic alone never opts a memory into publication."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from server.memory.domain import lock, sensitivity, trust
from server.memory.domain.delete_marks import copy_rule_of
from server.memory.domain.proposal_policy import TeamPromotion

PROJECT_KEY = r"^lessons/(project-[0-9a-f]{32})/"
SHARE = "share-with-team"
PUBLISH = "auto-publish"
_PRIVATE = (
    "private",
    "personal",
    "preference",
    "profile",
    "transcript",
    "telemetry",
    "session-log",
    "customer",
    "pii",
    "secret",
)


def routed_to(row: Any, team: str, rule_id: str) -> bool:
    """A generic rule must not take a lesson marked for a different team or consent."""
    reserved = re.match(PROJECT_KEY, row.memory_key)
    targets = {tag for tag in row.tags or () if tag.startswith("project-team:")}
    if reserved is None:
        return not targets
    return reserved[1] == rule_id and targets == {f"project-team:{team}"}


def project_rule(team: str, rule_id: str, conditions: dict[str, Any]) -> bool:
    """Only the member preset supplies agent defaults. Edited rules need their own instructions."""
    return re.fullmatch(r"project-[0-9a-f]{32}", rule_id) is not None and conditions == {
        "memory_type": "semantic",
        "key_prefix": f"lessons/{rule_id}/",
        "tags_all": sorted([SHARE, PUBLISH, "project-lesson", f"project-team:{team}"]),
        "tags_any": ["decision", "gotcha", "investigation", "limit", "runbook"],
    }


def safe_lesson(row: Any) -> bool:
    """Screen the copy before it leaves its source and again before publication."""
    if (
        row.memory_type not in ("semantic", "fact")
        or row.sensitivity
        or (row.user_id, row.session_id) != ("-", "-")
        or row.expires_at
        or row.valid_to
        or row.invalid_at
        or row.redacted_at
        or row.conflict_with
        or row.value_truncated
        or row.value_unread
        or not isinstance(row.value, str)
        or not row.value.strip()
        or len(row.value) > 2000
    ):
        return False
    if any(t.casefold().startswith(_PRIVATE) for t in [row.memory_key, *row.tags]):
        return False
    return not sensitivity.detect_sensitivity(
        "\n".join([row.memory_key, row.value, *row.tags, *row.entities])
    )


def qualifies(row: Any, rule: TeamPromotion) -> bool:
    """Only copies made by a member's rule, with a second opt-in on the fact."""
    return bool(
        row.status == "proposed"
        and row.agent == "-"
        and row.actor.startswith("human:")
        and trust.is_valid_actor(row.actor)
        and row.cross_promoted_from_namespace
        and row.cross_promoted_from_memory_id
        and copy_rule_of(row.source_trace)
        and row.memory_key.startswith(rule.key_prefix)
        and {SHARE, PUBLISH, rule.topic} <= set(row.tags)
        and not row.pinned
        and not lock.effective_mode(row)
        and safe_lesson(row)
    )


def enough_contributors(pairs: Iterable[tuple[str, str]], minimum: int) -> bool:
    """Match each counted contributor to a different source."""
    sources: dict[str, set[str]] = {}
    for owner, source in pairs:
        sources.setdefault(owner, set()).add(source)
    matched: dict[str, str] = {}

    def assign(owner: str, seen: set[str]) -> bool:
        for source in sources[owner]:
            if source in seen:
                continue
            seen.add(source)
            # A contributor who used two sources can give one up to another.
            if source not in matched or assign(matched[source], seen):
                matched[source] = owner
                return True
        return False

    for owner in sources:
        if assign(owner, set()) and len(matched) >= minimum:
            return True
    return False
