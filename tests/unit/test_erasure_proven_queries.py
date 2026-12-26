"""A user erasure's proven-query step: it finds the versions the live plane wrote for the
user by the principal their actor names, under every spelling, in both ClickHouse tables
and under the Postgres authority in its heads and journal, leaves a key another writer
also wrote a version at, and purges the rest by key with no lineage, its mutations
tagged; a key left unconfirmed is purged again once the step's own mutations finish, a
mutation another writer runs fails the step with its attempt given back, and a key
still left with nothing running fails it; the census counts the records left and
reopens the step."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import pg
from server.erasure.app import saga, saga_steps
from server.erasure.app.saga_steps import ErasureStepError
from server.erasure.store import census, steps_pg, steps_proven
from server.erasure.store.mutations import MutationsAhead
from server.erasure.store.predicates import ACTOR_SUBJECT
from tests.unit.ch_fake import RecordingCH

ORG = "acme"
SPELLINGS = ["ada", "ada@example.com"]
A, B = ("shop", "proven_query:orders:a:1"), ("shop", "proven_query:orders:b:1")
C = ("shop", "proven_query:orders:c:1")
# The rows of each table's read, and the shared keys' read.
ROWS_MEMORY = "count() AS n FROM loom.memory WHERE"
ROWS_HISTORY = "count() AS n FROM loom.memory_versions WHERE"
SHARED = "SELECT DISTINCT namespace, memory_key FROM loom.memory_versions"


def _keyed(*keys: tuple[str, str], n: int = 1) -> list[dict[str, Any]]:
    return [{"namespace": ns, "memory_key": k, "n": n} for ns, k in keys]


def test_the_rows_read_takes_the_live_plane_s_versions_of_the_user_s_records() -> None:
    ch = RecordingCH().on(ROWS_HISTORY, _keyed(A, B, n=2)).on(ROWS_MEMORY, _keyed(A))
    rows = asyncio.run(steps_proven.proven_query_rows(ORG, SPELLINGS, ch=ch))  # type: ignore[arg-type]
    assert rows == {"loom.memory": {A: 1}, "loom.memory_versions": {A: 2, B: 2}}
    for read in ch.calls:
        assert read.params == {"org": ORG, "spellings": SPELLINGS}
        assert "memory_type = 'proven_query'" in read.sql
        assert "agent = '-' AND user_id = '-' AND session_id = '-'" in read.sql
        # A caller's write never carries the trace, and a revision drops it.
        assert "startsWith(source_trace, 'live.proven:')" in read.sql
        assert f"{ACTOR_SUBJECT} IN {{spellings:Array(String)}}" in read.sql
    # No spelling, no read.
    assert asyncio.run(steps_proven.proven_query_keys(ORG, [], ch=ch)) == set()  # type: ignore[arg-type]
    assert len(ch.calls) == 2


def test_a_key_another_writer_wrote_a_version_at_is_shared() -> None:
    ch = RecordingCH().on(SHARED, _keyed(B))
    shared = asyncio.run(steps_proven.shared_keys(ORG, SPELLINGS, {B, A}, ch=ch))  # type: ignore[arg-type]
    assert shared == {B}
    (read,) = ch.calls
    assert read.params == {"org": ORG, "spellings": SPELLINGS, "keys": [A, B]}
    assert f"{ACTOR_SUBJECT} NOT IN {{spellings:Array(String)}}" in read.sql
    assert "(namespace, memory_key) IN {keys:Array(Tuple(String, String))}" in read.sql
    # No key, no read.
    assert asyncio.run(steps_proven.shared_keys(ORG, SPELLINGS, set(), ch=ch)) == set()  # type: ignore[arg-type]
    assert len(ch.calls) == 1


def test_the_census_counts_the_versions_left_of_the_records_the_user_alone_wrote() -> None:
    ch = (
        RecordingCH()
        .on(ROWS_HISTORY, _keyed(A, B, n=2))
        .on(ROWS_MEMORY, _keyed(A, B))
        .on(SHARED, _keyed(B))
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


class _ProvenConn:
    """A dedicated Postgres connection holding the user's records: `rows` per table, and
    the keys whose journal holds another writer's version."""

    def __init__(self) -> None:
        self.rows = {"loom.memory_current": [A], "loom.memory_journal": [A, B]}
        self.shared = [B]
        self.asked: list[tuple[str, tuple[Any, ...]]] = []
        self.opened = 0

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.asked.append((sql, args))
        if sql.startswith("SELECT DISTINCT"):
            return _keyed(*(k for k in self.shared if k[1] in args[3]))
        table = next(t for t in self.rows if f"FROM {t} " in sql)
        return _keyed(*self.rows[table])


@pytest.fixture
def conn(monkeypatch: pytest.MonkeyPatch) -> _ProvenConn:
    held = _ProvenConn()

    @contextlib.asynccontextmanager
    async def dedicated(**_: Any) -> AsyncIterator[_ProvenConn]:
        held.opened += 1
        yield held

    monkeypatch.setattr(pg, "dedicated", dedicated)
    return held


def test_the_authority_s_heads_and_journal_name_the_user_s_records(conn: _ProvenConn) -> None:
    """Fails when the step's Postgres read leaves out a record the authority holds, keeps
    a key a second writer wrote a version at there, whichever store found it, or opens
    more than one connection."""
    # C, which ClickHouse alone found, a second writer revised under the authority.
    conn.shared = [B, C]
    assert asyncio.run(steps_pg.pg_proven_own_keys(ORG, SPELLINGS, {C})) == {A}
    assert conn.opened == 1
    *found, (sql, args) = conn.asked
    for read, bound in found:
        assert bound == (ORG, SPELLINGS)
        assert "->>'memory_type' = 'proven_query'" in read
        assert "->>'source_trace', 'live.proven:')" in read
        assert "agent = '-' AND user_id = '-' AND session_id = '-'" in read
    assert args == (ORG, SPELLINGS, ["shop"] * 3, [A[1], B[1], C[1]])
    assert "FROM loom.memory_journal" in sql and "AND NOT (lower(" in sql
    # A user with no name Postgres can store holds no row there: ClickHouse's keys stand.
    assert asyncio.run(steps_pg.pg_proven_own_keys(ORG, [], {C})) == {C}
    assert conn.opened == 1


def test_the_postgres_census_leaves_out_a_key_another_writer_shares(conn: _ProvenConn) -> None:
    counts = asyncio.run(steps_pg._pg_proven_rows(conn, ORG, SPELLINGS))
    shared = asyncio.run(steps_pg._pg_proven_shared(conn, ORG, SPELLINGS, {A, B}))
    assert counts == {"loom.memory_current": {A: 1}, "loom.memory_journal": {A: 1, B: 1}}
    assert shared == {B}
    # A user with no name Postgres can store holds no row there.
    asked = len(conn.asked)
    none = asyncio.run(steps_pg._pg_proven_rows(conn, ORG, []))
    assert none == {"loom.memory_current": {}, "loom.memory_journal": {}}
    assert len(conn.asked) == asked


def test_the_step_runs_before_the_rows_are_stamped_and_their_writers_rewritten() -> None:
    names = [name for name, _ in saga_steps.USER_STEPS]
    at = names.index(steps_proven.PROVEN_STEP)
    assert at < names.index("memory.tombstone") < names.index("memory_principals.scrub")


class _Purge:
    def __init__(self) -> None:
        # The keys each call confirms, by key name.
        self.rounds: list[set[str]] = []
        self.calls: list[dict[str, Any]] = []
        # Whether the step's own mutation is pending, per call to look; whether another
        # writer's runs, per call to look.
        self.pending: list[bool] = []
        self.running: list[bool] = []
        self.waited: list[str] = []

    async def purge_keys(self, org: str, keys: list[Any], **kw: Any) -> list[Any]:
        self.calls.append({"keys": list(keys), **kw})
        done = self.rounds.pop(0) if self.rounds else set()
        return [k for k in keys if k[4] in done]

    async def find_pending_mutation(self, table: str, tag: str) -> dict[str, Any] | None:
        assert tag == "erasure:e1:step"
        return {"mutation_id": "m"} if self.pending and self.pending.pop(0) else None

    async def wait_for_saga_mutations(self, table: str) -> None:
        self.waited.append(table)

    async def mutations_running(self) -> bool:
        return self.running.pop(0) if self.running else False


@pytest.fixture
def purge(monkeypatch: pytest.MonkeyPatch) -> _Purge:
    p = _Purge()

    async def spellings(org: str, user_id: str) -> list[str]:
        return SPELLINGS

    async def ch_keys(org: str, spelled: list[str], **_: Any) -> set[tuple[str, str]]:
        return {A}

    async def pg_own(org: str, spelled: list[str], found: Any) -> set[tuple[str, str]]:
        # A record whose send to ClickHouse is owed, and one both stores hold.
        return {*found, A, B}

    async def none_shared(*_: Any, **__: Any) -> set[tuple[str, str]]:
        return set()

    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    monkeypatch.setattr(saga_steps.proven_steps, "proven_query_keys", ch_keys)
    monkeypatch.setattr(saga_steps.proven_steps, "shared_keys", none_shared)
    monkeypatch.setattr(saga_steps.pg_steps, "pg_proven_own_keys", pg_own)
    monkeypatch.setattr(saga_steps.pg, "enabled", lambda: True)
    monkeypatch.setattr(saga_steps, "current_saga", lambda: ("e1", "memory.proven_query_by_actor"))
    monkeypatch.setattr(saga_steps, "step_tag", lambda: "erasure:e1:step")
    monkeypatch.setattr(saga_steps.decision_purge, "purge_keys", p.purge_keys)
    monkeypatch.setattr(saga_steps.decision_purge, "mutations_running", p.mutations_running)
    monkeypatch.setattr(saga_steps, "find_pending_mutation", p.find_pending_mutation)
    monkeypatch.setattr(saga_steps, "wait_for_saga_mutations", p.wait_for_saga_mutations)
    return p


def _run() -> int:
    return asyncio.run(saga_steps._step_purge_proven_queries_by_user(ORG, "ada"))


def test_the_step_purges_every_record_either_store_holds_with_no_lineage(purge: _Purge) -> None:
    purge.rounds = [{A[1], B[1]}]
    assert _run() == 2
    (call,) = purge.calls
    assert call["keys"] == [("shop", "-", "-", "-", A[1]), ("shop", "-", "-", "-", B[1])]
    assert call["identity"] == ("-", "-", "-") and call["lineage"] is False
    assert (call["cause"], call["pass_id"], call["saga"], call["vectors"], call["tag"]) == (
        "erasure",
        "e1",
        "e1",
        "now",
        "erasure:e1:step",
    )


@pytest.mark.parametrize("store", ["clickhouse", "postgres"])
def test_a_key_a_second_writer_shares_is_left_with_its_versions(
    purge: _Purge, monkeypatch: pytest.MonkeyPatch, store: str
) -> None:
    """Fails when a user's erasure purges a record another writer revised, pinned or
    deleted, which deletes that writer's versions."""

    async def b_shared(org: str, spelled: list[str], keys: Any, **_: Any) -> set[Any]:
        assert set(keys) == {A, B}
        return {B}

    async def b_shared_in_pg(org: str, spelled: list[str], found: Any) -> set[Any]:
        # The authority holds B too, and a second writer's version of it.
        assert set(found) == {A}
        return set(found)

    if store == "clickhouse":
        monkeypatch.setattr(saga_steps.proven_steps, "shared_keys", b_shared)
    else:
        monkeypatch.setattr(saga_steps.pg_steps, "pg_proven_own_keys", b_shared_in_pg)
    purge.rounds = [{A[1]}]
    assert _run() == 1
    (call,) = purge.calls
    assert call["keys"] == [("shop", "-", "-", "-", A[1])]


def test_a_key_left_unconfirmed_is_purged_again_once_the_step_s_mutations_finish(
    purge: _Purge,
) -> None:
    purge.rounds = [{A[1]}, {B[1]}]
    # The history's mutation pending, the entity tables' not.
    purge.pending = [True, False, False]
    assert _run() == 2
    assert purge.waited == ["loom.memory_versions"]
    assert [c["keys"] for c in purge.calls][1] == [("shop", "-", "-", "-", B[1])]


def test_another_writer_s_mutation_fails_the_step_and_gives_the_attempt_back(
    purge: _Purge,
) -> None:
    purge.running = [True]
    with pytest.raises(MutationsAhead, match="2 of 2 proven-query records") as raised:
        _run()
    assert purge.waited == [] and len(purge.calls) == 1
    assert saga._gives_back_attempt(ErasureStepError(steps_proven.PROVEN_STEP, raised.value))


def test_a_key_still_left_with_nothing_running_fails_the_step_after_one_more_purge(
    purge: _Purge,
) -> None:
    with pytest.raises(RuntimeError, match="2 of 2 proven-query records") as raised:
        _run()
    assert len(purge.calls) == 2
    assert not isinstance(raised.value, MutationsAhead)
    assert not saga._gives_back_attempt(ErasureStepError(steps_proven.PROVEN_STEP, raised.value))


def test_outside_a_saga_no_mutation_is_the_step_s(purge: _Purge) -> None:
    purge.pending = [True] * 3
    assert asyncio.run(saga_steps._own_mutations_waited("")) is False
    assert purge.pending == [True] * 3 and purge.waited == []


def test_a_user_who_wrote_no_record_purges_nothing(
    purge: _Purge, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def none(*_: Any, **__: Any) -> set[tuple[str, str]]:
        return set()

    monkeypatch.setattr(saga_steps.proven_steps, "proven_query_keys", none)
    monkeypatch.setattr(saga_steps.pg_steps, "pg_proven_own_keys", none)
    assert _run() == 0
    assert purge.calls == []
