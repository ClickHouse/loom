"""A user erasure's proven-query step: it finds the versions the live plane wrote for the
user by the principal their actor names, under every spelling, in both ClickHouse tables
and under the Postgres authority in its heads and journal (the spellings widened by the
writers' values a fold under "C" leaves a capital in), leaves a key another writer also
wrote a version at in either store, and purges the rest by key with no lineage, its
mutations tagged; a key left unconfirmed is purged again once the step's own mutations
finish, or with none of those, once another writer's do; a mutation still running once
the step's one wait ran out fails it with its attempt counted, and a key still left with
nothing running fails it with a reason that counts the records left, which the ledger
keeps; the census counts the records left from the step's own read, once and with its
own client, so it leaves the keys the step leaves, and reopens the step; an evidence
census files a failed read under the store that failed."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import ClickHouseError

from server.core import pg
from server.core.ch_params import folded_names
from server.core.errors import BackendUnavailableError
from server.erasure.app import saga, saga_steps
from server.erasure.app.saga_steps import ErasureStepError
from server.erasure.store import census, pg_spellings, steps_pg, steps_proven
from server.erasure.store.mutations import MutationsAhead, MutationStillRunning
from server.erasure.store.predicates import ACTOR_SUBJECT
from server.erasure.store.steps_proven import ProvenRecords
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.clock_fake import ManualClock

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
        # No request names the trace, and a version that holds another text drops it.
        assert "startsWith(source_trace, 'live.proven:')" in read.sql
        assert f" AND has({folded_names('spellings')}, {ACTOR_SUBJECT})" in read.sql
    # No spelling, no read.
    none = asyncio.run(steps_proven.proven_query_rows(ORG, [], ch=ch))  # type: ignore[arg-type]
    assert none == {"loom.memory": {}, "loom.memory_versions": {}}
    assert len(ch.calls) == 2


def test_a_key_another_writer_wrote_a_version_at_is_shared() -> None:
    ch = RecordingCH().on(SHARED, _keyed(B))
    shared = asyncio.run(steps_proven.shared_keys(ORG, SPELLINGS, {B, A}, ch=ch))  # type: ignore[arg-type]
    assert shared == {B}
    (read,) = ch.calls
    assert read.params == {"org": ORG, "spellings": SPELLINGS, "keys": [A, B]}
    assert f" AND NOT has({folded_names('spellings')}, {ACTOR_SUBJECT})" in read.sql
    assert "(namespace, memory_key) IN {keys:Array(Tuple(String, String))}" in read.sql
    # No key, no read.
    assert asyncio.run(steps_proven.shared_keys(ORG, SPELLINGS, set(), ch=ch)) == set()  # type: ignore[arg-type]
    assert len(ch.calls) == 1


def test_the_census_counts_the_versions_left_of_the_records_the_user_alone_wrote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = (
        RecordingCH()
        .on(ROWS_HISTORY, _keyed(A, B, n=2))
        .on(ROWS_MEMORY, _keyed(A, B))
        .on(SHARED, _keyed(B))
    )
    records = asyncio.run(steps_proven.proven_records(ORG, SPELLINGS, ch=ch))  # type: ignore[arg-type]
    assert records.own() == {A}
    assert records.residue() == {
        "proven_query:loom.memory": 1,
        "proven_query:loom.memory_versions": 2,
    }


def _version(key: tuple[str, str], version: int, actor: str) -> str:
    """One `VALUES` tuple: a version of the shared record `key` that `actor` wrote and that
    carries the live plane's trace, as the version it wrote and a pin that restates the
    record do."""
    namespace, memory_key = key
    return (
        f"('{ORG}', '{namespace}', '-', '-', '-', '{memory_key}', 'proven_query', '{{}}', "
        f"{version}, '{actor}', 'live.proven:0123456789ab')"
    )


def _stored(table: str, *versions: str) -> str:
    columns = (
        "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version, "
        "actor, source_trace"
    )
    return f"INSERT INTO loom.{table} ({columns}) VALUES {', '.join(versions)}"


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_pinned_record_is_purged_only_when_the_user_alone_wrote_at_its_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pin that restates a record keeps the live plane's trace under the pinner's name.
    The statements run over three records: A, which the user's run proved and another
    person pinned; B, which another person's run proved and the user pinned; and C, which
    the user's run proved and the user pinned. A and B hold another writer's version and
    are left; C is the user's alone and is purged."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ada, bob = "human:Ada@Example.com", "human:bob"
    proved = [_version(A, 1, ada), _version(B, 1, bob), _version(C, 1, ada)]
    pinned = [_version(A, 2, bob), _version(B, 2, ada), _version(C, 2, ada)]
    local = LocalCH(
        ddl("memory"),
        ddl("memory_versions"),
        _stored("memory", *pinned),
        _stored("memory_versions", *proved, *pinned),
    )
    records = asyncio.run(steps_proven.proven_records(ORG, SPELLINGS, ch=local))  # type: ignore[arg-type]
    assert records.rows == {
        "loom.memory": {B: 1, C: 1},
        "loom.memory_versions": {A: 1, B: 1, C: 2},
    }
    assert records.shared == {A, B}
    assert records.own() == {C}
    assert records.residue() == {
        "proven_query:loom.memory": 1,
        "proven_query:loom.memory_versions": 2,
    }


def test_a_hot_count_reopens_the_step_in_a_user_scope_alone() -> None:
    owners = census.step_owners("user_id")
    assert set(steps_proven.PROVEN_RESIDUE) <= set(owners[steps_proven.PROVEN_STEP])
    assert set(steps_proven.PROVEN_RESIDUE) <= set(census.census_tables("user_id"))
    for key in steps_proven.PROVEN_RESIDUE:
        assert census.steps_to_reopen({key: 1}, "user_id") == {steps_proven.PROVEN_STEP}
    assert steps_proven.PROVEN_STEP not in census.step_owners("namespace")
    assert census.steps_to_reopen({"proven_query:loom.memory": 0}, "user_id") == set()


def test_the_census_counts_the_authority_s_records_under_it_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = {f"proven_query:pg:{t}" for t in ("loom.memory_current", "loom.memory_journal")}
    assert set(steps_proven.PG_PROVEN_RESIDUE) == keys
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert not keys & set(census.census_tables("user_id"))
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert keys <= set(census.census_tables("user_id"))
    assert not keys & set(census.census_tables("namespace"))
    # Postgres's own census runs Postgres's statements alone.
    assert not keys & set(steps_pg.pg_census("user_id"))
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
        # The writers' values that a fold under "C" leaves a capital in.
        self.wide: list[str] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.asked.append((sql, args))
        if "octet_length(v) > length(v)" in sql:
            return [{"v": v} for v in self.wide]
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


def test_the_census_and_the_step_leave_a_key_either_store_shows_another_writer_at(
    conn: _ProvenConn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the census counts a key the step leaves, or the step purges one the
    census does not count: B, whose second writer's version the journal holds and
    ClickHouse has not received, and C, whose second writer's version only ClickHouse's
    history holds, past the journal's horizon."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    conn.rows = {"loom.memory_current": [A, C], "loom.memory_journal": [A, C]}
    conn.shared = [B]
    ch = (
        RecordingCH()
        .on(ROWS_HISTORY, _keyed(A, B, n=2))
        .on(ROWS_MEMORY, _keyed(A, B))
        .on(SHARED, _keyed(C))
    )
    records = asyncio.run(steps_proven.proven_records(ORG, SPELLINGS, ch=ch))  # type: ignore[arg-type]
    assert records.own() == {A}
    assert records.residue() == {
        "proven_query:loom.memory": 1,
        "proven_query:loom.memory_versions": 2,
        "proven_query:pg:loom.memory_current": 1,
        "proven_query:pg:loom.memory_journal": 1,
    }
    assert set(records.residue()) == {*steps_proven.PROVEN_RESIDUE, *steps_proven.PG_PROVEN_RESIDUE}
    # One session; each key is asked of the journal, and of ClickHouse only when the
    # journal did not answer it.
    assert conn.opened == 1
    (_, wide), *found, (sql, args) = conn.asked
    assert wide == (ORG,)
    for read, bound in found:
        assert bound == (ORG, SPELLINGS)
        assert "->>'memory_type' = 'proven_query'" in read
        assert "->>'source_trace', 'live.proven:')" in read
        assert "agent = '-' AND user_id = '-' AND session_id = '-'" in read
    assert args == (ORG, SPELLINGS, ["shop"] * 3, [A[1], B[1], C[1]])
    assert "FROM loom.memory_journal" in sql and "AND NOT (lower(" in sql
    assert ch.calls[-1].params["keys"] == [A, C]


def test_the_postgres_reads_bind_the_spellings_widened_by_one_read(
    conn: _ProvenConn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the Postgres reads bind the user's spellings alone: in a database of the
    C locale a record `human:JOSÉ@x.io` wrote is not found for `josé@x.io`, which
    ClickHouse's lowerUTF8 finds, and the journal's versions of the user's own records read
    as another writer's, so the step purges none and the census counts none. One read of
    the writers' values widens every Postgres statement; ClickHouse's bind the spellings
    as they are."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    conn.wide = ["human:JOSÈ@x.io", "human:JOSÉ@x.io"]
    ch = RecordingCH().on(ROWS_HISTORY, []).on(ROWS_MEMORY, []).on(SHARED, [])
    asyncio.run(steps_proven.proven_records(ORG, ["josé@x.io"], ch=ch))  # type: ignore[arg-type]
    (sql, args), *reads = conn.asked
    assert "octet_length(v) > length(v)" in sql and args == (ORG,)
    assert len(sql.split(" UNION ")) == len(pg_spellings.MEMORY_WRITERS)
    # The heads, the journal, and the journal's other writers of the keys found.
    assert len(reads) == 3
    assert all(bound[1] == ["josÉ@x.io", "josé@x.io"] for _, bound in reads)
    assert ch.calls and all(c.params["spellings"] == ["josé@x.io"] for c in ch.calls)


@pytest.mark.parametrize(("org", "spellings"), [(ORG, ["ada\x00"]), ("acme\x00", SPELLINGS)])
def test_a_name_postgres_cannot_store_reads_clickhouse_alone(
    conn: _ProvenConn, monkeypatch: pytest.MonkeyPatch, org: str, spellings: list[str]
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    ch = RecordingCH().on(ROWS_HISTORY, _keyed(A)).on(ROWS_MEMORY, []).on(SHARED, [])
    records = asyncio.run(steps_proven.proven_records(org, spellings, ch=ch))  # type: ignore[arg-type]
    assert records.own() == {A} and set(records.residue()) == set(steps_proven.PROVEN_RESIDUE)
    assert conn.opened == 0


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The censuses with every count but the proven queries' stubbed, one ClickHouse table's
    and one Postgres table's: the client each read of the records was given."""
    clients: list[Any] = []

    async def records(org: str, spellings: list[str], *, ch: Any = None) -> ProvenRecords:
        clients.append(ch)
        held = {"pg:loom.memory_journal": {A: 2}} if pg.enabled() else {}
        return ProvenRecords({"loom.memory": {A: 1}, **held}, frozenset())

    async def tables(*_: Any, **__: Any) -> dict[str, int]:
        return {"loom.memory": 3}

    async def pg_tables(*_: Any, **__: Any) -> dict[str, int]:
        return {"pg:loom.memory_current": 4}

    async def held(*_: Any, **__: Any) -> tuple[list[Any], list[Any], list[Any]]:
        return [], [], []

    monkeypatch.setattr(census, "proven_records", records)
    monkeypatch.setattr(census, "_user_named", _none)
    monkeypatch.setattr(census, "table_residue", tables)
    monkeypatch.setattr(census, "pg_residue", pg_tables)
    monkeypatch.setattr(census, "_pg_held", held)
    monkeypatch.setattr(census, "_pre_copy_residue", _none)
    return clients


async def _evidence(*args: Any, **kw: Any) -> dict[str, int]:
    out, errors = await census.evidence_census(*args, **kw)
    assert errors == {}
    return out


@pytest.mark.parametrize("enabled", [False, True])
def test_each_census_counts_the_records_once_with_its_own_client(
    reads: list[Any], monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    """Fails when a census counts a store's records apart from the other's, counts them
    twice, or reads them through a client other than the one it was given."""
    monkeypatch.setattr(pg, "enabled", lambda: enabled)
    ch = RecordingCH()
    held = {"proven_query:pg:loom.memory_journal": 2} if enabled else {}
    for run in (census.residue_census, _evidence):
        out = asyncio.run(run(ORG, "user_id", "ada", ch=ch, spellings=SPELLINGS, contact_keys=[]))
        assert out == {
            "loom.memory": 3,
            "pg:loom.memory_current": 4,
            "proven_query:loom.memory": 1,
            **held,
        }
    assert reads == [ch, ch]
    # Another scope reads none.
    asyncio.run(census.residue_census(ORG, "namespace", "shop", ch=ch))
    assert reads == [ch, ch]


@pytest.mark.usefixtures("reads")
@pytest.mark.parametrize(
    ("error", "store"),
    [(ClickHouseError("too many parts"), "clickhouse"), (ConnectionError("down"), "postgres")],
)
def test_an_evidence_census_files_a_failed_read_of_the_records_under_the_store(
    monkeypatch: pytest.MonkeyPatch, error: Exception, store: str
) -> None:
    """Fails when a failed read of the records is filed under another store, costs any
    other count, or answers a count of them."""

    async def failing(*_: Any, **__: Any) -> Any:
        raise error

    monkeypatch.setattr(census, "proven_records", failing)
    out, errors = asyncio.run(
        census.evidence_census(
            ORG, "user_id", "ada", ch=RecordingCH(), spellings=SPELLINGS, contact_keys=[]
        )  # type: ignore[arg-type]
    )
    assert errors == {store: error}
    assert out == {"loom.memory": 3, "pg:loom.memory_current": 4}


def test_an_evidence_census_whose_read_of_the_memories_fails_still_counts_the_records(
    reads: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a failed read of the memories naming the user costs the count of the
    records, which does not take them."""
    down = ConnectionError("the authority is unreachable")

    async def unread(*_: Any, **__: Any) -> Any:
        raise down

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(census, "_user_named", unread)
    ch = RecordingCH()
    out, errors = asyncio.run(
        census.evidence_census(ORG, "user_id", "ada", ch=ch, spellings=SPELLINGS, contact_keys=[])  # type: ignore[arg-type]
    )
    assert errors == {"postgres": down}
    assert out == {"loom.memory": 3, "proven_query:loom.memory": 1}
    assert reads == [ch]


async def _none(*_: Any, **__: Any) -> dict[str, int]:
    return {}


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
        # The clock the step reads, and how long each wait for its own mutation takes: one
        # past its budget raises at the budget, as `wait_for_mutation` does.
        self.clock = ManualClock()
        self.wait_takes_s = 0.0
        # The user's records: one ClickHouse holds, and one whose send to it is owed.
        self.records = ProvenRecords(
            {"loom.memory": {A: 1}, "pg:loom.memory_journal": {A: 1, B: 1}}, frozenset()
        )

    async def purge_keys(self, org: str, keys: list[Any], **kw: Any) -> list[Any]:
        self.calls.append({"keys": list(keys), **kw})
        done = self.rounds.pop(0) if self.rounds else set()
        return [k for k in keys if k[4] in done]

    async def find_pending_mutation(self, table: str, tag: str) -> dict[str, Any] | None:
        assert tag == "erasure:e1:step"
        return {"mutation_id": "m"} if self.pending and self.pending.pop(0) else None

    async def wait_for_saga_mutations(self, table: str, *, wait_s: float) -> None:
        self.waited.append(table)
        self.clock.advance(min(self.wait_takes_s, wait_s))
        if self.wait_takes_s > wait_s:
            raise MutationStillRunning(f"mutation on {table} still running")

    async def mutations_running(self) -> bool:
        return self.running.pop(0) if self.running else False


@pytest.fixture
def purge(monkeypatch: pytest.MonkeyPatch) -> _Purge:
    p = _Purge()

    async def spellings(org: str, user_id: str) -> list[str]:
        return SPELLINGS

    async def records(org: str, spelled: list[str]) -> ProvenRecords:
        assert (org, spelled) == (ORG, SPELLINGS)
        return p.records

    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    monkeypatch.setattr(saga_steps.proven_steps, "proven_records", records)
    monkeypatch.setattr(saga_steps, "current_saga", lambda: ("e1", "memory.proven_query_by_actor"))
    monkeypatch.setattr(saga_steps, "step_tag", lambda: "erasure:e1:step")
    monkeypatch.setattr(saga_steps.decision_purge, "purge_keys", p.purge_keys)
    monkeypatch.setattr(saga_steps.decision_purge, "mutations_running", p.mutations_running)
    monkeypatch.setattr(saga_steps, "find_pending_mutation", p.find_pending_mutation)
    monkeypatch.setattr(saga_steps, "wait_for_saga_mutations", p.wait_for_saga_mutations)
    monkeypatch.setattr(saga_steps, "time", SimpleNamespace(monotonic=p.clock.monotonic))
    monkeypatch.setattr(saga_steps, "asyncio", SimpleNamespace(sleep=p.clock.async_sleep))
    monkeypatch.setattr(saga_steps.settings, "erasure_mutation_wait_s", 10)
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


# The tables the purge's mutations run on, in the order the step waits for them.
_MUTATION_TABLES = ("loom.memory_versions", "loom.entity_edge_rows", "loom.entity_triple_rows")


def test_the_step_ends_once_every_replica_finished_its_mutations(purge: _Purge) -> None:
    """The first residue check, which reads one replica, confirms every key. Fails when
    the step is recorded before the saga's mutations on each mutation table are done on
    every replica (`wait_for_saga_mutations`), as another replica may still serve the
    history they delete."""
    purge.rounds = [{A[1], B[1]}]
    assert _run() == 2
    assert len(purge.calls) == 1 and purge.waited == list(_MUTATION_TABLES)


def test_mutations_still_running_at_the_end_of_the_wait_fail_the_step(purge: _Purge) -> None:
    """Fails when the step is recorded while a mutation of its own still runs on a replica
    once its wait ran out."""
    purge.rounds = [{A[1], B[1]}]
    purge.wait_takes_s = 11.0
    with pytest.raises(MutationStillRunning):
        _run()
    assert purge.waited == ["loom.memory_versions"]


def test_a_key_a_second_writer_shares_is_left_with_its_versions(purge: _Purge) -> None:
    """Fails when a user's erasure purges a record another writer revised, pinned or
    deleted, which deletes that writer's versions."""
    purge.records = ProvenRecords(purge.records.rows, frozenset({B}))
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
    assert purge.waited == ["loom.memory_versions", *_MUTATION_TABLES]
    assert [c["keys"] for c in purge.calls][1] == [("shop", "-", "-", "-", B[1])]


def test_a_key_left_behind_the_step_s_mutation_is_purged_once_it_ends_whatever_else_runs(
    purge: _Purge,
) -> None:
    """Fails when the step waits for another writer's mutation once its own ended: the
    purge sends nothing to a table such a mutation runs on, and its residue check confirms
    the keys whose rows are gone, so the wait only holds the step back."""
    purge.rounds = [{A[1]}, {B[1]}]
    purge.pending = [True, False, False]
    purge.running = [True] * 20
    assert _run() == 2
    assert purge.waited == ["loom.memory_versions", *_MUTATION_TABLES]
    assert purge.clock.sleeps == []


def test_a_key_left_behind_another_writer_s_mutation_is_purged_once_it_ends(
    purge: _Purge,
) -> None:
    purge.rounds = [set(), {A[1], B[1]}]
    purge.running = [True, True, False]
    assert _run() == 2
    assert purge.waited == list(_MUTATION_TABLES) and len(purge.calls) == 2
    assert purge.clock.sleeps == [1.0, 1.0]


def test_a_mutation_still_running_once_the_wait_ran_out_fails_the_step_with_its_attempt(
    purge: _Purge,
) -> None:
    """Fails when a mutation that never ends, such as one that keeps failing, holds the
    step back without counting its attempt: the saga would retry for ever and never be
    abandoned for a person to see."""
    purge.running = [True] * 20
    with pytest.raises(MutationsAhead, match="2 of 2 proven-query records") as raised:
        _run()
    assert len(purge.calls) == 2 and purge.clock.sleeps == [1.0] * 10
    assert not saga._gives_back_attempt(ErasureStepError(steps_proven.PROVEN_STEP, raised.value))


def test_each_wait_for_other_writers_mutations_slows_its_reads_from_its_own_start(
    purge: _Purge, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a long wait for other writers' mutations reads them every second to its
    end, or slows from the run's start rather than the wait's."""
    monkeypatch.setattr(saga_steps.settings, "erasure_mutation_wait_s", 60)
    # A first wait of 5 s, then a second that runs to the run's 60 s.
    purge.running = [True] * 5 + [False] + [True] * 40
    with pytest.raises(MutationsAhead):
        _run()
    assert len(purge.calls) == 3
    assert purge.clock.sleeps == [1.0] * 5 + [1.0] * 30 + [5.0] * 5


def test_a_run_purges_again_only_until_its_wait_runs_out(purge: _Purge) -> None:
    """Fails when a run whose own mutations keep the keys unconfirmed purges again
    without bound."""
    # The history's mutation pending at every look, each wait for it taking 3 s: the
    # fourth runs out at the run's 10 s.
    purge.pending = [True, False, False] * 10
    purge.wait_takes_s = 3.0
    with pytest.raises(MutationStillRunning) as raised:
        _run()
    assert len(purge.calls) == 4 and purge.waited == ["loom.memory_versions"] * 4
    assert not saga._gives_back_attempt(ErasureStepError(steps_proven.PROVEN_STEP, raised.value))


def test_a_purge_whose_two_mutation_rounds_each_ended_at_once_is_confirmed(
    purge: _Purge,
) -> None:
    """Fails when the step gives up with the rows gone: the entity rows' mutation ended
    before the first look for one and the history's before the second, so neither wait found
    a mutation, and only the third purge finds nothing left."""
    purge.rounds = [set(), set(), {A[1], B[1]}]
    assert _run() == 2
    assert len(purge.calls) == 3 and purge.waited == list(_MUTATION_TABLES)


def test_a_purge_that_confirmed_a_key_gives_the_rest_their_rounds_again(purge: _Purge) -> None:
    purge.rounds = [set(), {A[1]}, set(), {B[1]}]
    assert _run() == 2
    assert [len(c["keys"]) for c in purge.calls] == [2, 2, 1, 1]


def test_a_key_still_left_with_nothing_running_fails_the_step_after_its_rounds(
    purge: _Purge,
) -> None:
    """Fails when the step reports done with records left, or when the ledger keeps the
    error's kind alone: the reason counts the records left, for the reader of the
    erasure's status."""
    with pytest.raises(BackendUnavailableError) as raised:
        _run()
    assert len(purge.calls) == 3
    assert not isinstance(raised.value, MutationsAhead)
    failed = ErasureStepError(steps_proven.PROVEN_STEP, raised.value)
    assert str(failed) == (
        f"{steps_proven.PROVEN_STEP}: BACKEND_UNAVAILABLE: "
        "2 of 2 proven-query records are not confirmed purged"
    )
    assert not saga._gives_back_attempt(failed)


def test_outside_a_saga_no_mutation_is_the_step_s(purge: _Purge) -> None:
    purge.pending = [True] * 3
    assert asyncio.run(saga_steps._mutations_waited("", 10.0)) is False
    assert purge.pending == [True] * 3 and purge.waited == []


def test_a_user_who_wrote_no_record_purges_nothing(purge: _Purge) -> None:
    """Fails when a run that finds no record is recorded before the saga's mutations on
    each mutation table are done on every replica: a first run's purge may have deleted
    every record on the replica the run reads while another still serves them."""
    purge.records = ProvenRecords({"loom.memory": {}, "loom.memory_versions": {}}, frozenset())
    assert _run() == 0
    assert purge.calls == [] and purge.waited == list(_MUTATION_TABLES)
