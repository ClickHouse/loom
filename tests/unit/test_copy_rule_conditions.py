"""A copy rule's conditions select the same rows in ClickHouse and in Python.

The statement the server issues (`server.memory.store.copy_rules.candidates`) runs on
clickhouse-local over one fixture table; `server.memory.domain.copy_rules.matches` judges
the same rows as the statement's projection reads them. Each test names the keys a
condition selects, so it fails when the SQL fragment and `matches` disagree on a row and
when both agree on a wrong one.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.domain.copy_rules import CopyRuleConditions, matches
from server.memory.store import copy_rules as store
from server.memory.store.rows import MemoryRow, _hydrate
from server.memory.store.sql import _MEMORY_FINAL_PROJECTION
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, SOURCE = "acme", "alice-notes"
NOW = datetime(2030, 1, 31, 12, 0, 0)
H1, H2 = "a" * 64, "b" * 64
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version, "
    "tags, pinned, actor, content_sha256, verified_by, verified_sha256, created_at, "
    "updated_at, tombstoned_at"
)


def _row(key: str, **over: Any) -> str:
    """One `VALUES` tuple: a semantic row `human:alice` wrote a day ago, namespace-wide
    under the agent `writer`, with no tag, pin or attestation."""
    f: dict[str, Any] = {
        "agent": "writer",
        "user_id": "-",
        "session_id": "-",
        "memory_type": "semantic",
        "tags": [],
        "pinned": 0,
        "actor": "human:alice",
        "verified_by": "",
        "verified_sha256": "",
        "updated_at": NOW - timedelta(days=1),
        "tombstoned_at": None,
        **over,
    }
    deleted = "NULL" if f["tombstoned_at"] is None else f"'{f['tombstoned_at']}'"
    return (
        f"('{ORG}', '{SOURCE}', '{f['agent']}', '{f['user_id']}', '{f['session_id']}', "
        f"'{key}', '{f['memory_type']}', '\"text of {key}\"', 1, {f['tags']!r}, "
        f"{f['pinned']}, '{f['actor']}', '{H1}', '{f['verified_by']}', "
        f"'{f['verified_sha256']}', '2029-06-01 00:00:00', '{f['updated_at']}', {deleted})"
    )


_BOB = {"verified_by": "human:bob", "verified_sha256": H1}
_ROWS = (
    # Meets every condition a rule can state.
    _row("runbook/deploy", tags=["runbook", "approved"], pinned=1, **_BOB),
    _row("runbook/rollback", memory_type="procedural", tags=["runbook"], agent="planner"),
    _row("note/standup", tags=["oncall"]),
    # The three attestations that are not another person's of the current content.
    _row("note/self-verified", verified_by="human:alice", verified_sha256=H1),
    _row("note/ci-verified", verified_by="process:ci", verified_sha256=H1),
    _row("note/stale-verified", verified_by="human:bob", verified_sha256=H2),
    # The same row as runbook/deploy, filed under a user, and one filed under a session.
    _row("runbook/of-a-user", tags=["runbook", "approved"], pinned=1, user_id="u1", **_BOB),
    _row("runbook/of-a-session", tags=["runbook"], session_id="s1"),
    _row("runbook/deleted", tags=["runbook"], tombstoned_at=NOW - timedelta(hours=1)),
    # Updated exactly 30 days before NOW, and one second earlier.
    _row("age/at-the-bound", updated_at=NOW - timedelta(days=30)),
    _row("age/past-the-bound", updated_at=NOW - timedelta(days=30, seconds=1)),
)
_SETUP = (
    ddl("memory"),
    f"INSERT INTO loom.memory ({_COLUMNS}) VALUES " + ", ".join(_ROWS),
)


def _stored() -> list[MemoryRow]:
    """Every fixture row as the candidate statement's projection reads it."""
    rows = run(
        list(_SETUP),
        _MEMORY_FINAL_PROJECTION + " WHERE org = {org:String} AND namespace = {ns:String}",
        {"org": ORG, "ns": SOURCE},
    )
    assert len(rows) == len(_ROWS)
    return [_hydrate(r) for r in rows]


async def _selected(conditions: dict[str, Any]) -> list[str]:
    """The keys the statement selects, in its order, after checking that `matches` picks
    the same rows from the whole table."""
    parsed = CopyRuleConditions.model_validate(conditions)
    by_sql = [
        r.memory_key
        for r in await store.candidates(
            ORG, SOURCE, parsed, now=NOW, scope=WHOLE_NAMESPACE, limit=100, ch=LocalCH(*_SETUP)
        )
    ]
    by_python = {
        r.memory_key
        for r in _stored()
        if r.user_id == "-" and r.tombstoned_at is None and matches(parsed, r, NOW)
    }
    assert set(by_sql) == by_python, conditions
    return by_sql


async def test_memory_type_selects_rows_of_that_type() -> None:
    assert await _selected({"memory_type": "procedural"}) == ["runbook/rollback"]


async def test_key_prefix_selects_keys_that_start_with_it() -> None:
    assert await _selected({"key_prefix": "note/s"}) == [
        "note/self-verified",
        "note/stale-verified",
        "note/standup",
    ]


async def test_tags_all_needs_every_tag() -> None:
    assert await _selected({"tags_all": ["approved", "runbook"]}) == ["runbook/deploy"]


async def test_tags_any_needs_one_tag() -> None:
    assert await _selected({"tags_any": ["approved", "oncall"]}) == [
        "note/standup",
        "runbook/deploy",
    ]


async def test_pinned_selects_pinned_rows() -> None:
    assert await _selected({"pinned": True}) == ["runbook/deploy"]


async def test_verified_needs_another_persons_current_attestation() -> None:
    """Fails when the writer's own attestation, a service account's, or one bound to an
    earlier hash matches."""
    assert await _selected({"verified": True}) == ["runbook/deploy"]


async def test_updated_within_days_keeps_the_bound_and_drops_a_second_past_it() -> None:
    assert await _selected({"key_prefix": "age/", "updated_within_days": 30}) == [
        "age/at-the-bound"
    ]
    assert await _selected({"key_prefix": "age/", "updated_within_days": 31}) == [
        "age/at-the-bound",
        "age/past-the-bound",
    ]


async def test_agent_narrows_to_one_agents_rows() -> None:
    assert await _selected({"key_prefix": "runbook/", "agent": "planner"}) == ["runbook/rollback"]


async def test_every_condition_stated_must_hold() -> None:
    every = {
        "memory_type": "semantic",
        "key_prefix": "runbook/",
        "tags_all": ["runbook"],
        "tags_any": ["approved"],
        "pinned": True,
        "verified": True,
        "updated_within_days": 2,
        "agent": "writer",
    }
    assert await _selected(every) == ["runbook/deploy"]
    for field, other in (("memory_type", "procedural"), ("agent", "planner")):
        assert await _selected({**every, field: other}) == []


async def test_a_user_filed_row_is_left_out_a_session_filed_one_is_read_in_key_order() -> None:
    """A row filed under a user that meets every condition is not selected; a
    session-filed and a deleted row sit beside it, and only the deleted one is dropped."""
    assert await _selected({"tags_all": ["runbook"]}) == [
        "runbook/deploy",
        "runbook/of-a-session",
        "runbook/rollback",
    ]


async def test_the_read_stops_at_its_limit() -> None:
    parsed = CopyRuleConditions.model_validate({"key_prefix": "note/"})
    rows = await store.candidates(
        ORG, SOURCE, parsed, now=NOW, scope=WHOLE_NAMESPACE, limit=2, ch=LocalCH(*_SETUP)
    )
    assert [r.memory_key for r in rows] == ["note/ci-verified", "note/self-verified"]
