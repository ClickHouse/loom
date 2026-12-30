"""A declassification discloses a labelled memory row, never the turns a capture stored
beside it in the shadow: the declassify writer (`declassify_places.place`, which a
disclosure of a labelled row shares) retires the row's links stored in the shadow to turns
stored there before it writes the row's new version. Otherwise the memory's later versions
under the same id read those links under a label that admits readers the turns' label did
not: the row left in the shadow with fewer namespaces, or moved to the target and then
revised under another label. `memory.evidence`, `memory.ask`'s deep pass and search's
source passages follow a memory's links by its id and judge a turn by the memory row
alone, since `loom.memory_evidence` has no label column. A kept row's disclosure retires
them too, before its copy is written (`disclose_row._publish_copy`), and so does a
person's revision of their kept row that drops its kept entry, through memory.set
(`set_commit._store_label_state`) or a share by id (`update._land_revision`). The repair
of a capture's failed link links the fact's version the capture stored, never a later one
(`projection_failures._retry_belief_sources`). A link to a turn of the target, a person
erasure's read of the links and a failure to retire are checked too. Every statement runs
on clickhouse-local."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import label_scope
from server.core.label_scope import ItemRef, LabelScope
from server.memory.api.models_lifecycle import MemoryEvidenceInput
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app import (
    declassify_places,
    disclose_row,
    evidence,
    evidence_reads,
    set_commit,
    update,
)
from server.memory.app import projection_failures as pf
from server.memory.app.deep_evidence import fetch_raw_evidence
from server.memory.app.search import payload
from server.memory.domain.labels import LabelSet
from server.memory.store import apart_turns
from server.memory.store.declassify import Selected
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.memory_rows import memory_head

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

NS = "ns"
SHADOW = "ns~derived"
FACT = "00000000-0000-0000-0000-0000000000a1"
# The turn the capture stored beside the fact in the shadow, read under its label, and the
# turn of the namespace an earlier capture that restated the key stored there.
TURN_APART = "00000000-0000-0000-0000-0000000000e1"
TURN_HOME = "00000000-0000-0000-0000-0000000000e2"
# A source memory a consolidation link names: no turn.
SOURCE = "00000000-0000-0000-0000-0000000000f1"
APART_TEXT = "the turn read under legal"
HOME_TEXT = "the namespace turn"
# The fact's label set as captured, `legal` and `hr`; `hr` alone once `legal` is dropped;
# and `ops`, the label of a later revision after the fact moved to the namespace.
CAPTURED, HR_ONLY, OPS = 7, 9, 11


def _memory(namespace: str, version: int, label: int = 0, *, tombstoned: bool = False) -> str:
    tomb = "'2024-10-03 08:00:00'" if tombstoned else "NULL"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, memory_id, source_class, content_sha256, actor,"
        " label_set_id, tombstoned_at) VALUES"
        f" ('o', '{namespace}', 'a', 'alice', '-', 'fact', 'semantic', 'v', {version},"
        f" '{FACT}', 'extracted', '{'b' * 64}', 'human:alice@x.io', {label}, {tomb})"
    )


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


def _world(path: Path) -> KeptCH:
    """Alice's fact stored in the shadow under the captured label, linked in the shadow to
    the turn its capture stored there, to a turn of the namespace and to a source memory."""
    return KeptCH(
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
    )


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


def _writer(monkeypatch: pytest.MonkeyPatch, ch: Any, done: list[str]) -> None:
    """The declassify writer over `ch`, its version write and what follows it recorded in
    `done` in place of the memory store's."""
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

    async def heads(keys: Any, **kw: Any) -> dict[Any, Any]:
        return {k: head for k in keys if k[1] == SHADOW}

    async def written(*a: Any, **kw: Any) -> None:
        done.append("written")

    async def after(*a: Any, **kw: Any) -> None:
        return None

    repo = declassify_places.memory_repo
    monkeypatch.setattr(declassify_places, "get_client", lambda: ch)
    monkeypatch.setattr(repo, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(repo, "build_memory_version_row", lambda head, **kw: dict(kw))
    monkeypatch.setattr(repo, "insert_versions_over_heads", written)
    monkeypatch.setattr(declassify_places, "next_version", lambda: 2)
    monkeypatch.setattr(declassify_places, "version_over", lambda head: head.version + 1)
    monkeypatch.setattr(declassify_places.labels, "supersede_other_name", after)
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


# What the fact serves once its links to the turns stored apart are retired: the turn of
# the namespace, and the source memory's link, which names no turn.
_KEPT = {"linked": [TURN_HOME, SOURCE], "deep": [HOME_TEXT], "passage": [HOME_TEXT]}


async def test_a_row_left_in_the_shadow_serves_no_turn_its_dropped_label_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`legal` is dropped and the row stays in the shadow under `hr` alone: a reader of `hr`
    who does not read `legal` reads the row. Fails when the row's links to the turn its
    capture stored apart stay live, which every reader then opens through the row."""
    ch = _world(tmp_path)
    done: list[str] = []
    _writer(monkeypatch, ch, done)
    landed = await declassify_places.place("o", NS, _selected(), _label("hr#0"), lambda: None)
    assert landed is None and done == ["written"]
    await ch.execute(_memory(SHADOW, 2, HR_ONLY))
    _reads(monkeypatch, HR_ONLY)
    assert await _served(monkeypatch, ch) == _KEPT


async def test_a_row_moved_out_and_revised_back_under_another_label_serves_no_old_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The label empties, so the row moves to the namespace; a later write that reads `ops`
    revises the key, which stores its next version in the shadow under the same id. A
    reader of `ops` who reads neither `legal` nor `hr` reads it. Fails when the row's links
    to the turn stored apart stay live, which the revision then reads under `ops`."""
    ch = _world(tmp_path)
    done: list[str] = []
    _writer(monkeypatch, ch, done)
    moved = await declassify_places.place("o", NS, _selected(), _label(), lambda: None)
    assert moved is not None and done == ["written"]
    for row in (
        _memory(NS, 2),
        _memory(SHADOW, 3, CAPTURED, tombstoned=True),
        _memory(SHADOW, 4, OPS),
        _memory(NS, 5, tombstoned=True),
    ):
        await ch.execute(row)
    _reads(monkeypatch, OPS)
    assert await _served(monkeypatch, ch) == _KEPT


async def test_a_person_erasure_still_finds_the_turns_of_retired_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person erasure of the fact deletes the turns its links name, retired ones too
    (`apart_turns.linked`): the turn stays in the shadow, where only the erasure reaches
    it."""
    ch = _world(tmp_path)
    _writer(monkeypatch, ch, [])
    await declassify_places.place("o", NS, _selected(), _label(), lambda: None)
    found = await apart_turns.linked("o", [((SHADOW, "a", "alice", "-", "fact"), 10**18)], ch=ch)
    assert found[SHADOW].evidence_ids == sorted([TURN_APART, TURN_HOME, SOURCE])


async def test_links_that_cannot_be_retired_leave_the_row_unwritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails closed: a retirement that fails stops the row before its new version, so no
    reader is served the turns under the narrower label."""
    done: list[str] = []
    _writer(monkeypatch, object(), done)

    async def refused(*a: Any, **kw: Any) -> int:
        raise RuntimeError("the backend is unavailable")

    monkeypatch.setattr(apart_turns, "retire_links", refused)
    with pytest.raises(RuntimeError, match="unavailable"):
        await declassify_places.place(
            "o", NS, _selected(), _label("hr#0"), lambda: done.append("landed")
        )
    assert done == []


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
        input_namespaces=["hr#0", "user:alice#kept"],
        label_set_id=CAPTURED,
    )


def _publisher(monkeypatch: pytest.MonkeyPatch, ch: Any, sent: list[Any]) -> None:
    """The kept-row publisher over `ch`, the copy's write recorded in `sent` in place of
    memory.set's."""

    async def write(copy: Any, *, op: str, retry_what: str) -> Any:
        sent.append(copy)
        return SimpleNamespace(noop=False, merged_into_key="", _row={"memory_id": FACT})

    monkeypatch.setattr(disclose_row, "get_client", lambda: ch)
    monkeypatch.setattr(disclose_row, "handle_memory_set", write)


async def test_a_kept_rows_copy_serves_no_turn_its_kept_label_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Alice discloses her kept row, whose label also names `hr`: the copy is the row's
    next version in the shadow, under `hr` without her kept entry, which a reader of `hr`
    reads. Fails when the row's links to the turn its capture stored apart stay live, which
    that reader then opens through the copy."""
    ch = _world(tmp_path)
    sent: list[Any] = []
    _publisher(monkeypatch, ch, sent)
    item = ItemRef("kb-docs", "https://wiki.example.com/p")
    assert await disclose_row._publish_copy(_kept_row(), NS, (item,)) == {"memory_id": FACT}
    (copy,) = sent
    assert (copy.namespace, copy._label.entries, copy._disclosed) == (NS, ("hr#0",), (item,))
    await ch.execute(_memory(SHADOW, 2, HR_ONLY))
    _reads(monkeypatch, HR_ONLY)
    assert await _served(monkeypatch, ch) == _KEPT


async def test_links_that_cannot_be_retired_leave_the_copy_unwritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails closed: a retirement that fails stops the disclosure before the copy's write."""
    sent: list[Any] = []
    _publisher(monkeypatch, object(), sent)

    async def refused(*a: Any, **kw: Any) -> int:
        raise RuntimeError("the backend is unavailable")

    monkeypatch.setattr(apart_turns, "retire_links", refused)
    item = ItemRef("kb-docs", "https://wiki.example.com/p")
    with pytest.raises(RuntimeError, match="unavailable"):
        await disclose_row._publish_copy(_kept_row(), NS, (item,))
    assert sent == []


# A later capture's turn stored beside the fact in the shadow, whose link failed.
TURN_LATE = "00000000-0000-0000-0000-0000000000e3"
LINKED_AT = datetime(2024, 10, 2, 8, 0, 0)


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


async def _retried(
    monkeypatch: pytest.MonkeyPatch, ch: KeptCH, failure: pf.ProjectionFailureRow
) -> tuple[pf.ProjectionFailureRetryResult, list[dict[str, Any]]]:
    """The repair's retry of `failure` over `ch`, and the links of the late turn after it."""
    monkeypatch.setattr(
        "server.memory.store.conflict_resolver.under_erasure", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(evidence, "naive_utc_now", lambda: LINKED_AT)
    await ch.execute(_turn(SHADOW, TURN_LATE, "the later turn"))
    result = await pf._retry(failure, ch=ch)
    links = await ch.query_all(
        "SELECT org, namespace, memory_key, toString(memory_id) AS memory_id,"
        " toString(evidence_id) AS evidence_id, support_type, char_start, char_end,"
        " created_at, tombstoned_at FROM loom.memory_belief_sources"
        f" WHERE evidence_id = '{TURN_LATE}'",
        {},
    )
    return result, links


async def test_a_failed_link_is_retried_onto_the_version_its_capture_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fact stands at the version the capture stored: the retry links it to the turn,
    whose link reads back as written."""
    ch = _world(tmp_path)
    result, links = await _retried(monkeypatch, ch, _failed_link(versions={FACT: 1}))
    assert (result.retried, result.resolved, result.abandoned, result.error) == (
        True,
        True,
        False,
        "",
    )
    assert links == [
        {
            "org": "o",
            "namespace": SHADOW,
            "memory_key": "fact",
            "memory_id": FACT,
            "evidence_id": TURN_LATE,
            "support_type": "extracted_from",
            "char_start": 0,
            "char_end": 0,
            "created_at": LINKED_AT,
            "tombstoned_at": None,
        }
    ]


async def test_a_failed_link_retried_after_a_declassification_links_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`legal` is dropped after the capture's link failed, so the fact's live version is
    the one under `hr` alone. Fails when the retry links that version to the turn, read
    under the label the capture stored, which a reader of `hr` then opens; the failure is
    given up, since no retry finds the stored version live again."""
    ch = _world(tmp_path)
    _writer(monkeypatch, ch, [])
    await declassify_places.place("o", NS, _selected(), _label("hr#0"), lambda: None)
    await ch.execute(_memory(SHADOW, 2, HR_ONLY))
    result, links = await _retried(monkeypatch, ch, _failed_link(versions={FACT: 1}))
    assert (result.resolved, result.abandoned, result.reason) == (False, True, "version_changed")
    assert links == []
    _reads(monkeypatch, HR_ONLY)
    assert await _served(monkeypatch, ch) == _KEPT


async def test_a_failed_link_recorded_without_its_version_links_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails closed for a failure an older build recorded, which names no version: which
    version the turn was stored beside is unknown, so the retry links none and gives the
    failure up."""
    ch = _world(tmp_path)
    result, links = await _retried(monkeypatch, ch, _failed_link())
    assert (result.resolved, result.abandoned, result.reason) == (
        False,
        True,
        "version_unrecorded",
    )
    assert links == []


async def test_a_failed_link_waits_for_the_version_its_capture_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read that trails the capture's write, as ClickHouse trails the Postgres authority,
    finds an older version: the retry links nothing and the failure stays open."""
    ch = _world(tmp_path)
    result, links = await _retried(monkeypatch, ch, _failed_link(versions={FACT: 2}))
    assert (result.retried, result.resolved, result.abandoned) == (True, False, False)
    assert result.error and links == []


def _revision(label: int) -> dict[str, Any]:
    """The version a revision of Alice's kept row stores under `hr` alone, its kept entry
    dropped, as its writer builds it before the insert."""
    return {
        "org": "o",
        "namespace": SHADOW,
        "memory_key": "fact",
        "memory_id": FACT,
        "version": 2,
        "input_namespaces": ["hr#0"],
        "label_set_id": label,
    }


def _shadow_client(monkeypatch: pytest.MonkeyPatch, ch: Any) -> None:
    """Every ClickHouse statement a revision's writer runs without a client named, on
    `ch`."""
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)


async def test_a_revision_through_set_that_drops_the_kept_entry_serves_no_kept_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Alice revises her kept row with `per_item_outcome: labelled` over memory.set: the
    row's next version stays in the shadow under `hr` without her kept entry. Fails when
    the row's links to the turn its capture stored apart stay live, which a reader of `hr`
    then opens through the revision."""
    ch = _world(tmp_path)
    _shadow_client(monkeypatch, ch)
    w = SimpleNamespace(
        input=SimpleNamespace(org="o", namespace=NS, dry_run=False),
        pair=None,
        label=None,
        existing=_kept_row(),
        memory_row=_revision(HR_ONLY),
    )
    await set_commit._store_label_state(w)  # type: ignore[arg-type]
    await ch.execute(_memory(SHADOW, 2, HR_ONLY))
    _reads(monkeypatch, HR_ONLY)
    assert await _served(monkeypatch, ch) == _KEPT


async def test_a_revision_through_set_that_keeps_the_kept_entry_keeps_its_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revision that keeps the row kept for Alice retires nothing: its readers are the
    ones the turns were read for."""
    ch = _world(tmp_path)
    _shadow_client(monkeypatch, ch)
    kept_again = {**_revision(CAPTURED), "input_namespaces": ["hr#0", "user:alice#kept"]}
    w = SimpleNamespace(
        input=SimpleNamespace(org="o", namespace=NS, dry_run=False),
        pair=None,
        label=None,
        existing=_kept_row(),
        memory_row=kept_again,
    )
    await set_commit._store_label_state(w)  # type: ignore[arg-type]
    asked = MemoryEvidenceInput(org="o", namespace=NS, agent="a", memory_key="fact")
    links = await evidence_reads._belief_links(ch, asked, FACT, SHADOW)
    assert sorted(str(link["eid"]) for link in links) == sorted([TURN_APART, TURN_HOME, SOURCE])


async def test_a_share_by_id_that_drops_the_kept_entry_serves_no_kept_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Alice shares her kept row (`memory.update_by_id` with `per_item_outcome: labelled`):
    its next version stays in the shadow under `hr` without her kept entry. Fails when the
    row's links to the turn its capture stored apart stay live before the revision lands."""
    ch = _world(tmp_path)
    _shadow_client(monkeypatch, ch)
    landed: list[dict[str, Any]] = []

    async def land(existing: Any, row: dict[str, Any], *a: Any, **kw: Any) -> None:
        landed.append(row)
        await ch.execute(_memory(SHADOW, 2, HR_ONLY))

    async def after(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(update.pg, "enabled", lambda: False)
    monkeypatch.setattr(update, "_land_inserted", land)
    monkeypatch.setattr("server.memory.app.publish_requests.withdraw_on_revision", after)
    row = _revision(HR_ONLY)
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


async def test_links_that_cannot_be_retired_leave_the_revision_unwritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails closed on either path: a retirement that fails stops memory.set before its
    label set and row, and a share by id before its revision lands."""
    recorded: list[Any] = []
    landed: list[Any] = []

    async def refused(*a: Any, **kw: Any) -> int:
        raise RuntimeError("the backend is unavailable")

    async def record_write(*a: Any, **kw: Any) -> None:
        recorded.append(a)

    async def land(*a: Any, **kw: Any) -> None:
        landed.append(a)

    async def after(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(apart_turns, "retire_links", refused)
    monkeypatch.setattr(set_commit.labels, "record_write", record_write)
    monkeypatch.setattr(update.pg, "enabled", lambda: False)
    monkeypatch.setattr(update, "_land_inserted", land)
    label = LabelSet(
        entries=("hr#0",), reach_removed=(), writer_rule="person", writer_kind="person"
    )
    w = SimpleNamespace(
        input=SimpleNamespace(org="o", namespace=NS, dry_run=False),
        pair=None,
        label=label,
        existing=_kept_row(),
        memory_row=_revision(HR_ONLY),
    )
    with pytest.raises(RuntimeError, match="unavailable"):
        await set_commit._store_label_state(w)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="unavailable"):
        await update._land_revision(
            _kept_row(),
            _revision(HR_ONLY),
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
