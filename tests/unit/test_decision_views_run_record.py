"""A decision a reader is served goes to the run's record (`decision_targets.reader_view`).

`knowledge.get` serves the scenario, outcome, stage and last writer of each decision its
document's marks and Rests on list name, a decision of another namespace (`peer/<key>`)
included. Its record takes the namespace the gate checked and the rows the handler noted,
its own document among them, so a decision view that noted nothing left the peer off the
record, and a labelled decision's set with it: the run's next write then landed without
the label of what it read. Each readable view now notes, beside the reply's own rows, the
rows in the reader's scope that made it readable and the record whose text it serves,
each with its label columns (`request_work.note_served_aside`). A view the reader is not
served notes nothing.

The reads run on clickhouse-local against the tables as schema.sql has them.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

from server.core import label_scope, naming, pg, request_work
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import ReadFilters
from server.knowledge.app import decision_mark_reads
from server.memory.app import decision_targets
from server.memory.store import pg_records, records
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.test_run_reads_record import (
    _CH,
    FALLBACKS,
    SETS,
    _bot,
    _record,
    _recorded,
    recording_store,
)

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, PEER = "acme", "team", "peer"
SHADOW = naming.shadow_of(PEER)
D = "decision:" + "a" * 16
GET = OPERATIONS_BY_NAME["knowledge.get"]
REMOVAL = "fin#3:default_label"
SCENARIO = "How releases roll out"
RECORD = json.dumps({"scenario": SCENARIO, "outcome": "Blue-green", "category": "deploy"})
RID = "00000000-0000-0000-0000-000000000001"
OWN_ANN = ReadFilters(scope="own_user", user_id="ann", session_id=None)


def _memory(
    namespace: str, user: str, version: int, actor: str, *, set_id: int = 0, removed: bool = False
) -> str:
    removals = [REMOVAL] if removed else []
    return (
        f"('{ORG}', '{namespace}', 'a', '{user}', '-', '{D}', 'decision', {version}, "
        f"'active', '{actor}', {set_id}, {removals!r})"
    )


def _record_row(
    namespace: str, user: str, *, set_id: int = 0, removed: bool = False, status: str = "active"
) -> str:
    removals = [REMOVAL] if removed else []
    return (
        f"('{ORG}', '{namespace}', 'decision', '{D}', '{RID}', 'a', '{user}', '-', "
        f"'{RECORD}', '{status}', 1, '2026-03-01 12:00:00', {set_id}, {removals!r})"
    )


MEMORY = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
    "memory_type, version, status, actor, label_set_id, reach_removed) VALUES "
)
RECORD_COLUMNS = (
    "(org, namespace, schema_name, memory_key, record_id, identity_agent, user_id, "
    "session_id, record_json, status, version, created_at, label_set_id, reach_removed)"
)


def _local(rows: list[str], recs: list[str]) -> LocalCH:
    """The decision rows `rows` and the records `recs` (active ones and their history)."""
    setup = [ddl("memory"), ddl("memory_records"), ddl("memory_record_versions")]
    setup.append(MEMORY + ", ".join(rows))
    if recs:
        values = ", ".join(recs)
        setup.append(f"INSERT INTO loom.memory_records {RECORD_COLUMNS} VALUES {values}")
        setup.append(f"INSERT INTO loom.memory_record_versions {RECORD_COLUMNS} VALUES {values}")
    return LocalCH(*setup)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[_CH]:
    """The recording store, with every namespace readable."""

    async def viewer(org: str, namespace: str, *_: Any, **__: Any) -> bool:
        return True

    monkeypatch.setattr(decision_targets, "row_in_scope", viewer)
    yield from recording_store(monkeypatch)


def _reading(monkeypatch: pytest.MonkeyPatch, local: LocalCH, *, shadow: bool) -> None:
    """Every record and row read goes to `local`, under a label scope that reads PEER's
    sets 41 and 42 in its shadow when `shadow` is set, and no label column otherwise."""
    shadows = {SHADOW: (41, 42)} if shadow else {}

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows=shadows)

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(records, "_default_client", lambda: local)


async def _get(scope: ReadFilters | None = None) -> decision_mark_reads.DecisionPage:
    """A bot's knowledge.get of a document in NS whose Rests on list names PEER's
    decision, recorded as the transport records it: the handler notes its own document
    and reads the list's decisions."""
    with request_work.collect_served() as served:
        request_work.note_served_row(NS, label_set_id=0, reach_removed=())
        if scope is None:
            page = await decision_mark_reads.page_decisions(ORG, [], [(PEER, D)])
        else:
            views = await decision_targets.reader_view(ORG, [(PEER, D)], scope=scope)
            page = decision_mark_reads.DecisionPage(views)
    await _record(_bot(), served, namespace=NS, op=GET)
    return page


@needs_clickhouse
async def test_a_get_whose_rests_on_names_a_peer_decision_records_the_peer_and_its_set(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PEER's decision has ann's row in PEER, carrying a removal of `fin`, and bob's
    labelled row in its shadow under set 41, whose entry names `hr`; the record served is
    stored there under set 42, whose entry names `ops`. The get serves PEER's scenario and
    bob as its last writer. Fails when the view notes nothing: the record then takes NS
    alone. Each entry pins one note: `fin` ann's row, `hr` bob's, `ops` the record."""
    SETS[SHADOW] = ((41, ("hr#0",)), (42, ("ops#0",)))
    rows = [
        _memory(PEER, "ann", 1, "human:ann", removed=True),
        _memory(SHADOW, "bob", 2, "human:bob", set_id=41),
    ]
    _reading(monkeypatch, _local(rows, [_record_row(SHADOW, "bob", set_id=42)]), shadow=True)
    page = await _get()
    served = page.decision((PEER, D), NS)
    assert (served.readable, served.scenario) == (True, SCENARIO)
    assert page.views[(PEER, D)].writer == "human:bob"
    assert _recorded(store) == [("fin", 3), ("hr", 0), ("ops", 0), (PEER, 0), (NS, 0)]
    assert FALLBACKS == []


@needs_clickhouse
async def test_a_deleted_decision_records_the_removal_of_the_record_it_serves(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The decision was deleted: no record is active, so the view serves the history's
    newest record, which carries a removal, under a label scope that reads no label column.
    Fails when the history read leaves out the record's label columns: the record then
    takes the target's whole removal summary in its place and counts a fallback."""
    rows = [_memory(PEER, "-", 1, "human:ann")]
    recs = [_record_row(PEER, "-", removed=True, status="superseded")]
    _reading(monkeypatch, _local(rows, recs), shadow=False)
    page = await _get()
    assert page.decision((PEER, D), NS).scenario == SCENARIO
    assert _recorded(store) == [("fin", 3), (PEER, 0), (NS, 0)]
    assert FALLBACKS == []


@needs_clickhouse
async def test_a_view_the_reader_is_not_served_notes_nothing(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ann's scope holds her row at the key, but the key's record is the team's, outside
    her scope, so she is served no text, as when she holds no row there. Fails when such a
    view notes its rows or the record: the record would then take PEER for a decision it
    answers as unreadable."""
    rows = [_memory(PEER, "ann", 1, "human:ann")]
    _reading(monkeypatch, _local(rows, [_record_row(PEER, "-")]), shadow=False)
    page = await _get(OWN_ANN)
    assert page.views[(PEER, D)].readable is False
    assert _recorded(store) == [(NS, 0)]


async def test_a_postgres_head_is_noted_under_its_namespace_without_label_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Postgres a namespace's heads are read without their writer rows' label
    columns, so each names the namespace it was read in and None for both: the record takes
    the target's removal summary, which over-records and never under-records."""
    head = {
        "memory_key": D,
        "rid": RID,
        "record_json": RECORD,
        "valid_at": None,
        "created_at": None,
        "identity_agent": "a",
        "user_id": "-",
        "session_id": "-",
        "source_class": "",
        "version": 4,
        "proposed": False,
    }

    async def kind_heads(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [head]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_records, "kind_heads", kind_heads)
    (found,) = await records.active_decision_records(ORG, PEER, [D])
    assert (found.namespace, found.label_set_id, found.reach_removed) == (PEER, None, None)
