"""memory.copy_rule.set / list / delete.

A copy rule is stored in the namespace it writes into, so that namespace's role checks
govern it and its administrators can list and delete it. It names a source namespace of
the same org, typed conditions and the person who owns it, and is paused until enabled.
Saving and deleting run under one deployment-wide claim a namespace, so the ceiling on
live rules holds and two saves of one id are ordered: the second sees the first's row.
"""

from __future__ import annotations

import json
from typing import Any

from server.auth.authz import row_in_scope
from server.auth.context import current_auth
from server.auth.machines import fleet_at
from server.core import leases
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    AuthInsufficientError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.identity.app.namespace import refuse_unwritable_name
from server.identity.app.reviewers import person
from server.memory.api.models_copy_rules import (
    CopyRule,
    MemoryCopyRuleDeleteInput,
    MemoryCopyRuleDeleteOutput,
    MemoryCopyRuleListInput,
    MemoryCopyRuleListOutput,
    MemoryCopyRuleSetInput,
    MemoryCopyRuleSetOutput,
)
from server.memory.domain.copy_rules import MAX_RULES, canonical, stored_conditions
from server.memory.store import copy_rules as repo
from server.operations.base import Role

# The migration that made loom.memory_copy_rules: a build below it has no erasure step
# for a rule, so none is stored while such a build can run an erasure.
COPY_RULES_MIGRATION = 134  # tests/unit/test_copy_rule_ops.py ties it to the file


def _claim(org: str, namespace: str) -> str:
    return "copy-rules:" + json.dumps([org, namespace])


_BUSY = "another change to this namespace's copy rules is being saved; retry shortly"


async def handle_copy_rule_set(input: MemoryCopyRuleSetInput) -> MemoryCopyRuleSetOutput:
    """Store the rule, or replace the caller's own. A refusal stores nothing."""
    if input.from_namespace == input.namespace:
        raise ValidationError("a copy rule reads another namespace than the one it writes into")
    for name in (input.namespace, input.from_namespace):
        refuse_unwritable_name(name)
    owner = person()
    if owner is None:
        raise AuthInsufficientError("a person saves a copy rule")
    if not await fleet_at(get_client(), COPY_RULES_MIGRATION):
        raise OverloadedError(
            "not every replica serves copy rules yet; retry once the rollout is done",
            retry_after_s=30,
        )
    # The same answer whether the source exists or not.
    if not await row_in_scope(input.org, input.from_namespace, Role.VIEWER):
        raise AuthInsufficientError(
            f"{owner.subject!r} cannot read {input.org}/{input.from_namespace}; cannot copy from it"
        )
    conditions = canonical(input.conditions)
    # A save is three reads and one insert, four reads for a new rule, which also counts
    # the namespace's live rules; the TTL is margin for a slow insert.
    async with leases.holding(_claim(input.org, input.namespace), ttl_s=30, wait_s=5.0) as held:
        if not held:
            raise OverloadedError(_BUSY)
        stored = await repo.find(input.org, input.namespace, input.rule_id)
        now = naive_utc_now()
        if stored is not None and stored["tombstoned_at"] is None:
            if stored["owner"] != owner.subject:
                raise AuthInsufficientError("another person owns this copy rule")
            if stored["from_namespace"] != input.from_namespace:
                raise PreconditionFailedError("a rule keeps its source: delete it and save another")
            revised = stored["conditions"] != conditions
            if not revised and bool(stored["enabled"]) == input.enabled:
                return MemoryCopyRuleSetOutput(rule=_view(stored), revised=False)
            revision, created_at = int(stored["revision"]) + int(revised), stored["created_at"]
        else:
            if await repo.live_count(input.org, input.namespace) >= MAX_RULES:
                raise PreconditionFailedError(
                    f"a namespace holds at most {MAX_RULES} copy rules: delete one first"
                )
            # Above a deleted rule's revision: a number names one body for the id's life.
            revised = True
            revision, created_at = (int(stored["revision"]) if stored else 0) + 1, now
        await repo.insert(
            repo.rule_row(
                org=input.org,
                namespace=input.namespace,
                rule_id=input.rule_id,
                revision=revision,
                owner=owner.subject,
                enabled=input.enabled,
                from_namespace=input.from_namespace,
                conditions=conditions,
                created_at=created_at,
                updated_at=now,
                tombstoned_at=None,
                version=await repo.next_rule_version(input.org, input.namespace, input.rule_id),
            )
        )
        saved = await repo.find(input.org, input.namespace, input.rule_id)
    if saved is None or saved["tombstoned_at"] is not None:
        raise OverloadedError("the rule was removed while it was being saved; save it again")
    return MemoryCopyRuleSetOutput(rule=_view(saved), revised=revised)


async def handle_copy_rule_list(input: MemoryCopyRuleListInput) -> MemoryCopyRuleListOutput:
    """The namespace's live rules by id, or the one named."""
    if input.rule_id is None:
        rows = await repo.list_live(input.org, input.namespace, MAX_RULES)
    else:
        row = await repo.find(input.org, input.namespace, input.rule_id)
        rows = [row] if row is not None and row["tombstoned_at"] is None else []
    return MemoryCopyRuleListOutput(rules=[_view(row) for row in rows])


async def handle_copy_rule_delete(input: MemoryCopyRuleDeleteInput) -> MemoryCopyRuleDeleteOutput:
    """Tombstone the rule: its owner may, and so may an administrator of the namespace,
    a service account included, since stopping a feed needs no person."""
    async with leases.holding(_claim(input.org, input.namespace), ttl_s=30, wait_s=5.0) as held:
        if not held:
            raise OverloadedError(_BUSY)
        stored = await repo.find(input.org, input.namespace, input.rule_id)
        if stored is None:
            raise NotFoundError(f"no copy rule {input.rule_id!r} in this namespace")
        if stored["tombstoned_at"] is not None:
            return MemoryCopyRuleDeleteOutput(rule_id=input.rule_id, deleted=False)
        caller = current_auth()
        owns = caller is not None and caller.subject == stored["owner"]
        if not owns and not await row_in_scope(input.org, input.namespace, Role.ADMIN):
            raise AuthInsufficientError(
                "a copy rule is deleted by its owner or an administrator of the namespace"
            )
        version = await repo.next_rule_version(input.org, input.namespace, input.rule_id)
        await repo.insert(repo.tombstoned(stored, at=naive_utc_now(), version=version))
    return MemoryCopyRuleDeleteOutput(rule_id=input.rule_id, deleted=True)


def _view(row: dict[str, Any]) -> CopyRule:
    conditions, readable = stored_conditions(str(row["conditions"]))
    return CopyRule(
        rule_id=str(row["rule_id"]),
        from_namespace=str(row["from_namespace"]),
        conditions=conditions,
        enabled=bool(row["enabled"]),
        revision=int(row["revision"]),
        owner=str(row["owner"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        readable=readable,
    )
