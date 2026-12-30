"""memory.related records each row it serves under the namespace the row is stored in.

A labelled write is stored in its target's derived shadow (`naming.shadow_of`), and a read
lets in the shadow rows whose label set the caller holds. The source row, whose entities
the answer serves, and each match, whose excerpt it serves, go to the run's record with
their stored namespace and label columns, so a shadow row adds its label set, and a write
the run makes next carries the set's entries, never landing unlabelled in the target. The
answer names no shadow, and a decision's trust fields are read from the row served. A
match's receipt names the namespace the row is stored in, at the version the read noted.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest

from server.core import request_work
from server.memory import store as memory_repo
from server.memory.api.models_graph import MemoryRelatedInput, MemoryRelatedOutput
from server.memory.app import dedup, labels, run_reads
from server.memory.app import read_receipts as rr
from server.memory.domain.labels import token_run_key
from server.memory.domain.read_receipts import MEMORY
from server.memory.store import run_reads as run_reads_store
from server.memory.store.rows import MemoryRow
from server.observability import metrics
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.receipt_fakes import captured_inserts, receipt, receipts_of, run
from tests.unit.test_label_for_write import LABEL_READS, STABLE, World
from tests.unit.test_label_for_write import world as world  # the fixture
from tests.unit.test_run_reads_record import _CH, ORG, SETS, _bot, _recorded, recording_store

SHADOW = "team~derived"
RELATED = OPERATIONS_BY_NAME["memory.related"]


# The real statements, each answered by a fake that trims a stored row to its SELECT list.
FIND = memory_repo.find_related_by_entities


def _selected(sql: str, row: dict[str, Any]) -> dict[str, Any]:
    """`row` as ClickHouse answers `sql`: the columns its SELECT list names, each by its
    alias where it has one."""
    listed = sql.split("SELECT", 1)[1].split(" FROM ", 1)[0]
    names = {part.split()[-1] for part in listed.split(",")}
    return {k: v for k, v in row.items() if k in names}


class _MemoryCH:
    """`loom.memory` holding `source` and the matches `rows`, every column stored."""

    def __init__(self, source: dict[str, Any], rows: list[dict[str, Any]]) -> None:
        self.source, self.rows = source, rows

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return _selected(sql, self.source)

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        return [_selected(sql, r) for r in self.rows]


def _stored(key: str, namespace: str, label_set_id: int, removed: list[str]) -> dict[str, Any]:
    return {
        "memory_id": f"00000000-0000-0000-0000-00000000000{key[-1]}",
        "memory_key": key,
        "memory_type": "decision",
        "version": 3,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "source_class": "asserted",
        "namespace": namespace,
        "label_set_id": label_set_id,
        "reach_removed": removed,
        "entities": ["kafka"],
        "sensitivity": "",
        "value_preview": f'"text of {key}"',
        "shared_entities": ["kafka"],
        "overlap_count": 1,
    }


def _finds(
    monkeypatch: pytest.MonkeyPatch, source: dict[str, Any], rows: list[dict[str, Any]]
) -> list[list[tuple[str, str]]]:
    """Serve `source` and its matches `rows` through the real statements; returns the
    (namespace, key) of each decision whose trust fields the handler asks for."""
    client: Any = _MemoryCH(source, rows)  # answers the two reads the statements make

    async def find(identity: Any, memory_key: str, **kw: Any) -> Any:
        kw.pop("groups")  # each source entity its own group: no identity read
        return await FIND(identity, memory_key, ch=client, **kw)

    trusted: list[list[tuple[str, str]]] = []

    async def trust(org: str, pairs: Any, **_: Any) -> None:
        trusted.append([(str(r["namespace"]), str(r["memory_key"])) for _m, r in pairs])

    monkeypatch.setattr(memory_repo, "find_related_by_entities", find)
    monkeypatch.setattr(dedup, "apply_head_trust", trust)
    return trusted


def _input() -> MemoryRelatedInput:
    return MemoryRelatedInput(org=ORG, namespace="team", agent="a", memory_key="src")


async def test_each_served_row_is_noted_under_its_stored_namespace_and_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The served op: the handler under its receipts wrapper. Fails when a match or the
    source is noted under the namespace asked without its label columns: a shadow row
    then records no set, and a target row its target's removal summary in place of its
    own removals."""
    trusted = _finds(
        monkeypatch,
        _stored("src0", SHADOW, 7, []),
        [_stored("k1", SHADOW, 41, []), _stored("k2", "team", 0, ["e1#4:everyone"])],
    )
    with request_work.collect_served() as served:
        out = await RELATED.handler(_input())
    assert isinstance(out, MemoryRelatedOutput)
    assert served.label_sets == {(SHADOW, 7), (SHADOW, 41)}
    assert served.removals == {"e1#4"}
    assert served.namespaces == {"team"}
    # The wrapper also notes each item's namespace without label columns
    # (`read_receipts._note_items`), which records what any row there could carry beside
    # what the handler noted, never less.
    assert served.fallback_shadows == {SHADOW} and served.fallback_targets == {"team"}
    # Each decision's trust fields are read from the row served, the shadow's included.
    assert trusted == [[(SHADOW, "k1"), ("team", "k2")]]
    assert [h.memory_key for h in out.results] == ["k1", "k2"]
    assert "~derived" not in out.model_dump_json()


async def test_a_shadow_source_records_its_set_beside_target_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The source is no item of the answer, so only the handler's note records the set of
    a source stored in the shadow. Fails when the source is not noted: every item is a
    row of `team`, and the run's record then holds no set of the shadow."""
    _finds(monkeypatch, _stored("src0", SHADOW, 7, []), [_stored("k2", "team", 0, [])])
    with request_work.collect_served() as served:
        await RELATED.handler(_input())
    assert served.label_sets == {(SHADOW, 7)} and served.fallback_shadows == set()


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[list[dict[str, Any]]]]:
    """Receipts on and every live replica able to erase them: the rows of each insert."""
    yield from captured_inserts(monkeypatch)


@pytest.fixture
def private_written(
    written: list[list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> list[list[dict[str, Any]]]:
    """The rows of each insert into the private store, beside `written`'s."""
    batches: list[list[dict[str, Any]]] = []

    async def insert(rows: list[dict[str, Any]], **_kw: Any) -> None:
        batches.append(rows)

    monkeypatch.setattr(rr.PRIVATE, "insert", insert)
    return batches


def test_the_receipt_of_a_shadow_match_names_the_shadow_at_the_version_read(
    written: list[list[dict[str, Any]]],
    private_written: list[list[dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read notes a match's version under the namespace the row is stored in, and the
    receipt names the row there: a shadow's, filed in the private store, as a search's or
    a timeline's is, while the namespace's own match stays in the ordinary table. Fails
    when the receipt names the namespace asked, where no read noted a version: the match
    is then filed at version 0."""
    _finds(
        monkeypatch,
        _stored("src0", "team", 0, []),
        [_stored("k1", SHADOW, 41, []), _stored("k2", "team", 0, [])],
    )
    out = run(RELATED.handler, _input())
    assert [h.memory_key for h in out.results] == ["k1", "k2"]
    assert receipts_of(written) == [receipt(MEMORY, "team", "k2", 3)]
    assert receipts_of(private_written) == [receipt(MEMORY, SHADOW, "k1", 3)]


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, world: World) -> Iterator[_CH]:
    """A recording store over the label state `world` answers: each read's rows are what
    the run's record inserted."""
    yield from recording_store(monkeypatch)


async def test_a_write_after_a_related_read_of_a_shadow_row_carries_its_set(
    store: _CH, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bot's run reads, through memory.related, an excerpt of a row stored in the shadow
    under a set whose entry names `hr`; its next memory.set into `team` carries `hr`, and
    so is stored in the shadow. Fails when the related read records only `team`: the
    write's label then names nothing and it lands unlabelled in `team`, readable by every
    reader of `team`."""
    SETS[SHADOW] = ((41, ("hr#0",)),)
    _finds(monkeypatch, _stored("src0", "team", 0, []), [_stored("k1", SHADOW, 41, [])])
    auth = _bot()
    with request_work.collect_served() as served:
        # What the request's label scope admits in the shadow, as its loader notes it.
        request_work.note_admitted({SHADOW: (41,)}, {})
        rec = await run_reads.recording(RELATED, auth, ORG, _input(), "team")
        assert rec is not None
        answer = await RELATED.handler(_input())
    await run_reads.record_reply(rec, RELATED, "team", served, answer)
    assert _recorded(store) == [("hr", 0), ("team", 0)]

    # The write reads back what the run recorded.
    p = run_reads.principal(auth)
    assert p is not None
    store.levels[token_run_key(p, "")] = store.rows()
    monkeypatch.setattr(run_reads, "label_reads", LABEL_READS)
    monkeypatch.setattr(run_reads, "_reads", lambda: run_reads_store)
    ctx = labels.WriteContext(ORG, "team", STABLE, auth, p, "")  # type: ignore[arg-type]
    label = await labels.label_for_write(ctx, labels.Declared((), "", None))
    assert label.entries == ("hr#0",)


async def _recorded_reply(
    monkeypatch: pytest.MonkeyPatch, source: MemoryRow | None
) -> tuple[MemoryRelatedOutput, list[tuple[str, str]]]:
    """A bot's memory.related of a source the read finds no entities on, and the probe of
    whether it exists answers `source`, recorded as the transport records it, under a
    scope that admits the shadow's set 41; with the fallbacks the record counted."""
    counted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        metrics, "count_run_reads_label_fallback", lambda kind, op: counted.append((kind, op))
    )

    async def find(*args: Any, **kwargs: Any) -> Any:
        return ([], [], {})

    async def get_by_key(*args: Any, **kwargs: Any) -> MemoryRow | None:
        return source

    monkeypatch.setattr(memory_repo, "find_related_by_entities", find)
    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    with request_work.collect_served() as served:
        request_work.note_admitted({SHADOW: (41,)}, {})
        rec = await run_reads.recording(RELATED, _bot(), ORG, _input(), "team")
        assert rec is not None
        answer = await RELATED.handler(_input())
    await run_reads.record_reply(rec, RELATED, "team", served, answer)
    assert isinstance(answer, MemoryRelatedOutput)
    return answer, counted


async def test_a_related_read_of_a_missing_key_records_no_set_and_counts_no_fallback(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply that found no source served no row. Fails when memory.related's answer
    fields are not listed (`run_reads._SERVED_IN`): the record then takes every set the
    scope admits in the shadow, `hr`, and counts a shadow fallback."""
    SETS[SHADOW] = ((41, ("hr#0",)),)
    answer, counted = await _recorded_reply(monkeypatch, None)
    assert answer.reason == "source_not_found"
    assert _recorded(store) == [("team", 0)]
    assert counted == []


async def test_a_labelled_source_without_entities_records_its_set(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`source_has_no_entities` says the source row exists, so the record takes that row,
    stored in the shadow under the set 41, whose entry names `hr`. Fails when the probed
    row is not noted: the reply then records `team` alone."""
    SETS[SHADOW] = ((41, ("hr#0",)),)
    source = MemoryRow(
        memory_id="00000000-0000-0000-0000-000000000001",
        org=ORG,
        namespace=SHADOW,
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="src",
        memory_type="semantic",
        value="v",
        confidence=1.0,
        version=3,
        pinned=False,
        created_at=datetime(2026, 9, 19),
        expires_at=None,
        label_set_id=41,
        reach_removed=[],
    )
    answer, counted = await _recorded_reply(monkeypatch, source)
    assert answer.reason == "source_has_no_entities"
    assert _recorded(store) == [("hr", 0), ("team", 0)]
    assert counted == []
