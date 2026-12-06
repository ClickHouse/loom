"""memory.copy_rule.set / list / delete / run.

A copy rule is stored in the namespace it writes into, so that namespace's role checks
govern it and its administrators can list and delete it. It names a source namespace of
the same org, typed conditions and the person who owns it, and is paused until enabled.
Saving and deleting run under one deployment-wide claim a namespace, so the ceiling on
live rules holds and two saves of one id are ordered: the second sees the first's row.

`run` evaluates a rule and answers what it would propose, memory by memory. It reads
the rule, the source memories the conditions select and the destination's rows at their
keys, and writes nothing.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from typing import Any

import server.memory.store as memory_repo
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
from server.identity.app.request_scope import request_scope
from server.identity.app.restricted_access import note_restricted_access
from server.identity.app.reviewers import person
from server.memory.api.models_copy_rules import (
    CopyRule,
    CopyRuleRow,
    MemoryCopyRuleDeleteInput,
    MemoryCopyRuleDeleteOutput,
    MemoryCopyRuleListInput,
    MemoryCopyRuleListOutput,
    MemoryCopyRuleRunInput,
    MemoryCopyRuleRunOutput,
    MemoryCopyRuleSetInput,
    MemoryCopyRuleSetOutput,
)
from server.memory.app.search import pg_validation
from server.memory.domain.copy_outcome import Outcome, destination_outcome, source_exclusion
from server.memory.domain.copy_rules import (
    MAX_CANDIDATES,
    MAX_RULES,
    CopyRuleConditions,
    canonical,
    matches,
    stored_conditions,
)
from server.memory.domain.sensitivity import HIGH
from server.memory.domain.trust import hash_is_set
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


async def handle_copy_rule_run(input: MemoryCopyRuleRunInput) -> MemoryCopyRuleRunOutput:
    """Evaluate the rule and answer what a run would propose. A paused rule is
    evaluated as an enabled one. Three reads: the rule, the source memories its
    conditions select and the destination's rows at their keys."""
    stored = await repo.find(input.org, input.namespace, input.rule_id)
    if stored is None or stored["tombstoned_at"] is not None:
        raise NotFoundError(f"no copy rule {input.rule_id!r} in this namespace")
    text = str(stored["conditions"])
    body, readable = stored_conditions(text)
    if not readable:
        # Never the conditions this build does know: they would select more.
        raise ValidationError(
            f"this server cannot evaluate the conditions of copy rule {input.rule_id!r}; "
            "a newer server saved it"
        )
    conditions = CopyRuleConditions.model_validate(body)
    source = str(stored["from_namespace"])
    # On every call: the grant that let the owner save the rule may be gone, and the
    # caller need not be the owner.
    if not await row_in_scope(input.org, source, Role.VIEWER):
        raise AuthInsufficientError(
            f"the caller cannot read {input.org}/{source}, the source of copy rule "
            f"{input.rule_id!r}"
        )
    await note_restricted_access(
        current_auth(), op="memory.copy_rule.run", org=input.org, namespace=source, transport="op"
    )
    now, ch = naive_utc_now(), get_client()

    def still(_: Any, head: Any) -> bool:
        return head.tombstoned_at is None and matches(conditions, head, now)

    # Under the Postgres authority ClickHouse holds what both namespaces committed, or
    # the call fails: a preview never answers from a projection that is behind.
    async with pg_validation.published_reads(input.org, [source, input.namespace]):
        read = await repo.candidates(
            input.org,
            source,
            conditions,
            now=now,
            scope=request_scope(),
            limit=MAX_CANDIDATES + 1,
            ch=ch,
        )
        rows = (await memory_repo.current_heads(read, still))[:MAX_CANDIDATES]
        excluded = [source_exclusion(row, now=now) for row in rows]
        keys = [row.memory_key for row, why in zip(rows, excluded, strict=True) if why is None]
        held = await memory_repo.rows_at_keys(input.org, input.namespace, keys, ch=ch)
    outcomes = _outcomes(rows, excluded, held)
    counts = Counter(outcome.status for outcome in outcomes)
    listed = [
        _row(row, outcome)
        for row, outcome in zip(rows, outcomes, strict=True)
        if outcome.status != "already_copied"
    ]
    return MemoryCopyRuleRunOutput(
        rule_id=input.rule_id,
        revision=int(stored["revision"]),
        from_namespace=source,
        conditions_sha256=hashlib.sha256(text.encode()).hexdigest(),
        matched=len(rows),
        would_apply=counts["would_apply"],
        noop=counts["noop"],
        refused=counts["refused"],
        already_copied=counts["already_copied"],
        truncated=len(read) > MAX_CANDIDATES,
        reasons=dict(Counter(o.reason for o in outcomes if o.reason)),
        rows=listed[: input.limit],
    )


def _outcomes(
    rows: list[Any], excluded: Sequence[str | None], held: list[dict[str, Any]]
) -> list[Outcome]:
    """Each candidate's outcome, in candidate order. Of two candidates with one key the
    first a run would write keeps the key, and every later one collides with it."""
    at_key: dict[str, list[dict[str, Any]]] = {}
    for h in held:
        at_key.setdefault(str(h["memory_key"]), []).append(h)
    taken: set[str] = set()
    outcomes: list[Outcome] = []
    for row, why in zip(rows, excluded, strict=True):
        if why is not None:
            outcomes.append(Outcome("refused", why, ""))
            continue
        outcome = destination_outcome(row, at_key.get(row.memory_key, []))
        if row.memory_key in taken:
            outcome = Outcome("refused", "collision", outcome.target_memory_id)
        elif outcome.status == "would_apply":
            taken.add(row.memory_key)
        outcomes.append(outcome)
    return outcomes


def _row(row: Any, outcome: Outcome) -> CopyRuleRow:
    assert outcome.status != "already_copied"  # counted, never listed
    # A `high` memory's hash is withheld, as a proposals listing withholds it.
    shown = row.sensitivity != HIGH and hash_is_set(row.content_sha256)
    return CopyRuleRow(
        memory_key=row.memory_key,
        agent=row.agent,
        session_id=row.session_id,
        memory_id=str(row.memory_id),
        content_sha256=row.content_sha256 if shown else "",
        status=outcome.status,
        reason=outcome.reason,
        target_memory_id=outcome.target_memory_id,
    )


def run_audit_subject(input: MemoryCopyRuleRunInput, response: dict[str, Any]) -> dict[str, Any]:
    """What an evaluation's audit row records: the rule, the revision and hash of the
    conditions evaluated, the source and the counts. No memory key, id or content hash:
    `loom.audit_log` outlives the memories."""
    fields = (
        "rule_id",
        "revision",
        "conditions_sha256",
        "from_namespace",
        "matched",
        "would_apply",
        "noop",
        "refused",
        "already_copied",
        "truncated",
        "reasons",
    )
    return {name: response[name] for name in fields}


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
