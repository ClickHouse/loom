"""`memory.copy_rule.set`, `list` and `delete`: who may store, replace and delete a
copy rule, what a rule may select, and what a refusal leaves stored.

The store is an in-memory table that serves the newest version of a rule id, as a
`FINAL` read does. Every "nothing is stored" assertion follows a save that landed, so
a store that drops every write cannot pass it.
"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pydantic
import pytest

from server.core import instances, leases
from server.core.errors import (
    AuthInsufficientError,
    LoomServerError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.memory.api.models_copy_rules import (
    MemoryCopyRuleDeleteInput,
    MemoryCopyRuleListInput,
    MemoryCopyRuleSetInput,
)
from server.memory.app import copy_rules
from server.memory.domain.copy_rules import MAX_RULES
from server.operations.base import Role
from tests.unit.principals import ORG, acting_as, principal

TEAM, SOURCE = "team", "alice-notes"
# The names of an index's own namespaces: a document mirror and a code store.
MIRROR, CODE_STORE = "acl-" + "0" * 24, "crs-" + "0" * 24
ALICE = principal("writer", subject="alice", service_account=False, namespaces=(TEAM, SOURCE))
BOB = principal("writer", subject="bob", service_account=False, namespaces=(TEAM, SOURCE))
ADMIN = principal("admin", subject="carol", service_account=False, namespaces=(TEAM,))
ROBOT = principal("writer", subject="sa:robot", namespaces=(TEAM, SOURCE))
ROBOT_ADMIN = principal("admin", subject="sa:janitor", namespaces=(TEAM,))


@pytest.fixture
def rules(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The handlers over an in-memory store, with the lease held, the fleet at the
    migration and a gate that answers from the principal's own namespaces and roles."""
    state = SimpleNamespace(
        rows={}, writes=[], held=True, schema=copy_rules.COPY_RULES_MIGRATION, clock=0
    )

    def at(org: str, namespace: str) -> list[dict[str, Any]]:
        return [
            dict(r) for (o, n, _), r in sorted(state.rows.items()) if (o, n) == (org, namespace)
        ]

    async def find(org: str, namespace: str, rule_id: str) -> dict[str, Any] | None:
        row = state.rows.get((org, namespace, rule_id))
        return dict(row) if row else None

    async def live_count(org: str, namespace: str) -> int:
        return sum(r["tombstoned_at"] is None for r in at(org, namespace))

    async def list_live(org: str, namespace: str, limit: int) -> list[dict[str, Any]]:
        return [r for r in at(org, namespace) if r["tombstoned_at"] is None][:limit]

    async def insert(row: dict[str, Any]) -> None:
        key = (row["org"], row["namespace"], row["rule_id"])
        newest = state.rows.get(key)
        assert newest is None or row["version"] > newest["version"], "a version went back"
        state.rows[key] = dict(row)
        state.writes.append(dict(row))

    async def next_rule_version(*key: str) -> int:
        state.clock += 1
        return state.clock

    @asynccontextmanager
    async def holding(name: str, **kw: Any) -> Any:
        assert name == 'copy-rules:["acme", "team"]' and kw == {"ttl_s": 30, "wait_s": 5.0}
        yield state.held

    async def read_live(ch: Any, *, all_deployments: bool) -> list[dict[str, Any]]:
        assert all_deployments
        return [
            {"schema_version": copy_rules.COPY_RULES_MIGRATION},
            {"schema_version": state.schema},
        ]

    async def row_in_scope(org: str, namespace: str, role: Role) -> bool:
        caller = copy_rules.current_auth()
        return caller is None or (namespace in caller.namespaces and max(caller.roles) >= role)

    for name, fake in (
        ("find", find),
        ("live_count", live_count),
        ("list_live", list_live),
        ("insert", insert),
        ("next_rule_version", next_rule_version),
    ):
        monkeypatch.setattr(copy_rules.repo, name, fake)
    monkeypatch.setattr(leases, "holding", holding)
    monkeypatch.setattr(instances, "read_live", read_live)
    monkeypatch.setattr(copy_rules, "get_client", lambda: object())
    monkeypatch.setattr(copy_rules, "row_in_scope", row_in_scope)
    return state


def body(rule_id: str = "runbooks", **over: Any) -> MemoryCopyRuleSetInput:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": TEAM,
        "rule_id": rule_id,
        "from_namespace": SOURCE,
        "conditions": {"tags_all": ["runbook"]},
    }
    return MemoryCopyRuleSetInput.model_validate({**fields, **over})


async def save(auth: Any, rule_id: str = "runbooks", **over: Any) -> Any:
    with acting_as(auth):
        return await copy_rules.handle_copy_rule_set(body(rule_id, **over))


async def delete(auth: Any, rule_id: str = "runbooks") -> Any:
    with acting_as(auth):
        return await copy_rules.handle_copy_rule_delete(
            MemoryCopyRuleDeleteInput(org=ORG, namespace=TEAM, rule_id=rule_id)
        )


async def listed(rule_id: str | None = None) -> list[Any]:
    out = await copy_rules.handle_copy_rule_list(
        MemoryCopyRuleListInput(org=ORG, namespace=TEAM, rule_id=rule_id)
    )
    return out.rules


async def refused(
    rules: Any, error: type[LoomServerError], auth: Any, rule_id: str = "other", **over: Any
) -> LoomServerError:
    """The refusal of a save made after one that landed, which stays the only write."""
    await save(ALICE, "sentinel")
    written = len(rules.writes)
    assert written >= 1
    with pytest.raises(error) as caught:
        await save(auth, rule_id, **over)
    assert len(rules.writes) == written
    return caught.value


async def test_a_person_saves_a_paused_rule_owned_by_the_token_subject(rules: Any) -> None:
    out = await save(ALICE)
    assert out.revised and out.rule.model_dump(exclude={"created_at", "updated_at"}) == {
        "rule_id": "runbooks",
        "from_namespace": SOURCE,
        "conditions": {"tags_all": ["runbook"]},
        "enabled": False,
        "revision": 1,
        "owner": "alice",
        "readable": True,
        "schedule": None,
        "executed_as": "copy_rule:runbooks@1",
    }
    assert rules.rows[(ORG, TEAM, "runbooks")]["schedule_hours"] == 0
    assert [r.rule_id for r in await listed()] == ["runbooks"]
    assert await listed("absent") == []


async def test_a_service_account_cannot_set_a_rule(rules: Any) -> None:
    error = await refused(rules, AuthInsufficientError, ROBOT)
    assert str(error) == "a person saves a copy rule"


async def test_no_rule_is_stored_with_sign_in_off(rules: Any) -> None:
    for nobody in (None, principal("writer", subject="", service_account=False)):
        error = await refused(rules, AuthInsufficientError, nobody)
        assert str(error) == "a person saves a copy rule"


async def test_only_the_owner_replaces_a_rule(rules: Any) -> None:
    await save(ALICE)
    for change in ({"enabled": True}, {"conditions": {"pinned": True}}, {}):
        await refused(rules, AuthInsufficientError, BOB, "runbooks", **change)
    [rule] = await listed("runbooks")
    assert (rule.owner, rule.revision, rule.enabled) == ("alice", 1, False)
    assert rule.conditions == {"tags_all": ["runbook"]}


async def test_a_changed_condition_raises_the_revision_and_a_pause_does_not(rules: Any) -> None:
    first = await save(ALICE)
    enabled = await save(ALICE, enabled=True)
    assert (enabled.rule.revision, enabled.rule.enabled, enabled.revised) == (1, True, False)
    assert enabled.rule.created_at == first.rule.created_at
    written = len(rules.writes)
    same = await save(ALICE, enabled=True, conditions={"tags_all": ["runbook", "runbook"]})
    assert (same.rule.revision, same.revised, len(rules.writes)) == (1, False, written)
    changed = await save(ALICE, enabled=True, conditions={"tags_all": ["runbook"], "pinned": True})
    assert (changed.rule.revision, changed.revised) == (2, True)
    assert changed.rule.conditions == {"pinned": True, "tags_all": ["runbook"]}
    # A full replace: `enabled` left out stores false, and that alone is no revision.
    paused = await save(ALICE, conditions={"tags_all": ["runbook"], "pinned": True})
    assert (paused.rule.revision, paused.rule.enabled, paused.revised) == (2, False, False)


async def test_a_set_over_a_deleted_id_starts_above_its_revision(rules: Any) -> None:
    await save(ALICE)
    await save(ALICE, conditions={"key_prefix": "runbook/"})
    assert (await delete(ALICE)).deleted
    assert await listed() == []
    again = await save(BOB, conditions={"tags_all": ["runbook"]})
    assert (again.rule.revision, again.rule.owner, again.revised) == (3, "bob", True)


async def test_a_rule_keeps_its_source(rules: Any) -> None:
    await save(ALICE)
    other = principal("writer", subject="alice", service_account=False, namespaces=(TEAM, "x"))
    error = await refused(rules, PreconditionFailedError, other, "runbooks", from_namespace="x")
    assert "a rule keeps its source" in str(error)
    assert (await listed("runbooks"))[0].from_namespace == SOURCE


@pytest.mark.parametrize(
    "ends",
    [
        {"from_namespace": TEAM},
        {"from_namespace": "col-shared"},
        {"from_namespace": "col-me-alice"},
        {"from_namespace": "@me"},
        {"from_namespace": MIRROR},
        {"from_namespace": CODE_STORE},
        {"namespace": "col-shared"},
        {"namespace": MIRROR},
        {"namespace": CODE_STORE},
    ],
    ids=[
        "from itself",
        "from a collection",
        "from a personal collection",
        "from @me",
        "from a mirror",
        "from a code store",
        "into a collection",
        "into a mirror",
        "into a code store",
    ],
)
async def test_a_rule_cannot_read_its_own_namespace_a_collection_or_an_index(
    rules: Any, ends: dict[str, str]
) -> None:
    await refused(rules, ValidationError, ALICE, **ends)


async def test_a_source_the_caller_cannot_read_is_refused(rules: Any) -> None:
    unreadable = await refused(rules, AuthInsufficientError, ALICE, from_namespace="bobs-notes")
    missing = await refused(rules, AuthInsufficientError, ALICE, from_namespace="no-such-place")
    assert str(unreadable) == "'alice' cannot read acme/bobs-notes; cannot copy from it"
    assert str(missing) == str(unreadable).replace("bobs-notes", "no-such-place")
    assert (unreadable.code, unreadable.status_code) == (missing.code, missing.status_code)


@pytest.mark.parametrize(
    "conditions",
    [{"colour": "x"}, {"tags_all": ["a"], "colour": "x"}, {"pinned": False}, {"key_prefix": ""}],
    ids=["unknown alone", "unknown beside a known one", "pinned false", "empty prefix"],
)
def test_an_unknown_condition_is_refused(conditions: dict[str, Any]) -> None:
    with pytest.raises(pydantic.ValidationError):
        body(conditions=conditions)


@pytest.mark.parametrize(
    "conditions",
    [
        {},
        {"agent": "a"},
        {"updated_within_days": 7},
        {"agent": "a", "updated_within_days": 7},
        {"tags_all": [], "tags_any": []},
        {"memory_type": "profile"},
        {"memory_type": "definition", "pinned": True},
    ],
    ids=["none", "agent", "age", "agent and age", "empty tags", "profile", "definition"],
)
def test_conditions_need_a_selecting_predicate(conditions: dict[str, Any]) -> None:
    with pytest.raises(pydantic.ValidationError):
        body(conditions=conditions)


@pytest.mark.parametrize("auth", [ADMIN, ROBOT_ADMIN], ids=["a person", "a service account"])
async def test_an_administrator_deletes_another_persons_rule(rules: Any, auth: Any) -> None:
    await save(ALICE)
    out = await delete(auth)
    assert (out.rule_id, out.deleted) == ("runbooks", True)
    assert await listed() == []
    tombstone = rules.rows[(ORG, TEAM, "runbooks")]
    assert tombstone["tombstoned_at"] is not None and tombstone["owner"] == "alice"
    assert not (await delete(auth)).deleted
    with pytest.raises(NotFoundError):
        await delete(auth, "never-saved")


async def test_a_writer_cannot_delete_another_persons_rule(rules: Any) -> None:
    await save(ALICE)
    written = len(rules.writes)
    for other in (BOB, ROBOT):
        with pytest.raises(AuthInsufficientError):
            await delete(other)
    assert len(rules.writes) == written and [r.rule_id for r in await listed()] == ["runbooks"]
    assert (await delete(ALICE)).deleted


async def test_a_namespace_holds_at_most_100_rules(rules: Any) -> None:
    for n in range(MAX_RULES):
        await save(ALICE, f"rule-{n:03d}")
    with pytest.raises(PreconditionFailedError) as caught:
        await save(ALICE, "one-more")
    assert f"at most {MAX_RULES}" in str(caught.value)
    assert len(rules.writes) == MAX_RULES and await listed("one-more") == []
    # A stored rule is still replaced at the ceiling, and a delete frees a place.
    assert (await save(ALICE, "rule-000", enabled=True)).rule.enabled
    assert (await delete(ALICE, "rule-001")).deleted
    assert (await save(ALICE, "one-more")).rule.revision == 1
    assert len(await listed()) == MAX_RULES


async def test_set_waits_for_the_fleet(rules: Any) -> None:
    rules.schema = copy_rules.COPY_RULES_MIGRATION - 1
    with pytest.raises(OverloadedError) as caught:
        await save(ALICE)
    assert caught.value.extra["retry_after_s"] == 30 and rules.writes == []
    rules.schema = copy_rules.COPY_RULES_MIGRATION
    assert (await save(ALICE)).rule.revision == 1


async def test_a_rule_this_build_cannot_parse_lists_as_unreadable(rules: Any) -> None:
    await save(ALICE)
    await save(ALICE, "later")
    await save(ALICE, "broken")
    rules.rows[(ORG, TEAM, "later")]["conditions"] = '{"tags_all":["a"],"min_age_hours":4}'
    rules.rows[(ORG, TEAM, "broken")]["conditions"] = "not json"
    by_id = {r.rule_id: r for r in await listed()}
    assert sorted(by_id) == ["broken", "later", "runbooks"]
    assert by_id["runbooks"].readable
    assert not by_id["later"].readable
    assert by_id["later"].conditions == {"tags_all": ["a"], "min_age_hours": 4}
    assert (by_id["broken"].readable, by_id["broken"].conditions) == (False, {})
    assert not (await listed("later"))[0].readable


async def test_set_and_delete_answer_503_when_the_lease_is_not_held(rules: Any) -> None:
    await save(ALICE)
    written = len(rules.writes)
    rules.held = False
    with pytest.raises(OverloadedError):
        await save(ALICE, enabled=True)
    with pytest.raises(OverloadedError):
        await delete(ALICE)
    assert len(rules.writes) == written
    [rule] = await listed()
    assert not rule.enabled


def test_the_copy_rules_gate_names_its_migration_file() -> None:
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    creates = re.compile(r"CREATE TABLE IF NOT EXISTS loom\.memory_copy_rules\b")
    files = [f.name for f in sorted(migrations.glob("*.sql")) if creates.search(f.read_text())]
    assert files == [f"{copy_rules.COPY_RULES_MIGRATION:03d}_memory_copy_rules.sql"]
