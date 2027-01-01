"""An erasure step waits on its mutation by polling system.mutations: which failures fail
the step, which ones ClickHouse retries, the bound that keeps such a wait inside the
`erasure_recovery` pass, and which command a step that sends a statement again waits on."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

import server.erasure.app.saga as saga
from scripts.ops import table_rebuild as tool
from server.core import ch as ch_core
from server.core import replicas
from server.erasure.app import saga_steps
from server.erasure.store import census as erasure_census
from server.erasure.store import ledger as erasure_ledger
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import steps_memory as memory_steps
from server.erasure.store.steps_proven import ProvenRecords
from server.erasure.workers import recovery
from server.settings import settings
from server.workers import pass_context
from server.workers.registry import pass_deadline_seconds
from tests.unit import clickhouse_local
from tests.unit.clock_fake import ManualClock, idle_time, needs_session_loop


def _mutation(reason: str = "", *, done: bool = False) -> dict[str, Any]:
    return {
        "mutation_id": "m9",
        "is_done": int(done),
        "parts_to_do": 0 if done else 1,
        "latest_fail_reason": reason,
    }


_DONE = _mutation(done=True)
_RUNNING = _mutation()
# A part that ran out of memory, which ClickHouse retries, and one that can never apply.
_OUT_OF_MEMORY = _mutation(
    "Code: 241. DB::Exception: Memory limit (total) exceeded: would use 1.80 GiB. "
    "(MEMORY_LIMIT_EXCEEDED) (version 26.11.1.1)"
)
_TYPE_MISMATCH = _mutation(
    "Code: 53. DB::Exception: Type mismatch in IN or VALUES section. (TYPE_MISMATCH)"
)


class _CH:
    """Counts 3 rows to mutate, and answers each poll of system.mutations with the next
    row of `polls`, then with the mutation done."""

    def __init__(self, polls: list[dict[str, Any]] | None = None) -> None:
        self.poll_rows = [[row] for row in polls or []]
        self.polls = 0

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"n": 3}

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        return None

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        assert "FROM system.mutations" in sql
        self.polls += 1
        return self.poll_rows.pop(0) if self.poll_rows else [_DONE]


class _Listing:
    """`system.mutations` as the read of a tag asks it: the commands whose text holds the
    pattern, the pending alone when the statement asks so, the newest `create_time` first
    with a tie in listing order, one row. `execute` registers a pending command under the
    tag it was sent, listed from `lag` reads later, and `query_one` counts 3 rows to
    mutate."""

    def __init__(self, *, lag: int = 0) -> None:
        self.lag = lag
        self.commands: list[dict[str, Any]] = []
        self.sent: list[str] = []
        # Each read: the commands it asked for, and the id and `is_done` of the row it
        # answered (None for no row).
        self.reads: list[tuple[str, tuple[str, int] | None]] = []

    def add(self, tag: str, *, done: bool, second: int = 0, lag: int = 0) -> str:
        """Register a command under `tag`, created in `second` and listed from `lag` reads
        later: its id."""
        mutation_id = f"{len(self.commands) + 1:010d}"
        self.commands.append(
            {
                "mutation_id": mutation_id,
                "command": f"DELETE WHERE (org = 'org-a') AND ('{tag}' = '{tag}')",
                "is_done": int(done),
                "create_time": second,
                "listed_from": len(self.reads) + lag,
            }
        )
        return mutation_id

    def finish(self) -> None:
        for command in self.commands:
            command["is_done"] = 1

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"n": 3}

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        tag = str((params or {})["erasure_mutation_tag"])
        self.sent.append(tag)
        self.add(tag, done=False, lag=self.lag)

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        assert "FROM system.mutations" in sql
        pattern = str((params or {})["pat"]).strip("%")
        pending_only = "is_done = 0" in sql
        listed = [
            command
            for command in self.commands
            if command["listed_from"] <= len(self.reads)
            and pattern in command["command"]
            and not (pending_only and command["is_done"])
        ]
        # `ORDER BY create_time DESC LIMIT 1`: the sort is stable, so a tie keeps the
        # listing order.
        rows = sorted(listed, key=lambda command: -command["create_time"])[:1]
        self.reads.append(
            (
                "pending" if pending_only else "any",
                (rows[0]["mutation_id"], rows[0]["is_done"]) if rows else None,
            )
        )
        return [
            {
                "mutation_id": command["mutation_id"],
                "is_done": command["is_done"],
                "parts_to_do": 1 - command["is_done"],
                "latest_fail_reason": "",
                "create_time": command["create_time"],
            }
            for command in rows
        ]


def _no_sleep(monkeypatch) -> None:
    async def _zero(_s: float) -> None:
        return None

    monkeypatch.setattr(erasure_mutations.asyncio, "sleep", _zero)


def _sleep_finishes(monkeypatch, ch: _Listing) -> None:
    """Each poll sleep ends with every command of `ch` finished."""

    async def _finish(_s: float) -> None:
        ch.finish()

    monkeypatch.setattr(erasure_mutations.asyncio, "sleep", _finish)


async def _wait(ch: _CH, **kw: Any) -> erasure_mutations.MutationRow | None:
    return await erasure_mutations.wait_for_mutation("loom.memory", "erasure:x", ch=ch, **kw)


async def test_a_mutation_that_keeps_failing_fails_the_step_with_the_reason(monkeypatch) -> None:
    _no_sleep(monkeypatch)
    ch = _CH([_TYPE_MISMATCH] * 4)
    with pytest.raises(erasure_mutations.MutationFailed, match="TYPE_MISMATCH"):
        await _wait(ch)
    assert ch.polls == 3


async def test_a_part_clickhouse_retries_for_memory_keeps_the_step_waiting(monkeypatch) -> None:
    _no_sleep(monkeypatch)
    ch = _CH([_OUT_OF_MEMORY] * 4)
    row = await _wait(ch)
    assert row is not None and row["is_done"] == 1 and ch.polls == 5


async def test_a_failure_after_memory_retries_fails_within_three_of_its_polls(monkeypatch) -> None:
    _no_sleep(monkeypatch)
    ch = _CH([_OUT_OF_MEMORY] * 3 + [_TYPE_MISMATCH] * 4)
    with pytest.raises(erasure_mutations.MutationFailed, match="TYPE_MISMATCH"):
        await _wait(ch)
    assert ch.polls == 6


async def test_a_memory_poll_between_failing_polls_does_not_restart_their_count(
    monkeypatch,
) -> None:
    _no_sleep(monkeypatch)
    ch = _CH([_TYPE_MISMATCH] * 2 + [_OUT_OF_MEMORY] + [_TYPE_MISMATCH] * 4)
    with pytest.raises(erasure_mutations.MutationFailed, match="TYPE_MISMATCH"):
        await _wait(ch)
    assert ch.polls == 4


async def test_failures_that_alternate_with_memory_fail_within_three_of_their_polls(
    monkeypatch,
) -> None:
    """One part runs out of memory and another can never apply, so the last failure
    alternates between them."""
    _no_sleep(monkeypatch)
    ch = _CH([_OUT_OF_MEMORY, _TYPE_MISMATCH, _TYPE_MISMATCH] * 50)
    with pytest.raises(erasure_mutations.MutationFailed, match="TYPE_MISMATCH"):
        await _wait(ch)
    assert ch.polls == 5


async def test_the_wait_warns_once_while_the_polls_keep_failing(monkeypatch, caplog) -> None:
    _no_sleep(monkeypatch)
    ch = _CH([_OUT_OF_MEMORY, _TYPE_MISMATCH] * 2 + [_OUT_OF_MEMORY])
    with caplog.at_level(logging.WARNING, logger=erasure_mutations.log.name):
        await _wait(ch)
    assert ch.polls == 6
    assert ["failed on a part" in r.getMessage() for r in caplog.records] == [True]


async def test_a_wait_past_the_budget_names_the_last_failure_reason(monkeypatch) -> None:
    _no_sleep(monkeypatch)
    ch = _CH([_OUT_OF_MEMORY] * 50)
    clock = iter([0.0, 0.0, 0.5, 1.0, 2.0, 5.0, 10.0])
    monkeypatch.setattr(erasure_mutations.time, "monotonic", lambda: next(clock, 10.0))
    with pytest.raises(erasure_mutations.MutationStillRunning, match="MEMORY_LIMIT_EXCEEDED"):
        await _wait(ch, wait_s=3.0)


async def test_a_mutation_still_running_past_the_budget_raises_not_hangs(monkeypatch) -> None:
    _no_sleep(monkeypatch)
    running = {"mutation_id": "m9", "is_done": 0, "parts_to_do": 3, "latest_fail_reason": ""}
    ch = _CH([running] * 50)
    clock = iter([0.0, 0.0, 0.5, 1.0, 2.0, 5.0, 10.0])
    monkeypatch.setattr(erasure_mutations.time, "monotonic", lambda: next(clock, 10.0))
    with pytest.raises(erasure_mutations.MutationStillRunning, match="parts_to_do=3"):
        await _wait(ch, wait_s=3.0)


async def test_a_mutation_never_observed_returns_none_after_the_grace(monkeypatch) -> None:
    _no_sleep(monkeypatch)
    ch = _CH()
    ch.poll_rows = [[]] * 50
    monkeypatch.setattr(erasure_mutations, "_MUTATION_FIRST_SEEN_GRACE_S", 0.0)
    assert await _wait(ch) is None
    assert ch.polls == 1


@pytest.fixture
async def _mutation_clock(request, monkeypatch) -> AsyncIterator[ManualClock]:
    """The loop and the mutation wait on one manual clock, which moves only while every
    task waits: a 1 s poll sleep moves it 1 s, and `asyncio.timeout` reads it. It starts
    on a whole second, so each 1 s and 5 s step lands exactly and the 45 s bound is
    reached on the poll the test expects."""
    needs_session_loop(request)
    loop = asyncio.get_running_loop()
    with idle_time(loop, ManualClock(t=float(math.ceil(loop.time())))) as clock:
        monkeypatch.setattr(erasure_mutations, "time", clock)
        yield clock


@pytest.mark.parametrize(
    "polls",
    [
        [_OUT_OF_MEMORY] * 200,
        [_OUT_OF_MEMORY] * 20 + [_TYPE_MISMATCH] + [_OUT_OF_MEMORY] * 200,
    ],
    ids=["out-of-memory", "another-reason-between"],
)
async def test_failing_polls_fail_the_step_after_their_bound(_mutation_clock, polls) -> None:
    ch = _CH(polls)
    began = _mutation_clock.monotonic()
    with pytest.raises(erasure_mutations.MutationFailed, match="MEMORY_LIMIT_EXCEEDED"):
        await _wait(ch)
    assert _mutation_clock.monotonic() - began == erasure_mutations._MUTATION_FAIL_WAIT_S


async def test_a_poll_without_a_failure_restarts_the_count_and_the_bound(_mutation_clock) -> None:
    # Polls at 0-30 s, then every 5 s: two type mismatches and memory to 29 s, a clean
    # poll at 30 s, then two type mismatches and memory to 70 s, and done at 75 s.
    ch = _CH(
        [_TYPE_MISMATCH] * 2
        + [_OUT_OF_MEMORY] * 28
        + [_RUNNING]
        + [_TYPE_MISMATCH] * 2
        + [_OUT_OF_MEMORY] * 6
    )
    row = await _wait(ch)
    assert row is not None and row["is_done"] == 1 and ch.polls == 40


@pytest.mark.usefixtures("no_mirrors")
async def test_a_mutation_out_of_memory_does_not_hold_the_recovery_pass(
    monkeypatch, _mutation_clock
) -> None:
    """Under the shortest pass deadline, `erasure_recovery` fails the step of a mutation
    that keeps running out of memory, counts the attempt and resumes the next saga."""
    monkeypatch.setattr(settings, "erasure_recovery_interval_seconds", 1)
    ran: list[str] = []
    checkpoints: list[dict[str, Any]] = []

    def stuck_row(erasure_id: str) -> dict[str, Any]:
        return {
            "id": erasure_id,
            "org": "o",
            "scope_type": "namespace",
            "scope_value": "lme-1",
            "requester": "cli",
            "actor": "",
            "urgency": "normal",
            "attempts": 0,
            "steps_completed": [],
            "requested_at": datetime.now(UTC).replace(tzinfo=None),
        }

    async def stuck(**kw):
        return [stuck_row("e1"), stuck_row("e2")]

    async def none(*args, **kw):
        return []

    async def one_step(org, namespace, *, completed, row, verify=None, external=True):
        ran.append(row["id"])
        ch = _CH([_OUT_OF_MEMORY] * 200 if row["id"] == "e1" else [])
        return [
            await saga._do_step(
                step_name="memory.tombstone",
                step_fn=lambda: memory_steps.delete_memory_by_namespace(org, namespace, ch=ch),
                completed=completed,
                row=row,
            )
        ]

    async def record(**kw):
        checkpoints.append(kw)

    async def nothing(*args, **kw):
        return None

    async def no_residue(*args, **kw):
        return {}

    monkeypatch.setattr(erasure_ledger, "list_stuck_in_progress", stuck)
    monkeypatch.setattr(erasure_ledger, "list_unabandoned_exhausted", none)
    # No erasure of the namespace waits for a reconcile.
    monkeypatch.setattr(erasure_ledger, "waiting", none)
    monkeypatch.setattr(saga, "_saga_namespace", one_step)
    monkeypatch.setattr(saga, "checkpoint", record)
    monkeypatch.setattr(saga.audit, "emit", nothing)
    monkeypatch.setattr(saga.webhooks, "announce_erasure", nothing)
    monkeypatch.setattr(erasure_census, "residue_census", no_residue)
    monkeypatch.setattr(erasure_census, "table_residue", no_residue)
    # As the supervisor runs a pass (`_bounded_pass`).
    async with asyncio.timeout(pass_deadline_seconds("erasure_recovery")):
        res = await recovery.run_pass(recovery.RecoveryConfig())
    assert ran == ["e1", "e2"] and res.resumed == 2 and res.completed == 1
    (failed,) = [c for c in checkpoints if c["status"] == "failed"]
    assert failed["row"]["id"] == "e1" and failed["row"]["attempts"] == 1
    assert failed["failure_reason"] == "memory.tombstone: MutationFailed"


class _NeverDone:
    """A replica that never lists a command the saga sends, as one that lost its Keeper
    session: each poll reads the command running on the replicas taken together, and the
    probe before a send finds none pending. Counts 3 rows to mutate."""

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"n": 3}

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        return None

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        assert "FROM system.mutations" in sql
        return [] if "is_done = 0" in sql else [_RUNNING]


@pytest.mark.usefixtures("no_mirrors")
async def test_a_recovery_pass_cuts_a_saga_a_replica_holds_and_keeps_its_tail(
    monkeypatch: pytest.MonkeyPatch, _mutation_clock: ManualClock
) -> None:
    """A replica never lists the first saga's delete. Fails when the saga's own run does
    not end the step's wait a minute before the pass's deadline (`pass_cut` in
    `saga._run_steps`), when that cut counts the attempt or leaves the row other than
    failed, when the pass starts the second saga in the minute it keeps, or when the
    pass's tail (the Postgres ledger copy, the saga states `LoomErasureBehind` reads, the
    owner notices) does not run before the supervisor cuts the pass."""
    ran: list[str] = []
    checkpoints: list[dict[str, Any]] = []
    tail: list[str] = []
    judged: list[BaseException] = []
    held = _NeverDone()

    def stuck_row(erasure_id: str) -> dict[str, Any]:
        return {
            "id": erasure_id,
            "org": "o",
            "scope_type": "namespace",
            "scope_value": "lme-1",
            "requester": "cli",
            "actor": "",
            "urgency": "normal",
            "attempts": 0,
            "steps_completed": [],
            "requested_at": datetime.now(UTC).replace(tzinfo=None),
        }

    async def stuck(**kw: Any) -> list[dict[str, Any]]:
        return [stuck_row("e1"), stuck_row("e2")]

    async def none(*args: Any, **kw: Any) -> list[Any]:
        return []

    async def one_step(org, namespace, *, completed, row, verify=None, external=True):
        ran.append(row["id"])
        return [
            await saga._do_step(
                step_name="memory.tombstone",
                step_fn=lambda: memory_steps.delete_memory_by_namespace(org, namespace, ch=held),
                completed=completed,
                row=row,
            )
        ]

    async def record(**kw: Any) -> None:
        checkpoints.append(kw)

    async def nothing(*args: Any, **kw: Any) -> None:
        return None

    async def no_residue(*args: Any, **kw: Any) -> dict[str, int]:
        return {}

    def tail_part(name: str) -> Any:
        async def part(*args: Any) -> None:
            tail.append(name)

        return part

    gives_back = saga._gives_back_attempt

    def judge(e: BaseException) -> bool:
        judged.append(e)
        return gives_back(e)

    monkeypatch.setattr(erasure_ledger, "list_stuck_in_progress", stuck)
    monkeypatch.setattr(erasure_ledger, "list_unabandoned_exhausted", none)
    monkeypatch.setattr(erasure_ledger, "waiting", none)
    monkeypatch.setattr(saga, "_saga_namespace", one_step)
    monkeypatch.setattr(saga, "checkpoint", record)
    monkeypatch.setattr(saga, "_gives_back_attempt", judge)
    monkeypatch.setattr(saga.audit, "emit", nothing)
    monkeypatch.setattr(saga.webhooks, "announce_erasure", nothing)
    monkeypatch.setattr(erasure_census, "residue_census", no_residue)
    monkeypatch.setattr(erasure_census, "table_residue", no_residue)
    monkeypatch.setattr(recovery, "_keep_pg_ledger", tail_part("ledger"))
    monkeypatch.setattr(recovery, "_publish_saga_states", tail_part("states"))
    monkeypatch.setattr(recovery, "_settle_owner_notices", tail_part("notices"))
    monkeypatch.setattr(recovery, "_judge_shadows", tail_part("shadows"))
    monkeypatch.setattr(saga_steps, "time", _mutation_clock)
    monkeypatch.setattr(pass_context, "time", _mutation_clock)
    began = _mutation_clock.monotonic()
    with pass_context.ensure_pass("erasure_recovery") as ctx:
        ctx.deadline_at = began + recovery.MAX_PASS_SECONDS
        # As the supervisor runs a pass (`_bounded_pass`).
        async with asyncio.timeout(recovery.MAX_PASS_SECONDS):
            res = await recovery.run_pass(recovery.RecoveryConfig())
    cut_at = recovery.MAX_PASS_SECONDS - saga_steps.PASS_MARGIN_S
    assert ran == ["e1"] and res.resumed == 1 and res.completed == 0
    assert _mutation_clock.monotonic() - began == cut_at
    assert judged and all(isinstance(e.cause, erasure_mutations.WaitCut) for e in judged)
    (failed,) = [c for c in checkpoints if c["status"] == "failed"]
    assert failed["row"]["id"] == "e1" and failed["row"]["attempts"] == 0
    assert tail == ["ledger", "states", "notices", "shadows"]


async def test_the_purge_s_wait_for_other_writers_ends_at_its_pass_s_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The proven-query purge waits for another writer's mutation on its tables for up to
    its own `erasure_mutation_wait_s`. Fails when that wait runs past its pass's cut, which
    the supervisor then cuts before the pass records the attempt, or when the cut counts
    the attempt."""
    _no_sleep(monkeypatch)

    async def running() -> bool:
        return True

    monkeypatch.setattr(saga_steps.decision_purge, "mutations_running", running)
    monkeypatch.setattr(saga_steps, "cut_left", lambda: 0.0)
    # The step's own deadline a second away: a wait the cut does not end returns there.
    with pytest.raises(erasure_mutations.WaitCut) as raised:
        await saga_steps._mutations_waited("", saga_steps.time.monotonic() + 1.0)
    assert not _counted(raised.value)


# The statement of a step that binds the org alone, as a saga runs it.
_SAGA = "e-1"
_STEP = "llm_response_cache.delete"
_TABLE = "loom.llm_response_cache"
_WHERE = "org = {org:String}"
_PARAMS = {"org": "org-a"}
_DIGITS = re.compile(r"[0-9a-f]{32}")


def _statement_tag(*, lightweight: bool = False) -> str:
    """The tag of the statement inside the running saga and step, as each sender names
    it."""
    mutation = "LIGHTWEIGHT DELETE" if lightweight else "DELETE"
    return erasure_mutations.mutation_tag(_TABLE, mutation, _WHERE, _PARAMS)


async def _send(ch: _Listing, *, lightweight: bool = False) -> erasure_mutations.MutationRow | None:
    if lightweight:
        return await erasure_mutations.run_lightweight_delete(
            _TABLE, where=_WHERE, params=dict(_PARAMS), ch=ch
        )
    return await erasure_mutations.run_mutation(
        _TABLE, mutation="DELETE", where=_WHERE, params=dict(_PARAMS), ch=ch
    )


@pytest.mark.parametrize(
    "lightweight", [False, True], ids=["run_mutation", "run_lightweight_delete"]
)
async def test_a_statement_sent_again_waits_on_the_command_it_sent(
    monkeypatch, lightweight: bool
) -> None:
    """A finished command of the statement is listed, and the command a run sends is not
    listed at the first read after the send. Fails when the wait returns on a command the
    run did not send, or when the sent tag is not the statement's tag followed by 32
    hexadecimal digits."""
    ch = _Listing(lag=1)
    _sleep_finishes(monkeypatch, ch)
    with erasure_mutations.saga_scope(_SAGA), erasure_mutations.step_scope(_STEP):
        tag = _statement_tag(lightweight=lightweight)
        finished = ch.add(tag, done=True)
        row = await _send(ch, lightweight=lightweight)
    sent = "0000000002"
    assert row is not None and row["mutation_id"] == sent != finished and row["is_done"] == 1
    # the probe, a read that lists no command of the send, and the read that lists it
    assert ch.reads == [("pending", None), ("any", None), ("any", (sent, 1))]
    (sent_tag,) = ch.sent
    assert sent_tag.startswith(tag) and _DIGITS.fullmatch(sent_tag[len(tag) :])


async def test_a_command_created_in_the_second_of_a_finished_one_is_the_one_waited_on(
    monkeypatch,
) -> None:
    """The finished command of an earlier send and the command a run sends share their
    `create_time`, and the listing holds the finished one first. Fails when the wait
    returns on the finished command, or when a send reads `system.mutations` more often
    than its probe and its polls."""
    ch = _Listing()
    _sleep_finishes(monkeypatch, ch)
    with erasure_mutations.saga_scope(_SAGA), erasure_mutations.step_scope(_STEP):
        finished = ch.add(f"{_statement_tag()}{uuid.uuid4().hex}", done=True)
        row = await _send(ch)
    sent = "0000000002"
    assert row is not None and row["mutation_id"] == sent != finished and row["is_done"] == 1
    # one read of the pending commands, then the sent command pending and, after the poll
    # sleep that finished it, done
    assert ch.reads == [("pending", None), ("any", (sent, 0)), ("any", (sent, 1))]


async def test_each_send_of_a_statement_carries_its_tag_and_digits_of_its_own(
    monkeypatch,
) -> None:
    """Two runs of a step send its statement, and a further run meets a pending command of
    it. Fails when two sends carry one tag, when the further run sends beside the pending
    command, when the rebuild tool keys a sent command by more than its saga, or when a
    tag outside a saga takes another form."""
    ch = _Listing()
    _sleep_finishes(monkeypatch, ch)
    with erasure_mutations.saga_scope(_SAGA), erasure_mutations.step_scope(_STEP):
        tag = _statement_tag()
        for _ in range(2):
            counted = await erasure_mutations.count_then_mutate(
                _TABLE,
                count_where=_WHERE,
                mutation="DELETE",
                mutation_where=_WHERE,
                params=dict(_PARAMS),
                final=False,
                ch=ch,
            )
            assert counted == 3
        first, second = ch.sent
        assert first != second
        assert all(s.startswith(tag) and _DIGITS.fullmatch(s[len(tag) :]) for s in ch.sent)
        # a command of the statement another run sent, in a later second
        pending = ch.add(f"{tag}{uuid.uuid4().hex}", done=False, second=1)
        row = await _send(ch)
        assert ch.sent == [first, second]
        assert row is not None and row["mutation_id"] == pending and row["is_done"] == 1
    assert tool.mutation_key(ch.commands[0]["command"]) == (
        "DELETE WHERE (org = 'org-a') AND ('erasure:e-1' = 'erasure:e-1')"
    )
    await _send(ch)
    assert re.fullmatch(r"erasure:[0-9a-f]{32}", ch.sent[2])


# A Replicated Loom database of two replicas, which names its cluster after itself.
_TWO_REPLICAS = {"replicated": 1, "n": 2}
_EVERY_REPLICA = "clusterAllReplicas({c:String}, system.mutations)"
_SERVERS = "(SELECT count() FROM system.clusters WHERE cluster = {c:String})"


@pytest.fixture
def cluster_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """The servers a read of system.mutations asks, read as a server reads them
    (`replicas.cluster`), where the suite asks the connected server alone."""
    monkeypatch.setattr(erasure_mutations, "replica_cluster", replicas.cluster)


class _Cluster:
    """Two replicas that count 3 rows to mutate, keep every read of system.mutations, and
    answer a probe for pending commands with none and a poll with the command done."""

    def __init__(self) -> None:
        self.reads: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return _TWO_REPLICAS if sql == replicas.CLUSTER_SQL else {"n": 3}

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        return None

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        assert "system.mutations" in sql
        self.reads.append((sql, dict(params or {})))
        return [] if "is_done = 0" in sql else [_DONE]


@pytest.mark.usefixtures("cluster_read")
@pytest.mark.parametrize(
    "lightweight", [False, True], ids=["run_mutation", "run_lightweight_delete"]
)
async def test_a_replicated_deployment_reads_the_mutations_of_every_replica(
    lightweight: bool,
) -> None:
    """A self-hosted ReplicatedMergeTree replica lists its own progress on a command. Fails
    when the probe before the send or the poll after it reads the connected replica
    alone, skips a replica that does not answer, or takes a command for done before as
    many servers list it done as the cluster has."""
    ch: Any = _Cluster()
    with erasure_mutations.saga_scope(_SAGA), erasure_mutations.step_scope(_STEP):
        row = await _send(ch, lightweight=lightweight)
    assert row is not None and row["is_done"] == 1
    assert [("is_done = 0" in sql) for sql, _ in ch.reads] == [True, False]  # probe, poll
    for sql, params in ch.reads:
        assert _EVERY_REPLICA in sql and "FROM system.mutations" not in sql
        assert f"count() = {_SERVERS}" in sql
        assert sql.rstrip().endswith("SETTINGS skip_unavailable_shards = 0")
        assert params["c"] == "loom"  # the cluster a Replicated database is named after


_LISTS = (
    "CREATE TABLE loom.replica_mutations (replica UInt8, database String, table String, "
    "mutation_id String, command String, create_time DateTime, is_done UInt8, "
    "parts_to_do Int64, latest_fail_reason String) ENGINE = Memory"
)
_CLUSTER = (
    "CREATE TABLE loom.replica_servers (cluster String) ENGINE = Memory",
    "INSERT INTO loom.replica_servers VALUES ('loom'), ('loom')",
)
# What system.mutations reads as on the replica a statement reaches, replica 1.
_CONNECTED = "(SELECT * EXCEPT replica FROM loom.replica_mutations WHERE replica = 1)"


def _quoted(text: str) -> str:
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


class _Replicas:
    """Two replicas of a Replicated Loom database, each with its own system.mutations,
    read through clickhouse-local: every replica's list is `loom.replica_mutations`, the
    connected replica's is replica 1's rows of it, and the cluster's servers are
    `loom.replica_servers`. `execute` registers the command it sends on replica 1, done,
    and on replica 2 as `other` says: running, failing, or not listed yet. `catch_up`
    finishes it on replica 2. A count reads `count` rows on replica 1."""

    def __init__(self, other: str, *, count: int = 3) -> None:
        self.other = other
        self.count = count
        self.lists: dict[int, dict[str, Any]] = {}
        self.sent: list[str] = []
        self.polls = 0

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return _TWO_REPLICAS if sql == replicas.CLUSTER_SQL else {"n": self.count}

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        tag = str((params or {})["erasure_mutation_tag"])
        self.sent.append(tag)
        self.list(tag)

    def list(self, tag: str, table: str = _TABLE) -> None:
        """Register a command carrying `tag` on `table`, as a send of it would."""
        self.lists[1] = self._row(tag, table, done=True)
        if self.other == "running":
            self.lists[2] = self._row(tag, table, done=False)
        elif self.other == "failing":
            reason = _TYPE_MISMATCH["latest_fail_reason"]
            self.lists[2] = self._row(tag, table, done=False, reason=reason)

    def catch_up(self) -> None:
        self.lists[2] = {**self.lists[1], "replica": 2}

    @staticmethod
    def _row(tag: str, table: str, *, done: bool, reason: str = "") -> dict[str, Any]:
        return {
            "replica": 1 if done else 2,
            "table": table.split(".", 1)[1],
            "command": f"DELETE WHERE (org = 'org-a') AND ('{tag}' = '{tag}')",
            "is_done": int(done),
            "parts_to_do": 0 if done else 1,
            "latest_fail_reason": reason,
        }

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.polls += "is_done = 0" not in sql
        if _EVERY_REPLICA in sql:
            sql = sql.replace(_EVERY_REPLICA, "loom.replica_mutations")
            sql = sql.replace("system.clusters", "loom.replica_servers")
        else:
            sql = sql.replace("FROM system.mutations", f"FROM {_CONNECTED}")
        rows = ", ".join(
            f"({r['replica']}, 'loom', '{r['table']}', '0000000001', "
            f"{_quoted(r['command'])}, '2026-12-01 00:00:00', {r['is_done']}, "
            f"{r['parts_to_do']}, {_quoted(r['latest_fail_reason'])})"
            for r in self.lists.values()
        )
        setup = [_LISTS, *_CLUSTER]
        if rows:
            setup.append(f"INSERT INTO loom.replica_mutations VALUES {rows}")
        return clickhouse_local.run(setup, sql, params)


def _replica_catches_up(monkeypatch: pytest.MonkeyPatch, ch: _Replicas) -> None:
    """Each poll sleep ends with the command finished on replica 2."""

    async def _catch_up(_s: float) -> None:
        ch.catch_up()

    monkeypatch.setattr(erasure_mutations.asyncio, "sleep", _catch_up)


_NO_BINARY = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)
_REPLICAS = pytest.mark.usefixtures("cluster_read")


@_NO_BINARY
@_REPLICAS
@pytest.mark.parametrize("other", ["running", "unlisted"])
async def test_the_wait_ends_once_every_replica_lists_the_command_done(
    monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    """The replica the statement reached lists the command done, and the other lists it
    running or does not list it yet. Fails when the wait returns before the other replica
    lists it done: a read it reaches would serve the rows after the step is recorded."""
    ch = _Replicas(other)
    _replica_catches_up(monkeypatch, ch)
    monkeypatch.setattr(erasure_mutations, "_MUTATION_FIRST_SEEN_GRACE_S", 0.0)
    row = await erasure_mutations.run_mutation(
        _TABLE, mutation="DELETE", where=_WHERE, params=dict(_PARAMS), ch=ch
    )
    assert row is not None and row["is_done"] == 1 and row["parts_to_do"] == 0
    assert ch.polls == 2


@_NO_BINARY
@_REPLICAS
async def test_a_failure_another_replica_reports_fails_the_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The replica the statement reached finished the command, and the other keeps failing
    on a part. Fails when the step is recorded done rather than failing with the reason."""
    _no_sleep(monkeypatch)
    ch = _Replicas("failing")
    with pytest.raises(erasure_mutations.MutationFailed, match="TYPE_MISMATCH"):
        await erasure_mutations.run_mutation(
            _TABLE, mutation="DELETE", where=_WHERE, params=dict(_PARAMS), ch=ch
        )
    assert ch.polls == erasure_mutations._MUTATION_FAIL_POLLS


@_NO_BINARY
@_REPLICAS
async def test_a_rerun_waits_on_its_command_another_replica_still_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An earlier run's send of the statement is done on the replica the probe reaches and
    running on the other. Fails when the run sends the statement again, or is recorded
    before the other replica lists it done."""
    ch = _Replicas("running")
    _replica_catches_up(monkeypatch, ch)
    with erasure_mutations.saga_scope(_SAGA), erasure_mutations.step_scope(_STEP):
        ch.list(f"{_statement_tag()}{uuid.uuid4().hex}")
        row = await erasure_mutations.run_mutation(
            _TABLE, mutation="DELETE", where=_WHERE, params=dict(_PARAMS), ch=ch
        )
    assert ch.sent == []
    assert row is not None and row["is_done"] == 1 and ch.polls == 2


@_REPLICAS
async def test_a_workers_read_of_its_own_mutation_goes_on_while_a_replica_is_down() -> None:
    """The patch-fold and retention passes find their own mutation by `latest_mutation`.
    Fails when a replica that does not answer fails that read, which stops the pass at its
    first partition while the replica is down; `count() = {servers}` still counts it
    against the command's being done. The erasure wait's reads keep failing instead."""
    ch: Any = _Cluster()
    since = datetime(2026, 12, 1, tzinfo=UTC)
    await erasure_mutations.latest_mutation(_TABLE, "fold:t", since=since, ch=ch)
    ((sql, params),) = ch.reads
    assert _EVERY_REPLICA in sql and f"count() = {_SERVERS}" in sql
    assert sql.rstrip().endswith("SETTINGS skip_unavailable_shards = 1")
    assert params["c"] == "loom"


def _census_counts_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The census finds no row in scope on the replica it reads."""

    async def no_names(*_args: Any, **_kw: Any) -> list[str]:
        return []

    async def no_rows(*_args: Any, **_kw: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(saga_steps, "census_spellings", no_names)
    monkeypatch.setattr(saga_steps, "census_contact_keys", no_names)
    monkeypatch.setattr(saga_steps.erasure_census, "residue_census", no_rows)


def _on_replicas(monkeypatch: pytest.MonkeyPatch, ch: _Replicas, *, caught_up: bool) -> None:
    """Every statement goes to the stand-in; replica 2 finishes its command at the first
    poll's sleep, or never within a wait of no time."""
    monkeypatch.setattr(erasure_mutations, "_default_client", lambda: ch)
    if caught_up:
        _replica_catches_up(monkeypatch, ch)
    else:
        monkeypatch.setattr(settings, "erasure_mutation_wait_s", 0)


_CAUGHT_UP = pytest.mark.parametrize("caught_up", [False, True], ids=["running", "caught-up"])
# Replica 2 still runs the first run's command, does not list it yet (as a replica that
# lost its Keeper session and never will), or finishes it at the first poll's sleep.
_REPLICA_2 = pytest.mark.parametrize(
    ("other", "caught_up"),
    [("running", False), ("unlisted", False), ("running", True)],
    ids=["running", "unlisted", "caught-up"],
)


def _counted(e: BaseException) -> bool:
    """Whether the census's failure `e` counts the saga's attempt."""
    return not saga._gives_back_attempt(saga_steps.ErasureStepError("verify.residue", e))


@_NO_BINARY
@_REPLICAS
@_REPLICA_2
async def test_a_rerun_that_counts_no_row_holds_the_census_until_every_replica_is_done(
    monkeypatch: pytest.MonkeyPatch, other: str, caught_up: bool
) -> None:
    """A run of the step sent its delete, whose wait stopped: replica 1, where the count
    of the run again reads, finished it, and replica 2 still runs it or does not list it
    yet. The run again counts no row and sends nothing. Fails when the census counts
    before replica 2 lists the delete done: the saga would complete while replica 2 serves
    the rows. A wait that runs out counts the attempt, so a replica that never lists the
    delete ends the saga abandoned."""
    ch = _Replicas(other, count=0)
    _on_replicas(monkeypatch, ch, caught_up=caught_up)
    _census_counts_nothing(monkeypatch)
    census = saga_steps._step_verify_residue("org-a", "user_id", "ada", {})
    with erasure_mutations.saga_scope(_SAGA), erasure_mutations.step_scope(_STEP):
        ch.list(f"{_statement_tag()}{uuid.uuid4().hex}")
        scoped = await erasure_mutations.delete_scoped(
            _TABLE, org="org-a", scope_where="1", params={}, ch=ch
        )
        assert scoped == 0 and ch.sent == []
        if caught_up:
            assert await census == 0
            return
        with pytest.raises(erasure_mutations.MutationStillRunning) as raised:
            await census
    assert _counted(raised.value)


@_NO_BINARY
@_REPLICAS
@_CAUGHT_UP
async def test_a_proven_query_run_that_finds_no_record_holds_the_census(
    monkeypatch: pytest.MonkeyPatch, caught_up: bool
) -> None:
    """A run of the proven-query step purged the records: replica 1 finished the
    history's mutation, and replica 2 still runs it. The run again finds no record on
    replica 1 and purges nothing. Fails when the census counts before replica 2 lists the
    mutation done."""
    ch = _Replicas("running")
    _on_replicas(monkeypatch, ch, caught_up=caught_up)
    _census_counts_nothing(monkeypatch)

    async def spellings(org: str, user_id: str) -> list[str]:
        return ["ada"]

    async def records(org: str, spelled: list[str]) -> ProvenRecords:
        return ProvenRecords({"loom.memory": {}, "loom.memory_versions": {}}, frozenset())

    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    monkeypatch.setattr(saga_steps.proven_steps, "proven_records", records)
    census = saga_steps._step_verify_residue("org-a", "user_id", "ada", {})
    with erasure_mutations.saga_scope(_SAGA):
        with erasure_mutations.step_scope(_STEP):
            ch.list(erasure_mutations.step_tag(), "loom.memory_versions")
            assert await saga_steps._step_purge_proven_queries_by_user("org-a", "ada") == 0
        if caught_up:
            assert await census == 0
        else:
            with pytest.raises(erasure_mutations.MutationStillRunning):
                await census


@_NO_BINARY
@_REPLICAS
@_CAUGHT_UP
async def test_a_speaker_census_waits_until_every_replica_is_done(
    monkeypatch: pytest.MonkeyPatch, caught_up: bool
) -> None:
    """A speaker saga's step sent a command that replica 2 still runs. Fails when the
    speaker census (`speaker_saga.step_verify`) counts before replica 2 lists it done."""
    from server.erasure.app import speaker_saga

    ch = _Replicas("running")
    _on_replicas(monkeypatch, ch, caught_up=caught_up)

    async def landed(*_args: Any) -> None:
        return None

    async def nothing_left(_run: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(speaker_saga, "_wait_for_turns", landed)
    monkeypatch.setattr(speaker_saga, "speaker_residue", nothing_left)
    run: Any = SimpleNamespace(detail={})
    with erasure_mutations.saga_scope(_SAGA):
        with erasure_mutations.step_scope("speaker.rewrite"):
            ch.list(erasure_mutations.step_tag())
        if caught_up:
            assert await speaker_saga.step_verify(run, {}) == 0
        else:
            with pytest.raises(erasure_mutations.MutationStillRunning):
                await speaker_saga.step_verify(run, {})


@_NO_BINARY
@_REPLICAS
@_REPLICA_2
async def test_a_release_run_again_that_finds_nothing_left_waits_for_every_replica(
    monkeypatch: pytest.MonkeyPatch, other: str, caught_up: bool
) -> None:
    """A released document's first run sent its delete, whose wait failed: replica 1,
    where the run again reads, finished it, and replica 2 still runs it or does not list
    it yet. The run again's steps send nothing and its residue reads none left. Fails when
    the run ends, which marks the document's rows done, before replica 2 lists the delete
    done: replica 2 would serve the released document."""
    from server.erasure.app import hold_waits
    from server.erasure.domain.held_scope import DocFilter
    from server.erasure.store import steps_held

    ch = _Replicas(other)
    _on_replicas(monkeypatch, ch, caught_up=caught_up)
    f = DocFilter(mode="include", doc_keys=((1,),), docs=(("legal", "doc://a"),))

    async def release_keys(*_args: Any, **_kw: Any) -> steps_held.ReleaseKeys:
        return steps_held.ReleaseKeys(filter=f)

    async def no_vectors(*_args: Any, **_kw: Any) -> bool:
        return False

    async def nothing(*_args: Any, **_kw: Any) -> int:
        return 0

    async def none_left(*_args: Any, **_kw: Any) -> dict[str, int]:
        return {"doc://a": 0}

    monkeypatch.setattr(saga_steps, "NAMESPACE_STEPS", ())
    monkeypatch.setattr(saga_steps, "forget_copy_by_ns", nothing)
    monkeypatch.setattr(steps_held, "release_keys", release_keys)
    monkeypatch.setattr(steps_held, "released_have_vectors", no_vectors)
    monkeypatch.setattr(erasure_census, "document_residue", none_left)
    with erasure_mutations.saga_scope(_SAGA), erasure_mutations.step_scope(_STEP):
        ch.list(f"{_statement_tag()}{uuid.uuid4().hex}")
    run = hold_waits._run_docs("org-a", "legal", ["doc://a"], erasure_id=_SAGA, user_id="")
    if caught_up:
        await run
    else:
        with pytest.raises(erasure_mutations.MutationStillRunning):
            await run


class _Unanswered:
    """Two replicas, whose read of every replica fails with `error`."""

    def __init__(self, error: str) -> None:
        self.error = error

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        assert sql == replicas.CLUSTER_SQL
        return _TWO_REPLICAS

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        assert _EVERY_REPLICA in sql
        raise DatabaseError(self.error)


_NO_ANSWER = (
    "Code: 279. DB::NetException: All connection tries failed. (ALL_CONNECTION_TRIES_FAILED)"
)
_NO_GRANT = "Code: 497. DB::Exception: loom: Not enough privileges. (ACCESS_DENIED)"


@_REPLICAS
@pytest.mark.parametrize(
    ("error", "outage"), [(_NO_ANSWER, True), (_NO_GRANT, False)], ids=["unreachable", "no-grant"]
)
async def test_a_replica_that_does_not_answer_gives_the_census_attempt_back(
    monkeypatch: pytest.MonkeyPatch, error: str, outage: bool
) -> None:
    """Fails when a replica that does not answer counts the attempt: an outage of
    `max_attempts` recovery passes would abandon every erasure in flight. A replica that
    refuses the read, as one whose remote user lacks the grant, counts it, so the saga
    ends abandoned for a person to fix the grant and resume it."""
    ch = _Unanswered(error)
    monkeypatch.setattr(erasure_mutations, "_default_client", lambda: ch)
    _census_counts_nothing(monkeypatch)
    with (
        erasure_mutations.saga_scope(_SAGA),
        pytest.raises((erasure_mutations.ReplicaUnreachable, DatabaseError)) as raised,
    ):
        await saga_steps._step_verify_residue("org-a", "user_id", "ada", {})
    assert isinstance(raised.value, erasure_mutations.ReplicaUnreachable) is outage
    assert _counted(raised.value) is not outage


class _Pending:
    """Two replicas on which a command of the saga on `loom.t` stays pending: the wait
    before the census finds it, and each poll lists it running. No clickhouse-local, so a
    wait of minutes on the manual clock runs at once."""

    def __init__(self) -> None:
        self.polls = 0

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        assert sql == replicas.CLUSTER_SQL
        return _TWO_REPLICAS

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        assert _EVERY_REPLICA in sql
        if sql.lstrip().startswith("SELECT DISTINCT database, table"):
            return [{"database": "loom", "table": "t"}]
        self.polls += 1
        return [_RUNNING]


def _in_pass(monkeypatch: pytest.MonkeyPatch, clock: ManualClock, left_s: float) -> None:
    """A worker pass with `left_s` seconds to its deadline, on the wait's manual clock."""
    monkeypatch.setattr(saga_steps, "time", clock)
    monkeypatch.setattr(saga_steps.pass_context, "time_left", lambda: left_s)


@_REPLICAS
@pytest.mark.parametrize(
    ("wait_s", "pass_left_s", "waited_s", "cut"),
    [
        (3600, math.inf, saga_steps.CENSUS_WAIT_S, False),
        (100, math.inf, 100.0, False),
        (3600, 200.0, 140.0, True),
        (3600, 30.0, 0.0, True),
    ],
    ids=["own-bound", "setting", "pass-deadline", "pass-nearly-over"],
)
async def test_each_census_wait_ends_inside_its_recovery_pass(
    monkeypatch: pytest.MonkeyPatch,
    _mutation_clock: ManualClock,
    wait_s: int,
    pass_left_s: float,
    waited_s: float,
    cut: bool,
) -> None:
    """The wait before the census lasts `CENSUS_WAIT_S`, or `erasure_mutation_wait_s` when
    shorter, and ends a minute before its worker pass's deadline when that comes first.
    Fails when one saga's wait can hold its recovery pass past the deadline, or when a
    wait the pass cut counts the attempt (the pass ran out, not the replica), or one that
    ran out on its own bound gives it back."""
    ch = _Pending()
    monkeypatch.setattr(erasure_mutations, "_default_client", lambda: ch)
    monkeypatch.setattr(settings, "erasure_mutation_wait_s", wait_s)
    _in_pass(monkeypatch, _mutation_clock, pass_left_s)
    began = _mutation_clock.monotonic()
    with (
        erasure_mutations.saga_scope(_SAGA),
        saga_steps.pass_cut(),
        pytest.raises(
            (erasure_mutations.MutationStillRunning, erasure_mutations.WaitCut)
        ) as raised,
    ):
        await saga_steps.every_replica_done()
    assert _mutation_clock.monotonic() - began == waited_s and ch.polls >= 1
    assert isinstance(raised.value, erasure_mutations.WaitCut) is cut
    assert _counted(raised.value) is not cut


@_NO_BINARY
@_REPLICAS
@pytest.mark.parametrize(
    ("wait_s", "waited_s", "cut"), [(3600, 30.0, True), (10, 10.0, False)], ids=["pass", "own"]
)
async def test_a_step_waiting_on_a_replica_that_never_lists_its_command_ends_inside_its_pass(
    monkeypatch: pytest.MonkeyPatch,
    _mutation_clock: ManualClock,
    wait_s: int,
    waited_s: float,
    cut: bool,
) -> None:
    """Replica 2 lost its Keeper session: it answers every read and never lists the step's
    delete. Fails when the step's own wait, an hour by default, runs past a minute before
    its recovery pass's deadline, which the supervisor then cuts before the pass records
    the attempt or publishes the saga states, or when a wait the pass's end cut counts the
    attempt. A wait that runs out its own limit first counts it."""
    ch = _Replicas("unlisted")
    monkeypatch.setattr(settings, "erasure_mutation_wait_s", wait_s)
    _in_pass(monkeypatch, _mutation_clock, 90.0)
    began = _mutation_clock.monotonic()
    with (
        erasure_mutations.saga_scope(_SAGA),
        saga_steps.pass_cut(),
        erasure_mutations.step_scope(_STEP),
        pytest.raises(
            (erasure_mutations.MutationStillRunning, erasure_mutations.WaitCut)
        ) as raised,
    ):
        await _send(ch)
    assert len(ch.sent) == 1 and _mutation_clock.monotonic() - began == waited_s
    assert isinstance(raised.value, erasure_mutations.WaitCut) is cut
    assert _counted(raised.value) is not cut


@_REPLICAS
async def test_a_release_page_a_replica_holds_ends_at_its_legs_share_of_the_pass(
    monkeypatch: pytest.MonkeyPatch, _mutation_clock: ManualClock
) -> None:
    """A released document's first run sent a delete that replica 2 never finishes. Fails
    when the run again of its page waits past its leg's `stop_at`, a share of the
    governance pass, which leaves the pass's later legs what remains, or when the page's
    rows are marked done rather than left waiting."""
    from collections import defaultdict

    from server.erasure.app import hold_waits
    from server.erasure.domain.held_scope import DocFilter
    from server.erasure.store import steps_held

    ch = _Pending()
    monkeypatch.setattr(erasure_mutations, "_default_client", lambda: ch)
    monkeypatch.setattr(hold_waits, "time", _mutation_clock)
    _in_pass(monkeypatch, _mutation_clock, 600.0)
    f = DocFilter(mode="include", doc_keys=((1,),), docs=(("legal", "doc://a"),))

    async def release_keys(*_args: Any, **_kw: Any) -> steps_held.ReleaseKeys:
        return steps_held.ReleaseKeys(filter=f)

    async def no_vectors(*_args: Any, **_kw: Any) -> bool:
        return False

    async def nothing(*_args: Any, **_kw: Any) -> int:
        return 0

    monkeypatch.setattr(saga_steps, "NAMESPACE_STEPS", ())
    monkeypatch.setattr(saga_steps, "forget_copy_by_ns", nothing)
    monkeypatch.setattr(steps_held, "release_keys", release_keys)
    monkeypatch.setattr(steps_held, "released_have_vectors", no_vectors)
    hold_waits.load_runners()
    runner = hold_waits.RELEASE_RUNNERS["namespace"]
    page = [{"source_uri": "doc://a", "erasure_id": _SAGA}]
    run = hold_waits._Pass(finished=defaultdict(list), indexed=set())
    began = _mutation_clock.monotonic()
    ran = await hold_waits._run_page(
        "org-a", "legal", runner, _SAGA, page, run, "namespace", began + 20.0
    )
    assert ran and run.left and not run.finished["namespace"]
    assert _mutation_clock.monotonic() - began == 20.0


class _Driver:
    """The ClickHouse driver under `CHClient`: keeps each statement it is sent and the
    parameters bound to it."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def command(self, sql: str, parameters: Any = None, settings: Any = None) -> None:
        self.sent.append((sql, dict(parameters or {})))


async def test_each_mutation_of_rows_a_saga_sends_carries_the_saga_s_mark() -> None:
    """A statement with `lightweight_deletes_sync = 2` or `mutations_sync = 2` carries no
    tag of its own. Fails when one a saga sends does not carry the saga's prefix, which the
    wait before the census finds it by, or when a statement that is no mutation of rows,
    or one outside a saga, carries it."""
    driver = _Driver()
    client = ch_core.CHClient()
    client._client = driver
    delete = "DELETE FROM loom.t WHERE k = {k:UInt8} SETTINGS lightweight_deletes_sync = 2"
    with erasure_mutations.saga_scope(_SAGA):
        await client.execute(delete, {"k": 1})
        await client.execute("ALTER TABLE loom.t UPDATE v = 0 WHERE k = 1", {})
        await client.execute("ALTER TABLE loom.t DROP PARTITION ID {p:String}", {"p": "x"})
    await client.execute(delete, {"k": 1})
    (lightweight, bound), (update, _), (drop, _), (outside, _) = driver.sent
    mark = "({loom_mutation_mark:String} = {loom_mutation_mark:String})"
    assert lightweight.index(mark) < lightweight.index("SETTINGS")
    assert bound["loom_mutation_mark"] == "erasure:e-1:" and update.rstrip().endswith(mark)
    assert mark not in drop and mark not in outside


@_NO_BINARY
def test_the_mark_reaches_the_command_system_mutations_lists() -> None:
    """Fails when ClickHouse lists a marked mutation's command without the mark's value,
    which the reads of system.mutations find a saga's commands by."""
    with erasure_mutations.saga_scope(_SAGA):
        sql, params = ch_core._marked(
            "ALTER TABLE loom.t DELETE WHERE k = {k:UInt8} SETTINGS mutations_sync = 1", {"k": 1}
        )
    setup = [
        "CREATE TABLE loom.t (k UInt8) ENGINE = MergeTree ORDER BY k",
        "INSERT INTO loom.t VALUES (1), (2)",
        sql,
    ]
    rows = clickhouse_local.run(
        setup, "SELECT command FROM system.mutations WHERE database = 'loom'", params
    )
    assert "'erasure:e-1:' = 'erasure:e-1:'" in rows[0]["command"]
