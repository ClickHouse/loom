"""A memory's readers are never served the turns a capture stored beside it in the derived
shadow under a label the memory no longer holds. `memory.evidence`, `memory.ask`'s deep
pass and search's source passages follow a memory's links by its id and judge a turn by
the memory row alone, since `loom.memory_evidence` has no label column, so every write
that stores the id in the shadow under a label admitting more readers retires the links
to those turns (`apart_turns.retire_links`), before its insert and again after it:

- the declassify writer (`declassify_places.place`, which a labelled row's disclosure
  shares), whose row stays in the shadow with fewer namespaces or moves to the target and
  may come back under another label;
- memory.set (`set_commit._store_label_state`, `write._after_stored`) and a revision by id
  (`update._land_revision`) whose row drops the kept entry of a version it is written over
  in the shadow under its id: the version it is served, or the head it lands on, a deleted
  one too. A kept row's disclosure copies it over memory.set, so a copy into the shadow is
  such a revision; a copy into the target, or one refused, leaves the kept row's links.
  memory.set served the target's version also retires them when it lands on a head in the
  shadow whose label it reads wider, a version a writer under the other name deleted;
- a rollback (`namespace_rollback.apply_rollback`), a restore
  (`snapshot_rows.insert_version_rows`, by `ShadowHeads`) and a copy rule's copy
  (`copy_ops.copy_one`), which put back a stored version, when its label leaves out an
  entry, a removal or an item of the head it replaces, or that head holds another id
  (`labels.links_wider`, `labels.links_retired`). Links name a key and an id, not an
  identity, so a restore's row, memory.set's and a copy's that carry an id onto no head
  at their identity are judged by every head of the id under its key at the others,
  read again before a restore's batch, and retire the links of an id the shadow holds
  no version of (`labels.landings_wider`, `ShadowHeads.widened`).

A capture or a repair that links a row stored apart reads the row again once its links
are in and retires them when the row's head no longer stands for the version it linked:
that version, or a later one under the same label, which keeps the links, and not one the
key holds a newer live version of in the target, nor one beside a head of the id at
another identity that reads the links wider (`evidence.unlink_moved`,
`labels.stands_for`). The repair links a row only while its
head stands for the version the capture stored, a later version under the same label
included (`projection_failures._retry_apart_links`). A link to a turn of the target, a
person erasure's read of the links, the tombstones' columns and every failure to retire,
with the bound its repair retires by, are checked too. The cases that run statements run
them on clickhouse-local."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock

import pytest

from server.auth.namespace_labels import LabelStateUnavailable
from server.core import ch as ch_module
from server.core import diagnostics, jobs, label_scope, request_work
from server.core.errors import PreconditionFailedError
from server.core.label_scope import ItemRef, LabelScope, RequestedRow
from server.core.pg import PostgresUnavailableError
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_lifecycle import MemoryEvidenceInput
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app import (
    blacklist_guard,
    declassify_places,
    disclose_row,
    evidence,
    evidence_reads,
    set_commit,
    snapshot_rows,
    update,
)
from server.memory.app import labels as app_labels
from server.memory.app import namespace_rollback as rb
from server.memory.app import projection_failures as pf
from server.memory.app.deep_evidence import fetch_raw_evidence
from server.memory.app.extract import evidence as extract_evidence
from server.memory.app.extract.evidence import ApartLink
from server.memory.app.search import payload
from server.memory.app.search.named_memories import latest_links_sql
from server.memory.domain import labels as label_rules
from server.memory.domain.labels import LabelSet
from server.memory.domain.protection import MemoryProtectedError
from server.memory.domain.rollback import RollbackAction, RollbackPlan
from server.memory.domain.search_types import RowKey
from server.memory.store import apart_turns
from server.memory.store.declassify import Selected
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.store.reads import get_by_key, memory_rows_by_identity_keys
from server.memory.store.rows import Identity, build_memory_version_row
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, migration, run
from tests.unit.memory_rows import memory_head

needs_ch = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

NS = "ns"
SHADOW = "ns~derived"
FACT = "00000000-0000-0000-0000-0000000000a1"
# The turn the capture stored beside the fact in the shadow, read under its label, and the
# turn of the namespace an earlier capture that restated the key stored there.
TURN_APART = "00000000-0000-0000-0000-0000000000e1"
TURN_HOME = "00000000-0000-0000-0000-0000000000e2"
# A later capture's turn stored beside the fact, whose link lands while a write narrows it.
TURN_LATE = "00000000-0000-0000-0000-0000000000e3"
# The turn of a capture after that, which links a version that stands.
TURN_NEXT = "00000000-0000-0000-0000-0000000000e4"
# A source memory a consolidation link names: no turn.
SOURCE = "00000000-0000-0000-0000-0000000000f1"
APART_TEXT = "the turn read under legal"
HOME_TEXT = "the namespace turn"
# The fact's label set as captured, `legal` and `hr` (for a kept row, `hr` and Alice's kept
# entry); `hr` alone once `legal` (or the kept entry) is dropped; and `ops`, the label of a
# later revision after the fact moved to the namespace.
CAPTURED, HR_ONLY, OPS = 7, 9, 11
KEPT_ENTRIES = ["hr#0", "user:alice#kept"]
# The clock the tombstones are written at, after every link but the one dated ahead of it.
NOW = datetime(2024, 10, 5, 8, 0, 0)
LINKED_AT = datetime(2024, 10, 2, 8, 0, 0)
# The writer's clock when it records a links retirement for repair: that failure's bound.
RECORDED_AT = datetime(2024, 10, 2, 8, 0, 30)


def _memory(namespace: str, version: int, label: int = 0, *, tombstoned: bool = False) -> str:
    tomb = "'2024-10-03 08:00:00'" if tombstoned else "NULL"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, memory_id, source_class, content_sha256, actor,"
        " label_set_id, tombstoned_at) VALUES"
        f" ('o', '{namespace}', 'a', 'alice', '-', 'fact', 'semantic', 'v', {version},"
        f" '{FACT}', 'extracted', '{'b' * 64}', 'human:alice@x.io', {label}, {tomb})"
    )


def _link(
    evidence_id: str,
    at: str,
    support: str = "extracted_from",
    *,
    key: str = "fact",
    memory_id: str = FACT,
) -> str:
    return (
        "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
        " evidence_id, support_type, char_start, char_end, created_at) VALUES"
        f" ('o', '{SHADOW}', '{key}', '{memory_id}', '{evidence_id}', '{support}', 3, 10,"
        f" '{at}')"
    )


def _turn(namespace: str, evidence_id: str, content: str) -> str:
    return (
        "INSERT INTO loom.memory_evidence (evidence_id, org, namespace, agent, user_id,"
        " role, content, content_sha256, observed_at, source_class) VALUES"
        f" ('{evidence_id}', 'o', '{namespace}', 'a', 'alice', 'user', '{content}', '',"
        " '2024-10-01 08:00:00', 'extracted')"
    )


def _world(path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    """Alice's fact stored in the shadow under the captured label, linked in the shadow to
    the turn its capture stored there, to a turn of the namespace and to a source memory,
    and a later turn stored beside it that no link names yet. Every statement a writer
    runs without a client named runs here, and tombstones are written at `NOW`."""
    ch = KeptCH(
        path,
        ddl("memory"),
        ddl("memory_versions"),
        ddl("memory_belief_sources"),
        ddl("memory_evidence"),
        ddl("memory_chunk_sources"),
        _memory(SHADOW, 1, CAPTURED),
        _link(TURN_APART, "2024-10-01 08:00:00"),
        _link(TURN_HOME, "2024-10-01 09:00:00"),
        _link(SOURCE, "2024-10-01 10:00:00", "derived_from"),
        _turn(SHADOW, TURN_APART, APART_TEXT),
        _turn(NS, TURN_HOME, HOME_TEXT),
        _turn(SHADOW, TURN_LATE, "the later turn"),
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(apart_turns, "naive_utc_now_seconds", lambda: NOW)
    monkeypatch.setattr(evidence, "naive_utc_now", lambda: LINKED_AT)
    monkeypatch.setattr(declassify_places.labels, "naive_utc_now", lambda: RECORDED_AT)
    return ch


def _selected() -> Selected:
    return Selected(
        table="loom.memory",
        key=(SHADOW, "a", "alice", "-", "fact"),
        version=1,
        id=FACT,
        title="fact",
        input_namespaces=("hr#0", "legal#0"),
        reach_removed=(),
        label_set_id=CAPTURED,
        run="",
        writer="human:alice@x.io",
        written_at=datetime(2024, 10, 1),
        first_written_at=datetime(2024, 10, 1),
    )


def _label(*entries: str) -> LabelSet:
    return LabelSet(entries=entries, reach_removed=(), writer_rule="person", writer_kind="person")


def _writer(
    monkeypatch: pytest.MonkeyPatch,
    ch: Any,
    done: list[str],
    *,
    meanwhile: str = "",
    moved_to: int = 0,
) -> None:
    """The declassify writer over `ch`, its version write, its supersede and what follows
    them recorded in `done` in place of the memory store's; `meanwhile`, a statement that
    lands right before the write: a capture's link stored then; `moved_to`, the version of
    the key live in the namespace, none for 0."""
    head = SimpleNamespace(
        org="o",
        namespace=SHADOW,
        agent="a",
        user_id="alice",
        session_id="-",
        memory_key="fact",
        memory_id=FACT,
        version=1,
        tombstoned_at=None,
    )

    target = SimpleNamespace(**{**vars(head), "namespace": NS, "version": moved_to})

    async def heads(keys: Any, **kw: Any) -> dict[Any, Any]:
        found = {k: head for k in keys if k[1] == SHADOW}
        return {**found, **{k: target for k in keys if k[1] == NS and moved_to}}

    async def written(*a: Any, **kw: Any) -> None:
        if meanwhile:
            await ch.execute(meanwhile)
        kw["on_commit"]()
        done.append("written")

    async def superseded(*a: Any, **kw: Any) -> None:
        done.append("superseded")

    async def after(*a: Any, **kw: Any) -> None:
        return None

    repo = declassify_places.memory_repo
    monkeypatch.setattr(declassify_places, "get_client", lambda: ch)
    monkeypatch.setattr(repo, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(repo, "build_memory_version_row", lambda head, **kw: dict(kw))
    monkeypatch.setattr(repo, "insert_versions_over_heads", written)
    monkeypatch.setattr(declassify_places, "next_version", lambda: 2)
    monkeypatch.setattr(declassify_places, "version_over", lambda head: head.version + 1)
    monkeypatch.setattr(declassify_places.labels, "supersede_other_name", superseded)
    monkeypatch.setattr(declassify_places.labels, "relabel_in_place", after)
    monkeypatch.setattr(declassify_places, "queue_written", after)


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


async def _linked(ch: KeptCH) -> list[str]:
    """The evidence ids of the fact's live links, as `memory.evidence` reads them for its
    row in the shadow under the request's labels."""
    asked = MemoryEvidenceInput(org="o", namespace=NS, agent="a", memory_key="fact")
    row = RowKey(SHADOW, "a", "alice", "-", "fact")
    links = await evidence_reads._belief_links(ch, asked, FACT, row, WHOLE_NAMESPACE)
    return sorted(str(link["eid"]) for link in links)


async def _live_links(ch: KeptCH, key: str = "fact", memory_id: str = FACT) -> list[str]:
    """The evidence ids of the links of the fact, or of the memory `memory_id` under `key`,
    that the retirements left live under the shadow and its target, as the readers find
    them before they judge them by the memory's newest version: the latest row of each name
    and turn (`named_memories.latest_links_sql`) that names the memory and is no
    tombstone."""
    columns = "evidence_id, memory_id, tombstoned_at IS NOT NULL AS tombstoned"
    where = f"org = 'o' AND namespace IN ('{NS}', '{SHADOW}') AND memory_key = '{key}'"
    rows = await ch.query_all(
        f"SELECT DISTINCT toString(evidence_id) AS eid FROM ({latest_links_sql(columns, where)})"
        f" WHERE memory_id = '{memory_id}' AND NOT tombstoned"
    )
    return sorted(str(r["eid"]) for r in rows)


async def _served(monkeypatch: pytest.MonkeyPatch, ch: KeptCH) -> dict[str, Any]:
    """What each reader of the fact's links serves of its turns: the turns `memory.evidence`
    reads its links to (by evidence id), the deep pass's turns and the source passage."""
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
        "linked": await _linked(ch),
        "deep": sorted(t.content for t in turns),
        "passage": [p.text for p in passages.values()],
    }


# What the fact serves once its links to the turns stored apart are retired: the turn of
# the namespace, and the source memory's link, which names no turn.
_KEPT = {"linked": [TURN_HOME, SOURCE], "deep": [HOME_TEXT], "passage": [HOME_TEXT]}
_ALL_LINKS = sorted([TURN_APART, TURN_HOME, SOURCE])


async def _refused(*a: Any, **kw: Any) -> None:
    raise RuntimeError("the backend is unavailable")


def _nothing() -> None:
    """A callback an insert funnel stand-in calls in place of one its caller left out."""


# --- the declassify writer -------------------------------------------------------------


@needs_ch
async def test_a_row_left_in_the_shadow_serves_no_turn_its_dropped_label_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`legal` is dropped and the row stays in the shadow under `hr` alone: a reader of `hr`
    who does not read `legal` reads the row. Fails when the row's links to the turn its
    capture stored apart stay live, which every reader then opens through the row."""
    ch = _world(tmp_path, monkeypatch)
    done: list[str] = []
    _writer(monkeypatch, ch, done)
    landed = await declassify_places.place("o", NS, _selected(), _label("hr#0"), lambda: None)
    assert landed is None and done == ["written"]
    await ch.execute(_memory(SHADOW, 2, HR_ONLY))
    _reads(monkeypatch, HR_ONLY)
    assert await _served(monkeypatch, ch) == _KEPT


@needs_ch
async def test_a_row_moved_out_and_revised_back_under_another_label_serves_no_old_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The label empties, so the row moves to the namespace; a later write that reads `ops`
    revises the key, which stores its next version in the shadow under the same id. A
    reader of `ops` who reads neither `legal` nor `hr` reads it. Fails when the row's links
    to the turn stored apart stay live, which the revision then reads under `ops`."""
    ch = _world(tmp_path, monkeypatch)
    done: list[str] = []
    _writer(monkeypatch, ch, done)
    moved = await declassify_places.place("o", NS, _selected(), _label(), lambda: None)
    assert moved is not None and done == ["written", "superseded"]
    for row in (
        _memory(NS, 2),
        _memory(SHADOW, 3, CAPTURED, tombstoned=True),
        _memory(SHADOW, 4, OPS),
        _memory(NS, 5, tombstoned=True),
    ):
        await ch.execute(row)
    _reads(monkeypatch, OPS)
    assert await _served(monkeypatch, ch) == _KEPT


@needs_ch
async def test_a_link_stored_while_the_writer_writes_is_retired_once_the_row_is_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A capture links the fact to a later turn after the writer's first retirement read
    its links and before its version is written, and the capture's own recheck read the
    version before it. Fails when the writer retires only before its write, which leaves
    that link live under the narrower label."""
    ch = _world(tmp_path, monkeypatch)
    done: list[str] = []
    _writer(monkeypatch, ch, done, meanwhile=_link(TURN_LATE, "2024-10-02 08:00:00"))
    await declassify_places.place("o", NS, _selected(), _label("hr#0"), lambda: None)
    assert done == ["written"]
    await ch.execute(_memory(SHADOW, 2, HR_ONLY))
    _reads(monkeypatch, HR_ONLY)
    assert await _served(monkeypatch, ch) == _KEPT


@needs_ch
@pytest.mark.parametrize("failing", ["relabel", "heard", "insert"])
async def test_a_writer_whose_step_after_the_write_fails_still_retires_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """A capture links the fact while the writer writes, and the relabel of the row's
    vectors after the write fails, or the insert's own step once the row is in (its
    hearing of evidence, or under Postgres its publication), or the insert itself once
    sent, when the row may be in. Fails when the second retirement is skipped with it: the
    link stays live under `hr`; when an insert not confirmed in records no
    `memory_belief_sources_retire` failure, whose repair covers a row that lands after the
    retirement; or when a row confirmed in records one."""
    ch = _world(tmp_path, monkeypatch)
    late = _link(TURN_LATE, "2024-10-02 08:00:00")
    _writer(monkeypatch, ch, [], meanwhile=late)
    recorded = _recorder(monkeypatch)
    if failing == "relabel":
        monkeypatch.setattr(declassify_places.labels, "relabel_in_place", _refused)
    else:

        async def lost(*a: Any, **kw: Any) -> None:
            kw["on_send"]()
            await ch.execute(late)
            if failing == "heard":
                kw["on_commit"]()
                raise RuntimeError("the backend is unavailable once the row was in")
            raise RuntimeError("the backend is unavailable once the insert was sent")

        monkeypatch.setattr(declassify_places.memory_repo, "insert_versions_over_heads", lost)
    with pytest.raises(RuntimeError, match="unavailable"):
        await declassify_places.place("o", NS, _selected(), _label("hr#0"), lambda: None)
    await ch.execute(_memory(SHADOW, 2, HR_ONLY))
    _reads(monkeypatch, HR_ONLY)
    assert await _served(monkeypatch, ch) == _KEPT
    assert recorded == ([_unconfirmed("governance.declassify")] if failing == "insert" else [])


@needs_ch
async def test_a_row_left_live_beside_a_newer_version_in_the_namespace_serves_no_old_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fact moved to the namespace at version 2 and the supersede of its shadow version
    failed, so the shadow version stayed live and a capture linked a turn to it after the
    move's retirements. The next confirm finds the namespace's version newer and supersedes
    the shadow one unwritten; a later write stores the key in the shadow again under `hr`
    with the same id. Fails when that skip leaves the shadow version's links live, which
    the later version reads."""
    ch = _world(tmp_path, monkeypatch)
    await ch.execute(_memory(NS, 2))
    done: list[str] = []
    _writer(monkeypatch, ch, done, moved_to=2)
    assert await declassify_places.place("o", NS, _selected(), _label(), lambda: None) is None
    assert done == ["superseded"]
    await ch.execute(_memory(SHADOW, 3, HR_ONLY))
    _reads(monkeypatch, HR_ONLY)
    assert await _served(monkeypatch, ch) == _KEPT


async def test_links_that_cannot_be_retired_leave_a_row_left_behind_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails closed: on the skip path too, a retirement that fails refuses the confirm
    before the shadow version is superseded, so the next confirm retires its links."""
    done: list[str] = []
    _writer(monkeypatch, object(), done, moved_to=2)
    monkeypatch.setattr(apart_turns, "retire_links_of", _refused)
    with pytest.raises(RuntimeError, match="unavailable"):
        await declassify_places.place("o", NS, _selected(), _label(), lambda: None)
    assert done == []


def _recorder(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The projection failures recorded from here on, in place of their store."""
    recorded: list[dict[str, Any]] = []

    async def record(**kw: Any) -> str:
        recorded.append(kw)
        return "f1"

    monkeypatch.setattr(pf, "record_projection_failure", record)
    return recorded


def _unconfirmed(op: str, *, agent: str = "a", user_id: str = "alice") -> dict[str, Any]:
    """The `memory_belief_sources_retire` failure a write sent and not confirmed in records
    for the fact once its second retirement ran, under the identity its row names."""
    return {
        "org": "o",
        "namespace": SHADOW,
        "agent": agent,
        "projection": pf.LINKS_RETIRE,
        "source_operation": op,
        "source_resource_id": FACT,
        "memory_keys": ["fact"],
        "error": declassify_places.labels.UNCONFIRMED,
        "payload": {"memory_ids": [FACT], "through": RECORDED_AT.isoformat()},
        "user_id": user_id,
        "ch": ANY,
    }


@pytest.mark.parametrize(
    ("authority", "sent", "error", "again"),
    [
        ("clickhouse", False, AdmissionContendedError("the memory changed"), False),
        ("clickhouse", True, RuntimeError("the insert's answer was lost"), True),
        ("postgres", True, AdmissionContendedError("the write policy changed"), False),
        ("postgres", True, PreconditionFailedError("an erasure landed"), False),
        ("postgres", True, PostgresUnavailableError("lost", outcome_unknown=True), True),
    ],
    ids=["refused_before_send", "sent", "commit_refused", "commit_failed", "answer_lost"],
)
async def test_only_a_write_that_may_have_sent_its_rows_retires_and_records_again(
    monkeypatch: pytest.MonkeyPatch, authority: str, sent: bool, error: Exception, again: bool
) -> None:
    """A write refused before its insert was sent, or by a Postgres commit that raised and
    so wrote nothing, is not retired again and records nothing; one whose ClickHouse insert
    was sent, or whose Postgres commit's answer was lost, is retired again and recorded as
    not confirmed in. Fails when a refusal is recorded, whose repair would retire a later
    capture's links of a version that stands, or when a write that may be in is not."""
    retired: list[list[tuple[str, str]]] = []

    async def retire(org: str, shadow: str, rows: list[Any], **kw: Any) -> list[Any]:
        retired.append(list(rows))
        return []

    monkeypatch.setattr(apart_turns, "retire_links_of", retire)
    monkeypatch.setattr(app_labels.pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(app_labels, "naive_utc_now", lambda: RECORDED_AT)
    recorded = _recorder(monkeypatch)
    row = build_memory_version_row(_stored(2, ("hr#0",), HR_ONLY), version=2)
    with pytest.raises(type(error)):
        async with app_labels.links_retired([row], op="namespace.restore") as landing:
            if sent:
                landing.send()
            raise error
    assert retired == [[("fact", FACT)]] * (2 if again else 1)
    assert recorded == ([_unconfirmed("namespace.restore")] if again else [])


@needs_ch
async def test_a_second_retirement_that_fails_is_recorded_and_repaired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writer's retirement once the row is in fails: the confirm stands, a
    `memory_belief_sources_retire` failure names the row, and its repair retires the link
    a capture wrote while the writer wrote. Fails when the failure raises from the writer,
    is not recorded, or its repair leaves the link live."""
    ch = _world(tmp_path, monkeypatch)
    _writer(monkeypatch, ch, [], meanwhile=_link(TURN_LATE, "2024-10-02 08:00:00"))
    retire = apart_turns.retire_links_of
    calls: list[str] = []

    async def second_fails(*a: Any, **kw: Any) -> list[Any]:
        calls.append("retire")
        if len(calls) == 2:
            raise RuntimeError("the backend is unavailable")
        return await retire(*a, **kw)

    monkeypatch.setattr(apart_turns, "retire_links_of", second_fails)
    recorded = _recorder(monkeypatch)
    landed = await declassify_places.place("o", NS, _selected(), _label("hr#0"), lambda: None)
    assert landed is None and calls == ["retire", "retire"]
    (failure,) = recorded
    assert {k: failure[k] for k in ("org", "namespace", "agent", "projection", "user_id")} == {
        "org": "o",
        "namespace": SHADOW,
        "agent": "a",
        "projection": pf.LINKS_RETIRE,
        "user_id": "alice",
    }
    assert (failure["memory_keys"], failure["payload"]) == (
        ["fact"],
        {"memory_ids": [FACT], "through": RECORDED_AT.isoformat()},
    )
    await ch.execute(_memory(SHADOW, 2, HR_ONLY))
    assert TURN_LATE in await _live_links(ch)
    monkeypatch.setattr(apart_turns, "retire_links_of", retire)
    repair = pf.ProjectionFailureRow(
        failure_id="00000000-0000-0000-0000-0000000000c2",
        org="o",
        namespace=SHADOW,
        agent="a",
        projection=pf.LINKS_RETIRE,
        source_operation="governance.declassify",
        source_resource_id=FACT,
        memory_keys=["fact"],
        error_type="RuntimeError",
        error_message="the backend is unavailable",
        payload=failure["payload"],
    )
    result = await _retried(monkeypatch, ch, repair)
    assert (result.retried, result.resolved, result.abandoned) == (True, True, False)
    _reads(monkeypatch, HR_ONLY)
    assert await _served(monkeypatch, ch) == _KEPT


@needs_ch
@pytest.mark.parametrize(
    "late_at",
    [
        "2024-10-02 08:00:00",  # before the writer recorded the failure
        "2024-10-02 08:01:00",  # after it, within another replica's clock skew
        "2024-10-02 08:01:30",  # at the bound, `LINKS_RETIRE_MARGIN_S` after it
    ],
)
async def test_a_failed_retirements_repair_retires_only_the_links_written_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late_at: str
) -> None:
    """A `memory_belief_sources_retire` failure its writer recorded at `RECORDED_AT` is
    repaired after a later capture linked a version that stands to its own turn, a second
    past the bound. Fails when the repair retires that link too, which loses evidence no
    wider label ever read, or leaves live a link written by the bound, a stamp from a clock
    ahead of the writer's included."""
    ch = _world(tmp_path, monkeypatch)
    await ch.execute(_turn(SHADOW, TURN_NEXT, "the next capture turn"))
    await ch.execute(_link(TURN_LATE, late_at))
    await ch.execute(_link(TURN_NEXT, "2024-10-02 08:01:31"))
    repair = pf.ProjectionFailureRow(
        failure_id="00000000-0000-0000-0000-0000000000c3",
        org="o",
        namespace=SHADOW,
        agent="a",
        projection=pf.LINKS_RETIRE,
        source_operation="governance.declassify",
        source_resource_id=FACT,
        memory_keys=["fact"],
        error_type="RuntimeError",
        error_message="the backend is unavailable",
        payload={"memory_ids": [FACT], "through": RECORDED_AT.isoformat()},
    )
    result = await _retried(monkeypatch, ch, repair)
    assert (result.retried, result.resolved, result.abandoned) == (True, True, False)
    assert await _live_links(ch) == sorted([TURN_HOME, SOURCE, TURN_NEXT])


@needs_ch
@pytest.mark.parametrize("bounded", [True, False])
async def test_a_claimed_retirements_repair_retires_by_the_bound_its_payload_carries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bounded: bool
) -> None:
    """Under the Postgres authority the repair runs a claimed job (`_claimed`), created
    once the failure was recorded. Fails when the repair bounds the retirement by that
    time rather than the payload's, and retires the link a later capture wrote of a
    version that stands; or when a failure that records no bound retires anything rather
    than being given up."""
    ch = _world(tmp_path, monkeypatch)
    await ch.execute(_turn(SHADOW, TURN_NEXT, "the next capture turn"))
    await ch.execute(_link(TURN_LATE, "2024-10-02 08:00:00"))
    await ch.execute(_link(TURN_NEXT, "2024-10-02 08:05:00"))
    payload: dict[str, Any] = {"memory_ids": [FACT]}
    if bounded:
        payload["through"] = RECORDED_AT.isoformat()
    row = pf.projection_failure_row(
        org="o",
        namespace=SHADOW,
        agent="a",
        projection=pf.LINKS_RETIRE,
        source_operation="governance.declassify",
        source_resource_id=FACT,
        memory_keys=["fact"],
        error="the backend is unavailable",
        payload=payload,
        user_id="alice",
    )
    new = pf._new_job(row, intent=False)
    job = jobs.Job(
        org=new.org,
        id=new.id,
        kind=new.kind,
        namespace=new.namespace,
        payload=dict(new.payload),
        attempts=1,
        token=1,
        created_at=NOW,
        deadline=0.0,
        agent=new.agent,
        user_id=new.user_id,
        session_id=new.session_id,
        summary=dict(new.summary),
    )
    claimed = pf._claimed(job)
    assert claimed.created_at == NOW and claimed.job is job
    result = await _retried(monkeypatch, ch, claimed)
    if bounded:
        assert (result.retried, result.resolved, result.abandoned) == (True, True, False)
        assert await _live_links(ch) == sorted([TURN_HOME, SOURCE, TURN_NEXT])
    else:
        assert (result.abandoned, result.reason) == (True, "malformed_payload")
        assert await _live_links(ch) == sorted(
            [TURN_APART, TURN_HOME, SOURCE, TURN_LATE, TURN_NEXT]
        )


@needs_ch
async def test_a_retirements_repair_waits_until_its_clock_is_past_the_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repair run before its clock is past `through` plus `LINKS_RETIRE_MARGIN_S`, or
    right at it, stays open with nothing retired, since a row sent and not confirmed in
    may still land; once past it, it retires. Fails when the repair retires early, so a
    capture's link of the late row, written after the repair ran, stays live."""
    ch = _world(tmp_path, monkeypatch)
    await ch.execute(_link(TURN_LATE, "2024-10-02 08:00:00"))
    repair = pf.ProjectionFailureRow(
        failure_id="00000000-0000-0000-0000-0000000000c5",
        org="o",
        namespace=SHADOW,
        agent="a",
        projection=pf.LINKS_RETIRE,
        source_operation="governance.declassify",
        source_resource_id=FACT,
        memory_keys=["fact"],
        error_type="",
        error_message="the write was sent and not confirmed in",
        payload={"memory_ids": [FACT], "through": RECORDED_AT.isoformat()},
    )
    for at in (datetime(2024, 10, 2, 8, 1, 0), datetime(2024, 10, 2, 8, 1, 30)):
        monkeypatch.setattr(pf, "naive_utc_now", lambda at=at: at)
        result = await _retried(monkeypatch, ch, repair)
        assert (result.retried, result.resolved, result.reason) == (False, False, "pending")
        assert await _live_links(ch) == sorted([TURN_APART, TURN_HOME, SOURCE, TURN_LATE])
    monkeypatch.setattr(pf, "naive_utc_now", lambda: datetime(2024, 10, 2, 8, 1, 31))
    result = await _retried(monkeypatch, ch, repair)
    assert (result.retried, result.resolved, result.abandoned) == (True, True, False)
    assert await _live_links(ch) == sorted([TURN_HOME, SOURCE])


async def test_a_repair_whose_ids_are_not_aligned_with_its_keys_stays_open() -> None:
    """Fails when a failure naming more ids than keys, or fewer, is read by position: a
    row would be linked or retired under another row's key."""
    for projection, keys, named in (
        (pf.LINKS_RETIRE, ["fact"], {"memory_ids": [FACT, SOURCE]}),
        (
            pf.BELIEF_SOURCES_APART,
            ["fact", "other"],
            {"evidence_ids": [TURN_LATE], "memory_ids": [FACT], "versions": {FACT: _at(1)}},
        ),
    ):
        failure = pf.ProjectionFailureRow(
            failure_id="00000000-0000-0000-0000-0000000000c4",
            org="o",
            namespace=SHADOW,
            agent="a",
            projection=projection,
            source_operation="memory.set_from_messages",
            source_resource_id=FACT,
            memory_keys=keys,
            error_type="RuntimeError",
            error_message="x",
            payload=named,
        )
        with pytest.raises(ValueError, match="aligned"):
            if projection == pf.LINKS_RETIRE:
                await pf._retry_links_retire(failure, ch=object())
            else:
                await pf._retry_apart_links(failure, [TURN_LATE], ch=object())


@needs_ch
async def test_a_person_erasure_still_finds_the_turns_of_retired_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person erasure of the fact deletes the turns its links name, retired ones too
    (`apart_turns.linked`): the turn stays in the shadow, where only the erasure reaches
    it."""
    ch = _world(tmp_path, monkeypatch)
    _writer(monkeypatch, ch, [])
    await declassify_places.place("o", NS, _selected(), _label(), lambda: None)
    found = await apart_turns.linked("o", [((SHADOW, "a", "alice", "-", "fact"), 10**18)], ch=ch)
    assert sorted({eid for _session, eid in found[SHADOW].turns}) == _ALL_LINKS


async def test_links_that_cannot_be_retired_leave_the_row_unwritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails closed: a retirement that fails stops the row before its new version, so no
    reader is served the turns under the narrower label."""
    done: list[str] = []
    _writer(monkeypatch, object(), done)
    monkeypatch.setattr(apart_turns, "retire_links_of", _refused)
    with pytest.raises(RuntimeError, match="unavailable"):
        await declassify_places.place(
            "o", NS, _selected(), _label("hr#0"), lambda: done.append("landed")
        )
    assert done == []


# --- the writers that put back a stored version ----------------------------------------


def _stored(version: int, entries: tuple[str, ...], label: int, **cols: Any) -> Any:
    """Alice's fact in the shadow at `version`, under `entries` (label set `label`)."""
    return memory_head(
        **{
            "org": "o",
            "namespace": SHADOW,
            "agent": "a",
            "user_id": "alice",
            "memory_key": "fact",
            "memory_type": "semantic",
            "memory_id": FACT,
            "version": version,
            "value": "v",
            "source_class": "extracted",
            "input_namespaces": list(entries),
            "label_set_id": label,
            **cols,
        }
    )


# The entries of the captured label, and of `ops` added to them.
CAPTURED_ENTRIES = ("hr#0", "legal#0")
OPS_ENTRIES = ("hr#0", "legal#0", "ops#0")
# The fact's head in `_world`: version 1 under `hr` and `legal`.
_CAPTURED_HEAD = _stored(1, CAPTURED_ENTRIES, CAPTURED)


# A label set of `hr` that also carries a document's item, read per item, and the item.
HR_ITEM = 13
DOC = ItemRef("kb-docs", "https://wiki.example.com/p")
# The items of each label set of the cases below.
_ITEMS: dict[int, tuple[ItemRef, ...]] = {CAPTURED: (), HR_ONLY: (), OPS: (), HR_ITEM: (DOC,)}


def _items_of_sets(monkeypatch: pytest.MonkeyPatch) -> list[set[tuple[str, int]]]:
    """The label sets' items as `_ITEMS` holds them, read where a judgement asks: each read
    recorded in the list returned."""
    asked: list[set[tuple[str, int]]] = []

    async def items_of_sets(org: str, wanted: Any) -> dict[Any, Any]:
        asked.append(set(wanted))
        return {(shadow, s): (s, _ITEMS[s]) for shadow, s in wanted}

    monkeypatch.setattr(app_labels, "items_of_sets", items_of_sets)
    return asked


@pytest.mark.parametrize(
    ("head", "put_back", "items", "wider"),
    [
        (_CAPTURED_HEAD, _stored(0, ("hr#0",), HR_ONLY), _ITEMS, True),
        (_CAPTURED_HEAD, _stored(0, ("hr#0", "legal#0"), CAPTURED), _ITEMS, False),
        (_CAPTURED_HEAD, _stored(0, ("hr#0", "legal#0", "ops#0"), OPS), _ITEMS, False),
        (
            _stored(1, ("hr#0",), HR_ONLY, reach_removed=["hr#0:everyone"]),
            _stored(0, ("hr#0",), HR_ONLY),
            _ITEMS,
            True,
        ),
        (
            _stored(1, ("hr#0",), HR_ONLY, memory_id=SOURCE),
            _stored(0, ("hr#0",), HR_ONLY),
            _ITEMS,
            True,
        ),
        (None, _stored(0, ("hr#0",), HR_ONLY), _ITEMS, False),
        (_stored(1, ("hr#0",), HR_ITEM), _stored(0, ("hr#0",), HR_ONLY), _ITEMS, True),
        (_stored(1, ("hr#0",), HR_ONLY), _stored(0, ("hr#0",), HR_ITEM), _ITEMS, False),
        (_stored(1, ("hr#0",), HR_ONLY), _stored(0, ("hr#0",), HR_ITEM), None, True),
    ],
    ids=[
        "entry_left_out",
        "same_label",
        "wider_label",
        "removal_left_out",
        "other_id",
        "new",
        "item_left_out",
        "item_added",
        "items_unread",
    ],
)
def test_a_version_put_back_reads_its_links_wider_only_past_the_heads_label(
    head: Any, put_back: Any, items: dict[int, tuple[ItemRef, ...]] | None, wider: bool
) -> None:
    """Fails when a version put back under a label that leaves out an entry, a removal or
    an item of the head it replaces, or over a head of another id, is not judged to serve
    its links wider, or one whose items are not known is not; or when one under the head's
    label or a narrower reach is."""
    assert label_rules.reads_links_wider(head, put_back, items) is wider


async def test_the_items_of_label_sets_are_read_only_where_entries_do_not_decide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`labels.links_wider` reads the items of the label sets of a pair whose entries and
    removals leave it open, from the row's shadow, and takes those of a label set it is
    given (a write's own, not stored yet). Fails when a version put back without the item
    of the head's label set is not judged wider, when one that adds it is, or when items
    are read for a pair its entries decide."""
    asked: list[set[tuple[str, int]]] = []

    async def items_of_sets(org: str, wanted: Any) -> dict[Any, Any]:
        asked.append(set(wanted))
        return {(SHADOW, s): (s, _ITEMS[s]) for _, s in wanted}

    monkeypatch.setattr(app_labels, "items_of_sets", items_of_sets)
    item_head = _stored(1, ("hr#0",), HR_ITEM)
    pairs = [
        (item_head, build_memory_version_row(_stored(0, ("hr#0",), HR_ONLY), version=2)),
        (_CAPTURED_HEAD, build_memory_version_row(_stored(0, ("hr#0",), HR_ONLY), version=2)),
    ]
    assert await app_labels.links_wider(pairs) == [True, True]
    assert asked == [{(SHADOW, HR_ITEM), (SHADOW, HR_ONLY)}]
    own = build_memory_version_row(_stored(0, ("hr#0",), 17), version=2)
    assert await app_labels.links_wider([(item_head, own)], items={17: (DOC,)}) == [False]
    assert asked[1:] == [{(SHADOW, HR_ITEM)}]


def _rollback(
    monkeypatch: pytest.MonkeyPatch,
    ch: Any,
    put_back: Any,
    done: list[str],
    meanwhile: str = "",
    *,
    lost: bool = False,
    head: Any = _CAPTURED_HEAD,
    others: Sequence[tuple[Any, Any]] = (),
) -> None:
    """A rollback of the shadow that puts `put_back` back over the fact's `head` (by
    default `_CAPTURED_HEAD`), and each version of `others`, (version, head) pairs of other
    keys, over its head, through its own batch write (`namespace_rollback._write`): the
    insert funnel reports the send, stores the fact's version 2 in `ch` under `put_back`'s
    label set, reports it in and is recorded in `done`; `meanwhile`, a statement that
    lands right after the send: a capture's link stored then. `lost`: the insert's answer
    is lost once the row is stored, so it is not reported in."""
    by_key = {"fact": head, **{version.memory_key: over for version, over in others}}

    async def versions(*a: Any, **kw: Any) -> list[Any]:
        return [put_back, *(version for version, _ in others)]

    async def heads(keys: Any, **kw: Any) -> dict[Any, Any]:
        return {k: by_key[k[-1]] for k in keys}

    async def marks(*a: Any, **kw: Any) -> dict[Any, Any]:
        return {}

    async def expiries(*a: Any, **kw: Any) -> dict[Any, int]:
        # No `anonymize` expiry wrote a version of these keys, under either name.
        return {}

    async def insert(rows: list[Any], read: list[Any], **kw: Any) -> int:
        kw.get("on_send", _nothing)()
        if meanwhile:
            await ch.execute(meanwhile)
        await ch.execute(_memory(SHADOW, 2, int(rows[0]["label_set_id"])))
        done.append("written")
        if lost:
            raise RuntimeError("the backend is unavailable once the insert was sent")
        kw.get("on_commit", _nothing)()
        return 0

    monkeypatch.setattr("server.memory.store.fetch_version_rows", versions)
    monkeypatch.setattr("server.memory.store.memory_rows_by_identity_keys", heads)
    monkeypatch.setattr("server.memory.store.conflict_marks", marks)
    monkeypatch.setattr("server.memory.store.anonymized_through", expiries)
    monkeypatch.setattr("server.memory.store.insert_versions_over_heads", insert)
    # The graph settle a written row starts reads tables this world does not hold.
    monkeypatch.setattr(rb.graph_write_marks, "note_rows", lambda rows: None)


async def _roll_back(
    ch: Any, keys: Sequence[str] = ("fact",), *, apart: bool = False
) -> rb.Applied:
    """A rollback of the shadow to version 0 of the fact, or of each of `keys`, over `ch`
    and over the heads at version 1 its plan read; `apart`: as the pass that writes the
    keys the caller is not told of (`roll_back_apart`) applies it. What it counted."""
    actions = [
        RollbackAction(
            agent="a",
            user_id="alice",
            session_id="-",
            memory_key=key,
            action="reinstate",
            version_from=1,
            version_to=0,
        )
        for key in keys
    ]
    applied = rb.Applied()
    await rb.apply_rollback(
        "o",
        SHADOW,
        RollbackPlan(reinstate=actions),
        applied_at=NOW,
        ch=ch,
        applied=applied,
        checked=rb.Checked({}, 0),
        apart=apart,
    )
    return applied


@needs_ch
@pytest.mark.parametrize("lost", [False, True], ids=["answered", "answer_lost"])
async def test_a_rollback_that_puts_back_a_narrower_label_serves_no_turn_of_the_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost: bool
) -> None:
    """The fact's version 0 under `hr` is put back over its head under `hr` and `legal`,
    whose capture linked a turn it stored apart, and a capture links another while the
    rollback writes; its insert answers, or its answer is lost. Fails when the rollback
    writes the narrower label over the links, which every reader of `hr` then opens, or
    retires them only before its write; when its batch write does not report the send to
    the retirement, which then skips the second one for an answer lost; or when it does
    not report the batch in, which records a failure whose repair would retire a later
    capture's links of the version that stands, or records none for an answer lost."""
    ch = _world(tmp_path, monkeypatch)
    recorded = _recorder(monkeypatch)
    done: list[str] = []
    late = _link(TURN_LATE, "2024-10-02 08:00:00")
    _rollback(monkeypatch, ch, _stored(0, ("hr#0",), HR_ONLY), done, late, lost=lost)
    if lost:
        with pytest.raises(RuntimeError, match="unavailable"):
            await _roll_back(ch)
    else:
        await _roll_back(ch)
    assert done == ["written"]
    assert recorded == ([_unconfirmed("namespace.rollback")] if lost else [])
    _reads(monkeypatch, HR_ONLY)
    assert await _served(monkeypatch, ch) == _KEPT


@needs_ch
async def test_a_rollback_that_puts_back_the_heads_label_keeps_its_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a version put back under the label of the head it replaces loses the
    links its readers may open."""
    ch = _world(tmp_path, monkeypatch)
    done: list[str] = []
    _rollback(monkeypatch, ch, _stored(0, ("hr#0", "legal#0"), CAPTURED), done)
    await _roll_back(ch)
    assert done == ["written"] and await _live_links(ch) == _ALL_LINKS


@needs_ch
async def test_a_rollback_over_a_deleted_head_retires_its_links_under_the_heads_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fact's head in the shadow is deleted, under `hr` and `legal`, and a rollback puts
    its version 0 back under that label: a rollback always lands on its key's head, a
    deleted one included. A deleted head serves no reader, and one an older build stored
    may read the links wider than their turns' label, so it keeps none. Fails when the
    rollback judges the deleted head by its label alone (`labels.links_wider`), which reads
    the row no wider and keeps the links."""
    ch = _world(tmp_path, monkeypatch)
    done: list[str] = []
    deleted = _stored(1, CAPTURED_ENTRIES, CAPTURED, tombstoned_at=datetime(2024, 10, 3))
    _rollback(monkeypatch, ch, _stored(0, CAPTURED_ENTRIES, CAPTURED), done, head=deleted)
    assert await _live_links(ch) == _ALL_LINKS
    await _roll_back(ch)
    assert done == ["written"] and await _live_links(ch) == sorted([TURN_HOME, SOURCE])


async def test_links_a_rollback_cannot_retire_leave_its_batch_unwritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails closed: a retirement that fails stops the rollback before the batch that
    would put the narrower label back is written."""
    done: list[str] = []
    _rollback(monkeypatch, object(), _stored(0, ("hr#0",), HR_ONLY), done)
    monkeypatch.setattr(apart_turns, "retire_links_of", _refused)
    with pytest.raises(RuntimeError, match="unavailable"):
        await _roll_back(object())
    assert done == []


async def test_a_rollbacks_judgement_counts_the_same_work_whatever_label_set_it_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rollback puts the fact's version back over its head under `hr` and `legal`, under
    the head's label set or another of the same entries, whose items the judgement reads
    from the shadow's label sets, which the caller's labels may not admit. Fails when that
    read counts on the request, whose statement count then tells the two apart."""
    counted: list[int] = []
    asked: list[Any] = []

    async def items_of_sets(org: str, wanted: Any) -> dict[Any, Any]:
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 100, "elapsed_ns": 1})
        asked.append(sorted(wanted))
        return {(shadow, s): (0, ()) for shadow, s in wanted}

    async def insert(rows: list[Any], read: list[Any], **kw: Any) -> int:
        kw.get("on_send", _nothing)()
        kw.get("on_commit", _nothing)()
        return 0

    for label in (CAPTURED, CAPTURED + 1):
        _rollback(monkeypatch, object(), _stored(0, CAPTURED_ENTRIES, label), [])
        monkeypatch.setattr("server.memory.store.insert_versions_over_heads", insert)
        monkeypatch.setattr(app_labels, "items_of_sets", items_of_sets)
        bag = request_work.RequestWork()
        with request_work.bind(bag):
            await _roll_back(object())
        counted.append(bag.ch_statements)
    assert asked == [[(SHADOW, CAPTURED), (SHADOW, CAPTURED + 1)]]
    assert counted[0] == counted[1]


# Another key of Alice's in the shadow, whose head a blacklist sweep deleted: its id and
# the turn its capture stored beside it.
SWEPT_ID = "00000000-0000-0000-0000-0000000000a3"
TURN_SWEPT = "00000000-0000-0000-0000-0000000000e5"
_SWEPT = {"memory_key": "swept", "memory_id": SWEPT_ID}


@needs_ch
async def test_a_rollback_pass_judges_and_retires_links_only_of_the_keys_it_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass that writes the keys the caller is not told of (`apart`) puts the fact's
    version 0 under `hr` back over its head under `hr` and `legal`, and the version 0 of
    the swept key, which a pattern matches, over its deleted head, whose id is linked to a
    turn stored beside it. The pass leaves the swept key as it is, and a deleted head keeps
    no link, so a judgement of that key would read it wider. Fails when the pass judges
    the swept key or retires its links before it leaves the key out, deleting the links of
    a key it does not write; when it writes that key or does not count it as left; or when
    it keeps the fact's links."""
    ch = _world(tmp_path, monkeypatch)
    await ch.execute(_turn(SHADOW, TURN_SWEPT, "the swept turn"))
    await ch.execute(_link(TURN_SWEPT, "2024-10-01 08:00:00", key="swept", memory_id=SWEPT_ID))
    swept_head = _stored(
        1,
        CAPTURED_ENTRIES,
        CAPTURED,
        tombstoned_at=datetime(2024, 10, 3),
        expire_reason="blacklist.sweep:p-1",
        **_SWEPT,
    )
    swept_then = _stored(0, CAPTURED_ENTRIES, CAPTURED, value="refused text", **_SWEPT)
    done: list[str] = []
    put_back = _stored(0, ("hr#0",), HR_ONLY)
    _rollback(monkeypatch, ch, put_back, done, others=[(swept_then, swept_head)])
    pattern = blacklist_guard.BlacklistPattern("p-1", "o", NS, "refused", "substring", "org", "")
    matched = AsyncMock(side_effect=lambda **kw: pattern if "refused" in kw["value"] else None)
    monkeypatch.setattr(blacklist_guard, "find_match", matched)
    judged: list[list[str]] = []
    written: list[list[str]] = []
    landings_wider = app_labels.landings_wider
    insert = rb.store.insert_versions_over_heads

    async def judging(pairs: Any, **kw: Any) -> list[bool]:
        judged.append([str(row["memory_key"]) for _, row in pairs])
        return await landings_wider(pairs, **kw)

    async def writing(rows: list[Any], read: list[Any], **kw: Any) -> int:
        written.append([str(r["memory_key"]) for r in rows])
        return await insert(rows, read, **kw)

    monkeypatch.setattr(app_labels, "landings_wider", judging)
    monkeypatch.setattr("server.memory.store.insert_versions_over_heads", writing)
    applied = await _roll_back(ch, ("fact", "swept"), apart=True)
    assert await _live_links(ch, "swept", SWEPT_ID) == [TURN_SWEPT]
    assert await _live_links(ch) == sorted([TURN_HOME, SOURCE])
    assert judged == [["fact"]] and written == [["fact"]]
    assert applied.left == 1


def _restore_heads(monkeypatch: pytest.MonkeyPatch, by_id: Any) -> list[Any]:
    """The restore's read of every head of its ids, answering the heads `by_id` (memory id
    to its heads) holds, recorded in the list returned with what it asks."""
    read: list[Any] = []

    async def ids(org: str, ns: str, memory_ids: list[str], **kw: Any) -> dict[str, Any]:
        read.append((ns, memory_ids, kw["strong"], kw["include_tombstoned"]))
        return {m: by_id[m] for m in memory_ids if m in by_id}

    monkeypatch.setattr("server.memory.store.heads_of_ids_for_write", ids)
    return read


# Another fact's id, which the shadow holds no version of.
OTHER = "00000000-0000-0000-0000-0000000000a2"


async def test_a_restore_retires_the_links_of_rows_it_puts_back_wider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Of a restore's rows stored in the shadow, one over a head of its id at its own
    identity is judged by that head, and one with none there by every live head of its id
    under its key; one of an id with no head under its key retires. Each batch is judged
    on the heads held, and a row with none at its identity they keep is judged again on
    its id's heads read then, except in the batch right after the first read. Fails when a
    restore of an older snapshot puts the fact back under `hr` with its links live: over
    its version under `hr` and `legal` at its identity, at another identity (its agent
    rebound) beside that version and one under `ops` too, or under `hr` and `legal` over a
    head under `ops`; when an id whose versions the retention window removed, or whose key
    an earlier batch gave another id, is not retired; when a row under a head's label, at
    another identity too, or one stored in the target, retires; or when the heads are
    read again for a row over a head held at its identity, for a row the heads held
    retire, or for the batch right after the first read."""
    narrower = build_memory_version_row(_stored(0, ("hr#0",), HR_ONLY), version=5)
    rebound = {**narrower, "agent": "b"}
    same = {**rebound, "input_namespaces": list(CAPTURED_ENTRIES), "label_set_id": CAPTURED}
    over_ops = {**same, "agent": "c"}
    unheld = {**same, "memory_key": "gone", "memory_id": OTHER}
    target = {**narrower, "namespace": NS, "input_namespaces": [], "label_set_id": 0}
    ops = _stored(3, OPS_ENTRIES, OPS, agent="c")
    by_id = {FACT: [_CAPTURED_HEAD, ops]}
    read = _restore_heads(monkeypatch, by_id)
    _items_of_sets(monkeypatch)
    heads = await snapshot_rows.ShadowHeads.read([narrower, rebound, same, unheld, target])
    assert read == [(SHADOW, sorted([FACT, OTHER]), True, True)]
    # The batch right after the read is judged on the heads it read.
    assert await heads.widened([narrower, target, over_ops, same]) == [narrower, over_ops]
    assert len(read) == 1
    # A later batch: the heads held retire these, so nothing is read again.
    for rows in ([rebound], [unheld], [narrower]):
        assert await heads.widened(rows) == rows
    assert len(read) == 1
    # They keep this one, which holds no head at its identity: its id's heads are read
    # again.
    assert await heads.widened([same]) == []
    assert [ids for _, ids, _, _ in read[1:]] == [[FACT]]
    # A batch that lands is a head of its id for the next: under `hr` and `legal` at `b`,
    # it makes the next batch's row under `hr` alone there retire, with no read.
    heads.landed([same])
    assert await heads.widened([rebound]) == [rebound]
    assert len(read) == 2
    # A row that gives a key another id takes that key's head from the id it held: a
    # later row of that id there finds none, and is judged by the id's other heads.
    took = snapshot_rows.ShadowHeads({}, {})
    took._hold([_CAPTURED_HEAD, ops])
    took.landed([{**same, "agent": "a", "memory_id": OTHER}])
    held_label = {**narrower, "input_namespaces": list(CAPTURED_ENTRIES), "label_set_id": CAPTURED}
    assert await took.widened([held_label]) == [held_label]


@needs_ch
@pytest.mark.parametrize("failing", ["later_batch", "follow_up"])
async def test_a_restores_batch_retires_its_links_again_whatever_follows_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """A restore's batch puts the fact back under `hr` over its version under `hr` and
    `legal` while a capture links it; then the next batch is refused before it is sent, or
    the batch's queueing for the embedding worker fails. Fails when the batch's insert is
    not surrounded by the retirement, which leaves the links live under `hr`; when the
    later refusal skips the committed batch's second retirement, or is recorded for repair
    though it sent nothing; or when the retirement waits for the steps after the insert,
    so a batch confirmed in at its insert is recorded as not confirmed."""
    from server.memory.app import blacklist_guard
    from server.settings import settings

    ch = _world(tmp_path, monkeypatch)
    recorded = _recorder(monkeypatch)
    narrower = build_memory_version_row(_stored(0, ("hr#0",), HR_ONLY), version=5)
    unheld = {**narrower, "memory_key": "gone", "memory_id": OTHER}
    _restore_heads(monkeypatch, {FACT: [_CAPTURED_HEAD]})
    done: list[str] = []

    async def insert(rows: list[Any], **kw: Any) -> int:
        if rows[0]["memory_id"] == OTHER:
            raise AdmissionContendedError("the write policy changed while it was checked")
        kw.get("on_send", _nothing)()
        await ch.execute(_link(TURN_LATE, "2024-10-02 08:00:00"))
        await ch.execute(_memory(SHADOW, 5, HR_ONLY))
        kw.get("on_inserted", _nothing)()
        done.append("written")
        return len(rows)

    async def unchanged(rows: Any, **kw: Any) -> tuple[list[Any], int]:
        return list(rows), 0

    async def nothing(*a: Any, **kw: Any) -> Any:
        return {}

    async def queued(*a: Any, **kw: Any) -> None:
        if failing == "follow_up":
            raise RuntimeError("the embedding queue is unavailable")

    monkeypatch.setattr(settings, "ch_restore_batch_rows", 1)
    monkeypatch.setattr("server.memory.store.insert_memory_versions", insert)
    monkeypatch.setattr(snapshot_rows, "without_protected", unchanged)
    monkeypatch.setattr(snapshot_rows, "hear_new_rows", nothing)
    monkeypatch.setattr(blacklist_guard, "enforce_named", nothing)
    monkeypatch.setattr("server.memory.app.embed_queue.queue_written", queued)
    with pytest.raises(AdmissionContendedError if failing == "later_batch" else RuntimeError):
        await snapshot_rows.insert_version_rows([narrower, unheld], ch=ch)
    assert done == ["written"] and recorded == []
    _reads(monkeypatch, HR_ONLY)
    assert await _served(monkeypatch, ch) == _KEPT


@needs_ch
async def test_a_link_stored_while_a_writer_puts_back_a_version_is_retired_once_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`labels.links_retired` around a write: a capture links the fact while the row is
    written. Fails when the links are retired only before the write; and a write that
    fails before it is confirmed in records its retirement for repair."""
    ch = _world(tmp_path, monkeypatch)
    recorded = _recorder(monkeypatch)
    row = {**build_memory_version_row(_stored(2, ("hr#0",), HR_ONLY), version=2)}
    with pytest.raises(RuntimeError, match="unavailable"):
        async with app_labels.links_retired([row], op="namespace.restore") as landing:
            landing.send()
            await ch.execute(_link(TURN_LATE, "2024-10-02 08:00:00"))
            await ch.execute(_memory(SHADOW, 2, HR_ONLY))
            raise RuntimeError("the backend is unavailable once the rows were sent")
    _reads(monkeypatch, HR_ONLY)
    assert await _served(monkeypatch, ch) == _KEPT
    assert recorded == [_unconfirmed("namespace.restore")]


# --- the tombstones --------------------------------------------------------------------


@needs_ch
def test_a_retirement_finds_the_turns_its_links_name_through_the_evidence_id_index() -> None:
    """The read of which turns a memory's links name in the shadow skips the granules that
    hold none of their ids. Fails when it takes every turn of the shadow: `evidence_id`
    follows the writer identity and the time in the sort key, and a link carries neither
    the user nor the session its turn is stored under."""
    turns = (
        "INSERT INTO loom.memory_evidence (evidence_id, org, namespace, agent, user_id,"
        " session_id, content, content_sha256, observed_at, created_at)"
        " SELECT toUUID(concat('00000000-0000-4000-8000-', leftPad(toString(number), 12, '0'))),"
        " 'o', 'ns~derived', 'agent', concat('u', toString(number % 5)),"
        " concat('s', toString(intDiv(number, 1000))), 'a turn', repeat('0', 64),"
        " toDateTime('2024-10-01 00:00:00') + number, toDateTime('2024-10-01 00:00:00')"
        " FROM numbers(20000)"
    )
    setup = [ddl("memory_evidence"), *migration("553_memory_evidence_id_bloom.sql"), turns]
    one = "00000000-0000-4000-8000-000000012345"
    plan = [
        str(r["explain"]).strip()
        for r in run(
            setup,
            "EXPLAIN indexes = 1 " + apart_turns._STORED_TURNS,
            {"org": "o", "ns": SHADOW, "eids": [one]},
        )
    ]
    named = plan.index("Name: evidence_id_bloom")
    read, of = (
        next(line for line in plan[named:] if line.startswith("Granules:")).split()[1].split("/")
    )
    assert int(read) * 10 <= int(of), plan[named:]


@needs_ch
async def test_a_retired_link_reads_back_as_its_tombstone_after_a_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each tombstone keeps its link's columns, is dated at the clock, or a second above
    its link when the link is dated ahead of the clock, and is the version a merge keeps.
    Fails when a link dated ahead keeps its live version after the merge, or a tombstone
    loses a column of its link; a link to a turn of the target and a source link stay."""
    ch = _world(tmp_path, monkeypatch)
    await ch.execute(_link(TURN_LATE, "2024-10-09 08:00:00"))
    await apart_turns.retire_links("o", SHADOW, "fact", FACT)
    await ch.execute("OPTIMIZE TABLE loom.memory_belief_sources FINAL")
    rows = await ch.query_all(
        "SELECT org, namespace, memory_key, toString(memory_id) AS memory_id,"
        " toString(evidence_id) AS evidence_id, support_type, char_start, char_end,"
        " created_at, tombstoned_at FROM loom.memory_belief_sources ORDER BY evidence_id",
        {},
    )
    link = {"org": "o", "namespace": SHADOW, "memory_key": "fact", "memory_id": FACT}
    assert rows == [
        {**link, "evidence_id": TURN_APART, "support_type": "extracted_from", "char_start": 3,
         "char_end": 10, "created_at": NOW, "tombstoned_at": NOW},
        {**link, "evidence_id": TURN_HOME, "support_type": "extracted_from", "char_start": 3,
         "char_end": 10, "created_at": datetime(2024, 10, 1, 9, 0, 0), "tombstoned_at": None},
        {**link, "evidence_id": TURN_LATE, "support_type": "extracted_from", "char_start": 3,
         "char_end": 10, "created_at": datetime(2024, 10, 9, 8, 0, 1), "tombstoned_at": NOW},
        {**link, "evidence_id": SOURCE, "support_type": "derived_from", "char_start": 3,
         "char_end": 10, "created_at": datetime(2024, 10, 1, 10, 0, 0), "tombstoned_at": None},
    ]  # fmt: skip


@needs_ch
async def test_a_link_written_again_after_its_tombstone_is_live_and_retired_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link retired, then written again (a capture's own retirement, then the repair
    linking the row once it stands), is live by its latest version: `memory.evidence` and
    the deep pass serve it, the source passage dates it by that version, so the namespace
    turn's older link is the passage, and the next retirement takes it, before and after a
    merge. Fails when the retirement's read of live links (`apart_turns._LIVE_LINKS`) skips
    the NULL `tombstoned_at` of the latest version: it reads the link as gone and leaves it
    served."""
    ch = _world(tmp_path, monkeypatch)
    _reads(monkeypatch, CAPTURED)
    before = await _served(monkeypatch, ch)
    assert before["linked"] == _ALL_LINKS and APART_TEXT in before["deep"]
    await apart_turns.retire_links("o", SHADOW, "fact", FACT)
    assert await _served(monkeypatch, ch) == _KEPT
    await ch.execute(_link(TURN_APART, "2024-10-06 08:00:00"))
    assert await _served(monkeypatch, ch) == {**before, "passage": [HOME_TEXT]}
    monkeypatch.setattr(apart_turns, "naive_utc_now_seconds", lambda: datetime(2024, 10, 7))
    await apart_turns.retire_links("o", SHADOW, "fact", FACT)
    assert await _served(monkeypatch, ch) == _KEPT
    await ch.execute("OPTIMIZE TABLE loom.memory_belief_sources FINAL")
    assert await _served(monkeypatch, ch) == _KEPT


# --- a revision that drops a kept entry ------------------------------------------------


def _kept_row() -> Any:
    """Alice's kept row in the shadow, the fact of `_world` under the captured label: `hr`
    and her kept entry."""
    return memory_head(
        org="o",
        namespace=SHADOW,
        agent="a",
        user_id="alice",
        memory_key="fact",
        memory_type="semantic",
        memory_id=FACT,
        version=1,
        value="v",
        source_class="extracted",
        input_namespaces=KEPT_ENTRIES,
        label_set_id=CAPTURED,
    )


def _revision(namespace: str = SHADOW, entries: tuple[str, ...] = ("hr#0",)) -> dict[str, Any]:
    """The version a revision of Alice's fact stores in `namespace` under `entries`, as its
    writer builds it before the insert: under `hr` alone, its kept entry dropped."""
    return {
        "org": "o",
        "namespace": namespace,
        "agent": "a",
        "user_id": "alice",
        "memory_key": "fact",
        "memory_id": FACT,
        "version": 2,
        "input_namespaces": list(entries),
        "label_set_id": HR_ONLY,
    }


def _set_write(row: dict[str, Any], existing: Any, head: Any = None) -> Any:
    """memory.set's write state at its label-state step: `row` over `existing`, the version
    it is served, landing on `head`."""
    return SimpleNamespace(
        input=SimpleNamespace(org="o", namespace=NS, dry_run=False),
        pair=None,
        label=None,
        existing=existing,
        head=head,
        memory_row=row,
    )


@needs_ch
async def test_a_revision_through_set_that_drops_the_kept_entry_serves_no_kept_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Alice revises her kept row with `per_item_outcome: labelled` over memory.set, or
    copies it in a disclosure: the row's next version lands on it in the shadow under `hr`
    without her kept entry. Fails when the row's links to the turn its capture stored
    apart stay live, which a reader of `hr` then opens through the revision."""
    ch = _world(tmp_path, monkeypatch)
    kept = _kept_row()
    await set_commit._store_label_state(_set_write(_revision(), kept, kept))  # type: ignore[arg-type]
    await ch.execute(_memory(SHADOW, 2, HR_ONLY))
    _reads(monkeypatch, HR_ONLY)
    assert await _served(monkeypatch, ch) == _KEPT


@needs_ch
async def test_a_revision_over_a_deleted_kept_head_serves_no_kept_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Alice's fact holds a shared version in the namespace and her kept version in the
    shadow under the same id; she deletes the kept version alone. A labelled write served
    the shared version lands in the shadow on the kept version's deleted head, under the
    shared version's id. Fails when only the version the write is served is checked: the
    deleted head, whose tombstone carries its label, held the kept entry the turns were
    read under."""
    ch = _world(tmp_path, monkeypatch)
    kept = _kept_row()
    tombstone = build_memory_version_row(kept, version=2, tombstoned_at=datetime(2024, 10, 3))
    await ch.insert("loom.memory", [tombstone])
    await ch.execute(_memory(NS, 1))
    key = ("o", SHADOW, "a", "alice", "-", "fact")
    heads = await memory_rows_by_identity_keys([key], ch=ch, include_tombstoned=True)
    deleted = heads[key]
    assert deleted.tombstoned_at is not None
    assert list(deleted.input_namespaces) == KEPT_ENTRIES
    shared = memory_head(org="o", namespace=NS, memory_key="fact", memory_id=FACT, version=1)
    row = {**_revision(), "version": 3}
    await set_commit._store_label_state(_set_write(row, shared, deleted))  # type: ignore[arg-type]
    await ch.execute(_memory(SHADOW, 3, HR_ONLY))
    _reads(monkeypatch, HR_ONLY)
    assert await _served(monkeypatch, ch) == _KEPT


async def _deleted_by_a_put_back(ch: KeptCH) -> Any:
    """The fact's shadow version under `hr` and `legal`, deleted by a writer under the
    namespace's name that put an earlier version back there: a rollback of the namespace,
    a restore into it or a copy rule's copy, which supersede the shadow version and leave
    its links. The namespace's version is 3, the deleted head's 2."""
    tombstone = build_memory_version_row(
        _CAPTURED_HEAD, version=2, tombstoned_at=datetime(2024, 10, 3)
    )
    await ch.insert("loom.memory", [tombstone])
    await ch.execute(_memory(NS, 3))
    key = ("o", SHADOW, "a", "alice", "-", "fact")
    deleted = (await memory_rows_by_identity_keys([key], ch=ch, include_tombstoned=True))[key]
    assert deleted.tombstoned_at is not None
    assert list(deleted.input_namespaces) == ["hr#0", "legal#0"]
    return deleted


_SHARED = memory_head(org="o", namespace=NS, memory_key="fact", memory_id=FACT, version=3)


@needs_ch
async def test_a_set_over_a_shadow_version_a_put_back_deleted_serves_no_turn_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rollback of the namespace puts the fact's unlabelled version back there and
    deletes its shadow version under `hr` and `legal`, whose capture linked a turn it stored
    apart. A write that reads `hr`, served the namespace's version, stores the fact in the
    shadow under `hr` with its id, over that deleted head. Fails when only a kept entry the
    write drops is checked: the union with the served version keeps no entry of the
    deleted head, and a reader of `hr` opens the turn read under `legal`."""
    ch = _world(tmp_path, monkeypatch)
    deleted = await _deleted_by_a_put_back(ch)
    row = {**_revision(), "version": 4}
    await set_commit._store_label_state(_set_write(row, _SHARED, deleted))  # type: ignore[arg-type]
    await ch.execute(_memory(SHADOW, 4, HR_ONLY))
    _reads(monkeypatch, HR_ONLY)
    assert await _served(monkeypatch, ch) == _KEPT


@needs_ch
@pytest.mark.parametrize(
    ("entries", "label"),
    [(CAPTURED_ENTRIES, CAPTURED), (OPS_ENTRIES, OPS)],
    ids=["its_label", "an_entry_added"],
)
async def test_a_set_over_a_shadow_version_a_put_back_deleted_retires_its_links_under_any_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entries: tuple[str, ...], label: int
) -> None:
    """A deleted head serves no reader, and one an older build stored may read the links
    wider than their turns' label, so it keeps no link. Fails when a write that stores the
    fact over that deleted head under its label, or under one that adds an entry, keeps
    them."""
    ch = _world(tmp_path, monkeypatch)
    deleted = await _deleted_by_a_put_back(ch)
    row = {**_revision(entries=entries), "version": 4, "label_set_id": label}

    async def items_of_sets(org: str, wanted: Any) -> dict[Any, Any]:
        return {(shadow, s): (0, ()) for shadow, s in wanted}

    monkeypatch.setattr(app_labels, "items_of_sets", items_of_sets)
    assert await _live_links(ch) == _ALL_LINKS
    await set_commit._store_label_state(_set_write(row, _SHARED, deleted))  # type: ignore[arg-type]
    assert await _live_links(ch) == sorted([TURN_HOME, SOURCE])


@needs_ch
async def test_a_sets_second_retirement_over_a_put_back_head_retires_a_link_stored_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write served the namespace's version stores the fact under `hr` over the shadow
    version a put-back deleted under `hr` and `legal`, and a capture links the fact while
    it lands. Fails when the retirement once the row is sent (`write._after_stored`) does
    not take the judgement made before the insert, which leaves that link live under
    `hr`."""
    from server.memory.app import kind_status, write

    ch = _world(tmp_path, monkeypatch)
    deleted = await _deleted_by_a_put_back(ch)
    w = _set_write({**_revision(), "version": 4}, _SHARED, deleted)
    await set_commit._store_label_state(w)
    await ch.execute(_link(TURN_LATE, "2024-10-04 08:00:00"))
    await ch.execute(_memory(SHADOW, 4, HR_ONLY))
    w.inserted = True
    monkeypatch.setattr(write, "_supersede_other_name", AsyncMock())
    monkeypatch.setattr(kind_status, "after_set", AsyncMock())
    await write._after_stored(w)  # type: ignore[arg-type]
    assert await _live_links(ch) == sorted([TURN_HOME, SOURCE])


@pytest.mark.parametrize("when", ["before", "after"])
async def test_a_failed_read_of_a_heads_items_refuses_the_set_before_its_row_only(
    monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """The write served the namespace's version lands on a live shadow version under the
    same entries, whose label set's items are not read. Fails when the
    retirement before the row lets the write through without its judgement, or when the
    one once the row is sent reads them again and fails, instead of retiring by the
    judgement it was given."""
    from server.memory.app import kind_status, write

    retired: list[list[tuple[str, str]]] = []

    async def retire(org: str, shadow: str, rows: list[Any], **kw: Any) -> None:
        retired.append(list(rows))

    async def unread(org: str, wanted: Any) -> dict[Any, Any]:
        raise LabelStateUnavailable()

    monkeypatch.setattr(apart_turns, "retire_links_of", retire)
    monkeypatch.setattr(app_labels, "items_of_sets", unread)
    head = _stored(2, ("hr#0",), HR_ITEM)
    w = _set_write({**_revision(), "version": 4}, _SHARED, head)
    if when == "before":
        with pytest.raises(LabelStateUnavailable):
            await set_commit._store_label_state(w)
        assert retired == []
        return
    w.retiring, w.inserted = True, True
    monkeypatch.setattr(write, "_supersede_other_name", AsyncMock())
    monkeypatch.setattr(kind_status, "after_set", AsyncMock())
    await write._after_stored(w)  # type: ignore[arg-type]
    assert retired == [[("fact", FACT)]]


@needs_ch
async def test_a_set_where_its_id_has_no_head_at_its_identity_is_judged_by_its_other_heads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restore that rebinds its agent wrote the fact in the namespace at agent `b` while
    the shadow holds it at agent `a` under `hr` and `legal`, linked to the turn its capture
    read under `legal`. A write at `b` that reads `hr`, served the namespace's version,
    stores the fact in the shadow under `hr`, where `b` holds no version of it. Fails when
    a landing on no head retires nothing: the links name the key and the id, so a reader
    of `hr` opens the turn through the version at `b`."""
    ch = _world(tmp_path, monkeypatch)
    await ch.insert("loom.memory", [build_memory_version_row(_CAPTURED_HEAD, version=2)])
    served = _SHARED.model_copy(update={"agent": "b"})
    row = {**_revision(), "agent": "b", "version": 4}
    await set_commit._store_label_state(_set_write(row, served))  # type: ignore[arg-type]
    assert await _live_links(ch) == sorted([TURN_HOME, SOURCE])


@needs_ch
async def test_a_set_where_its_id_has_no_head_at_its_identity_is_judged_under_its_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As the case before, with the fact's id also heading key `other` at agent `c` under
    `hr`. Fails when the write is judged by that head too, which reads none of the fact's
    links, and keeps them."""
    ch = _world(tmp_path, monkeypatch)
    await ch.insert("loom.memory", [build_memory_version_row(_CAPTURED_HEAD, version=2)])
    elsewhere = _stored(3, ("hr#0",), HR_ONLY, agent="c", memory_key="other")
    await ch.insert("loom.memory", [build_memory_version_row(elsewhere)])
    served = _SHARED.model_copy(update={"agent": "b"})
    row = {**_revision(), "agent": "b", "version": 4}
    await set_commit._store_label_state(_set_write(row, served))  # type: ignore[arg-type]
    assert await _live_links(ch) == sorted([TURN_HOME, SOURCE])


@needs_ch
async def test_a_set_where_its_id_has_no_head_under_its_key_retires_the_links_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The memory retention window removed the fact's shadow versions and left its links;
    a write served the namespace's version stores it in the shadow again under `hr`. Fails
    when the links, which no version labels, stay live under the write's label."""
    ch = _world(tmp_path, monkeypatch)
    await ch.execute("TRUNCATE TABLE loom.memory")
    row = {**_revision(), "version": 4}
    await set_commit._store_label_state(_set_write(row, _SHARED))  # type: ignore[arg-type]
    assert await _live_links(ch) == sorted([TURN_HOME, SOURCE])


async def test_a_sets_read_of_its_ids_other_heads_runs_as_private_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write served the namespace's version lands where its identity holds no version
    of its id in the shadow, so it is judged by the heads of the id at the other
    identities, versions the request may not be served. Fails when that read and its
    judgement run on the request's counted work and log lines."""
    private: list[bool] = []

    async def judged(pairs: Any, **kw: Any) -> list[bool]:
        private.append(diagnostics.codes_only())
        return [False]

    monkeypatch.setattr(app_labels, "landings_wider", judged)
    row = {**_revision(), "version": 4}
    assert await app_labels.retire_narrowed_links(row, _SHARED) is None
    assert private == [True]


async def test_a_restores_heads_read_locates_every_id_in_one_statement() -> None:
    """A restore reads the heads of all its ids at once, more than one parameter carries.
    Fails when their keys are located a slice of ids at a time: each such statement reads
    nearly the whole shadow once its slice passes a few hundred ids."""
    from server.memory.store import reads

    sent: list[tuple[str, Any, Any]] = []

    class Recorder:
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
            sent.append((sql, params, kw.get("external_data")))
            return []

    ids = [f"00000000-0000-4000-8000-{n:012d}" for n in range(5000)]
    assert await reads.heads_of_ids_for_write("o", SHADOW, ids, ch=Recorder()) == {}  # type: ignore[arg-type]
    ((sql, params, table),) = sent
    assert "FROM ids" in sql and params == {"org": "o", "ns": SHADOW}
    assert table.files[0].data.decode().split("\n") == ids


@needs_ch
async def test_a_restore_reads_every_head_of_its_ids_deleted_ones_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The restore's read of the heads of its ids, on clickhouse-local: the fact's shadow
    version under `hr` and `legal`, deleted by a put-back, at agent `a`, and a version
    under `hr` and `legal` at agent `c`. Fails when the read leaves out the deleted head,
    so a row the restore writes at `a` under `hr` and `legal` is judged by the head at `c`
    and keeps the links, though a deleted head serves no reader; when it leaves out the
    head at `c`, so a row at `b` under `hr` and `legal` retires them; or when a row at `b`
    under `hr` keeps them."""
    ch = _world(tmp_path, monkeypatch)
    await _deleted_by_a_put_back(ch)
    other = build_memory_version_row(_stored(3, CAPTURED_ENTRIES, CAPTURED, agent="c"), version=3)
    await ch.insert("loom.memory", [other])
    _items_of_sets(monkeypatch)
    narrower = build_memory_version_row(_stored(0, ("hr#0",), HR_ONLY, agent="b"), version=5)
    same = {**narrower, "input_namespaces": list(CAPTURED_ENTRIES), "label_set_id": CAPTURED}
    over_deleted = {**same, "agent": "a"}
    heads = await snapshot_rows.ShadowHeads.read([narrower, same, over_deleted], ch=ch)
    held = heads.held[("o", SHADOW, FACT)]
    assert {
        at[2]: (h["label_set_id"], h["tombstoned_at"] is not None) for at, h in held.items()
    } == {
        "a": (CAPTURED, True),
        "c": (CAPTURED, False),
    }
    rows = [narrower, same, over_deleted]
    assert await heads.widened(rows, ch=ch) == [narrower, over_deleted]


@needs_ch
@pytest.mark.parametrize("agent", ["b", "c"])
async def test_a_head_an_older_build_left_and_a_delete_removed_keeps_no_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: str
) -> None:
    """The shadow holds the fact at agent `a` under `hr` and `legal`, linked to the turn its
    capture read under `legal`. An older build's restore, which retires nothing, wrote the
    fact at agent `b` under `hr`, and a delete removed that version. Fails when a restore
    that writes the fact under `hr` at `b`, over that deleted head, or at `c`, beside it,
    is judged by the deleted head and keeps the links: a reader of `hr` would open a turn
    no reader of `hr` was served before."""
    ch = _world(tmp_path, monkeypatch)
    _items_of_sets(monkeypatch)
    await ch.insert("loom.memory", [build_memory_version_row(_CAPTURED_HEAD, version=2)])
    older = _stored(2, ("hr#0",), HR_ONLY, agent="b")
    gone = build_memory_version_row(older, version=3, tombstoned_at=datetime(2024, 10, 3))
    await ch.insert("loom.memory", [build_memory_version_row(older), gone])
    row = build_memory_version_row(_stored(0, ("hr#0",), HR_ONLY, agent=agent), version=5)
    heads = await snapshot_rows.ShadowHeads.read([row], ch=ch)
    assert await heads.widened([row], ch=ch) == [row]


async def test_a_restore_judges_a_row_by_the_heads_of_its_id_under_its_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fact's id also heads key `other` at agent `c` under `hr`. Fails when a row the
    restore writes under `hr` at agent `b`, beside the fact's version under `hr` and
    `legal`, is judged by the head under the other key too, which reads none of the fact's
    links, and keeps them."""
    rebound = build_memory_version_row(_stored(0, ("hr#0",), HR_ONLY, agent="b"), version=5)
    elsewhere = _stored(3, ("hr#0",), HR_ONLY, agent="c", memory_key="other")
    _restore_heads(monkeypatch, {FACT: [_CAPTURED_HEAD, elsewhere]})
    _items_of_sets(monkeypatch)
    heads = await snapshot_rows.ShadowHeads.read([rebound])
    assert await heads.widened([rebound]) == [rebound]


@needs_ch
async def test_a_restore_reads_again_before_a_batch_the_heads_of_a_row_with_none_at_its_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shadow holds the fact at agent `a` under `hr`. A restore that rebinds its agent
    reads its heads, writes another fact, then writes the fact at agent `b` under `hr`.
    Between the two batches a capture that read `legal` revises the fact at `a` under `hr`
    and `legal` and links its turn, and its recheck finds no version at `b` yet. Fails
    when the later batch is judged by the heads read before the first: the version under
    `hr` at `b` serves that turn to a reader of `hr`."""
    from server.memory.app import blacklist_guard
    from server.settings import settings

    ch = _world(tmp_path, monkeypatch)
    _items_of_sets(monkeypatch)
    await ch.execute("TRUNCATE TABLE loom.memory")
    await ch.execute("TRUNCATE TABLE loom.memory_belief_sources")
    await ch.insert("loom.memory", [build_memory_version_row(_stored(1, ("hr#0",), HR_ONLY))])
    await ch.execute(_link(TURN_HOME, "2024-10-01 09:00:00"))
    other = build_memory_version_row(_stored(0, ("hr#0",), HR_ONLY), version=5)
    first = {**other, "memory_key": "gone", "memory_id": OTHER}
    rebound = build_memory_version_row(_stored(0, ("hr#0",), HR_ONLY, agent="b"), version=6)
    captured = build_memory_version_row(_stored(2, CAPTURED_ENTRIES, CAPTURED))

    async def insert(rows: list[Any], **kw: Any) -> int:
        kw.get("on_send", _nothing)()
        await ch.insert("loom.memory", list(rows))
        if rows[0]["memory_id"] == OTHER:
            await ch.insert("loom.memory", [captured])
            await ch.execute(_link(TURN_APART, "2024-10-02 08:00:00"))
        kw.get("on_inserted", _nothing)()
        return len(rows)

    async def unchanged(rows: Any, **kw: Any) -> tuple[list[Any], int]:
        return list(rows), 0

    async def nothing(*a: Any, **kw: Any) -> Any:
        return {}

    monkeypatch.setattr(settings, "ch_restore_batch_rows", 1)
    monkeypatch.setattr("server.memory.store.insert_memory_versions", insert)
    monkeypatch.setattr(snapshot_rows, "without_protected", unchanged)
    monkeypatch.setattr(snapshot_rows, "hear_new_rows", nothing)
    monkeypatch.setattr(blacklist_guard, "enforce_named", nothing)
    monkeypatch.setattr("server.memory.app.embed_queue.queue_written", nothing)
    await snapshot_rows.insert_version_rows([first, rebound], ch=ch)
    assert await _live_links(ch) == [TURN_HOME]


async def test_the_restores_and_the_rechecks_reads_of_heads_run_as_private_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the restore's reads and judgement of the heads of its ids, or a capture
    recheck's reads, judgement and retirement, which depend on versions the request may
    not be served, run on its counted work."""
    private: list[tuple[str, bool]] = []

    def note(step: str) -> None:
        private.append((step, diagnostics.codes_only()))

    async def ids(org: str, ns: str, memory_ids: list[str], **kw: Any) -> dict[str, Any]:
        note("heads")
        return {FACT: [_CAPTURED_HEAD]}

    judge = app_labels.links_wider_than_heads

    async def judged(landings: Any, **kw: Any) -> list[bool]:
        note("judged")
        return await judge(landings, **kw)

    async def target(keys: Any, **kw: Any) -> dict[Any, Any]:
        note("target")
        return {}

    async def retire(org: str, shadow: str, rows: list[Any], **kw: Any) -> None:
        note("retired")

    monkeypatch.setattr("server.memory.store.heads_of_ids_for_write", ids)
    monkeypatch.setattr(app_labels, "links_wider_than_heads", judged)
    rebound = build_memory_version_row(_stored(0, CAPTURED_ENTRIES, CAPTURED, agent="b"), version=5)
    heads = await snapshot_rows.ShadowHeads.read([rebound])
    # The first batch is judged on the heads read; a later one reads them again.
    for _ in range(2):
        assert await heads.widened([rebound]) == []
    monkeypatch.setattr(evidence, "heads_of_ids_for_write", ids)
    monkeypatch.setattr(evidence, "memory_rows_by_identity_keys", target)
    monkeypatch.setattr(apart_turns, "retire_links_of", retire)
    await evidence.unlink_moved("o", SHADOW, {FACT: ("fact", 1, (CAPTURED, ()))}, [TURN_LATE])
    assert private == [
        ("heads", True),
        ("judged", True),
        ("judged", True),
        ("heads", True),
        ("judged", True),
        ("heads", True),
        ("target", True),
        ("retired", True),
    ]


@needs_ch
async def test_a_captures_link_beside_its_id_at_another_identity_under_fewer_entries_is_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shadow holds the fact at agent `a` under `hr`. A restore that rebinds its agent
    writes it at agent `b` under `hr` and `legal`, which leaves out nothing of that head
    and retires nothing; a capture that read `legal` then revises it at `b` and links its
    turn. Fails when the capture's recheck judges the version it stored alone, the newest
    head: the link names the key and the id, so a reader of `hr` opens the turn read under
    `legal` through the version at `a`."""
    ch = _world(tmp_path, monkeypatch)
    _items_of_sets(monkeypatch)
    await ch.insert("loom.memory", [build_memory_version_row(_stored(2, ("hr#0",), HR_ONLY))])
    restored = build_memory_version_row(_stored(3, CAPTURED_ENTRIES, CAPTURED, agent="b"))
    heads = await snapshot_rows.ShadowHeads.read([restored], ch=ch)
    assert await heads.widened([restored], ch=ch) == []
    revised = build_memory_version_row(_stored(4, CAPTURED_ENTRIES, CAPTURED, agent="b"))
    await ch.insert("loom.memory", [restored, revised])
    apart = [ApartLink("fact", FACT, "alice", 4, (CAPTURED, ()))]
    await extract_evidence._link_apart(ch, _capture(), apart, [TURN_LATE], _UNSCOPED)
    assert await _late_links(ch) == [_late_link(LINKED_AT), _late_link(NOW, NOW)]


@needs_ch
async def test_a_captures_link_beside_a_deleted_head_of_its_id_under_fewer_entries_is_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shadow holds the fact at agent `b` under `hr`, deleted. A capture that read
    `legal` revises it at `a` under `hr` and `legal` and links its turn. Fails when the
    recheck skips deleted heads: a later write at `b` lands on that deleted head, is
    judged by it alone, and serves the turn read under `legal` to a reader of `hr`."""
    ch = _world(tmp_path, monkeypatch)
    _items_of_sets(monkeypatch)
    deleted = _stored(2, ("hr#0",), HR_ONLY, agent="b")
    gone = build_memory_version_row(deleted, tombstoned_at=datetime(2024, 10, 3))
    await ch.insert("loom.memory", [gone])
    await ch.insert("loom.memory", [build_memory_version_row(_CAPTURED_HEAD, version=3)])
    apart = [ApartLink("fact", FACT, "alice", 3, (CAPTURED, ()))]
    await extract_evidence._link_apart(ch, _capture(), apart, [TURN_LATE], _UNSCOPED)
    assert await _late_links(ch) == [_late_link(LINKED_AT), _late_link(NOW, NOW)]


@needs_ch
async def test_a_captures_link_beside_its_id_under_another_key_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fact's id also heads key `other` at agent `b` under `hr`. A capture that read
    `legal` revises the fact at `a` and links its turn. Fails when the recheck judges the
    link by the head under the other key, which reads none of the fact's links."""
    ch = _world(tmp_path, monkeypatch)
    _items_of_sets(monkeypatch)
    elsewhere = _stored(2, ("hr#0",), HR_ONLY, agent="b", memory_key="other")
    await ch.insert("loom.memory", [build_memory_version_row(elsewhere)])
    await ch.insert("loom.memory", [build_memory_version_row(_CAPTURED_HEAD, version=3)])
    apart = [ApartLink("fact", FACT, "alice", 3, (CAPTURED, ()))]
    await extract_evidence._link_apart(ch, _capture(), apart, [TURN_LATE], _UNSCOPED)
    assert await _late_links(ch) == [_late_link(LINKED_AT)]


@needs_ch
async def test_a_captures_link_beside_its_id_at_another_identity_under_its_label_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the recheck retires a capture's link because the id has a head at
    another identity under the label the capture stored, or one that adds an entry."""
    ch = _world(tmp_path, monkeypatch)
    _items_of_sets(monkeypatch)
    for agent, entries, label in (("b", CAPTURED_ENTRIES, CAPTURED), ("c", OPS_ENTRIES, OPS)):
        head = _stored(2, entries, label, agent=agent)
        await ch.insert("loom.memory", [build_memory_version_row(head)])
    await ch.insert("loom.memory", [build_memory_version_row(_CAPTURED_HEAD, version=3)])
    apart = [ApartLink("fact", FACT, "alice", 3, (CAPTURED, ()))]
    await extract_evidence._link_apart(ch, _capture(), apart, [TURN_LATE], _UNSCOPED)
    assert await _late_links(ch) == [_late_link(LINKED_AT)]


@needs_ch
async def test_a_revision_that_keeps_the_kept_entry_or_lands_in_the_target_keeps_the_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revision kept for Alice again, and a copy into the namespace, which reads no link
    of the shadow and leaves the kept row live, retire nothing: the kept row keeps its
    evidence."""
    ch = _world(tmp_path, monkeypatch)
    kept = _kept_row()
    again = _revision(entries=tuple(KEPT_ENTRIES))
    await set_commit._store_label_state(_set_write(again, kept, kept))  # type: ignore[arg-type]
    await set_commit._store_label_state(_set_write(_revision(NS, ()), kept))  # type: ignore[arg-type]
    assert await _live_links(ch) == _ALL_LINKS


@needs_ch
async def test_a_copy_the_target_already_states_leaves_the_kept_rows_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kept row's copy that merges into a row the namespace already states stores
    nothing and is refused 409 `already_stated`. Fails when the disclosure retires the
    kept row's links before the copy's write, which strips its evidence though nothing was
    published."""
    ch = _world(tmp_path, monkeypatch)

    async def merged(copy: Any, *, op: str, retry_what: str) -> Any:
        return SimpleNamespace(noop=True, merged_into_key="fact", _row={})

    monkeypatch.setattr(disclose_row, "handle_memory_set", merged)
    item = ItemRef("kb-docs", "https://wiki.example.com/p")
    with pytest.raises(PreconditionFailedError) as refused:
        await disclose_row._publish_copy(_kept_row(), NS, (item,))
    assert refused.value.extra["reason"] == "already_stated"
    assert await _live_links(ch) == _ALL_LINKS


@needs_ch
async def test_a_share_by_id_that_drops_the_kept_entry_serves_no_kept_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Alice shares her kept row (`memory.update_by_id` with `per_item_outcome: labelled`):
    its next version stays in the shadow under `hr` without her kept entry, and a capture
    links the row to a later turn while it lands. Fails when the row's links to the turns
    stored apart stay live, before it lands or once it landed."""
    ch = _world(tmp_path, monkeypatch)
    landed: list[dict[str, Any]] = []

    async def land(existing: Any, row: dict[str, Any], *a: Any, **kw: Any) -> None:
        await ch.execute(_link(TURN_LATE, "2024-10-02 08:00:00"))
        kw["on_sent"]()
        await ch.execute(_memory(SHADOW, 2, HR_ONLY))
        kw["on_confirmed"]()
        landed.append(row)

    async def after(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(update.pg, "enabled", lambda: False)
    monkeypatch.setattr(update, "_land_inserted", land)
    monkeypatch.setattr("server.memory.app.publish_requests.withdraw_on_revision", after)
    row = _revision()
    pending = await update._land_revision(
        _kept_row(),
        row,
        [],
        None,
        ch,
        searchable=False,
        high=False,
        record=after,
        op="memory.update_by_id",
        own=True,
    )
    assert pending is None and landed == [row]
    _reads(monkeypatch, HR_ONLY)
    assert await _served(monkeypatch, ch) == _KEPT


@needs_ch
@pytest.mark.parametrize("failing", ["document", "answer"])
async def test_a_share_whose_landing_fails_once_its_row_is_sent_still_retires_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """A capture links the row while the share lands, and the landing then fails: its
    search document's insert, once the version row's insert answered, or that insert's
    answer, lost once sent. Fails when the second retirement is skipped with it: the link
    stays live under `hr`; when a row confirmed in records a
    `memory_belief_sources_retire` failure; or when one not confirmed in records none, or
    records it under another identity than the row's."""
    ch = _world(tmp_path, monkeypatch)
    recorded = _recorder(monkeypatch)

    async def insert(existing: Any, row: dict[str, Any], *a: Any, **kw: Any) -> list[Any]:
        await ch.execute(_link(TURN_LATE, "2024-10-02 08:00:00"))
        kw["on_send"]()
        await ch.execute(_memory(SHADOW, 2, HR_ONLY))
        if failing == "answer":
            raise RuntimeError("the version row's answer was lost")
        kw["on_inserted"]()
        return [None, RuntimeError("the search document's insert failed")]

    async def after(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(update.pg, "enabled", lambda: False)
    monkeypatch.setattr(update, "_insert_revision", insert)
    with pytest.raises(RuntimeError, match="search document|answer was lost"):
        await update._land_revision(
            _kept_row(),
            _revision(),
            [],
            None,
            ch,
            searchable=True,
            high=False,
            record=after,
            op="memory.update_by_id",
            own=True,
        )
    _reads(monkeypatch, HR_ONLY)
    assert await _served(monkeypatch, ch) == _KEPT
    assert recorded == ([] if failing == "document" else [_unconfirmed("memory.update_by_id")])


@pytest.mark.parametrize(
    ("error", "again"),
    [
        (update.ContendedBeforeCommitError("the memory changed while it was read"), False),
        (MemoryProtectedError("fact", "pin", "update", memory_id=FACT, version=1), False),
        (AdmissionContendedError("the write policy changed while it was checked"), False),
        (PostgresUnavailableError("lost", outcome_unknown=True), True),
    ],
    ids=["head_moved", "protected", "policy_moved", "answer_lost"],
)
async def test_a_revision_refused_by_its_commit_retires_nothing_again(
    monkeypatch: pytest.MonkeyPatch, error: Exception, again: bool
) -> None:
    """Under Postgres the revision's commit is sent and refused, for a moved head, a
    protected memory or a policy that moved at the commit, which writes nothing, or its
    answer is lost. Fails when a refusal runs the second retirement or records a
    `memory_belief_sources_retire` failure for a row that never lands, or when a lost
    answer, whose row may be in, does neither."""
    retired: list[str] = []
    recorded = _recorder(monkeypatch)

    async def retire(*a: Any, **kw: Any) -> None:
        retired.append("retire")

    async def refused(*a: Any, **kw: Any) -> None:
        kw["on_sent"]()
        raise error

    monkeypatch.setattr(apart_turns, "retire_links_of", retire)
    monkeypatch.setattr(update.pg, "enabled", lambda: True)
    monkeypatch.setattr(app_labels, "naive_utc_now", lambda: RECORDED_AT)
    monkeypatch.setattr(update, "_land_committed", refused)
    with pytest.raises(type(error)):
        await update._land_revision(
            _kept_row(),
            _revision(),
            [],
            None,
            object(),
            searchable=True,
            high=False,
            record=AsyncMock(),
            op="memory.update_by_id",
            own=True,
        )
    assert retired == ["retire"] * (2 if again else 1)
    assert recorded == ([_unconfirmed("memory.update_by_id")] if again else [])


async def test_a_revision_by_id_is_judged_by_the_version_it_lands_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revision by id stores the fact in the shadow over the version it was built from,
    at that version's identity, under the same label, while agent `b` holds the id under
    more entries. Fails when the revision is taken for a landing on no head and judged by
    the id's heads at the other identities: that reads them on every revision, and retires
    the links whenever one of them holds more entries."""
    from server.memory.app import publish_requests

    asked: list[Any] = []
    retired: list[str] = []

    async def heads(rows: Any, **kw: Any) -> list[list[Any]]:
        asked.append(rows)
        return [[_stored(2, OPS_ENTRIES, OPS, agent="b")] for _ in rows]

    async def retire(*a: Any, **kw: Any) -> None:
        retired.append("retire")

    async def committed(*a: Any, **kw: Any) -> None:
        kw["on_sent"]()
        kw["on_confirmed"]()

    monkeypatch.setattr(app_labels, "heads_under_keys", heads)
    monkeypatch.setattr(apart_turns, "retire_links_of", retire)
    monkeypatch.setattr(update.pg, "enabled", lambda: True)
    monkeypatch.setattr(update, "_land_committed", committed)
    monkeypatch.setattr(publish_requests, "withdraw_on_revision", AsyncMock())
    await update._land_revision(
        _stored(2, ("hr#0",), HR_ONLY),
        {**_revision(), "version": 3},
        [],
        None,
        object(),
        searchable=True,
        high=False,
        record=AsyncMock(),
        op="memory.update_by_id",
        own=True,
    )
    assert asked == [] and retired == []


@pytest.mark.parametrize("refusal", ["head", "scope", "protected", "policy", "answer_lost"])
async def test_a_set_whose_commit_is_refused_is_not_sent(
    monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """Under Postgres memory.set's commit refuses its row for a moved head, a moved scope
    that sends it back to its verdict (`VerdictStale`), a protected memory or a policy
    that moved at the commit, and writes nothing; or its answer is lost. Fails when a
    refused write still counts as sent: its second retirement then runs and records a
    `memory_belief_sources_retire` failure for a row that never lands; or when one whose
    answer was lost, whose row may be in, does not."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.store import pg_memory

    raised: dict[str, BaseException] = {
        "head": pg_memory.HeadMoved(),
        "scope": pg_memory.AdmissionMoved({("o", "ns"): 12}),
        "protected": MemoryProtectedError("fact", "pin", "update", memory_id=FACT, version=1),
        "policy": AdmissionContendedError("the write policy changed while it was checked"),
        "answer_lost": PostgresUnavailableError("lost", outcome_unknown=True),
    }

    async def commit(*a: Any, **kw: Any) -> None:
        raise raised[refusal]

    monkeypatch.setattr(set_commit.pg_publish, "commit", commit)
    row = build_memory_version_row(_kept_row(), version=2)
    w = set_commit._SetWrite(
        input=MemorySetInput(org="o", namespace="ns", agent="a", memory_key="fact", value="v"),
        version=2,
        retyped_from="",
        existing=None,
        expires_at=None,
        memory_row=row,
        generations={("o", "ns"): 10},
    )
    with pytest.raises((type(raised[refusal]), set_commit.VerdictStale)):
        await set_commit.commit_set_rows(w, [row], 0)
    assert w.sent is (refusal == "answer_lost")


@pytest.mark.parametrize("commit", ["answered", "lost"])
async def test_a_revision_committed_under_postgres_reports_its_commit_as_sent(
    monkeypatch: pytest.MonkeyPatch, commit: str
) -> None:
    """Under Postgres the revision tells its caller its commit is sent before the commit
    runs, so the second retirement runs whether the commit answered or its answer was
    lost, and confirmed once it answered, before its publication or record can fail.
    Fails when the landing reports only a commit it saw answered, or one it did not see
    answer as confirmed."""
    events: list[str] = []

    @asynccontextmanager
    async def fenced(*a: Any, **kw: Any) -> AsyncIterator[Any]:
        yield SimpleNamespace(mark_committed=lambda: events.append("committed"))

    async def committing(*a: Any, **kw: Any) -> Any:
        events.append("commit")
        if commit == "lost":
            raise ConnectionError("the commit's answer was lost")
        return object()

    async def published(committed: Any) -> None:
        return None

    monkeypatch.setattr(update, "fenced_once_committed", fenced)
    monkeypatch.setattr(update, "_commit_revision", committing)
    monkeypatch.setattr(update, "_publish_revision", published)
    landing = update._land_committed(
        _kept_row(),
        _revision(),
        [],
        None,
        object(),
        high=False,
        record=AsyncMock(),
        op="memory.update_by_id",
        own=True,
        on_sent=lambda: events.append("sent"),
        on_confirmed=lambda: events.append("confirmed"),
    )
    if commit == "lost":
        with pytest.raises(ConnectionError):
            await landing
        assert events == ["sent", "commit"]
    else:
        await landing
        assert events == ["sent", "commit", "committed", "confirmed"]


@pytest.mark.parametrize("publish_now", [True, False])
async def test_a_put_back_write_under_postgres_reports_its_commit_as_sent_and_confirmed(
    monkeypatch: pytest.MonkeyPatch, publish_now: bool
) -> None:
    """Under Postgres a restore batch's insert reports its commit as sent before the commit
    and as confirmed once it answered, before its publication; a copy, a rollback batch or
    a declassification over the heads it read reports the send before its commit. Fails
    when the insert funnel reports neither under Postgres, so a put-back writer skips its
    second retirement, or reports the commit confirmed only after a publication that may
    stay pending."""
    from server.memory.store import inserts, lifecycle, pg_publish

    events: list[str] = []

    async def commit(rows: Any, **kw: Any) -> Any:
        events.append("commit")
        return SimpleNamespace(seqs=[], deadline=0.0)

    async def publish(committed: Any) -> None:
        events.append("publish")

    async def heard(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr("server.core.pg.enabled", lambda: True)
    monkeypatch.setattr(pg_publish, "commit", commit)
    monkeypatch.setattr(pg_publish, "publish", publish)
    monkeypatch.setattr(lifecycle, "_hear_evidence", heard)
    monkeypatch.setattr(lifecycle, "check_memory_rows", lambda rows: None)
    monkeypatch.setattr(inserts, "check_memory_rows", lambda rows: None)
    row = build_memory_version_row(_stored(2, ("hr#0",), HR_ONLY), version=2)
    await inserts.insert_memory_versions(
        [row],
        publish_now=publish_now,
        on_send=lambda: events.append("sent"),
        on_inserted=lambda: events.append("confirmed"),
    )
    assert events == ["sent", "commit", "confirmed", *(["publish"] if publish_now else [])]
    events.clear()
    await lifecycle.insert_versions_over_heads(
        [row],
        [_CAPTURED_HEAD],
        on_send=lambda: events.append("sent"),
        on_commit=lambda: events.append("confirmed"),
    )
    assert events == ["sent", "commit", "confirmed", "publish"]


async def test_links_that_cannot_be_retired_leave_the_revision_unwritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails closed on either path: a retirement that fails stops memory.set before its
    label set and row, and a share by id before its revision lands."""
    recorded: list[Any] = []
    landed: list[Any] = []

    async def record_write(*a: Any, **kw: Any) -> None:
        recorded.append(a)

    async def land(*a: Any, **kw: Any) -> None:
        landed.append(a)

    async def after(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(apart_turns, "retire_links_of", _refused)
    monkeypatch.setattr(set_commit.labels, "record_write", record_write)
    monkeypatch.setattr(update.pg, "enabled", lambda: False)
    monkeypatch.setattr(update, "_land_inserted", land)
    kept = _kept_row()
    w = _set_write(_revision(), kept, kept)
    w.label = _label("hr#0")
    with pytest.raises(RuntimeError, match="unavailable"):
        await set_commit._store_label_state(w)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="unavailable"):
        await update._land_revision(
            kept,
            _revision(),
            [],
            None,
            object(),
            searchable=False,
            high=False,
            record=after,
            op="memory.update_by_id",
            own=True,
        )
    assert recorded == [] and landed == []


# --- a capture's link and its repair ---------------------------------------------------


def _at(version: int, label: int | None = CAPTURED) -> dict[str, Any]:
    """What a capture records of the fact it stored apart: the version and, unless `label`
    is None, that version's label columns."""
    if label is None:
        return {"version": version}
    return {"version": version, "label_set_id": label, "reach_removed": []}


def _failed_link(**payload: Any) -> pf.ProjectionFailureRow:
    """The failure a capture recorded when its link of the fact it stored apart failed
    (`extract.evidence._link_apart`), its payload `payload` beside the turn and the id."""
    return pf.ProjectionFailureRow(
        failure_id="00000000-0000-0000-0000-0000000000c1",
        org="o",
        namespace=SHADOW,
        agent="a",
        projection=pf.BELIEF_SOURCES_APART,
        source_operation="memory.set_from_messages",
        source_resource_id="r",
        memory_keys=["fact"],
        error_type="RuntimeError",
        error_message="insert failed",
        payload={"evidence_ids": [TURN_LATE], "memory_ids": [FACT], "user_id": "alice", **payload},
    )


async def _late_links(ch: KeptCH) -> list[dict[str, Any]]:
    """Every version of the links to the later turn."""
    return await ch.query_all(
        "SELECT org, namespace, memory_key, toString(memory_id) AS memory_id,"
        " toString(evidence_id) AS evidence_id, support_type, char_start, char_end,"
        " created_at, tombstoned_at FROM loom.memory_belief_sources"
        f" WHERE evidence_id = '{TURN_LATE}' ORDER BY created_at",
        {},
    )


def _late_link(created_at: datetime, tombstoned_at: datetime | None = None) -> dict[str, Any]:
    """A version of the link of the fact to the later turn, as a capture or repair writes
    it over the whole window, and as a retirement tombstones it."""
    return {
        "org": "o",
        "namespace": SHADOW,
        "memory_key": "fact",
        "memory_id": FACT,
        "evidence_id": TURN_LATE,
        "support_type": "extracted_from",
        "char_start": 0,
        "char_end": 0,
        "created_at": created_at,
        "tombstoned_at": tombstoned_at,
    }


def _moves_once_linked(monkeypatch: pytest.MonkeyPatch, ch: KeptCH, label: int = HR_ONLY) -> None:
    """A write lands right after the links are in: the fact's version 2, under `label`, by
    default a narrowing one, `hr` alone."""
    link = evidence.link_belief_sources

    async def linked_then_moved(**kw: Any) -> None:
        await link(**kw)
        await ch.execute(_memory(SHADOW, 2, label))

    monkeypatch.setattr(evidence, "link_belief_sources", linked_then_moved)


async def _retried(
    monkeypatch: pytest.MonkeyPatch, ch: KeptCH, failure: pf.ProjectionFailureRow
) -> pf.ProjectionFailureRetryResult:
    """The repair's retry of `failure` over `ch`."""
    monkeypatch.setattr(
        "server.memory.store.conflict_resolver.under_erasure", AsyncMock(return_value=False)
    )
    return await pf._retry(failure, ch=ch)


@needs_ch
async def test_a_failed_link_is_retried_onto_the_version_its_capture_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fact stands at the version the capture stored: the retry links it to the turn,
    whose link reads back as written."""
    ch = _world(tmp_path, monkeypatch)
    result = await _retried(monkeypatch, ch, _failed_link(versions={FACT: _at(1)}))
    assert (result.retried, result.resolved, result.abandoned, result.error) == (
        True,
        True,
        False,
        "",
    )
    assert await _late_links(ch) == [_late_link(LINKED_AT)]


@needs_ch
async def test_a_failed_link_is_retried_onto_the_turns_and_spans_its_capture_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The capture recorded the turn it links the fact to, among the two of its window, with
    its span and support type. Fails when the retry links the fact to every turn of the
    window under `extracted_from` with no span, which `memory.evidence` then serves as
    cited turns the fact never drew on."""
    ch = _world(tmp_path, monkeypatch)
    lexical = {"support_type": "lexical_support", "refs": [[TURN_LATE, 4, 9]]}
    failure = _failed_link(
        evidence_ids=[TURN_LATE, TURN_NEXT], versions={FACT: _at(1)}, links={FACT: lexical}
    )
    result = await _retried(monkeypatch, ch, failure)
    assert (result.resolved, result.reason) == (True, "")
    rows = await ch.query_all(
        "SELECT toString(evidence_id) AS evidence_id, support_type, char_start, char_end"
        f" FROM loom.memory_belief_sources WHERE evidence_id IN ('{TURN_LATE}', '{TURN_NEXT}')",
        {},
    )
    assert rows == [
        {
            "evidence_id": TURN_LATE,
            "support_type": "lexical_support",
            "char_start": 4,
            "char_end": 9,
        }
    ]


@needs_ch
async def test_a_failed_link_retried_after_a_declassification_links_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`legal` is dropped after the capture's link failed, so the fact's live version is
    the one under `hr` alone. Fails when the retry links that version to the turn, read
    under the label the capture stored, which a reader of `hr` then opens; the failure is
    given up, since no retry finds the stored version live again."""
    ch = _world(tmp_path, monkeypatch)
    _writer(monkeypatch, ch, [])
    await declassify_places.place("o", NS, _selected(), _label("hr#0"), lambda: None)
    await ch.execute(_memory(SHADOW, 2, HR_ONLY))
    result = await _retried(monkeypatch, ch, _failed_link(versions={FACT: _at(1)}))
    assert (result.resolved, result.abandoned, result.reason) == (False, True, "version_changed")
    assert await _late_links(ch) == []
    _reads(monkeypatch, HR_ONLY)
    assert await _served(monkeypatch, ch) == _KEPT


@needs_ch
async def test_a_failed_link_whose_row_moved_before_it_retries_retires_what_it_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An earlier attempt wrote the link and failed before its recheck; the fact then moved
    to version 2. Fails when the retry gives the failure up and leaves that link live."""
    ch = _world(tmp_path, monkeypatch)
    await ch.execute(_link(TURN_LATE, "2024-10-02 08:00:00"))
    await ch.execute(_memory(SHADOW, 2, HR_ONLY))
    result = await _retried(monkeypatch, ch, _failed_link(versions={FACT: _at(1)}))
    assert (result.abandoned, result.reason) == (True, "version_changed")
    assert await _late_links(ch) == [
        {**_late_link(datetime(2024, 10, 2, 8, 0, 0)), "char_start": 3, "char_end": 10},
        {**_late_link(NOW, NOW), "char_start": 3, "char_end": 10},
    ]


@needs_ch
async def test_a_retry_whose_row_moves_once_it_linked_retires_its_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fact moves right after the retry's link is in, before a writer's second
    retirement could see it. Fails when the retry does not read the row again, which
    leaves its link live under the narrower label."""
    ch = _world(tmp_path, monkeypatch)
    _moves_once_linked(monkeypatch, ch)
    await _retried(monkeypatch, ch, _failed_link(versions={FACT: _at(1)}))
    assert await _late_links(ch) == [_late_link(LINKED_AT), _late_link(NOW, NOW)]


@needs_ch
@pytest.mark.parametrize("linker", ["capture", "repair"])
async def test_a_link_of_a_row_revised_under_its_label_once_linked_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linker: str
) -> None:
    """A later version under the label set and removals the turn was read under, as a pin
    or the entity extractor writes, lands right after the capture's or the repair's link is
    in. Fails when the recheck compares versions alone and retires the link, which loses
    evidence no wider label ever reads."""
    ch = _world(tmp_path, monkeypatch)
    _moves_once_linked(monkeypatch, ch, CAPTURED)
    if linker == "capture":
        apart = [ApartLink("fact", FACT, "alice", 1, (CAPTURED, ()))]
        await extract_evidence._link_apart(ch, _capture(), apart, [TURN_LATE], _UNSCOPED)
    else:
        await _retried(monkeypatch, ch, _failed_link(versions={FACT: _at(1)}))
    assert await _late_links(ch) == [_late_link(LINKED_AT)]


@needs_ch
async def test_a_failed_link_of_a_row_that_left_the_shadow_is_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The capture's link landed, its recheck failed and recorded the failure, and the row
    then moved to the namespace, its version in the shadow superseded. Fails when the
    retry, finding no head in the shadow, leaves the link live under the row's key and id,
    which a later version of the id stored in the shadow again under another label
    reads; the failure is given up."""
    ch = _world(tmp_path, monkeypatch)
    await ch.execute(_link(TURN_LATE, "2024-10-02 08:00:00"))
    await ch.execute(_memory(NS, 2))
    await ch.execute(_memory(SHADOW, 3, CAPTURED, tombstoned=True))
    result = await _retried(monkeypatch, ch, _failed_link(versions={FACT: _at(1)}))
    assert (result.resolved, result.abandoned, result.reason) == (False, True, "version_changed")
    assert await _late_links(ch) == [
        {**_late_link(datetime(2024, 10, 2, 8, 0, 0)), "char_start": 3, "char_end": 10},
        {**_late_link(NOW, NOW), "char_start": 3, "char_end": 10},
    ]


@pytest.mark.parametrize(
    ("later", "recorded", "links"),
    [
        # A later version under the label the capture stored: the same readers.
        (CAPTURED, CAPTURED, True),
        # A later version under another label, as a declassification writes.
        (HR_ONLY, CAPTURED, False),
        # A version recorded without its label: that version alone.
        (CAPTURED, None, False),
    ],
)
@needs_ch
async def test_a_failed_link_is_retried_onto_a_later_version_only_under_the_same_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, later: int, recorded: int | None, links: bool
) -> None:
    """Another write of the key (a reinforcement, the entity extractor's version) lands
    after the capture's link failed. Fails when the retry gives up a later version under
    the label the capture stored, whose readers are the turns' readers, or links a later
    version under another label, or past a version recorded without its label."""
    ch = _world(tmp_path, monkeypatch)
    await ch.execute(_memory(SHADOW, 2, later))
    result = await _retried(monkeypatch, ch, _failed_link(versions={FACT: _at(1, recorded)}))
    expected = (True, "") if links else (False, "version_changed")
    assert (result.resolved, result.reason) == expected
    assert await _late_links(ch) == ([_late_link(LINKED_AT)] if links else [])


@needs_ch
async def test_a_failed_link_recorded_without_its_version_links_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails closed for a failure an older build recorded, which names no version: which
    version the turn was stored beside is unknown, so the retry links none and gives the
    failure up."""
    ch = _world(tmp_path, monkeypatch)
    result = await _retried(monkeypatch, ch, _failed_link())
    assert (result.resolved, result.abandoned, result.reason) == (
        False,
        True,
        "version_unrecorded",
    )
    assert await _late_links(ch) == []


@needs_ch
async def test_a_failed_link_waits_for_the_version_its_capture_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read that finds the row behind the version the capture recorded links nothing and
    leaves the failure open."""
    ch = _world(tmp_path, monkeypatch)
    result = await _retried(monkeypatch, ch, _failed_link(versions={FACT: _at(2)}))
    assert (result.retried, result.resolved, result.abandoned) == (True, False, False)
    assert result.error and await _late_links(ch) == []


@needs_ch
async def test_under_postgres_a_failed_link_waits_until_clickhouse_holds_the_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fact stands at version 2 under `hr` alone; a capture that read `legal` revises
    it at version 3 under the captured label, with the same id, and its link fails.
    Postgres holds version 3 while ClickHouse still holds version 2. Fails when the retry
    links the turn then: a reader of `hr`, whose reads judge the links by ClickHouse's
    copy, is served the turn read under `legal`. Once ClickHouse holds version 3 the retry
    links it."""
    ch = _world(tmp_path, monkeypatch)
    await ch.execute(_memory(SHADOW, 2, HR_ONLY))
    head = _stored(3, CAPTURED_ENTRIES, CAPTURED)

    async def authority(org: str, namespace: str, ids: list[str], **kw: Any) -> dict[str, Any]:
        return {FACT: head}

    async def heads(*a: Any, **kw: Any) -> dict[str, Any]:
        return {FACT: [head]}

    async def in_target(keys: list[Any], **kw: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr("server.core.pg.enabled", lambda: True)
    monkeypatch.setattr("server.memory.store.heads_by_ids_for_write", authority)
    monkeypatch.setattr(evidence, "heads_of_ids_for_write", heads)
    monkeypatch.setattr("server.memory.store.reads.pg_memory.heads_by_keys", in_target)
    failure = _failed_link(versions={FACT: _at(3)})
    with pytest.raises(ValueError, match="not in ClickHouse"):
        await pf._retry_apart_links(failure, [TURN_LATE], ch=ch)
    assert await _late_links(ch) == []
    await ch.execute(_memory(SHADOW, 3, CAPTURED))
    assert await pf._retry_apart_links(failure, [TURN_LATE], ch=ch) == ""
    assert await _late_links(ch) == [_late_link(LINKED_AT)]


def _capture() -> Any:
    return SimpleNamespace(org="o", namespace=NS, agent="a", user_id="alice", session_id="s1")


_UNSCOPED: dict[str, Any] = {
    "evidence_ids_by_memory_key": None,
    "evidence_refs_by_memory_key": None,
    "evidence_scope_by_memory_key": None,
}


@needs_ch
async def test_a_captures_link_of_a_row_that_stands_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fact still stands at the version the capture stored when the capture reads it
    again: its link stays."""
    ch = _world(tmp_path, monkeypatch)
    apart = [ApartLink("fact", FACT, "alice", 1, (CAPTURED, ()))]
    n = await extract_evidence._link_apart(ch, _capture(), apart, [TURN_LATE], _UNSCOPED)
    assert n == 1 and await _late_links(ch) == [_late_link(LINKED_AT)]


@needs_ch
async def test_a_captures_link_of_a_row_that_moved_is_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A narrowing write lands between the capture's link and its recheck, after the
    writer's own second retirement read the links. Fails when the capture does not read
    the row again, which leaves its link live under the narrower label."""
    ch = _world(tmp_path, monkeypatch)
    _moves_once_linked(monkeypatch, ch)
    apart = [ApartLink("fact", FACT, "alice", 1, (CAPTURED, ()))]
    await extract_evidence._link_apart(ch, _capture(), apart, [TURN_LATE], _UNSCOPED)
    assert await _late_links(ch) == [_late_link(LINKED_AT), _late_link(NOW, NOW)]
    _reads(monkeypatch, HR_ONLY)
    assert "the later turn" not in (await _served(monkeypatch, ch))["deep"]


@needs_ch
async def test_a_captures_link_of_a_row_left_behind_a_newer_version_in_the_namespace_is_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A declassification moved the fact to the namespace at version 2 and failed to
    supersede its shadow version, which a capture then links. Fails when the recheck reads
    the shadow head alone: it stands for the version linked, and the link stays live for a
    later version stored in the shadow under the same id."""
    ch = _world(tmp_path, monkeypatch)
    await ch.execute(_memory(NS, 2))
    apart = [ApartLink("fact", FACT, "alice", 1, (CAPTURED, ()))]
    await extract_evidence._link_apart(ch, _capture(), apart, [TURN_LATE], _UNSCOPED)
    assert await _late_links(ch) == [_late_link(LINKED_AT), _late_link(NOW, NOW)]


@needs_ch
async def test_a_captures_link_of_a_kept_row_beside_a_newer_shared_version_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Alice's kept version of the fact sits in the shadow at the identity of the shared
    version in the namespace, which is revised past it, and a capture links her kept
    version. Fails when the recheck judges the kept version by the shared one: it stands
    beside it, and the capture's evidence would be lost."""
    ch = _world(tmp_path, monkeypatch)
    await ch.insert("loom.memory", [build_memory_version_row(_kept_row(), version=2)])
    await ch.execute(_memory(NS, 3))
    apart = [ApartLink("fact", FACT, "alice", 2, (CAPTURED, ()))]
    await extract_evidence._link_apart(ch, _capture(), apart, [TURN_LATE], _UNSCOPED)
    assert await _late_links(ch) == [_late_link(LINKED_AT)]


@pytest.mark.parametrize("retired", [True, False])
async def test_a_capture_whose_recheck_fails_records_its_links_for_repair(
    monkeypatch: pytest.MonkeyPatch, retired: bool
) -> None:
    """A recheck that cannot read the rows leaves no link known to stand: the capture
    retires its own links of each row, then records them for the repair, which links only
    while a row stands for the version stored and reads it again, as for a failed link. A
    retirement that fails too stops there and leaves every row to that repair. A key
    written twice is recorded once, with its newer version, that version's label columns
    and the turns the capture links it to. Fails when the links stay live until the repair
    runs, a failed retirement keeps the failure unrecorded, or the rows after it are still
    tried; or when the retirement and the record, which a recheck that failed over heads
    the capture may not be served leads to, run on its counted work."""
    done: list[Any] = []
    private: list[bool] = []

    async def linked(*a: Any, **kw: Any) -> int:
        return 1

    async def retire(org: str, shadow: str, key: str, mid: str, **kw: Any) -> None:
        private.append(diagnostics.codes_only())
        done.append(("retire", shadow, key, mid, kw["only"]))
        if not retired:
            raise RuntimeError("the backend is unavailable")

    async def record(_input: Any, **kw: Any) -> None:
        private.append(diagnostics.codes_only())
        done.append(kw)

    monkeypatch.setattr(extract_evidence, "_link_pairs", linked)
    monkeypatch.setattr(evidence, "unlink_moved", _refused)
    monkeypatch.setattr(apart_turns, "retire_links", retire)
    monkeypatch.setattr(extract_evidence, "record_input_projection_failure", record)
    apart = [
        ApartLink("fact", FACT, "alice", 1, (CAPTURED, ())),
        ApartLink("fact", FACT, "alice", 0, None),
        ApartLink("note", SOURCE, "alice", 3, (CAPTURED, ())),
    ]
    n = await extract_evidence._link_apart(object(), _capture(), apart, [TURN_LATE], _UNSCOPED)
    assert n == 0
    tried = [("retire", SHADOW, "fact", FACT, [TURN_LATE])]
    if retired:
        tried.append(("retire", SHADOW, "note", SOURCE, [TURN_LATE]))
    assert [d for d in done if isinstance(d, tuple)] == tried
    failures = done[len(tried) :]
    # A capture with no scoped refs links each row to every turn, with no span.
    every_turn = {"support_type": "extracted_from", "refs": [[TURN_LATE, 0, 0]]}
    assert [(f["projection"], f["namespace"], f["payload"]) for f in failures] == [
        (
            pf.BELIEF_SOURCES_APART,
            SHADOW,
            {
                "evidence_ids": [TURN_LATE],
                "memory_ids": [FACT, SOURCE],
                "versions": {FACT: _at(1), SOURCE: _at(3)},
                "links": {FACT: every_turn, SOURCE: every_turn},
            },
        )
    ]
    assert private == [True] * len(done)


class _Statements:
    """A client that answers every read with no rows and records, for each statement,
    whether it reads with sequential consistency."""

    def __init__(self) -> None:
        self.sequential: list[bool] = []

    async def query_all(self, sql: str, params: Any = None, settings: Any = None, **_: Any) -> Any:
        sent = ch_module.statement_settings(sql, settings)
        on = sent.get("select_sequential_consistency") == 1 or "sequential_consistency" in sql
        self.sequential.append(on)
        return []

    async def insert(self, *a: Any, **kw: Any) -> None:
        return None


async def test_the_rechecks_read_with_sequential_consistency_whatever_the_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With `LOOM_CH_READ_YOUR_WRITES` off, the capture's recheck and the repair still read
    the heads with sequential consistency. Fails when a head read goes without it, which
    can miss a version a writer has stored and leave a link live under it."""
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_read_your_writes", False)
    client = _Statements()
    await evidence.unlink_moved("o", SHADOW, {FACT: ("fact", 1, None)}, [TURN_LATE], ch=client)
    failure = _failed_link(versions={FACT: _at(1)})
    assert await pf._retry_apart_links(failure, [TURN_LATE], ch=client) == "version_changed"
    # A head found: the recheck reads the key in the namespace too.
    found = client.sequential[:]
    head = _stored(1, ("hr#0", "legal#0"), CAPTURED)

    async def heads(*a: Any, **kw: Any) -> dict[str, Any]:
        return {FACT: [head]}

    monkeypatch.setattr(evidence, "heads_of_ids_for_write", heads)
    await evidence.unlink_moved("o", SHADOW, {FACT: ("fact", 1, None)}, [TURN_LATE], ch=client)
    assert len(client.sequential) > len(found)
    assert client.sequential and all(client.sequential), client.sequential


@needs_ch
async def test_under_postgres_a_recheck_reads_the_authoritys_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the recheck reads the head from Postgres, which holds
    the row's next version while ClickHouse still serves the one the capture linked: the
    capture's link is retired."""
    ch = _world(tmp_path, monkeypatch)
    await ch.execute(_link(TURN_LATE, "2024-10-02 08:00:00"))
    moved = build_memory_version_row(
        _kept_row(), version=2, input_namespaces=["hr#0"], label_set_id=HR_ONLY
    )

    async def authority(org: str, namespace: str, ids: list[str], **kw: Any) -> list[Any]:
        assert (org, namespace, ids, kw) == ("o", SHADOW, [FACT], {"include_tombstoned": True})
        return [moved]

    async def in_target(keys: list[Any], **kw: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr("server.memory.store.reads.pg.enabled", lambda: True)
    monkeypatch.setattr("server.memory.store.reads.pg_memory.heads_of_ids", authority)
    monkeypatch.setattr("server.memory.store.reads.pg_memory.heads_by_keys", in_target)
    await evidence.unlink_moved("o", SHADOW, {FACT: ("fact", 1, None)}, [TURN_LATE], ch=ch)
    assert await _late_links(ch) == [
        {**_late_link(datetime(2024, 10, 2, 8, 0, 0)), "char_start": 3, "char_end": 10},
        {**_late_link(NOW, NOW), "char_start": 3, "char_end": 10},
    ]


# --- a head read behind a revision under a narrower label -----------------------------


def test_a_capture_that_revises_a_shadow_row_keeps_its_id_under_a_label_admitting_fewer() -> None:
    """A capture that read `legal` revises the fact the shadow holds under `hr`: a keyed
    write stores its computed label with the served version's entries added
    (`labels.stored_label`), under the id of the row it revises
    (`write._set_build_memory_row`), so the revision admits no reader of `hr` who does not
    read `legal`, and nothing retires the links of the version it replaces
    (`labels.reads_links_wider`). Its own links to the turns it stored beside it stand."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import write

    head = _stored(2, ("hr#0",), HR_ONLY)
    stored = label_rules.stored_label(label_rules.row_label(head), _label("legal#0"))
    assert stored is not None and sorted(stored.entries) == ["hr#0", "legal#0"]
    w = set_commit._SetWrite(
        input=MemorySetInput(
            org="o", namespace=NS, agent="a", user_id="alice", memory_key="fact", value="v2"
        ),
        version=3,
        retyped_from="",
        existing=head,
        expires_at=None,
        serialized_value='"v2"',
    )
    w.label = stored
    write._set_build_memory_row(w)
    revision = w.memory_row
    assert (revision["memory_id"], revision["namespace"], revision["version"]) == (FACT, SHADOW, 3)
    assert sorted(revision["input_namespaces"]) == ["hr#0", "legal#0"]
    # Neither label set carries a document's items.
    items: dict[int, tuple[Any, ...]] = {HR_ONLY: (), revision["label_set_id"]: ()}
    assert not label_rules.reads_links_wider(head, revision, items)


@needs_ch
async def test_a_head_read_behind_a_revision_under_a_narrower_label_serves_none_of_its_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fact stands at version 2 under `hr`, its links to the turn stored apart retired
    when `legal` was dropped. A capture that read `legal` then revises it at version 3 under
    `hr` and `legal`, with the same id, and links it to the turn it stored beside it. A
    reader of `hr` alone whose head read a replica that trails answered with version 2
    reads the links next. Fails when the links are judged by that head and not, in their
    own statement, by the memory's newest version under the reader's label condition:
    `memory.evidence` serves the turn read under `legal`."""
    ch = _world(tmp_path, monkeypatch)
    await apart_turns.retire_links("o", SHADOW, "fact", FACT)
    for statement in (
        _memory(SHADOW, 2, HR_ONLY),
        _memory(SHADOW, 3, CAPTURED),
        _link(TURN_LATE, "2024-10-04 08:00:00"),
    ):
        await ch.execute(statement)
    _reads(monkeypatch, HR_ONLY)
    assert await _served(monkeypatch, ch) == {"linked": [], "deep": [], "passage": []}


@needs_ch
async def test_a_publication_request_holder_is_served_none_of_the_turns_its_version_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader who holds no label set of the shadow and an open publication request of the
    fact's version under the captured label reads that version's head, and is served none
    of the turns its links name: the links are judged with no requested version
    (`named_memories.fill_terms`). Fails when `memory.evidence` judges them by that head
    alone: it serves the turn read under `legal`."""
    ch = _world(tmp_path, monkeypatch)
    request = RequestedRow(FACT, CAPTURED, "b" * 64, NS)

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, requested={SHADOW: (request,)})

    monkeypatch.setattr(label_scope, "_loader", loader)
    alice = Identity(org="o", namespace=NS, agent="a", user_id="alice", session_id="-")
    head = await get_by_key(alice, "fact", scope=WHOLE_NAMESPACE, ch=ch, fresh=True)
    assert head is not None and (head.memory_id, head.namespace) == (FACT, SHADOW)
    assert await _served(monkeypatch, ch) == {"linked": [], "deep": [], "passage": []}
