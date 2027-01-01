"""A user erasure's rewrite of the user as the holder of a lock on memories of any writer,
as who settled a conflict in a `resolve:` marker, and as the writer of the versions of
memories other than their own, beside the verifier (`test_erasure_verifier_scrub.py`): on
the ClickHouse rows and history (`memory_principals.scrub`), the memories found under
either authority (`memory_names`), and the statements that find and rewrite them in the
Postgres authority's heads and journal (`pg_memory_principals.scrub`)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.core import ch_params
from server.erasure.domain.scopes import MEMORY_PRINCIPALS, RESOLVER, WRITER
from server.erasure.store import memory_names, predicates, steps_memory, steps_pg
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

SPELLINGS = ["bo", "bo@loom.test"]
CUT = datetime(2026, 3, 1)
TABLES = steps_memory.PRINCIPAL_TABLES
OWN, OTHER, SERVICE, THEIRS, LONGER, CORRECTED, RETAKEN, CARRIED = (
    f"00000000-0000-0000-0000-00000000000{n}" for n in range(1, 9)
)
ANA = "human:ana@loom.test"
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
# The bytes a mutation's parameters may take in its URL: ClickHouse's bound, which carries a
# case's memories in one statement each for the writer and the marker, and one that carries
# two, so each rewrite runs as several statements.
by_statements = pytest.mark.parametrize(
    "url_bytes", [ch_params.URL_PARAM_BYTES, 200], ids=["one_statement", "two_memories_each"]
)


def _kept(tmp_path: Any) -> KeptCH:
    """The memory tables, and the token list `memory_names` reads the user's tokens from."""
    return KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"), ddl("service_accounts"))


def _token(name: str, created_by: str) -> str:
    return (
        "INSERT INTO loom.service_accounts (org, name, sa_subject, created_by) VALUES "
        f"('o', '{name}', 'sa:{name}', '{created_by}')"
    )


def _lock(table: str, key: str, locked_by: str, *, at: str = "2026-02-01") -> str:
    return (
        f"INSERT INTO {table} (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, version, actor, lock_mode, lock_reason, lock_until, locked_by, "
        f"locked_at) VALUES ('o', 'team', 'planner', '-', '-', '{key}', 'semantic', 'v', 1, "
        f"'{ANA}', 'read_only', 'audit hold', '2027-01-01 00:00:00', "
        f"'{locked_by}', '{at} 00:00:00')"
    )


def _version(
    table: str,
    mid: str,
    version: int,
    actor: str,
    *,
    org: str = "o",
    at: str = "2026-02-01",
    trace: str = "",
) -> str:
    """Version `version` of memory `mid`, under a key of its own: two memories of one key
    and version are one row of the sort key, which a merge would collapse."""
    return (
        f"INSERT INTO {table} (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, memory_type, value, version, actor, updated_at, source_trace) VALUES "
        f"('{org}', 'team', 'planner', '-', '-', 'k-{mid}', '{mid}', 'semantic', "
        f"'v{version}', {version}, '{actor}', '{at} 00:00:00', '{trace}')"
    )


async def _locks(kept: KeptCH, table: str) -> list[tuple[str, ...]]:
    rows = await kept.query_all(
        "SELECT memory_key, locked_by, lock_mode, lock_reason, toString(lock_until) AS until, "
        f"toString(locked_at) AS at FROM {table} ORDER BY memory_key"
    )
    return [
        (r["memory_key"], r["locked_by"], r["lock_mode"], r["lock_reason"], r["until"], r["at"])
        for r in rows
    ]


async def _held(kept: KeptCH, table: str, column: str) -> dict[tuple[str, str, int], str]:
    """`column` of each version `table` holds, by org, memory and version."""
    rows = await kept.query_all(
        f"SELECT org, toString(memory_id) AS mid, version, {column} AS v FROM {table} "
        "WHERE startsWith(memory_key, 'k-')"
    )
    return {(r["org"], r["mid"], int(r["version"])): r["v"] for r in rows}


async def _count(kept: KeptCH, column: str, **kw: Any) -> dict[str, int]:
    """The census counts of the user as the principal of `column`, per table; each other
    principal's count 0."""
    counts = await steps_memory.count_principals("o", SPELLINGS, ch=kept, **kw)  # type: ignore[arg-type]
    assert set(counts) == {f"{c}:{t}" for c in MEMORY_PRINCIPALS for t in TABLES}
    assert all(n == 0 for k, n in counts.items() if not k.startswith(f"{column}:"))
    return {t: counts[f"{column}:{t}"] for t in TABLES}


async def _scrub(kept: KeptCH, **kw: Any) -> int:
    return await steps_memory.scrub_principals_by_user("o", SPELLINGS, ch=kept, **kw)  # type: ignore[arg-type]


def _check(held: dict[tuple[str, str, int], str], table: str, want: dict[Any, str]) -> None:
    """`held` is `want`, every version of it in the history; `loom.memory` holds the
    versions its merges have not yet replaced: every version, or only the current ones."""
    if table == "loom.memory_versions":
        assert held == want
    else:
        assert set(held) >= {k for k in want if (k[0], k[1], k[2] + 1) not in want}
        assert held == {k: want[k] for k in held}


@needs_clickhouse
async def test_the_scrub_writes_erased_for_the_user_as_lock_holder_and_keeps_the_lock(
    tmp_path: Any,
) -> None:
    """Fails when a lock the user placed on another writer's memory keeps their name on the
    row or in its history under any spelling or kind of principal, when the lock itself is
    released or loses its mode, reason, end or time (other writers would gain a write the
    lock refuses), or when the rewrite reaches another person or a longer name."""
    kept = _kept(tmp_path)
    rows = [
        ("k1", "human:Bo@Loom.test"),
        ("k2", "process:bo"),
        ("k3", ANA),
        ("k4", "human:bob@loom.test"),
    ]
    for table in TABLES:
        kept.create(*(_lock(table, key, by) for key, by in rows))
    assert await _count(kept, "locked_by") == dict.fromkeys(TABLES, 2)
    assert await _scrub(kept) == 4
    lock = ("read_only", "audit hold", "2027-01-01 00:00:00", "2026-02-01 00:00:00")
    for table in TABLES:
        assert await _locks(kept, table) == [
            ("k1", "human:<erased>", *lock),
            ("k2", "process:<erased>", *lock),
            ("k3", ANA, *lock),
            ("k4", "human:bob@loom.test", *lock),
        ]
        # The lock's writer is not the user: the writer rewrite leaves it.
        assert {r["actor"] for r in await kept.query_all(f"SELECT actor FROM {table}")} == {ANA}
    assert await _count(kept, "locked_by") == dict.fromkeys(TABLES, 0)
    assert await _scrub(kept) == 0


def _memories(kept: KeptCH, *, late: str = "2026-02-01") -> None:
    """The user's own memory (first and current versions theirs), one they took back after
    another person, a memory another person revised after the user and one after the
    user's service account, one another person wrote and the user corrected, one whose
    write by the user a later version carries forward after `CUT` (a lock by another
    person) before that person revises it, one the user never wrote, one written by a
    longer name, and another org's memory the user wrote before another person; with
    `late`, the user's version of the revised memory written then."""
    for table in TABLES:
        kept.create(
            _version(table, OWN, 1, "human:bo@loom.test"),
            _version(table, OWN, 2, "human:Bo"),
            _version(table, RETAKEN, 1, "human:bo"),
            _version(table, RETAKEN, 2, ANA),
            _version(table, RETAKEN, 3, "human:bo"),
            _version(table, OTHER, 1, "human:bo@loom.test", at=late),
            _version(table, OTHER, 2, ANA, at="2026-04-02"),
            _version(table, SERVICE, 1, "process:bo"),
            _version(table, SERVICE, 2, ANA),
            _version(table, CORRECTED, 1, ANA),
            _version(table, CORRECTED, 2, "human:bo"),
            _version(table, CARRIED, 1, "human:bo"),
            _version(table, CARRIED, 2, "human:bo", at="2026-04-03"),
            _version(table, CARRIED, 3, ANA, at="2026-04-05"),
            _version(table, THEIRS, 1, ANA),
            _version(table, LONGER, 1, "human:bob@loom.test"),
            _version(table, LONGER, 2, ANA),
            _version(table, OTHER, 1, "human:bo@loom.test", org="o2"),
            _version(table, OTHER, 2, ANA, org="o2"),
        )


# The writer of each version `_memories` writes, by org, memory and version, after the
# rewrite.
REWRITTEN = {
    ("o", OWN, 1): "human:bo@loom.test",
    ("o", OWN, 2): "human:Bo",
    ("o", RETAKEN, 1): "human:bo",
    ("o", RETAKEN, 2): ANA,
    ("o", RETAKEN, 3): "human:bo",
    ("o", OTHER, 1): "human:<erased>",
    ("o", OTHER, 2): ANA,
    ("o", SERVICE, 1): "process:<erased>",
    ("o", SERVICE, 2): ANA,
    ("o", CORRECTED, 1): ANA,
    ("o", CORRECTED, 2): "human:<erased>",
    ("o", CARRIED, 1): "human:<erased>",
    ("o", CARRIED, 2): "human:<erased>",
    ("o", CARRIED, 3): ANA,
    ("o", THEIRS, 1): ANA,
    ("o", LONGER, 1): "human:bob@loom.test",
    ("o", LONGER, 2): ANA,
    ("o2", OTHER, 1): "human:bo@loom.test",
    ("o2", OTHER, 2): ANA,
}


@needs_clickhouse
@by_statements
async def test_the_scrub_writes_erased_for_the_user_as_writer_of_memories_not_their_own(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, url_bytes: int
) -> None:
    """Fails when a version the user wrote of a memory another principal wrote first or
    last keeps their name, the current version of a memory they corrected included, when it
    loses its kind of principal, when the rewrite reaches a memory whose first and current
    versions the user wrote (listed in `memories_written_left`, which reads it), another
    person, a longer name or another org, when a statement past the first misses its share
    of the memories, or when a rerun issues a mutation."""
    monkeypatch.setattr(ch_params, "URL_PARAM_BYTES", url_bytes)
    kept = _kept(tmp_path)
    _memories(kept)
    named = {}
    for table in TABLES:
        held = await _held(kept, table, WRITER)
        named[table] = sum(REWRITTEN[k].endswith("<erased>") for k in held)
    assert named["loom.memory_versions"] == 5
    assert await _count(kept, WRITER) == named
    # The user's own memories, by which a pre-copy's heads are matched after the rewrite
    # too: it leaves them whole.
    own = [("team", OWN), ("team", RETAKEN)]
    assert (await memory_names.named_memories("o", SPELLINGS, ch=kept)).own == own  # type: ignore[arg-type]
    assert await _scrub(kept) == sum(named.values())
    for table in TABLES:
        _check(await _held(kept, table, WRITER), table, REWRITTEN)
    assert await _count(kept, WRITER) == dict.fromkeys(TABLES, 0)
    after = await memory_names.named_memories("o", SPELLINGS, ch=kept)  # type: ignore[arg-type]
    assert after == memory_names.Named(own=own)
    assert await _scrub(kept) == 0


@needs_clickhouse
async def test_a_memory_the_user_and_a_token_they_made_wrote_is_their_own(tmp_path: Any) -> None:
    """Fails when the user's versions of a memory whose first or current version a token
    they made wrote, and whose other end they wrote, are rewritten: `memories_written_left`
    counts such a memory theirs by its head, so the rewrite would take it off that list,
    or list it with their name gone; or when a token another person made counts as the
    user's."""
    kept = _kept(tmp_path)
    kept.create(_token("bo-agent", "Bo@loom.test"), _token("ana-agent", "ana@loom.test"))
    want = {
        ("o", OWN, 1): "process:sa:bo-agent",
        ("o", OWN, 2): "human:bo",
        ("o", RETAKEN, 1): "human:bo",
        ("o", RETAKEN, 2): "process:sa:bo-agent",
        ("o", OTHER, 1): "process:sa:ana-agent",
        ("o", OTHER, 2): "human:bo",
    }
    for table in TABLES:
        kept.create(*(_version(table, m, v, actor) for (_, m, v), actor in want.items()))
    named = await memory_names.named_memories("o", SPELLINGS, ch=kept)  # type: ignore[arg-type]
    assert named.own == sorted([("team", OWN), ("team", RETAKEN)])
    assert named.writes == [("team", OTHER)]
    assert await _scrub(kept) == len(TABLES)
    for table in TABLES:
        _check(await _held(kept, table, WRITER), table, {**want, ("o", OTHER, 2): "human:<erased>"})


# Traces holding `resolve:` markers, each with the trace after the rewrite: a bulk accept's
# person and a service account's, before a move's marker; another person and a longer name;
# a name the request typed without a kind, after a reason of two lines; the user named at
# the end of a reason's line, in the user's marker and in another person's; a service
# account named as the user; and markers of the user and another person in one trace.
TRACES = {
    "resolve:revise:resolver suggestion accepted:human:Bo@Loom.test": (
        "resolve:revise:resolver suggestion accepted:human:<erased>"
    ),
    "imported | resolve:revise:both apply:process:bo\\nmoved:{}": (
        "imported | resolve:revise:both apply:process:<erased>\nmoved:{}"
    ),
    "resolve:contract:dup:human:ana@loom.test": "resolve:contract:dup:human:ana@loom.test",
    "resolve:revise:r:human:bob@loom.test": "resolve:revise:r:human:bob@loom.test",
    "resolve:revise:typed:bo": "resolve:revise:typed:<erased>",
    "resolve:revise:Both apply.\\nKeeping the newer.:human:bo@loom.test": (
        "resolve:revise:Both apply.\nKeeping the newer.:human:<erased>"
    ),
    "resolve:revise:cc:bo\\nKeeping the newer.:human:bo@loom.test": (
        "resolve:revise:cc:bo\nKeeping the newer.:human:<erased>"
    ),
    "resolve:revise:cc:bo\\nKeeping the older.:human:ana@loom.test": (
        "resolve:revise:cc:bo\nKeeping the older.:human:ana@loom.test"
    ),
    "resolve:revise:resolver suggestion accepted:process:sa:bo": (
        "resolve:revise:resolver suggestion accepted:process:sa:bo"
    ),
    "resolve:revise:a:human:bo | resolve:revise:b:human:ana | resolve:revise:c:bo": (
        "resolve:revise:a:human:<erased> | resolve:revise:b:human:ana | resolve:revise:c:<erased>"
    ),
}


@needs_clickhouse
@by_statements
async def test_the_scrub_writes_erased_for_the_user_in_a_conflict_resolution_marker(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, url_bytes: int
) -> None:
    """Fails when a `resolve:` marker naming the user keeps their name on the row or in its
    history: with a kind of principal, as a bulk accept stamps it from the token, or
    without one, as `conflicts.resolve` stores what the request typed, after a reason of
    any number of lines, one of which ends in their name; when the rewrite loses the kind
    or the rest of the trace, when it reaches another person, a longer name, a service
    account named as the user or a name in a reason, when a statement past the first
    misses its share of the memories, or when a rerun issues a mutation."""
    monkeypatch.setattr(ch_params, "URL_PARAM_BYTES", url_bytes)
    kept = _kept(tmp_path)
    ids = [f"00000000-0000-0000-0001-00000000000{n}" for n in range(len(TRACES))]
    for table in TABLES:
        kept.create(
            *(_version(table, m, 1, ANA, trace=t) for m, t in zip(ids, TRACES, strict=True))
        )
    want = {("o", m, 1): after for m, after in zip(ids, TRACES.values(), strict=True)}
    assert await _count(kept, RESOLVER) == dict.fromkeys(TABLES, 6)
    assert await _scrub(kept) == 12
    for table in TABLES:
        assert await _held(kept, table, RESOLVER) == want
        assert set((await _held(kept, table, WRITER)).values()) == {ANA}
    assert await _count(kept, RESOLVER) == dict.fromkeys(TABLES, 0)
    assert await _scrub(kept) == 0


# Markers whose reason holds the user's name right before what ends a marker, a pipe or a
# line starting `moved:`, each with the trace after one run and after the next: the first
# match ends at the reason's name, and the marker's own name, with no `resolve:` ahead of
# it, waits for the next run.
TWO_RUNS = {
    "resolve:revise:cc:bo | more:human:bo": (
        "resolve:revise:cc:<erased> | more:human:bo",
        "resolve:revise:cc:<erased> | more:human:<erased>",
    ),
    "resolve:revise:cc:bo\\nmoved: by hand:bo": (
        "resolve:revise:cc:<erased>\nmoved: by hand:bo",
        "resolve:revise:cc:<erased>\nmoved: by hand:<erased>",
    ),
}


@needs_clickhouse
async def test_a_marker_whose_reason_ends_in_the_users_name_takes_a_second_run(
    tmp_path: Any,
) -> None:
    """Fails when a run that rewrites the user's name a reason holds right before a pipe or
    a `moved:` line leaves no count of the marker's own name for the census, which reopens
    the step, when the next run leaves that name, or when either run changes the rest of
    the trace."""
    kept = _kept(tmp_path)
    ids = [f"00000000-0000-0000-0002-00000000000{n}" for n in range(len(TWO_RUNS))]
    for table in TABLES:
        kept.create(
            *(_version(table, m, 1, ANA, trace=t) for m, t in zip(ids, TWO_RUNS, strict=True))
        )
    once, twice = (
        {("o", m, 1): after[run] for m, after in zip(ids, TWO_RUNS.values(), strict=True)}
        for run in (0, 1)
    )
    assert await _scrub(kept) == len(ids) * len(TABLES)
    assert await _count(kept, RESOLVER) == dict.fromkeys(TABLES, len(ids))
    for table in TABLES:
        assert await _held(kept, table, RESOLVER) == once
    assert await _scrub(kept) == len(ids) * len(TABLES)
    assert await _count(kept, RESOLVER) == dict.fromkeys(TABLES, 0)
    for table in TABLES:
        assert await _held(kept, table, RESOLVER) == twice
    assert await _scrub(kept) == 0


@needs_clickhouse
async def test_a_bounded_scrub_rewrites_only_acts_and_memories_named_before_the_census(
    tmp_path: Any,
) -> None:
    """Fails when the repair of an erasure an older build completed rewrites a lock the
    user placed after its census, or a memory or marker whose earliest version naming the
    user was written after it, or counts one; or when it leaves a version written after
    the census that carries forward the user's earlier write or marker (a lock, a status
    change), which the census would have rewritten."""
    kept = _kept(tmp_path)
    _memories(kept, late="2026-04-01")
    marker = "resolve:revise:r:human:bo"
    early, late = "00000000-0000-0000-0001-000000000001", "00000000-0000-0000-0001-000000000002"
    for table in TABLES:
        kept.create(
            _lock(table, "early", "human:bo"),
            _lock(table, "late", "human:bo", at="2026-04-01"),
            _version(table, early, 1, ANA, trace=marker),
            _version(table, early, 2, ANA, trace=marker, at="2026-04-03"),
            _version(table, late, 1, ANA, trace=marker, at="2026-04-01"),
        )
    counts = await steps_memory.count_principals("o", SPELLINGS, before=CUT, ch=kept)  # type: ignore[arg-type]
    assert counts["locked_by:loom.memory"] == counts["locked_by:loom.memory_versions"] == 1
    # The service account's, the correction and both versions carrying the early write.
    assert counts["actor:loom.memory_versions"] == 4
    assert counts["source_trace:loom.memory_versions"] == 2
    assert await _scrub(kept, before=CUT) == sum(counts.values())
    for table in TABLES:
        locks = await _locks(kept, table)
        assert {r[0]: r[1] for r in locks if r[0] in ("early", "late")} == {
            "early": "human:<erased>",
            "late": "human:bo",
        }
        # The user's version of the revised memory was written after the census.
        want = {**REWRITTEN, ("o", OTHER, 1): "human:bo@loom.test"}
        held = {k: v for k, v in (await _held(kept, table, WRITER)).items() if k in want}
        _check(held, table, want)
        traces = await _held(kept, table, RESOLVER)
        assert {traces[k] for k in traces if k[1] == early} == {"resolve:revise:r:human:<erased>"}
        assert traces[("o", late, 1)] == marker
    after = await steps_memory.count_principals("o", SPELLINGS, before=CUT, ch=kept)  # type: ignore[arg-type]
    assert set(after.values()) == {0}


# The token Bo made, as the Postgres authority's token list holds it and as a writer.
_BO_TOKEN = {"sa_subject": "sa:bo-agent", "created_by_folded": "bo", "lineage": []}
_BO_TOKEN_ACTOR = "process:sa:bo-agent"


class _Journal:
    """A Postgres connection answering `memory_names`'s reads: the user's token, the heads
    naming the user as their writer and those their token wrote (`by_token`), the journal's
    memories naming them, and the first revision it holds."""

    def __init__(
        self,
        heads: list[str],
        journal: list[str],
        first: dict[str, tuple[int, bool]],
        by_token: list[str],
    ) -> None:
        self.heads, self.journal, self.first, self.by_token = heads, journal, first, by_token

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if "FROM loom.service_accounts" in sql:
            return [_BO_TOKEN]
        if "octet_length(v) > length(v)" in sql:
            return []  # no writer with a capital beyond ASCII
        if "FROM loom.memory_current" in sql and "$3" in sql:
            assert args[2] == [_BO_TOKEN_ACTOR]
            return [{"namespace": "team", "memory_id": m} for m in self.by_token if m in args[1]]
        if "FROM loom.memory_current" in sql:
            return [{"namespace": "team", "memory_id": m} for m in self.heads]
        if "DISTINCT ON" in sql:
            assert sorted(args[2]) == sorted({*self.heads, *self.journal})
            assert args[3] == [_BO_TOKEN_ACTOR]
            return [
                {"namespace": "team", "memory_id": m, "version": v, "by_first": named}
                for m, (v, named) in self.first.items()
            ]
        at = datetime(2026, 2, 1)
        return [
            {"namespace": "team", "memory_id": m, "wrote_at": at, "resolved_at": None}
            for m in self.journal
        ]


@needs_clickhouse
async def test_under_the_postgres_authority_the_heads_and_the_journal_decide_whose_memory_it_is(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, under the Postgres authority, a memory is taken for the user's own by
    ClickHouse's head while the Postgres head another person wrote has not reached it, or
    by its first version in ClickHouse while the journal holds an earlier one another
    person wrote; when a memory whose only revisions naming the user ClickHouse has not
    received, or whose head they wrote over another person's first version, is left out;
    or when a head a token the user made wrote over their first version is not their own,
    or makes another person's first version theirs."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    kept = KeptCH(tmp_path, ddl("memory_versions"))
    kept.create(
        # Bo's v1, and Ana's v2 owed to ClickHouse: the Postgres head is Ana's.
        _version("loom.memory_versions", OTHER, 1, "human:bo"),
        # Bo's own, his v2 owed: its Postgres head is his.
        _version("loom.memory_versions", OWN, 1, "human:bo"),
        # Ana's v1, and Bo's correction owed: its Postgres head is his.
        _version("loom.memory_versions", CORRECTED, 1, ANA),
        # Bo's v1 here, below Ana's earlier version the journal holds alone.
        _version("loom.memory_versions", RETAKEN, 2, "human:bo"),
    )
    conn = _Journal(
        heads=[OWN, CORRECTED, RETAKEN],
        # Bo's v1 of CARRIED and Ana's of THEIRS, each with a head his token wrote after
        # his revision, owed.
        journal=[OWN, CORRECTED, SERVICE, CARRIED, THEIRS],
        first={
            OWN: (2, True),
            CORRECTED: (2, True),
            RETAKEN: (1, False),
            CARRIED: (1, True),
            THEIRS: (1, False),
        },
        by_token=[CARRIED, THEIRS],
    )
    named = await memory_names.named_memories("o", SPELLINGS, ch=kept, conn=conn)  # type: ignore[arg-type]
    assert named.writes == sorted(("team", m) for m in (OTHER, CORRECTED, RETAKEN, SERVICE, THEIRS))
    assert named.resolves == [] and named.own == sorted([("team", OWN), ("team", CARRIED)])


def test_the_postgres_rewrite_takes_each_principal_and_the_writer_and_marker_by_memory() -> None:
    """Fails when the Postgres step leaves a principal out of a head or a journal row, when
    it rewrites a writer or a marker beyond the memories `memory_names` reads, when it
    rewrites a journal row's payload and not its writer column, which the publisher and
    the export read, or when a bound repair dates a writer by the row rather than by its
    memory."""
    assert set(steps_pg.PG_PRINCIPAL_CENSUS) == {
        *(
            f"{c}:pg:loom.{t}"
            for c in MEMORY_PRINCIPALS
            for t in ("memory_current", "memory_journal")
        ),
        # The writer a commit's delivery and its marker name, the committer's.
        *(f"{WRITER}:pg:loom.{t}" for t in ("memory_deliveries", "memory_unconfirmed")),
    }
    heads = steps_pg._erased_principals("loom.memory_current", "", "c.")
    assert ", actor =" not in heads and "jsonb_strip_nulls" in heads
    assert "'actor', CASE WHEN" in heads and "'locked_by', CASE WHEN" in heads
    assert "(c.namespace, c.memory_id) IN (SELECT * FROM unnest($4::text[], $5::uuid[]))" in heads
    erased = "regexp_replace(((row)->>'source_trace') COLLATE \"C\", $3, '\\1<erased>\\2', 'g')"
    assert erased in heads
    journal = steps_pg._erased_principals("loom.memory_journal", "<")
    assert journal.startswith("payload = jsonb_set(payload, '{row}', (payload->'row') || ")
    assert ", actor = CASE WHEN" in journal
    writer = steps_pg._names_principal("loom.memory_journal", WRITER, "<")
    assert "unnest($4::text[], $5::uuid[])" in writer and "$8" not in writer
    resolver = steps_pg._names_principal("loom.memory_journal", RESOLVER, ">")
    assert (
        "->>'source_trace') COLLATE \"C\" ~ $3" in resolver
        and "unnest($6::text[], $7::uuid[])" in resolver
    )
    assert "((payload->'row')->>'updated_at')::timestamp > $8" in resolver
    lock = steps_pg._names_principal("loom.memory_journal", "locked_by", ">")
    assert "->>'locked_at')::timestamp > $8" in lock and "unnest" not in lock
    # The pre-copy binds the spellings after the user id, and the rest after them: a copied
    # head can predate the rewrite, so its writer is matched by the user's own memories,
    # the same after the rewrite, and its marker by the pattern alone.
    copied = steps_pg.pg_people()["memory_current"]
    assert "lower(regexp_replace(row->>'locked_by'" in copied
    assert (
        "->>'actor', '^(human:(user:)?|process:)', '') COLLATE \"C\") = ANY($3::text[]) AND "
        in copied
    )
    assert "(namespace, memory_id) NOT IN (SELECT * FROM unnest($5::text[], $6::uuid[]))" in copied
    assert "(row->>'source_trace') COLLATE \"C\" ~ $4" in copied and "$7" not in copied
    own = memory_names.Named(writes=[("team", OTHER)], own=[("team", OWN)])
    args = steps_pg.pg_people_args(SPELLINGS, own)["memory_current"]
    assert args == [predicates.resolver_pattern(SPELLINGS), ["team"], [OWN]]
    assert steps_pg.pg_people_args([], own)["memory_current"][0] is None
