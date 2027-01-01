"""A rollback batch of the derived shadow whose write lands nothing gets back the links its
retirement took. A version put back under a label that admits more readers than its head
first retires its memory's links to the turns a capture stored beside it there
(`labels.links_retired`); a write refused before any row could land leaves the head as it
was, which served those links, so the batch writes them live again a second above their
tombstones (`namespace_rollback._links_kept`, `apart_turns.restore_turn_links`) and judges
them as a capture's links are (`evidence.unlink_moved`). A write that may have landed keeps
them retired. The memory store's reads and writes run on clickhouse-local; the version
write itself is recorded."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.embedding as embedding
import server.memory.store as store
from server.core import label_scope
from server.core.errors import BackendUnavailableError, ChecksRequiredError
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_lifecycle import MemoryEvidenceInput
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app import evidence_reads
from server.memory.app import namespace_rollback as rollback
from server.memory.app import projection_failures as pf
from server.memory.app.deep_evidence import fetch_raw_evidence
from server.memory.app.search import payload
from server.memory.domain.protection import MemoryProtectedError
from server.memory.domain.rollback import plan_rollback
from server.memory.domain.search_types import RowKey
from server.memory.domain.suite_gate import SUITES_UNREAD
from server.memory.store import apart_turns, pg_memory, protection_gate
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

NS = "ns"
SHADOW = "ns~derived"
FACT = "00000000-0000-0000-0000-0000000000a1"
# The turn a capture after the instant stored beside the fact in the shadow, read under
# that revision's label, and a turn of the namespace an earlier capture stored there.
TURN_APART = "00000000-0000-0000-0000-0000000000e1"
TURN_HOME = "00000000-0000-0000-0000-0000000000e2"
# A source memory a consolidation link names: no turn.
SOURCE = "00000000-0000-0000-0000-0000000000f1"
# A turn a capture stores apart beside the head that stands while a restoration runs.
TURN_LATER = "00000000-0000-0000-0000-0000000000e3"
APART_TEXT = "the turn read under legal"
HOME_TEXT = "the namespace turn"
_APART_LINKED = "2024-10-02 08:00:00"


def _label(*entries: str) -> tuple[int, tuple[str, ...]]:
    """A label of `entries` and no items: its set id, and the entries."""
    return label_scope.label_identity(entries, 0), entries


# The labels: `hr` alone, and `hr` and `legal`, the revision whose capture read `legal`.
HR = _label("hr#0")
LEGAL = _label("hr#0", "legal#0")
UNLABELLED = _label()


def _row(
    table: str,
    namespace: str,
    version: int,
    label: tuple[int, tuple[str, ...]] = UNLABELLED,
    *,
    tombstoned: bool = False,
) -> str:
    """A version of alice's fact, in `loom.memory` or its history."""
    label_set_id, entries = label
    tomb = "'2024-10-03 08:00:00'" if tombstoned else "NULL"
    return (
        f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, memory_id, source_class, content_sha256, actor,"
        " input_namespaces, label_set_id, tombstoned_at, created_at) VALUES"
        f" ('o', '{namespace}', 'a', 'alice', '-', 'fact', 'semantic', 'v{version}', {version},"
        f" '{FACT}', 'extracted', '{'b' * 64}', 'human:alice@x.io', {list(entries)},"
        f" {label_set_id}, {tomb}, '2024-10-01 08:00:00')"
    )


def _versions(namespace: str, *rows: tuple[int, tuple[int, tuple[str, ...]], bool]) -> list[str]:
    """Each version in the history, and the last as the key's head."""
    out = [_row("memory_versions", namespace, v, label, tombstoned=t) for v, label, t in rows]
    v, label, t = rows[-1]
    return [*out, _row("memory", namespace, v, label, tombstoned=t)]


def _link(evidence_id: str, at: str, support: str = "extracted_from") -> str:
    return (
        "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
        " evidence_id, support_type, char_start, char_end, created_at) VALUES"
        f" ('o', '{SHADOW}', 'fact', '{FACT}', '{evidence_id}', '{support}', 0, 10, '{at}')"
    )


def _turn(namespace: str, evidence_id: str, content: str) -> str:
    return (
        "INSERT INTO loom.memory_evidence (evidence_id, org, namespace, agent, user_id,"
        " role, content, content_sha256, observed_at, source_class) VALUES"
        f" ('{evidence_id}', 'o', '{namespace}', 'a', 'alice', 'user', '{content}', '',"
        " '2024-10-01 08:00:00', 'extracted')"
    )


def _world(path: Path, *rows: str) -> KeptCH:
    """`rows`, and the fact's links in the shadow: to the turn a capture after the instant
    stored there, to a turn of the namespace and to a source memory. The link to the turn
    stored apart is the oldest, so it is the one a source passage serves while it is
    live."""
    return KeptCH(
        path,
        ddl("memory"),
        ddl("memory_versions"),
        ddl("memory_belief_sources"),
        ddl("memory_evidence"),
        ddl("memory_chunk_sources"),
        ddl("erasure_requests"),
        *rows,
        _link(TURN_APART, _APART_LINKED),
        _link(TURN_HOME, "2024-10-02 09:00:00"),
        _link(SOURCE, "2024-10-02 10:00:00", "derived_from"),
        _turn(SHADOW, TURN_APART, APART_TEXT),
        _turn(NS, TURN_HOME, HOME_TEXT),
    )


def _erasing(scope_type: str = "user_id", scope_value: str = "alice") -> str:
    """An erasure in the org, running: by default a person erasure of alice."""
    return (
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester,"
        " status, version) VALUES ('00000000-0000-0000-0000-0000000000c1', 'o',"
        f" '{scope_type}', '{scope_value}', 'human:admin@x.io', 'in_progress', 1)"
    )


def _move(version_now: int, version_at: int) -> dict[str, Any]:
    """The plan's row of the fact's key."""
    return {
        "agent": "a",
        "user_id": "alice",
        "session_id": "-",
        "memory_key": "fact",
        "version_now": version_now,
        "version_at": version_at,
        "tombstoned_now": 0,
    }


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The rows a rollback's batches write, recorded in place of the commit and what
    follows it; the rule protects nothing, no search document holds a resolver mark, and
    a projection failure is recorded here, not stored."""
    rows: list[dict[str, Any]] = []

    async def commit(batch: list[dict[str, Any]], read: Any, **_: Any) -> int:
        rows.extend(batch)
        return 0

    async def record(**_: Any) -> str:
        return "f1"

    monkeypatch.setattr(pf, "record_projection_failure", record)

    monkeypatch.setattr(store, "insert_versions_over_heads", commit)
    monkeypatch.setattr(rollback.graph_write_marks, "note_rows", lambda rows: None)
    monkeypatch.setattr(store, "conflict_marks", AsyncMock(return_value={}))
    monkeypatch.setattr(protection_gate, "judges", lambda: False)
    monkeypatch.setattr(embedding, "get_embedder", lambda: SimpleNamespace(model_name="m"))
    return rows


async def _apply(namespace: str, ch: KeptCH, *moves: dict[str, Any]) -> None:
    await rollback.apply_rollback(
        "o",
        namespace,
        plan_rollback(list(moves)),
        applied_at=datetime(2024, 10, 4),
        ch=ch,
        applied=rollback.Applied(),
        checked=rollback.Checked({}, 0),
    )


def _reads(monkeypatch: pytest.MonkeyPatch, *sets: int) -> None:
    """A caller whose labels read `sets` of the shadow, on any row."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={SHADOW: sets})

    monkeypatch.setattr(label_scope, "_loader", loader)


def _hit() -> _MemorySearchHit:
    hit = _MemorySearchHit(
        memory_key="fact",
        memory_type="semantic",
        content_excerpt="x",
        distance=0.2,
        similarity=0.8,
        rank_score=0.8,
    )
    hit._row_identity = ("a", "alice", "-")
    hit._row_namespace = SHADOW
    return hit


async def _served(monkeypatch: pytest.MonkeyPatch, ch: KeptCH) -> dict[str, Any]:
    """What each reader of the fact's links serves of its turns: the turns `memory.evidence`
    reads its links to (by evidence id) for the row its head read resolves, alice's fact in
    the shadow, under a read scope of the whole namespace, the deep pass's turns and the
    source passage."""
    asked = MemoryEvidenceInput(org="o", namespace=NS, agent="a", memory_key="fact")
    row = RowKey(SHADOW, "a", "alice", "-", "fact")
    links = await evidence_reads._belief_links(ch, asked, FACT, row, WHOLE_NAMESPACE)
    with degradations.scoped():
        turns = await fetch_raw_evidence(
            search_input=MemorySearchInput(org="o", namespace=NS, query="q"),
            hits=[_hit()],
            max_chars_per_memory=1000,
            max_chars_total=5000,
            held_out=False,
            ch=ch,
        )
        assert degradations.current() == []
    monkeypatch.setattr(payload, "get_client", lambda: ch)
    search = MemorySearchInput(org="o", namespace=NS, query="q", bodies="source")
    passages = await payload._source_passages([_hit()], search)
    return {
        "linked": sorted(str(link["eid"]) for link in links),
        "deep": sorted(t.content for t in turns),
        "passage": [p.text for p in passages.values()],
    }


# What the fact serves once its links to the turn stored apart are retired: the turn of the
# namespace, and the source memory's link, which names no turn.
_RETIRED = {"linked": [TURN_HOME, SOURCE], "deep": [HOME_TEXT], "passage": [HOME_TEXT]}
_KEPT_LINKS = {
    "linked": sorted([TURN_APART, TURN_HOME, SOURCE]),
    "deep": sorted([APART_TEXT, HOME_TEXT]),
    "passage": [APART_TEXT],
}


def _opened(served: dict[str, Any]) -> dict[str, Any]:
    """The links and turns of `served`, without the source passage: a link made live again
    is written a second above its tombstone, and once a merge keeps that version alone the
    passage of an older link comes first."""
    return {k: served[k] for k in ("linked", "deep")}


def _refusing(monkeypatch: pytest.MonkeyPatch, *errors: BaseException) -> list[dict[str, Any]]:
    """The commit raises each of `errors` in turn, then records the rows it is sent."""
    rows: list[dict[str, Any]] = []
    left = list(errors)

    async def commit(batch: list[dict[str, Any]], read: Any, **_: Any) -> int:
        if left:
            raise left.pop(0)
        rows.extend(batch)
        return 0

    monkeypatch.setattr(store, "insert_versions_over_heads", commit)
    return rows


# The fields of a recorded projection failure its stored row carries as they were passed.
_FAILURE_FIELDS = (
    "org",
    "namespace",
    "agent",
    "projection",
    "source_operation",
    "source_resource_id",
    "memory_keys",
    "payload",
)


def _moved_then_refused(ch: KeptCH) -> Callable[..., Any]:
    """A commit during which another write puts a version under `hr` alone over the head,
    refused for that moved head."""

    async def commit(batch: Any, read: Any, **_: Any) -> int:
        for row in _versions(SHADOW, (4, HR, False)):
            await ch.execute(row)
        raise pg_memory.AdmissionContendedError("the memory changed while it was read")

    return commit


async def test_a_row_protected_since_its_heads_were_read_keeps_its_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]]
) -> None:
    """The commit refuses the batch for a row protected since its heads were read, and the
    batch's next round leaves that row: nothing is written, the head stays, and so do the
    links the first round retired."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))
    refusal = MemoryProtectedError("fact", "pin", "text", memory_id=FACT, version=3)
    committed = _refusing(monkeypatch, refusal)
    rounds: list[int] = []

    async def skipper(*_a: Any, **_k: Any) -> Any:
        rounds.append(len(rounds))
        return lambda _head: len(rounds) > 1

    monkeypatch.setattr(protection_gate, "skipper", skipper)
    monkeypatch.setattr(protection_gate, "keys_held_apart", AsyncMock(return_value=set()))
    await _apply(SHADOW, ch, _move(3, 1))
    assert (len(rounds), committed) == (2, [])
    _reads(monkeypatch, LEGAL[0])
    assert _opened(await _served(monkeypatch, ch)) == _opened(_KEPT_LINKS)


@pytest.mark.parametrize(
    ("refusal", "answered"),
    [
        (
            pg_memory.AdmissionContendedError("the memory changed while it was read"),
            pg_memory.AdmissionContendedError,
        ),
        (
            pg_memory.SourceDeletedError("the memory was deleted while it was read"),
            pg_memory.AdmissionContendedError,
        ),
        (pg_memory.MemoryErased(), pg_memory.MemoryErased),
        (ChecksRequiredError([]), ChecksRequiredError),
        (
            BackendUnavailableError(SUITES_UNREAD),
            BackendUnavailableError,
        ),
    ],
    ids=["head moved", "source deleted", "a row erased", "checks required", "suites unread"],
)
async def test_a_batch_whose_write_lands_nothing_gets_its_links_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    written: list[dict[str, Any]],
    census_guard: Callable[[Any], None],
    refusal: Exception,
    answered: type[Exception],
) -> None:
    """The write refuses the batch before any row could land: under Postgres its commit,
    for a head moved since, a source deleted since or one row of the batch erased since;
    on ClickHouse its admission, for a required suite that holds a row or cannot be read.
    The head stays, and so do its links. The restoration deletes nothing: it runs under
    the strict guard of the census's tables. Fails when the links stay retired."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))
    census_guard(ch)
    monkeypatch.setattr(store, "insert_versions_over_heads", AsyncMock(side_effect=refusal))
    with pytest.raises(answered):
        await _apply(SHADOW, ch, _move(3, 1))
    _reads(monkeypatch, LEGAL[0])
    assert _opened(await _served(monkeypatch, ch)) == _opened(_KEPT_LINKS)


async def test_links_given_back_over_a_head_written_since_under_a_wider_label_are_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]]
) -> None:
    """Another write puts a version under `hr` alone over the head while the batch is
    written, and the commit refuses the batch for that moved head. The restoration writes
    the links live again, then judges them as a capture's links are: the head that stands
    now does not stand for the version the batch read, so they are retired again. Fails
    when a restoration serves the turns under the wider label of a head written since."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))

    monkeypatch.setattr(store, "insert_versions_over_heads", _moved_then_refused(ch))
    with pytest.raises(pg_memory.AdmissionContendedError):
        await _apply(SHADOW, ch, _move(3, 1))
    _reads(monkeypatch, HR[0])
    assert await _served(monkeypatch, ch) == _RETIRED


async def _sent_then_lost(batch: Any, read: Any, *, on_send: Any, **_: Any) -> int:
    on_send()
    raise RuntimeError("the answer was lost")


async def _committed_then_failed(batch: Any, read: Any, *, on_commit: Any, **_: Any) -> int:
    on_commit()
    raise RuntimeError("a follow-up failed after the commit")


@pytest.mark.parametrize(
    "write", [_sent_then_lost, _committed_then_failed], ids=["sent", "answered"]
)
async def test_a_write_that_may_have_landed_leaves_its_links_retired(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    written: list[dict[str, Any]],
    write: Any,
) -> None:
    """A write that fails once a row of it may have landed leaves the links it retired
    retired: its insert was sent, or answered before a later step failed. Restoring them
    would serve them over a version that landed under another label."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))
    monkeypatch.setattr(store, "insert_versions_over_heads", write)
    with pytest.raises(RuntimeError):
        await _apply(SHADOW, ch, _move(3, 1))
    _reads(monkeypatch, LEGAL[0])
    assert await _served(monkeypatch, ch) == _RETIRED


async def test_a_cancelled_batch_keeps_its_links_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]]
) -> None:
    """The batch's task is cancelled while its write runs: no restoration starts, and the
    links stay retired. Fails when a cancelled write restores its links."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))
    cancelled = AsyncMock(side_effect=asyncio.CancelledError())
    monkeypatch.setattr(store, "insert_versions_over_heads", cancelled)
    restored = AsyncMock(return_value=True)
    monkeypatch.setattr(apart_turns, "restore_turn_links", restored)
    with pytest.raises(asyncio.CancelledError):
        await _apply(SHADOW, ch, _move(3, 1))
    restored.assert_not_awaited()
    _reads(monkeypatch, LEGAL[0])
    assert await _served(monkeypatch, ch) == _RETIRED


async def test_a_batch_cancelled_while_its_links_are_rechecked_waits_for_the_recheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]]
) -> None:
    """Another write puts a version under `hr` alone over the head while the batch is
    written, the commit refuses the batch, and the restoration writes the links live. The
    batch's task is cancelled while the recheck waits to read the heads: the restoration
    runs on, its recheck retires the links again beside the head written since, and the
    cancellation then reaches the caller. Fails when a cancellation leaves the links it
    wrote live and unchecked."""
    from server.memory.app import evidence

    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))

    rechecking, resumed = asyncio.Event(), asyncio.Event()
    recheck = evidence.unlink_moved

    async def waiting(*args: Any, **kwargs: Any) -> None:
        rechecking.set()
        await resumed.wait()
        await recheck(*args, **kwargs)

    monkeypatch.setattr(store, "insert_versions_over_heads", _moved_then_refused(ch))
    monkeypatch.setattr(evidence, "unlink_moved", waiting)
    batch = asyncio.create_task(_apply(SHADOW, ch, _move(3, 1)))
    await rechecking.wait()
    batch.cancel()
    await asyncio.sleep(0)
    assert not batch.done()
    resumed.set()
    with pytest.raises(asyncio.CancelledError):
        await batch
    _reads(monkeypatch, HR[0])
    assert await _served(monkeypatch, ch) == _RETIRED


async def test_a_restoration_that_fails_is_logged_and_the_refusal_answers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    written: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A restoration that fails leaves the links retired, is logged, and the write's own
    refusal reaches the caller: the round that judges the batch again reads it."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))
    refused = pg_memory.AdmissionContendedError("the memory changed while it was read")
    _refusing(monkeypatch, refused)
    lost = AsyncMock(side_effect=TimeoutError("the insert timed out"))
    monkeypatch.setattr(apart_turns, "restore_turn_links", lost)
    with caplog.at_level(logging.WARNING, logger=rollback.__name__):
        with pytest.raises(pg_memory.AdmissionContendedError):
            await _apply(SHADOW, ch, _move(3, 1))
    assert "links failed" in caplog.text and lost.await_count == 1
    _reads(monkeypatch, LEGAL[0])
    assert await _served(monkeypatch, ch) == _RETIRED


async def test_links_whose_restoration_insert_landed_and_raised_are_retired_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    written: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Another write puts a version under `hr` alone over the head while the batch is
    written, and the commit refuses the batch. The restoration's insert lands its rows and
    then raises, so they are in when the retirement after it reads: no recheck runs, the
    links to the turns it names are retired again, the failure is logged, and the write's
    own refusal reaches the caller. Fails when an insert that raised leaves the links it
    landed live beside the head written since."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))
    landed = ch.insert

    async def lands_then_times_out(
        table: str, rows: list[dict[str, Any]], *a: Any, **k: Any
    ) -> None:
        await landed(table, rows, *a, **k)
        live = all(r.get("tombstoned_at") is None for r in rows)
        if table == "loom.memory_belief_sources" and live:
            raise TimeoutError("the insert's answer timed out")

    monkeypatch.setattr(ch, "insert", lands_then_times_out)
    monkeypatch.setattr(store, "insert_versions_over_heads", _moved_then_refused(ch))
    with caplog.at_level(logging.WARNING, logger=rollback.__name__):
        with pytest.raises(pg_memory.AdmissionContendedError):
            await _apply(SHADOW, ch, _move(3, 1))
    assert "links failed" in caplog.text
    _reads(monkeypatch, HR[0])
    assert await _served(monkeypatch, ch) == _RETIRED


async def test_links_whose_restoration_insert_lands_after_the_retirement_are_repaired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]]
) -> None:
    """Another write puts a version under `hr` alone over the head while the batch is
    written, and the commit refuses the batch. The restoration's insert raises with its
    rows held back, as a waited async insert whose answer timed out does, and they land
    only once the retirement after it has read the links: that retirement finds none live,
    so the insert is recorded for the repair, which past its margin retires them. Fails
    when an insert that raised and landed late leaves its links live with no repair."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))
    insert, retire = ch.insert, apart_turns.retire_links_of
    held: list[dict[str, Any]] = []
    recorded: list[dict[str, Any]] = []

    async def held_back(table: str, rows: list[dict[str, Any]], *a: Any, **k: Any) -> None:
        if table == "loom.memory_belief_sources" and all(
            r.get("tombstoned_at") is None for r in rows
        ):
            held.extend(rows)
            raise TimeoutError("the insert's answer timed out")
        await insert(table, rows, *a, **k)

    async def retire_then_landed(*a: Any, **k: Any) -> list[dict[str, Any]]:
        retired = await retire(*a, **k)
        if held:
            await insert("loom.memory_belief_sources", held)
            held.clear()
        return retired

    async def record(**failure: Any) -> str:
        recorded.append(failure)
        return "f1"

    monkeypatch.setattr(ch, "insert", held_back)
    monkeypatch.setattr(apart_turns, "retire_links_of", retire_then_landed)
    monkeypatch.setattr(pf, "record_projection_failure", record)
    monkeypatch.setattr(store, "insert_versions_over_heads", _moved_then_refused(ch))
    with pytest.raises(pg_memory.AdmissionContendedError):
        await _apply(SHADOW, ch, _move(3, 1))
    (failure,) = [f for f in recorded if f["projection"] == pf.LINKS_RETIRE]
    assert (failure["namespace"], failure["payload"]["memory_ids"]) == (SHADOW, [FACT])
    repair = pf.ProjectionFailureRow(
        failure_id="00000000-0000-0000-0000-0000000000c6",
        error_type="",
        error_message=str(failure["error"]),
        **{k: failure[k] for k in _FAILURE_FIELDS},
    )
    # The held rows landed once the retirement had read: an `hr` reader is served the turn
    # read under `legal` until the repair runs.
    _reads(monkeypatch, HR[0])
    assert _opened(await _served(monkeypatch, ch)) == _opened(_KEPT_LINKS)
    through = datetime.fromisoformat(failure["payload"]["through"])
    monkeypatch.setattr(
        pf, "naive_utc_now", lambda: through + timedelta(seconds=pf.LINKS_RETIRE_MARGIN_S + 1)
    )
    assert await pf._retry_links_retire(repair, ch=ch) == ""
    assert await _served(monkeypatch, ch) == _RETIRED


async def test_links_given_back_whose_recheck_fails_are_retired_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    written: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The restoration writes the links live, then its recheck of the heads fails: no link
    written is known to stand, so the memory's links are retired again, the failure is
    logged, and the write's own refusal reaches the caller. Fails when a failed recheck
    leaves the restored links live."""
    from server.memory.app import evidence

    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))
    refused = pg_memory.AdmissionContendedError("the memory changed while it was read")
    _refusing(monkeypatch, refused)
    unread = AsyncMock(side_effect=TimeoutError("the heads could not be read"))
    monkeypatch.setattr(evidence, "unlink_moved", unread)
    with caplog.at_level(logging.WARNING, logger=rollback.__name__):
        with pytest.raises(pg_memory.AdmissionContendedError):
            await _apply(SHADOW, ch, _move(3, 1))
    assert "links failed" in caplog.text and unread.await_count == 1
    _reads(monkeypatch, LEGAL[0])
    assert await _served(monkeypatch, ch) == _RETIRED


async def test_a_failed_recheck_retires_only_the_links_the_restoration_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]]
) -> None:
    """A capture links the head that stands to another turn stored apart while the
    restoration's recheck runs, and the recheck fails: the links the restoration wrote are
    retired again, the capture's stays. Fails when a failed recheck retires every link of
    the memory."""
    from server.memory.app import evidence

    ch = _world(
        tmp_path,
        *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)),
        _turn(SHADOW, TURN_LATER, "a later turn"),
    )
    _refusing(monkeypatch, pg_memory.AdmissionContendedError("the memory changed"))

    async def captured_then_unread(*_a: Any, **_k: Any) -> None:
        await ch.execute(_link(TURN_LATER, "2024-10-05 08:00:00"))
        raise TimeoutError("the heads could not be read")

    monkeypatch.setattr(evidence, "unlink_moved", captured_then_unread)
    with pytest.raises(pg_memory.AdmissionContendedError):
        await _apply(SHADOW, ch, _move(3, 1))
    latest = await ch.query_all(
        "SELECT toString(evidence_id) AS eid,"
        " argMax(tombstoned_at IS NULL, (created_at, tombstoned_at IS NOT NULL)) AS live"
        f" FROM loom.memory_belief_sources WHERE evidence_id IN ('{TURN_APART}', '{TURN_LATER}')"
        " GROUP BY evidence_id ORDER BY evidence_id"
    )
    assert latest == [{"eid": TURN_APART, "live": 0}, {"eid": TURN_LATER, "live": 1}]


@pytest.mark.parametrize("erased", ["the links", "the memory"])
async def test_a_restoration_serves_no_link_an_erasure_took_since(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]], erased: str
) -> None:
    """An erasure between the retirement and the refused write's restoration deletes the
    memory's links, and none is written again, where no census would find it; or it
    deleted the memory's rows first, and a link the restoration writes live is retired
    again at once, since no head stands for it."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))

    async def erased_then_refused(batch: Any, read: Any, **_: Any) -> int:
        table = "memory_belief_sources" if erased == "the links" else "memory"
        await ch.execute(
            f"ALTER TABLE loom.{table} DELETE WHERE memory_id = '{FACT}'"
            " SETTINGS mutations_sync = 2"
        )
        raise pg_memory.MemoryErased()

    monkeypatch.setattr(store, "insert_versions_over_heads", erased_then_refused)
    with pytest.raises(pg_memory.MemoryErased):
        await _apply(SHADOW, ch, _move(3, 1))
    latest = await ch.query_all(
        "SELECT tombstoned_at IS NULL AS live FROM loom.memory_belief_sources"
        f" WHERE evidence_id = '{TURN_APART}'"
        " ORDER BY created_at DESC, tombstoned_at IS NOT NULL DESC LIMIT 1"
    )
    assert latest == ([] if erased == "the links" else [{"live": 0}])


@pytest.mark.parametrize(
    ("scope_type", "scope_value"),
    [("user_id", "alice"), ("namespace", "legal")],
    ids=["a person", "a label"],
)
async def test_a_restoration_during_an_erasure_of_the_org_writes_no_link(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    written: list[dict[str, Any]],
    scope_type: str,
    scope_value: str,
) -> None:
    """An erasure runs in the org while the batch's write is refused: a person's, or that
    of the namespace `legal`, whose reach takes the rows labelled with it and the turns a
    capture stored apart beside them. Its delete of the links or the turns does not reach a
    part inserted after it started, and its census counts what the rows it deletes next
    name, so a link written live then would outlive it: the restoration writes none, and
    the links stay retired. Fails when a restoration writes links while the org is under
    erasure."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))

    async def erasing_then_refused(batch: Any, read: Any, **_: Any) -> int:
        await ch.execute(_erasing(scope_type, scope_value))
        raise pg_memory.AdmissionContendedError("the memory changed while it was read")

    monkeypatch.setattr(store, "insert_versions_over_heads", erasing_then_refused)
    with pytest.raises(pg_memory.AdmissionContendedError):
        await _apply(SHADOW, ch, _move(3, 1))
    live = await ch.query_all(
        "SELECT count() AS n FROM loom.memory_belief_sources"
        f" WHERE evidence_id = '{TURN_APART}' AND tombstoned_at IS NULL"
        " AND created_at > '2024-10-03 00:00:00'"
    )
    assert live == [{"n": 0}]
    _reads(monkeypatch, LEGAL[0])
    assert await _served(monkeypatch, ch) == _RETIRED


async def test_the_erasure_read_follows_the_read_of_the_tombstones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]]
) -> None:
    """An erasure of the org is requested once the restoration has read which tombstones
    are still stored: the erasure read after it sees it, and no link is written. Fails
    when the erasure is read before the tombstones, where an erasure whose delete of the
    links runs while they are read is missed."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))
    _refusing(monkeypatch, pg_memory.AdmissionContendedError("the memory changed"))
    sliced = apart_turns.query_all_sliced

    async def read_then_erasing(client: Any, sql: str, *args: Any, **kwargs: Any) -> Any:
        found = await sliced(client, sql, *args, **kwargs)
        if sql is apart_turns._TOMBS_LEFT:
            await ch.execute(_erasing())
        return found

    monkeypatch.setattr(apart_turns, "query_all_sliced", read_then_erasing)
    with pytest.raises(pg_memory.AdmissionContendedError):
        await _apply(SHADOW, ch, _move(3, 1))
    erasing = await ch.query_all("SELECT count() AS n FROM loom.erasure_requests")
    assert erasing == [{"n": 1}]
    _reads(monkeypatch, LEGAL[0])
    assert await _served(monkeypatch, ch) == _RETIRED


async def test_a_restored_link_is_the_retired_one_a_second_above_its_tombstone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]]
) -> None:
    """The refused batch's restoration writes back the link its retirement took: every
    column as the link held it, live, a second above its tombstone."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))
    monkeypatch.setattr(
        store,
        "insert_versions_over_heads",
        AsyncMock(side_effect=pg_memory.AdmissionContendedError("the memory changed")),
    )
    with pytest.raises(pg_memory.AdmissionContendedError):
        await _apply(SHADOW, ch, _move(3, 1))
    rows = await ch.query_all(
        "SELECT org, namespace, memory_key, toString(memory_id) AS memory_id,"
        " toString(evidence_id) AS evidence_id, support_type, char_start, char_end,"
        " created_at, tombstoned_at FROM loom.memory_belief_sources"
        f" WHERE evidence_id = '{TURN_APART}' ORDER BY created_at"
    )
    linked, tomb, restored = rows
    assert tomb["tombstoned_at"] is not None
    assert restored == {
        **linked,
        "created_at": tomb["created_at"] + timedelta(seconds=1),
        "tombstoned_at": None,
    }
    assert linked == {
        "org": "o",
        "namespace": SHADOW,
        "memory_key": "fact",
        "memory_id": FACT,
        "evidence_id": TURN_APART,
        "support_type": "extracted_from",
        "char_start": 0,
        "char_end": 10,
        "created_at": datetime.fromisoformat(_APART_LINKED),
        "tombstoned_at": None,
    }


async def test_a_retirement_in_the_restored_links_own_second_lands_above_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retirement that runs in the second a restored link was written at tombstones it a
    second above, so the latest version retires it before and after a merge."""
    now = datetime.fromisoformat(_APART_LINKED)
    monkeypatch.setattr(apart_turns, "naive_utc_now_seconds", lambda: now)
    ch = _world(tmp_path, *_versions(SHADOW, (3, LEGAL, False)))
    retired = await apart_turns.retire_links_of("o", SHADOW, [("fact", FACT)], ch=ch)
    assert await apart_turns.restore_turn_links("o", SHADOW, retired, ch=ch)
    restored_at = now + timedelta(seconds=2)
    monkeypatch.setattr(apart_turns, "naive_utc_now_seconds", lambda: restored_at)
    (again,) = await apart_turns.retire_links_of("o", SHADOW, [("fact", FACT)], ch=ch)
    assert (again["created_at"], again["tombstoned_at"]) == (
        restored_at + timedelta(seconds=1),
        restored_at,
    )
    _reads(monkeypatch, LEGAL[0])
    assert await _served(monkeypatch, ch) == _RETIRED
    await ch.execute("OPTIMIZE TABLE loom.memory_belief_sources FINAL")
    assert await _served(monkeypatch, ch) == _RETIRED


async def test_a_link_of_the_retirements_own_second_is_retired_and_restored_above_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link written in the second its retirement runs in gets a tombstone a second above
    it, and its restoration a second above that, so the latest version decides before and
    after a merge."""
    now = datetime.fromisoformat(_APART_LINKED)
    monkeypatch.setattr(apart_turns, "naive_utc_now_seconds", lambda: now)
    ch = _world(tmp_path, *_versions(SHADOW, (3, LEGAL, False)))
    retired = await apart_turns.retire_links_of("o", SHADOW, [("fact", FACT)], ch=ch)
    _reads(monkeypatch, LEGAL[0])
    assert await _served(monkeypatch, ch) == _RETIRED
    stamps = [(r["evidence_id"], r["created_at"], r["tombstoned_at"]) for r in retired]
    assert stamps == [(TURN_APART, now + timedelta(seconds=1), now)]
    await apart_turns.restore_turn_links("o", SHADOW, retired, ch=ch)
    assert await _served(monkeypatch, ch) == _KEPT_LINKS
    await ch.execute("OPTIMIZE TABLE loom.memory_belief_sources FINAL")
    assert await _served(monkeypatch, ch) == _KEPT_LINKS


async def test_a_link_retired_again_since_stays_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restoration writes a link live a second above the tombstone its retirement wrote:
    a link another write retired since, above that, stays retired."""
    ch = _world(tmp_path, *_versions(SHADOW, (3, LEGAL, False)))
    retired = await apart_turns.retire_links_of("o", SHADOW, [("fact", FACT)], ch=ch)
    (tomb,) = retired
    again = {**tomb, "created_at": tomb["created_at"] + timedelta(seconds=5)}
    await ch.insert("loom.memory_belief_sources", [again])
    await apart_turns.restore_turn_links("o", SHADOW, retired, ch=ch)
    _reads(monkeypatch, LEGAL[0])
    assert await _served(monkeypatch, ch) == _RETIRED
