"""A content reply's namespaces are recorded as its run's reads before it leaves
(`server.memory.app.run_reads`): one waited insert, refused for a bot that can write
when it fails, a marker for a person's run instead."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines
from server.auth.bot_flags import BotFlags
from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import (
    LabelStateUnavailable,
    NamespaceLabelFacts,
    ShadowSet,
    ShadowSets,
)
from server.core import ch, request_work
from server.core.diagnostics import private_work
from server.core.errors import OverloadedError, RunLabelUnavailableError, ScopeTooLargeError
from server.core.request_work import Served
from server.identity.app import account_admin
from server.memory.api.models_bulk import MemoryBulkGetOutput
from server.memory.api.models_common import MemorySetPeer, OlderNote
from server.memory.api.models_conflicts import ConflictsListOutput
from server.memory.api.models_context import ContextPackOutput
from server.memory.api.models_crud import MemoryGetOutput, MemoryListOutput, MemorySetOutput
from server.memory.api.models_evidence_transfer import MemoryExportEvidenceOutput
from server.memory.api.models_for_file import MemoryForFileOutput
from server.memory.api.models_profile import ProfileRenderOutput
from server.memory.api.models_proposals import MemoryProposalsOutput
from server.memory.api.models_search import MemorySearchOutput
from server.memory.api.models_session_brief import SessionBriefGetOutput, SessionBriefListOutput
from server.memory.api.models_suggestions import MemorySuggestionsOutput
from server.memory.api.models_temporal import MemoryBacklinksOutput
from server.memory.app import read_receipts, run_reads
from server.memory.domain.labels import MirrorRead
from server.memory.domain.run_reads import READS_MAX
from server.memory.store.rows import MemoryRow
from server.observability import metrics, run_context
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit._run_reads_gate import GateKey, install_gate_key

ORG = "acme"
OP = OPERATIONS_BY_NAME["memory.search"]


class _CH:
    """Records each insert with its settings and each read with the settings the client
    would send; fails what a test asks it to."""

    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []
        self.reads: list[tuple[str, dict[str, Any]]] = []
        self.params: list[tuple[str, Any]] = []
        self.fail_reads = self.fail_markers = False
        self.fail_records = False
        self.begin: list[dict[str, Any]] = []
        self.levels: dict[str, list[dict[str, Any]]] = {}
        self.marked: list[dict[str, Any]] = []
        self.parents: dict[str, list[str]] = {}

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: dict[str, Any] | None = None
    ) -> None:
        marker = all(r["kind"] in ("incomplete", "item_incomplete") for r in rows)
        if self.fail_markers if marker else self.fail_records:
            raise RuntimeError("replica down")
        self.inserts.append((table, rows, dict(settings or {})))

    async def query_all(
        self, sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        self.reads.append((sql, ch.statement_settings(sql, settings)))
        self.params.append((sql, params))
        if self.fail_reads:
            raise RuntimeError("replica down")
        if "kind = 'begin'" in sql:
            return self.begin
        if "DISTINCT run_key" in sql:
            return self.marked
        if "AS parent" in sql:
            return [{"parent": p} for k in params["keys"] for p in self.parents.get(k, [])]
        keys = params["keys"]
        return [r for k in keys for r in self.levels.get(k, [])]

    def rows(self) -> list[dict[str, Any]]:
        return [r for _, rows, _ in self.inserts for r in rows]


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[_CH]:
    yield from recording_store(monkeypatch)


def recording_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[_CH]:
    """A recording store with the record's gates open, auth on and no run; the label
    state answers what FACTS, SUMMARY and SETS hold."""
    client = _CH()
    monkeypatch.setattr(ch, "get_client", lambda: client)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(run_reads, "returns_content", lambda op: True)
    _fleet(monkeypatch, True)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "")
    monkeypatch.setattr(
        run_reads,
        "identity",
        lambda input, p, namespace=None: run_reads.Ident(
            namespace=namespace or "", actor=p.subject
        ),
    )
    run_reads._seen.clear()
    run_reads._families.clear()

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: FACTS.get(n, NamespaceLabelFacts()) for n in names}

    async def removal_holders(org: str, targets: Any) -> set[tuple[str, int]]:
        return {h for t in targets for h in SUMMARY.get(t, ())}

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        return {s: ShadowSets(tuple(ShadowSet(*x) for x in SETS.get(s, ()))) for s in shadows}

    monkeypatch.setattr(run_reads.namespace_labels, "facts", facts)
    monkeypatch.setattr(run_reads.namespace_labels, "removal_holders", removal_holders)
    monkeypatch.setattr(run_reads.namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(run_reads.metrics, "count_run_reads_label_fallback", _count_fallback)
    FACTS.clear()
    SUMMARY.clear()
    SETS.clear()
    FALLBACKS.clear()
    COUNTED.clear()
    yield client
    run_reads._seen.clear()
    run_reads._families.clear()


FACTS: dict[str, NamespaceLabelFacts] = {}
# Each target's removal summary, `(namespace, incarnation)` of each entry.
SUMMARY: dict[str, set[tuple[str, int]]] = {}
# Each shadow's label sets, `(label_set_id, entries)`.
SETS: dict[str, tuple[tuple[int, tuple[str, ...]], ...]] = {}
# The fallbacks a record counted, by kind, and by kind and op.
FALLBACKS: list[str] = []
COUNTED: list[tuple[str, str]] = []


def _count_fallback(kind: str, op: str) -> None:
    FALLBACKS.append(kind)
    COUNTED.append((kind, op))


def _fleet(monkeypatch: pytest.MonkeyPatch, at: bool | None) -> None:
    """Every live replica at the table's migration (True), one below it (False), or a
    fleet that cannot be read (None)."""

    async def read(client: Any, migration: int) -> bool | None:
        return at

    monkeypatch.setattr(run_reads.instances, "live_replicas_at", read)


# The store's own reads and writes of the key, which the `gate_key` fixture stands in for.
_STORE_GATE = (run_reads.store.gate_opened, run_reads.store.note_gate_opened)


@pytest.fixture(autouse=True)
def gate_key(monkeypatch: pytest.MonkeyPatch) -> GateKey:
    """A process that has not seen the gate open, in a deployment none has."""
    return install_gate_key(monkeypatch)


def _bot(*, read_only: bool = False, companion: str = "", roles: tuple[Role, ...] = ()) -> AuthInfo:
    return AuthInfo(
        subject="sa:helper",
        org=ORG,
        namespaces=("team",),
        roles=roles or (Role.WRITER,),
        is_service_account=True,
        token_id="jti-1",
        bot_flags=BotFlags(read_only=read_only, companion_writer=companion),
    )


def _person() -> AuthInfo:
    return AuthInfo(
        subject="ana@example.com",
        org=ORG,
        namespaces=("team",),
        roles=(Role.WRITER,),
        is_service_account=False,
        token_id="jti-2",
    )


def _served(*names: str, unknown: bool = False) -> Served:
    return Served(set(names), unknown=unknown)


async def _record(
    auth: AuthInfo, served: Served, namespace: str | None = "team", op: Any = OP, answer: Any = None
) -> None:
    """What the transport does around a content call's handler: decide the record before
    it, record its reply after it."""
    rec = await run_reads.recording(op, auth, ORG, SimpleNamespace(org=ORG), namespace)
    if rec is not None:
        await run_reads.record_reply(rec, op, namespace, served, answer)


def _refusals(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    said: list[str] = []
    monkeypatch.setattr(
        run_reads.metrics, "count_run_label_refusal", lambda *, reason: said.append(reason)
    )
    return said


async def test_one_waited_insert_records_a_reply_over_100_namespaces(store: _CH) -> None:
    await _record(_bot(), _served(*(f"ns{i}" for i in range(100))))
    assert len(store.inserts) == 1
    table, rows, sent = store.inserts[0]
    assert table == "loom.run_reads"
    # A majority waited for within the record's wait, never the server's ten minutes.
    waited = sent.pop("insert_quorum_timeout")
    assert 0 < waited <= run_reads.store.RECORD_WAIT_S * 1000
    assert sent == {"async_insert": 0, "insert_quorum": "auto", "insert_quorum_parallel": 0}
    assert {r["run_key"] for r in rows} == {"tok:jti-1::"}
    assert len(rows) == 100 and {r["kind"] for r in rows} == {"read"}
    assert all("sa:helper" in r["subjects"] and r["family"] == "sa:helper" for r in rows)


async def test_a_second_reply_over_the_same_namespaces_writes_nothing_and_a_new_audience_does(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _record(_bot(), _served("a", "b"))
    await _record(_bot(), _served("a", "b"))
    assert len(store.inserts) == 1
    bound = SimpleNamespace(org=ORG, audience=SimpleNamespace(wire=lambda: "group:eng"))
    monkeypatch.setattr(run_reads.reach, "current", lambda: bound)
    await _record(_bot(), _served("a"))
    assert len(store.inserts) == 2
    assert store.inserts[1][1][0]["audience"] == "group:eng"
    assert store.inserts[1][1][0]["run_key"] == "tok:jti-1::group:eng"


async def test_a_read_only_bot_without_a_companion_records_nothing_and_is_served(
    store: _CH,
) -> None:
    store.fail_records = store.fail_markers = True
    await _record(_bot(read_only=True), _served("a"))
    assert store.inserts == []


async def test_a_read_only_bot_with_a_companion_records(store: _CH) -> None:
    await _record(_bot(read_only=True, companion="writer"), _served("a"))
    assert [r["namespace"] for r in store.rows()] == ["a"]


async def test_a_writing_bot_whose_record_fails_is_refused(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = _refusals(monkeypatch)
    store.fail_records = True
    with pytest.raises(RunLabelUnavailableError) as refused:
        await _record(_bot(), _served("a"))
    assert refused.value.status_code == 503 and refused.value.code == "BACKEND_UNAVAILABLE"
    assert refused.value.extra["reason"] == "run_label_unavailable"
    assert refused.value.extra["cause"] == "store_unavailable"
    assert said == ["store_unavailable"]
    assert len(run_reads._seen) == 0, "a record not stored is sent again by the next reply"


BUSY = (
    "Code: 286. DB::Exception: Quorum for previous write has not been satisfied yet. "
    "(UNSATISFIED_QUORUM_FOR_PREVIOUS_WRITE) (version 24.8.1.1)"
)


def _refusing(store: _CH, monkeypatch: pytest.MonkeyPatch, *errors: str) -> list[int]:
    """The record's first inserts refused with `errors`, in order; the attempts made."""
    pending, attempts, insert = list(errors), [0], store.insert

    async def refusing(table: str, rows: Any, settings: Any = None) -> None:
        attempts[0] += 1
        if pending:
            raise RuntimeError(pending.pop(0))
        await insert(table, rows, settings)

    monkeypatch.setattr(store, "insert", refusing)
    return attempts


async def test_a_record_refused_while_another_quorum_insert_is_open_is_sent_again(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = _refusing(store, monkeypatch, BUSY, BUSY)
    await _record(_bot(), _served("a"))
    assert attempts == [3] and [r["namespace"] for r in store.rows()] == ["a"]


async def test_a_record_sent_again_is_stamped_when_it_is_stored(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run's family is its earliest begin row: a begin row held back by another quorum
    insert while another family's begin of the same id was stored must not read as the
    earlier one, so each attempt stamps the rows anew."""
    stamps = iter(datetime(2026, 1, 1, 0, 0, s) for s in range(1, 9))
    monkeypatch.setattr(run_reads.store, "naive_utc_now_ms", lambda: next(stamps))
    attempts = _refusing(store, monkeypatch, BUSY, BUSY)
    p = run_reads.principal(_bot())
    assert p is not None
    await run_reads.begin(ORG, "x", p)
    assert attempts == [3]
    assert [r["first_read_at"] for r in store.rows()] == [datetime(2026, 1, 1, 0, 0, 3)]


async def test_a_record_still_refused_past_the_wait_or_for_another_reason_is_not_stored(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = _refusing(store, monkeypatch, "Code: 999. DB::Exception: other")
    with pytest.raises(RunLabelUnavailableError):
        await _record(_bot(), _served("a"))
    assert attempts == [1]
    monkeypatch.setattr(run_reads.store, "RECORD_WAIT_S", 0.0)
    attempts = _refusing(store, monkeypatch, BUSY)
    with pytest.raises(RunLabelUnavailableError):
        await _record(_bot(), _served("b"))
    assert attempts == [1] and store.rows() == []


async def test_a_person_whose_record_fails_is_served_and_each_run_key_marked(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    store.fail_records = True
    await _record(_person(), _served("a"))
    assert len(store.inserts) == 1
    _, rows, sent = store.inserts[0]
    assert sent == {"async_insert": 0}
    assert [(r["run_key"], r["kind"], r["namespace"]) for r in rows] == [
        ("run:s-1", "incomplete", "")
    ]
    assert rows[0]["subjects"] == ["ana@example.com"]


async def test_a_person_whose_marker_fails_too_is_refused(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    served: list[int] = []
    monkeypatch.setattr(
        run_reads.metrics, "count_run_reads_incomplete", lambda **_: served.append(1)
    )
    store.fail_records = store.fail_markers = True
    with pytest.raises(RunLabelUnavailableError) as refused:
        await _record(_person(), _served("a"))
    assert refused.value.extra["cause"] == "store"
    assert served == [], "a refused read is not counted as one served and marked"
    store.fail_markers = False
    await _record(_person(), _served("a"))
    assert served == [1]


async def test_a_person_whose_run_cannot_be_read_is_refused_unmarked(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whose run the header names is unknown, so it is neither recorded nor marked: a
    marker on another family's run would hold that run's writes back."""
    said = _refusals(monkeypatch)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r-x")
    store.fail_reads = True
    with pytest.raises(RunLabelUnavailableError) as refused:
        await _record(_person(), _served("a"))
    assert refused.value.extra["cause"] == "store_unavailable"
    assert said == ["store_unavailable"] and store.inserts == []


async def test_reads_of_sends_the_markers_read_without_sequential_consistency(
    store: _CH,
) -> None:
    store.begin = [{"family": "ana@example.com", "first_read_at": datetime(2026, 1, 1)}]
    store.levels["run:r1"] = [
        {"run_key": "run:r1", "kind": "read", "namespace": "a", "incarnation": 2, "audience": ""}
    ]
    store.marked = [{"run_key": "run:r1", "kind": "incomplete"}]
    got = await run_reads.reads_of(ORG, "run:r1")
    assert got.entries == frozenset({"a#2"}) and got.recorded and got.incomplete
    sequential = {
        sql.split("WHERE")[0].split()[-1] + (" marker" if "DISTINCT" in sql else ""): sent.get(
            "select_sequential_consistency"
        )
        for sql, sent in store.reads
    }
    assert sequential["loom.run_reads marker"] in (None, 0)
    assert all(v == 1 for k, v in sequential.items() if not k.endswith("marker"))


async def test_a_label_reads_one_statement_for_each_level_of_the_chain(store: _CH) -> None:
    def row(key: str, kind: str, namespace: str) -> dict[str, Any]:
        return {
            "run_key": key,
            "kind": kind,
            "namespace": namespace,
            "incarnation": 0,
            "audience": "",
        }

    store.levels["run:r2"] = [row("run:r2", "read", "b"), row("run:r2", "parent", "run:r1")]
    store.levels["run:r1"] = [row("run:r1", "read", "a")]
    got = await run_reads.label_reads(ORG, "run:r2")
    assert got.entries == frozenset({"a#0", "b#0"}) and got.chain == ("run:r2", "run:r1")
    # No begin row and no marker read: the label takes the reads alone.
    assert len(store.reads) == 2 and got.begin is None
    assert all("kind = 'begin'" not in sql and "DISTINCT" not in sql for sql, _ in store.reads)


@pytest.mark.parametrize("chain", [False, True])
async def test_a_marked_read_with_no_chain_sends_its_two_statements_at_once(
    monkeypatch: pytest.MonkeyPatch, chain: bool
) -> None:
    """Fails when a marked read that follows no chain waits for its rows before it sends
    its marker read: every conversation turn of a person waits two round trips where one
    does. With a chain the markers wait for the keys the chain read finds. Both read the
    same keys, and a marker marks the read either way."""
    started: list[str] = []
    both = asyncio.Event()

    async def sent(name: str) -> None:
        started.append(name)
        if len(started) == 2:
            both.set()
        if not chain:
            await asyncio.wait_for(both.wait(), timeout=5)

    async def read_level(org: str, keys: Any, limit: int, since: Any) -> list[Any]:
        await sent("rows")
        return []

    async def incomplete_of(org: str, keys: Any, limit: int, since: Any) -> set[Any]:
        await sent("markers")
        assert list(keys) == ["run:r1", "wid:tok:t1"]
        return {("run:r1", "incomplete")}

    reads = SimpleNamespace(read_level=read_level, incomplete_of=incomplete_of)
    monkeypatch.setattr(run_reads, "_reads", lambda: reads)
    got = await run_reads.marked_reads(ORG, "run:r1", chain=chain, extra_keys=("wid:tok:t1",))
    assert got.incomplete and started == ["rows", "markers"]


async def test_a_marker_written_before_a_restart_reads_back_incomplete(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    store.fail_records = True
    await _record(_person(), _served("a"))
    marker = store.inserts[0][1][0]
    # A fresh process: nothing of the failed record is held in memory.
    run_reads._seen.clear()
    run_reads._families.clear()
    store.marked = [{"run_key": marker["run_key"], "kind": "incomplete"}]
    assert (await run_reads.reads_of(ORG, "run:s-1")).incomplete


async def test_with_the_gate_closed_nothing_is_written_or_refused(
    store: _CH, monkeypatch: pytest.MonkeyPatch, gate_key: GateKey
) -> None:
    _fleet(monkeypatch, False)
    store.fail_records = True
    await _record(_bot(), _served("a"))
    await _record(_bot(), _served("b"))
    assert store.inserts == []
    assert gate_key.reads == 1, "an absent key is read again only a heartbeat later"


async def test_the_first_process_to_find_the_gate_open_keeps_it_for_the_deployment(
    store: _CH, monkeypatch: pytest.MonkeyPatch, gate_key: GateKey
) -> None:
    """The key is created once a process; one not created is tried again a heartbeat
    later, and the record goes ahead meanwhile. The process keeps that it found the gate
    open whether or not the key was stored: an older build serving again then refuses a
    writing bot, never serves it unrecorded."""
    gate_key.held = None
    await _record(_bot(), _served("a"))
    await _record(_bot(), _served("b"))
    assert gate_key.creates == 1 and [r["namespace"] for r in store.rows()] == ["a", "b"]
    gate_key.held = False  # readable, and absent: its create failed
    _fleet(monkeypatch, False)
    with pytest.raises(OverloadedError):
        await _record(_bot(), _served("c"))
    assert gate_key.reads == 0 and len(store.inserts) == 2
    _fleet(monkeypatch, True)
    monkeypatch.setattr(run_reads._gate_state, "create_after", float("-inf"))  # a heartbeat later
    await _record(_bot(), _served("c"))
    await _record(_bot(), _served("d"))
    assert gate_key.creates == 2 and gate_key.held and run_reads._gate_state.key_held


async def test_replies_that_reach_the_gate_key_together_send_one_statement(
    monkeypatch: pytest.MonkeyPatch, gate_key: GateKey
) -> None:
    """Replies that reach the key at once, as at boot or when the last older replica
    leaves, wait for one read while the gate is closed and for one create once it opens."""
    read, create = gate_key.read, gate_key.create

    async def slow_read() -> bool:
        await asyncio.sleep(0.01)
        return await read()

    async def slow_create() -> None:
        await asyncio.sleep(0.01)
        await create()

    monkeypatch.setattr(run_reads.store, "gate_opened", slow_read)
    monkeypatch.setattr(run_reads.store, "note_gate_opened", slow_create)
    _fleet(monkeypatch, False)
    assert set(await asyncio.gather(*(run_reads.gate() for _ in range(20)))) == {"closed"}
    assert gate_key.reads == 1
    _fleet(monkeypatch, True)
    assert set(await asyncio.gather(*(run_reads.gate() for _ in range(20)))) == {"open"}
    assert gate_key.creates == 1


async def test_a_process_started_after_the_gate_opened_refuses_a_bot_the_fleet_does_not_admit(
    store: _CH, monkeypatch: pytest.MonkeyPatch, gate_key: GateKey
) -> None:
    """A process that never read the fleet at the migration itself reads the deployment's
    key: it refuses a writing bot while the fleet cannot be read, or an older build serves
    again, as the processes that read it do, and writes nothing."""
    said = _refusals(monkeypatch)
    gate_key.held = True
    _fleet(monkeypatch, None)
    with pytest.raises(RunLabelUnavailableError) as refused:
        await _record(_bot(), _served("a"))
    assert refused.value.extra["cause"] == "fleet_unread" and said == ["fleet_unread"]
    _fleet(monkeypatch, False)
    with pytest.raises(OverloadedError):
        await _record(_bot(), _served("a"))
    assert store.inserts == [] and gate_key.reads == 1, "a held key is read once"


async def test_the_gate_key_is_one_control_key_kept_for_the_deployment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate_opened, note_gate_opened = _STORE_GATE
    keys: dict[str, Any] = {}

    class _Control:
        async def read(self, key: str) -> Any:
            return keys.get(key)

        async def create(self, key: str, body: dict[str, Any]) -> int | bool:
            return 1 if keys.setdefault(key, body) is body else False

    monkeypatch.setattr(run_reads.store.control_state, "control_state", lambda: _Control())
    assert not await gate_opened()
    await note_gate_opened()
    await note_gate_opened()
    assert await gate_opened() and keys == {"run_reads:gate_opened": {}}

    class _Down:
        async def read(self, key: str) -> Any:
            raise ConnectionError("store down")

        async def create(self, key: str, body: dict[str, Any]) -> int:
            raise ConnectionError("store down")

    monkeypatch.setattr(run_reads.store.control_state, "control_state", lambda: _Down())
    for call in (gate_opened(), note_gate_opened()):
        with pytest.raises(run_reads.RunReadsUnavailable):
            await call


async def test_a_gate_key_that_cannot_be_read_counts_as_opened(
    store: _CH, monkeypatch: pytest.MonkeyPatch, gate_key: GateKey
) -> None:
    """Neither the fleet nor the key can be read: a writing bot is refused rather than
    served a read that goes unrecorded, and the key is read again a heartbeat later."""
    gate_key.held = None
    _fleet(monkeypatch, None)
    for _ in range(2):
        with pytest.raises(RunLabelUnavailableError):
            await _record(_bot(), _served("a"))
    assert gate_key.reads == 1 and store.inserts == []


async def test_with_the_fleet_unread_once_recording_began_a_bot_is_refused_and_nothing_written(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process that read every replica at the migration and can no longer read which
    builds serve neither serves a writing bot an unrecorded read nor tells it an older
    build serves. A person is served, and no row is written that an older build's erasure
    could not reach."""
    said = _refusals(monkeypatch)
    monkeypatch.setattr(run_reads._gate_state, "opened", True)
    _fleet(monkeypatch, None)
    with pytest.raises(RunLabelUnavailableError) as refused:
        await _record(_bot(), _served("a"))
    assert refused.value.extra["cause"] == "fleet_unread" and said == ["fleet_unread"]
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    await _record(_person(), _served("a"))
    assert store.inserts == [] and store.reads == []


async def test_with_the_fleet_unread_before_recording_began_nothing_is_written_or_refused(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Until a process of the deployment finds every replica at the migration, an older
    build may still serve, whose erasure has no step for the table."""
    said = _refusals(monkeypatch)
    _fleet(monkeypatch, None)
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    await _record(_bot(), _served("a"))
    await _record(_person(), _served("a"))
    assert store.inserts == [] and said == []
    assert await run_reads.gate() == "closed" and run_reads._gate_state.opened is False


async def test_a_stale_heartbeat_read_is_read_again_before_the_gate_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(run_reads.instances, "live_rows", lambda: [])
    beats = [[{"schema_version": run_reads.store.MIGRATION}]]

    async def read_live(client: Any) -> list[dict[str, Any]]:
        if not beats:
            raise RuntimeError("store down")
        return beats.pop()

    monkeypatch.setattr(run_reads.instances, "read_live", read_live)
    monkeypatch.setattr(ch, "get_client", lambda: object())
    monkeypatch.setattr(run_reads.instances, "_unread_until", float("-inf"))
    assert await run_reads.gate() == "open"
    assert await run_reads.gate() == "unknown", "an unread fleet is neither closed nor lost"
    monkeypatch.setattr(
        run_reads.instances,
        "live_rows",
        lambda: [{"schema_version": run_reads.store.MIGRATION - 1}],
    )
    assert await run_reads.gate() == "lost"


async def test_reads_may_have_recorded_no_items_until_a_margin_past_the_newest_old_beat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the beat of a process below the item migration is read on every write, or
    is judged without the margin such a process may still serve past it: the latest time
    a read may have recorded no items is that beat and the margin, kept `FLEET_CACHE_S`,
    and a beat that cannot be read raises, kept for no later call."""
    margin = timedelta(seconds=run_reads._unrecorded_margin_s())
    ages_s = [300, 10]
    asked: list[int] = []

    async def read_below(client: Any, migration: int) -> tuple[int, bool]:
        asked.append(migration)
        if not ages_s:
            raise RuntimeError("store down")
        return ages_s.pop(0) * 1000, False

    real, shift = time.monotonic, [0.0]
    now = datetime(2026, 1, 1, 12)
    monkeypatch.setattr(run_reads.instances, "read_below", read_below)
    monkeypatch.setattr(run_reads, "get_client", lambda: object())
    monkeypatch.setattr(run_reads, "naive_utc_now_ms", lambda: now)
    monkeypatch.setattr(run_reads.time, "monotonic", lambda: real() + shift[0])
    assert await run_reads.unrecorded_until() == now - timedelta(seconds=300) + margin
    shift[0] = 20.0
    assert await run_reads.unrecorded_until() == now - timedelta(seconds=300) + margin, "kept"
    assert asked == [run_reads.label_scope.PER_ITEM_MIGRATION]
    shift[0] += run_reads.instances.FLEET_CACHE_S
    assert await run_reads.unrecorded_until() == now - timedelta(seconds=10) + margin, "newer"
    shift[0] += run_reads.instances.FLEET_CACHE_S
    for _ in range(2):
        with pytest.raises(run_reads.RunReadsUnavailable):
            await run_reads.unrecorded_until()
    assert len(asked) == 4, "a read that failed is kept for no later call"


async def test_with_the_gate_lost_a_bot_gets_the_fleet_refusal_and_a_person_nothing_written(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older build serves again, whose erasure has no step for the table: a person's
    read is served, with no row, not even a marker, an erasure it runs would leave."""
    said = _refusals(monkeypatch)
    monkeypatch.setattr(run_reads._gate_state, "opened", True)
    _fleet(monkeypatch, False)
    with pytest.raises(OverloadedError) as refused:
        await _record(_bot(), _served("a"))
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert refused.value.extra["retry_after_s"] == 30
    assert said == []
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    await _record(_person(), _served("a"))
    assert store.inserts == []


async def test_bots_create_waits_for_the_fleet_for_either_flag(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def behind(client: Any, migration: int) -> bool:
        return False

    saved: list[Any] = []
    monkeypatch.setattr(machines, "fleet_at", behind)
    monkeypatch.setattr(machines, "save", lambda *a, **k: saved.append(a))
    _, public = machines.generate_key()
    for flags in ({"declares_derivation": True}, {"companion_writer": "writer"}):
        bot = account_admin.bot_from(
            name="reader",
            org=ORG,
            namespace_roles=["team=viewer"],
            public_key_pem=public.decode(),
            **flags,  # type: ignore[arg-type]
        )
        with pytest.raises(OverloadedError) as refused:
            await account_admin.create_bot(bot, by="test", replace=False)
        assert refused.value.extra["reason"] == "rollout_incomplete"
    assert saved == []


async def test_an_answer_whose_namespaces_are_unknown_refuses_a_bot(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = _refusals(monkeypatch)
    with pytest.raises(RunLabelUnavailableError) as refused:
        await _record(_bot(), _served("a", unknown=True))
    assert refused.value.extra["cause"] == "served_unknown" and said == ["served_unknown"]


async def test_an_answer_too_large_to_read_asks_a_bot_to_narrow_and_marks_a_persons_run(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same request answers alike every time, so a retry would be refused again: a
    bot that can write is told to ask for fewer items, counted apart from the store's
    refusals, and a person is served with the run marked incomplete."""
    said = _refusals(monkeypatch)
    monkeypatch.setattr(run_reads, "ANSWER_NODES_MAX", 3)
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    search = OPERATIONS_BY_NAME["code.search"]
    answer = {"results": [{"namespace": "a"}, {"namespace": "b"}]}
    served = _served()
    with pytest.raises(ScopeTooLargeError) as refused:
        await _record(_bot(), served, namespace=None, op=search, answer=answer)
    assert refused.value.status_code == 422
    assert refused.value.extra["reason"] == "answer_too_large" and said == ["answer_too_large"]
    assert served.unknown is False and store.inserts == []
    await _record(_person(), served, namespace=None, op=search, answer=answer)
    assert [(r["run_key"], r["kind"]) for r in store.rows()] == [("run:s-1", "incomplete")]
    assert said == ["answer_too_large"]


async def test_an_op_whose_input_names_no_namespace_records_its_answers_items(
    store: _CH,
) -> None:
    """No gate checks a namespace for it, so what its handler noted, else each item's
    namespace, is what its reply serves from."""
    browse = OPERATIONS_BY_NAME["namespace.browse"]
    answer = {"rows": [{"namespace": "a"}, {"namespace": "b"}]}
    await _record(_bot(), _served(), namespace=None, op=browse, answer=answer)
    assert sorted(r["namespace"] for r in store.rows()) == ["a", "b"]


async def test_an_export_records_the_namespace_of_each_row_it_serves(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`erasure.export` names no namespace in its input, and its answer can be too large
    to read back: its handler notes the namespace of each row it serves, which the record
    takes."""
    from server.auth import context as auth_context
    from server.core import pg
    from server.erasure.api.erasure import ErasureExportInput
    from server.erasure.app import handlers
    from server.erasure.store import exports

    class _Rows:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
            if "FROM loom.memory" not in sql:
                return []
            return [
                {"org": ORG, "namespace": ns, "memory_id": f"m-{ns}", "sensitivity": ""}
                for ns in ("team", "docs")
            ]

    async def none_hidden(org: str) -> list[str]:
        return []

    async def emitted(**_: Any) -> str:
        return "h"

    async def no_receipts(export: Any, after: Any) -> tuple[list[dict[str, Any]], None]:
        return [], None  # the read receipts section serves no row here

    monkeypatch.setattr(exports, "_default_client", lambda: _Rows())
    monkeypatch.setattr(handlers, "_receipts_page", no_receipts)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(auth_context, "org_wide_read_hidden", none_hidden)
    monkeypatch.setattr(handlers.audit, "emit", emitted)
    monkeypatch.setattr(run_reads, "ANSWER_NODES_MAX", 3)
    auth_context.set_current_auth(None)
    export = OPERATIONS_BY_NAME["erasure.export"]
    body = ErasureExportInput(
        org=ORG, scope_type="user_id", scope_value="ana@example.com", requester="ops@example.com"
    )
    with request_work.collect_served() as served:
        answer = await handlers.handle_erasure_export(body)
    assert served.namespaces == {"docs", "team"}
    await _record(_bot(), served, namespace=None, op=export, answer=answer)
    assert sorted(r["namespace"] for r in store.rows()) == ["docs", "team"]


async def test_a_synthesis_over_a_mirrored_copy_records_the_mirror(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`knowledge.synthesize` reads a mirrored copy's chunks, which its answer cites by
    the original's address alone: the copy's admission (`source_documents.get`) notes the
    mirror, so the record holds it beside the namespace the call addressed."""
    from unittest.mock import AsyncMock

    from server.knowledge.app import source_documents
    from server.knowledge.app.source_access import Admitted

    mirror, uri = "acl-" + "1" * 24, "gdrive:file#native"
    candidate = {"namespace": mirror, "source_uri": uri + "#source"}
    document = {**candidate, "version": 1, "revision": 0, "ingested_at": datetime(2026, 1, 1)}
    admitted = Admitted("team", candidate, document)
    row = SimpleNamespace(org=ORG, **document, content="the copy's text")
    plan = SimpleNamespace(
        org=ORG,
        failed=False,
        unread=False,
        current=lambda _item: True,
        discovery_sources={(mirror, "source"): "team"},
        check=AsyncMock(return_value=[admitted]),
    )

    async def discovered(plan: Any, pairs: Any) -> list[dict[str, Any]]:
        return [dict(candidate)]

    monkeypatch.setattr(source_documents, "_discover", discovered)
    monkeypatch.setattr(source_documents.store, "contents", AsyncMock(return_value=row))
    with request_work.collect_served() as served:
        checked = await source_documents.get(plan, "team", uri)
    assert checked is not None and served.namespaces == {mirror}
    synthesize = OPERATIONS_BY_NAME["knowledge.synthesize"]
    await _record(_bot(), served, op=synthesize, answer={"answer": "what the copy says"})
    assert sorted(r["namespace"] for r in store.rows()) == sorted([mirror, "team"])


async def test_a_read_is_recorded_again_once_an_erasure_moves_the_orgs_watermark(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user or session erasure deletes rows without giving the namespace a new
    incarnation: a process that remembers recording the read writes it again once it
    hears of the erasure."""
    from server.memory.domain.run_reads import ERASED_KIND

    await _record(_bot(), _served("a"))
    await _record(_bot(), _served("a"))
    assert len(store.inserts) == 1
    monkeypatch.setattr(run_reads.grant_cache, "mark", lambda org, kind: int(kind == ERASED_KIND))
    await _record(_bot(), _served("a"))
    assert len(store.inserts) == 2


async def test_a_replay_records_what_its_first_call_noted_without_reading_its_answer(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stored answer keeps what the first call's handler noted: a mirror no item of
    the answer names is recorded again, and an export too large to read the namespaces of
    is recorded as its first call recorded it, not refused."""
    monkeypatch.setattr(run_reads, "ANSWER_NODES_MAX", 3)
    mirror = "acl-" + "1" * 24
    export = OPERATIONS_BY_NAME["erasure.export"]
    rows = [{"namespace": ns} for ns in ("a", "b", "c")]
    rec = await run_reads.recording(export, _bot(), ORG, SimpleNamespace(org=ORG), None)
    assert rec is not None
    await run_reads.record_replay(
        rec, export, None, {"memory": {"rows": rows}}, [], ["a", "b", "c"], []
    )
    synthesize = OPERATIONS_BY_NAME["knowledge.synthesize"]
    rec = await run_reads.recording(synthesize, _bot(), ORG, SimpleNamespace(org=ORG), "team")
    assert rec is not None
    await run_reads.record_replay(rec, synthesize, "team", {"answer": "x"}, [], [mirror], [])
    assert sorted(r["namespace"] for r in store.rows()) == sorted(["a", "b", "c", mirror, "team"])


async def test_a_header_run_of_another_family_records_only_the_token_run(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r-x")
    store.begin = [{"family": "sa:other", "first_read_at": datetime(2026, 1, 1)}]
    await _record(_bot(), _served("a"))
    assert {r["run_key"] for r in store.rows()} == {"tok:jti-1::"}


async def test_another_reader_s_read_of_a_namespace_the_run_holds_is_a_row_of_its_own(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bot reading for two people under one run: each person's read of `a` is kept for
    that person's erasure, so erasing one leaves the run's record of the other's read."""
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r-x")
    store.begin = [{"family": "sa:helper", "first_read_at": datetime(2026, 1, 1)}]

    async def writer(org: str, name: str) -> BotFlags:
        return BotFlags()

    monkeypatch.setattr(run_reads.bot_flags, "for_subject", writer)
    for person in ("ana@example.com", "bo@example.com", "ana@example.com"):
        auth = AuthInfo(
            subject=person,
            org=ORG,
            namespaces=("team",),
            roles=(Role.VIEWER,),
            is_service_account=False,
            token_id=f"jti-{person}",
            act="sa:helper",
        )
        await _record(auth, _served("a"))
    run_rows = [r for r in store.rows() if r["run_key"] == "run:r-x"]
    assert [r["subjects"] for r in run_rows] == [
        ["ana@example.com", "sa:helper"],
        ["bo@example.com", "sa:helper"],
    ]


async def test_a_header_run_of_the_callers_family_records_under_it(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r-x")
    store.begin = [{"family": "sa:helper", "first_read_at": datetime(2026, 1, 1)}]
    await _record(_bot(), _served("a"))
    assert {r["run_key"] for r in store.rows()} == {"run:r-x", "tok:jti-1::"}


async def test_an_unknown_header_run_is_no_run(store: _CH, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r-unknown")
    await _record(_person(), _served("a"))
    assert store.inserts == []


async def test_the_callers_own_session_run_without_a_begin_row_writes_one_in_the_same_insert(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    await _record(_person(), _served("a"))
    assert len(store.inserts) == 1
    assert sorted((r["run_key"], r["kind"]) for r in store.rows()) == [
        ("run:s-1", "begin"),
        ("run:s-1", "read"),
    ]


async def test_receipts_off_and_private_work_still_record(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.diagnostics import private_work

    monkeypatch.setattr(settings, "read_receipts_enabled", False)

    @read_receipts.records_receipts()
    async def handler(input: Any) -> dict[str, Any]:
        with private_work():
            read_receipts.note_document("docs", "s3://acme/a.md", revision=1)
        read_receipts.note_memory("team", "k", version=1)
        return {}

    with request_work.collect_served() as served:
        await handler(SimpleNamespace(org=ORG))
    await _record(_bot(), served)
    assert sorted(r["namespace"] for r in store.rows()) == ["docs", "team"]


async def test_each_row_names_the_namespace_the_request_named_as_its_own(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session erasure of one namespace's session finds its rows by it, whatever
    namespace each read."""
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    await _record(_person(), _served("docs", "team"), namespace="team")
    assert {r["session_namespace"] for r in store.rows()} == {"team"}


def test_the_identity_names_the_request_s_own_namespace_else_the_gate_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = SimpleNamespace(agent="a", user_id="u", session_id="s", actor="ana@example.com")
    monkeypatch.setattr(read_receipts, "receipt_reader", lambda input: reader)
    p = run_reads.principal(_person())
    assert p is not None
    own = run_reads.identity(SimpleNamespace(org=ORG, namespace="own"), p, "team")
    assert (own.namespace, own.session_id) == ("own", "s")
    assert run_reads.identity(SimpleNamespace(org=ORG), p, "team").namespace == "team"


async def test_a_shadow_name_is_recorded_as_its_target(store: _CH) -> None:
    from server.core import naming

    await _record(_bot(), _served(naming.shadow_of("team")))
    assert [r["namespace"] for r in store.rows()] == ["team"]


async def test_label_state_unread_refuses_a_bot(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unread(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        raise LabelStateUnavailable()

    monkeypatch.setattr(run_reads.namespace_labels, "facts", unread)
    with pytest.raises(RunLabelUnavailableError) as refused:
        await _record(_bot(), _served("a"))
    assert refused.value.extra["cause"] == "label_state"


async def test_default_label_namespaces_are_recorded_with_their_incarnations(store: _CH) -> None:
    FACTS["a"] = NamespaceLabelFacts(incarnation=3, default_label=("restricted",))
    FACTS["restricted"] = NamespaceLabelFacts(incarnation=7)
    await _record(_bot(), _served("a"))
    assert sorted((r["namespace"], r["incarnation"]) for r in store.rows()) == [
        ("a", 3),
        ("restricted", 7),
    ]


def _namespaces(store: _CH) -> list[str]:
    names = sorted(r["namespace"] for r in store.rows())
    store.inserts.clear()
    run_reads._seen.clear()
    return names


async def test_an_op_addressed_to_one_namespace_records_it_beside_what_its_handler_noted(
    store: _CH,
) -> None:
    get = OPERATIONS_BY_NAME["memory.get"]
    await _record(_bot(), _served(), namespace="team", op=get)
    assert _namespaces(store) == ["team"]
    await _record(_bot(), _served("docs"), namespace="team", op=get)
    assert _namespaces(store) == ["docs", "team"]


async def test_a_fan_out_records_what_it_noted_never_the_gate_s_default(store: _CH) -> None:
    """The gate checks a `namespaces` search on the plane's default namespace, which the
    search need not read: the namespaces it searched stand for its reply."""
    search = OPERATIONS_BY_NAME["code.search"]
    answer = {"results": [{"namespace": "a"}]}
    await _record(_bot(), _served("a", "b"), namespace="code-default", op=search, answer=answer)
    assert _namespaces(store) == ["a", "b"]


async def test_an_op_addressed_to_several_that_noted_nothing_records_its_items_and_the_gate_s(
    store: _CH,
) -> None:
    search = OPERATIONS_BY_NAME["code.search"]
    answer = {"results": [{"namespace": "a", "rows": [{"namespace": "b"}]}, {"namespace": ""}]}
    await _record(_bot(), _served(), namespace="code-default", op=search, answer=answer)
    assert _namespaces(store) == ["a", "b", "code-default"]
    await _record(_bot(), _served(), namespace=None, op=search, answer=answer)
    assert _namespaces(store) == ["a", "b"]


async def test_a_row_scoped_op_records_its_answer_s_items_never_the_gate_s_namespace(
    store: _CH,
) -> None:
    by_id = OPERATIONS_BY_NAME["memory.get_by_id"]
    await _record(_bot(), _served(), namespace="team", op=by_id)
    assert store.inserts == []
    await _record(_bot(), _served(), namespace="team", op=by_id, answer={"namespace": "docs"})
    assert _namespaces(store) == ["docs"]


async def test_the_fan_out_and_group_checks_note_each_namespace_they_admit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import authz
    from server.code.app import groups, search_fanout

    async def admits(org: str, ns: str, role: Any) -> bool:
        return ns != "hidden"

    async def group(org: str, name: str) -> Any:
        return SimpleNamespace(repo_group=name, members=["m1", "m2"])

    async def gates(auth: Any, org: str, members: Any) -> dict[str, bool]:
        return dict.fromkeys(members, True)

    monkeypatch.setattr(authz, "row_in_scope", admits)
    monkeypatch.setattr(authz, "row_reach", admits)
    monkeypatch.setattr(groups, "resolve", group)
    monkeypatch.setattr("server.code.app.repos.listing_gates", gates)
    with request_work.collect_served() as served:
        await search_fanout.authorize(ORG, ["a", "b"])
        await search_fanout.readable_subset(ORG, ["c", "hidden"])
        await groups.authorize(ORG, "g", op="code.search")
    assert served.namespaces == {"a", "b", "c", "m1", "m2"}


async def test_a_repository_a_code_read_resolves_is_one_its_reply_serves_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A draft reads the trunk of the repository it names, whichever namespace it writes
    into: once the caller is admitted on the trunk, the trunk is recorded."""
    from server.code.app import repo_scope

    trunk = SimpleNamespace(repo_id="r-1", code_namespace="code-a")
    admitted = {"code-a": True}

    async def in_scope(org: str, ns: str, role: Any, *, files_row: bool = False) -> bool:
        return admitted[ns]

    monkeypatch.setattr(repo_scope, "namespace_repo_tag", lambda org, ns: "")
    monkeypatch.setattr(repo_scope, "resolve_repository", lambda org, ref: trunk)
    monkeypatch.setattr(repo_scope, "repo_for_namespace", lambda org, ns: object())
    monkeypatch.setattr(repo_scope, "row_in_scope", in_scope)
    for held in (True, False):
        admitted["code-a"] = held
        with request_work.collect_served() as served:
            found = await repo_scope.readable_repository(ORG, repo="acme/app", namespace="")
        assert (found is not None, served.namespaces) == (held, {"code-a"} if held else set())


async def test_a_row_postgres_cannot_store_answers_that_refusal(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a failed statement is a record that could not be stored: text the store
    cannot hold is the request's own refusal, as it is for run.begin."""
    from server.core.errors import ValidationError

    async def unstorable(rows: Any) -> None:
        raise ValidationError("text Postgres cannot store")

    monkeypatch.setattr(run_reads.store, "insert", unstorable)
    monkeypatch.setattr(run_reads.store, "insert_marker", unstorable)
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    for auth in (_bot(), _person()):
        with pytest.raises(ValidationError):
            await _record(auth, _served("a"))


async def test_a_header_run_without_a_begin_row_is_read_once_for_a_few_seconds(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r-none")
    for name in ("a", "b", "c"):
        await _record(_person(), _served(name))
    assert len([sql for sql, _ in store.reads if "kind = 'begin'" in sql]) == 1


def test_an_answer_too_large_to_read_counts_as_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_reads, "ANSWER_NODES_MAX", 3)
    with pytest.raises(run_reads.AnswerTooLarge):
        run_reads.answer_namespaces([[{"namespace": "a"}], [{"namespace": "b"}]])


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> None:
    """`gates.handled` with the answer as the handler returns it and no audit row."""
    from server.transport import gates

    async def no_row(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(gates, "echoed", lambda op, result: result)
    monkeypatch.setattr(gates, "_row_admitted", no_row)


async def _handled(op: Any, auth: AuthInfo, body: Any) -> Any:
    from server.transport import gates

    return await gates.handled(op, auth, None, body, transport="http")


@pytest.mark.usefixtures("transport")
async def test_a_read_its_record_refuses_leaves_no_receipt_and_a_served_one_does(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The receipts of a content read wait for its run's record, budget or not: they never
    say a bot was served what its refused reply did not carry."""
    committed: list[str] = []
    monkeypatch.setattr(read_receipts, "_record", lambda name, *a, **k: committed.append(name))
    monkeypatch.setattr(settings, "read_receipts_enabled", True)

    @read_receipts.records_receipts()
    async def handler(input: Any) -> dict[str, Any]:
        read_receipts.note_memory("team", "k", version=1)
        return {"memory": {}}

    op = dataclasses.replace(OPERATIONS_BY_NAME["memory.get"], handler=handler)
    body = SimpleNamespace(org=ORG, namespace="team")
    store.fail_records = True
    with pytest.raises(RunLabelUnavailableError):
        await _handled(op, _bot(), body)
    assert committed == []
    store.fail_records = False
    assert await _handled(op, _bot(), body) == {"memory": {}}
    assert committed == ["handler"]


@pytest.mark.usefixtures("transport")
async def test_a_write_a_read_leaves_behind_waits_for_its_record(store: _CH) -> None:
    """A kept catch-up position is a write the read leaves: a read its record refuses
    moves no position, so the bot's next list starts where it last received one."""
    kept: list[int] = []

    async def handler(input: Any) -> dict[str, Any]:
        async def keep() -> None:
            kept.append(input.position)

        request_work.note_served("team")
        await read_receipts.once_served(keep)
        return {"items": [{"namespace": "team", "text": "a"}]}

    op = dataclasses.replace(OPERATIONS_BY_NAME["memory.get"], handler=handler)
    store.fail_records = True
    with pytest.raises(RunLabelUnavailableError):
        await _handled(op, _bot(), SimpleNamespace(org=ORG, namespace="team", position=1))
    assert kept == []
    store.fail_records = False
    await _handled(op, _bot(), SimpleNamespace(org=ORG, namespace="team", position=2))
    assert kept == [2]


def _writer(written: list[str]) -> Any:
    """`memory.set` whose handler stores its key and answers with a peer's excerpt."""

    async def handler(input: Any) -> dict[str, Any]:
        written.append(input.key)
        request_work.note_served("team")
        return {"peers": [{"namespace": "team", "excerpt": "a peer's text"}]}

    return dataclasses.replace(OPERATIONS_BY_NAME["memory.set"], handler=handler)


@pytest.mark.usefixtures("transport")
async def test_a_write_whose_record_fails_is_served_once_and_its_run_marked(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write has landed by the time the record fails: a refusal would have the bot
    write it again. Its run keys are marked incomplete instead, and with no marker either
    the reply is still served."""
    said = _refusals(monkeypatch)
    written: list[str] = []
    op = _writer(written)
    body = SimpleNamespace(org=ORG, namespace="team", key="k1")
    store.fail_records = True
    answer = await _handled(op, _bot(), body)
    assert answer == {"peers": [{"namespace": "team", "excerpt": "a peer's text"}]}
    assert written == ["k1"] and said == []
    assert [(r["run_key"], r["kind"]) for r in store.rows()] == [("tok:jti-1::", "incomplete")]
    store.fail_markers = True
    body.key = "k2"
    assert await _handled(op, _bot(), body) == answer
    assert written == ["k1", "k2"] and said == [] and len(store.inserts) == 1


@pytest.mark.usefixtures("transport")
@pytest.mark.parametrize(
    "name",
    ["org.register_ontology", "namespace.set_inherited_ontology", "org.set_inherited_ontology"],
)
async def test_a_dry_run_of_a_write_whose_record_fails_is_refused_as_a_read(
    store: _CH, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """A dry run stores only its audit row and answers where the change reaches, so it is
    a read: a writing bot whose record fails is refused, and so is a person whose marker
    fails too, where the same call sent to write is served."""
    said = _refusals(monkeypatch)

    async def handler(input: Any) -> dict[str, Any]:
        request_work.note_served("team")
        return {"reach": {"namespaces": 1}}

    op = dataclasses.replace(OPERATIONS_BY_NAME[name], handler=handler)
    body = SimpleNamespace(org=ORG, namespace="team", dry_run=True)
    store.fail_records = True
    with pytest.raises(RunLabelUnavailableError):
        await _handled(op, _bot(), body)
    assert said == ["store_unavailable"] and store.inserts == []
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    store.fail_markers = True
    with pytest.raises(RunLabelUnavailableError) as refused:
        await _handled(op, _person(), body)
    assert refused.value.extra["cause"] == "store"
    body.dry_run = False
    assert await _handled(op, _bot(), body) == {"reach": {"namespaces": 1}}
    assert await _handled(op, _person(), body) == {"reach": {"namespaces": 1}}
    assert said == ["store_unavailable", "store"] and store.inserts == []


async def _dry_run_recording(op: Any, dry_run: bool) -> run_reads.Recording:
    rec = await run_reads.recording(
        op, _bot(), ORG, SimpleNamespace(org=ORG, dry_run=dry_run), None
    )
    assert rec is not None
    return rec


async def test_a_bots_replayed_dry_run_whose_record_fails_is_refused_as_a_read(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stored dry-run answer replayed under the resend's run is a read as its first call
    was: the bot is refused when the record fails, where a replayed write is served with
    its run marked."""
    said = _refusals(monkeypatch)
    op = OPERATIONS_BY_NAME["org.register_ontology"]
    answer = {"reach": {"namespaces": 1}}
    store.fail_records = True
    rec = await _dry_run_recording(op, True)
    with pytest.raises(RunLabelUnavailableError) as refused:
        await run_reads.record_replay(rec, op, None, answer, [], ["team"], [])
    assert refused.value.extra["cause"] == "store_unavailable"
    assert said == ["store_unavailable"] and store.inserts == []
    rec = await _dry_run_recording(op, False)
    await run_reads.record_replay(rec, op, None, answer, [], ["team"], [])
    assert [(r["run_key"], r["kind"]) for r in store.rows()] == [("tok:jti-1::", "incomplete")]
    assert said == ["store_unavailable"]


async def test_a_bots_dry_run_too_large_to_read_is_asked_to_narrow(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dry run whose answer holds more items than the record reads is a read: a bot that
    can write is told to ask for fewer, 422 `SCOPE_TOO_LARGE`, where the same answer to a
    write is served with its run marked."""
    said = _refusals(monkeypatch)
    monkeypatch.setattr(run_reads, "ANSWER_NODES_MAX", 3)
    op = OPERATIONS_BY_NAME["org.register_ontology"]
    answer = {"reach": {"copied": {"names": [{"namespace": "a"}, {"namespace": "b"}]}}}
    rec = await _dry_run_recording(op, True)
    with pytest.raises(ScopeTooLargeError) as refused:
        await run_reads.record_reply(rec, op, None, _served(), answer)
    assert (refused.value.status_code, refused.value.code) == (422, "SCOPE_TOO_LARGE")
    assert refused.value.extra["reason"] == "answer_too_large"
    assert said == ["answer_too_large"] and store.inserts == []
    rec = await _dry_run_recording(op, False)
    await run_reads.record_reply(rec, op, None, _served(), answer)
    assert [(r["run_key"], r["kind"]) for r in store.rows()] == [("tok:jti-1::", "incomplete")]
    assert said == ["answer_too_large"]


# The run instruments `_init_run_instruments` sets, restored after a test that makes its own.
_RUN_INSTRUMENTS = (
    "_run_progress_parts",
    "_run_active_rows",
    "_run_intent_overlaps",
    "_run_links_resolved",
    "_code_why_verdicts",
    "_question_events",
    "_run_label_refusals",
    "_run_reads_incomplete",
    "_run_reads_recorded",
)


def _incomplete(memory: Any) -> dict[tuple[str, str], int]:
    """(reason, outcome) -> value of each `loom.run.reads_incomplete` point, zeros included;
    empty before any point."""
    data = memory.get_metrics_data()
    return {
        (str(p.attributes["reason"]), str(p.attributes["outcome"])): p.value
        for rm in (data.resource_metrics if data is not None else ())
        for sm in rm.scope_metrics
        for metric in sm.metrics
        if metric.name == "loom.run.reads_incomplete"
        for p in metric.data.data_points
    }


@pytest.mark.usefixtures("transport")
async def test_each_call_served_after_its_record_failed_is_counted_by_cause_and_outcome(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write whose marker fails too is served with its run's record short of its reads
    and no marker saying so: only `outcome="unmarked"` shows it, a series that starts at
    zero, so a process's first such write moves increase(). A read refused for want of a
    marker is a refusal, not counted here."""
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    memory = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[memory])
    for name in _RUN_INSTRUMENTS:
        monkeypatch.setattr(metrics, name, None)
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    op = _writer([])
    body = SimpleNamespace(org=ORG, namespace="team", key="k")
    try:
        metrics._init_run_instruments(provider.get_meter("test"))
        causes = ("store_unavailable", "label_state", "served_unknown", "answer_too_large")
        zeros = {(c, o): 0 for c in causes for o in ("marked", "unmarked")}
        assert _incomplete(memory) == zeros
        await _record(_person(), _served("a", unknown=True))
        store.fail_records = True
        await _handled(op, _bot(), body)
        store.fail_markers = True
        await _handled(op, _bot(), body)
        await _handled(op, _person(), body)
        with pytest.raises(RunLabelUnavailableError):
            await _record(_person(), _served("a"))
        assert _incomplete(memory) == {
            **zeros,
            ("served_unknown", "marked"): 1,
            ("store_unavailable", "marked"): 1,
            ("store_unavailable", "unmarked"): 2,
        }
    finally:
        provider.shutdown()


def test_a_line_dropped_where_diagnostics_are_not_public_keeps_no_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Under private work, or later in a request a mirror marked, the line is dropped: a
    key kept then would silence the next public call's line for a minute."""
    monkeypatch.setattr(run_reads, "_logged", {})
    caplog.set_level(logging.WARNING, logger=run_reads.log.name)
    with private_work():
        run_reads._log_once("unmarked:store_unavailable", "written %s", "privately")
    run_reads._log_once("unmarked:store_unavailable", "written %s", "publicly")
    assert [r.getMessage() for r in caplog.records] == ["written publicly"]


@pytest.mark.usefixtures("transport")
async def test_an_audited_read_is_refused_and_a_write_served_with_its_run_marked(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`knowledge.synthesize` is audited and `erasure.export` needs the admin role, so
    neither is `read_only`, yet each only reads: a writing bot whose record fails is
    refused both, and a person whose marker fails too is refused. `memory.set` has
    written by then: it is served, its run marked incomplete."""
    said = _refusals(monkeypatch)

    async def read(input: Any) -> dict[str, Any]:
        request_work.note_served("team")
        return {"answer": "what the documents say"}

    reads = [
        dataclasses.replace(OPERATIONS_BY_NAME[name], handler=read)
        for name in ("knowledge.synthesize", "erasure.export")
    ]
    body = SimpleNamespace(org=ORG, namespace="team", key="k")
    store.fail_records = True
    for op in reads:
        with pytest.raises(RunLabelUnavailableError):
            await _handled(op, _bot(), body)
    assert said == ["store_unavailable"] * 2 and store.inserts == []
    written: list[str] = []
    answer = await _handled(_writer(written), _bot(), body)
    assert answer == {"peers": [{"namespace": "team", "excerpt": "a peer's text"}]}
    assert written == ["k"] and said == ["store_unavailable"] * 2
    assert [(r["run_key"], r["kind"]) for r in store.rows()] == [("tok:jti-1::", "incomplete")]
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    store.fail_markers = True
    with pytest.raises(RunLabelUnavailableError) as refused:
        await _handled(reads[0], _person(), body)
    assert refused.value.extra["cause"] == "store"


@pytest.mark.usefixtures("transport")
async def test_a_write_the_record_refuses_is_refused_before_it_writes(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What does not depend on the answer is decided before the handler: an older build
    serving again, a fleet that cannot be read once the record began, and a run the
    request names that cannot be read each refuse the write with nothing written."""
    written: list[str] = []
    op = _writer(written)
    body = SimpleNamespace(org=ORG, namespace="team", key="k")
    monkeypatch.setattr(run_reads._gate_state, "opened", True)
    _fleet(monkeypatch, False)
    with pytest.raises(OverloadedError):
        await _handled(op, _bot(), body)
    _fleet(monkeypatch, None)
    with pytest.raises(RunLabelUnavailableError) as unread:
        await _handled(op, _bot(), body)
    assert unread.value.extra["cause"] == "fleet_unread"
    _fleet(monkeypatch, True)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r-x")
    store.fail_reads = True
    for auth in (_bot(), _person()):
        with pytest.raises(RunLabelUnavailableError) as unknown_run:
            await _handled(op, auth, body)
        assert unknown_run.value.extra["cause"] == "store_unavailable"
    assert written == [] and store.inserts == []


@pytest.mark.usefixtures("transport")
async def test_a_reader_postgres_cannot_index_is_refused_before_the_handler(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Postgres indexes a key of at most `pg.KEY_MAX_BYTES`, and nothing caps the session
    a request names: a reader whose rows could pass it, with room for any namespace the
    reply serves, answers 422 before the call changes anything, a person's call too."""
    from server.core import pg
    from server.core.errors import ValidationError

    async def no_begin(org: str, key: str) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(run_reads.run_reads_pg, "begin_of", no_begin)
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    monkeypatch.setattr(
        run_reads,
        "identity",
        lambda input, p, namespace=None: run_reads.Ident(
            session_id="s" * pg.KEY_MAX_BYTES, namespace="team", actor=p.subject
        ),
    )
    written: list[str] = []
    op = _writer(written)
    body = SimpleNamespace(org=ORG, namespace="team", key="k")
    for auth in (_bot(), _person()):
        with pytest.raises(ValidationError, match="Postgres can index"):
            await _handled(op, auth, body)
    assert written == [] and store.inserts == []


@pytest.mark.usefixtures("transport")
async def test_a_replayed_write_records_the_namespace_of_a_document_its_check_noted_aside(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A close whose citation check (`citations.check_citations`, run whole over an
    unlabelled document of `docs`, a namespace the call does not address) notes the rows
    it serves beside the reply's own (`Served.aside`), so its record names `docs`. Its
    stored answer keeps the namespaces its handler noted as its own alone; a resend under
    another token, replayed from it, records `docs` through the check that admitted the
    handler there: the citation gate's `authz.check_authorized` keeps it for the stored
    answer (`authz.note_admitted`, `handler_checks`). Fails when that check is not kept."""
    from server.auth import authz
    from server.auth.context import set_current_auth
    from server.core import idempotency, label_scope
    from server.identity.app import restricted_access
    from server.knowledge.api.models_citations import Citation
    from server.knowledge.app import citations
    from server.transport import gates, post_rows
    from tests.unit import test_citation_check as cc

    docs = cc.Documents()
    docs.put("doc", namespace="docs")
    held_docs = docs.install(monkeypatch)

    class _Both:
        """The record's store, and the documents for the check's two reads."""

        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            if cc.HEADS_SQL in sql or cc.TEXT_SQL in sql:
                return await held_docs.query_all(sql, params, **kw)
            return await store.query_all(sql, params, **kw)

        def __getattr__(self, name: str) -> Any:
            return getattr(store, name)

    both = _Both()
    monkeypatch.setattr(ch, "get_client", lambda: both)

    async def unlabelled(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets)

    monkeypatch.setattr(label_scope, "_loader", unlabelled)

    async def every_step_admits(*_a: Any, **_k: Any) -> bool:
        return False  # admitted, and by no platform grant

    async def no_row(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(authz, "_check_authorized_claims", every_step_admits)
    monkeypatch.setattr(restricted_access, "note_restricted_access", no_row)

    async def handler(input: Any) -> dict[str, Any]:
        # The plan's quote check of a citation of `docs`, then the target memory.get_by_id
        # reads, a row of `team`.
        ref = {"namespace": "docs", "key": "doc", "version": 1}
        cited = [Citation.model_validate({"ref": ref, "quote": cc.QUOTE})]
        out = await citations.check_citations(ORG, "team", cited, passages=True)
        assert [c.verdict for c in out.citations] == ["found"]
        request_work.note_served_row("team", label_set_id=0, reach_removed=[])
        return {"correction": {}}

    close = dataclasses.replace(OPERATIONS_BY_NAME["knowledge.corrections.close"], handler=handler)
    target = gates.Target(
        org=ORG, namespace="team", named_namespace="team", register_namespace="team"
    )
    body = close.input_model(
        org=ORG,
        namespace="team",
        correction_id=f"cor-{'0' * 20}-01",
        result="no_correction_needed",
        reason="checked",
    )
    bot = _bot()
    request_work.begin()
    set_current_auth(bot)
    try:
        answer = await gates.handled(close, bot, target, body, transport="http")
    finally:
        set_current_auth(None)
    assert "docs" in {r["namespace"] for r in store.rows()}
    hit = idempotency.CacheHit(
        status_code=200,
        body=answer,
        headers={},
        handler_checks=post_rows._recorded_checks(close, ORG, "") or {},
        served_namespaces=tuple(request_work.served_namespaces()),
    )
    assert hit.served_namespaces == ("team",)

    async def cached(key: str, body_hash: str) -> idempotency.CacheResult:
        return idempotency.CacheResult(hit=hit, conflict=False)

    async def held(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(idempotency, "check", cached)
    monkeypatch.setattr(authz, "row_in_scope", held)
    store.inserts.clear()
    run_reads._seen.clear()
    resent = dataclasses.replace(bot, token_id="jti-2")
    request_work.begin()
    replay = await gates.idempotency_check(close, resent, target, "k", body, transport="http")
    assert replay.hit is hit
    rows = store.rows()
    assert {r["run_key"] for r in rows} == {"tok:jti-2::"}
    assert {"docs", "team"} <= {r["namespace"] for r in rows}


async def test_a_replayed_answer_is_recorded_under_the_resend_s_run_and_token(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stored answer serves its reads again, and a resend's run header and token need
    not be the first call's: a writing bot that resends a `knowledge.corrections.list` key
    under another run and a new token has what the answer serves recorded under both before
    it is replayed, and is refused the replay when that record is not stored."""
    from server.auth import authz
    from server.core import idempotency
    from server.transport import gates

    listing = OPERATIONS_BY_NAME["knowledge.corrections.list"]
    assert listing.replays and not listing.read_only
    hit = idempotency.CacheHit(
        status_code=200,
        body={"items": [], "next_cursor": ""},
        headers={},
        handler_checks={"archive": "VIEWER"},
        served_namespaces=("docs",),
    )

    async def cached(key: str, body_hash: str) -> idempotency.CacheResult:
        return idempotency.CacheResult(hit=hit, conflict=False)

    async def held(*a: Any, **k: Any) -> bool:
        return True

    monkeypatch.setattr(idempotency, "check", cached)
    monkeypatch.setattr(authz, "row_in_scope", held)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r-b")
    store.begin = [{"family": "sa:helper", "first_read_at": datetime(2026, 1, 1)}]
    target = gates.Target(
        org=ORG, namespace="team", named_namespace="team", register_namespace="team"
    )
    body = listing.input_model(org=ORG, namespace="team")

    async def resend(token_id: str) -> gates.Replay:
        bot = dataclasses.replace(_bot(), token_id=token_id)
        return await gates.idempotency_check(listing, bot, target, "k", body, transport="http")

    request_work.begin()
    assert (await resend("jti-2")).hit is hit
    keys = ("run:r-b", "tok:jti-2::")
    assert {r["run_key"] for r in store.rows()} == set(keys)
    for key in keys:
        store.levels[key] = [r for r in store.rows() if r["run_key"] == key]
        reads = await run_reads.reads_of(ORG, key)
        assert reads.entries == {"archive#0", "docs#0", "team#0"}
    store.fail_records = True
    with pytest.raises(RunLabelUnavailableError) as refused:
        await resend("jti-3")
    assert refused.value.extra["cause"] == "store_unavailable"


# --- the label columns of the rows served ------------------------------------------------


def _noted(
    *rows: tuple[str, int | None, list[str] | None], admitted: Any = None, capped: Any = None
) -> Served:
    with request_work.collect_served() as served:
        request_work.note_admitted(admitted or {}, capped or {})
        for namespace, set_id, removed in rows:
            request_work.note_served_row(namespace, label_set_id=set_id, reach_removed=removed)
    return served


def _recorded(store: _CH) -> list[tuple[str, int]]:
    return sorted((r["namespace"], r["incarnation"]) for r in store.rows())


async def test_a_shadow_row_records_every_entry_of_its_set_a_person_entry_included(
    store: _CH,
) -> None:
    person = "user:ana@example.com/notes"
    SETS["team~derived"] = ((41, ("r1#2", person)),)
    await _record(_bot(), _noted(("team~derived", 41, [])))
    assert _recorded(store) == [("r1", 2), ("team", 0), (person, 0)]
    assert FALLBACKS == []


async def test_a_row_records_the_namespace_of_each_removal_it_carries(store: _CH) -> None:
    await _record(_bot(), _noted(("team", 0, ["e1#4:everyone", "k#0:default_label"])))
    assert _recorded(store) == [("e1", 4), ("k", 0), ("team", 0)]


async def test_a_set_this_process_has_not_seen_is_read_again_and_a_missing_one_refuses(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    dropped: list[str] = []
    monkeypatch.setattr(
        run_reads.namespace_labels, "drop_shadow_sets", lambda org, s: dropped.append(s)
    )
    with pytest.raises(RunLabelUnavailableError) as refused:
        await _record(_bot(), _noted(("team~derived", 41, [])))
    assert refused.value.extra["cause"] == "label_state"
    assert dropped == ["team~derived"]


async def test_a_shadow_row_without_its_set_records_every_set_the_request_reads_there(
    store: _CH,
) -> None:
    SETS["team~derived"] = ((41, ("r1#0",)), (42, ("r2#0",)), (43, ("r3#0",)))
    served = _noted(("team~derived", None, None), admitted={"team~derived": (41, 42)})
    await _record(_bot(), served)
    assert _recorded(store) == [("r1", 0), ("r2", 0), ("team", 0)]
    assert FALLBACKS == ["shadow"]


async def test_a_reply_whose_handler_noted_no_row_records_each_admitted_shadows_sets(
    store: _CH,
) -> None:
    # A read that serves a shadow's rows without noting them (the gate's namespace alone
    # would be recorded) records every set its scope admitted there, never fewer.
    listed = OPERATIONS_BY_NAME["memory.list"]
    SETS["team~derived"] = ((41, ("r1#0",)), (42, ("r2#3",)), (43, ("r9#0",)))
    await _record(_bot(), _noted(admitted={"team~derived": (41, 42)}), op=listed)
    assert _recorded(store) == [("r1", 0), ("r2", 3), ("team", 0)]
    assert FALLBACKS == ["shadow"]
    store.inserts.clear()
    run_reads._seen.clear()
    FALLBACKS.clear()
    # A handler that noted its rows records what they carry alone.
    noted = _noted(("team", 0, []), admitted={"team~derived": (41, 42)})
    await _record(_bot(), noted, op=listed)
    assert _recorded(store) == [("team", 0)] and FALLBACKS == []


@pytest.mark.parametrize("noted", [False, True], ids=["nothing_noted", "a_row_noted"])
async def test_a_citation_check_records_the_namespace_of_a_document_it_served_aside(
    store: _CH, noted: bool
) -> None:
    # A check addressed to `team` serves an unlabelled document of `docs`, noted beside
    # the reply's own rows (`Served.aside`): no shadow its scope admitted and no removal
    # names `docs`, so the record takes it from that note alone, whether the reply noted
    # no row or a row of `team` before it.
    check = OPERATIONS_BY_NAME["knowledge.citations.check"]
    with request_work.collect_served() as served:
        if noted:
            request_work.note_served_row("team", label_set_id=0, reach_removed=[])
        request_work.note_served_aside("docs", label_set_id=None, reach_removed=[])
    await _record(_bot(), served, op=check)
    assert _recorded(store) == [("docs", 0), ("team", 0)] and FALLBACKS == []


async def test_a_reply_whose_answer_holds_no_row_records_no_shadows_sets(store: _CH) -> None:
    # A keyed read that found nothing and a search with no hit served no row of the shadow
    # their label scopes admitted: each records the namespace it read alone.
    SETS["team~derived"] = ((41, ("r1#0",)),)
    admitted = {"team~derived": (41,)}
    miss = MemoryGetOutput(found=False)
    await _record(
        _bot(), _noted(admitted=admitted), op=OPERATIONS_BY_NAME["memory.get"], answer=miss
    )
    hitless = MemorySearchOutput(results=[], embedding_model="m")
    await _record(_bot(), _noted(admitted=admitted), answer=hitless)
    assert _recorded(store) == [("team", 0)] and FALLBACKS == []
    # A hit its handler did not note may be the shadow's: every set read there is recorded.
    hit = MemorySearchOutput.model_construct(results=[SimpleNamespace()])
    await _record(_bot(), _noted(admitted=admitted), answer=hit)
    assert _recorded(store) == [("r1", 0), ("team", 0)] and FALLBACKS == ["shadow"]


async def test_a_profile_render_records_the_sections_it_served_alone(store: _CH) -> None:
    # The render notes each section it serves: one that served none records the namespace
    # it read alone, so a profile read under `none` records no set that carries items.
    SETS["team~derived"] = ((41, ("r1#0",)), (42, ("r2#0",)))
    admitted = {"team~derived": (41, 42)}
    render = OPERATIONS_BY_NAME["profile.render"]
    empty = ProfileRenderOutput(rendered="", section_count=0, total_chars=0)
    await _record(_bot(), _noted(admitted=admitted), op=render, answer=empty)
    assert _recorded(store) == [("team", 0)] and FALLBACKS == []
    one = ProfileRenderOutput(rendered="x", section_count=1, total_chars=1, labels=["kept"])
    await _record(
        _bot(), _noted(("team~derived", 42, []), admitted=admitted), op=render, answer=one
    )
    assert _recorded(store) == [("r2", 0), ("team", 0)] and FALLBACKS == []


# A bulk read for another time answers an entry for every key asked.
_MISSED_AT = MemoryBulkGetOutput(
    results={"absent": MemoryGetOutput(found=False)}, missing=["absent"]
)


@pytest.mark.parametrize(
    ("op", "answer"),
    [
        ("memory.list", MemoryListOutput(entries=[], truncated=False)),
        ("memory.bulk_get", MemoryBulkGetOutput(missing=["absent"])),
        ("memory.bulk_get", _MISSED_AT),
        ("memory.export_evidence", MemoryExportEvidenceOutput()),
        ("memory.for_file", MemoryForFileOutput(path="src/app.py", total=0, hits=[])),
        ("session.brief_get", SessionBriefGetOutput(found=False)),
        (
            "context.pack",
            ContextPackOutput(rendered="", sections={}, section_count=0, token_budget=800),
        ),
        ("profile.render", ProfileRenderOutput(rendered="", section_count=0, total_chars=0)),
        ("memory.backlinks", MemoryBacklinksOutput(memory_key="absent")),
        ("session.brief_list", SessionBriefListOutput()),
        ("memory.proposals", MemoryProposalsOutput()),
        ("memory.proposals", MemoryProposalsOutput(total=2, expiring_3d=1)),
        ("conflicts.list", ConflictsListOutput(rows=[])),
        ("conflicts.list", ConflictsListOutput(rows=[], total=3, open_conflicts=2)),
        ("conflicts.list", ConflictsListOutput(rows=[], keys=["held"])),
        ("memory.suggestions", MemorySuggestionsOutput(total=1, hidden=1)),
        ("memory.set", MemorySetOutput(version=1, conflict_verdict="clear")),
    ],
    ids=[
        "list",
        "bulk_get",
        "bulk_get_at",
        "export",
        "for_file",
        "brief_get",
        "pack",
        "profile",
        "backlinks",
        "brief_list",
        "proposals",
        "proposals_count",
        "conflicts",
        "conflicts_count",
        "conflicts_keys",
        "suggestions",
        "set",
    ],
)
async def test_an_answer_that_holds_no_row_records_no_shadows_sets(
    store: _CH, op: str, answer: Any
) -> None:
    """Fails when an empty list page, a bulk read whose keys all answer missing (for
    another time too), an empty export page, or an empty answer of a read a coding agent
    makes on its own (a file's read, a brief or the brief list, a pack, a profile, what
    points at a key, the proposals, conflicts or link suggestions page, or their counts or
    keys alone), or a write whose answer names no other row, records the sets its label scope
    admits: under `own` and the bulk default those include the per-item sets read on the caller's
    own rows, so the run's next write would carry items it was served no row of."""
    SETS["team~derived"] = ((41, ("r1#0",)),)
    await _record(
        _bot(), _noted(admitted={"team~derived": (41,)}), op=OPERATIONS_BY_NAME[op], answer=answer
    )
    assert _recorded(store) == [("team", 0)] and FALLBACKS == []


_PEER = MemorySetPeer(memory_key="held", excerpt="x")
_OLDER = OlderNote(memory_key="held", excerpt="x", stated="2026-01-01")


@pytest.mark.parametrize(
    "named",
    [
        {"peers": [_PEER]},
        {"older": [_OLDER]},
        {"merged_into_key": "held"},
        {"duplicate_of": "held"},
    ],
    ids=["peers", "older", "merged_into_key", "duplicate_of"],
)
async def test_a_set_whose_answer_names_another_row_records_the_shadows_sets(
    store: _CH, named: dict[str, Any]
) -> None:
    """A conflicting row, an earlier note, or the row a write merged into or duplicates,
    which its handler did not note, may be the shadow's: every set read there is recorded."""
    SETS["team~derived"] = ((41, ("r1#0",)),)
    answer = MemorySetOutput(version=1, **named)
    noted = _noted(admitted={"team~derived": (41,)})
    await _record(_bot(), noted, op=OPERATIONS_BY_NAME["memory.set"], answer=answer)
    assert _recorded(store) == [("r1", 0), ("team", 0)] and FALLBACKS == ["shadow"]


async def test_a_bulk_read_for_another_time_that_serves_a_key_records_the_shadows_sets(
    store: _CH,
) -> None:
    """A version one of its entries serves, which its handler did not note, may be the
    shadow's: every set read there is recorded."""
    SETS["team~derived"] = ((41, ("r1#0",)),)
    found = {"absent": MemoryGetOutput(found=False), "held": MemoryGetOutput(found=True)}
    answer = MemoryBulkGetOutput(results=found, missing=["absent"])
    bulk = OPERATIONS_BY_NAME["memory.bulk_get"]
    await _record(_bot(), _noted(admitted={"team~derived": (41,)}), op=bulk, answer=answer)
    assert _recorded(store) == [("r1", 0), ("team", 0)] and FALLBACKS == ["shadow"]


async def test_a_get_miss_that_names_the_user_of_a_shadow_row_records_its_set(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A memory.get that finds no row of the caller's user tells which user holds the key.
    The hint is read from that row, so a shadow row's set is recorded as a served row's,
    though the answer serves no row."""
    import server.memory.store as memory_repo
    from server.memory.app import handlers

    held = {**_MEMORY_ROW, "user_id": "ana", "label_set_id": 41, "reach_removed": []}

    async def get_by_key(*_: Any, **__: Any) -> MemoryRow:
        return MemoryRow.model_validate(held)

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(handlers, "request_scope", lambda: None)
    SETS["team~derived"] = ((41, ("r1#0",)),)
    caller = memory_repo.Identity(org=ORG, namespace="team", agent="a")
    with request_work.collect_served() as served:
        miss = await handlers._get_miss(caller, "k")
    assert not miss.found and "'ana'" in miss.next
    await _record(_bot(), served, op=OPERATIONS_BY_NAME["memory.get"], answer=miss)
    assert _recorded(store) == [("r1", 0), ("team", 0)] and FALLBACKS == []


async def test_a_row_of_a_capped_shadow_records_every_entry_its_statement_could_admit(
    store: _CH,
) -> None:
    # The loader read the set 41 alone; the statement judged the shadow's sets in SQL, so a
    # row it served carries a set made of what the request holds there.
    SETS["team~derived"] = ((41, ("r1#0",)),)
    capped = {"team~derived": {"r1#0", "r2#5"}}
    served = _noted(("team~derived", None, None), admitted={"team~derived": (41,)}, capped=capped)
    await _record(_bot(), served)
    assert _recorded(store) == [("r1", 0), ("r2", 5), ("team", 0)]
    assert FALLBACKS == ["shadow"]
    store.inserts.clear()
    run_reads._seen.clear()
    FALLBACKS.clear()
    # A row whose set the loader did not read records those entries, and is not refused.
    await _record(_bot(), _noted(("team~derived", 77, []), capped=capped))
    assert _recorded(store) == [("r1", 0), ("r2", 5), ("team", 0)] and FALLBACKS == []


async def test_each_fallback_is_counted_under_the_op_that_served_the_reply(store: _CH) -> None:
    listed = OPERATIONS_BY_NAME["memory.list"]
    SETS["team~derived"] = ((41, ("r1#0",)),)
    await _record(_bot(), _noted(admitted={"team~derived": (41,)}), op=listed)
    assert COUNTED == [("shadow", "memory.list")]
    store.inserts.clear()
    run_reads._seen.clear()
    COUNTED.clear()
    # A replayed answer keeps no label columns: each namespace it names records its target's
    # removals, counted under the op replayed.
    rec = await run_reads.recording(OP, _bot(), ORG, SimpleNamespace(org=ORG), "team")
    assert rec is not None
    await run_reads.record_replay(rec, OP, "team", None, [], ["team"], [])
    assert COUNTED == [("target", "memory.search")]


async def test_a_target_row_without_its_removals_records_its_summary(store: _CH) -> None:
    SUMMARY["team"] = {("e1", 0), ("k", 3)}
    await _record(_bot(), _noted(("team", None, None)))
    assert _recorded(store) == [("e1", 0), ("k", 3), ("team", 0)]
    assert FALLBACKS == ["target"]
    store.inserts.clear()
    run_reads._seen.clear()
    FALLBACKS.clear()
    await _record(_bot(), _noted(("team", 0, [])))  # its columns read: no fallback
    assert _recorded(store) == [("team", 0)] and FALLBACKS == []


def test_a_model_row_records_only_the_label_columns_its_read_selected() -> None:
    selected = MemoryRow.model_validate(
        {**_MEMORY_ROW, "label_set_id": 41, "reach_removed": ["e1#0:everyone"]}
    )
    with request_work.collect_served() as served:
        read_receipts.note_row(selected)
        read_receipts.note_row(MemoryRow.model_validate(_MEMORY_ROW))
    assert served.label_sets == {("team~derived", 41)} and served.removals == {"e1#0"}
    # The row given no label columns falls back on what any row of its shadow carries.
    assert served.fallback_shadows == {"team~derived"} and served.fallback_targets == set()


def test_a_read_kept_apart_notes_its_rows_for_each_request_that_takes_them() -> None:
    """Fails when a note made inside `rows_apart` reaches the request the block runs
    under, or when a request that takes the block's notes (`note_rows`) misses one: a
    field of the run's record, a label of a labelled row, the mark that the request
    touched one or the mark that it read a mirror. That mark is made on the request the
    block runs under too, whose later reads turn private on it. A shared read runs under
    one request and answers others."""
    from server.core import audit_label

    row = {
        "org": "acme",
        "namespace": "team~derived",
        "memory_key": "k",
        "label_set_id": 41,
        "input_namespaces": [],
        "reach_removed": ["e1#0:everyone"],
    }
    ran, took = request_work.RequestWork(), request_work.RequestWork()
    with request_work.bind(ran), request_work.collect_served() as ran_served:
        with request_work.rows_apart() as kept:
            request_work.note_served_row(
                "team~derived", label_set_id=41, reach_removed=["e1#0:everyone"]
            )
            request_work.note_served("plain")
            request_work.note_served_aside("side~derived", label_set_id=None, reach_removed=None)
            request_work.note_served_item("mirror", "doc://1")
            request_work.note_served_item_set(9)
            request_work.note_admitted({"team~derived": [41]}, {"team~derived": ["e1"]})
            request_work.note_served_unknown()
            audit_label.note(row)
            assert request_work.mark_mirrored()
    assert (ran_served, ran.row_labels, ran.labelled_noted) == (Served(), {}, False)
    assert (ran.mirror_marked, kept.mirrored) == (True, True)
    # Every field of the record holds a note, so a take that leaves one out shows.
    assert all(getattr(kept.served, f.name) for f in dataclasses.fields(Served))
    with request_work.bind(took), request_work.collect_served() as took_served:
        request_work.note_admitted({"team~derived": [40]}, {})
        request_work.note_rows(kept)
    assert took_served == dataclasses.replace(kept.served, admitted={"team~derived": {40, 41}})
    assert took.row_labels == {("acme", "team", "k"): [audit_label.label_of(row)]}
    assert took.labelled_noted and took.mirror_marked


def test_a_platform_admission_seen_is_noted_for_the_call_too_and_one_held_is_not_seen() -> None:
    """Fails when an admission noted inside `platform_access_seen` is not noted for the
    call, so its `namespace.platform_access` audit row goes unwritten, or is not kept for
    another call of the same principal that takes the read's answer; or when one a
    `platform_access_held` block keeps for its own check is seen."""
    work = request_work.RequestWork()
    with request_work.bind(work), request_work.platform_access_seen() as seen:
        request_work.note_platform_access("acme", "team")
        with request_work.platform_access_held() as held:
            request_work.note_platform_access("acme", "built")
    assert (work.platform_access, seen, held) == (
        {("acme", "team")},
        {("acme", "team")},
        {("acme", "built")},
    )


_MEMORY_ROW: dict[str, Any] = {
    "memory_id": "m1",
    "org": "acme",
    "namespace": "team~derived",
    "agent": "a",
    "user_id": "-",
    "session_id": "-",
    "memory_key": "k",
    "memory_type": "semantic",
    "value": "v",
    "confidence": 1.0,
    "version": 1,
    "pinned": False,
    "created_at": datetime(2026, 1, 1),
    "expires_at": None,
}


async def test_a_history_page_notes_each_listed_versions_label_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg
    from server.memory.api.models_temporal import MemoryHistoryInput
    from server.memory.app import curation
    from server.memory.app.past_time import HistoryGuard
    from server.memory.app.search import pg_validation
    from server.memory.store import history

    def version(v: int, namespace: str, set_id: int, removed: list[str]) -> Any:
        row = {"memory_id": "m1", "version": v, "value": "v", "agent": "a", "confidence": 1.0}
        row |= {"source_trace": "", "source_class": "", "created_at": datetime(2026, 1, 2)}
        row |= {"namespace": namespace, "label_set_id": set_id, "reach_removed": removed}
        return history.HistoryVersion.from_row(row)

    async def listed(*_: Any, **__: Any) -> list[Any]:
        return [version(2, "team~derived", 41, []), version(1, "team", 0, ["e1#4:everyone"])]

    async def no_guard(*_: Any) -> HistoryGuard:
        return HistoryGuard("k", frozenset(), {}, frozenset())

    async def nothing(*_: Any, **__: Any) -> Any:
        return None

    import server.memory.store as memory_repo

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(pg_validation, "admit", nothing)
    monkeypatch.setattr(memory_repo, "list_history", listed)
    monkeypatch.setattr(curation, "history_guard", no_guard)
    monkeypatch.setattr(curation, "_audit_high_history", nothing)
    with request_work.collect_served() as served:
        await curation.handle_memory_history(
            MemoryHistoryInput(org=ORG, namespace="team", agent="a", memory_key="k")
        )
    assert served.label_sets == {("team~derived", 41)} and served.removals == {"e1#4"}
    assert served.fallback_shadows == set() and served.fallback_targets == set()


async def test_a_timeline_notes_each_served_rows_label_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_temporal import MemoryTimelineInput
    from server.memory.app import curation

    async def rows(**_: Any) -> list[dict[str, Any]]:
        base = {
            "memory_type": "semantic",
            "content_excerpt": "x",
            "created_at": datetime(2026, 1, 1),
        }
        return [
            {
                **base,
                "memory_key": "k1",
                "namespace": "team~derived",
                "label_set_id": 41,
                "reach_removed": [],
                "total_matching": 2,
            },
            {
                **base,
                "memory_key": "k2",
                "namespace": "team",
                "label_set_id": 0,
                "reach_removed": ["e1#4:everyone"],
                "total_matching": 2,
            },
        ]

    async def no_trust(*_: Any) -> None:
        return None

    monkeypatch.setattr(curation, "fetch_timeline", rows)
    monkeypatch.setattr(curation, "apply_head_trust", no_trust)
    with request_work.collect_served() as served:
        await curation.handle_memory_timeline(
            MemoryTimelineInput(org=ORG, namespace="team", agent="a", tags=["ops"])
        )
    assert served.label_sets == {("team~derived", 41)} and served.removals == {"e1#4"}
    assert served.namespaces == {"team"} and served.fallback_targets == set()


async def test_a_writer_identity_and_session_key_add_no_statement_to_a_chain_read(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The keys beside the run join its first level's statement: the chain read sends as
    many statements with them as without, and answers their item entries, each read time
    in naive UTC as the other rows' times are, and item markers, while their incomplete
    markers leave the run complete."""
    monkeypatch.setattr(run_reads, "naive_utc_now_ms", lambda: datetime(2026, 1, 3))
    store.begin = [{"family": "ana@example.com", "first_read_at": datetime(2026, 1, 1)}]
    store.levels["run:r1"] = [
        {"run_key": "run:r1", "kind": "read", "namespace": "a", "incarnation": 0, "audience": ""}
    ]
    await run_reads.reads_of(ORG, "run:r1")
    alone = len(store.reads)
    store.reads.clear()
    store.params.clear()
    # Postgres answers an aware time, ClickHouse a naive one.
    read_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    store.levels["wid:tok:jti-2"] = [
        {
            "run_key": "wid:tok:jti-2",
            "kind": "item",
            "namespace": "acl-" + "ab" * 12,
            "incarnation": 0,
            "audience": "",
            "item": "https://docs.example.com/plan",
            "reader_person": "ana@example.com",
            "delegator": "",
            "last_at": read_at,
        }
    ]
    store.marked = [
        {"run_key": "wid:tok:jti-2", "kind": "item_incomplete"},
        {"run_key": "run:s-1", "kind": "incomplete"},
    ]
    got = await run_reads.reads_of(ORG, "run:r1", extra_keys=("run:s-1", "wid:tok:jti-2", ""))
    assert len(store.reads) == alone == 3
    assert got.chain == ("run:r1",)
    (item,) = got.items
    assert (item.item.source_uri, item.key, item.read_at) == (
        "https://docs.example.com/plan",
        "wid:tok:jti-2",
        datetime(2026, 1, 2, 3, 4, 5),
    )
    assert got.items_lost == {"wid:tok:jti-2"} and not got.incomplete
    # Both reads bind the start of the writer identity window, each by its own clock read.
    level, marker = (p for sql, p in store.params if "DISTINCT" in sql or "GROUP BY" in sql)
    assert level["since"] == marker["since"]
    store.marked.append({"run_key": "run:r1", "kind": "incomplete"})
    assert (await run_reads.reads_of(ORG, "run:r1", extra_keys=("run:s-1",))).incomplete


def _parent(key: str, parent: str) -> dict[str, Any]:
    return {"run_key": key, "kind": "parent", "namespace": parent, "incarnation": 0, "audience": ""}


@pytest.mark.parametrize(
    ("levels", "chain"),
    [
        ({"run:r2": "run:s-1"}, ("run:r2", "run:s-1")),
        ({"run:r2": "run:r1", "run:r1": "run:s-1"}, ("run:r2", "run:r1", "run:s-1")),
    ],
)
async def test_a_run_that_continues_the_session_run_is_held_by_its_incomplete_marker(
    store: _CH, levels: dict[str, str], chain: tuple[str, ...]
) -> None:
    """A `parent` row that names the MCP session's run, at any depth, makes it a run of
    the chain, read once with the first level: its incomplete marker marks the run, as it
    does without the session run among the extra keys."""
    for key, parent in levels.items():
        store.levels[key] = [_parent(key, parent)]
    store.marked = [{"run_key": "run:s-1", "kind": "incomplete"}]
    got = await run_reads.reads_of(ORG, "run:r2", extra_keys=("run:s-1", "wid:tok:jti-2"))
    assert got.chain == chain and got.incomplete
    # The begin row, one statement a level read, and the markers.
    assert len(store.reads) == len(levels) + 2
    marker_keys = next(p["keys"] for sql, p in store.params if "DISTINCT" in sql)
    assert marker_keys == [*chain, "wid:tok:jti-2"]


async def test_a_session_runs_reads_join_the_entries_but_record_only_as_a_run_of_the_chain(
    store: _CH,
) -> None:
    """The MCP session's run, read beside the run, adds its namespaces to the entries but
    leaves the run unrecorded; a run whose chain continues the session run is recorded by
    its reads."""
    store.levels["run:s-1"] = [
        {"run_key": "run:s-1", "kind": "read", "namespace": "a", "incarnation": 0, "audience": ""}
    ]
    got = await run_reads.reads_of(ORG, "run:r1", extra_keys=("run:s-1",))
    assert got.entries == frozenset({"a#0"}) and not got.recorded
    store.levels["run:r1"] = [_parent("run:r1", "run:s-1")]
    got = await run_reads.reads_of(ORG, "run:r1", extra_keys=("run:s-1",))
    assert got.entries == frozenset({"a#0"}) and got.recorded


async def test_each_mirror_read_is_answered_with_the_run_that_read_it(store: _CH) -> None:
    """A read row of a mirror, the session run's included, is kept with its run key and
    its first read, in naive UTC under either authority, so a write tells a run that read
    a mirror without recording an item of it, or when a read may have recorded none; a
    read row of any other namespace is not."""
    mirror = "acl-" + "ab" * 12
    first = datetime(2026, 1, 2, 3, 4, 5)
    for key, names in (("run:r1", (mirror, "team")), ("run:s-1", (mirror,))):
        store.levels[key] = [
            {
                "run_key": key,
                "kind": "read",
                "namespace": ns,
                "incarnation": 0,
                "audience": "",
                "first_at": first.replace(tzinfo=UTC) if key == "run:s-1" else first,
            }
            for ns in names
        ]
    got = await run_reads.reads_of(ORG, "run:r1", extra_keys=("run:s-1",))
    assert got.mirror_reads == frozenset(
        {MirrorRead("run:r1", mirror, first), MirrorRead("run:s-1", mirror, first)}
    )


def _level_rows(kind: str, n: int) -> list[dict[str, Any]]:
    return [
        {
            "run_key": "run:r1",
            "kind": kind,
            "namespace": f"ns{i}",
            "incarnation": 0,
            "audience": "",
            "item": f"https://docs.example.com/{i}" if kind == "item" else "",
            "reader_person": "",
            "delegator": "",
            "last_at": datetime(2026, 1, 2),
        }
        for i in range(n)
    ]


async def test_item_entries_and_namespace_rows_are_bounded_apart(store: _CH) -> None:
    """Item entries past the bound mark the items truncated and leave the namespaces whole,
    so a write's label is not refused for item reads; namespace rows past it mark the
    record truncated."""
    store.levels["run:r1"] = _level_rows("item", READS_MAX + 1) + _level_rows("read", 1)
    got = await run_reads.reads_of(ORG, "run:r1")
    assert got.items_truncated and not got.truncated
    assert len(got.items) == READS_MAX and got.entries == frozenset({"ns0#0"})
    store.levels["run:r1"] = _level_rows("read", READS_MAX + 1) + _level_rows("item", 1)
    got = await run_reads.reads_of(ORG, "run:r1")
    assert got.truncated and not got.items_truncated and len(got.items) == 1


async def test_a_truncated_level_still_collects_its_parents_items_and_markers(store: _CH) -> None:
    store.levels["run:r1"] = [
        _parent("run:r1", "run:r2"),
        *_level_rows("item", READS_MAX + 1),
    ]
    store.levels["run:r2"] = [
        {**row, "run_key": "run:r2"}
        for row in _level_rows("item_incomplete", 1) + _level_rows("item", 1)
    ]
    got = await run_reads.label_reads(ORG, "run:r1")
    assert got.items_truncated and not got.truncated
    assert len(got.items) == READS_MAX + 1 and got.items[-1].key == "run:r2"
    assert got.items_lost == {"run:r2"}
    assert len(store.reads) == 2


async def test_item_markers_are_bounded_with_the_item_entries(store: _CH) -> None:
    """A level bounds its item markers with its item entries, as both stores' statements
    do: a write's label read (no marker read of its own) finds the marker, and the
    namespace rows beside it stay whole."""
    marker = _level_rows("item_incomplete", 1)
    store.levels["run:r1"] = (
        marker + _level_rows("item", READS_MAX) + _level_rows("read", READS_MAX)
    )
    got = await run_reads.label_reads(ORG, "run:r1")
    assert got.items_lost == {"run:r1"} and got.items_truncated and not got.truncated
    assert len(got.items) == READS_MAX - 1 and len(got.entries) == READS_MAX
