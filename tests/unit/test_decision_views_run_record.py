"""A decision a reader may read goes to the run's record (`decision_targets.reader_view`).

`knowledge.get` serves the scenario, outcome, stage and last writer of each decision its
document's marks and Rests on list name, a decision of another namespace (`peer/<key>`)
included, and notes its own document as the reply's row. Each decision view the reader may
read notes beside it (`request_work.note_served_aside`) the rows in the reader's scope that
make the decision readable and the record whose text it serves, each under the name it is
stored in and with its label columns, so the record takes the decision's namespace, the set
of a row or record in its derived shadow and each removal they carry, with no fallback. An
active record is judged on ClickHouse by its writer's row at the key, whatever its type,
under a scope that narrows (`LabelScope.narrows`), and the view notes that row when the
reader's label scope admits it, a row rewritten under another type included, which the
decision rows read do not hold. Under the Postgres authority an active record's label
columns are those of its writer's memory row (`pg_records.kind_heads`). A record whose text
the view does not serve, as an active record its writer's row hides, is not noted, and a
hidden newest record in the derived shadow brings back no older record of the namespace,
whichever order the history's rows come in. A decision the reader cannot read notes
nothing, and the successor of a departed Rests on key it cannot read is not read.

The rows and records are read on clickhouse-local against the tables as schema.sql has
them; a departed key's state is given.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, naming, pg, request_work
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import ReadFilters
from server.knowledge.app import decision_mark_reads
from server.memory.app import decision_targets, upstream
from server.memory.app.decision_targets import KeyState, Ref
from server.memory.domain.decision_digest import claims_digest, outcome_digest
from server.memory.store import pg_records, records
from server.memory.store.records import RecordHistory
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl
from tests.unit.test_run_reads_record import (
    _CH,
    FALLBACKS,
    SETS,
    SUMMARY,
    _bot,
    _record,
    _recorded,
    recording_store,
)

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, PEER = "acme", "team", "peer"
SHADOW = naming.shadow_of(PEER)
D = "decision:" + "a" * 16
LATER = "decision:" + "b" * 16
GET = OPERATIONS_BY_NAME["knowledge.get"]
REMOVAL = "fin#3:default_label"
# A removal no row or record carries unless a test gives it one.
LEGAL = "legal#1:default_label"
SCENARIO = "How releases roll out"
RECORD = json.dumps({"scenario": SCENARIO, "outcome": "Blue-green", "category": "deploy"})
OWN_ANN = ReadFilters(scope="own_user", user_id="ann", session_id=None)


def _rid(key: str) -> str:
    return f"00000000-0000-0000-0000-00000000000{1 if key == D else 2}"


def _status(*, deleted: bool, superseded: bool) -> tuple[str, str]:
    """A row's or record's status and its `tombstoned_at` literal."""
    if deleted:
        return "tombstoned", "'2026-03-02 12:00:00'"
    return ("superseded" if superseded else "active"), "NULL"


def _memory(
    namespace: str,
    user: str,
    version: int,
    actor: str,
    *,
    key: str = D,
    kind: str = "decision",
    set_id: int = 0,
    removed: bool = False,
    deleted: bool = False,
    superseded: bool = False,
) -> str:
    removals = [REMOVAL] if removed else []
    status, at = _status(deleted=deleted, superseded=superseded)
    return (
        f"('{ORG}', '{namespace}', 'a', '{user}', '-', '{key}', '{kind}', {version}, "
        f"'{status}', {at}, '{actor}', {set_id}, {removals!r})"
    )


def _record_row(
    namespace: str,
    user: str,
    *,
    key: str = D,
    set_id: int = 0,
    removed: bool = False,
    deleted: bool = False,
    superseded: bool = False,
    rid: str = "",
    text: str = RECORD,
    removal: str = REMOVAL,
    version: int = 1,
    created_at: str = "2026-03-01 12:00:00",
) -> str:
    removals = [removal] if removed else []
    status, at = _status(deleted=deleted, superseded=superseded)
    return (
        f"('{ORG}', '{namespace}', 'decision', '{key}', '{rid or _rid(key)}', 'a', '{user}', "
        f"'-', '{text}', '{status}', {at}, {version}, '{created_at}', {set_id}, {removals!r})"
    )


MEMORY = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
    "memory_type, version, status, tombstoned_at, actor, label_set_id, reach_removed) VALUES "
)
RECORD_COLUMNS = (
    "(org, namespace, schema_name, memory_key, record_id, identity_agent, user_id, "
    "session_id, record_json, status, tombstoned_at, version, created_at, label_set_id, "
    "reach_removed)"
)


class _ReversedRows:
    """Each read's rows in the reverse of clickhouse-local's order, as another replica or
    another merge state may answer them, for a client listed after it."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        return list(reversed(await super().query_all(sql, params, **kw)))  # type: ignore[misc]


class _Reversed(_ReversedRows, LocalCH):
    """A `LocalCH` with each read's rows reversed."""


class _KeptReversed(_ReversedRows, KeptCH):
    """A `KeptCH`, which answers a DateTime as the driver does, with each read's rows
    reversed."""


def _setup(rows: list[str], recs: list[str]) -> list[str]:
    """The decision rows `rows` and the records `recs`, each the record's last version
    and its history."""
    setup = [ddl("memory"), ddl("memory_records"), ddl("memory_record_versions")]
    setup.append(MEMORY + ", ".join(rows))
    if recs:
        values = ", ".join(recs)
        setup.append(f"INSERT INTO loom.memory_records {RECORD_COLUMNS} VALUES {values}")
        setup.append(f"INSERT INTO loom.memory_record_versions {RECORD_COLUMNS} VALUES {values}")
    return setup


def _local(rows: list[str], recs: list[str], *, reverse: bool = False) -> LocalCH:
    """`_setup` of `rows` and `recs`; with `reverse`, each read's rows in the reverse
    order."""
    return (_Reversed if reverse else LocalCH)(*_setup(rows, recs))


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[_CH]:
    """The recording store, with every namespace readable."""

    async def viewer(org: str, namespace: str, *_: Any, **__: Any) -> bool:
        return True

    monkeypatch.setattr(decision_targets, "row_in_scope", viewer)
    yield from recording_store(monkeypatch)


def _reading(
    monkeypatch: pytest.MonkeyPatch,
    local: LocalCH | KeptCH,
    *,
    shadow: bool,
    unheld: tuple[str, ...] = (),
    sets: tuple[int, ...] = (41, 42),
) -> None:
    """Every record and row read goes to `local`, under a label scope that reads PEER's
    `sets` in its shadow when `shadow` is set, and no label column otherwise, and leaves
    out every row and record that carries a removal of `unheld`."""
    shadows = {SHADOW: sets} if shadow else {}

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        left_out = {t: unheld for t in targets or ()} if unheld else {}
        return LabelScope(targets=targets, shadows=shadows, unheld=left_out)

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(records, "_default_client", lambda: local)


async def _get(**read: Any) -> decision_mark_reads.DecisionPage:
    """A bot's knowledge.get of a document in NS whose Rests on list names PEER's
    decision D, recorded as the transport records it: the handler notes its own document
    and reads the list's decisions (`page_decisions` with `read`, D alone by default)."""
    with request_work.collect_served() as served:
        request_work.note_served_row(NS, label_set_id=0, reach_removed=())
        page = await decision_mark_reads.page_decisions(ORG, [], [(PEER, D)], **read)
    await _record(_bot(), served, namespace=NS, op=GET)
    return page


@needs_clickhouse
async def test_a_get_whose_rests_on_names_a_peer_decision_records_the_peer_and_its_set(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PEER's decision has ann's row in PEER, carrying a removal of `fin`, and bob's
    labelled row in its shadow under set 41, whose entry names `hr`; the record served is
    stored there under set 42, whose entry names `ops`. The get serves PEER's scenario and
    bob as its last writer, and the record takes PEER with each entry, each pinning one
    note: `fin` ann's row, `hr` bob's, `ops` the record."""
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
    """The decision was deleted: its row and its record are tombstoned, so the view serves
    the history's newest record, which carries a removal, under a label scope that reads
    no label column. The record takes that removal and counts no fallback, where a history
    read without the record's label columns would take the target's whole removal
    summary."""
    SUMMARY[PEER] = {("fin", 3), ("legal", 1)}
    rows = [_memory(PEER, "-", 2, "human:ann", deleted=True)]
    recs = [_record_row(PEER, "-", removed=True, deleted=True)]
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
    her scope, so she is served no text, as when she holds no row there; the record takes
    nothing of PEER."""
    rows = [_memory(PEER, "ann", 1, "human:ann")]
    _reading(monkeypatch, _local(rows, [_record_row(PEER, "-")]), shadow=False)
    monkeypatch.setattr(decision_targets, "request_scope", lambda: OWN_ANN)
    page = await _get()
    assert page.views[(PEER, D)].readable is False
    assert _recorded(store) == [(NS, 0)]


@needs_clickhouse
async def test_an_active_record_its_writers_row_hides_is_neither_served_nor_noted(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PEER's decision has ann's row in PEER and bob's row in its shadow under set 41,
    which carries a removal the reader does not hold; bob's active record is stored there
    under set 42, whose label the reader reads. The record is judged by bob's row too
    (`record_writers.writer_hidden`), so the read of the active records leaves it out,
    and the history's newest record is that same active one. The view is readable, names
    ann as the last writer and serves no text, and the record takes ann's row alone:
    nothing of the record's set (`ops`) or of bob's row."""
    SETS[SHADOW] = ((41, ("hr#0",)), (42, ("ops#0",)))
    rows = [
        _memory(PEER, "ann", 1, "human:ann"),
        _memory(SHADOW, "bob", 2, "human:bob", set_id=41, removed=True),
    ]
    recs = [_record_row(SHADOW, "bob", set_id=42)]
    _reading(monkeypatch, _local(rows, recs), shadow=True, unheld=(REMOVAL,))
    page = await _get()
    view = page.views[(PEER, D)]
    assert _recorded(store) == [(PEER, 0), (NS, 0)]
    assert FALLBACKS == []
    assert (view.readable, view.scenario, view.writer) == (True, "", "human:ann")


@needs_clickhouse
async def test_a_record_whose_writer_row_is_no_decision_row_records_that_rows_label(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PEER's decision is readable through ann's decision row in PEER. bob's active record
    is stored in the shadow under set 42, whose entry names `ops`; bob's row at the key
    was rewritten as a fact since (`memory.set` under another type), in the shadow under
    set 41, whose entry names `hr`, with a removal of `fin`. The reader leaves out rows
    that carry a removal of `legal`, so its scope narrows and the read of the active
    records judges bob's record by that row, whatever its type
    (`record_writers.writer_hidden`). The row carries no such removal and the reader reads
    its set, so the view serves bob's record: the record takes that row's set and removal
    beside the record's and ann's row, though the decision rows read do not hold it."""
    SETS[SHADOW] = ((41, ("hr#0",)), (42, ("ops#0",)))
    rows = [
        _memory(PEER, "ann", 1, "human:ann"),
        _memory(SHADOW, "bob", 2, "human:bob", kind="fact", set_id=41, removed=True),
    ]
    recs = [_record_row(SHADOW, "bob", set_id=42)]
    _reading(monkeypatch, _local(rows, recs), shadow=True, unheld=(LEGAL,))
    page = await _get()
    assert page.decision((PEER, D), NS).scenario == SCENARIO
    assert _recorded(store) == [("fin", 3), ("hr", 0), ("ops", 0), (PEER, 0), (NS, 0)]
    assert FALLBACKS == []


@needs_clickhouse
@pytest.mark.parametrize("kind", ["decision", "fact"])
async def test_a_writer_row_the_reader_cannot_read_is_not_recorded(
    store: _CH, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """The reader reads set 42 of PEER's shadow alone and leaves out no removal, so its
    scope leaves out no row by its writer (`LabelScope.narrows`) and the read of the active
    records judges bob's record by its own label: the view serves it. bob's row at the key
    was rewritten into the shadow under set 41, whose entry names `hr`, which the reader
    does not read. That row joins as no row, so the record takes the record's set and
    ann's row and nothing of set 41, as a hidden row answers like a missing one."""
    SETS[SHADOW] = ((41, ("hr#0",)), (42, ("ops#0",)))
    rows = [
        _memory(PEER, "ann", 1, "human:ann"),
        _memory(SHADOW, "bob", 2, "human:bob", kind=kind, set_id=41),
    ]
    recs = [_record_row(SHADOW, "bob", set_id=42)]
    _reading(monkeypatch, _local(rows, recs), shadow=True, sets=(42,))
    page = await _get()
    assert page.decision((PEER, D), NS).scenario == SCENARIO
    assert _recorded(store) == [("ops", 0), (PEER, 0), (NS, 0)]
    assert FALLBACKS == []


OLDER = json.dumps({"scenario": "How releases rolled out before", "outcome": "Canary"})


@needs_clickhouse
@pytest.mark.parametrize("reverse", [False, True], ids=["as_read", "reversed"])
@pytest.mark.parametrize("hidden_by", ["own_label", "writer_row"])
async def test_a_hidden_newest_record_in_the_shadow_brings_back_no_older_record(
    store: _CH, monkeypatch: pytest.MonkeyPatch, hidden_by: str, reverse: bool
) -> None:
    """PEER's decision is readable through ann's decision row in PEER, where ann's older
    record is superseded and carries a removal of `legal`; bob's newer active record is
    stored in the shadow, and the reader is not served it: by its own label (set 43, which
    the reader does not read) or by bob's row at the key (a removal of `fin` the reader
    does not hold). The key's history is one row across both names, its newest record, so
    a hidden newest record hides the key, or names the active record the reader is not
    served, whichever order the rows come in: the view serves no text, and the record
    takes ann's row alone, nothing of ann's older record."""
    SETS[SHADOW] = ((41, ("hr#0",)), (42, ("ops#0",)))
    older = _record_row(
        PEER,
        "ann",
        superseded=True,
        rid=_rid(LATER),
        text=OLDER,
        removed=True,
        removal=LEGAL,
    )
    if hidden_by == "own_label":
        bob = _memory(SHADOW, "bob", 2, "human:bob", set_id=43)
        newest = _record_row(SHADOW, "bob", set_id=43)
    else:
        bob = _memory(SHADOW, "bob", 2, "human:bob", set_id=41, removed=True)
        newest = _record_row(SHADOW, "bob", set_id=42)
    local = _local([_memory(PEER, "ann", 1, "human:ann"), bob], [older, newest], reverse=reverse)
    _reading(
        monkeypatch, local, shadow=True, unheld=(REMOVAL,) if hidden_by == "writer_row" else ()
    )
    page = await _get()
    view = page.views[(PEER, D)]
    assert (view.readable, view.scenario, view.writer) == (True, "", "human:ann")
    assert _recorded(store) == [(PEER, 0), (NS, 0)]
    assert FALLBACKS == []


@needs_clickhouse
@pytest.mark.parametrize("reverse", [False, True], ids=["as_read", "reversed"])
async def test_a_key_with_records_under_both_names_has_one_state_in_either_row_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reverse: bool
) -> None:
    """D's decision left: ann's older record in PEER and bob's newer one in the shadow are
    both superseded, and the reader reads both names. The key's history is one row, so
    `key_states` counts both records in the ordinal, takes the digests of bob's newer
    record, which no active record stands before, and computes one fingerprint, whichever
    order the history's rows come in."""
    older = _record_row(PEER, "ann", superseded=True, rid=_rid(LATER), text=OLDER)
    newer = _record_row(
        SHADOW, "bob", superseded=True, set_id=42, version=2, created_at="2026-03-02 12:00:00"
    )
    rows = [_memory(PEER, "ann", 1, "human:ann", superseded=True)]
    kept = (_KeptReversed if reverse else KeptCH)(tmp_path, *_setup(rows, [older, newer]))
    _reading(monkeypatch, kept, shadow=True)

    async def no_versions(org: str, ns: str, keys: Any, *, scope: Any) -> upstream.KeysRead:
        return upstream.KeysRead({k: [] for k in keys}, set(), {})

    monkeypatch.setattr(upstream, "read_keys", no_versions)
    state = (await decision_targets.key_states(ORG, PEER, [D]))[D]
    rec = json.loads(RECORD)
    assert (state.ordinal, state.claims, state.outcome) == (
        2,
        claims_digest(rec),
        outcome_digest(rec),
    )
    newest = RecordHistory(2, RECORD, datetime(2026, 3, 2, 12), "bob", "-", 2, False)
    assert state.fingerprint == decision_targets._fingerprint([], [], newest)


@needs_clickhouse
async def test_an_unreadable_departed_key_reads_no_successor(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The list names D, which left superseded by LATER. ann holds a row at D, so the state
    read over her rows names LATER (faked here, as `reader_states` would read it); D's
    record is bob's, outside her scope, so D reads unreadable and its entry is withheld.
    LATER is ann's, in the shadow under set 41. The entry serves no successor of a key ann
    cannot read, so the record takes the document alone and no view of LATER is read."""
    SETS[SHADOW] = ((41, ("hr#0",)),)
    rows = [
        _memory(PEER, "ann", 1, "human:ann", superseded=True),
        _memory(SHADOW, "ann", 2, "human:ann", key=LATER, set_id=41),
    ]
    recs = [
        _record_row(PEER, "bob", superseded=True),
        _record_row(SHADOW, "ann", key=LATER, set_id=41),
    ]
    _reading(monkeypatch, _local(rows, recs), shadow=True)
    monkeypatch.setattr(decision_targets, "request_scope", lambda: OWN_ANN)

    async def states(org: str, refs: list[Ref]) -> dict[Ref, KeyState]:
        return {r: _superseded(r[1], LATER) for r in refs}

    monkeypatch.setattr(decision_targets, "reader_states", states)
    page = await _get(departed=[(PEER, D)])
    assert _recorded(store) == [(NS, 0)]
    assert page.views[(PEER, D)].readable is False
    assert (PEER, LATER) not in page.views


def _superseded(key: str, successor: str) -> KeyState:
    return KeyState(
        key=key,
        exists=True,
        live=False,
        stage="",
        ordinal=1,
        claims="",
        outcome="",
        success=None,
        team_live=False,
        last_user_id="ann",
        departure="superseded",
        changed_at=None,
        successor_key=successor,
        lagging=False,
        fingerprint="",
    )


@needs_clickhouse
async def test_a_postgres_head_records_its_writer_rows_removals_with_no_fallback(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres the active record is the namespace's head, read with its writer's
    memory row at the key (`_WRITER_LABEL`), whose removal of `fin` the record takes. PEER's
    removal summary also holds `legal`, which a head read without those columns would
    record as a fallback."""
    SUMMARY[PEER] = {("fin", 3), ("legal", 1)}
    _reading(monkeypatch, _local([_memory(PEER, "-", 1, "human:ann")], []), shadow=False)
    sent: list[str] = []
    head = {
        "memory_key": D,
        "rid": _rid(D),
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
    # The writer row's columns, which a statement that joins it selects.
    writer = {
        "input_namespaces": [],
        "reach_removed": [REMOVAL],
        "label_set_id": 0,
        "derived_from_run": "",
    }

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append(sql)
        return [head | writer if pg_records._WRITER_LABEL in sql else head]

    with request_work.collect_served() as served:
        request_work.note_served_row(NS, label_set_id=0, reach_removed=())
        with monkeypatch.context() as authority:
            authority.setattr(pg, "enabled", lambda: True)
            authority.setattr(pg, "fetch", fetch)
            views = await decision_targets.reader_view(ORG, [(PEER, D)])
    await _record(_bot(), served, namespace=NS, op=GET)
    assert views[(PEER, D)].scenario == SCENARIO
    assert (_recorded(store), FALLBACKS) == ([("fin", 3), (PEER, 0), (NS, 0)], [])
    assert pg_records._WRITER_LABEL in sent[0]
