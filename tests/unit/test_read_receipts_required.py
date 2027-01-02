"""Required read receipts (`audit_reads_required`): which reads commit their receipts
before the reply, the one insert each store's share sends, and the refusal of a read whose
receipts are not committed, directly and under a reply budget."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from collections.abc import Awaitable, Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import context
from server.auth.context import OrgScopeFilter, set_current_auth
from server.auth.jwt import AuthInfo
from server.core import instances
from server.core.diagnostics import private_work
from server.core.read_envelope import NO_BUDGET, ReplyBudget, bind_budget
from server.memory.app import after_write, read_batch, receipt_commit
from server.memory.app import read_receipts as rr
from server.memory.app.receipt_commit import ReceiptsUnavailable, receipt_required
from server.memory.domain.read_receipts import MEMORY, RECEIPT_COVERAGE_MIGRATION, Item
from server.memory.store import read_receipts as store
from server.observability import metrics
from server.settings import settings
from tests.unit.bot_auth_shapes import auth_shapes, person
from tests.unit.test_read_receipts import (
    _WRITES,
    RECEIPTED_BEFORE,
    RECEIPTED_GATED,
    _answers,
    _receipts_wrapper,
)

SHA = "a" * 64
# The reply budget `_as_transport` runs a call under, unless the test names another.
_CALL_BUDGET = ReplyBudget(1_000, "call")
# The commit through the client, which the `stored` fixture stands in for.
_INSERT_COMMITTED = store.insert_committed
_INPUT = SimpleNamespace(org="o", namespace="n", agent="codex")
BOT_SHAPES = ["own", "agent", "acting_for", "delegation"]


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """Required receipts under `bots`, the batched receipts off, and every live replica
    able to erase a receipt: each committed insert as (table, rows), each batched insert's
    rows, and each refusal counted, by table."""
    seen = SimpleNamespace(committed=[], queued=[], refused=[], waits=[])

    async def insert_committed(table: str, rows: list[dict[str, Any]], **_kw: Any) -> None:
        seen.committed.append((table, rows))

    async def insert(rows: list[dict[str, Any]], **_kw: Any) -> None:
        seen.queued.append(rows)

    def record(table: str, wait_ms: float | None, *, refused: bool) -> None:
        if refused:
            seen.refused.append(table)
        if wait_ms is not None:
            seen.waits.append(table)

    monkeypatch.setattr(store, "insert_committed", insert_committed)
    monkeypatch.setattr(rr.RECEIPTS, "insert", insert)
    monkeypatch.setattr(rr.PRIVATE, "insert", insert)
    monkeypatch.setattr(metrics, "record_receipt_commit", record)
    monkeypatch.setattr(instances, "live_rows", lambda: [{"schema_version": store.MIGRATION_V2}])
    monkeypatch.setattr(settings, "read_receipts_enabled", False)
    monkeypatch.setattr(settings, "audit_reads_required", "bots")
    monkeypatch.setattr(read_batch, "_SEND_INTERVAL_S", 0)
    rr._reset_for_tests()
    read_batch._reset_for_tests()
    receipt_commit._reset_for_tests()
    yield seen
    rr._reset_for_tests()
    read_batch._reset_for_tests()
    receipt_commit._reset_for_tests()


def _note_k() -> None:
    rr.note_memory("n", "k", version=3, sha256=SHA)


def _op(note: Callable[[], None] = _note_k, out: Any = None, items_of: Any = None) -> Any:
    """A receipted op whose handler makes `note`'s notes and answers `out`."""

    async def handler(_input: Any) -> Any:
        note()
        return out

    return rr.records_receipts(items_of)(handler)


def _read(auth: AuthInfo | None, op: Any = None, input: Any = _INPUT) -> Any:
    """One read through `op` (a read of memory `k`) by `auth`, then the writes it queued."""

    async def go() -> Any:
        set_current_auth(auth)
        out = await (op or _op())(input)
        await after_write.drain()
        return out

    return asyncio.run(go())


def _keys(rows: list[dict[str, Any]]) -> list[str]:
    return [r["item_key"] for r in rows]


def test_the_gate_constant_names_its_migration() -> None:
    from pathlib import Path

    from server.memory.domain.read_receipts import RECEIPT_COMMIT_MIGRATION

    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    [path] = migrations.glob("*_receipt_commit_gate.sql")
    assert int(path.name.split("_")[0]) == RECEIPT_COMMIT_MIGRATION


def test_the_coverage_gate_constant_names_its_migration() -> None:
    from pathlib import Path

    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    [path] = migrations.glob("*_receipt_coverage_gate.sql")
    assert int(path.name.split("_")[0]) == RECEIPT_COVERAGE_MIGRATION


def _registered(monkeypatch: pytest.MonkeyPatch, name: str, answer: Any) -> Any:
    """The registered op `name`, its read stood in by one that notes memory `k` and
    answers `answer`."""
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME[name].handler

    async def read(_input: Any) -> Any:
        _note_k()
        return answer

    monkeypatch.setattr(op, "__wrapped__", read)
    return op


def _live_at(monkeypatch: pytest.MonkeyPatch, *versions: int) -> None:
    rows = [{"schema_version": v} for v in versions]
    monkeypatch.setattr(instances, "live_rows", lambda: rows)


def _timeline(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, Any]:
    """memory.timeline, receipted from the coverage migration on, its read answering an
    event of memory `k`: (the op, its input, its answer)."""
    from server.memory.api.models_temporal import MemoryTimelineInput, MemoryTimelineOutput

    event = {"memory_key": "k", "memory_type": "semantic", "content_excerpt": "x"}
    event |= {"created_at": "2026-01-01T00:00:00Z", "namespace": "n"}
    answer = MemoryTimelineOutput.model_validate({"events": [event], "total_matching": 1})
    timeline = MemoryTimelineInput(org="o", namespace="n", agent="codex")
    return _registered(monkeypatch, "memory.timeline", answer), timeline, answer


def _stand_in(monkeypatch: pytest.MonkeyPatch, name: str) -> tuple[Any, Any, Any, list[str]]:
    """The registered op `name`, its read stood in by its answer of `_answers`, receipts on:
    (the op, its input, its answer, the keys of the receipts it writes)."""
    from server.memory.store import served
    from server.operations.registry import OPERATIONS_BY_NAME

    input, answer, note, expected = _answers()[name]
    op = OPERATIONS_BY_NAME[name].handler

    async def read(_input: Any) -> Any:
        note()
        return answer

    async def no_served_rows(*_a: Any, **_kw: Any) -> int:
        return 0

    monkeypatch.setattr(_receipts_wrapper(op), "__wrapped__", read)
    monkeypatch.setattr(served, "record_served", no_served_rows)
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    return op, input, answer, [receipt[2] for receipt in expected]


@pytest.mark.parametrize("name", sorted(RECEIPTED_GATED))
def test_a_read_an_older_release_serves_unreceipted_commits_first_once_none_is_live(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Fails when a bot's read of a newly receipted op waits on its receipts while an
    older process is live, which serves the op with none (`required_from` dropped from
    its wrapper), or does not wait once every live process receipts it."""
    op, input, answer, keys = _stand_in(monkeypatch, name)
    bot = auth_shapes("b1")["own"]
    _live_at(monkeypatch, RECEIPT_COVERAGE_MIGRATION, RECEIPT_COVERAGE_MIGRATION - 1)
    assert _read(bot, op, input) is answer
    assert stored.committed == [] and [_keys(rows) for rows in stored.queued] == [keys]
    _live_at(monkeypatch, RECEIPT_COVERAGE_MIGRATION, RECEIPT_COVERAGE_MIGRATION)
    assert _read(bot, op, input) is answer
    assert [_keys(rows) for _, rows in stored.committed] == [keys]
    assert len(stored.queued) == 1 and stored.refused == []


@pytest.mark.parametrize("name", sorted(RECEIPTED_BEFORE))
def test_a_read_every_release_receipts_commits_first_beside_an_older_process(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Fails when a bot's read of an op receipted before the coverage migration queues
    its receipts while a process below that migration is live: that process receipts
    the op too, so the gate does not apply to it (a `required_from` added to its
    wrapper)."""
    op, input, answer, keys = _stand_in(monkeypatch, name)
    _live_at(monkeypatch, RECEIPT_COVERAGE_MIGRATION, RECEIPT_COVERAGE_MIGRATION - 1)
    assert _read(auth_shapes("b1")["own"], op, input) is answer
    assert [_keys(rows) for _, rows in stored.committed] == [keys]
    assert stored.queued == [] and stored.refused == []


@pytest.mark.parametrize("name", ["memory.pin", "memory.set"])
def test_a_dry_run_queues_its_receipts_while_an_older_process_is_live(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """A write's dry run is a read of the close rows, and an older process serves it with
    no receipt: fails when it waits on its receipts while such a process is live."""
    op, input, _answer, keys = _stand_in(monkeypatch, name)
    _live_at(monkeypatch, RECEIPT_COVERAGE_MIGRATION, RECEIPT_COVERAGE_MIGRATION - 1)
    _read(auth_shapes("b1")["own"], op, input.model_copy(update={"dry_run": True}))
    assert stored.committed == [] and [_keys(rows) for rows in stored.queued] == [keys]


def test_a_read_an_older_release_serves_unreceipted_is_refused_with_no_process_list(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no read of the live processes, such a read is refused as every covered read
    is: whether an older process is live is not known."""
    op, timeline, _ = _timeline(monkeypatch)
    _live_at(monkeypatch)
    with pytest.raises(ReceiptsUnavailable):
        _read(auth_shapes("b1")["own"], op, timeline)
    assert stored.committed == [] and stored.queued == [] and stored.refused == [store.TABLE]


@pytest.mark.parametrize("name", sorted(_WRITES))
def test_a_write_queues_its_receipts_and_a_dry_run_commits_them(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """A write's receipts are what its answer names beside the write: the close rows its
    conflict check served (`peers`), or the documents resting on a decision. Fails when a
    bot's write waits on them, which a refusal would answer after the write landed, or
    when the dry run of a write that has one, a similarity read that writes nothing, does
    not."""
    from server.operations.registry import OPERATIONS_BY_NAME

    write, answer, note, expected = _answers()[name]
    keys = [receipt[2] for receipt in expected]
    op = OPERATIONS_BY_NAME[name].handler

    async def read(_input: Any) -> Any:
        note()
        return answer

    monkeypatch.setattr(_receipts_wrapper(op), "__wrapped__", read)
    bot = auth_shapes("b1")["own"]
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    _live_at(monkeypatch, RECEIPT_COVERAGE_MIGRATION)
    _read(bot, op, write)
    assert stored.committed == [] and [_keys(rows) for rows in stored.queued] == [keys]
    if "dry_run" in type(write).model_fields:
        _read(bot, op, write.model_copy(update={"dry_run": True}))
        assert [_keys(rows) for _, rows in stored.committed] == [keys]


def test_a_catch_up_that_moves_the_position_queues_its_receipts(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a bot's code.catch_up that kept its position (`remembered`) waits on its
    receipts: its handler has moved the caller's position by then, so a refusal would
    leave the list unserved and a retry from the position would skip it. Fails too when a
    call that asked with `remember` and kept nothing queues them: it moved nothing, so it
    is a read and commits them first, as the call without `remember` does."""
    from server.code.api.models_history import CodeCatchUpInput, CodeCatchUpOutput

    ref = {"memory_key": "k", "namespace": "n"}
    kept = CodeCatchUpOutput(
        groups=[{"module": "m", "prs": [{"pr_number": 1, "decisions": [ref]}]}],
        remembered=True,
    )
    unkept = kept.model_copy(update={"remembered": False, "remember_cause": "already_past"})
    op = _registered(monkeypatch, "code.catch_up", kept)
    catch_up = CodeCatchUpInput(org="o", namespace="n", remember=True)
    bot = auth_shapes("b1")["own"]
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    _live_at(monkeypatch, RECEIPT_COVERAGE_MIGRATION)
    assert _read(bot, op, catch_up) is kept
    assert stored.committed == [] and [_keys(rows) for rows in stored.queued] == [["k"]]
    op = _registered(monkeypatch, "code.catch_up", unkept)
    assert _read(bot, op, catch_up) is unkept
    assert [_keys(rows) for _, rows in stored.committed] == [["k"]]
    _read(bot, op, catch_up.model_copy(update={"remember": False}))
    assert [_keys(rows) for _, rows in stored.committed] == [["k"], ["k"]]
    assert len(stored.queued) == 1


@pytest.mark.parametrize("stores", [True, False])
def test_a_held_catch_up_commits_before_it_keeps_the_position(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, stores: bool
) -> None:
    """While the transport holds a call's receipts for its run record (`holding`), the
    position a bot's code.catch_up keeps waits for the release (`once_served`), which
    commits the receipts first. Fails when the receipts queue, or when a refused commit
    still moves the position."""
    from server.code.api.models_history import CodeCatchUpInput

    op, moved = _keeping_catch_up(monkeypatch)

    async def down(_table: str, _rows: list[dict[str, Any]], **_kw: Any) -> None:
        raise RuntimeError("quorum not reached")

    if not stores:
        monkeypatch.setattr(store, "insert_committed", down)

    async def go() -> None:
        set_current_auth(auth_shapes("b1")["own"])
        with rr.holding() as release:
            await op(CodeCatchUpInput(org="o", namespace="n", remember=True))
            assert moved == [] and stored.committed == []
            if stores:
                await release()
            else:
                with pytest.raises(ReceiptsUnavailable):
                    await release()
        await after_write.drain()

    asyncio.run(go())
    assert stored.queued == []
    assert moved == ([True] if stores else [])
    assert [_keys(rows) for _, rows in stored.committed] == ([["k"]] if stores else [])


def test_a_catch_up_held_to_a_budgets_flush_queues_once_its_position_moved(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under a reply budget, the release hands a held catch-up's receipts to the flush and
    keeps its position before the reply is fitted. Fails when the flush then waits on its
    receipts, which a refusal would answer with the position moved."""
    from server.code.api.models_history import CodeCatchUpInput

    op, moved = _keeping_catch_up(monkeypatch)

    async def go() -> None:
        with rr.holding() as release:
            answer = await op(CodeCatchUpInput(org="o", namespace="n", remember=True))
            await release()
        assert moved == [True] and stored.committed == []
        await rr.flush_deferred(answer.model_dump(mode="json"))

    _as_transport(auth_shapes("b1")["own"], go)
    assert stored.committed == [] and [_keys(rows) for rows in stored.queued] == [["k"]]


def _keeping_catch_up(
    monkeypatch: pytest.MonkeyPatch,
    keep: Callable[[Any, Any], Awaitable[None]] | None = None,
) -> tuple[Any, list[bool]]:
    """The registered code.catch_up, receipts on and every process at the coverage gate,
    its read stood in by one that lists a decision of memory `k` and keeps the position
    once the reply may leave (`keep`, given the input and the answer; by default it marks
    the answer remembered); with one True per position the default kept."""
    from server.code.api.models_history import CodeCatchUpOutput
    from server.operations.registry import OPERATIONS_BY_NAME

    moved: list[bool] = []
    ref = {"memory_key": "k", "namespace": "n"}

    async def kept(_input: Any, out: Any) -> None:
        moved.append(True)
        out.remembered = True

    async def read(input: Any) -> Any:
        _note_k()
        out = CodeCatchUpOutput(
            groups=[{"module": "m", "prs": [{"pr_number": 1, "decisions": [ref]}]}]
        )
        await rr.once_served(lambda: (keep or kept)(input, out))
        return out

    op = OPERATIONS_BY_NAME["code.catch_up"].handler
    monkeypatch.setattr(op, "__wrapped__", read)
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    _live_at(monkeypatch, RECEIPT_COVERAGE_MIGRATION)
    return op, moved


@pytest.mark.parametrize("held", [None, "budget", "continued"])
def test_a_catch_up_whose_position_write_lost_its_ack_commits_first_and_may_be_refused(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, held: str | None
) -> None:
    """The position's insert lands and its acknowledgement is lost, in a call whose
    position is written before its receipts are committed: one the transport does not
    hold for a run record, or a held one under a reply budget or continuing a cut answer,
    whose release keeps the position before the flush commits (`held`). The call
    answers `write_failed`, so its answer says it kept nothing, and a bot's receipts
    commit first. When that commit is refused, the call answers 503 with the position
    moved, and a retry from it (`since="last"`) skips the pull requests the refused
    answer listed. This pins that behaviour: under `audit_reads_required` the read fails
    closed, and the caller lists them again with `since` set to a date or a commit. A
    held call with no budget that continues no cut answer commits before it keeps the
    position (`test_a_held_catch_up_commits_before_it_keeps_the_position`)."""
    from server.code.api.models_history import CodeCatchUpInput

    landed: list[dict[str, Any]] = []
    answers: list[Any] = []

    async def lost_ack(rows: list[dict[str, Any]], **_kw: Any) -> None:
        landed.extend(rows)
        raise TimeoutError("the insert's acknowledgement was lost")

    async def refused(_table: str, _rows: list[dict[str, Any]], **_kw: Any) -> None:
        raise RuntimeError("quorum not reached")

    async def keep(input: Any, out: Any) -> None:
        answers.append(out)
        out.remembered, out.remember_cause = await rr.note_catch_up(
            input, "o", "n", "path:a.py", 7, past_kept=True
        )

    op, _ = _keeping_catch_up(monkeypatch, keep)
    monkeypatch.setattr(store, "insert_cursor", lost_ack)
    monkeypatch.setattr(store, "insert_committed", refused)
    catch_up = CodeCatchUpInput(
        org="o", namespace="n", remember=True, reply_offset=1 if held == "continued" else None
    )
    bot = auth_shapes("b1")["own"]
    if held is None:
        with pytest.raises(ReceiptsUnavailable):
            _read(bot, op, catch_up)
    else:

        async def go() -> None:
            with rr.holding() as release:
                answer = await op(catch_up)
                await release()
            assert landed, "the release keeps the position before the flush"
            with pytest.raises(ReceiptsUnavailable):
                await rr.flush_deferred(answer.model_dump(mode="json"))

        _as_transport(bot, go, _CALL_BUDGET if held == "budget" else NO_BUDGET)
    [out] = answers
    assert (out.remembered, out.remember_cause) == (False, "write_failed")
    assert [(r["item_key"], r["version"]) for r in landed] == [("path:a.py", 7)]
    assert stored.queued == [] and stored.refused == [store.TABLE]


@pytest.mark.parametrize("table", [store.TABLE, store.PRIVATE_TABLE])
def test_the_commit_is_a_waited_async_insert_under_a_majority_quorum(
    monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    """Fails when the commit is not acknowledged by a majority of the replicas, does not
    wait for the write, waits on a buffer other than one written `audit_receipt_commit_ms`
    after its first insert, or sends the caller's quota key, which would give each caller
    a buffer of its own."""
    from server.core.ch import quota_key_var, set_quota_key
    from server.core.ch_writes import QUORUM_INSERT_TIMEOUT_MS

    calls: list[tuple[str, list[dict[str, Any]], dict[str, Any], str]] = []

    class _Ch:
        async def insert(self, table: str, rows: list[dict[str, Any]], *, settings: Any) -> None:
            calls.append((table, rows, settings, quota_key_var.get()))

    async def commit() -> str:
        set_quota_key("acme:u1@example.com")
        await store.insert_committed(table, rows)
        return quota_key_var.get()

    monkeypatch.setattr("server.core.repo_base._default_client", _Ch)
    monkeypatch.setattr(settings, "audit_receipt_commit_ms", 20)
    rows = [{"org": "o"}]
    assert asyncio.run(commit()) == "acme:u1@example.com"
    [(sent_table, sent, sent_settings, quota_key)] = calls
    assert (sent_table, sent, quota_key) == (table, rows, "")
    assert {k: sent_settings[k] for k in sent_settings if "quorum" in k} == {
        "insert_quorum": "auto",
        "insert_quorum_parallel": 1,
        "insert_quorum_timeout": QUORUM_INSERT_TIMEOUT_MS,
    }
    assert (sent_settings["async_insert"], sent_settings["wait_for_async_insert"]) == (1, 1)
    assert sent_settings["async_insert_use_adaptive_busy_timeout"] == 0
    assert sent_settings["async_insert_busy_timeout_max_ms"] == 20
    assert sent_settings["async_insert_busy_timeout_min_ms"] == 20


@pytest.mark.parametrize("shape", BOT_SHAPES)
def test_under_bots_every_shape_of_a_bots_read_commits_its_receipts_before_the_reply(
    stored: SimpleNamespace, shape: str
) -> None:
    """Fails when a bot's read, its agent's, a trusted caller's for a person on its behalf
    or a delegation's is not committed, is committed twice, or is queued as well."""
    _read(auth_shapes("b1")[shape])
    [(table, rows)] = stored.committed
    assert (table, _keys(rows)) == (store.TABLE, ["k"])
    assert stored.queued == [] and stored.refused == []
    assert stored.waits == [store.TABLE]


def test_under_bots_a_persons_read_and_a_read_with_no_token_queue_as_before(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read no bot is behind waits on a commit, or is receipted while the
    batched receipts are off."""
    _read(person())
    _read(None)
    assert stored.committed == [] and stored.queued == []
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    _read(person())
    assert stored.committed == [] and [_keys(rows) for rows in stored.queued] == [["k"]]


def test_all_covers_every_read_with_a_callers_token_and_off_none(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "audit_reads_required", "all")
    _read(person())
    _read(None)  # no verified token: a worker, a command line, no bearer with auth off
    assert [_keys(rows) for _, rows in stored.committed] == [["k"]]
    monkeypatch.setattr(settings, "audit_reads_required", "off")
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    _read(auth_shapes("b1")["own"])
    assert len(stored.committed) == 1 and [_keys(rows) for rows in stored.queued] == [["k"]]


@pytest.mark.parametrize(
    ("value", "covered"),
    [
        ("off", (False, False, False)),
        ("bots", (True, False, False)),
        ("all", (True, True, False)),
    ],
)
def test_the_required_reads_are_the_settings_values(
    monkeypatch: pytest.MonkeyPatch, value: str, covered: tuple[bool, bool, bool]
) -> None:
    bot, someone = auth_shapes("b1")["delegation"], person()
    monkeypatch.setattr(settings, "audit_reads_required", value)
    assert (receipt_required(bot), receipt_required(someone), receipt_required(None)) == covered


def test_an_answer_with_no_item_commits_nothing_and_answers(stored: SimpleNamespace) -> None:
    out = object()
    assert _read(auth_shapes("b1")["own"], _op(lambda: None, out)) is out
    assert stored.committed == [] and stored.refused == []


def test_a_private_answer_commits_to_the_private_table(stored: SimpleNamespace) -> None:
    def note() -> None:
        with private_work():
            _note_k()

    _read(auth_shapes("b1")["own"], _op(note))
    assert [table for table, _ in stored.committed] == [store.PRIVATE_TABLE]


def test_a_covered_answer_commits_each_item_to_the_store_its_name_goes_to(
    stored: SimpleNamespace,
) -> None:
    """Fails when a read that commits its receipts files the answer's ordinary item in the
    private table because the answer also carried an item of a derived shadow."""

    def note() -> None:
        rr.note_memory("n~derived", "s", version=2, sha256=SHA)
        _note_k()

    _read(auth_shapes("b1")["own"], _op(note))
    assert [(table, _keys(rows)) for table, rows in stored.committed] == [
        (store.PRIVATE_TABLE, ["s"]),
        (store.TABLE, ["k"]),
    ]
    assert stored.queued == [] and stored.refused == []


def test_a_covered_answer_whose_private_rows_are_not_stored_sends_no_ordinary_row(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The private store's share is committed first, so a refusal it causes leaves no row
    in the table every reader counts."""
    sent: list[str] = []

    async def private_down(table: str, _rows: list[dict[str, Any]], **_kw: Any) -> None:
        sent.append(table)
        if table == store.PRIVATE_TABLE:
            raise RuntimeError("quorum not reached")

    def note() -> None:
        rr.note_memory("n~derived", "s", version=2, sha256=SHA)
        _note_k()

    monkeypatch.setattr(store, "insert_committed", private_down)
    with pytest.raises(ReceiptsUnavailable):
        _read(auth_shapes("b1")["own"], _op(note))
    assert sent == [store.PRIVATE_TABLE]
    assert stored.queued == [] and stored.refused == [store.PRIVATE_TABLE]


def test_a_covered_answer_whose_ordinary_rows_are_not_stored_is_refused_after_its_private_rows(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the ordinary share's failure does not refuse the read once the private
    share is committed, or the second commit is skipped or run beside the first: the
    answer would leave with no ordinary receipt."""
    sent: list[str] = []

    async def ordinary_down(table: str, _rows: list[dict[str, Any]], **_kw: Any) -> None:
        sent.append(table)
        if table == store.TABLE:
            raise RuntimeError("quorum not reached")

    def note() -> None:
        rr.note_memory("n~derived", "s", version=2, sha256=SHA)
        _note_k()

    monkeypatch.setattr(store, "insert_committed", ordinary_down)
    with pytest.raises(ReceiptsUnavailable):
        _read(auth_shapes("b1")["own"], _op(note))
    assert sent == [store.PRIVATE_TABLE, store.TABLE]
    assert stored.queued == [] and stored.refused == [store.TABLE]


def test_a_read_whose_receipts_are_not_stored_is_refused_and_queues_nothing(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a read is answered without its receipts, the refusal is not the retryable
    503, the rows go to the read batch instead, or each failure logs a line."""

    async def down(_table: str, _rows: list[dict[str, Any]], **_kw: Any) -> None:
        raise RuntimeError("quorum not reached")

    monkeypatch.setattr(store, "insert_committed", down)
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    for _ in range(2):
        with (
            caplog.at_level(logging.WARNING, logger=receipt_commit.__name__),
            pytest.raises(ReceiptsUnavailable) as refused,
        ):
            _read(auth_shapes("b1")["own"])
    error = refused.value
    assert (error.status_code, error.code) == (503, "BACKEND_UNAVAILABLE")
    assert error.to_detail()["reason"] == "read_receipts_unavailable"
    assert error.headers() == {"Retry-After": "5"}
    assert receipt_commit.UNCONFIRMED in error.message
    assert stored.queued == [] and rr.RECEIPTS.queued == []
    assert stored.refused == [store.TABLE, store.TABLE]
    lines = [r.getMessage() for r in caplog.records if r.name == receipt_commit.__name__]
    assert lines == [f"read receipts not committed to {store.TABLE}: RuntimeError"]
    assert receipt_commit._in_flight == {store.TABLE: 0}


@pytest.mark.parametrize(
    ("raised", "cause"),
    [
        ("Code: 319. DB::Exception: Timeout while waiting for quorum", receipt_commit.NO_QUORUM),
        (
            "Code: 285. DB::Exception: Number of alive replicas (1) is less",
            receipt_commit.NO_QUORUM,
        ),
        ("Code: 241. DB::Exception: Memory limit exceeded", receipt_commit.UNCONFIRMED),
        # a statement's own timeout, such as the write class's, on any layout
        (
            "Code: 159. DB::Exception: Timeout exceeded: elapsed 5.1 seconds",
            receipt_commit.UNCONFIRMED,
        ),
    ],
)
def test_a_refusal_names_the_quorum_only_for_a_quorum_error(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, raised: str, cause: str
) -> None:
    """Fails when a refusal tells the caller of a replica problem that ClickHouse did not
    answer, or hides one it did."""

    async def refused(_table: str, _rows: list[dict[str, Any]], **_kw: Any) -> None:
        raise RuntimeError(raised)

    monkeypatch.setattr(store, "insert_committed", refused)
    with pytest.raises(ReceiptsUnavailable) as error:
        _read(auth_shapes("b1")["own"])
    assert f"({cause})" in error.value.message


def test_a_quorum_timeout_refuses_the_read_after_one_attempt(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the client sends a commit again after ClickHouse answered that its quorum
    timed out, once it knows the table's column types: the read would wait out a second
    quorum, or be served on a block no quorum confirmed."""
    import server.core.ch as ch_mod

    _read(auth_shapes("b1")["own"])
    [(_, [row])] = stored.committed
    attempts: list[dict[str, Any]] = []

    class _Driver:
        async def insert(self, _table: str, _data: Any, **kw: Any) -> None:
            attempts.append(kw["settings"])
            raise RuntimeError(
                "Code: 319. DB::Exception: Timeout while waiting for quorum. "
                "(UNKNOWN_STATUS_OF_INSERT)"
            )

    async def once(_self: Any, _op: str, fn: Any, **_kw: Any) -> Any:
        return await fn()

    async def no_guard(*_a: Any, **_kw: Any) -> None:
        return None

    client = ch_mod.CHClient()
    monkeypatch.setattr(ch_mod.CHClient, "client", property(lambda _self: _Driver()))
    monkeypatch.setattr(ch_mod.CHClient, "_with_retry", once)
    monkeypatch.setattr(ch_mod.CHClient, "_guard_schema", no_guard)
    monkeypatch.setattr("server.core.repo_base._default_client", lambda: client)
    monkeypatch.setattr(store, "insert_committed", _INSERT_COMMITTED)
    monkeypatch.setitem(ch_mod._COLUMN_TYPES, store.TABLE, dict.fromkeys(row, "String"))
    with pytest.raises(ReceiptsUnavailable) as refused:
        _read(auth_shapes("b1")["own"])
    assert f"({receipt_commit.NO_QUORUM})" in refused.value.message
    [sent] = attempts
    assert sent["insert_quorum"] == "auto"
    assert stored.queued == [] and stored.refused == [store.TABLE]


def test_a_covered_read_is_refused_while_a_replica_cannot_erase_its_receipts(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails too when the running total of served answers not recorded counts the refused
    read, which served nothing, or the gate's line does not say the read was refused."""
    monkeypatch.setattr(
        instances, "live_rows", lambda: [{"schema_version": store.MIGRATION_V2 - 1}]
    )
    with (
        caplog.at_level(logging.WARNING, logger=rr.__name__),
        pytest.raises(ReceiptsUnavailable) as refused,
    ):
        _read(auth_shapes("b1")["own"])
    assert receipt_commit.BEHIND in refused.value.message
    assert stored.committed == [] and stored.queued == [] and stored.refused == [store.TABLE]
    assert rr._unrecorded == 0
    assert [r.getMessage() for r in caplog.records if r.name == rr.__name__] == [
        f"read receipts not written: a live replica is older than migration {store.MIGRATION_V2} "
        "(the read was refused)"
    ]
    # the gate is asked for an answer with rows only
    assert _read(auth_shapes("b1")["own"], _op(lambda: None, "none")) == "none"
    # a served answer the closed gate leaves without receipts is counted
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    _read(person())
    assert rr._unrecorded == 1


def test_a_covered_read_whose_receipts_cannot_be_built_is_refused(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A receipt never fails a read it is optional for; it refuses one it is required for.
    Fails too when the running total of served answers that lost their receipts counts a
    refused read, which served nothing."""

    def broken(_input: Any, _out: Any) -> list[Item]:
        raise RuntimeError("no items")

    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    out = object()
    assert _read(person(), _op(out=out, items_of=broken)) is out
    with pytest.raises(ReceiptsUnavailable) as refused:
        _read(auth_shapes("b1")["own"], _op(items_of=broken))
    assert receipt_commit.UNBUILT in refused.value.message
    assert stored.committed == [] and stored.refused == [store.TABLE]
    assert rr._raised == 1


def test_past_the_rows_waiting_in_this_process_a_read_is_refused_at_once(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(read_batch, "MAX_QUEUED_ROWS", 0)
    with pytest.raises(ReceiptsUnavailable) as refused:
        _read(auth_shapes("b1")["own"])
    assert receipt_commit.TOO_MANY in refused.value.message
    assert stored.committed == [] and stored.waits == []


@pytest.mark.parametrize("held", [False, True])
def test_the_commit_runs_on_the_requests_context(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """Fails when a covered read's commit, direct or held for a reply budget, runs outside
    the request's context: its statement would carry no query tag and no request id, so
    it would count in no ledger row."""
    from server.core.ch import current_query_tag, set_query_tag
    from server.core.logging_config import request_id_var

    seen: list[tuple[str, str | None]] = []

    async def insert_committed(_table: str, _rows: list[dict[str, Any]], **_kw: Any) -> None:
        seen.append((current_query_tag(), request_id_var.get()))

    monkeypatch.setattr(store, "insert_committed", insert_committed)
    op = _memory_op("a")

    async def go() -> None:
        set_query_tag("op:memory.search")
        request_id_var.set("req-1")
        await op(_INPUT)
        await rr.flush_deferred({"results": [{"memory_key": "a"}]})

    if held:
        _as_transport(auth_shapes("b1")["own"], go)
    else:
        _read(auth_shapes("b1")["own"], lambda _input: go())
    assert seen == [("op:memory.search", "req-1")]


def test_a_held_commit_is_timed_refused_or_not(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the time a held answer's commit waited is not kept for the ledger row,
    whether the commit succeeds or refuses the read: a read under a reply budget would
    record a shorter latency than the same read answered directly."""
    outcomes: list[Exception | None] = [None, RuntimeError("quorum not reached")]

    async def slow(_table: str, _rows: list[dict[str, Any]], **_kw: Any) -> None:
        await asyncio.sleep(0.05)
        if failure := outcomes.pop(0):
            raise failure

    monkeypatch.setattr(store, "insert_committed", slow)
    op = _memory_op("a")
    waited: list[int] = []

    async def go() -> None:
        assert rr.held_commit_ms() == 0
        await op(_INPUT)
        await rr.flush_deferred({"results": [{"memory_key": "a"}]})
        waited.append(rr.held_commit_ms())
        await op(_INPUT)
        with pytest.raises(ReceiptsUnavailable):
            await rr.flush_deferred({"results": [{"memory_key": "a"}]})
        waited.append(rr.held_commit_ms())

    _as_transport(auth_shapes("b1")["own"], go)
    # each insert waits 50 ms; the refused flush's wait adds to the first
    assert waited[0] >= 45 and waited[1] - waited[0] >= 45
    assert rr.held_commit_ms() == 0, "outside the request nothing is held"


def test_an_op_run_inside_another_commits_nothing_itself(stored: SimpleNamespace) -> None:
    inner = _op()

    async def outer_handler(input: Any) -> Any:
        await inner(input)
        rr.note_memory("n", "j", version=1, sha256=SHA)

    _read(auth_shapes("b1")["own"], rr.records_receipts()(outer_handler))
    [(_, rows)] = stored.committed
    assert sorted(_keys(rows)) == ["j", "k"]


def _memory_op(*keys: str) -> Any:
    """A receipted op answering `results` of memory `keys`, each noted at its version."""

    async def handler(_input: Any) -> Any:
        for i, key in enumerate(keys, 1):
            rr.note_memory("n", key, version=i, sha256=SHA)
        return {"results": [{"memory_key": k} for k in keys]}

    def items(_input: Any, out: Any) -> list[Item]:
        return [Item(MEMORY, "n", r["memory_key"]) for r in out["results"]]

    return rr.records_receipts(items)(handler)


def _as_transport(
    auth: AuthInfo, go: Callable[[], Any], budget: ReplyBudget = _CALL_BUDGET
) -> None:
    """Run `go` as `auth` the way the transport runs a call: under `budget` (`NO_BUDGET`
    for none) and holding each receipted answer the call hands it for the flush
    (`deferring`)."""

    async def run() -> None:
        set_current_auth(auth)
        with bind_budget(budget), rr.deferring():
            await go()
        await after_write.drain()

    asyncio.run(run())


def test_under_a_budget_the_kept_items_commit_once_at_the_flush(stored: SimpleNamespace) -> None:
    """Fails when a held answer commits before the fit, commits an item the cut left out,
    or commits again."""
    op = _memory_op("a", "b")

    async def go() -> None:
        await op(_INPUT)
        assert stored.committed == [], "the receipts wait for the fitted reply"
        await rr.flush_deferred({"results": [{"memory_key": "a"}]}, dropped=[{"memory_key": "b"}])
        await rr.flush_deferred({"results": [{"memory_key": "a"}]})

    _as_transport(auth_shapes("b1")["own"], go)
    assert [_keys(rows) for _, rows in stored.committed] == [["a"]]


def test_under_a_budget_a_held_read_an_older_release_serves_unreceipted_queues(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a bot's held answer of memory.timeline commits its receipts at the
    flush while an older process is live, which serves the op with none, or when it does
    not once every live process receipts it."""
    op, timeline, answer = _timeline(monkeypatch)
    bot = auth_shapes("b1")["own"]
    monkeypatch.setattr(settings, "read_receipts_enabled", True)

    async def go() -> None:
        assert await op(timeline) is answer
        await rr.flush_deferred(answer.model_dump(mode="json"))

    _live_at(monkeypatch, RECEIPT_COVERAGE_MIGRATION, RECEIPT_COVERAGE_MIGRATION - 1)
    _as_transport(bot, go)
    assert stored.committed == [] and [_keys(rows) for rows in stored.queued] == [["k"]]
    _live_at(monkeypatch, RECEIPT_COVERAGE_MIGRATION, RECEIPT_COVERAGE_MIGRATION)
    _as_transport(bot, go)
    assert [_keys(rows) for _, rows in stored.committed] == [["k"]]
    assert len(stored.queued) == 1 and stored.refused == []


def test_under_a_budget_a_flush_whose_receipts_are_not_stored_raises(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(_table: str, _rows: list[dict[str, Any]], **_kw: Any) -> None:
        raise RuntimeError("quorum not reached")

    monkeypatch.setattr(store, "insert_committed", down)
    op = _memory_op("a")

    async def go() -> None:
        await op(_INPUT)
        with pytest.raises(ReceiptsUnavailable):
            await rr.flush_deferred({"results": [{"memory_key": "a"}]})

    _as_transport(auth_shapes("b1")["own"], go)
    assert stored.queued == [] and stored.refused == [store.TABLE]


async def _member_scope(org: str, **_kw: Any) -> OrgScopeFilter:
    """The org scope of a caller who reads only `shared`, as `blacklist.list` resolves it
    for its patterns' hit counts."""
    return OrgScopeFilter(
        accessible=True,
        where=" AND namespace IN {ns_list:Array(String)}",
        params={"ns_list": ["shared"]},
    )


async def _no_hits(*_a: Any, **_k: Any) -> dict[str, Any]:
    return {}


def test_over_http_a_refused_read_answers_503_with_a_retry_hint_and_no_reply(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read whose receipts were not committed is answered over HTTP, directly
    or after its reply was fitted to a budget, its refusal carries no retry hint, or its
    ledger row leaves out the commit's wait on either path."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.auth import authz
    from server.auth.jwt import mint_token
    from server.memory.store import blacklist
    from server.operations.base import Role
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import http

    async def no_grant(*_a: Any, **_k: Any) -> None:
        return None

    async def rows(org: str, namespace: str, **_kw: Any) -> list[dict[str, Any]]:
        return [
            {
                "pattern_id": f"pattern-{i}",
                "org": org,
                "namespace": namespace,
                "pattern": f"rule {i} " + "harbor lantern " * 30,
                "pattern_type": "substring",
                "scope": "namespace",
                "reason": "example rule",
                "created_by": "example",
                "hit_count": 0,
                "created_at": "2026-01-01T00:00:00Z",
            }
            for i in range(3)
        ]

    def patterns(_input: Any, out: Any) -> list[Item]:
        return [Item(MEMORY, row.namespace, row.pattern_id) for row in out.rows]

    async def down(_table: str, _rows: list[dict[str, Any]], **_kw: Any) -> None:
        await asyncio.sleep(0.05)
        raise RuntimeError("quorum not reached")

    latencies: list[int] = []
    emit = http._emit_event

    def emitted(op: Any, request_id: str, raw_body: Any, latency_ms: int, **kw: Any) -> None:
        latencies.append(latency_ms)
        emit(op, request_id, raw_body, latency_ms, **kw)

    op = OPERATIONS_BY_NAME["blacklist.list"]

    async def noted(input: Any) -> Any:
        out = await op.handler(input)
        for row in out.rows:
            rr.note_memory(row.namespace, row.pattern_id, version=1, sha256=SHA)
        return out

    receipted = dataclasses.replace(op, handler=rr.records_receipts(patterns)(noted))
    monkeypatch.setattr(http, "ALL_OPERATIONS", [receipted])
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(authz, "_lookup_grant", no_grant)
    monkeypatch.setattr(blacklist, "list_for_scope", rows)
    # No refusal of a listed pattern in the caller's namespaces.
    monkeypatch.setattr(context, "resolve_org_scope", _member_scope)
    monkeypatch.setattr(blacklist, "hit_totals", _no_hits)
    monkeypatch.setattr(store, "insert_committed", down)
    monkeypatch.setattr(http, "_emit_event", emitted)
    app = FastAPI()
    http.attach(app)
    token = mint_token(
        subject="sa:reader-bot",
        org="acme",
        namespaces=["shared"],
        roles=[Role.VIEWER.name.lower()],
        ttl_seconds=300,
        is_service_account=True,
    )
    body = {"org": "acme", "namespace": "shared"}
    with TestClient(app) as client:
        for sent in (body, {**body, "reply_chars": 1_500}):
            answer = client.post(
                "/v1/blacklist.list", json=sent, headers={"Authorization": "Bearer " + token}
            )
            assert answer.status_code == 503, answer.text
            assert answer.headers["Retry-After"] == "5"
            detail = answer.json()["detail"]
            assert (detail["code"], detail["reason"]) == (
                "BACKEND_UNAVAILABLE",
                "read_receipts_unavailable",
            )
            assert "rows" not in answer.json()
    assert stored.queued == [] and stored.refused == [store.TABLE, store.TABLE]
    # each refused commit waited 50 ms
    assert len(latencies) == 2 and min(latencies) >= 45


def test_over_mcp_a_refused_read_answers_an_error_and_no_hits(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search whose receipts were not committed answers its hits over MCP,
    directly or after its reply was fitted to a budget, answers other than the retryable
    503 a handler's failure answers, marks the session as having the reading rule it
    never sent, or leaves the commit's wait out of its ledger row on either path."""
    from server.core.read_envelope import Coverage, LegCoverage
    from server.memory.app.loom_search import handler as handler_mod
    from server.transport import mcp_call, mcp_tools
    from server.transport.mcp_runs import caller_session
    from tests.unit.test_loom_search_mcp_render import _make_harness, _principal

    async def down(_table: str, _rows: list[dict[str, Any]], **_kw: Any) -> None:
        await asyncio.sleep(0.05)
        raise RuntimeError("quorum not reached")

    latencies: list[int] = []
    handler_failed = mcp_call._handler_failed

    def timed(*args: Any, elapsed_ms: int, **kw: Any) -> dict[str, Any]:
        latencies.append(elapsed_ms)
        return handler_failed(*args, elapsed_ms=elapsed_ms, **kw)

    _make_harness(monkeypatch)
    # A memory hit read as a reader block with instructions: an answer that prints the
    # reading rule.
    memory = {
        "results": [{"memory_key": "fav_place", "namespace": "alice", "content_excerpt": "x"}],
        "reader_block": "[2026-09-18 18:42] [fav_place] (semantic) mountain",
        "reader_instructions": "Answer using only the memories below.",
    }
    documents = [
        {
            "source_uri": f"doc://acme/guide-{i}",
            "chunk_idx": 0,
            "revision": 1,
            "namespace": "alice",
            "content": "harbor guide text " * 40,
            "score": 0.5,
        }
        for i in range(6)
    ]

    async def sections(plan: Any, deadline: Any) -> tuple[dict[str, Any], Coverage]:
        for d in documents:
            rr.note_document(d["namespace"], d["source_uri"], revision=d["revision"])
        payload = {
            "memory": dict(memory),
            "knowledge": {"results": [dict(d) for d in documents]},
            "profile": {"results": []},
            "conversations": {"results": []},
        }
        cov = Coverage(complete=True, summary="")
        cov.legs.append(LegCoverage(leg="knowledge", state="searched", hits=len(documents)))
        return payload, cov

    monkeypatch.setattr(handler_mod, "search_sections", sections)
    monkeypatch.setattr(settings, "audit_reads_required", "all")
    monkeypatch.setattr(store, "insert_committed", down)
    monkeypatch.setattr(mcp_call, "_handler_failed", timed)
    try:
        for arguments in ({"query": "q"}, {"query": "q", "reply_chars": 3_000}):
            params = {"name": "loom_search", "arguments": arguments}
            out = asyncio.run(
                mcp_call._call_tool(
                    1, params, auth=_principal(), client_name="claude-code", mcp_session_id="s1"
                )
            )
            assert "result" not in out and "guide-0" not in json.dumps(out)
            data = out["error"]["data"]
            assert (data["status"], data["reason"]) == (503, "read_receipts_unavailable")
            assert (data["retry_after_s"], data["retryable"]) == (5, True)
            assert mcp_tools.reading_rule_due(caller_session(_principal(), "s1"))
    finally:
        mcp_tools._INSTRUCTED.clear()
    assert stored.queued == [] and len(stored.refused) == 2
    # each refused commit waited 50 ms
    assert len(latencies) == 2 and min(latencies) >= 45


@pytest.mark.parametrize("required", ["off", "bots", "all"])
def test_ops_capabilities_says_which_reads_require_their_receipts(
    monkeypatch: pytest.MonkeyPatch, required: str
) -> None:
    """Fails when `ops.capabilities` answers other than the live setting, which a chat app
    reads to know whether a read it serves for a bot commits its receipts first."""
    from server.insights.api.models_ops import OpsCapabilitiesInput
    from server.insights.app.ops import handle_ops_capabilities

    monkeypatch.setattr(settings, "audit_reads_required", required)
    out = asyncio.run(handle_ops_capabilities(OpsCapabilitiesInput()))
    assert out.audit_reads_required == required
