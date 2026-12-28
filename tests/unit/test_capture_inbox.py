"""The capture inbox: `observe.record` answers at a Keeper entry and its row lands after the
answer (server/memory/store/capture_inbox.py, server/memory/app/capture_landing.py,
server/memory/workers/capture_sweep.py)."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.core import ch_params
from server.core.ch import sequential_reads_active
from server.core.errors import BackendUnavailableError, ValidationError
from server.core.log_every import LogEvery
from server.memory.api.models_observe import ObserveCrystallizeInput, ObserveRecordInput
from server.memory.app import blacklist_guard, capture_landing, fix_records
from server.memory.app import observe as observe_handlers
from server.memory.app.pipeline_state import WorkflowState
from server.memory.domain import protection, suite_gate
from server.memory.domain.observation_tags import (
    BLACKLISTED_TAG,
    CRYSTALLIZE_DONE_TAG,
    SELF_REFERENTIAL_TAG,
)
from server.memory.domain.review_policy import REVIEW_REQUIRED
from server.memory.store import capture_inbox, protection_gate, refusals, write_fence
from server.memory.store.capture_inbox import Entry
from server.memory.store.rows import FIRST_VERSION_DEFAULTS, MEMORY_PERSISTED_COLS
from server.memory.workers import capture_sweep
from server.observability import metrics_gauges
from server.settings import settings
from server.workers import leader
from tests.unit import clickhouse_local
from tests.unit.clock_fake import ManualClock

# Taken at import: tests/unit/conftest.py stubs `fix_records.session_steps` for each test.
_session_steps = fix_records.session_steps

_NOW = datetime(2026, 3, 2, 10, 0, 0, 123000)


def _inspected() -> list[Any]:
    from server.memory.domain import refusals as refusal_values

    return [refusal_values.inspect("a captured narrative")]


class _InboxCH:
    """Records inserts and statements; answers query_all and query_one from staged rows, and
    fails a read nothing was staged for."""

    def __init__(self, *, fail_insert: Exception | None = None) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []
        self.statements: list[tuple[str, dict[str, Any]]] = []
        self.rows: list[list[dict[str, Any]]] = []
        self.one: list[dict[str, Any] | None] = []
        self.fail_insert = fail_insert

    async def insert(self, table, rows, settings=None, **_kw):
        if self.fail_insert is not None:
            raise self.fail_insert
        self.inserts.append((table, rows, settings or {}))

    async def execute(self, sql, params=None, **_kw):
        self.statements.append((sql, params or {}))
        return 0

    async def query_all(self, sql, params=None, **_kw):
        self.statements.append((sql, params or {}))
        assert self.rows, f"no rows staged for {sql!r}"
        return self.rows.pop(0)

    async def query_one(self, sql, params=None, **_kw):
        self.statements.append((sql, params or {}))
        assert self.one, f"no row staged for {sql!r}"
        return self.one.pop(0)


def _row(**over: Any) -> dict[str, Any]:
    import server.memory.store as memory_repo

    fields = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "run_id": "-",
        "memory_key": "obs:s:1234abcd",
        "memory_type": "episodic",
        "value": '{"kind": "tool_use"}',
        "value_json": '{"kind": "tool_use"}',
        "confidence": 1.0,
        "source_trace": "observe.record",
        "actor": "person:p",
        "source_class": "observed",
        "version": 1798085133791249688,
        "valid_at": datetime(2026, 3, 1),
        "tags": ["observation", "tool_use"],
        "entities": ["a/b.py"],
        "content_sha256": "ab" * 32,
        **over,
    }
    return memory_repo.build_first_version_row(fields, now=_NOW, capture_origin="")


def _entry(row: dict[str, Any] | None = None, *, judged: bool = True, at: datetime = _NOW) -> Entry:
    row = row or _row()
    return Entry(capture_inbox.entry_key(row), at, judged, row)


def test_an_encoded_row_decodes_to_every_column_as_it_was() -> None:
    row = _row()
    back = capture_inbox.decode_row(capture_inbox.encode_row(row))
    assert back == row
    assert {k: type(v) for k, v in back.items()} == {k: type(v) for k, v in row.items()}


def test_an_entry_is_encoded_as_later_builds_read_it() -> None:
    """An entry outlives the build that wrote it: a timestamp is tagged `$time`, and a
    `value_json` that repeats `value` is left out."""
    row = _row(valid_at=datetime(2026, 3, 1, 9, 30, 0, 250000))
    encoded = json.loads(capture_inbox.encode_row(row))
    assert encoded["valid_at"] == {"$time": "2026-03-01T09:30:00.250000"}
    assert "value_json" not in encoded and encoded["value"] == '{"kind": "tool_use"}'


@pytest.mark.parametrize("value_json", ['{"kind": "tool_use"}', '{"kind": "other"}'])
def test_an_entry_holds_value_json_only_when_it_differs_from_value(value_json: str) -> None:
    row = _row(value_json=value_json)
    encoded = capture_inbox.encode_row(row)
    assert ("value_json" in json.loads(encoded)) == (value_json != row["value"])
    assert capture_inbox.decode_row(encoded) == row


def test_an_entry_lands_in_this_builds_columns() -> None:
    """A column the accepting build did not write takes its first-version default, and one
    this build does not know is left out: either row passes the insert's column check."""
    from server.memory.store.inserts import check_memory_rows

    row = _row(grounding="the edit")
    older = {k: v for k, v in row.items() if k != "grounding"}
    newer = {**row, "a_later_column": 1}
    assert capture_inbox.decode_row(capture_inbox.encode_row(older)) == {
        **row,
        "grounding": FIRST_VERSION_DEFAULTS["grounding"],
    }
    assert capture_inbox.decode_row(capture_inbox.encode_row(newer)) == row
    check_memory_rows([capture_inbox.decode_row(capture_inbox.encode_row(older))])


def test_every_column_but_those_each_build_writes_has_a_landing_default() -> None:
    """A later build that adds a loom.memory column gives it a first-version default, so it
    lands the entries older builds wrote (rolling-upgrades rule 976)."""
    assert [c for c in MEMORY_PERSISTED_COLS if c not in FIRST_VERSION_DEFAULTS] == [
        "org",
        "namespace",
        "agent",
        "user_id",
        "session_id",
        "memory_key",
        "memory_type",
        "value",
        "value_json",
        "confidence",
        "version",
        "created_at",
        "memory_id",
        "updated_at",
        "last_reinforced_at",
        "content_sha256",
        "actor",
        "source_class",
        "capture_origin",
        "capture_sha256",
    ]


def test_an_entry_is_keyed_by_its_rows_memory_id_and_version() -> None:
    row = _row()
    assert capture_inbox.entry_key(row) == f"{row['memory_id']}:{row['version']}"
    assert capture_inbox.entry_key(_row()) != capture_inbox.entry_key(row)


# --- observe.record ------------------------------------------------------------------------


@pytest.fixture
def record(monkeypatch: pytest.MonkeyPatch):
    scheduled: list[Entry] = []
    written: list[list[dict[str, Any]]] = []

    async def _no_pattern(**_: Any) -> None:
        return None

    async def _insert(rows, **_kw):
        written.append(list(rows))
        return len(rows)

    monkeypatch.setattr("server.memory.app.blacklist_guard.find_match", _no_pattern)
    monkeypatch.setattr(observe_handlers, "insert_memory_versions", _insert)
    monkeypatch.setattr(capture_landing, "schedule", scheduled.append)
    monkeypatch.setattr(observe_handlers.protection_gate, "judges", lambda: True)
    fleet: list[int] = []

    async def _fleet_at(migration: int) -> bool:
        fleet.append(migration)
        return True

    monkeypatch.setattr(capture_landing.instances, "fleet_at_cached", _fleet_at)

    async def _run(ch: _InboxCH, **fields: Any):
        monkeypatch.setattr(observe_handlers, "get_client", lambda: ch)
        body = {
            "org": "o",
            "namespace": "n",
            "agent": "a",
            "session_id": "s",
            "tool_name": "Edit",
            "tool_input": {"file_path": "a/b.py"},
            "tool_output": "ok",
            **fields,
        }
        return await observe_handlers.handle_observe_record(ObserveRecordInput(**body))

    _run.fleet = fleet  # type: ignore[attr-defined]
    _run.scheduled = scheduled  # type: ignore[attr-defined]
    _run.written = written  # type: ignore[attr-defined]
    return _run


@pytest.mark.asyncio
async def test_a_capture_answers_at_its_inbox_entry_and_lands_after(record) -> None:
    ch = _InboxCH()
    out = await record(ch)
    assert out.queued is True
    assert record.written == []
    [(table, [stored], settings)] = ch.inserts
    assert table == "loom.capture_inbox"
    assert settings == {"keeper_map_strict_mode": 0, "async_insert": 0}
    row = capture_inbox.decode_row(stored["row"])
    assert row["memory_key"] == out.memory_key
    assert row["memory_id"] == out.memory_id
    assert row["content_sha256"] == out.content_sha256
    assert row["tags"] == out.tags
    assert row["source_trace"] == "observe.record"
    assert row["source_class"] == "observed"
    assert stored["entry"] == capture_inbox.entry_key(row)
    assert {k: stored[k] for k in ("org", "namespace", "agent", "user_id", "session_id")} == {
        k: row[k] for k in ("org", "namespace", "agent", "user_id", "session_id")
    }
    # Whether the protection rule judged the accepting call (`record` says it did).
    assert stored["judged"] is True
    [entry] = record.scheduled
    assert entry.row == row and entry.key == stored["entry"]
    assert record.fleet == [capture_inbox.MIGRATION]


@pytest.mark.asyncio
async def test_a_capture_is_written_before_the_answer_while_a_replica_lacks_the_inbox(
    record, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _behind(_migration: int) -> bool:
        return False

    monkeypatch.setattr(capture_landing.instances, "fleet_at_cached", _behind)
    ch = _InboxCH()
    out = await record(ch)
    assert out.queued is False
    assert ch.inserts == []
    assert len(record.written) == 1


@pytest.mark.asyncio
async def test_a_capture_the_inbox_refuses_is_written_before_the_answer(record) -> None:
    ch = _InboxCH(fail_insert=RuntimeError("KeeperMap limit exceeded"))
    out = await record(ch)
    assert out.queued is False
    [[row]] = record.written
    assert row["memory_key"] == out.memory_key
    assert record.scheduled == []


@pytest.mark.parametrize(("text", "queued"), [("a", True), ("確", False)], ids=["ascii", "cjk"])
@pytest.mark.asyncio
async def test_a_capture_whose_entry_would_be_over_8_kb_is_written_before_the_answer(
    record, text: str, queued: bool
) -> None:
    """Keeper holds every entry in memory. A character outside ASCII takes 7 bytes of an
    entry (`\\uXXXX` in `value`'s JSON, its backslash escaped again in the entry), so a long
    capture of such text is written now, and one as long in ASCII is queued."""
    ch = _InboxCH()
    out = await record(
        ch, tool_input={"command": text * 800}, tool_output=text * 800, error=text * 600
    )
    assert out.queued is queued
    assert (len(ch.inserts), len(record.written)) == ((1, 0) if queued else (0, 1))


@pytest.mark.asyncio
async def test_a_capture_into_the_shared_scope_is_written_before_the_answer(record) -> None:
    ch = _InboxCH()
    out = await record(ch, session_id="-", user_id="-")
    assert out.queued is False
    assert ch.inserts == []
    [[row]] = record.written
    assert (row["user_id"], row["session_id"]) == ("-", "-")


@pytest.mark.asyncio
async def test_a_capture_under_the_postgres_authority_is_written_before_the_answer(
    record, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(capture_landing.pg, "enabled", lambda: True)
    ch = _InboxCH()
    out = await record(ch)
    assert out.queued is False
    assert ch.inserts == []
    assert len(record.written) == 1


# --- landing -------------------------------------------------------------------------------


class _Writes(list[dict[str, Any]]):
    """The landing's writes, the ids of each write it tried (`tried`), the drops it counted,
    the substrings blacklist patterns match (`blocked`) and the hits it counted."""

    def __init__(self) -> None:
        super().__init__()
        self.tried: list[list[str]] = []
        self.drops: list[tuple[str, str]] = []
        self.blocked: set[str] = set()
        self.hits: list[str] = []


@pytest.fixture
def landing(monkeypatch: pytest.MonkeyPatch):
    """Fakes the checked insert: records each write's rows, the acceptance its refusal check
    runs under and whether the protection rule is exempted; `fail` maps a memory id to the
    error its write raises."""
    writes = _Writes()
    deleted: list[list[str]] = []
    fail: dict[str, Exception] = {}

    async def _insert(rows, **_kw):
        writes.tried.append([r["memory_id"] for r in rows])
        failing = [fail[r["memory_id"]] for r in rows if r["memory_id"] in fail]
        if failing:
            raise failing[0]
        writes.append(
            {
                "ids": [r["memory_id"] for r in rows],
                "accepted": refusals._accepted_at.get(),
                "exempt": protection.exempt_now(),
                "own_call": protection_gate.own_call(),
            }
        )
        return len(rows)

    async def _delete(entries, **_kw):
        deleted.append(list(entries))

    def _drop(*, stage: str, reason: str, n: int = 1) -> None:
        writes.drops.extend([(stage, reason)] * n)

    async def _find_match(*, org: str, namespace: str, value: str, policy: Any = None):
        if not any(pattern in value for pattern in writes.blocked):
            return None
        return blacklist_guard.BlacklistPattern(
            pattern_id="p",
            org=org,
            namespace=namespace,
            pattern=value,
            pattern_type="substring",
            scope="namespace",
            reason="a secret",
        )

    async def _note_hit(pattern_id: str) -> None:
        writes.hits.append(pattern_id)

    monkeypatch.setattr(blacklist_guard, "find_match", _find_match)
    monkeypatch.setattr(blacklist_guard, "note_hit", _note_hit)
    monkeypatch.setattr(capture_landing, "insert_memory_versions", _insert)
    monkeypatch.setattr(capture_inbox, "delete", _delete)
    monkeypatch.setattr(capture_landing.metrics, "record_memory_drop", _drop)
    # Every landing here runs in a person's own call, as `observe.crystallize`'s may.
    monkeypatch.setattr(protection_gate, "_own_call", lambda: True)
    return writes, deleted, fail


@pytest.mark.asyncio
async def test_a_landed_entry_is_deleted_and_its_write_checks_erasures_since_it(landing) -> None:
    writes, deleted, _ = landing
    entry = _entry(judged=True)
    out = await capture_landing.land([entry], ch=_InboxCH())
    assert (out.landed, out.refused, out.left) == (1, 0, 0)
    # Judged as the agent's call that accepted it, in a person's own call too.
    assert writes == [
        {"ids": [entry.row["memory_id"]], "accepted": _NOW, "exempt": False, "own_call": False}
    ]
    assert deleted == [[entry.key]]
    assert protection_gate.own_call() is True


@pytest.mark.asyncio
async def test_a_capture_no_rule_judged_lands_exempt_from_protection(landing) -> None:
    writes, _, _ = landing
    await capture_landing.land([_entry(judged=False)], ch=_InboxCH())
    assert writes[0]["exempt"] is True
    assert protection.exempt_now() is False


@pytest.mark.asyncio
async def test_entries_land_sixteen_rows_of_one_judgment_a_write(landing) -> None:
    writes, deleted, _ = landing
    entries = [_entry(judged=i % 2 == 0) for i in range(40)]
    out = await capture_landing.land(entries, ch=_InboxCH())
    assert out.landed == 40
    assert sorted(len(w["ids"]) for w in writes) == [4, 4, 16, 16]
    judged = {e.row["memory_id"]: e.judged for e in entries}
    for w in writes:
        assert {not judged[i] for i in w["ids"]} == {w["exempt"]}
    assert sorted(e for batch in deleted for e in batch) == sorted(e.key for e in entries)


@pytest.mark.parametrize(
    "error",
    [
        ValidationError("The value is refused by a previous deletion", reason="forgotten"),
        protection.MemoryProtectedError(
            "obs:s:1", "pin", "text", memory_id="00000000-0000-0000-0000-000000000001", version=1
        ),
    ],
    ids=["forgotten", "protected"],
)
@pytest.mark.asyncio
async def test_a_landing_refused_for_good_deletes_the_entry(landing, error) -> None:
    writes, deleted, fail = landing
    entry = _entry()
    fail[entry.row["memory_id"]] = error
    out = await capture_landing.land([entry], ch=_InboxCH())
    assert (out.landed, out.refused, out.left) == (0, 1, 0)
    assert deleted == [[entry.key]]
    assert writes.drops == [("capture_landing", "refused")]


async def _fleet_at(_migration: int) -> bool:
    """Every running build reads the capture inbox."""
    return True


@pytest.mark.parametrize(
    ("error", "may_pass"),
    [
        (refusals.ErasureUnfinished("an erasure runs"), True),
        (BackendUnavailableError("down"), True),
        (ConnectionResetError("reset"), True),
        (RuntimeError("a bug of our own"), False),
    ],
    ids=["erasure", "backend", "socket", "bug"],
)
@pytest.mark.asyncio
async def test_a_landing_not_refused_for_good_leaves_the_entry(
    landing, monkeypatch: pytest.MonkeyPatch, error: Exception, may_pass: bool
) -> None:
    """The entry stays for a later landing. An error that may pass stops its org in this
    landing; one that may be the row's own does not: one bad entry, which every sweep pass
    reads again, would stop it for good. An org left behind an erasure is named apart: the
    sweep's age leaves it out. Queueing is held only where the capture was accepted."""
    _, deleted, fail = landing
    monkeypatch.setattr(capture_landing.instances, "fleet_at_cached", _fleet_at)
    entry = _entry()
    fail[entry.row["memory_id"]] = error
    out = await capture_landing.land([entry], ch=_InboxCH())
    assert (out.landed, out.refused, out.left, out.waiting) == (0, 0, 1, int(may_pass))
    assert out.stopped == ({entry.org} if may_pass else set())
    waits = isinstance(error, refusals.ErasureUnfinished)
    assert out.erasing == ({entry.org} if waits else set())
    assert deleted == []
    assert landing[0].drops == []
    assert await capture_landing.may_queue(_row()) is True


@pytest.mark.asyncio
async def test_one_refused_row_leaves_the_others_of_its_write_to_land(landing) -> None:
    writes, deleted, fail = landing
    entries = [_entry(at=_NOW + timedelta(seconds=i)) for i in range(3)]
    fail[entries[1].row["memory_id"]] = ValidationError("refused", reason="forgotten")
    out = await capture_landing.land(entries, ch=_InboxCH())
    assert (out.landed, out.refused, out.left) == (2, 1, 0)
    # Each row then lands alone, checked against erasures since its own acceptance.
    assert [(w["ids"], w["accepted"]) for w in writes] == [
        ([entries[0].row["memory_id"]], entries[0].accepted_at),
        ([entries[2].row["memory_id"]], entries[2].accepted_at),
    ]
    assert sorted(e for batch in deleted for e in batch) == sorted(e.key for e in entries)


@pytest.mark.asyncio
async def test_an_org_with_a_row_left_stops_its_other_entries_and_no_other_orgs(landing) -> None:
    writes, deleted, fail = landing
    held = [
        _entry(_row(org="busy", namespace="n" if i < 16 else "m"), at=_NOW + timedelta(seconds=i))
        for i in range(20)
    ]
    others = [_entry(_row(org="calm"), at=_NOW + timedelta(seconds=i)) for i in range(3)]
    fail[held[0].row["memory_id"]] = refusals.ErasureUnfinished("an erasure runs")
    out = await capture_landing.land(held + others, ch=_InboxCH())
    # The failed write of 16 is left whole, not tried row by row, and the org's other 4, of
    # another namespace, wait for a later pass; the other org's write is its own.
    assert (out.landed, out.refused, out.left) == (3, 0, 20)
    assert writes.tried == [
        [e.row["memory_id"] for e in held[:16]],
        [e.row["memory_id"] for e in others],
    ]
    assert [w["ids"] for w in writes] == [[e.row["memory_id"] for e in others]]
    assert deleted == [[e.key for e in others]]


@pytest.mark.asyncio
async def test_every_groups_first_write_goes_before_any_groups_second(landing) -> None:
    """Every group's first write goes before any group's second, so one org's backlog does
    not hold back another org's oldest entry."""
    writes, _, _ = landing
    busy = [_entry(_row(org="busy"), at=_NOW + timedelta(seconds=i)) for i in range(20)]
    calm = _entry(_row(org="calm"), at=_NOW + timedelta(seconds=1))
    out = await capture_landing.land([busy[0], calm, *busy[1:]], ch=_InboxCH())
    assert out.landed == 21
    assert writes.tried == [
        [e.row["memory_id"] for e in busy[:16]],
        [calm.row["memory_id"]],
        [e.row["memory_id"] for e in busy[16:]],
    ]


@pytest.mark.asyncio
async def test_a_row_failing_on_its_own_leaves_the_others_of_its_write_to_land(
    landing, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An error with no status may be one row's: the write is tried row by row, the others
    land, and the row is left alone, logged by its key, stopping no other entry of its org."""
    _, deleted, fail = landing
    monkeypatch.setattr(capture_landing, "_LEFT", LogEvery(60.0))
    entries = [_entry(_row(org="busy"), at=_NOW + timedelta(seconds=i)) for i in range(20)]
    bad = entries[0]
    fail[bad.row["memory_id"]] = RuntimeError("a row ClickHouse cannot take")
    with caplog.at_level(logging.WARNING, logger=capture_landing.__name__):
        out = await capture_landing.land(entries, ch=_InboxCH())
    assert (out.landed, out.refused, out.left) == (19, 0, 1)
    assert f"entries ['{bad.key}']: a row ClickHouse cannot take" in caplog.text
    assert sorted(k for batch in deleted for k in batch) == sorted(e.key for e in entries[1:])
    assert out.stopped == set() and out.waiting == 0


@pytest.mark.asyncio
async def test_rows_tried_one_by_one_are_left_each_with_its_own_error(
    landing, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A row waiting for an erasure beside one failing by a bug: each line names its own
    row and error, so a delete by key (the runbook's step 4) reaches only the stuck one."""
    _, _, fail = landing
    monkeypatch.setattr(capture_landing, "_LEFT", LogEvery(0.0))
    refused, waiting, stuck = (_entry(at=_NOW + timedelta(seconds=i)) for i in range(3))
    fail[refused.row["memory_id"]] = ValidationError("refused", reason="forgotten")
    fail[waiting.row["memory_id"]] = refusals.ErasureUnfinished("an erasure runs")
    fail[stuck.row["memory_id"]] = RuntimeError("a bug")
    with caplog.at_level(logging.WARNING, logger=capture_landing.__name__):
        out = await capture_landing.land([refused, waiting, stuck], ch=_InboxCH())
    assert (out.landed, out.refused, out.left) == (0, 1, 2)
    assert f"entries ['{waiting.key}']: an erasure runs" in caplog.text
    assert f"entries ['{stuck.key}']: a bug" in caplog.text
    assert out.erasing == out.failing == {waiting.org}
    assert out.waiting == 1


@pytest.mark.asyncio
async def test_rows_that_all_fail_on_their_own_stop_nothing(landing) -> None:
    """A later landing meets a row's own error again: stopping the org at each sweep pass
    would leave its other entries untried for as long as such rows stay."""
    writes, _, fail = landing
    bad = [_entry(_row(org="busy"), at=_NOW + timedelta(seconds=i)) for i in range(2)]
    other = _entry(_row(org="busy", namespace="n2"), at=_NOW + timedelta(seconds=2))
    for entry in bad:
        fail[entry.row["memory_id"]] = RuntimeError("a row ClickHouse cannot take")
    out = await capture_landing.land([*bad, other], ch=_InboxCH())
    assert (out.landed, out.refused, out.left, out.waiting) == (1, 0, 2, 0)
    assert out.stopped == set()
    ids = [e.row["memory_id"] for e in bad]
    assert writes.tried == [ids, *([i] for i in ids), [other.row["memory_id"]]]


@pytest.mark.asyncio
async def test_a_write_failed_by_a_passing_state_of_clickhouse_is_not_tried_row_by_row(
    landing,
) -> None:
    """A state of ClickHouse's own that clears by itself carries no status but is no row's:
    the write is left whole, and the org stopped."""
    writes, deleted, fail = landing
    held = [_entry(_row(org="busy"), at=_NOW + timedelta(seconds=i)) for i in range(16)]
    fail[held[0].row["memory_id"]] = DatabaseError(
        "Code: 252. DB::Exception: Too many parts (3000). Merges are processing significantly "
        "slower than inserts. (TOO_MANY_PARTS)"
    )
    out = await capture_landing.land(held, ch=_InboxCH())
    assert (out.landed, out.refused, out.left) == (0, 0, 16)
    assert writes.tried == [[e.row["memory_id"] for e in held]]
    assert deleted == []
    assert out.stopped == {"busy"} and out.waiting == 16


def _observed(
    narrative: str, *tags: str, paths: tuple[str, ...] = (), tool: str = "Bash", **ids: str
) -> dict[str, Any]:
    """A row as `observe.record` stores one, its value encoded by `json.dumps`."""
    value = {"kind": "tool_use", "tool_name": tool, "narrative": narrative}
    serialized = json.dumps({**value, "file_paths": list(paths), **ids})
    return _row(
        value=serialized,
        value_json=serialized,
        tags=["observation", "tool_use", *tags],
        entities=list(paths),
    )


@pytest.mark.asyncio
async def test_a_pattern_added_while_captures_waited_drops_the_rows_it_matches(landing) -> None:
    """A row a pattern added while it waited matches is dropped as a refused one, its hit
    counted once, and the write's other rows land as they were. It is matched on the
    narrative as its request matched it: not on the stored JSON, whose escapes the pattern
    would miss and whose keys it could match."""
    writes, deleted, _ = landing
    narratives = ["step 0", 'export contraseña="hunter2"', "step 2"]
    entries = [
        _entry(
            _observed(text, paths=("src/config.py",), tool_use_id="toolu_01"),
            at=_NOW + timedelta(seconds=i),
        )
        for i, text in enumerate(narratives)
    ]
    before = [dict(e.row) for e in entries]
    writes.blocked.update({'contraseña="hunter2"', "file_paths"})
    out = await capture_landing.land(entries, ch=_InboxCH())
    assert (out.landed, out.refused, out.left) == (2, 1, 0)
    assert [w["ids"] for w in writes] == [
        [entries[0].row["memory_id"]],
        [entries[2].row["memory_id"]],
    ]
    assert writes.hits == ["p"] and writes.drops == [("capture_landing", "blacklisted")]
    assert sorted(e for batch in deleted for e in batch) == sorted(e.key for e in entries)
    assert [e.row for e in entries] == before


@pytest.mark.parametrize(
    ("blocked", "dropped"),
    [("tool=mcp__loom", False), ("toolu_01", True)],
    ids=["step_text", "call_id"],
)
@pytest.mark.asyncio
async def test_a_self_referential_step_is_matched_on_its_call_ids_alone(
    landing, blocked: str, dropped: bool
) -> None:
    """Its request matched only the ids it stores: the step text is the tool's name."""
    writes, _, _ = landing
    row = _observed(
        "[tool_use] tool=mcp__loom__memory_set",
        SELF_REFERENTIAL_TAG,
        CRYSTALLIZE_DONE_TAG,
        tool="mcp__loom__memory_set",
        tool_use_id="toolu_01",
    )
    writes.blocked.add(blocked)
    out = await capture_landing.land([_entry(row)], ch=_InboxCH())
    assert (out.landed, out.refused) == ((0, 1) if dropped else (1, 0))
    assert writes.hits == (["p"] if dropped else [])
    assert writes.drops == ([("capture_landing", "blacklisted")] if dropped else [])


@pytest.mark.asyncio
async def test_a_step_stored_blacklisted_lands_as_it_was(landing) -> None:
    """Its request kept no content to match: a pattern on its step text counts no hit."""
    writes, _, _ = landing
    row = _observed("[tool_use] tool=Bash", BLACKLISTED_TAG, CRYSTALLIZE_DONE_TAG)
    before = dict(row)
    writes.blocked.add("tool=Bash")
    out = await capture_landing.land([_entry(row)], ch=_InboxCH())
    assert (out.landed, out.refused) == (1, 0)
    assert row == before and writes.hits == []


@pytest.mark.asyncio
async def test_a_step_with_no_content_is_matched_on_its_step_text(landing) -> None:
    """A call with no input, output or error stores the step alone, unmarked: its request
    matched that text, and so does its landing."""
    writes, _, _ = landing
    row = _observed("[tool_use] tool=Bash", paths=("a/b.py",))
    writes.blocked.add("tool=Bash")
    out = await capture_landing.land([_entry(row)], ch=_InboxCH())
    assert (out.landed, out.refused) == (0, 1)
    assert writes.hits == ["p"] and writes.drops == [("capture_landing", "blacklisted")]


@pytest.mark.asyncio
async def test_a_callers_skip_tag_keeps_no_step_from_the_patterns(landing) -> None:
    """Whether a step kept its content is read from its narrative, not from its tags, which
    a caller may send too."""
    writes, _, _ = landing
    row = _observed('export contraseña="hunter2"', BLACKLISTED_TAG)
    writes.blocked.add('contraseña="hunter2"')
    out = await capture_landing.land([_entry(row)], ch=_InboxCH())
    assert (out.landed, out.refused) == (0, 1)
    assert writes.hits == ["p"]


@pytest.mark.asyncio
async def test_a_blacklisted_entry_whose_delete_fails_counts_nothing(
    landing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entry stays and is refused again later; its drop and hit are counted then."""
    writes, _, _ = landing

    async def _down(*_a: Any, **_kw: Any) -> None:
        raise BackendUnavailableError("keeper down")

    monkeypatch.setattr(capture_inbox, "delete", _down)
    writes.blocked.add('contraseña="hunter2"')
    with pytest.raises(BackendUnavailableError):
        await capture_landing.land(
            [_entry(_observed('export contraseña="hunter2"'))], ch=_InboxCH()
        )
    assert writes.hits == [] and writes.drops == []


@pytest.mark.asyncio
async def test_patterns_not_read_leave_the_entry_and_stop_its_org(
    landing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The blacklist check fails closed: an entry whose patterns cannot be read is left, not
    landed unchecked."""
    writes, deleted, _ = landing

    async def _unread(**_kw: Any) -> None:
        raise BackendUnavailableError("blacklist patterns not loaded")

    monkeypatch.setattr(blacklist_guard, "find_match", _unread)
    row = {**_observed("step 0"), "org": "busy"}
    out = await capture_landing.land([_entry(row)], ch=_InboxCH())
    assert (out.landed, out.refused, out.left) == (0, 0, 1)
    assert writes.tried == [] and deleted == [] and writes.drops == []
    assert out.stopped == {"busy"} and out.waiting == 1


@pytest.mark.parametrize(
    ("error", "holds"),
    [
        (refusals.ErasureUnfinished("an erasure runs"), True),
        (BackendUnavailableError(suite_gate.SUITES_UNREAD), True),
        (RuntimeError("a bug on the org's path"), True),
        (ValidationError("refused", reason="forgotten"), False),
    ],
    ids=["erasure", "suites-unread", "bug", "refused"],
)
@pytest.mark.asyncio
async def test_an_org_whose_capture_was_left_writes_its_captures_before_the_answer(
    landing, monkeypatch: pytest.MonkeyPatch, error: Exception, holds: bool
) -> None:
    """What held a capture's landing after its answer most likely holds the org's next, a
    bug on the org's path too: its captures would wait in the inbox and fill it for every
    org. A row refused for good holds nothing."""
    _, _, fail = landing
    monkeypatch.setattr(capture_landing.instances, "fleet_at_cached", _fleet_at)
    monkeypatch.setattr(capture_landing, "_default_client", _InboxCH)
    busy = _entry(_row(org="busy"))
    fail[busy.row["memory_id"]] = error
    assert await capture_landing.may_queue(busy.row) is True
    await capture_landing._land_accepted(busy)
    assert await capture_landing.may_queue(_row(org="busy")) is not holds
    assert await capture_landing.may_queue(_row(org="calm")) is True


@pytest.mark.asyncio
async def test_a_left_landing_logs_its_org_and_entry_keys(
    landing, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An entry whose landing fails every time is found by the line and deleted by key
    (docs/operations/monitoring.md#captures-landing-behind)."""
    _, _, fail = landing
    monkeypatch.setattr(capture_landing, "_LEFT", LogEvery(60.0))
    stuck = _entry(_row(org="busy"))
    fail[stuck.row["memory_id"]] = RuntimeError("a bug")
    with caplog.at_level(logging.WARNING, logger=capture_landing.__name__):
        assert (await capture_landing.land([stuck], ch=_InboxCH())).left == 1
    assert "{'busy': 1}" in caplog.text
    assert f"of org busy, entries ['{stuck.key}']: a bug" in caplog.text


@pytest.mark.parametrize("sizes", [(2, 2, 1), (2, 2, 0)])
@pytest.mark.asyncio
async def test_a_sessions_landing_reads_on_until_a_short_read(
    landing, monkeypatch: pytest.MonkeyPatch, sizes: tuple[int, ...]
) -> None:
    """A session's entries past one read land too: a fix record reads the latest steps."""
    _, deleted, _ = landing
    pages = [
        [_entry(_row(memory_key=f"obs:s:{i}-{j}")) for j in range(n)] for i, n in enumerate(sizes)
    ]
    limits: list[int] = []

    async def _of_session(*, limit: int, **_scope: Any) -> list[Entry]:
        limits.append(limit)
        return pages[len(limits) - 1]

    monkeypatch.setattr(capture_landing, "_SESSION_ENTRIES", 2)
    monkeypatch.setattr(capture_inbox, "of_session", _of_session)
    await capture_landing.land_session(
        org="o", namespace="n", agent="a", user_id="u", session_id="s"
    )
    assert limits == [2, 2, 2]
    assert deleted == [[e.key for e in page] for page in pages if page]


@pytest.mark.asyncio
async def test_a_sessions_landing_stops_at_a_read_with_an_entry_left(
    landing, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, deleted, fail = landing
    first = [_entry(_row(memory_key=f"obs:s:{j}")) for j in range(2)]
    fail[first[0].row["memory_id"]] = refusals.ErasureUnfinished("an erasure runs")
    reads: list[int] = []

    async def _of_session(**_scope: Any) -> list[Entry]:
        reads.append(1)
        return first

    monkeypatch.setattr(capture_landing, "_SESSION_ENTRIES", 2)
    monkeypatch.setattr(capture_inbox, "of_session", _of_session)
    with pytest.raises(BackendUnavailableError):
        await capture_landing.land_session(
            org="o", namespace="n", agent="a", user_id="u", session_id="s"
        )
    assert reads == [1] and deleted == []


@pytest.mark.parametrize("both_bad", [False, True])
@pytest.mark.asyncio
async def test_an_entry_left_by_its_own_error_does_not_hold_its_session(
    landing, monkeypatch: pytest.MonkeyPatch, both_bad: bool
) -> None:
    """A retry fails such an entry the same way, so crystallize and fix records read the
    session without it; it stays in the inbox, and a read of nothing else ends the loop."""
    _, deleted, fail = landing
    bad, other = (_entry(_row(memory_key=f"obs:s:{j}")) for j in range(2))
    fail[bad.row["memory_id"]] = RuntimeError("a bug")
    if both_bad:
        fail[other.row["memory_id"]] = RuntimeError("another bug")
    # The second read is that of the entries the first left.
    pages = [[bad, other], [bad]]
    reads: list[int] = []

    async def _of_session(**_scope: Any) -> list[Entry]:
        reads.append(1)
        return pages[len(reads) - 1]

    monkeypatch.setattr(capture_landing, "_SESSION_ENTRIES", 2)
    monkeypatch.setattr(capture_inbox, "of_session", _of_session)
    await capture_landing.land_session(
        org="o", namespace="n", agent="a", user_id="u", session_id="s"
    )
    if both_bad:
        assert reads == [1] and deleted == []
    else:
        assert reads == [1, 1] and deleted == [[other.key]]


@pytest.mark.asyncio
async def test_a_writes_worth_of_entries_failing_on_their_own_does_not_hold_the_session(
    landing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """They stop nothing, whatever their number: the entry behind them lands, and the
    session goes ahead."""
    _, deleted, fail = landing
    entries = [_entry(_row(memory_key=f"obs:s:{j}")) for j in range(write_fence.ROWS_PER_WRITE + 1)]
    for entry in entries[:-1]:
        fail[entry.row["memory_id"]] = RuntimeError("a bug")

    async def _of_session(**_scope: Any) -> list[Entry]:
        return entries

    monkeypatch.setattr(capture_inbox, "of_session", _of_session)
    await capture_landing.land_session(
        org="o", namespace="n", agent="a", user_id="u", session_id="s"
    )
    assert deleted == [[entries[-1].key]]


def _writes_take(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Each write the landing makes, failed or not, takes `seconds` on a manual clock."""
    clock = ManualClock()
    insert = capture_landing.insert_memory_versions  # the `landing` fixture's fake

    async def _insert(rows, **kw):
        clock.advance(seconds)
        return await insert(rows, **kw)

    monkeypatch.setattr(capture_landing, "insert_memory_versions", _insert)
    monkeypatch.setattr(capture_landing, "time", SimpleNamespace(monotonic=clock.monotonic))


@pytest.mark.asyncio
async def test_a_landing_leaves_the_writes_due_past_its_deadline_untried(
    landing, monkeypatch: pytest.MonkeyPatch
) -> None:
    writes, deleted, _ = landing
    entries = [_entry(_row(namespace=f"n{i}")) for i in range(3)]
    _writes_take(monkeypatch, 5.0)
    out = await capture_landing.land(entries, ch=_InboxCH(), until=4.0)
    assert (out.landed, out.refused, out.left) == (1, 0, 2)
    assert [w["ids"] for w in writes] == [[entries[0].row["memory_id"]]]
    assert deleted == [[entries[0].key]]


@pytest.mark.asyncio
async def test_rows_tried_again_one_by_one_stop_at_the_deadline(
    landing, monkeypatch: pytest.MonkeyPatch
) -> None:
    writes, _, fail = landing
    entries = [_entry(at=_NOW + timedelta(seconds=i)) for i in range(3)]
    fail[entries[0].row["memory_id"]] = ValidationError("refused", reason="forgotten")
    _writes_take(monkeypatch, 2.0)
    out = await capture_landing.land(entries, ch=_InboxCH(), until=4.0)
    # The write of three is refused, the first row alone is refused for good, and the
    # deadline passes before the other two.
    assert (out.landed, out.refused, out.left) == (0, 1, 2)
    assert writes.tried == [[e.row["memory_id"] for e in entries], [entries[0].row["memory_id"]]]


@pytest.mark.asyncio
async def test_the_oldest_entries_land_first_whatever_their_orgs_names(
    landing, monkeypatch: pytest.MonkeyPatch
) -> None:
    writes, _, _ = landing
    older = _entry(_row(org="z-org"), at=_NOW)
    newer = _entry(_row(org="a-org"), at=_NOW + timedelta(seconds=1))
    _writes_take(monkeypatch, 5.0)
    out = await capture_landing.land([older, newer], ch=_InboxCH(), until=4.0)
    assert (out.landed, out.left) == (1, 1)
    assert [w["ids"] for w in writes] == [[older.row["memory_id"]]]


def test_only_a_4xx_other_than_a_timeout_or_rate_limit_is_refused_for_good() -> None:
    from server.core.errors import AuthInsufficientError, OverloadedError

    assert capture_landing.refused_for_good(ValidationError("x"))
    assert capture_landing.refused_for_good(AuthInsufficientError(REVIEW_REQUIRED))
    assert not capture_landing.refused_for_good(OverloadedError("busy"))
    assert not capture_landing.refused_for_good(BackendUnavailableError("down"))
    assert not capture_landing.refused_for_good(KeyError("bug"))
    assert capture_landing.refused_for_good(capture_landing._Blacklisted("p"))


@pytest.mark.asyncio
async def test_crystallize_lands_its_sessions_captures_before_it_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It reads with sequential consistency, the pending keys and their rows alike: another
    process may have landed the session's last row through another replica a moment
    before."""
    import server.memory.store as memory_repo

    landed: list[dict[str, str]] = []
    order: list[Any] = []

    async def _land_session(**scope: str) -> None:
        landed.append(scope)
        order.append("land")

    class _CH(_InboxCH):
        async def query_all(self, sql, params=None, **_kw):
            order.append(("read", sequential_reads_active()))
            return [{"memory_key": "obs:s:1234abcd"}]

    async def _get_many_by_keys(_identity, keys, **_kw):
        order.append(("fetch", sequential_reads_active()))
        return []

    monkeypatch.setattr(observe_handlers.capture_landing, "land_session", _land_session)
    monkeypatch.setattr(observe_handlers, "get_client", lambda: _CH())
    monkeypatch.setattr(memory_repo, "get_many_by_keys", _get_many_by_keys)
    monkeypatch.setattr(type(settings), "llm_disabled", lambda _self: False)
    out = await observe_handlers.handle_observe_crystallize(
        ObserveCrystallizeInput(org="o", namespace="n", agent="a", user_id="u", session_id="s")
    )
    assert out.enqueued == 0
    assert landed == [dict(org="o", namespace="n", agent="a", user_id="u", session_id="s")]
    assert order == ["land", ("read", True), ("fetch", True)]


@pytest.mark.asyncio
async def test_crystallize_answers_503_while_a_capture_of_its_session_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _waiting(**_scope: str) -> None:
        raise BackendUnavailableError("the session's captures could not land yet; retry")

    monkeypatch.setattr(observe_handlers.capture_landing, "land_session", _waiting)
    monkeypatch.setattr(observe_handlers, "get_client", lambda: _InboxCH())
    monkeypatch.setattr(type(settings), "llm_disabled", lambda _self: False)
    with pytest.raises(BackendUnavailableError):
        await observe_handlers.handle_observe_crystallize(
            ObserveCrystallizeInput(org="o", namespace="n", agent="a", session_id="s")
        )


@pytest.mark.parametrize("waiting", [False, True])
@pytest.mark.asyncio
async def test_a_fix_records_session_read_lands_its_captures_first(
    monkeypatch: pytest.MonkeyPatch, waiting: bool
) -> None:
    """The fix record's read of the session's tool observations, with sequential
    consistency; with a capture waiting on an error that may pass it raises, which writes no
    record (`fix_records.activity_of`)."""
    order: list[Any] = []

    async def _land_session(**scope: str) -> None:
        assert scope == dict(org="o", namespace="n", agent="a", user_id="u", session_id="s")
        order.append("land")
        if waiting:
            raise BackendUnavailableError("the session's captures could not land yet; retry")

    async def _listed(*_a: Any, **_kw: Any) -> list[Any]:
        order.append(("read", sequential_reads_active()))
        return []

    monkeypatch.setattr(fix_records.capture_landing, "land_session", _land_session)
    monkeypatch.setattr(fix_records.memory_repo, "list_by_namespace", _listed)
    state = WorkflowState(org="o", namespace="n", agent="a", user_id="u", session_id="s")
    if waiting:
        with pytest.raises(BackendUnavailableError):
            await _session_steps(state)
        assert order == ["land"]
    else:
        assert await _session_steps(state) == []
        assert order == ["land", ("read", True)]


# --- the refusal check of a landing --------------------------------------------------------


def _since(scope_type: str, value: str) -> dict[str, Any]:
    return {"units": -2, "erasure_type": scope_type, "erasure_value": value}


@pytest.mark.parametrize(
    ("scope_type", "value", "erased"),
    [
        ("user_id", "u", True),
        ("namespace", "n", True),
        ("namespace_list", '["m", "n"]', True),
        ("namespace_list", '["m"]', False),
        ("session", '{"namespace": "n", "session_id": "s"}', False),
        ("speaker", "{}", False),
    ],
)
def test_an_erasure_requested_since_the_acceptance_erases_the_captures_it_reaches(
    scope_type: str, value: str, erased: bool
) -> None:
    rows = [{"units": 12, "erasure_type": "", "erasure_value": ""}, _since(scope_type, value)]
    if erased:
        with pytest.raises(ValidationError) as caught:
            refusals._refuse_erased_since(rows, "n")
        assert caught.value.extra.get("reason") == "forgotten"
    else:
        refusals._refuse_erased_since(rows, "n")


def test_a_full_page_of_erasures_requested_since_the_acceptance_refuses() -> None:
    """The read stops at a page: an erasure past it goes unread, so a full one refuses."""
    page = [_since("namespace_list", '["m"]')] * (refusals._ERASURE_ROWS - 1)
    refusals._refuse_erased_since(page, "n")
    with pytest.raises(ValidationError):
        refusals._refuse_erased_since([*page, _since("namespace_list", '["m"]')], "n")


def test_the_intake_wait_reads_only_unfinished_erasures() -> None:
    # A finished user erasure of another user requested since the acceptance holds back
    # nothing: only units -1 rows are erasures still running.
    refusals._wait_for_erasures([_since("user_id", "other")], "n", "u", frozenset({"s"}))
    with pytest.raises(refusals.ErasureUnfinished):
        refusals._wait_for_erasures(
            [{"units": -1, "erasure_type": "user_id", "erasure_value": "other"}],
            "n",
            "u",
            frozenset({"s"}),
        )


@pytest.mark.asyncio
async def test_a_landing_reads_the_erasures_requested_since_its_acceptance() -> None:
    ch = _InboxCH()
    # Each call reads the refusal sizes and erasures, then the candidates: none of either.
    ch.rows = [[], [], [], []]
    key = ("o", "n", "u")
    await refusals._matches_clickhouse(ch, key, _inspected(), sessions=frozenset({"s"}))
    plain_sql, _ = ch.statements[0]
    assert "toInt64(-2)" not in plain_sql
    ch.statements.clear()
    with refusals.landing_captures(_NOW):
        await refusals._matches_clickhouse(ch, key, _inspected(), sessions=frozenset({"s"}))
    sql, params = ch.statements[0]
    assert sql.startswith(plain_sql)
    assert "toInt64(-2)" in sql and "requested_at > {accepted:DateTime64(3)}" in sql
    # Another user's erasure never fills the page.
    assert "(scope_type != 'user_id' OR scope_value = {uid:String})" in sql
    assert params["uid"] == "u"
    # Five seconds of clock difference.
    assert params["accepted"] == datetime(2026, 3, 2, 9, 59, 55, 123000)


@pytest.mark.parametrize(
    ("after", "refused"),
    [(timedelta(seconds=5, milliseconds=-1), True), (timedelta(seconds=5), False)],
)
@pytest.mark.asyncio
async def test_a_landing_refuses_the_captures_the_erasure_step_deletes(
    after: timedelta, refused: bool
) -> None:
    """An erasure recorded at R refuses the landing of a capture accepted before R + 5 s,
    the entries its step deletes (`accepted_at < R + CAPTURE_SKEW_S`), and no later one."""
    from server.memory.domain.refusals import CAPTURE_SKEW_S

    requested = datetime(2026, 3, 2, 10, 0, 0)
    accepted = requested + after

    class _Erasures(_InboxCH):
        async def query_all(self, sql, params=None, **_kw):
            self.statements.append((sql, params or {}))
            # The policy read's comparison, `requested_at > {accepted:DateTime64(3)}`; no
            # other read binds `accepted`.
            if "accepted" in params and requested > params["accepted"]:
                return [{"units": -2, "erasure_type": "user_id", "erasure_value": "u"}]
            return []

    ch = _Erasures()
    with refusals.landing_captures(accepted):
        try:
            await refusals._matches_clickhouse(ch, ("o", "n", "u"), _inspected())
        except ValidationError:
            assert refused
        else:
            assert not refused
    assert "requested_at > {accepted:DateTime64(3)}" in ch.statements[0][0]
    assert all("accepted" not in params for _, params in ch.statements[1:])
    assert refused == (accepted < requested + timedelta(seconds=CAPTURE_SKEW_S))


@pytest.mark.asyncio
async def test_a_landing_is_refused_by_an_erasure_requested_since_even_while_it_runs() -> None:
    ch = _InboxCH()
    ch.rows = [
        [
            {"units": -1, "erasure_type": "namespace", "erasure_value": "n"},
            {"units": -2, "erasure_type": "namespace", "erasure_value": "n"},
        ]
    ]
    with refusals.landing_captures(_NOW), pytest.raises(ValidationError):
        await refusals._matches_clickhouse(ch, ("o", "n", "u"), _inspected())


@pytest.mark.asyncio
async def test_a_capture_whose_delete_fails_after_its_answer_is_left_for_the_sweep(
    landing, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The step after the answer logs the failed delete and raises nothing: the row landed,
    and the entry stays in the inbox, where the sweep lands the same row again."""
    writes, _, _ = landing

    async def _down(*_a: Any, **_kw: Any) -> None:
        raise BackendUnavailableError("keeper down")

    monkeypatch.setattr(capture_inbox, "delete", _down)
    monkeypatch.setattr(capture_landing, "_default_client", _InboxCH)
    entry = _entry()
    with caplog.at_level(logging.WARNING, logger=capture_landing.__name__):
        await capture_landing._land_accepted(entry)
    assert [w["ids"] for w in writes] == [[entry.row["memory_id"]]]
    assert "an inbox entry was not deleted" in caplog.text
    assert "keeper down" in caplog.text


# --- the sweep -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_sweep_lands_aged_entries_holds_refused_orgs_and_reports_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = _entry(_row(org="suspended"), at=_NOW - timedelta(minutes=6))
    kept = _entry(_row(org="o"), at=_NOW - timedelta(minutes=5))
    asked: list[tuple[datetime, int, int, list[str]]] = []
    landed: list[list[Entry]] = []
    gauge: list[tuple[int, float | None]] = []
    counted: list[list[str]] = []

    async def _aged(before, *, limit, per_org, skip=(), **_kw):
        # As the statement pages: oldest first, a skipped org's entries left out.
        asked.append((before, limit, per_org, list(skip)))
        return [e for e in (held, kept) if e.org not in skip][:limit]

    untils: list[float] = []

    async def _land(entries, *, until, **_kw):
        landed.append(list(entries))
        untils.append(until)
        return capture_landing.Landed(landed=len(entries))

    async def _depth(held_orgs=(), **_kw):
        # The held org's entry is counted, and its age left out.
        counted.append(list(held_orgs))
        return capture_inbox.Depth(1, 1, None)

    async def _refused():
        return ["suspended"]

    monkeypatch.setattr(capture_sweep, "naive_utc_now", lambda: _NOW)
    monkeypatch.setattr(capture_sweep, "time", SimpleNamespace(monotonic=lambda: 1000.0))
    monkeypatch.setattr(capture_sweep.pass_context, "time_left", lambda: 60.0)
    monkeypatch.setattr(capture_sweep.settings, "capture_sweep_grace_seconds", 30.0)
    # A page of one: the held org's older entry would fill it.
    monkeypatch.setattr(capture_sweep, "_PER_PASS", 1)
    monkeypatch.setattr(capture_inbox, "aged", _aged)
    monkeypatch.setattr(capture_inbox, "depth", _depth)
    monkeypatch.setattr(capture_landing, "land", _land)
    monkeypatch.setattr(capture_sweep.org_registry, "work_refused", _refused)
    monkeypatch.setattr(
        capture_sweep.metrics_gauges, "set_capture_inbox", lambda n, s: gauge.append((n, s))
    )
    counts = await capture_sweep.run_pass()
    assert asked == [(_NOW - timedelta(seconds=30), 1, capture_sweep._PER_ORG, ["suspended"])]
    assert landed == [[kept]]
    # It stops landing in time to count what is left before the pass's deadline.
    assert untils == [1000.0 + 60.0 - capture_sweep._COUNT_S]
    assert counted == [["suspended"]]
    assert counts == {
        "landed": 1,
        "refused": 0,
        "left": 0,
        "held": 1,
        "entries": 1,
        "behind_seconds": 0,
    }
    assert gauge == [(1, None)]


@pytest.mark.asyncio
async def test_the_sweep_leaves_out_of_the_age_the_orgs_whose_captures_wait_for_an_erasure(
    landing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An erasure may run for hours, and its scope's captures land once it finishes: the age
    leaves out their org, so the alert does not fire meanwhile. An org with a capture left
    by another error still counts, one waiting for an erasure beside it too."""
    _, _, fail = landing
    erasing = _entry(_row(org="erasing"), at=_NOW - timedelta(minutes=6))
    stuck = _entry(_row(org="mixed"), at=_NOW - timedelta(minutes=5))
    waiting = _entry(_row(org="mixed"), at=_NOW - timedelta(minutes=4))
    inbox = [erasing, stuck, waiting]
    fail[erasing.row["memory_id"]] = refusals.ErasureUnfinished("an erasure runs")
    fail[stuck.row["memory_id"]] = RuntimeError("a bug")
    fail[waiting.row["memory_id"]] = refusals.ErasureUnfinished("an erasure runs")
    counted: list[list[str]] = []

    async def _aged(*_a: Any, **_kw: Any) -> list[Entry]:
        return inbox

    async def _depth(held_orgs=(), **_kw):
        # As the statement counts: held orgs' entries apart, the oldest of the others.
        counted.append(list(held_orgs))
        rest = [e.accepted_at for e in inbox if e.org not in held_orgs]
        return capture_inbox.Depth(len(inbox), len(inbox) - len(rest), min(rest, default=None))

    async def _refused() -> list[str]:
        return []

    monkeypatch.setattr(capture_sweep, "naive_utc_now", lambda: _NOW)
    monkeypatch.setattr(capture_sweep.pass_context, "time_left", lambda: 60.0)
    monkeypatch.setattr(capture_landing, "_default_client", _InboxCH)
    monkeypatch.setattr(capture_inbox, "aged", _aged)
    monkeypatch.setattr(capture_inbox, "depth", _depth)
    monkeypatch.setattr(capture_sweep.org_registry, "work_refused", _refused)
    monkeypatch.setattr(capture_sweep.metrics_gauges, "set_capture_inbox", lambda n, s: None)
    counts = await capture_sweep.run_pass()
    assert counted == [["erasing"]]
    assert (counts["left"], counts["held"], counts["behind_seconds"]) == (3, 1, 300)


def test_the_inbox_age_counts_on_while_an_entry_waits_on_the_workers_lease_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no entry waiting the age stays 0. One waiting, under a second old too, counts on
    from the sweep's reading, so a sweep that stops fires the alert, until the reading is
    stale. A process that lost the lease reports nothing: its age, counted on, would hold
    the alert while the new holder's sweep reads the inbox."""
    now = [1000.0]
    lease = SimpleNamespace(fresh=lambda: True)
    monkeypatch.setattr(metrics_gauges.time, "time", lambda: now[0])
    monkeypatch.setattr(leader, "current", lambda: lease)
    monkeypatch.setattr(metrics_gauges, "_capture_inbox", [])

    def _read() -> tuple[list[float], list[int]]:
        ages = [o.value for o in metrics_gauges._capture_inbox_age(None)]
        return ages, [o.value for o in metrics_gauges._capture_inbox_entries(None)]

    metrics_gauges.set_capture_inbox(3, None)
    now[0] += 60.0
    assert _read() == ([0.0], [3])
    metrics_gauges.set_capture_inbox(3, 0.5)
    now[0] += 60.0
    assert _read() == ([60.5], [3])
    now[0] += metrics_gauges._LAG_FRESH_S
    assert _read() == ([], [])
    metrics_gauges.set_capture_inbox(3, 0.5)
    lease.fresh = lambda: False
    assert _read() == ([], [])


def test_a_process_with_no_workers_lease_reports_its_own_sweeps_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no lease at all (`leader.current()` is None) the readings are this process's
    own, as for the erasure saga gauges."""
    monkeypatch.setattr(metrics_gauges.time, "time", lambda: 1000.0)
    monkeypatch.setattr(leader, "current", lambda: None)
    monkeypatch.setattr(metrics_gauges, "_capture_inbox", [(2, 5.0, 990.0)])
    assert [o.value for o in metrics_gauges._capture_inbox_age(None)] == [15.0]
    assert [o.value for o in metrics_gauges._capture_inbox_entries(None)] == [2]


@pytest.mark.asyncio
async def test_the_sweep_takes_nothing_while_the_cell_gate_is_shut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _shut():
        return None

    async def _never(*_a, **_kw):  # pragma: no cover - the assertion is that it is not called
        raise AssertionError("a shut gate reads no entry")

    async def _depth(*_a, **_kw):
        return capture_inbox.Depth(0, 0, None)

    monkeypatch.setattr(capture_sweep.org_registry, "work_refused", _shut)
    monkeypatch.setattr(capture_inbox, "aged", _never)
    monkeypatch.setattr(capture_inbox, "depth", _depth)
    counts = await capture_sweep.run_pass()
    assert counts["landed"] == counts["entries"] == counts["behind_seconds"] == 0


# --- the store's statements ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_inbox_reads_and_deletes_by_its_own_statements() -> None:
    ch = _InboxCH()
    row = _row()
    ch.rows = [
        [
            {
                "entry": "e",
                "accepted_at": _NOW,
                "judged": 1,
                "row": capture_inbox.encode_row(row),
            }
        ],
        [],
    ]
    [got] = await capture_inbox.aged(_NOW, limit=10, per_org=5, skip=["held"], ch=ch)
    assert got == Entry("e", _NOW, True, row)
    assert (
        await capture_inbox.of_session(
            org="o", namespace="n", agent="a", user_id="u", session_id="s", limit=5, ch=ch
        )
        == []
    )
    await capture_inbox.delete([], ch=ch)
    await capture_inbox.delete(["e"], ch=ch)
    ch.one = [
        {"n": 3, "held": 3, "oldest": datetime(1970, 1, 1)},
        {"n": 3, "held": 1, "oldest": _NOW},
    ]
    assert await capture_inbox.depth(["held"], ch=ch) == (3, 3, None)
    assert await capture_inbox.depth(["held"], ch=ch) == (3, 1, _NOW)
    # The statements themselves are pinned by tests/analyzer; here, what each call sends. An
    # empty delete sends nothing.
    params = [p for _, p in ch.statements]
    assert params[0] == {"before": _NOW, "limit": 10, "per_org": 5, "skip": ["held"]}
    assert params[1] == {"org": "o", "ns": "n", "agent": "a", "uid": "u", "sid": "s", "limit": 5}
    assert params[2] == {"entries": ["e"]}
    assert params[3:] == [{"held": ["held"]}] * 2


@pytest.mark.asyncio
async def test_the_sweeps_reads_bind_a_long_org_list_a_form_field_at_a_time() -> None:
    """The sweep leaves out every org whose work is refused, thousands perhaps: each part of
    the list fits a form field (`ch_params.FIELD_BYTES`), and the statement names each."""
    orgs = [f"org-{i:06d}" for i in range(10_000)]
    ch = _InboxCH()
    ch.rows = [[]]
    ch.one = [{"n": 0, "held": 0, "oldest": datetime(1970, 1, 1)}]
    await capture_inbox.aged(_NOW, limit=10, per_org=5, skip=orgs, ch=ch)
    await capture_inbox.depth(orgs, ch=ch)
    for sql, params in ch.statements:
        parts = {name: v for name, v in params.items() if isinstance(v, list)}
        assert len(parts) > 1
        assert [org for part in parts.values() for org in part] == orgs
        for name, part in parts.items():
            assert f"{{{name}:Array(String)}}" in sql
            assert 2 + sum(map(ch_params.rendered_width, part)) <= ch_params.FIELD_BYTES


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.asyncio
async def test_the_sweeps_page_takes_every_orgs_oldest_entries_first() -> None:
    """Entries that cannot land stay the oldest, an org's waiting for an erasure among them:
    the page takes every org's oldest before any org's next, so their backlogs leave room
    for a newer org's entry. The KeeperMap table runs here as a MergeTree."""
    table = clickhouse_local.ddl("capture_inbox").replace(
        "ENGINE = KeeperMap('/loom/capture_inbox', 20000)\nPRIMARY KEY entry",
        "ENGINE = MergeTree ORDER BY entry",
    )
    ages = {"held": [100], "a": [60, 59, 58], "b": [50, 49, 48], "c": [10], "new": [-1]}
    values = ", ".join(
        f"('{org}{i}', '{org}', '{_NOW - timedelta(seconds=age)}', '{{}}')"
        for org, org_ages in ages.items()
        for i, age in enumerate(org_ages)
    )
    insert = f"INSERT INTO loom.capture_inbox (entry, org, accepted_at, row) VALUES {values}"
    local = clickhouse_local.LocalCH(table, insert)
    for limit, per_org in ((3, 100), (10, 1)):
        page = await capture_inbox.aged(_NOW, limit=limit, per_org=per_org, skip=["held"], ch=local)
        assert [e.key for e in page] == ["a0", "b0", "c0"]


@pytest.mark.asyncio
async def test_the_first_postgres_boot_refuses_while_the_inbox_holds_an_entry() -> None:
    """Under the Postgres authority nothing lands or erases an entry: the step refuses the
    boot while one is left, passes on an empty inbox, and runs before any step copies."""
    from server import boot
    from server.erasure.domain.scopes import Unfinished
    from server.memory.app import capture_boot

    assert list(boot.MODE_STEPS)[0] == capture_boot.STEP
    ch = _InboxCH()
    ch.one = [
        {"n": 2, "held": 0, "oldest": _NOW},
        {"n": 0, "held": 0, "oldest": datetime(1970, 1, 1)},
    ]
    step = boot.MODE_STEPS[capture_boot.STEP](ch, Unfinished())
    assert step.clear is None
    with pytest.raises(RuntimeError, match="holds 2 captures not landed"):
        await step.page(None)
    assert await step.page(None) == (None, None)
    # One count a page, of every entry: no org is left out of it.
    assert [p for _, p in ch.statements] == [{"held": []}] * 2


@pytest.mark.parametrize(
    ("step", "scope", "where", "bound"),
    [
        ("delete_capture_inbox_by_user", "u", "user_id = {uid:String}", {"uid": "u"}),
        ("delete_capture_inbox_by_namespace", "n", "namespace = {ns:String}", {"ns": "n"}),
        (
            "delete_capture_inbox_by_namespace",
            ["m", "n"],
            "namespace IN {ns:Array(String)}",
            {"ns": ["m", "n"]},
        ),
    ],
    ids=["user", "namespace", "namespace_list"],
)
@pytest.mark.asyncio
async def test_an_erasure_step_deletes_the_entries_in_its_scope(
    step: str, scope: str | list[str], where: str, bound: dict[str, Any]
) -> None:
    from server.erasure.store import steps_memory
    from server.erasure.store.mutations import recorded_scope
    from server.memory.domain.refusals import CAPTURE_SKEW_S

    requested = datetime(2026, 3, 2, 10, 0, 0)
    ch = _InboxCH()
    ch.one = [{"n": 2}, {"n": 0}]
    with recorded_scope(requested):
        assert await getattr(steps_memory, step)("o", scope, ch=ch) == 2
        assert await getattr(steps_memory, step)("o", scope, ch=ch) == 0
    # A count then a delete of the scope; an empty scope sends no delete.
    assert [sql.split()[0] for sql, _ in ch.statements] == ["SELECT", "ALTER", "SELECT"]
    assert all(where in sql for sql, _ in ch.statements)
    by = requested + timedelta(seconds=CAPTURE_SKEW_S)
    assert [p for _, p in ch.statements] == [{"org": "o", **bound, "by": by}] * 3
