"""Explicitly shared lessons. A topic alone never opts a memory into publication."""

from __future__ import annotations

from typing import Any

from server.memory.domain import lock, sensitivity, trust
from server.memory.domain.delete_marks import copy_rule_of
from server.memory.domain.proposal_policy import TeamPromotion

SHARE = "share-with-team"
PUBLISH = "auto-publish"
_PRIVATE = (
    "private",
    "personal",
    "preference",
    "profile",
    "transcript",
    "customer",
    "pii",
    "secret",
)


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
