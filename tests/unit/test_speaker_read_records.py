"""A person erasure's statements over the other read records, on real tables in
clickhouse-local: a run's reads with its begin row, its parent link and its markers, an
answer's record and labels, the search misses with the gap builds made from them, the
exposure rows and the searches' trace rows. The values it resolves the person's spellings
from, the delete, and the census that then counts nothing.

A defect these fail on: a row naming the person by an address that is no Loom account (the
person a trusted caller acted for, a bot's or an end-user token's end user, the subject
`user:<id>` of their end-user token, an unmapped chat id) left after the step, a run's row that names no namespace read left when its
request named one of the namespaces as its own, a spelling only these tables hold not
found, a row that also names a Loom user id taken, a row outside the namespaces taken, a
gap build of a namespace the person asked nothing in taken, or a census that counts a row
stamped after the second the erasure was recorded in.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.erasure.domain.person_hash import person_hash
from server.erasure.domain.scopes import ERASED, EXPOSURE_ID_MIGRATION
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import predicates, steps_ledgers
from server.memory.api.models_search import MemorySearchInput
from server.memory.app.search import telemetry
from tests.unit import _fleet
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

SP = ["unmapped:u0acme42", "fay@example.com"]
FAY = {
    "emails": [person_hash("acme", "email", "fay@example.com")],
    "slack_ids": [person_hash("acme", "slack_id", "U0ACME42")],
}
READS = (
    "run_reads",
    "answer_feedback",
    "search_misses",
    "memory_exposures",
    "memory_exposure_breadth_hourly",
    "search_trace_log",
)
# What `speaker_values` reads beside them, empty here.
OTHERS = (
    "read_receipts",
    "read_receipts_private",
    "citation_credits",
    "agent_events",
    "agent_events_private",
    "agent_spend_hourly",
)


def _values(cols: dict[str, str]) -> tuple[str, str]:
    values = ", ".join(v if v.startswith(("[", "now")) else f"'{v}'" for v in cols.values())
    return ", ".join(cols), values


def _run_read(key: str, namespace: str, subjects: str, kind: str = "read", **cols: str) -> str:
    """A run's row of `kind`, a read of `namespace` by default: `subjects` holds its
    principals lower-cased, as `run_reads.subjects_of` stamps them."""
    names, values = _values(
        {"org": "acme", "run_key": key, "kind": kind, "namespace": namespace, **cols}
    )
    return (
        f"INSERT INTO loom.run_reads ({names}, subjects, expires_at)"
        f" VALUES ({values}, {subjects}, now() + 86400)"
    )


def _feedback(run_id: str, kind: str, namespace: str, read: str, **cols: str) -> str:
    """An answer's record or label, asked in `namespace`, reading `read`."""
    names, values = _values(
        {"org": "acme", "namespace": namespace, "run_id": run_id, "kind": kind, **cols}
    )
    return (
        f"INSERT INTO loom.answer_feedback (answered_at, {names}, namespaces_read)"
        f" VALUES (now64(3), {values}, {read})"
    )


def _miss(miss_id: str, namespace: str, asker: str, user_id: str = "-") -> str:
    return (
        "INSERT INTO loom.search_misses (miss_id, org, namespace, user_id, asker, normalized)"
        f" VALUES ('{miss_id}', 'acme', '{namespace}', '{user_id}', '{asker}', 'q')"
    )


def _exposure(request: str, namespace: str, actor: str, user_id: str = "-") -> str:
    return (
        "INSERT INTO loom.memory_exposures (org, namespace, actor, user_id, operation,"
        f" request_id, returned_keys) VALUES ('acme', '{namespace}', '{actor}', '{user_id}',"
        f" 'memory.search', '{request}', ['k'])"
    )


def _exposure_breadth(namespace: str, actor: str) -> str:
    return (
        "INSERT INTO loom.memory_exposure_breadth_hourly (hour, org, namespace, actor, agent)"
        f" VALUES (toStartOfHour(now()), 'acme', '{namespace}', '{actor}', 'ag')"
    )


def _trace(query: str, namespace: str, actor: str) -> str:
    """A search's trace row: its reader, the token's subject, as `kind:subject`."""
    return (
        "INSERT INTO loom.search_trace_log (org, namespace, agent, query, actor)"
        f" VALUES ('acme', '{namespace}', 'ag', '{query}', '{actor}')"
    )


def _gap(namespace: str) -> str:
    return (
        "INSERT INTO loom.knowledge_gaps (org, namespace, build, gap_id, head, samples,"
        f" askers, asks, last_at) VALUES ('acme', '{namespace}', 1, 'g', 'q', ['q'], 1, 1,"
        " now())"
    )


class _Counted(KeptCH):
    """clickhouse-local answers no written-rows summary: the exposure rewrite's is counted."""

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> int:
        if not sql.startswith("INSERT INTO loom.memory_exposures SELECT"):
            return await super().execute(sql, params, **kw)
        count = "SELECT count() AS n FROM loom.memory_exposures"
        before = (await self.query_all(count))[0]["n"]
        await super().execute(sql, params, **kw)
        return int((await self.query_all(count))[0]["n"]) - int(before)


@pytest.fixture(autouse=True)
def _upgraded_fleet(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    return _fleet.heartbeats(monkeypatch, EXPOSURE_ID_MIGRATION)


@pytest.fixture
def ch(tmp_path: Path) -> KeptCH:
    client = _Counted(tmp_path, *(ddl(t) for t in (*READS, *OTHERS, "knowledge_gaps")))
    tc = "'tc'"
    client.create(
        # A trusted caller (`tc`) acting for Fay: the read runs as her address.
        _run_read("acted-for", "a", f"['fay@example.com', {tc}]", actor="fay@example.com"),
        # The trusted caller acting as itself for her chat id, and a bot naming her as its
        # end user.
        _run_read(
            "unmapped", "a", f"['unmapped:u0acme42', {tc}]", user_id="unmapped:U0ACME42", actor="tc"
        ),
        _run_read("bot", "a", "['fay@example.com', 'sa:bot']", user_id="Fay@Example.com"),
        _run_read("elsewhere", "b", "['fay@example.com']", actor="fay@example.com"),
        # A read that also names a Loom user: as its end user, as the person an item was
        # read as, or in its audience.
        _run_read("with-user", "a", "['fay@example.com', 'u-123']", user_id="u-123"),
        _run_read(
            "read-as-user",
            "a",
            "['fay@example.com', 'u-123']",
            actor="fay@example.com",
            reader_person="u-123",
        ),
        _run_read(
            "audience-user",
            "a",
            "['fay@example.com']",
            actor="fay@example.com",
            audience="user:dee@example.com",
        ),
        _run_read("other", "a", "['gil@example.com']", actor="gil@example.com"),
        # Fay's end-user token, whose subject is `user:<id>`, with the end user it names
        # and without one; another end user's token reading for her stays.
        _run_read(
            "end-user",
            "a",
            "['fay@example.com', 'user:fay@example.com']",
            user_id="fay@example.com",
            actor="user:fay@example.com",
        ),
        _run_read(
            "end-user-alone",
            "a",
            "['user:fay@example.com']",
            user_id="-",
            actor="user:Fay@example.com",
        ),
        _run_read(
            "other-end-user",
            "a",
            "['fay@example.com', 'user:gil@example.com']",
            user_id="fay@example.com",
            actor="user:gil@example.com",
        ),
        # The rows of a run that name no namespace read, written by requests that named
        # `a` as their own: the run's begin row, its link to the run it continues (whose
        # key the row holds as its namespace), and the marker of a lost read for her chat
        # id. The same begin row from a request in `b`, and a read of `b` from one in `a`,
        # are outside the erasure.
        _run_read(
            "begin-a",
            "",
            f"['fay@example.com', {tc}]",
            "begin",
            actor="fay@example.com",
            session_namespace="a",
        ),
        _run_read(
            "parent-a",
            "run:p1",
            f"['fay@example.com', {tc}]",
            "parent",
            actor="fay@example.com",
            session_namespace="a",
        ),
        _run_read(
            "marker-a",
            "",
            f"['unmapped:u0acme42', {tc}]",
            "incomplete",
            user_id="unmapped:U0ACME42",
            actor="tc",
            session_namespace="a",
        ),
        _run_read(
            "begin-b",
            "",
            "['fay@example.com']",
            "begin",
            actor="fay@example.com",
            session_namespace="b",
        ),
        _run_read(
            "read-b-from-a",
            "b",
            "['fay@example.com']",
            actor="fay@example.com",
            session_namespace="a",
        ),
        # Fay's answer and her label on it, the judge's verdict on it, an answer asked in
        # another namespace that read `a`, and an answer for her chat id.
        _feedback(
            "r1", "answer", "a", "['a']", user_id="fay@example.com", actor="human:fay@example.com"
        ),
        _feedback(
            "r1",
            "label",
            "a",
            "['a']",
            labeler="fay@example.com",
            user_id="fay@example.com",
            actor="human:fay@example.com",
        ),
        _feedback(
            "r1",
            "judge",
            "a",
            "['a']",
            labeler="judge:0f",
            user_id="fay@example.com",
            actor="process:loom",
        ),
        _feedback("r2", "answer", "home", "['home', 'a']", user_id="Fay@Example.com"),
        _feedback("r3", "answer", "a", "['a']", user_id="unmapped:U0ACME42", actor="process:tc"),
        # A Loom user's label on an answer for Fay, and Fay's answer in another namespace.
        _feedback(
            "r1",
            "label",
            "a",
            "['a']",
            labeler="u-ana",
            user_id="u-ana",
            actor="human:u-ana",
            audience="user:fay@example.com",
        ),
        _feedback("r4", "answer", "b", "['b']", user_id="fay@example.com"),
        # A miss names the person the token stands for, folded (`asker`), and only an
        # end-user token's end user as it names them (`user_id`): Fay acted for by a
        # trusted caller, and an end-user token for her. A trusted caller acting as itself
        # for an unmapped person is its own asker, with no end user.
        _miss("acted-for", "a", "fay@example.com"),
        _miss("end-user", "a", "fay@example.com", "FAY@EXAMPLE.COM"),
        _miss("elsewhere", "b", "fay@example.com"),
        _miss("other", "c", "gil@example.com"),
        *(_gap(ns) for ns in ("a", "b", "c")),
        _exposure("acted-for", "a", "fay@example.com"),
        _exposure("unmapped", "a", "tc", "unmapped:U0ACME42"),
        _exposure("bot", "a", "sa:bot", "FAY@example.com"),
        _exposure("with-user", "a", "fay@example.com", "u-123"),
        _exposure("elsewhere", "b", "fay@example.com"),
        _exposure("other", "a", "tc"),
        # Fay's end-user token, with and without the end user it names, and another end
        # user's token naming her.
        _exposure("end-user", "a", "user:fay@example.com", "fay@example.com"),
        _exposure("end-user-alone", "a", "user:FAY@example.com"),
        _exposure("other-end-user", "a", "user:gil@example.com", "fay@example.com"),
        # The breadth rollup names its reader in `actor`.
        _exposure_breadth("a", "fay@example.com"),
        _exposure_breadth("a", "user:FAY@EXAMPLE.COM"),
        _exposure_breadth("a", "unmapped:U0ACME42"),
        _exposure_breadth("b", "fay@example.com"),
        _exposure_breadth("a", "sa:bot"),
        _exposure_breadth("a", "user:gil@example.com"),
        # A search's reader: a trusted caller's service account acting for Fay, a person's
        # token acting for her in another case, and an end-user token for her. The trusted
        # caller acting as itself, a Loom user, Fay in `b` and another person stay.
        _trace("acted-for", "a", "process:fay@example.com"),
        _trace("human-for", "a", "human:fay@EXAMPLE.com"),
        _trace("end-user", "a", "human:user:FAY@example.com"),
        _trace("as-itself", "a", "process:tc"),
        _trace("user", "a", "human:u-123"),
        _trace("elsewhere", "b", "process:fay@example.com"),
        _trace("other", "a", "human:gil@example.com"),
    )
    return client


async def test_the_values_include_the_persons_of_the_read_records(ch: KeptCH) -> None:
    got = await steps_ledgers.speaker_values("acme", ["a", "c"], **FAY, ch=ch)  # type: ignore[arg-type]
    # The trusted caller, a bot, a Loom user id and another person's address are not read;
    # an answer asked elsewhere that read `a` is, and a trace row's reader without its kind.
    assert got == [
        "FAY@EXAMPLE.COM",
        "FAY@example.com",
        "Fay@Example.com",
        "fay@EXAMPLE.com",
        "fay@example.com",
        "unmapped:U0ACME42",
        "unmapped:u0acme42",
        "user:FAY@EXAMPLE.COM",
        "user:FAY@example.com",
        "user:fay@example.com",
    ]


async def test_the_step_takes_the_persons_read_records_of_its_namespaces_only(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.erasure.store import steps_memory

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    waits: list[str] = []

    async def wait(_ch: Any, view: str) -> None:
        waits.append(view)

    monkeypatch.setattr(steps_memory, "_wait_refresh", wait)
    # KeptCH runs each mutation synchronously: nothing is left to wait for.
    monkeypatch.setattr(erasure_mutations, "wait_for_mutation", nothing)
    ns = ["a", "c"]
    before = await steps_ledgers.count_speaker_rows("acme", ns, SP, ch=ch)  # type: ignore[arg-type]
    assert before == {
        "loom.run_reads": 8,
        "loom.answer_feedback": 5,
        "loom.search_misses": 2,
        "loom.memory_exposures": 6,
        "loom.memory_exposure_breadth_hourly": 3,
        "loom.search_trace_log": 3,
    }
    # The gap builds of `a`, where the person asked, twenty-six deleted rows, and one
    # surviving other-user exposure whose `actor` is scrubbed.
    assert await steps_ledgers.delete_speaker_reads("acme", ns, SP, ch=ch) == 28  # type: ignore[arg-type]
    assert waits == ["loom.memory_exposure_breadth_hourly_refresh"]
    assert await steps_ledgers.count_speaker_rows("acme", ns, SP, ch=ch) == {}  # type: ignore[arg-type]
    kept = {
        table: sorted(r["k"] for r in await ch.query_all(f"SELECT {key} AS k FROM loom.{table}"))
        for table, key in (
            ("run_reads", "run_key"),
            ("answer_feedback", "concat(run_id, '/', kind, '/', labeler)"),
            ("search_misses", "miss_id"),
            ("memory_exposures", "request_id"),
            ("memory_exposure_breadth_hourly", "concat(namespace, '/', actor)"),
            ("search_trace_log", "query"),
            ("knowledge_gaps", "namespace"),
        )
    }
    assert kept == {
        "run_reads": [
            "audience-user",
            "begin-b",
            "elsewhere",
            "other",
            "other-end-user",
            "read-as-user",
            "read-b-from-a",
            "with-user",
        ],
        "answer_feedback": ["r1/label/u-ana", "r4/answer/"],
        "search_misses": ["elsewhere", "other"],
        "memory_exposures": ["elsewhere", "other", "other-end-user", "with-user"],
        "memory_exposure_breadth_hourly": [
            "a/sa:bot",
            "a/user:gil@example.com",
            "b/fay@example.com",
        ],
        "search_trace_log": ["as-itself", "elsewhere", "other", "user"],
        "knowledge_gaps": ["b", "c"],
    }
    [with_user] = await ch.query_all(
        "SELECT actor, user_id FROM loom.memory_exposures WHERE request_id = 'with-user'"
    )
    assert with_user == {"actor": "<erased>", "user_id": "u-123"}


async def test_breadth_refresh_after_speaker_delete_does_not_repopulate_erased_actor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deleting a person's breadth rollup row lowers max(ts_hwm) when it held the high
    water mark. A surviving exposure row of another Loom user whose actor named the
    erased person must have its actor scrubbed before the refresh runs again so the
    erased actor cannot return to the rollup."""
    from server.erasure.store import steps_memory

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(steps_memory, "_wait_refresh", nothing)
    monkeypatch.setattr(erasure_mutations, "wait_for_mutation", nothing)

    refresh = (
        "INSERT INTO loom.memory_exposure_breadth_hourly"
        " SELECT toStartOfHour(ts) AS hour, org, namespace, actor, agent,"
        " uniqExactState(k) AS keys_state, uniqExactState(request_id) AS calls_state,"
        " max(ts) AS ts_hwm FROM loom.memory_exposures ARRAY JOIN returned_keys AS k"
        " WHERE (ts > (SELECT max(ts_hwm) FROM loom.memory_exposure_breadth_hourly))"
        " AND (ts <= (now64(3) - toIntervalSecond(10)))"
        " GROUP BY hour, org, namespace, actor, agent"
    )
    client = _Counted(tmp_path, *(ddl(t) for t in (*READS, *OTHERS, "knowledge_gaps")))
    client.create(
        "INSERT INTO loom.memory_exposures (ts, org, namespace, actor, user_id, agent,"
        " operation, request_id, returned_keys)"
        " VALUES (now() - 120, 'acme', 'a', 'fay@example.com', 'u-123', 'ag',"
        " 'memory.search', 'with-user', ['k'])",
        "INSERT INTO loom.memory_exposures (ts, org, namespace, actor, user_id, agent,"
        " operation, request_id, returned_keys)"
        " VALUES (now() - 120, 'acme', 'a', 'fay@example.com', '-', 'ag',"
        " 'memory.search', 'acted-for', ['k'])",
    )
    await client.execute(refresh)
    assert [
        r["actor"]
        for r in await client.query_all("SELECT actor FROM loom.memory_exposure_breadth_hourly")
    ] == ["fay@example.com"]

    await steps_ledgers.delete_speaker_reads("acme", ["a"], SP, ch=client)  # type: ignore[arg-type]
    kept = await client.query_all(
        "SELECT request_id, actor, user_id FROM loom.memory_exposures ORDER BY request_id"
    )
    assert kept == [{"request_id": "with-user", "actor": "<erased>", "user_id": "u-123"}]
    assert await client.query_all("SELECT actor FROM loom.memory_exposure_breadth_hourly") == []

    await client.execute(refresh)
    actors = [
        r["actor"]
        for r in await client.query_all("SELECT actor FROM loom.memory_exposure_breadth_hourly")
    ]
    assert "fay@example.com" not in actors
    assert actors == ["<erased>"]
    assert await steps_ledgers.count_speaker_rows("acme", ["a"], SP, ch=client) == {}  # type: ignore[arg-type]


async def test_exposure_actor_scrub_resumes_without_duplicates_after_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stopping between the exposure actor scrub's insert and its old-actor delete leaves
    both rows in `loom.memory_exposures`; retrying `delete_speaker_reads` must not insert
    a second `<erased>` copy and must finish removing the old-actor row so call counts
    stay exact."""
    from server.erasure.store import steps_memory

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(steps_memory, "_wait_refresh", nothing)
    monkeypatch.setattr(erasure_mutations, "wait_for_mutation", nothing)

    client = _Counted(tmp_path, *(ddl(t) for t in (*READS, *OTHERS, "knowledge_gaps")))
    client.create(
        "INSERT INTO loom.memory_exposures (ts, org, namespace, actor, user_id, agent,"
        " operation, request_id, returned_keys)"
        " VALUES (now() - 120, 'acme', 'a', 'fay@example.com', 'u-123', 'ag',"
        " 'memory.search', 'with-user', ['k'])",
    )

    real_delete = steps_ledgers.delete_scoped
    interrupted = False

    async def fail_once_before_old_actor_delete(table: str, *, scope_where: str, **kw: Any) -> int:
        nonlocal interrupted
        if (
            not interrupted
            and table == "loom.memory_exposures"
            and scope_where == steps_ledgers._SPEAKER_EXPOSURE_ACTOR_DELETE_WHERE
        ):
            interrupted = True
            raise RuntimeError("interrupted before old-actor delete")
        return await real_delete(table, scope_where=scope_where, **kw)

    monkeypatch.setattr(steps_ledgers, "delete_scoped", fail_once_before_old_actor_delete)

    with erasure_mutations.saga_scope("saga-a"):
        with pytest.raises(RuntimeError, match="interrupted before old-actor delete"):
            await steps_ledgers.delete_speaker_reads("acme", ["a"], SP, ch=client)  # type: ignore[arg-type]

        mid = await client.query_all(
            "SELECT actor, user_id FROM loom.memory_exposures"
            " WHERE request_id = 'with-user' ORDER BY actor"
        )
        assert mid == [
            {"actor": "<erased>", "user_id": "u-123"},
            {"actor": "fay@example.com", "user_id": "u-123"},
        ]

        steps_ledgers._lease_client(client).keys.pop("exposure_actor_scrub/acme/a", None)
        await steps_ledgers.delete_speaker_reads("acme", ["a"], SP, ch=client)  # type: ignore[arg-type]

    after = await client.query_all(
        "SELECT request_id, actor, user_id FROM loom.memory_exposures ORDER BY request_id, actor"
    )
    assert after == [{"request_id": "with-user", "actor": "<erased>", "user_id": "u-123"}]
    assert await steps_ledgers.count_speaker_rows("acme", ["a"], SP, ch=client) == {}  # type: ignore[arg-type]


async def test_exposure_actor_scrub_two_sagas_resume_and_coordinate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupted scrub from one person-erasure saga must be recognized by a second
    saga for the same originals without writing a duplicate `<erased>` copy, and
    concurrent sagas serialize under the per-namespace scrub lease (or return their
    attempt via `ExposureScrubClaimBusy` when held past the wait)."""
    from server.erasure.app.saga import _gives_back_attempt
    from server.erasure.app.saga_steps import ErasureStepError
    from server.erasure.domain.step_claims import step_holder
    from server.erasure.store import steps_memory

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(steps_memory, "_wait_refresh", nothing)
    monkeypatch.setattr(erasure_mutations, "wait_for_mutation", nothing)

    client = _Counted(tmp_path, *(ddl(t) for t in (*READS, *OTHERS, "knowledge_gaps")))
    client.create(
        "INSERT INTO loom.memory_exposures (ts, org, namespace, actor, user_id, agent,"
        " operation, request_id, returned_keys)"
        " VALUES (now() - 120, 'acme', 'a', 'fay@example.com', 'u-123', 'ag',"
        " 'memory.search', 'with-user', ['k'])",
    )

    real_delete = steps_ledgers.delete_scoped
    interrupted = False

    async def fail_first_saga_before_delete(table: str, *, scope_where: str, **kw: Any) -> int:
        nonlocal interrupted
        if (
            not interrupted
            and table == "loom.memory_exposures"
            and scope_where == steps_ledgers._SPEAKER_EXPOSURE_ACTOR_DELETE_WHERE
        ):
            interrupted = True
            raise RuntimeError("interrupted first saga")
        return await real_delete(table, scope_where=scope_where, **kw)

    monkeypatch.setattr(steps_ledgers, "delete_scoped", fail_first_saga_before_delete)
    keeper = steps_ledgers._lease_client(client)

    with (
        erasure_mutations.saga_scope("saga-first"),
        pytest.raises(RuntimeError, match="interrupted first saga"),
    ):
        await steps_ledgers.delete_speaker_reads("acme", ["a"], SP, ch=client)  # type: ignore[arg-type]

    # Simulate expiry of the crashed first saga's lease before the second saga runs.
    keeper.keys.pop("exposure_actor_scrub/acme/a", None)

    with erasure_mutations.saga_scope("saga-second"):
        await steps_ledgers.delete_speaker_reads("acme", ["a"], SP, ch=client)  # type: ignore[arg-type]

    after_handoff = await client.query_all(
        "SELECT request_id, actor, user_id FROM loom.memory_exposures ORDER BY request_id, actor"
    )
    assert after_handoff == [{"request_id": "with-user", "actor": "<erased>", "user_id": "u-123"}]
    assert await steps_ledgers.count_speaker_rows("acme", ["a"], SP, ch=client) == {}  # type: ignore[arg-type]

    # Concurrent sagas against a fresh original serialize cleanly without duplicate inserts.
    client.create(
        "INSERT INTO loom.memory_exposures (ts, org, namespace, actor, user_id, agent,"
        " operation, request_id, returned_keys)"
        " VALUES (now() - 60, 'acme', 'a', 'fay@example.com', 'u-456', 'ag',"
        " 'memory.search', 'concurrent-req', ['k'])",
    )

    async def run_in_saga(saga_id: str) -> int:
        with erasure_mutations.saga_scope(saga_id):
            return await steps_ledgers.delete_speaker_reads("acme", ["a"], SP, ch=client)  # type: ignore[arg-type]

    await asyncio.gather(run_in_saga("saga-c"), run_in_saga("saga-d"))
    concurrent_rows = await client.query_all(
        "SELECT actor, user_id FROM loom.memory_exposures"
        " WHERE request_id = 'concurrent-req' ORDER BY actor"
    )
    assert concurrent_rows == [{"actor": "<erased>", "user_id": "u-456"}]
    assert await steps_ledgers.count_speaker_rows("acme", ["a"], SP, ch=client) == {}  # type: ignore[arg-type]

    # When another erasure keeps the scrub lease past the wait, the step gives its attempt back.
    client.create(
        "INSERT INTO loom.memory_exposures (ts, org, namespace, actor, user_id, agent,"
        " operation, request_id, returned_keys)"
        " VALUES (now() - 30, 'acme', 'a', 'fay@example.com', 'u-789', 'ag',"
        " 'memory.search', 'contended-req', ['k'])",
    )
    keeper.seed("exposure_actor_scrub/acme/a", step_holder("other-saga", "h:1:abcd"), ttl=60)
    monkeypatch.setattr(steps_ledgers, "_EXPOSURE_SCRUB_CLAIM_WAIT_S", 0.0)
    with erasure_mutations.saga_scope("saga-e"):
        with pytest.raises(steps_ledgers.ExposureScrubClaimBusy) as busy:
            await steps_ledgers.delete_speaker_reads("acme", ["a"], SP, ch=client)  # type: ignore[arg-type]
    assert busy.value.by_erasure is True
    assert _gives_back_attempt(ErasureStepError("speaker.receipts", busy.value)) is True


async def test_exposure_actor_scrub_keeps_late_request_arriving_before_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A buffered exposure row with a distinct `request_id` that lands after the scrub
    insert and before `delete_scoped` must not be deleted by the first pass; the next
    pass rewrites and deletes it so both surviving user records remain."""
    from server.erasure.store import steps_memory

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(steps_memory, "_wait_refresh", nothing)
    monkeypatch.setattr(erasure_mutations, "wait_for_mutation", nothing)

    client = _Counted(tmp_path, *(ddl(t) for t in (*READS, *OTHERS, "knowledge_gaps")))
    client.create(
        "INSERT INTO loom.memory_exposures (ts, org, namespace, actor, user_id, agent,"
        " operation, request_id, returned_keys)"
        " VALUES (now() - 120, 'acme', 'a', 'fay@example.com', 'u-123', 'ag',"
        " 'memory.search', 'with-user', ['k'])",
    )

    real_delete = steps_ledgers.delete_scoped
    injected = False

    async def inject_late_request_before_delete(table: str, *, scope_where: str, **kw: Any) -> int:
        nonlocal injected
        if (
            not injected
            and table == "loom.memory_exposures"
            and scope_where == steps_ledgers._SPEAKER_EXPOSURE_ACTOR_DELETE_WHERE
        ):
            injected = True
            await client.execute(
                "INSERT INTO loom.memory_exposures (ts, org, namespace, actor, user_id,"
                " agent, operation, request_id, returned_keys)"
                " VALUES (now() - 110, 'acme', 'a', 'fay@example.com', 'u-123', 'ag',"
                " 'memory.search', 'late-req', ['k'])"
            )
        return await real_delete(table, scope_where=scope_where, **kw)

    monkeypatch.setattr(steps_ledgers, "delete_scoped", inject_late_request_before_delete)

    assert await steps_ledgers.delete_speaker_reads("acme", ["a"], SP, ch=client) == 1  # type: ignore[arg-type]
    mid = await client.query_all(
        "SELECT request_id, actor, user_id FROM loom.memory_exposures ORDER BY request_id"
    )
    assert mid == [
        {"request_id": "late-req", "actor": "fay@example.com", "user_id": "u-123"},
        {"request_id": "with-user", "actor": "<erased>", "user_id": "u-123"},
    ]

    assert await steps_ledgers.delete_speaker_reads("acme", ["a"], SP, ch=client) == 1  # type: ignore[arg-type]
    after = await client.query_all(
        "SELECT request_id, actor, user_id FROM loom.memory_exposures ORDER BY request_id"
    )
    assert after == [
        {"request_id": "late-req", "actor": "<erased>", "user_id": "u-123"},
        {"request_id": "with-user", "actor": "<erased>", "user_id": "u-123"},
    ]
    assert await steps_ledgers.count_speaker_rows("acme", ["a"], SP, ch=client) == {}  # type: ignore[arg-type]


async def test_exposure_actor_scrub_two_successive_person_erasures_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two exposures in the same second for the same surviving user with default request
    and token IDs and different actors must both survive two successive person erasures,
    including an interrupted retry on the second erasure."""
    from server.erasure.store import steps_memory

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(steps_memory, "_wait_refresh", nothing)
    monkeypatch.setattr(erasure_mutations, "wait_for_mutation", nothing)

    same_second = (datetime.now(UTC) - timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
    client = _Counted(tmp_path, *(ddl(t) for t in (*READS, *OTHERS, "knowledge_gaps")))
    client.create(
        "INSERT INTO loom.memory_exposures (ts, org, namespace, actor, user_id, agent,"
        " operation, returned_keys)"
        f" VALUES ('{same_second}', 'acme', 'a', 'fay@example.com', 'u-123', 'ag',"
        " 'memory.search', ['k']),"
        f" ('{same_second}', 'acme', 'a', 'gil@example.com', 'u-123', 'ag',"
        " 'memory.search', ['k'])",
    )

    fay = ["fay@example.com"]
    gil = ["gil@example.com"]
    first = await steps_ledgers.delete_speaker_reads("acme", ["a"], fay, ch=client)  # type: ignore[arg-type]
    assert first == 1
    after_first = await client.query_all(
        "SELECT actor, user_id FROM loom.memory_exposures ORDER BY actor"
    )
    assert after_first == [
        {"actor": "<erased>", "user_id": "u-123"},
        {"actor": "gil@example.com", "user_id": "u-123"},
    ]

    real_delete = steps_ledgers.delete_scoped
    interrupted = False

    async def fail_once_for_second(table: str, *, scope_where: str, **kw: Any) -> int:
        nonlocal interrupted
        if (
            not interrupted
            and table == "loom.memory_exposures"
            and scope_where == steps_ledgers._SPEAKER_EXPOSURE_ACTOR_DELETE_WHERE
        ):
            interrupted = True
            raise RuntimeError("interrupted second erasure")
        return await real_delete(table, scope_where=scope_where, **kw)

    monkeypatch.setattr(steps_ledgers, "delete_scoped", fail_once_for_second)

    with pytest.raises(RuntimeError, match="interrupted second erasure"):
        await steps_ledgers.delete_speaker_reads("acme", ["a"], gil, ch=client)  # type: ignore[arg-type]

    steps_ledgers._lease_client(client).keys.pop("exposure_actor_scrub/acme/a", None)
    second = await steps_ledgers.delete_speaker_reads("acme", ["a"], gil, ch=client)  # type: ignore[arg-type]
    assert second == 1
    after_second = await client.query_all(
        "SELECT actor, user_id FROM loom.memory_exposures ORDER BY actor"
    )
    assert after_second == [
        {"actor": "<erased>", "user_id": "u-123"},
        {"actor": "<erased>", "user_id": "u-123"},
    ]
    assert await steps_ledgers.count_speaker_rows("acme", ["a"], fay, ch=client) == {}  # type: ignore[arg-type]
    assert await steps_ledgers.count_speaker_rows("acme", ["a"], gil, ch=client) == {}  # type: ignore[arg-type]


async def test_exposure_actor_scrub_keeps_late_token_arriving_before_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two calls in the same second with the default empty `request_id` and distinct
    `token_id` values must both survive when the second lands after confirmation and
    before `delete_scoped`."""
    from server.erasure.store import steps_memory

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(steps_memory, "_wait_refresh", nothing)
    monkeypatch.setattr(erasure_mutations, "wait_for_mutation", nothing)

    same_second = (datetime.now(UTC) - timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
    client = _Counted(tmp_path, *(ddl(t) for t in (*READS, *OTHERS, "knowledge_gaps")))
    client.create(
        "INSERT INTO loom.memory_exposures (ts, org, namespace, actor, token_id, user_id,"
        " agent, operation, returned_keys)"
        f" VALUES ('{same_second}', 'acme', 'a', 'fay@example.com', 'first', 'u-123',"
        " 'ag', 'memory.search', ['k'])",
    )

    real_delete = steps_ledgers.delete_scoped
    injected = False

    async def inject_second_token_before_delete(table: str, *, scope_where: str, **kw: Any) -> int:
        nonlocal injected
        if (
            not injected
            and table == "loom.memory_exposures"
            and scope_where == steps_ledgers._SPEAKER_EXPOSURE_ACTOR_DELETE_WHERE
        ):
            injected = True
            await client.execute(
                "INSERT INTO loom.memory_exposures (ts, org, namespace, actor, token_id,"
                " user_id, agent, operation, returned_keys)"
                f" VALUES ('{same_second}', 'acme', 'a', 'fay@example.com', 'second',"
                " 'u-123', 'ag', 'memory.search', ['k'])"
            )
        return await real_delete(table, scope_where=scope_where, **kw)

    monkeypatch.setattr(steps_ledgers, "delete_scoped", inject_second_token_before_delete)

    first = await steps_ledgers.delete_speaker_reads("acme", ["a"], SP, ch=client)  # type: ignore[arg-type]
    assert first == 1
    mid = await client.query_all(
        "SELECT actor, token_id, user_id FROM loom.memory_exposures ORDER BY actor, token_id"
    )
    assert len(mid) == 2
    assert mid[0]["actor"] == "<erased>" and mid[0]["user_id"] == "u-123"
    assert mid[1] == {"actor": "fay@example.com", "token_id": "second", "user_id": "u-123"}

    second = await steps_ledgers.delete_speaker_reads("acme", ["a"], SP, ch=client)  # type: ignore[arg-type]
    assert second == 1
    after = await client.query_all(
        "SELECT actor, user_id FROM loom.memory_exposures ORDER BY actor"
    )
    assert after == [
        {"actor": "<erased>", "user_id": "u-123"},
        {"actor": "<erased>", "user_id": "u-123"},
    ]
    assert await steps_ledgers.count_speaker_rows("acme", ["a"], SP, ch=client) == {}  # type: ignore[arg-type]


async def test_exposure_actor_scrub_keeps_late_same_token_and_request_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two calls in the same second with the same `token_id` and reused `request_id`
    carry distinct `exposure_id` values so a late arrival between confirmation and
    `delete_scoped` survives for the next pass."""
    from server.erasure.store import steps_memory

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(steps_memory, "_wait_refresh", nothing)
    monkeypatch.setattr(erasure_mutations, "wait_for_mutation", nothing)

    same_second = (datetime.now(UTC) - timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
    first_id = "11111111-1111-4111-8111-111111111111"
    second_id = "22222222-2222-4222-8222-222222222222"
    client = _Counted(tmp_path, *(ddl(t) for t in (*READS, *OTHERS, "knowledge_gaps")))
    client.create(
        "INSERT INTO loom.memory_exposures (exposure_id, ts, org, namespace, actor,"
        " token_id, user_id, agent, operation, request_id, returned_keys)"
        f" VALUES ('{first_id}', '{same_second}', 'acme', 'a', 'fay@example.com',"
        " 'first', 'u-123', 'ag', 'memory.search', 'reused', ['k'])",
    )

    real_delete = steps_ledgers.delete_scoped
    injected = False

    async def inject_same_token_before_delete(table: str, *, scope_where: str, **kw: Any) -> int:
        nonlocal injected
        if (
            not injected
            and table == "loom.memory_exposures"
            and scope_where == steps_ledgers._SPEAKER_EXPOSURE_ACTOR_DELETE_WHERE
        ):
            injected = True
            await client.execute(
                "INSERT INTO loom.memory_exposures (exposure_id, ts, org, namespace, actor,"
                " token_id, user_id, agent, operation, request_id, returned_keys)"
                f" VALUES ('{second_id}', '{same_second}', 'acme', 'a', 'fay@example.com',"
                " 'first', 'u-123', 'ag', 'memory.search', 'reused', ['k'])"
            )
        return await real_delete(table, scope_where=scope_where, **kw)

    monkeypatch.setattr(steps_ledgers, "delete_scoped", inject_same_token_before_delete)

    first = await steps_ledgers.delete_speaker_reads("acme", ["a"], SP, ch=client)  # type: ignore[arg-type]
    assert first == 1
    mid = await client.query_all(
        "SELECT toString(exposure_id) AS id, actor, user_id FROM loom.memory_exposures ORDER BY id"
    )
    assert mid == [
        {"id": first_id, "actor": "<erased>", "user_id": "u-123"},
        {"id": second_id, "actor": "fay@example.com", "user_id": "u-123"},
    ]

    second = await steps_ledgers.delete_speaker_reads("acme", ["a"], SP, ch=client)  # type: ignore[arg-type]
    assert second == 1
    after = await client.query_all(
        "SELECT toString(exposure_id) AS id, actor, user_id FROM loom.memory_exposures ORDER BY id"
    )
    assert after == [
        {"id": first_id, "actor": "<erased>", "user_id": "u-123"},
        {"id": second_id, "actor": "<erased>", "user_id": "u-123"},
    ]
    assert await steps_ledgers.count_speaker_rows("acme", ["a"], SP, ch=client) == {}  # type: ignore[arg-type]


async def test_exposure_actor_scrub_defers_while_legacy_writer_is_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While an older replica without explicit `exposure_id` writes is live, two calls
    in the same second with the same `token_id` and `request_id` share the column default.
    The rewrite defers with `rollout_incomplete` without deleting either row; once every
    live replica is upgraded, retrying scrubs both identical legacy rows cleanly."""
    from server.core.errors import OverloadedError
    from server.erasure.store import steps_memory

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(steps_memory, "_wait_refresh", nothing)
    monkeypatch.setattr(erasure_mutations, "wait_for_mutation", nothing)
    fleet = _fleet.heartbeats(monkeypatch, EXPOSURE_ID_MIGRATION - 1)

    same_second = (datetime.now(UTC) - timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
    client = _Counted(tmp_path, *(ddl(t) for t in (*READS, *OTHERS, "knowledge_gaps")))
    legacy_tuple = (
        f"('{same_second}', 'acme', 'a', 'fay@example.com',"
        " 'first', 'u-123', 'ag', 'memory.search', 'reused', ['k'])"
    )
    legacy_insert = (
        "INSERT INTO loom.memory_exposures (ts, org, namespace, actor,"
        " token_id, user_id, agent, operation, request_id, returned_keys)"
        f" VALUES {legacy_tuple}, {legacy_tuple}"
    )
    client.create(legacy_insert, _exposure_breadth("a", "fay@example.com"))

    with pytest.raises(OverloadedError) as refused:
        await steps_ledgers.delete_speaker_reads("acme", ["a"], SP, ch=client)  # type: ignore[arg-type]
    assert refused.value.extra.get("reason") == "rollout_incomplete"
    during = await client.query_all(
        "SELECT actor, user_id FROM loom.memory_exposures ORDER BY actor"
    )
    assert during == [
        {"actor": "fay@example.com", "user_id": "u-123"},
        {"actor": "fay@example.com", "user_id": "u-123"},
    ]

    fleet[0] = EXPOSURE_ID_MIGRATION
    scrub_params = {"ns": ["a"], "sp": sorted(set(SP))}
    scrub_token = steps_ledgers._exposure_scrub_token("acme", scrub_params)
    # Model an interrupted insert that wrote one `<erased>` copy for two identical legacy
    # originals sharing `exposure_id`: it must not confirm or delete both originals early.
    await client.execute(
        "INSERT INTO loom.memory_exposures (exposure_id, ts, org, namespace, actor,"
        " token_id, user_id, agent, operation, request_id, returned_keys)"
        f" SELECT exposure_id, ts, org, namespace, '<erased>', '{scrub_token}', user_id,"
        " agent, operation, request_id, returned_keys FROM loom.memory_exposures LIMIT 1"
    )
    assert (
        await client.query_all(
            steps_ledgers._SPEAKER_EXPOSURE_CONFIRMED_IDS,
            {"org": "acme", "scrub_token": scrub_token, **scrub_params},
        )
        == []
    )
    scrubbed = await steps_ledgers.delete_speaker_reads("acme", ["a"], SP, ch=client)  # type: ignore[arg-type]
    assert scrubbed == 3
    after = await client.query_all(
        "SELECT actor, user_id FROM loom.memory_exposures ORDER BY actor"
    )
    assert after == [
        {"actor": "<erased>", "user_id": "u-123"},
        {"actor": "<erased>", "user_id": "u-123"},
    ]
    assert await steps_ledgers.count_speaker_rows("acme", ["a"], SP, ch=client) == {}  # type: ignore[arg-type]


async def test_exposure_actor_scrub_matches_surviving_fields_per_shared_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two legacy rows that share the default `exposure_id` (differing only in
    `returned_keys`, which the default hash excludes) must be matched by all surviving
    fields so one `<erased>` copy confirms neither until every copy is written."""
    from server.erasure.store import steps_memory

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(steps_memory, "_wait_refresh", nothing)
    monkeypatch.setattr(erasure_mutations, "wait_for_mutation", nothing)

    same_second = (datetime.now(UTC) - timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
    client = _Counted(tmp_path, *(ddl(t) for t in (*READS, *OTHERS, "knowledge_gaps")))
    client.create(
        "INSERT INTO loom.memory_exposures (ts, org, namespace, actor,"
        " token_id, user_id, agent, operation, request_id, returned_keys)"
        f" VALUES ('{same_second}', 'acme', 'a', 'fay@example.com',"
        " 'first', 'u-123', 'ag', 'memory.search', 'reused', ['k1']),"
        f" ('{same_second}', 'acme', 'a', 'fay@example.com',"
        " 'first', 'u-123', 'ag', 'memory.search', 'reused', ['k2'])",
    )
    scrub_params = {"ns": ["a"], "sp": sorted(set(SP))}
    scrub_token = steps_ledgers._exposure_scrub_token("acme", scrub_params)
    await client.execute(
        "INSERT INTO loom.memory_exposures (exposure_id, ts, org, namespace, actor,"
        " token_id, user_id, agent, operation, request_id, returned_keys)"
        f" SELECT exposure_id, ts, org, namespace, '<erased>', '{scrub_token}', user_id,"
        " agent, operation, request_id, returned_keys FROM loom.memory_exposures"
        " WHERE returned_keys = ['k1']"
    )
    assert (
        await client.query_all(
            steps_ledgers._SPEAKER_EXPOSURE_CONFIRMED_IDS,
            {"org": "acme", "scrub_token": scrub_token, **scrub_params},
        )
        == []
    )
    assert await steps_ledgers.delete_speaker_reads("acme", ["a"], SP, ch=client) == 2  # type: ignore[arg-type]
    after = await client.query_all(
        "SELECT actor, user_id, returned_keys FROM loom.memory_exposures ORDER BY returned_keys"
    )
    assert after == [
        {"actor": "<erased>", "user_id": "u-123", "returned_keys": ["k1"]},
        {"actor": "<erased>", "user_id": "u-123", "returned_keys": ["k2"]},
    ]
    assert await steps_ledgers.count_speaker_rows("acme", ["a"], SP, ch=client) == {}  # type: ignore[arg-type]


async def test_the_census_counts_read_records_stamped_up_to_the_recorded_second(
    tmp_path: Path,
) -> None:
    """A person still being served after the step adds read records: the census counts
    those stamped up to the second the erasure was recorded in, that second included, and
    none stamped later."""
    recorded = datetime.now(UTC).replace(microsecond=250000)
    client = KeptCH(tmp_path, *(ddl(t) for t in (*READS, *OTHERS)))
    for i, at in enumerate((recorded.replace(microsecond=900000), recorded + timedelta(seconds=1))):
        ms = f"'{at:%Y-%m-%d %H:%M:%S.%f}'"
        client.create(
            "INSERT INTO loom.run_reads (org, run_key, kind, namespace, actor, subjects,"
            f" first_read_at, expires_at) VALUES ('acme', 'r{i}', 'read', 'a',"
            f" 'fay@example.com', ['fay@example.com'], {ms}, now() + 86400)",
            "INSERT INTO loom.answer_feedback (answered_at, ts, org, namespace, run_id, kind,"
            f" user_id, namespaces_read) VALUES ({ms}, {ms}, 'acme', 'a', 'r{i}', 'answer',"
            " 'fay@example.com', ['a'])",
            "INSERT INTO loom.search_misses (ts, miss_id, org, namespace, asker, normalized)"
            f" VALUES ('{at:%Y-%m-%d %H:%M:%S}', 'm{i}', 'acme', 'a', 'fay@example.com', 'q')",
            "INSERT INTO loom.memory_exposures (ts, org, namespace, actor, operation,"
            f" returned_keys) VALUES ('{at:%Y-%m-%d %H:%M:%S}', 'acme', 'a', 'fay@example.com',"
            " 'memory.search', ['k'])",
            "INSERT INTO loom.memory_exposure_breadth_hourly (hour, org, namespace, actor, agent,"
            f" ts_hwm) VALUES (toStartOfHour(toDateTime64({ms}, 3)), 'acme', 'a',"
            f" 'fay@example.com', 'ag', {ms})",
            "INSERT INTO loom.search_trace_log (ts, org, namespace, agent, query, actor)"
            f" VALUES ('{at:%Y-%m-%d %H:%M:%S}', 'acme', 'a', 'ag', 'q{i}',"
            " 'process:fay@example.com')",
        )
    with erasure_mutations.recorded_scope(recorded):
        got = await steps_ledgers.count_speaker_rows("acme", ["a"], SP, ch=client)  # type: ignore[arg-type]
    assert got == {f"loom.{t}": 1 for t in READS}


async def test_a_trace_row_served_before_the_recorded_second_counts_when_it_lands_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a trace row takes its `ts` from its insert (`DEFAULT now()`): the row is
    written after the response, so one for a search served before the erasure was recorded
    could land after `speaker.receipts` ran, stamped past the recorded second, and the
    census would let the erasure complete with the query kept for the table's TTL. The row
    carries the time it was built, and it lands here after that second."""
    served = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=0, tzinfo=None)
    monkeypatch.setattr(telemetry, "naive_utc_now", lambda: served)
    monkeypatch.setattr(telemetry, "_reader_actor", lambda: "process:fay@example.com")
    search = MemorySearchInput(org="acme", namespace="a", agent="ag", query="q")
    row = telemetry._build_trace_row(
        search, SimpleNamespace(results=[]), SimpleNamespace(model_name=""), 5
    )
    client = KeptCH(tmp_path, *(ddl(t) for t in (*READS, *OTHERS)))
    # The columns the census reads, as built (a row with no `ts` lands with the column's
    # default): the local insert infers each column's type from the row, and an empty map
    # cannot be inferred.
    census = ("ts", "org", "namespace", "agent", "query", "actor")
    landed = {k: row[k] for k in census if k in row}
    await client.insert("loom.search_trace_log", [landed])
    with erasure_mutations.recorded_scope(served.replace(tzinfo=UTC) + timedelta(seconds=1)):
        got = await steps_ledgers.count_speaker_rows("acme", ["a"], SP, ch=client)  # type: ignore[arg-type]
    assert got == {"loom.search_trace_log": 1}
    assert row["ts"] == served


async def test_user_erasure_for_erased_sentinel_keeps_scrubbed_exposures_and_rollup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a person erasure rewrites `actor` to `ERASED` on surviving exposures for
    other users, a `user_id` erasure for `ERASED` (whose `folded_spellings` contains
    `ERASED`) must not delete those surviving rows or the `ERASED` hourly rollup row,
    while still deleting rows whose `user_id` is literally `ERASED`."""
    from server.erasure.store import steps_memory

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(steps_memory, "_wait_refresh", nothing)
    monkeypatch.setattr(erasure_mutations, "wait_for_mutation", nothing)

    refresh = (
        "INSERT INTO loom.memory_exposure_breadth_hourly"
        " SELECT toStartOfHour(ts) AS hour, org, namespace, actor, agent,"
        " uniqExactState(k) AS keys_state, uniqExactState(request_id) AS calls_state,"
        " max(ts) AS ts_hwm FROM loom.memory_exposures ARRAY JOIN returned_keys AS k"
        " WHERE (ts > (SELECT max(ts_hwm) FROM loom.memory_exposure_breadth_hourly))"
        " AND (ts <= (now64(3) - toIntervalSecond(10)))"
        " GROUP BY hour, org, namespace, actor, agent"
    )
    client = _Counted(tmp_path, *(ddl(t) for t in (*READS, *OTHERS, "knowledge_gaps")))
    client.create(
        "INSERT INTO loom.memory_exposures (ts, org, namespace, actor, user_id, agent,"
        " operation, request_id, returned_keys)"
        " VALUES (now() - 120, 'acme', 'a', 'fay@example.com', 'alice', 'ag',"
        " 'memory.search', 'alice-row', ['k1']),"
        " (now() - 120, 'acme', 'a', 'fay@example.com', 'bob', 'ag',"
        " 'memory.search', 'bob-row', ['k2']),"
        " (now() - 120, 'acme', 'a', 'other-actor', '<erased>', 'ag',"
        " 'memory.search', 'erased-uid-row', ['k3'])"
    )
    await steps_ledgers.delete_speaker_reads("acme", ["a"], SP, ch=client)  # type: ignore[arg-type]
    await client.execute(refresh)

    deleted = await steps_ledgers.delete_memory_exposures_by_user(
        "acme",
        ERASED,
        [ERASED],
        ch=client,  # type: ignore[arg-type]
    )
    assert deleted == 1
    kept_exposures = await client.query_all(
        "SELECT request_id, actor, user_id FROM loom.memory_exposures ORDER BY request_id"
    )
    assert kept_exposures == [
        {"request_id": "alice-row", "actor": "<erased>", "user_id": "alice"},
        {"request_id": "bob-row", "actor": "<erased>", "user_id": "bob"},
    ]
    kept_rollup = await client.query_all(
        "SELECT actor FROM loom.memory_exposure_breadth_hourly ORDER BY actor"
    )
    assert kept_rollup == [{"actor": "<erased>"}, {"actor": "other-actor"}]

    census_params = {
        "org": "acme",
        "uid": ERASED,
        "spellings": [ERASED],
        "recorded_at": datetime.now(UTC).replace(tzinfo=None),
    }
    exp_left = await client.query_one(
        f"SELECT count() AS n FROM loom.memory_exposures"
        f" WHERE org = {{org:String}} AND {predicates.EXPOSURE_USER_UP_TO}",
        census_params,
    )
    br_left = await client.query_one(
        f"SELECT count() AS n FROM loom.memory_exposure_breadth_hourly"
        f" WHERE org = {{org:String}} AND {predicates.EXPOSURE_BREADTH_READER_UP_TO}",
        census_params,
    )
    assert int((exp_left or {})["n"]) == 0
    assert int((br_left or {})["n"]) == 0
