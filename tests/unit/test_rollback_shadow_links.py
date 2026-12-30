"""namespace.rollback never serves the turns a capture stored beside a labelled memory in
the derived shadow to readers their label did not admit. `memory.evidence`, `memory.ask`'s
deep pass and search's source passages follow a memory's links by its id and judge a turn
by the memory row they read, since `loom.memory_evidence` has no label column. A rollback
re-emits each version with the label it was stored with, so a version reinstated over a
later revision that kept the row for one person, or whose capture read more namespaces,
would serve that capture's turns under its own, wider label; and a shadow row the rollback
removes, while the namespace holds the same memory, would serve them under the label of a
later revision back into the shadow. The apply retires those links before it writes
(`namespace_rollback._retire_turn_links`), keeps them where the reinstated version admits
no reader the head's label did not, gives them back when the commit refuses the batch, and
fails closed. The memory store's reads and writes run on clickhouse-local; the version
write itself is recorded."""

from __future__ import annotations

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
from server.core import label_scope, pg
from server.core.errors import BackendUnavailableError, ChecksRequiredError
from server.core.label_scope import LabelScope
from server.memory.api.models_lifecycle import MemoryEvidenceInput
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app import evidence_reads
from server.memory.app import namespace_rollback as rollback
from server.memory.app.deep_evidence import fetch_raw_evidence
from server.memory.app.search import payload
from server.memory.domain.protection import MemoryProtectedError
from server.memory.domain.rollback import keeps_turn_links, plan_rollback
from server.memory.domain.suite_gate import SUITES_UNREAD
from server.memory.store import apart_turns, pg_memory, protection_gate
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.memory_rows import memory_head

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
APART_TEXT = "the turn read under legal"
HOME_TEXT = "the namespace turn"
_APART_LINKED = "2024-10-02 08:00:00"


def _label(*entries: str) -> tuple[int, tuple[str, ...]]:
    """A label of `entries` and no items: its set id, and the entries."""
    return label_scope.label_identity(entries, 0), entries


# The labels: `hr` alone; `hr` and `legal`, the revision whose capture read `legal`; `hr`
# kept for alice; and `ops`, a later revision's after the fact went back to the namespace.
HR = _label("hr#0")
LEGAL = _label("hr#0", "legal#0")
KEPT = _label("hr#0", "user:alice#kept")
OPS = _label("ops#0")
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
        *rows,
        _link(TURN_APART, _APART_LINKED),
        _link(TURN_HOME, "2024-10-02 09:00:00"),
        _link(SOURCE, "2024-10-02 10:00:00", "derived_from"),
        _turn(SHADOW, TURN_APART, APART_TEXT),
        _turn(NS, TURN_HOME, HOME_TEXT),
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
    follows it; the rule protects nothing, no search document holds a resolver mark."""
    rows: list[dict[str, Any]] = []

    async def commit(batch: list[dict[str, Any]], read: Any, **_: Any) -> int:
        rows.extend(batch)
        return 0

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
    reads its links to (by evidence id), the deep pass's turns and the source passage."""
    asked = MemoryEvidenceInput(org="o", namespace=NS, agent="a", memory_key="fact")
    links = await evidence_reads._belief_links(ch, asked, FACT, SHADOW)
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


@pytest.mark.parametrize(
    ("revised", "reader"),
    [(LEGAL, "a revision whose capture read `legal`"), (KEPT, "alice's kept revision")],
)
async def test_a_version_reinstated_under_a_wider_label_serves_no_later_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    written: list[dict[str, Any]],
    revised: tuple[int, tuple[str, ...]],
    reader: str,
) -> None:
    """The fact read `hr` at the instant; a later revision of the same memory carried
    another entry, and its capture stored a turn beside it under that label. The rollback
    reinstates the `hr` version, which every reader of `hr` reads. Fails when the memory's
    link to that turn stays live, which those readers then open through the row."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, revised, False)))
    await _apply(SHADOW, ch, _move(3, 1))
    (row,) = written
    assert (row["namespace"], row["memory_id"], row["label_set_id"]) == (SHADOW, FACT, HR[0])
    assert tuple(row["input_namespaces"]) == HR[1], reader
    await ch.execute(_row("memory", SHADOW, int(row["version"]), HR))
    _reads(monkeypatch, HR[0])
    assert await _served(monkeypatch, ch) == _RETIRED


async def test_a_version_reinstated_under_the_heads_label_keeps_its_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]]
) -> None:
    """The rollback takes back a revision's text alone: the version it reinstates holds
    the head's label, so it admits no reader the turns' label did not, and keeps every
    link."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, LEGAL, False), (3, LEGAL, False)))
    await _apply(SHADOW, ch, _move(3, 1))
    (row,) = written
    await ch.execute(_row("memory", SHADOW, int(row["version"]), LEGAL))
    _reads(monkeypatch, LEGAL[0])
    assert await _served(monkeypatch, ch) == _KEPT_LINKS


async def test_a_shadow_row_removed_beside_the_namespaces_version_serves_no_old_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]]
) -> None:
    """The fact was the namespace's at the instant; a labelled revision after it stored the
    same memory in the shadow, with a turn its capture read under `legal`, and retired the
    namespace's version. The rollback reinstates the namespace's version, which retires no
    link, and removes the shadow's. A later write reading `ops` revises the key back into
    the shadow under the same id, which a reader of `ops` who reads neither `legal` nor
    `hr` reads. Fails when the shadow's link to the turn stays live, which that revision
    then reads under `ops`."""
    ch = _world(
        tmp_path,
        *_versions(NS, (1, UNLABELLED, False), (2, UNLABELLED, True)),
        *_versions(SHADOW, (3, LEGAL, False)),
    )
    retired = AsyncMock(wraps=apart_turns.retire_turn_links)
    monkeypatch.setattr(apart_turns, "retire_turn_links", retired)
    await _apply(NS, ch, _move(2, 1))
    retired.assert_not_called()
    await _apply(SHADOW, ch, _move(3, 0))
    reinstated, removed = written
    assert (reinstated["namespace"], reinstated["tombstoned_at"]) == (NS, None)
    assert (removed["namespace"], removed["memory_id"]) == (SHADOW, FACT)
    assert removed["tombstoned_at"] is not None and removed["label_set_id"] == LEGAL[0]
    for row in (_row("memory", SHADOW, 5, OPS), _row("memory", NS, 6, tombstoned=True)):
        await ch.execute(row)
    _reads(monkeypatch, OPS[0])
    assert await _served(monkeypatch, ch) == _RETIRED


async def test_links_that_cannot_be_retired_leave_the_batch_unwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]]
) -> None:
    """Fails closed: a retirement that fails stops the batch before its write, so no
    reader is served the turns under the wider label."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))

    async def refused(*_a: Any, **_k: Any) -> int:
        raise RuntimeError("the backend is unavailable")

    monkeypatch.setattr(apart_turns, "retire_turn_links", refused)
    with pytest.raises(RuntimeError, match="unavailable"):
        await _apply(SHADOW, ch, _move(3, 1))
    assert written == []


async def test_a_person_erasure_still_finds_the_turns_of_retired_links(
    tmp_path: Path, written: list[dict[str, Any]]
) -> None:
    """A person erasure of the fact deletes the turns its links name, retired ones too
    (`apart_turns.linked`): the turn stays in the shadow, where only the erasure reaches
    it."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))
    await _apply(SHADOW, ch, _move(3, 1))
    end = [((SHADOW, "a", "alice", "-", "fact"), 10**18)]
    found = await apart_turns.linked("o", end, ch=ch)
    assert found[SHADOW].evidence_ids == sorted([TURN_APART, TURN_HOME, SOURCE])


async def test_a_person_erasure_finds_the_turn_of_a_retired_link_after_a_merge(
    tmp_path: Path, written: list[dict[str, Any]]
) -> None:
    """The links' sort key holds no memory id, so a merge keeps one row of each link: the
    tombstone, which still names the memory and the turn."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))
    await _apply(SHADOW, ch, _move(3, 1))
    await ch.execute("OPTIMIZE TABLE loom.memory_belief_sources FINAL")
    left = await ch.query_all(
        "SELECT toString(memory_id) AS mid, tombstoned_at FROM loom.memory_belief_sources"
        f" WHERE evidence_id = '{TURN_APART}'"
    )
    assert [(r["mid"], r["tombstoned_at"] is not None) for r in left] == [(FACT, True)]
    end = [((SHADOW, "a", "alice", "-", "fact"), 10**18)]
    found = await apart_turns.linked("o", end, ch=ch)
    assert TURN_APART in found[SHADOW].evidence_ids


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
    The head stays, and so do its links. A removal's batch alike. The tombstones' delete
    runs inside its journal path (`rollback.links_back`), or the strict guard refuses it."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))
    census_guard(ch)
    monkeypatch.setattr(store, "insert_versions_over_heads", AsyncMock(side_effect=refusal))
    with pytest.raises(answered):
        await _apply(SHADOW, ch, _move(3, 1))
    with pytest.raises(answered):
        await _apply(SHADOW, ch, _move(3, 0))
    _reads(monkeypatch, LEGAL[0])
    assert _opened(await _served(monkeypatch, ch)) == _opened(_KEPT_LINKS)


async def _sent_then_lost(batch: Any, read: Any, *, on_send: Any, **_: Any) -> int:
    on_send()
    raise RuntimeError("the answer was lost")


async def _committed_then_failed(batch: Any, read: Any, *, on_commit: Any, **_: Any) -> int:
    on_commit()
    raise RuntimeError("a follow-up failed after the commit")


async def _commit_answer_lost(batch: Any, read: Any, **_: Any) -> int:
    raise pg.PostgresUnavailableError("the commit's answer was lost", outcome_unknown=True)


@pytest.mark.parametrize(
    ("write", "raised"),
    [
        (_sent_then_lost, RuntimeError),
        (_committed_then_failed, RuntimeError),
        (_commit_answer_lost, pg.PostgresUnavailableError),
    ],
    ids=["sent past admission", "commit answered", "commit answer lost"],
)
async def test_a_write_that_may_have_landed_leaves_its_links_retired(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    written: list[dict[str, Any]],
    write: Any,
    raised: type[Exception],
) -> None:
    """A write that fails once a row of it may have landed leaves the links it retired
    retired: on ClickHouse its insert passed admission; under Postgres its commit answered
    before a later step failed, or the commit was sent and its answer lost. Restoring them
    would serve them over a version that landed under another label."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))
    monkeypatch.setattr(store, "insert_versions_over_heads", write)
    with pytest.raises(raised):
        await _apply(SHADOW, ch, _move(3, 1))
    _reads(monkeypatch, LEGAL[0])
    assert await _served(monkeypatch, ch) == _RETIRED


async def test_a_link_left_live_above_its_tombstone_is_retired_by_the_next_apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    written: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A restoration that writes a link live above its tombstone and fails to delete the
    tombstone leaves the deep pass serving the link; the write's own refusal reaches the
    caller, and the failure is logged. The next apply takes the link as live and tombstones
    it above both, so once that apply commits, every reader answers it retired, the deep
    pass included."""
    ch = _world(tmp_path, *_versions(SHADOW, (1, HR, False), (3, LEGAL, False)))
    refused = pg_memory.AdmissionContendedError("the memory changed while it was read")
    _refusing(monkeypatch, refused)
    deletes = AsyncMock(side_effect=[TimeoutError("the delete timed out"), 0])
    monkeypatch.setattr(apart_turns, "mutate_org", deletes)
    with caplog.at_level(logging.WARNING, logger=rollback.__name__):
        with pytest.raises(pg_memory.AdmissionContendedError):
            await _apply(SHADOW, ch, _move(3, 1))
    assert "links were not restored" in caplog.text
    committed = _refusing(monkeypatch)
    await _apply(SHADOW, ch, _move(3, 1))
    (row,) = committed
    await ch.execute(_row("memory", SHADOW, int(row["version"]), HR))
    _reads(monkeypatch, HR[0])
    assert await _served(monkeypatch, ch) == _RETIRED


@pytest.mark.parametrize("erased", ["the links", "the memory"])
async def test_a_restoration_writes_no_link_an_erasure_took_since(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]], erased: str
) -> None:
    """An erasure between the retirement and the refused write's restoration deletes the
    memory's links, or its rows: no link of it is written live again, where no census
    would find it."""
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
    live = await ch.query_all(
        "SELECT count() AS n FROM loom.memory_belief_sources"
        f" WHERE evidence_id = '{TURN_APART}' AND tombstoned_at IS NULL"
        " AND created_at > '2024-10-03 00:00:00'"
    )
    assert live == [{"n": 0}]


async def test_a_link_of_the_retirements_own_second_is_retired_and_restored_above_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link written in the second its retirement runs in gets a tombstone a second above
    it, and its restoration a second above that, so the latest version decides before and
    after a merge."""
    now = datetime.fromisoformat(_APART_LINKED)
    monkeypatch.setattr(apart_turns, "naive_utc_now_seconds", lambda: now)
    ch = _world(tmp_path, *_versions(SHADOW, (3, LEGAL, False)))
    retired = await apart_turns.retire_turn_links("o", SHADOW, {("fact", FACT)}, ch=ch)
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
    """A restoration deletes only the tombstones its retirement wrote: a link another write
    retired since stays retired."""
    ch = _world(tmp_path, *_versions(SHADOW, (3, LEGAL, False)))
    retired = await apart_turns.retire_turn_links("o", SHADOW, {("fact", FACT)}, ch=ch)
    (tomb,) = retired
    again = {**tomb, "created_at": tomb["created_at"] + timedelta(seconds=5)}
    await ch.insert("loom.memory_belief_sources", [again])
    await apart_turns.restore_turn_links("o", SHADOW, retired, ch=ch)
    _reads(monkeypatch, LEGAL[0])
    assert await _served(monkeypatch, ch) == _RETIRED


def _version(
    label: tuple[int, tuple[str, ...]],
    *,
    removed: tuple[str, ...] = (),
    memory_id: str = FACT,
    tombstoned: bool = False,
) -> Any:
    return memory_head(
        org="o",
        namespace=SHADOW,
        agent="a",
        user_id="alice",
        memory_key="fact",
        memory_type="semantic",
        memory_id=memory_id,
        version=1,
        value="v",
        input_namespaces=list(label[1]),
        reach_removed=list(removed),
        label_set_id=label[0],
        tombstoned_at=datetime(2024, 10, 3) if tombstoned else None,
    )


def test_which_reinstated_versions_keep_their_memorys_links() -> None:
    """A version keeps the links when its label holds every entry and removal of the
    head's, and the head's label set where that carries items; a deletion and another
    memory keep none."""
    hr, legal, kept = _version(HR), _version(LEGAL), _version(KEPT)
    assert keeps_turn_links(legal, legal) and keeps_turn_links(legal, hr)
    assert not keeps_turn_links(hr, legal) and not keeps_turn_links(hr, kept)
    dropped = _version(HR, removed=("legal#0:no_reach",))
    assert keeps_turn_links(dropped, hr) and not keeps_turn_links(hr, dropped)
    assert not keeps_turn_links(_version(HR, tombstoned=True), hr)
    other = "00000000-0000-0000-0000-0000000000a2"
    assert not keeps_turn_links(_version(HR, memory_id=other), hr)
    # A label that carries items is named by its entries and its item set: another set over
    # the same entries holds other items.
    items = label_scope.label_identity(HR[1], 5)
    with_items, other_items = _version((items, HR[1])), _version((items + 1, HR[1]))
    assert keeps_turn_links(with_items, with_items) and not keeps_turn_links(hr, with_items)
    assert not keeps_turn_links(other_items, with_items)
