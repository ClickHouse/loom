"""A user erasure's proven-query step: it finds the shared records the user wrote by the
principal their actor names, under every spelling, in both ClickHouse tables and under
the Postgres authority in its heads and journal, and purges them by key with no lineage;
a key left unconfirmed is purged again once no mutation runs, and the step fails when
one is still left; the census counts the records left and reopens the step."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.erasure.app import saga_steps
from server.erasure.store import census, steps_pg, steps_proven
from server.erasure.store.predicates import ACTOR_SUBJECT
from tests.unit.ch_fake import RecordingCH

ORG = "acme"
SPELLINGS = ["ada", "ada@example.com"]


def test_the_key_read_finds_the_user_s_shared_records_in_rows_and_history() -> None:
    ch = RecordingCH().on(
        "SELECT DISTINCT namespace, memory_key",
        [
            {"namespace": "shop", "memory_key": "proven_query:orders:b:1"},
            {"namespace": "ops", "memory_key": "proven_query:logs:a:1"},
            {"namespace": "shop", "memory_key": "proven_query:orders:a:1"},
        ],
    )
    found = asyncio.run(steps_proven.proven_query_keys(ORG, SPELLINGS, ch=ch))  # type: ignore[arg-type]
    assert found == {
        "ops": ["proven_query:logs:a:1"],
        "shop": ["proven_query:orders:a:1", "proven_query:orders:b:1"],
    }
    (read,) = ch.calls
    assert read.params == {"org": ORG, "spellings": SPELLINGS}
    for table in ("loom.memory", "loom.memory_versions"):
        assert f"FROM {table} WHERE org = {{org:String}}" in read.sql
    assert "memory_type = 'proven_query'" in read.sql
    assert "agent = '-' AND user_id = '-' AND session_id = '-'" in read.sql
    assert f"{ACTOR_SUBJECT} IN {{spellings:Array(String)}}" in read.sql
    # No spelling, no read.
    assert asyncio.run(steps_proven.proven_query_keys(ORG, [], ch=ch)) == {}  # type: ignore[arg-type]
    assert len(ch.calls) == 1


def test_the_census_counts_the_records_left_per_table() -> None:
    ch = (
        RecordingCH().on("FROM loom.memory_versions", [{"n": 2}]).on("FROM loom.memory", [{"n": 1}])
    )
    counts = asyncio.run(steps_proven.count_proven_queries(ORG, SPELLINGS, ch=ch))  # type: ignore[arg-type]
    assert counts == {"proven_query:loom.memory": 1, "proven_query:loom.memory_versions": 2}


def test_a_hot_count_reopens_the_step_in_a_user_scope_alone() -> None:
    owners = census.step_owners("user_id")
    assert set(steps_proven.PROVEN_RESIDUE) <= set(owners[steps_proven.PROVEN_STEP])
    assert set(steps_proven.PROVEN_RESIDUE) <= set(census.census_tables("user_id"))
    for key in steps_proven.PROVEN_RESIDUE:
        assert census.steps_to_reopen({key: 1}, "user_id") == {steps_proven.PROVEN_STEP}
    assert steps_proven.PROVEN_STEP not in census.step_owners("namespace")
    assert census.steps_to_reopen({"proven_query:loom.memory": 0}, "user_id") == set()


def test_the_postgres_census_counts_the_authority_s_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(census.pg, "enabled", lambda: True)
    keys = {f"proven_query:pg:{t}" for t in ("loom.memory_current", "loom.memory_journal")}
    assert keys <= set(steps_pg.pg_census("user_id"))
    assert not keys & set(steps_pg.pg_census("namespace"))
    hot = {"proven_query:pg:loom.memory_journal": 1}
    assert census.steps_to_reopen(hot, "user_id") == {steps_proven.PROVEN_STEP}


def test_the_step_runs_before_the_rows_are_stamped_and_their_writers_rewritten() -> None:
    names = [name for name, _ in saga_steps.USER_STEPS]
    at = names.index(steps_proven.PROVEN_STEP)
    assert at < names.index("memory.tombstone") < names.index("memory_principals.scrub")


class _Purge:
    def __init__(self, rounds: list[set[str]]) -> None:
        # The keys each call confirms, by key name.
        self.rounds = rounds
        self.calls: list[dict[str, Any]] = []
        self.running: list[bool] = []

    async def purge_keys(self, org: str, keys: list[Any], **kw: Any) -> list[Any]:
        self.calls.append({"keys": list(keys), **kw})
        done = self.rounds.pop(0) if self.rounds else set()
        return [k for k in keys if k[4] in done]

    async def mutations_running(self) -> bool:
        return self.running.pop(0) if self.running else False


@pytest.fixture
def purge(monkeypatch: pytest.MonkeyPatch) -> _Purge:
    p = _Purge([])

    async def spellings(org: str, user_id: str) -> list[str]:
        return SPELLINGS

    async def ch_keys(org: str, spelled: list[str], **_: Any) -> dict[str, list[str]]:
        return {"shop": ["proven_query:orders:a:1"]}

    async def pg_keys(org: str, spelled: list[str]) -> dict[str, list[str]]:
        # A record whose send to ClickHouse is owed, and one both stores hold.
        return {"shop": ["proven_query:orders:a:1", "proven_query:orders:b:1"]}

    async def instant(seconds: float) -> None:
        return None

    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    monkeypatch.setattr(saga_steps.proven_steps, "proven_query_keys", ch_keys)
    monkeypatch.setattr(saga_steps.pg_steps, "pg_proven_query_keys", pg_keys)
    monkeypatch.setattr(saga_steps.pg, "enabled", lambda: True)
    monkeypatch.setattr(saga_steps, "current_saga", lambda: ("e1", "memory.proven_query_by_actor"))
    monkeypatch.setattr(saga_steps.decision_purge, "purge_keys", p.purge_keys)
    monkeypatch.setattr(saga_steps.decision_purge, "mutations_running", p.mutations_running)
    monkeypatch.setattr(saga_steps.asyncio, "sleep", instant)
    return p


def test_the_step_purges_every_record_either_store_holds_with_no_lineage(purge: _Purge) -> None:
    purge.rounds = [{"proven_query:orders:a:1", "proven_query:orders:b:1"}]
    n = asyncio.run(saga_steps._step_purge_proven_queries_by_user(ORG, "ada"))
    assert n == 2
    (call,) = purge.calls
    assert call["keys"] == [
        ("shop", "-", "-", "-", "proven_query:orders:a:1"),
        ("shop", "-", "-", "-", "proven_query:orders:b:1"),
    ]
    assert call["identity"] == ("-", "-", "-") and call["lineage"] is False
    assert (call["cause"], call["pass_id"], call["saga"], call["vectors"]) == (
        "erasure",
        "e1",
        "e1",
        "now",
    )


def test_a_key_left_unconfirmed_is_purged_again_once_no_mutation_runs(purge: _Purge) -> None:
    purge.rounds = [{"proven_query:orders:a:1"}, {"proven_query:orders:b:1"}]
    purge.running = [True, False]
    assert asyncio.run(saga_steps._step_purge_proven_queries_by_user(ORG, "ada")) == 2
    assert [len(c["keys"]) for c in purge.calls] == [2, 1]
    assert purge.calls[1]["keys"] == [("shop", "-", "-", "-", "proven_query:orders:b:1")]


def test_a_key_still_unconfirmed_when_the_wait_ends_fails_the_step(
    purge: _Purge, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = iter(float(t) for t in range(0, 1000, 10))
    monkeypatch.setattr(saga_steps.time, "monotonic", lambda: next(clock))
    purge.running = [True] * 100
    with pytest.raises(RuntimeError, match="2 of 2 proven-query records"):
        asyncio.run(saga_steps._step_purge_proven_queries_by_user(ORG, "ada"))


def test_a_user_who_wrote_no_record_purges_nothing(
    purge: _Purge, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def none(*_: Any, **__: Any) -> dict[str, list[str]]:
        return {}

    monkeypatch.setattr(saga_steps.proven_steps, "proven_query_keys", none)
    monkeypatch.setattr(saga_steps.pg_steps, "pg_proven_query_keys", none)
    assert asyncio.run(saga_steps._step_purge_proven_queries_by_user(ORG, "ada")) == 0
    assert purge.calls == []
