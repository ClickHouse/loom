"""The session erasure scope: one session's raw turns of one namespace, erased alone.

The request and its ledger round trip, which readers wait for a session saga (memory
intake of that session only), the saga's steps and census, its resume, and the name a
namespace's open session saga keeps in use. CH-free but for the clickhouse-local cases.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from server.cli import hygiene, instance_export
from server.core.ch import driver_params
from server.core.errors import BackendUnavailableError, GovernanceOutboxUnavailable
from server.core.errors import ValidationError as LoomValidationError
from server.core.vectors.index.classes import key_text
from server.erasure.api.erasure import ErasureExportInput, ErasureRequestInput
from server.erasure.app import handlers, ledger_reads, replay, saga
from server.erasure.app.saga_steps import PG_AUTHORITY_STEPS, SESSION_STEPS
from server.erasure.domain.failure_reason import ABANDONED_REASON_PREFIX
from server.erasure.domain.ledger_sql import (
    UNFINISHED_REACHING,
    UNFINISHED_SINCE,
    unfinished_reaching_params,
)
from server.erasure.domain.scopes import (
    SESSION_SHADOW_TABLES,
    SESSION_TABLES,
    census_scope_type,
    may_cover,
    may_cover_intake,
    parse_session_scope,
)
from server.erasure.store import census as erasure_census
from server.erasure.store import ledger as erasure_ledger
from server.erasure.store.predicates import table_session_pred
from server.erasure.workers import recovery
from server.identity.store import namespace_census
from server.knowledge.domain.session_refs import NO_SESSION
from server.memory.store import code_links, conflict_resolver, refusals
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl
from tests.unit.erasure_saga_stub import saga_runner

ORG = "o"
NS = "team"
# The steps a ClickHouse-only session saga runs.
STEP_NAMES = [name for name, _ in SESSION_STEPS if name not in PG_AUTHORITY_STEPS]
# The session's tables a ClickHouse-only saga deletes and counts: the message state
# projection is the Postgres authority's alone.
CH_SESSION_TABLES = {t: c for t, c in SESSION_TABLES.items() if t != "loom.conversation_states"}
# The conversation graph and its staging table, which count a session's turns by their key.
GRAPH_TABLES = ("loom.conversations_hnsw", "loom.conversations_hnsw_staging")
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")


def _scope(namespace: str = NS, session_id: str = "s1") -> str:
    return json.dumps({"namespace": namespace, "session_id": session_id}, sort_keys=True)


def _request(scope_value: str, **over: Any) -> ErasureRequestInput:
    return ErasureRequestInput(
        org=ORG, scope_type="session", scope_value=scope_value, requester="r", **over
    )


# ---------------------------------------------------------------- the request


@pytest.mark.parametrize("session_id", ["-", ""])
def test_sentinel_session_id_refused(session_id: str) -> None:
    with pytest.raises(ValidationError, match=NO_SESSION):
        _request(_scope(session_id=session_id))


def test_a_session_scope_holding_a_lone_surrogate_is_refused() -> None:
    """Fails when a scope value UTF-8 cannot encode validates: no ledger row can hold it."""
    with pytest.raises(ValidationError, match="lone surrogate"):
        _request('{"namespace": "team", "session_id": "s\ud800"}')


@pytest.mark.parametrize(
    "scope_value",
    [
        _scope(session_id="s\ud800"),
        _scope(session_id="-\ud800"),
        _scope(namespace=f"{NS}\udfff"),
    ],
    ids=["session id", "a dash and a surrogate", "namespace"],
)
async def test_a_request_for_a_session_spelling_a_lone_surrogate_is_refused(
    monkeypatch: pytest.MonkeyPatch, scope_value: str
) -> None:
    """Fails when `erasure.request` registers a saga for a session id or namespace that
    the scope's own JSON spells as an escape and UTF-8 cannot encode: no statement can
    bind it, so the saga could not finish. The refusal names the field, never the value."""
    begun: list[Any] = []

    async def _begin(input: Any, **_: Any) -> None:
        begun.append(input)

    monkeypatch.setattr(handlers, "begin_erasure", _begin)
    assert scope_value.isascii()
    with pytest.raises(LoomValidationError) as refused:
        await handlers.handle_erasure_request(_request(scope_value))
    detail = refused.value.to_detail()
    assert detail["code"] == "VALIDATION_FAILED" and detail["field"] == "scope_value"
    assert "lone surrogate" in detail["message"] and detail["message"].isascii()
    assert begun == []
    # The parser reads the scope as written, which a stored row needs.
    scope = parse_session_scope(scope_value)
    assert {"namespace": scope.namespace, "session_id": scope.session_id} == json.loads(scope_value)


@pytest.mark.parametrize(
    "scope_value",
    [
        json.dumps({"namespace": NS}),
        json.dumps({"namespace": NS, "session_id": "s1", "purge": False}),
        json.dumps({"namespace": "", "session_id": "s1"}),
        json.dumps({"namespace": NS, "session_id": 7}),
        json.dumps([NS, "s1"]),
        "team/s1",
        _scope(session_id="s" * 257),
        _scope(namespace="acl-" + "a" * 24),
    ],
)
def test_a_session_scope_names_one_session_of_one_namespace(scope_value: str) -> None:
    with pytest.raises(ValidationError, match="session scope_value"):
        _request(scope_value)


def test_a_session_scope_keeps_the_default_external_only() -> None:
    assert _request(_scope()).external
    with pytest.raises(ValidationError, match="external=false"):
        _request(_scope(), external=False)


def test_there_is_no_session_export() -> None:
    with pytest.raises(ValidationError):
        ErasureExportInput(org=ORG, scope_type="session", scope_value=_scope(), requester="r")  # type: ignore[arg-type]


def test_session_input_round_trips_from_ledger_row() -> None:
    """The recovery worker, `loom reconcile` and `erasure-re-verify` rebuild the request
    from its ledger row, and each passes the validator with the scope as written."""
    row = {
        "id": "e1",
        "org": ORG,
        "scope_type": "session",
        "scope_value": _scope(),
        "requester": "human:alice",
        "urgency": "normal",
        "purge": True,
        "mirror_marked": False,
        "requested_at": datetime(2026, 1, 2),
    }
    rebuilt = [
        saga.input_from_ledger_row(row),
        replay._request(row)[0],
        hygiene._re_verify_input(row, skip_external=False),
    ]
    for input in rebuilt:
        assert (input.scope_type, input.scope_value, input.requester) == (
            "session",
            _scope(),
            "human:alice",
        )


def test_a_session_scope_is_counted_as_itself() -> None:
    assert census_scope_type("session") == "session"
    assert census_scope_type("user_id") == "user_id"
    assert census_scope_type("namespace_list") == "namespace"


# ---------------------------------------------------------------- who waits for it


def test_may_cover_false() -> None:
    """A session saga deletes raw turns, which no reader `may_cover` serves waits for."""
    assert not may_cover("session", _scope(), NS)
    assert may_cover("namespace", NS, NS)


@pytest.mark.parametrize(
    ("scope_value", "namespace", "sessions", "covers"),
    [
        (_scope(), NS, {"s1"}, True),
        (_scope(), NS, {"s1", "s2"}, True),
        (_scope(), NS, {"s2"}, False),
        (_scope(), "other", {"s1"}, False),
        (_scope(), NS, set(), False),
        ("{", NS, set(), True),  # unreadable: every row waits
    ],
)
def test_may_cover_intake(
    scope_value: str, namespace: str, sessions: set[str], covers: bool
) -> None:
    assert may_cover_intake("session", scope_value, namespace, sessions) is covers


def test_may_cover_intake_reads_any_other_scope_as_may_cover() -> None:
    assert may_cover_intake("namespace", NS, NS, set())
    assert not may_cover_intake("namespace", "other", NS, {"s1"})
    assert may_cover_intake("user_id", "u", NS, set())


def _policy_row(session_id: str, namespace: str = NS) -> dict[str, Any]:
    identity = {
        "org": ORG,
        "namespace": namespace,
        "agent": "a",
        "user_id": "u",
        "session_id": session_id,
        "memory_key": "k",
    }
    return refusals.content_policy_row(identity, "User drinks green tea.")


async def _open_session_saga(ch: KeptCH, scope_value: str, *, days_ago: float = 0) -> None:
    await ch.execute(
        "INSERT INTO loom.erasure_requests"
        " (id, org, scope_type, scope_value, requester, status, requested_at)"
        " VALUES (generateUUIDv4(), {org:String}, 'session', {v:String}, 'r', 'in_progress',"
        " now() - toIntervalSecond({ago:UInt32}))",
        {"org": ORG, "v": scope_value, "ago": int(days_ago * 86400)},
    )


@needs_clickhouse
async def test_teammate_intake_not_fenced(tmp_path: Path) -> None:
    """While a session saga runs, a write of another session of the namespace, or of
    another namespace, passes; a late write of the session itself (a replay of its turns)
    waits, so the saga leaves no evidence behind."""
    ch = KeptCH(tmp_path, ddl("memory_refusals"), ddl("erasure_requests"))
    await _open_session_saga(ch, _scope())
    await refusals.check_clickhouse(ch, [_policy_row("s2")])
    await refusals.check_clickhouse(ch, [_policy_row("s1", namespace="other")])
    await refusals.check_clickhouse(ch, [_policy_row("-")])
    with pytest.raises(BackendUnavailableError, match="waits for an unfinished erasure"):
        await refusals.check_clickhouse(ch, [_policy_row("s2"), _policy_row("s1")])


@needs_clickhouse
async def test_other_namespace_sagas_never_fill_the_page(tmp_path: Path) -> None:
    """The ClickHouse ledger read leaves out other namespaces' session sagas, so any number
    of them lets a write through."""
    ch = KeptCH(tmp_path, ddl("memory_refusals"), ddl("erasure_requests"))
    await ch.execute(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, status)"
        " SELECT generateUUIDv4(number), 'o', 'session',"
        ' concat(\'{"namespace": "other-\', toString(number), \'", "session_id": "s1"}\'),'
        " 'r', 'queued' FROM numbers({n:UInt32})",
        {"n": refusals._ERASURE_ROWS + 1},
    )
    await refusals.check_clickhouse(ch, [_policy_row("s1")])


@needs_clickhouse
async def test_a_finished_session_saga_stops_fencing(tmp_path: Path) -> None:
    """The ledger read filters scope before FINAL and status after it: a saga whose newest
    checkpoint is `completed` holds back nothing, though an older one was `in_progress`."""
    ch = KeptCH(tmp_path, ddl("memory_refusals"), ddl("erasure_requests"))
    await ch.execute(
        "INSERT INTO loom.erasure_requests"
        " (id, org, scope_type, scope_value, requester, status, version)"
        " SELECT toUUID('00000000-0000-0000-0000-000000000001'), {org:String}, 'session',"
        " {v:String}, 'r', status, version"
        " FROM values('status String, version UInt64', ('in_progress', 1), ('completed', 2))",
        {"org": ORG, "v": _scope()},
    )
    await refusals.check_clickhouse(ch, [_policy_row("s1")])


@needs_clickhouse
@pytest.mark.parametrize("postgres", [False, True])
async def test_a_delete_of_the_session_reuses_no_checkpoint_the_apply_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """The checkpoint of every step `loom restore-carry apply` writes before its receipt
    stands for a run that deletes nothing, so a delete of the session does not take it as
    its saga, under the Postgres authority too, which a deployment may move to after the
    apply and whose sagas run steps of its own; an apply's checkpoint naming fewer steps,
    a failed run of the apply's, and a checkpoint of every step by another actor are sagas
    that still delete."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    ch = KeptCH(tmp_path, ddl("erasure_requests"))
    applier = f"{erasure_ledger.APPLY_ACTOR_PREFIX}2026-01-09T12:00:00+00:00"

    async def saga_row(
        erasure_id: str, actor: str, steps: list[str], status: str = "in_progress"
    ) -> None:
        await ch.execute(
            "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester,"
            " actor, status, steps_completed, requested_at) VALUES (toUUID({id:String}),"
            " {org:String}, 'session', {v:String}, 'r', {actor:String}, {status:String},"
            " {steps:Array(String)}, now())",
            {
                "id": erasure_id,
                "org": ORG,
                "v": _scope(),
                "actor": actor,
                "steps": steps,
                "status": status,
            },
        )

    async def open_ids() -> set[str]:
        rows = await erasure_ledger.open_session_sagas(ORG, NS, "s1", requester="r", ch=ch)
        return {str(r["erasure_id"]) for r in rows}

    carried = "00000000-0000-0000-0000-00000000000a"
    await saga_row(carried, applier, STEP_NAMES)
    assert await open_ids() == set()
    fewer = "00000000-0000-0000-0000-00000000000b"
    every = "00000000-0000-0000-0000-00000000000c"
    failed = "00000000-0000-0000-0000-00000000000d"
    await saga_row(fewer, applier, STEP_NAMES[:1])
    await saga_row(every, "human:admin", STEP_NAMES)
    await saga_row(failed, applier, STEP_NAMES, status="failed")
    assert await open_ids() == {fewer, every, failed}


class _PgLedger:
    """A Postgres connection whose ledger read lists the given unfinished erasures, as its
    statement would, and whose refusal table matches nothing."""

    def __init__(self, *erasures: tuple[str, str]) -> None:
        self.erasures = erasures

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        # Only a session's value is read as JSON, inside its own CASE branch.
        assert "WHEN 'session' THEN scope_value::jsonb->>'namespace' = $7" in sql
        return [{"units": -1, "erasure_type": t, "erasure_value": v} for t, v in self.erasures]


async def test_the_postgres_ledger_read_waits_for_the_session_s_own_rows_only() -> None:
    conn = _PgLedger(("session", _scope()))
    await refusals.check_postgres(conn, [_policy_row("s2")])
    with pytest.raises(BackendUnavailableError, match="waits for an unfinished erasure"):
        await refusals.check_postgres(conn, [_policy_row("s1")])


@needs_clickhouse
async def test_unfinished_reaching_skips_session_rows() -> None:
    """The past-time and code-index readers wait for every scope that may reach their
    namespace but a session's."""
    sagas = [
        ("namespace", NS),
        ("user_id", "u"),
        ("namespace_list", '["team"]'),
        ("session", _scope()),
    ]
    params = unfinished_reaching_params(ORG, NS, "u", 0, 0)
    rows = await LocalCH().query_all(
        "SELECT scope_type FROM (SELECT 'o' AS org, tupleElement(s, 1) AS scope_type,"
        " tupleElement(s, 2) AS scope_value, 'queued' AS status, '' AS failure_reason,"
        " CAST(NULL AS Nullable(DateTime)) AS completed_at"
        " FROM (SELECT arrayJoin({sagas:Array(Tuple(String, String))}) AS s))"
        f" WHERE {UNFINISHED_REACHING}",
        {**params, "sagas": sagas},
    )
    assert sorted(r["scope_type"] for r in rows) == ["namespace", "namespace_list", "user_id"]


@needs_clickhouse
async def test_session_saga_does_not_pause_conflict_resolver(tmp_path: Path) -> None:
    """Nor the projection repair, which reads the same orgs, nor the code-link and
    instruction sweeps: a session saga removes no memory row."""
    ch = KeptCH(tmp_path, ddl("erasure_requests"))
    await _open_session_saga(ch, _scope())
    assert not await conflict_resolver.under_erasure(ORG, ch=ch)  # type: ignore[arg-type]
    assert await code_links.erasing_orgs(ch, [ORG]) == set()  # type: ignore[arg-type]
    await ch.execute(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, status)"
        " VALUES (generateUUIDv4(), 'o', 'namespace', 'team', 'r', 'in_progress')"
    )
    assert await conflict_resolver.under_erasure(ORG, ch=ch)  # type: ignore[arg-type]
    assert await code_links.erasing_orgs(ch, [ORG]) == {ORG}  # type: ignore[arg-type]


@needs_clickhouse
async def test_the_answer_cache_and_originals_never_wait_for_a_session_saga(
    tmp_path: Path,
) -> None:
    ch = KeptCH(tmp_path, ddl("erasure_requests"))
    await _open_session_saga(ch, _scope())
    assert await erasure_ledger.unfinished_since(ORG, since_s=0, margin_s=0, ch=ch) == []  # type: ignore[arg-type]


@needs_clickhouse
async def test_an_org_fence_can_leave_an_abandoned_saga_out(tmp_path: Path) -> None:
    """Fails when `skip_abandoned` keeps a saga the recovery worker gave up on, or drops
    a failed one it will still resume."""
    ch = KeptCH(tmp_path, ddl("erasure_requests"))
    await ch.execute(
        "INSERT INTO loom.erasure_requests"
        " (id, org, scope_type, scope_value, requester, status, failure_reason) VALUES"
        " (generateUUIDv4(), {org:String}, 'namespace', 'gone', 'r', 'failed', {reason:String}),"
        " (generateUUIDv4(), {org:String}, 'namespace', 'retry', 'r', 'failed', 'a step failed')",
        {"org": ORG, "reason": ABANDONED_REASON_PREFIX + "5)"},
    )

    async def unfinished(skip_abandoned: bool) -> list[str]:
        rows = await erasure_ledger.unfinished_since(
            ORG,
            since_s=0,
            margin_s=0,
            skip_abandoned=skip_abandoned,
            ch=ch,
        )
        return sorted(str(r["scope_value"]) for r in rows)

    assert await unfinished(False) == ["gone", "retry"]
    assert await unfinished(True) == ["retry"]


def test_the_fence_bound_subtracts_the_margin_before_the_conversion() -> None:
    """A completed erasure is compared with the reader's start less the clock margin, one
    number of seconds that is never below the epoch, converted once."""
    assert (
        "completed_at >= fromUnixTimestamp(greatest({since:Int64} - {margin:UInt32}, 0))"
        in UNFINISHED_SINCE
    )
    assert "INTERVAL" not in UNFINISHED_SINCE
    assert UNFINISHED_SINCE in UNFINISHED_REACHING


# The clock margin the cases below read with.
_MARGIN_S = 60


@needs_clickhouse
@pytest.mark.parametrize(
    ("from_completion", "start_s", "read"),
    [
        (False, 0, True),  # a reader from the epoch reads every completed erasure
        (False, _MARGIN_S - 1, True),  # a start below the margin too
        (True, _MARGIN_S, True),  # completed at the start less the margin
        (True, _MARGIN_S + 1, False),  # completed a second before that
    ],
)
async def test_a_completed_erasure_is_read_from_the_start_less_the_margin(
    tmp_path: Path, from_completion: bool, start_s: int, read: bool
) -> None:
    """Fails when a fence statement leaves out an erasure that completed at or after its
    reader's start less the margin, a start at the epoch included, or keeps one that
    completed before it."""
    # Stamped from the real clock, ten minutes back: a merge drops a row past the ledger's
    # TTL, which no clock seam reaches.
    completed_s = int(time.time()) - 600
    since_s = start_s + (completed_s if from_completion else 0)
    ch = KeptCH(tmp_path, ddl("erasure_requests"))
    await ch.execute(
        "INSERT INTO loom.erasure_requests"
        " (id, org, scope_type, scope_value, requester, status, requested_at, completed_at,"
        " version) VALUES (generateUUIDv4(), {org:String}, 'user_id', 'carol', 'r',"
        " 'completed', fromUnixTimestamp({at:Int64}), fromUnixTimestamp({at:Int64}), 2)",
        {"org": ORG, "at": completed_s},
    )
    expected = ["carol"] if read else []
    since = await erasure_ledger.unfinished_since(
        ORG,
        since_s,
        _MARGIN_S,
        ch=ch,  # type: ignore[arg-type]
    )
    assert [r["scope_value"] for r in since] == expected
    reaching = await erasure_ledger.unfinished_reaching(
        ORG,
        NS,
        None,
        since_s,
        _MARGIN_S,
        ch=ch,  # type: ignore[arg-type]
    )
    assert [r["scope_value"] for r in reaching] == expected


@needs_clickhouse
@pytest.mark.parametrize(("since_s", "bound_s"), [(0, 0), (_MARGIN_S - 1, 0), (100, 40)])
async def test_the_fence_bound_is_an_instant_of_the_ledger_columns_type(
    since_s: int, bound_s: int
) -> None:
    """The bound, the text a completion is compared with: a `DateTime`, the type under the
    ledger's `Nullable(DateTime)` column, at the start less the margin and at the epoch for a
    start below the margin."""
    bound = UNFINISHED_SINCE.partition("completed_at >= ")[2][:-1]
    rows = await LocalCH().query_all(
        f"SELECT toTypeName({bound}) AS type, toUnixTimestamp({bound}) AS seconds",
        {"since": since_s, "margin": _MARGIN_S},
    )
    assert rows == [{"type": "DateTime", "seconds": bound_s}]


async def test_a_session_saga_never_holds_back_a_collection_write() -> None:
    class _Conn:
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            assert "scope_type NOT IN ('user_id', 'session', 'speaker')" in sql
            return [{"scope_type": "session", "scope_value": _scope()}]

    assert not await ledger_reads.namespace_erasure_open_on(_Conn(), ORG, NS)


@needs_clickhouse
async def test_an_export_skips_a_straggler_session_checkpoint(tmp_path: Path) -> None:
    """An export refuses an unfinished session delete only for the 6 days its row is read:
    an older `in_progress` checkpoint is one its TTL left behind the terminal row."""
    ch = KeptCH(tmp_path, ddl("erasure_requests"))
    await _open_session_saga(ch, _scope(), days_ago=6 + 1 / 24)
    assert await instance_export._erasures(ch, [ORG]) == []
    await _open_session_saga(ch, _scope(session_id="s2"), days_ago=1)
    [row] = await instance_export._erasures(ch, [ORG])
    assert (row["scope_type"], row["state"]) == ("session", "in_progress")


# ---------------------------------------------------------------- the saga


def test_the_census_owners_are_the_session_steps() -> None:
    owners = erasure_census.step_owners("session")
    assert set(owners) == set(STEP_NAMES)
    assert {t for tables in owners.values() for t in tables} == {
        *CH_SESSION_TABLES,
        *GRAPH_TABLES,
        "loom.instance_transfer_orgs",
    }
    assert set(owners["class_vectors.drop_conversations"]) == set(GRAPH_TABLES)


def test_a_postgres_session_census_counts_the_message_state_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    owners = erasure_census.step_owners("session")
    assert "loom.conversation_states" in owners["conversations.tombstone"]
    assert "pg:loom.conversation_states" in owners["pg_conversation_states.delete"]


def test_session_census_counts_transfer_orgs() -> None:
    """A stored instance-transfer bundle holds the session's turns too, so the session
    census counts the org's transfer rows, as every scope's does."""
    assert "loom.instance_transfer_orgs" in erasure_census.census_tables("session")


# A session's rows in its namespace and in the namespace's derived shadow.
_WITH_SHADOW = "namespace IN ({ns:String}, concat({ns:String}, '~derived'))"


def test_a_session_s_census_reaches_the_turns_stored_in_the_derived_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the session census counts the session's evidence rows or thread in its
    namespace alone: a capture that per-item reads attribute stores its turns in the
    namespace's derived shadow, as a thread stores a turn drawn from per-item reads, which
    the census would pass with them live. Fails too when it counts no raw-turn chunk such a
    capture stored there, which a person erasure finds only through the evidence rows the
    session's erasure deletes, or counts a long value's chunk there or a chunk of the
    namespace. The queued windows and the user corrections, which no capture stores there,
    are counted in the namespace. Each predicate is the table's own (`table_session_pred`),
    which the step and the rebuild-copy count read. Under the Postgres authority, so the
    projection of its message heads is counted too."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    by_table = {s.table: s.predicate("session") or "" for s in erasure_census._CENSUS}
    for table in SESSION_SHADOW_TABLES:
        assert by_table[table].startswith(_WITH_SHADOW), table
        assert by_table[table] == table_session_pred(table), table
    for table in ("loom.memory_extraction_queue", "loom.memory_user_corrections"):
        assert _WITH_SHADOW not in by_table[table], table
    assert by_table["loom.memory_chunks"] == (
        "namespace = concat({ns:String}, '~derived')"
        " AND startsWith(source_url, 'memory.set_from_messages') AND session_id = {sid:String}"
    )


async def test_the_session_step_deletes_the_turns_stored_in_the_derived_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the session saga's raw-evidence step deletes the session's evidence rows
    in its namespace alone, leaving the turns a capture stored in the derived shadow; or
    reaches the shadow for its queued windows and corrections, which no capture stores
    there."""
    from server.erasure.store import steps_memory

    wheres: dict[str, tuple[str, str]] = {}

    async def count_then_mutate(table: str, **kw: Any) -> int:
        wheres[table] = (kw["count_where"], kw["mutation_where"])
        assert kw["params"] == {"org": ORG, "ns": NS, "sid": "s1"}
        return 0

    monkeypatch.setattr(steps_memory, "count_then_mutate", count_then_mutate)
    await steps_memory.delete_raw_evidence_by_session(ORG, NS, "s1", ch=object())  # type: ignore[arg-type]
    shadowed = {t for t, (count, mutation) in wheres.items() if _WITH_SHADOW in count + mutation}
    assert shadowed == {"loom.memory_evidence"} and len(wheres) == 3
    assert all(count == mutation for count, mutation in wheres.values())


@needs_clickhouse
@pytest.mark.parametrize("postgres", [False, True])
async def test_the_session_census_counts_the_session_s_rows_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    counted = [*(SESSION_TABLES if postgres else CH_SESSION_TABLES), *GRAPH_TABLES]
    tables = [*SESSION_TABLES, *GRAPH_TABLES, "loom.instance_transfer_orgs"]
    # The embeddings' Quantized codec is experimental: ClickHouse refuses the table without this.
    ch = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        *[ddl(t.removeprefix("loom.")) for t in tables],
    )
    # An embedding row needs a vector of the codec's width; a job row needs an enqueue
    # time and a run's read an expiry, as an insert or a TTL merge drops a row already past
    # its TTL. A run's read names the session's namespace in `session_namespace`, beside
    # the namespace it read.
    extra = {
        "loom.conversation_embeddings": (", embedding", ", arrayWithConstant(3072, 0.)"),
        "loom.memory_suggestion_jobs": (", enqueued_at", ", now64(3)"),
        "loom.run_reads": (
            ", session_namespace, expires_at",
            ", {ns:String}, now() + INTERVAL 1 DAY",
        ),
        "loom.memory_chunks": (
            ", embedding, source_url",
            ", arrayWithConstant(3072, 0.), 'memory.set_from_messages:s1'",
        ),
    }
    for table, column in SESSION_TABLES.items():
        named, value = extra.get(table, ("", ""))
        for namespace, session_id in ((NS, "s1"), (NS, "s2"), ("other", "s1")):
            await ch.execute(
                f"INSERT INTO {table} (org, namespace, {column}{named})"
                " SELECT 'o', {ns:String}, {sid:String}" + value,
                {"ns": namespace, "sid": session_id},
            )
    # A read of the namespace by a session of another namespace is that session's.
    await ch.execute(
        "INSERT INTO loom.run_reads (org, namespace, session_namespace, session_id, expires_at)"
        " VALUES ('o', {ns:String}, 'other', 's1', now() + INTERVAL 1 DAY)",
        {"ns": NS},
    )
    # A turn's copy is keyed by its thread id and message id: s1's turn, s10's (whose id
    # s1's is a prefix of), another namespace's turn of s1, and s1's digest, which a session
    # erasure leaves.
    for table in GRAPH_TABLES:
        for namespace, base, key in (
            (NS, "conversation_embeddings", key_text("conversation_embeddings", ["s1", "m1"])),
            (NS, "conversation_embeddings", key_text("conversation_embeddings", ["s10", "m1"])),
            ("other", "conversation_embeddings", key_text("conversation_embeddings", ["s1", "m1"])),
            (NS, "session_summaries", key_text("session_summaries", ["a", "u", "s1"])),
        ):
            await ch.execute(
                f"INSERT INTO {table} (org, namespace, embedding_model, base, item_key, version, "
                "embedding) SELECT 'o', {ns:String}, 'm', {base:String}, {key:String}, 1, "
                "arrayWithConstant(3072, 0.)",
                {"ns": namespace, "base": base, "key": key},
            )
    # A capture that per-item reads attribute stores its turns in the derived shadow: s1's
    # there is the session's, s1's of another namespace's shadow is not. Its raw-turn chunks
    # are counted there alone, the namespace's own chunks above none, and a long value's
    # chunk there under the same session id (a chunk of its own key) is not counted.
    for namespace in (f"{NS}~derived", "other~derived"):
        await ch.execute(
            "INSERT INTO loom.memory_evidence (org, namespace, session_id)"
            " VALUES ('o', {ns:String}, 's1')",
            {"ns": namespace},
        )
        for index, source in enumerate(("memory.set_from_messages:s1", "memory.set:k1")):
            await ch.execute(
                "INSERT INTO loom.memory_chunks"
                " (org, namespace, session_id, chunk_index, source_url, embedding)"
                " SELECT 'o', {ns:String}, 's1', {i:UInt32}, {source:String},"
                " arrayWithConstant(3072, 0.)",
                {"ns": namespace, "i": index, "source": source},
            )
    counts = await erasure_census.table_residue(ORG, "session", _scope(), ch=ch)  # type: ignore[arg-type]
    expected = {**dict.fromkeys(counted, 1), "loom.memory_evidence": 2}
    assert {t: counts[t] for t in counted} == expected
    assert postgres or "loom.conversation_states" not in counts


def _recorded_steps(monkeypatch: pytest.MonkeyPatch, fail: str = "") -> list[str]:
    """The session steps the saga runs, by name; `fail` raises once."""
    ran: list[str] = []
    failing = {fail}

    def record(name: str, fn: Any) -> tuple[str, Any]:
        async def step(*args: Any) -> int:
            ran.append(name)
            if name in failing:
                failing.discard(name)
                raise RuntimeError("store unavailable")
            return await fn(*args)

        return name, step

    monkeypatch.setattr(saga, "SESSION_STEPS", tuple(record(n, f) for n, f in SESSION_STEPS))
    return ran


async def test_a_session_saga_deletes_its_session(monkeypatch: pytest.MonkeyPatch) -> None:
    run = saga_runner(monkeypatch)
    trace = dict(await run("session", _scope()))
    assert list(trace) == [*STEP_NAMES, "verify.residue"]
    # Deleted, never tombstoned: every session table is deleted from, none updated.
    statements = [s for name in STEP_NAMES for s in trace[name]]
    assert {table for kind, table in statements if kind in ("DELETE", "LIGHTWEIGHT")} >= set(
        CH_SESSION_TABLES
    )
    assert not [table for kind, table in statements if kind == "UPDATE"]


async def test_session_saga_drops_stored_bundles(monkeypatch: pytest.MonkeyPatch) -> None:
    run = saga_runner(monkeypatch)
    trace = dict(await run("session", _scope()))
    dropped = trace["instance_transfers.drop"]
    assert ("LIGHTWEIGHT", "loom.instance_transfer_parts") in dropped
    assert ("DELETE", "loom.instance_transfer_orgs") in dropped


async def test_session_saga_announces_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """No `memory.erased` event and no org-wide write mark: no memory row went."""
    announced: list[Any] = []
    bumped: list[Any] = []

    async def _announce(org: str, namespaces: Any, erasure_id: str) -> None:
        announced.extend(namespaces)

    async def _bump(*a: Any) -> None:
        bumped.append(a)

    run = saga_runner(monkeypatch)
    monkeypatch.setattr(saga.webhooks, "announce_erasure", _announce)
    monkeypatch.setattr("server.core.namespace_write_marks.bump", _bump)
    await run("session", _scope())
    assert announced == [] and bumped == []


async def test_a_session_saga_writes_its_receipt_before_its_completed_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ledger drops a session saga's rows 7 days after its request, and then its
    receipt is its only record: written before the completed row, and one not written
    fails the run, which the recovery worker runs again. It names the time the census
    found the session empty, as the completed row does: a turn written after it stays.
    Each run's start, receipt and failed row name that run: the request's id for the run
    after `begin_erasure`, a fresh one for the recovery worker's run again, so the first
    run's rows close its own start and not the later run's
    (`restore_carry._SESSIONS_OPEN`)."""
    saga_runner(monkeypatch)
    written: list[str] = []
    receipts: list[dict[str, Any]] = []
    runs: list[tuple[str, str]] = []  # each start's and receipt's run, failed ones too
    completed: list[Any] = []
    down = [True]

    async def checkpoint_row(row: Any) -> None:
        written.append(str(row["status"]))
        if row["status"] == "completed":
            completed.append(row)

    async def receipt(event_type: str, **kw: Any) -> str:
        runs.append((event_type, kw["subject"]["run"]))
        if down[0] and event_type == "erasure.completed":
            raise BackendUnavailableError("audit log unavailable")
        written.append(event_type)
        if event_type == "erasure.completed":
            receipts.append(kw["subject"])
        return ""

    failed_runs: list[str] = []

    async def best_effort(event_type: str, **kw: Any) -> str:
        if event_type == "erasure.failed":
            failed_runs.append(kw["subject"]["run"])
        return ""

    monkeypatch.setattr(erasure_ledger, "insert_request_checkpoint", checkpoint_row)
    monkeypatch.setattr(saga.audit, "emit_strict", receipt)
    monkeypatch.setattr(saga.audit, "emit", best_effort)
    input, row, erasure_id, now = await saga.begin_erasure(_request(_scope(), purge=True))
    out = await saga.run_saga(
        input=input,
        row=row,
        erasure_id=erasure_id,
        requested_at=now,
        previously_completed=set(),
        started=True,
    )
    assert out.status == "failed" and str(out.failure_reason).startswith("audit.receipt: ")
    assert "completed" not in written and written[-1] == "failed"
    assert failed_runs == [erasure_id]
    assert written[:2] == ["erasure.started", "in_progress"]
    down[0] = False
    written.clear()
    result = recovery.RecoveryResult()
    await recovery._resume_one(
        row=_ledger_row(erasure_id, now, steps_completed=out.steps_completed),
        cfg=recovery.RecoveryConfig(),
        result=result,
    )
    assert result.completed == 1 and written[-2:] == ["erasure.completed", "completed"]
    (first, failed, again, done_run) = runs
    assert first == ("erasure.started", erasure_id) and failed == ("erasure.completed", erasure_id)
    assert again[0] == "erasure.started" and again[1] not in ("", erasure_id)
    assert done_run == ("erasure.completed", again[1])
    # It names the request's time, which the ledger's rows take with them.
    assert [r["requested_at"] for r in receipts] == [now.replace(tzinfo=UTC).isoformat()]
    (done,) = completed
    assert done["verified_at"] is not None
    assert [r["verified_at"] for r in receipts] == [
        done["verified_at"].replace(tzinfo=UTC).isoformat()
    ]


async def test_a_session_saga_s_run_again_checkpoints_after_its_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run again writes its start, then an `in_progress` checkpoint, before any step:
    a run stopped in its first step leaves a last checkpoint after its start, which the
    recovery worker waits out. A checkpoint not written fails the run before any step,
    and its failed row follows the start."""
    saga_runner(monkeypatch)
    events: list[tuple[str, ...]] = []
    down = [True]

    def record(name: str, fn: Any) -> tuple[str, Any]:
        async def step(*args: Any) -> int:
            events.append(("step", name))
            return await fn(*args)

        return name, step

    async def checkpoint_row(row: Any) -> None:
        if down[0] and row["status"] == "in_progress":
            down[0] = False
            raise BackendUnavailableError("ledger unavailable")
        reason = str(row["failure_reason"]).split(":")[0]
        events.append(("checkpoint", str(row["status"]), reason))

    async def emit(event_type: str, **kw: Any) -> str:
        events.append((event_type, kw["subject"]["run"]))
        return ""

    monkeypatch.setattr(saga, "SESSION_STEPS", tuple(record(n, f) for n, f in SESSION_STEPS))
    monkeypatch.setattr(erasure_ledger, "insert_request_checkpoint", checkpoint_row)
    monkeypatch.setattr(saga.audit, "emit_strict", emit)
    requested = datetime(2026, 1, 2, 3, 4, 5)
    for _ in range(2):
        await recovery._resume_one(
            row=_ledger_row("e-again", requested, steps_completed=[]),
            cfg=recovery.RecoveryConfig(),
            result=recovery.RecoveryResult(),
        )
    starts = [i for i, e in enumerate(events) if e[0] == "erasure.started"]
    assert len(starts) == 2 and all(events[i][1] not in ("", "e-again") for i in starts)
    refused, ran = events[starts[0] : starts[1]], events[starts[1] :]
    assert refused[1:] == [("checkpoint", "failed", "checkpoint")]
    assert ran[1] == ("checkpoint", "in_progress", "") and ran[2][0] == "step"


async def test_a_carried_session_saga_completes_with_no_step_after_its_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`loom restore-carry apply` on a copy later than the saga's last census: no step,
    and no census, which would count the turns written since and reopen the steps. A
    checkpoint of every step under the apply's actor, with the census's time, comes first,
    then the receipt, which names that time; one not written raises, and no completed row
    follows. Written in the apply's own process, the receipt says so (`restore_carry`),
    and a run of the saga from that checkpoint elsewhere does not."""
    ran = _recorded_steps(monkeypatch)
    written: list[tuple[str, Any]] = []
    down = [True]

    async def checkpoint_row(row: Any) -> None:
        written.append((str(row["status"]), row))

    async def strict(event_type: str, **kw: Any) -> str:
        if down[0]:
            raise BackendUnavailableError("audit log unavailable")
        written.append((event_type, kw["subject"]))
        return ""

    async def journalled(change: Any, **_: Any) -> list[str]:
        if refused[0]:
            raise GovernanceOutboxUnavailable()
        written.append((change.kind, change.body))
        return [change.record_id]

    refused = [False]
    monkeypatch.setattr(erasure_ledger, "insert_request_checkpoint", checkpoint_row)
    monkeypatch.setattr(saga.audit, "emit_strict", strict)
    monkeypatch.setattr(saga.governance_journal, "record", journalled)
    input = _request(_scope(), purge=True)
    asked = datetime(2026, 1, 9, 12, 0, 0)
    row = saga.request_row_template(
        erasure_id="e-carried",
        input=input,
        actor=f"{erasure_ledger.APPLY_ACTOR_PREFIX}x",
        requested_at=asked,
        attempts=1,
        reference="",
        detail="",
    )
    verified = datetime(2026, 1, 2, 3, 4, 5, 678000)
    # The governance receipt goes first: one refused stops the rest.
    refused[0] = True
    with pytest.raises(GovernanceOutboxUnavailable):
        await saga.complete_session_carried(input, row, "e-carried", verified)
    assert [kind for kind, _ in written] == ["in_progress"]
    refused[0] = False
    written.clear()
    with pytest.raises(BackendUnavailableError):
        await saga.complete_session_carried(input, row, "e-carried", verified)
    (kind, running), (journal, _) = written
    assert kind == "in_progress" and running["verified_at"] == verified
    assert journal == "erasure.receipt"
    down[0] = False
    written.clear()
    await saga.complete_session_carried(input, row, "e-carried", verified)
    assert "restore_carry" not in written[2][1]
    written.clear()
    with saga.restore_carry_apply():
        await saga.complete_session_carried(input, row, "e-carried", verified)
    assert written[2][1]["restore_carry"] is True
    kinds = [kind for kind, _ in written]
    assert ran == [] and kinds == [
        "in_progress",
        "erasure.receipt",
        "erasure.completed",
        "completed",
    ]
    (_, running), (_, record), (_, receipt), (_, done) = written
    assert record["erasure_id"] == "e-carried" and record["residue"] is None
    assert record["steps_completed"] == done["steps_completed"]
    assert record["completed_at"].startswith(done["completed_at"].isoformat()[:19])
    assert running["steps_completed"] == sorted(STEP_NAMES) and running["verified_at"] == verified
    assert running["actor"] == f"{erasure_ledger.APPLY_ACTOR_PREFIX}x"
    assert receipt["verified_at"] == "2026-01-02T03:04:05.678000+00:00"
    assert receipt["requested_at"] == "2026-01-09T12:00:00+00:00" and receipt["steps"] == []
    assert receipt["run"] == ""  # it ran no step and wrote no start
    names = [*STEP_NAMES, "verify.residue"]
    assert done["steps_completed"] == sorted(names) and done["current_step"] == 99
    assert done["verified_at"] == verified and done["residue_count"] == 0
    assert (
        done["actor"] == f"{erasure_ledger.APPLY_ACTOR_PREFIX}x"
        and done["completed_at"] is not None
    )


@pytest.mark.parametrize(
    ("authority", "fails"),
    [("clickhouse", "erasure.completed"), ("clickhouse", "completed"), ("postgres", "completed")],
)
async def test_recovery_from_the_apply_s_checkpoint_writes_its_receipt_and_runs_no_step(
    monkeypatch: pytest.MonkeyPatch, authority: str, fails: str
) -> None:
    """The apply checkpoints every step with the census time it carries, and its receipt
    or its completed row does not land. A census of the copy counts the turns written
    since that census. The recovery worker's run from the apply's checkpoint runs no step,
    no census and no start, nor does a run given such a census: while the write
    still fails it writes no row and notes the failure on its pass, so its next pass runs
    from the checkpoint again; then the
    receipt and the completed row, with the checkpoint's census time, so the turns stay,
    and under the Postgres authority, as after `loom authority migrate` of such a copy,
    the Postgres ledger row recorded and completed. A run listed with the checkpoint
    before that completed row writes nothing, and one that listed the backup's checkpoint
    before the apply wrote its own writes the apply's rows. A run from another checkpoint,
    the saga's latest row, runs its steps: the backup's own, one whose census found rows,
    one naming fewer steps, another saga's of the session, and the apply's own run."""
    from server.core import pg
    from server.erasure.store import pg_ledger

    saga_runner(monkeypatch)
    ran = _recorded_steps(monkeypatch)
    pg_rows: list[tuple[str, str]] = []
    if authority == "postgres":

        async def verified() -> None:
            return None

        async def record(row: Any) -> None:
            pg_rows.append(("record", str(row["id"])))

        async def complete(org: str, erasure_id: str, completed_at: datetime) -> None:
            pg_rows.append(("complete", erasure_id))

        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg, "verify_deployment", verified)
        monkeypatch.setattr(pg_ledger, "record", record)
        monkeypatch.setattr(pg_ledger, "complete", complete)
    rows: list[dict[str, Any]] = []  # the ledger, oldest first
    events: list[str] = []
    receipts: list[dict[str, Any]] = []
    failing = {fails}

    async def checkpoint_row(row: Any) -> None:
        if str(row["status"]) in failing:
            raise BackendUnavailableError("erasure ledger unavailable")
        rows.append(dict(row))

    async def strict(event_type: str, **kw: Any) -> str:
        events.append(event_type)
        if event_type in failing:
            raise BackendUnavailableError("audit log unavailable")
        if event_type == "erasure.completed":
            receipts.append(kw["subject"])
        return ""

    class Ledger:
        """The saga's latest row, as `carried_head` reads it, and no erasure of the scope
        left waiting (`ledger.waiting`)."""

        async def query_all(self, sql: str, params: dict[str, Any]) -> Any:
            assert params["pending"] == erasure_ledger.REPLAY_PENDING_REASON
            return []

        async def query_one(self, sql: str, params: dict[str, Any]) -> Any:
            assert sql == erasure_ledger._HEAD_ROW
            held = [r for r in rows if str(r["id"]) == params["id"]]
            if not held:
                return None
            census = held[-1].get("verified_at")
            text = census.isoformat(sep=" ") if census else ""
            asked = held[-1]["requested_at"].replace(microsecond=0).isoformat(sep=" ")
            return {"status": "in_progress", **held[-1], "verified_at": text, "requested_at": asked}

    noted: list[str] = []
    monkeypatch.setattr(erasure_ledger, "insert_request_checkpoint", checkpoint_row)
    monkeypatch.setattr(erasure_ledger, "_default_client", Ledger)
    monkeypatch.setattr(saga.audit, "emit_strict", strict)
    monkeypatch.setattr(saga.pass_context, "note_failure", lambda e, what: noted.append(what))
    erasure_id = "00000000-0000-0000-0000-000000000003"
    asked = datetime.now(UTC).replace(tzinfo=None)
    applier = f"{erasure_ledger.APPLY_ACTOR_PREFIX}x"
    input = _request(_scope(), purge=True)
    row = saga.request_row_template(
        erasure_id=erasure_id,
        input=input,
        actor=applier,
        requested_at=asked,
        attempts=1,
        reference="",
        detail="",
    )
    verified = datetime(2026, 1, 2, 3, 4, 5)
    with pytest.raises(BackendUnavailableError):
        await saga.complete_session_carried(input, row, erasure_id, verified)
    ((status, steps, actor, census),) = [
        (r["status"], r["steps_completed"], r["actor"], r["verified_at"]) for r in rows
    ]
    assert status == "in_progress" and steps == sorted(STEP_NAMES) and actor == applier
    assert census == verified
    applied = {**_ledger_row(erasure_id, asked, steps_completed=STEP_NAMES), "actor": applier}
    result = recovery.RecoveryResult()
    # The write still fails: the pass writes no row, and no census reopens a step.
    events.clear()
    await recovery._resume_one(row=applied, cfg=recovery.RecoveryConfig(), result=result)
    assert ran == [] and events == ["erasure.completed"] and len(rows) == 1
    assert result.completed == 0 and not result.errors and noted == ["erasure.carried"]
    # A run given a census of the session, which counts the turns the apply kept: no
    # step either, no start.
    events.clear()
    resumed = await saga.run_saga(
        input=input,
        row={**row, "attempts": 2},
        erasure_id=erasure_id,
        requested_at=asked,
        previously_completed=set(STEP_NAMES),
        residue={"loom.memory_evidence": 2},
    )
    assert ran == [] and events == ["erasure.completed"] and len(rows) == 1
    assert resumed.status == "in_progress"
    failing.clear()
    # The next pass, which listed the backup's own checkpoint before the apply wrote its
    # own: the apply's receipt and completed row, at the apply's request time.
    backup = _ledger_row(erasure_id, asked - timedelta(days=3), steps_completed=STEP_NAMES)
    events.clear()
    await recovery._resume_one(row=backup, cfg=recovery.RecoveryConfig(), result=result)
    assert ran == [] and events == ["erasure.completed"] and result.completed == 1
    (receipt,) = receipts[-1:]
    assert receipt["verified_at"] == "2026-01-02T03:04:05+00:00" and receipt["steps"] == []
    assert receipt["requested_at"] == asked.replace(microsecond=0, tzinfo=UTC).isoformat()
    done = rows[-1]
    assert len(rows) == 2 and done["status"] == "completed" and done["actor"] == applier
    assert done["requested_at"] == asked.replace(microsecond=0)
    assert done["verified_at"] == verified and done["residue_count"] == 0
    assert done["steps_completed"] == sorted([*STEP_NAMES, "verify.residue"])
    assert done["current_step"] == 99
    # One listed with the apply's checkpoint before that completed row writes nothing.
    events.clear()
    await recovery._resume_one(row=applied, cfg=recovery.RecoveryConfig(), result=result)
    assert ran == [] and events == [] and len(rows) == 2 and result.completed == 1
    if authority == "postgres":
        record, complete = ("record", erasure_id), ("complete", erasure_id)
        assert pg_rows == [record, record, record, complete, record]
        return
    found = json.dumps({"loom.memory_evidence": 1})
    other = "00000000-0000-0000-0000-000000000004"
    runs = [
        # The backup's own: no step left to run, but a start and a census.
        (_ledger_row(erasure_id, asked, steps_completed=STEP_NAMES), []),
        ({**applied, "residue": found}, ["raw_evidence.delete"]),
        ({**applied, "steps_completed": STEP_NAMES[:1]}, STEP_NAMES[1:]),
        ({**applied, "id": other, "residue": found}, ["raw_evidence.delete"]),
    ]
    for resumed, steps_run in runs:
        rows.append(resumed)  # the row the worker read: the saga's latest
        ran.clear()
        events.clear()
        await recovery._resume_one(row=resumed, cfg=recovery.RecoveryConfig(), result=result)
        assert events[0] == "erasure.started", (resumed, events)
        assert ran == steps_run, (resumed, ran)
    assert result.completed == 1 + len(runs)
    ran.clear()
    # The apply's own run reads no carried row: the saga's latest is a completed row
    # under the apply's actor now.
    with saga.restore_carry_apply():
        out = await saga.run_saga(
            input=input,
            row={**row, "attempts": 2},
            erasure_id=erasure_id,
            requested_at=asked,
            previously_completed=set(),
        )
    assert out.status == "completed" and ran == STEP_NAMES


@pytest.mark.parametrize("completed", [True, False], ids=["completed row", "checkpoint"])
async def test_a_resume_listed_before_the_apply_s_rows_runs_no_step(
    monkeypatch: pytest.MonkeyPatch, completed: bool
) -> None:
    """The recovery worker lists stuck checkpoints without sequential consistency, so a
    lagging replica can list one that the apply's rows follow, naming no step. Its run
    reads the saga's latest row before any step: after the apply's completed row it runs
    no step and writes nothing; after the apply's checkpoint, whose receipt did not land,
    it writes the receipt and the completed row and runs no step either."""
    saga_runner(monkeypatch)
    ran = _recorded_steps(monkeypatch)
    erasure_id = "00000000-0000-0000-0000-000000000005"
    asked = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    applier = f"{erasure_ledger.APPLY_ACTOR_PREFIX}x"
    verified = datetime(2026, 1, 2, 3, 4, 5)
    listed = _ledger_row(erasure_id, asked - timedelta(days=1), steps_completed=[])
    carried = {**_ledger_row(erasure_id, asked, steps_completed=STEP_NAMES), "actor": applier}
    rows = [{**carried, "status": "in_progress", "verified_at": verified}]
    if completed:
        rows.append({**rows[0], "status": "completed"})
    written: list[str] = []

    async def checkpoint_row(row: Any) -> None:
        written.append(str(row["status"]))

    async def strict(event_type: str, **kw: Any) -> str:
        written.append(event_type)
        return ""

    class Ledger:
        """The saga's latest row, as `carried_head` reads it."""

        async def query_one(self, sql: str, params: dict[str, Any]) -> Any:
            assert sql == erasure_ledger._HEAD_ROW and params["id"] == erasure_id
            last = rows[-1]
            census = last["verified_at"].isoformat(sep=" ")
            return {**last, "verified_at": census, "requested_at": asked.isoformat(sep=" ")}

    monkeypatch.setattr(erasure_ledger, "insert_request_checkpoint", checkpoint_row)
    monkeypatch.setattr(erasure_ledger, "_default_client", Ledger)
    monkeypatch.setattr(saga.audit, "emit_strict", strict)
    result = recovery.RecoveryResult()
    await recovery._resume_one(row=listed, cfg=recovery.RecoveryConfig(), result=result)
    assert ran == []
    if completed:
        assert written == [] and result.completed == 0
    else:
        assert written == ["erasure.completed", "completed"] and result.completed == 1


@pytest.mark.parametrize("read", ["read", "fails"])
@pytest.mark.parametrize("listed", ["exhausted", "fifth attempt"])
async def test_an_abandon_leaves_the_apply_s_checkpoint_in_place(
    monkeypatch: pytest.MonkeyPatch, listed: str, read: str
) -> None:
    """A recovery pass abandons a session saga whose attempts it spent: a listing behind
    the apply's checkpoint at five attempts, or a fifth attempt whose read of the saga's
    latest row timed out. Its abandon reads that row before it writes: while it is the
    apply's checkpoint it writes no `erasure.abandoned` row and no failed checkpoint, which
    `carried_head` does not take, so a later resume would run every step and delete the
    turns the copy kept. A read that fails writes neither, and the pass notes it."""
    saga_runner(monkeypatch)
    ran = _recorded_steps(monkeypatch)
    erasure_id = "00000000-0000-0000-0000-000000000006"
    asked = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    applier = f"{erasure_ledger.APPLY_ACTOR_PREFIX}x"
    verified = datetime(2026, 1, 2, 3, 4, 5)
    carried = {**_ledger_row(erasure_id, asked, steps_completed=STEP_NAMES), "actor": applier}
    head = {**carried, "status": "in_progress", "verified_at": verified.isoformat(sep=" ")}
    stale = _ledger_row(erasure_id, asked, steps_completed=STEP_NAMES[:1])
    stale["attempts"] = 5 if listed == "exhausted" else 4
    reads: list[str] = []
    written: list[str] = []

    class Ledger:
        """The saga's latest row, as `carried_head` reads it: the apply's checkpoint. The
        run's own read times out; the abandon's read with it when `read` fails."""

        async def query_one(self, sql: str, params: dict[str, Any]) -> Any:
            assert sql == erasure_ledger._HEAD_ROW and params["id"] == erasure_id
            reads.append(sql)
            if read == "fails" or (listed == "fifth attempt" and len(reads) == 1):
                raise TimeoutError("the head read timed out")
            return {**head, "requested_at": asked.isoformat(sep=" ")}

    def listing(rows: list[dict[str, Any]]) -> Any:
        async def lists(**_: Any) -> list[dict[str, Any]]:
            return [dict(r) for r in rows]

        return lists

    async def completed(open_: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    async def checkpoint_row(row: Any) -> None:
        written.append(str(row["status"]))

    async def emitted(event_type: str, **kw: Any) -> str:
        written.append(event_type)
        return ""

    exhausted = [stale] if listed == "exhausted" else []
    stuck = [stale] if listed == "fifth attempt" else []
    monkeypatch.setattr(erasure_ledger, "list_stuck_in_progress", listing(stuck))
    monkeypatch.setattr(erasure_ledger, "list_unabandoned_exhausted", listing(exhausted))
    monkeypatch.setattr(erasure_ledger, "insert_request_checkpoint", checkpoint_row)
    monkeypatch.setattr(erasure_ledger, "_default_client", Ledger)
    monkeypatch.setattr(erasure_ledger, "saga_states", listing([]))  # the pass's gauges
    # And the completed erasures whose owner notices the pass settles: none.
    monkeypatch.setattr(erasure_ledger, "completed_detail_with", completed)
    monkeypatch.setattr(recovery.audit, "emit", emitted)
    monkeypatch.setattr(saga.audit, "emit_strict", emitted)
    noted: list[str] = []
    monkeypatch.setattr(recovery.pass_context, "note_failure", lambda e, what: noted.append(what))
    result = await recovery.run_pass()
    assert ran == [] and written == [] and result.failed_permanently == 0
    assert len(reads) == (1 if listed == "exhausted" else 2)
    assert (noted == ["erasure.abandon"]) is (read == "fails")
    # The fifth attempt's run counts its own failed read; a failed abandon counts too.
    errors = (listed == "fifth attempt") + (read == "fails")
    assert [e["erasure_id"] for e in result.errors] == [erasure_id] * errors


@needs_clickhouse
async def test_the_carried_head_is_the_saga_s_latest_row_an_apply_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`carried_head` reads the saga's latest ledger row when an apply wrote it, in
    progress or completed, with a census time: none when a run's row follows it,
    for an apply's run of the saga, whose checkpoints carry no census time, for one that is
    not an apply's, a failed one, or a saga with no row."""
    ch = KeptCH(tmp_path, ddl("erasure_requests"))
    monkeypatch.setattr(erasure_ledger, "_default_client", lambda: ch)
    applier = f"{erasure_ledger.APPLY_ACTOR_PREFIX}x"
    verified = datetime(2026, 1, 2, 3, 4, 5)
    asked = datetime.now(UTC).replace(tzinfo=None)  # a session row's TTL is 7 days
    input = _request(_scope(), purge=True)
    ids = {name: f"00000000-0000-0000-0000-00000000000{n}" for n, name in enumerate("abcdefg")}

    async def write(name: str, status: str, census: datetime | None, actor: str = applier) -> None:
        row = saga.request_row_template(
            erasure_id=ids[name],
            input=input,
            actor=actor,
            requested_at=asked,
            attempts=1,
            reference="",
            detail="",
        )
        extra = {"verified_at": census} if census else None
        steps = sorted(STEP_NAMES)
        await saga.checkpoint(
            row=row, status=status, steps_completed=steps, current_step=len(steps), extra=extra
        )

    await write("a", "in_progress", verified)
    await write("b", "in_progress", verified)
    await write("b", "in_progress", None)  # a run of the saga after it
    await write("c", "in_progress", verified)
    await write("c", "completed", verified)  # a run from it, which another run follows
    await write("d", "in_progress", None)  # an apply's run, between its steps and census
    await write("e", "in_progress", verified)
    await write("e", "failed", verified)
    await write("f", "in_progress", verified, actor="human:admin")

    async def census(name: str) -> erasure_ledger.CarriedHead | None:
        return await erasure_ledger.carried_head(ORG, ids[name], ch=ch)

    asked_s = asked.replace(microsecond=0)
    assert await census("a") == (verified, applier, asked_s, False)
    assert await census("c") == (verified, applier, asked_s, True)
    assert [await census(n) for n in "bdefg"] == [None] * 5


async def test_a_session_saga_run_again_writes_its_start_before_any_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completed row that fails after the receipt leaves the saga to the recovery
    worker, whose run deletes the turns written to the session since and writes another
    receipt. Its start row, before any step, tells `loom restore-carry export` that it may
    delete past the first receipt: one not written fails the run before any step, and the
    worker runs it again from the row it wrote, which leaves out the steps the census
    reopened. The run that follows the request writes no second one."""
    saga_runner(monkeypatch)
    ran = _recorded_steps(monkeypatch)
    written: list[str] = []
    rows: list[dict[str, Any]] = []
    failing = {"completed"}

    async def checkpoint_row(row: Any) -> None:
        if (status := str(row["status"])) in failing:
            failing.discard(status)
            raise BackendUnavailableError("erasure ledger unavailable")
        written.append(status)
        rows.append(dict(row))

    async def strict(event_type: str, **kw: Any) -> str:
        if event_type in failing:
            raise BackendUnavailableError("audit log unavailable")
        written.append(event_type)
        return ""

    monkeypatch.setattr(erasure_ledger, "insert_request_checkpoint", checkpoint_row)
    monkeypatch.setattr(saga.audit, "emit_strict", strict)
    input, row, erasure_id, now = await saga.begin_erasure(_request(_scope(), purge=True))
    with pytest.raises(BackendUnavailableError):
        await saga.run_saga(
            input=input,
            row=row,
            erasure_id=erasure_id,
            requested_at=now,
            previously_completed=set(),
            started=True,
        )
    assert written[:2] == ["erasure.started", "in_progress"]
    assert written.count("erasure.started") == 1 and written[-1] == "erasure.completed"
    assert ran == STEP_NAMES
    # The turns written since, which the census finds: their owner step runs again.
    since = _ledger_row(
        erasure_id,
        now,
        steps_completed=[*STEP_NAMES, "verify.residue"],
        residue=json.dumps({"loom.memory_evidence": 1}),
    )
    failing.add("erasure.started")
    written.clear()
    ran.clear()
    result = recovery.RecoveryResult()
    await recovery._resume_one(row=since, cfg=recovery.RecoveryConfig(), result=result)
    assert ran == [] and written == ["failed"] and result.completed == 0
    failed = rows[-1]
    assert str(failed["failure_reason"]).startswith("audit.started: ")
    assert "raw_evidence.delete" not in failed["steps_completed"]
    failing.clear()
    written.clear()
    await recovery._resume_one(row=failed, cfg=recovery.RecoveryConfig(), result=result)
    assert ran == ["raw_evidence.delete"] and result.completed == 1
    assert written[0] == "erasure.started"
    assert written[-2:] == ["erasure.completed", "completed"]


@pytest.mark.parametrize("entry", ["request", "session delete"])
async def test_a_session_request_writes_one_start(
    monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    """`begin_erasure` writes the request's start row before its checkpoint, and the run
    that follows writes no second one after it, which could fail a registered request."""
    from server.auth.context import set_current_auth

    saga_runner(monkeypatch)
    written: list[str] = []

    async def strict(event_type: str, **kw: Any) -> str:
        written.append(event_type)
        return ""

    async def rolled_out() -> None:
        return None

    monkeypatch.setattr(saga.audit, "emit_strict", strict)
    monkeypatch.setattr(handlers, "require_session_rollout", rolled_out)
    if entry == "request":
        set_current_auth(None)  # auth off: the admin gate is skipped
        out = await handlers.handle_erasure_request(_request(_scope(), purge=True))
    else:
        out = await handlers.erase_session(ORG, NS, "s1", requester="r")
    assert out.status == "completed", out.failure_reason
    assert written.count("erasure.started") == 1 and written[-1] == "erasure.completed"


@pytest.mark.parametrize("scope_type", ["session", "user_id"])
async def test_a_session_saga_writes_its_started_row_before_its_in_progress_row(
    monkeypatch: pytest.MonkeyPatch, scope_type: str
) -> None:
    """A session saga's `erasure.started` row outlives its ledger rows, and
    `loom restore-carry export` refuses a session it names that no receipt closes: it is
    written before the in_progress row, and a request whose row is not written fails
    with no ledger row to run. Another scope's row stays on the fail-open writer, after
    the in_progress row: the strict one refusing does not stop it."""
    saga_runner(monkeypatch)
    written: list[str] = []
    down = [True]

    async def checkpoint_row(row: Any) -> None:
        written.append(str(row["status"]))

    async def started(event_type: str, **kw: Any) -> str:
        if down[0]:
            raise BackendUnavailableError("audit log unavailable")
        written.append(f"{event_type} strict")
        return ""

    async def emit(event_type: str, **kw: Any) -> str:
        written.append(event_type)
        return ""

    monkeypatch.setattr(erasure_ledger, "insert_request_checkpoint", checkpoint_row)
    monkeypatch.setattr(saga.audit, "emit_strict", started)
    monkeypatch.setattr(saga.audit, "emit", emit)
    scope = _scope() if scope_type == "session" else "u1"
    request = ErasureRequestInput(
        org=ORG, scope_type=scope_type, scope_value=scope, requester="r", purge=True
    )
    if scope_type != "session":
        await saga.begin_erasure(request)
        assert written == ["in_progress", "erasure.started"]
        return
    with pytest.raises(BackendUnavailableError):
        await saga.begin_erasure(request)
    assert written == []
    down[0] = False
    await saga.begin_erasure(request)
    assert written == ["erasure.started strict", "in_progress"]


async def test_a_session_request_whose_start_row_fails_closes_its_postgres_ledger_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority its ledger row is recorded first: a start row not
    written fails the request before the checkpoint, and the row goes, as after a failed
    checkpoint, so a reconcile after a ClickHouse restore does not run it."""
    from server.core import pg
    from server.erasure.store import pg_ledger

    saga_runner(monkeypatch)
    calls: list[str] = []

    async def record(row: Any) -> None:
        calls.append("record")

    async def forget(org: str, erasure_id: str) -> None:
        calls.append("forget")

    async def checkpoint(**kw: Any) -> None:
        calls.append("checkpoint")

    async def started(event_type: str, **kw: Any) -> str:
        raise BackendUnavailableError("audit log unavailable")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_ledger, "record", record)
    monkeypatch.setattr(pg_ledger, "forget", forget)
    monkeypatch.setattr(saga, "checkpoint", checkpoint)
    monkeypatch.setattr(saga.audit, "emit_strict", started)
    with pytest.raises(BackendUnavailableError):
        await saga.begin_erasure(_request(_scope(), purge=True))
    assert calls == ["record", "forget"]


async def test_failed_step_resumes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A step that fails ends the saga `failed` with the steps before it checkpointed; the
    recovery worker runs the rest and the census."""
    saga_runner(monkeypatch)
    ran = _recorded_steps(monkeypatch, fail="raw_evidence.delete")
    input = _request(_scope())
    input, row, erasure_id, now = await saga.begin_erasure(input)
    out = await saga.run_saga(
        input=input,
        row=row,
        erasure_id=erasure_id,
        requested_at=now,
        previously_completed=set(),
        started=True,
    )
    assert out.status == "failed"
    assert out.steps_completed == [
        "class_vectors.drop_conversations",
        "conversations.tombstone",
        "memory_chunks.tombstone",
    ]
    ran.clear()
    result = recovery.RecoveryResult()
    await recovery._resume_one(
        row=_ledger_row(erasure_id, now, steps_completed=out.steps_completed),
        cfg=recovery.RecoveryConfig(),
        result=result,
    )
    assert ran == [
        "raw_evidence.delete",
        "link_suggestions.delete",
        "change_requests.delete",
        "run_ledger.delete",
        "run_reads.delete",
        "instance_transfers.drop",
    ]
    assert result.completed == 1


async def test_recovery_resumes_failed_session_saga(monkeypatch: pytest.MonkeyPatch) -> None:
    """A saga whose census found evidence rows runs their owner step again, though its
    checkpoint names it: the session census decides, not the namespace one."""
    saga_runner(monkeypatch)
    ran = _recorded_steps(monkeypatch)
    result = recovery.RecoveryResult()
    await recovery._resume_one(
        row=_ledger_row(
            "00000000-0000-0000-0000-000000000001",
            datetime.now(UTC).replace(tzinfo=None),
            steps_completed=[*STEP_NAMES, "verify.residue"],
            residue=json.dumps({"loom.memory_evidence": 1}),
        ),
        cfg=recovery.RecoveryConfig(),
        result=result,
    )
    assert ran == ["raw_evidence.delete"]
    assert result.completed == 1


class _BindChecked:
    """The saga stub's ClickHouse behind the client's parameter check, which every
    statement passes before it is sent."""

    def __init__(self, stub: Any) -> None:
        self._stub = stub

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> Any:
        return await self._stub.query_one(sql, driver_params(params), **kw)

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
        return await self._stub.query_all(sql, driver_params(params), **kw)

    async def execute(self, sql: str, params: Any = None, **kw: Any) -> None:
        await self._stub.execute(sql, driver_params(params), **kw)


@pytest.mark.parametrize(
    ("scope_type", "scope_value", "unfenced"),
    [
        ("session", _scope(session_id="s\ud800"), (NS, {"s2"})),
        (
            "namespace_list",
            json.dumps({"namespaces": [NS, "gone\ud800"], "purge": True, "external": False}),
            ("other", {"s1"}),
        ),
    ],
    ids=["session", "namespace list"],
)
async def test_a_stored_scope_spelling_a_lone_surrogate_ends_abandoned(
    monkeypatch: pytest.MonkeyPatch,
    scope_type: str,
    scope_value: str,
    unfenced: tuple[str, set[str]],
) -> None:
    """A ledger row whose scope spells a lone surrogate inside its JSON stays readable.
    Fails when its last resume does not count the attempt and write the abandoned row, or
    when the row holds back intake of another session or namespace."""
    run = saga_runner(monkeypatch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _BindChecked(run.ch))
    written: list[Any] = []

    async def _keep(checkpoint: Any) -> None:
        written.append(checkpoint)

    monkeypatch.setattr(erasure_ledger, "insert_request_checkpoint", _keep)
    assert scope_value.isascii()  # as ClickHouse stores it: the escape, no surrogate
    row = _ledger_row(
        "00000000-0000-0000-0000-000000000002",
        datetime.now(UTC).replace(tzinfo=None),
        steps_completed=[],
    )
    row.update(scope_type=scope_type, scope_value=scope_value, attempts=4)
    result = recovery.RecoveryResult()
    await recovery._resume_one(row=row, cfg=recovery.RecoveryConfig(), result=result)
    assert result.failed_permanently == 1
    # A session saga's run again checkpoints after its start, before its steps.
    running = [("in_progress", 5, [])] if scope_type == "session" else []
    assert [(c["status"], c["attempts"], c["steps_completed"]) for c in written] == [
        *running,
        ("failed", 5, []),
        ("failed", 5, []),
    ]
    failed, abandoned = written[-2:]
    assert "VALIDATION_FAILED" in failed["failure_reason"]
    assert abandoned["failure_reason"].startswith(ABANDONED_REASON_PREFIX)
    assert not may_cover_intake(scope_type, scope_value, *unfenced)


def _ledger_row(
    erasure_id: str, requested_at: datetime, *, steps_completed: list[str], residue: str = ""
) -> dict[str, Any]:
    return {
        "id": erasure_id,
        "org": ORG,
        "scope_type": "session",
        "scope_value": _scope(),
        "requester": "r",
        "actor": "human:admin",
        "urgency": "normal",
        "purge": True,
        "mirror_marked": False,
        "attempts": 1,
        "steps_completed": steps_completed,
        "requested_at": requested_at,
        "failure_reason": "raw_evidence.delete: store unavailable",
        "residue": residue,
    }


# ---------------------------------------------------------------- the name it keeps


@needs_clickhouse
async def test_open_session_saga_keeps_name_in_use(tmp_path: Path) -> None:
    """A failed session saga of the name, which will still run, keeps it in use for the 6
    days a session row is read; a completed one does not, nor one of another name."""

    async def in_use(status: str, *, days_ago: float, namespace: str = NS) -> bool:
        ch = KeptCH(
            tmp_path / f"{status}-{days_ago}-{namespace}",
            *[ddl(t.removeprefix("loom.")) for t in namespace_census.STATE_TABLES],
        )
        await ch.execute(
            "INSERT INTO loom.erasure_requests"
            " (id, org, scope_type, scope_value, requester, status, requested_at)"
            " VALUES (generateUUIDv4(), 'o', 'session', {v:String}, 'r', {s:String},"
            " now() - toIntervalSecond({ago:UInt32}))",
            {"v": _scope(namespace), "s": status, "ago": int(days_ago * 86400)},
        )
        return await namespace_census.in_use(ORG, NS, [], ch=ch)  # type: ignore[arg-type]

    assert await in_use("failed", days_ago=1)
    # Older than SESSION_ROW_LIVE, though the 7-day TTL still keeps it.
    assert not await in_use("failed", days_ago=6 + 1 / 24)
    assert not await in_use("completed", days_ago=1)
    assert not await in_use("failed", days_ago=1, namespace="other")


def test_the_receipts_migration_constant_names_its_file() -> None:
    """The heartbeats tell a build that writes the receipts strictly by this number: a
    renumbered file must take the constant with it, and so must every mention of it in
    the docs, the file's name and the migration's number, and each mention of the last
    build before it, the number less one."""
    import re

    from server.core.paths import MIGRATIONS_DIR, REPO_ROOT

    this, before = str(saga.RECEIPTS_MIGRATION), str(saga.RECEIPTS_MIGRATION - 1)
    assert (MIGRATIONS_DIR / f"{this:0>3}_erasure_receipts.sql").exists()
    # Each doc's mentions, by a pattern its other rules' numbers do not match.
    mentions = {
        "docs/architecture/rolling-upgrades.md": (
            [r"(\d+)_erasure_receipts\.sql", r"applied migration (\d+) when"],
            [r"`205_session_erasure\.sql`[^.`]*? to (\d+)"],
        ),
        "docs/features/memory/retention-and-erasure.md": (
            [r"(\d+)_erasure_receipts\.sql"],
            [r"`205_session_erasure\.sql`[^.`]*? to (\d+)"],
        ),
        "docs/operations/backup-and-recovery.md": (
            [r"(\d+)_erasure_receipts\.sql", r"build before migration (\d+) wrote"],
            [r"`205_session_erasure\.sql`[^.`]*? to (\d+)", r"(?:every|any) build to (\d+)"],
        ),
    }
    for doc, (of_this, of_before) in mentions.items():
        text = re.sub(r"\s+", " ", (REPO_ROOT / doc).read_text())
        for patterns, want in ((of_this, this), (of_before, before)):
            for pattern in patterns:
                named = re.findall(pattern, text)
                assert named and set(named) == {want}, (doc, pattern, named)
