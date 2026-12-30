"""The upstream rule reads a key's versions under its namespace and the derived shadow, and
judges each name's list of an identity apart, on clickhouse-local against the production
table (docs/architecture/labels.md).

A person's kept version sits beside the shared row in the shadow, under the shared row's
identity and memory id. A reader who may not read the kept version is answered over the
shared row's own versions: the kept version answers as missing, so it neither hides the
shared row, nor cuts its list, nor changes what the reader's statements are. Under a label
state the request read short, a version it leaves out may be one it reads, so it is never
taken for missing: it cuts the identity under both names, and an edge into its key answers
unknown, while a write counts the identity as holding a live row. Under the Postgres
authority a head the request may not read is judged by the name it is under in the same
way. The worklist's change read finds a change between an identity's versions under one
name and between its versions under both names taken together.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import label_scope, naming, pg
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import decision_targets, upstream, upstream_settle
from server.memory.domain.upstream import Edge, Successor
from server.memory.store import operator_edges, past_time, records, upstream_reads
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, RecordedCH, ddl

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
]

ORG, NS, KEY, DEP = "acme", "team", "plan", "rollout"
SHADOW = naming.shadow_of(NS)
# The shadow's label set the reader reads, and the set of the kept version, which it does not.
READ_SET, KEPT_SET = 7, 8
START = datetime(2026, 1, 1, tzinfo=UTC)
V0, V1, V2, V3 = (int((START + timedelta(hours=h)).timestamp()) * 1_000_000_000 for h in range(4))
# The dependent's edge into `KEY`, written between `V1` and `V2`.
WRITTEN = START + timedelta(hours=1, minutes=30)
SHARED_ID = "00000000-0000-0000-0000-00000000000a"
DEP_ID = "00000000-0000-0000-0000-00000000000d"
SHARED = ("a", "-", "-", KEY)
READER = LabelScope(targets=(NS,), shadows={SHADOW: (READ_SET,)})
# Each way a label state is read short, as the loader marks it on the reader's scope.
_SHORT: dict[str, dict[str, Any]] = {
    "summary_unread": {"summary_unread": True},
    "shadows_unread": {"shadows_unread": True},
    "capped": {"capped": frozenset({SHADOW})},
    "items_unchecked": {"items_unchecked": True},
    "items_past_bound": {"items_past_bound": True},
}
# A removal entry the reader does not hold: a version carrying it is hidden while the
# removals are unread.
ENTRY = "finance#0:default_label"
NOW = START + timedelta(days=1)
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value,"
    " content_sha256, version, created_at, status, label_set_id, reach_removed, tags,"
    " superseded_by, tombstoned_at, source_trace"
)


def _row(
    namespace: str,
    version: int,
    value: str,
    *,
    key: str = KEY,
    agent: str = "a",
    memory_id: str = SHARED_ID,
    label_set: int | None = None,
    deleted: bool = False,
    memory_type: str = "semantic",
    removed: tuple[str, ...] = (),
    tags: tuple[str, ...] = (),
    superseded_by: str = "",
    trace: str = "",
) -> str:
    """A version of `key`, in the shadow under the kept set unless `label_set` says, a
    delete when `deleted` and superseded when `superseded_by` names the row. A delete
    carries its status beside its time: `LocalCH` answers a time as its text, which the
    ladder reads as no time, and `KeptCH` as the time."""
    if label_set is None:
        label_set = KEPT_SET if namespace == SHADOW else 0
    at = datetime.fromtimestamp(version // 1_000_000_000, UTC).strftime("%Y-%m-%d %H:%M:%S")
    status = "tombstoned" if deleted else "superseded" if superseded_by else "active"
    gone = f"'{at}'" if deleted else "NULL"
    return (
        f"('{ORG}', '{namespace}', '{agent}', '-', '-', '{key}', '{memory_id}',"
        f" '{memory_type}', '{value}', '{value.lower() * 64}', {version}, '{at}',"
        f" '{status}', {label_set}, {list(removed)}, {list(tags)}, '{superseded_by}',"
        f" {gone}, '{trace}')"
    )


def _setup(*rows: str) -> list[str]:
    values = ", ".join(rows)
    return [
        ddl("memory_versions"),
        ddl("memory"),
        f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {values}",
        f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {values}",
    ]


# The shared row is written at V1 and deleted by a reader served it; the person's kept
# version of the same memory, which that delete leaves live, is written after the shared
# row's delete ("newer") or between its write and its delete ("between").
_KEPT_AT = {
    "newer": (_row(NS, V1, "A"), _row(NS, V2, "A", deleted=True), _row(SHADOW, V3, "K")),
    "between": (_row(NS, V1, "A"), _row(SHADOW, V2, "K"), _row(NS, V3, "A", deleted=True)),
}
_DELETED_AT = {"newer": V2, "between": V3}


def _loader(scope: LabelScope) -> Any:
    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(scope, targets=targets)

    return load


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A request that reads the namespace and one label set of its shadow, not the kept
    one, under ClickHouse alone."""
    monkeypatch.setattr(label_scope, "_loader", _loader(READER))
    monkeypatch.setattr(pg, "enabled", lambda: False)
    yield


def _read_short(monkeypatch: pytest.MonkeyPatch, flag: str = "shadows_unread") -> None:
    """The reader's scope, its label state read short as `flag` marks it (`_SHORT`)."""
    monkeypatch.setattr(label_scope, "_loader", _loader(replace(READER, **_SHORT[flag])))


def _on(monkeypatch: pytest.MonkeyPatch, ch: LocalCH | KeptCH, edges: list[Edge]) -> None:
    """Every upstream read on `ch`, a version's text included, and `edges` as the counted
    edges out of each key."""
    monkeypatch.setattr(upstream_reads, "_default_client", lambda: ch)
    monkeypatch.setattr(past_time, "_default_client", lambda: ch)

    async def counted_edges(org: str, namespace: str, keys: Any, **_: Any) -> list[Edge]:
        return [e for e in edges if e.from_key in keys]

    monkeypatch.setattr(operator_edges, "counted_edges", counted_edges)


def _dependent(*history: str) -> LocalCH:
    """`history` at `KEY`, and a live row at `DEP` resting on `KEY` since `WRITTEN`."""
    dep = _row(NS, V0, "D", key=DEP, agent="d", memory_id=DEP_ID)
    return LocalCH(*_setup(dep, *history))


_INTO_KEY = [Edge(DEP, KEY, "depends_on", WRITTEN)]
_DEP_REF = upstream.RowRef(NS, "d", "-", "-", DEP)


def _changes(notes: dict[upstream.RowRef, upstream.RowNotes]) -> tuple[str, list[str]]:
    found = notes[_DEP_REF]
    return found.state, [c.kind for n in found.notes for c in n.changes]


@pytest.mark.parametrize("kept_at", sorted(_KEPT_AT))
async def test_a_hidden_kept_version_leaves_the_shared_rows_list_as_it_reads_alone(
    reader: None, kept_at: str
) -> None:
    """Fails when the kept version the reader may not read ends the shared row's list
    under the target: read as one list with it, the identity reads as cut with no version
    when the kept version is the newer, or with the shared delete alone when it lies
    between the shared row's write and its delete."""
    ch = LocalCH(*_setup(*_KEPT_AT[kept_at]))
    versions, cut = await upstream_reads.ladder_versions(
        ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=ch
    )
    assert [(v.namespace, v.version) for v in versions[KEY]] == [
        (NS, _DELETED_AT[kept_at]),
        (NS, V1),
    ]
    assert cut == set()


@pytest.mark.parametrize("kept_at", sorted(_KEPT_AT))
async def test_the_shared_rows_delete_reaches_its_dependent_beside_a_hidden_kept_version(
    reader: None, monkeypatch: pytest.MonkeyPatch, kept_at: str
) -> None:
    """The dependent rests on the shared row, which was deleted after the edge. Fails when
    the hidden kept version decides the reader's note: read as one list with the shared
    row, it hides the shared row and the note reads unchanged, or cuts its list and the
    note reads unknown."""
    _on(monkeypatch, _dependent(*_KEPT_AT[kept_at]), _INTO_KEY)
    notes = await upstream.key_notes(ORG, NS, DEP, scope=WHOLE_NAMESPACE, op="memory.set_aside")
    assert _changes(notes) == ("changed", ["retired"])


async def test_the_shared_row_is_judged_beside_its_hidden_kept_version(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shared row rests on an upstream deleted after its edge, and a newer kept version
    of it is hidden from the reader. Fails when the kept version hides the shared row from
    the reader, which then reads no live row at the key and no note."""
    up = (
        _row(NS, V0, "U", key=DEP, agent="u", memory_id=DEP_ID),
        _row(NS, V2, "U", key=DEP, agent="u", memory_id=DEP_ID, deleted=True),
    )
    ch = LocalCH(*_setup(*up, _row(NS, V1, "A"), _row(SHADOW, V3, "K")))
    _on(monkeypatch, ch, [Edge(KEY, DEP, "depends_on", WRITTEN)])
    notes = await upstream.key_notes(ORG, NS, KEY, scope=WHOLE_NAMESPACE, op="memory.set_aside")
    found = notes[upstream.RowRef(NS, *SHARED)]
    assert found.state == "changed"
    assert [c.kind for n in found.notes for c in n.changes] == ["retired"]


@pytest.mark.parametrize("flag", sorted(_SHORT))
@pytest.mark.parametrize("kept_at", sorted(_KEPT_AT))
async def test_under_a_label_state_read_short_a_hidden_version_answers_unknown(
    reader: None, monkeypatch: pytest.MonkeyPatch, kept_at: str, flag: str
) -> None:
    """Fails when a version left out under a label state read short, whichever part of it
    was read short, is taken for missing, or ends the shared row's list unnoticed: the
    request may read it, so the identity reads as cut under both names at its version, and
    the note on an edge into its key answers unknown, never unchanged."""
    _read_short(monkeypatch, flag)
    ch = _dependent(*_KEPT_AT[kept_at])
    versions, cut = await upstream_reads.ladder_versions(
        ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=ch
    )
    assert [v.version for v in versions[KEY]] == {"newer": [], "between": [V3]}[kept_at]
    assert cut == {SHARED}
    _on(monkeypatch, ch, _INTO_KEY)
    notes = await upstream.key_notes(ORG, NS, DEP, scope=WHOLE_NAMESPACE, op="memory.set_aside")
    assert notes[_DEP_REF].state == "unknown"


async def test_a_target_head_hidden_while_the_removals_are_unread_answers_unknown(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shared row's head carries a removal entry the reader does not hold, and the
    removals could not be read. Fails when the hidden head is taken for missing, which
    would leave the key as never written: the request may hold the entry, so the identity
    reads as cut with no version and the note on an edge into its key answers unknown."""
    _read_short(monkeypatch, "summary_unread")
    ch = _dependent(_row(NS, V1, "A"), _row(NS, V2, "B", removed=(ENTRY,)))
    versions, cut = await upstream_reads.ladder_versions(
        ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=ch
    )
    assert versions[KEY] == [] and cut == {SHARED}
    _on(monkeypatch, ch, _INTO_KEY)
    notes = await upstream.key_notes(ORG, NS, DEP, scope=WHOLE_NAMESPACE, op="memory.set_aside")
    assert notes[_DEP_REF].state == "unknown"


async def test_a_hidden_version_below_a_readable_one_cuts_the_identity_under_both_names(
    reader: None,
) -> None:
    """The reader reads the newer of two versions in the shadow and not the one below it.
    Fails when the target's versions below the hidden one stand for its time: the identity
    reads as cut there under both names, as one name's list does."""
    rows = (
        _row(NS, V0, "A"),
        _row(SHADOW, V1, "B"),
        _row(SHADOW, V2, "C", label_set=READ_SET),
        _row(NS, V3, "D"),
    )
    versions, cut = await upstream_reads.ladder_versions(
        ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=LocalCH(*_setup(*rows))
    )
    assert [(v.namespace, v.version) for v in versions[KEY]] == [(NS, V3), (SHADOW, V2)]
    assert cut == {SHARED}


async def test_a_hidden_kept_version_changes_no_statement_the_reader_sends(reader: None) -> None:
    """The shared row is a requirement, whose state the ladder reads with a second
    statement. Fails when the hidden kept version changes which statements the reader
    sends: read as one list with the shared row, it leaves no kind version listed and the
    state statement unsent. Each statement lists every name's versions apart."""
    shared = (_row(NS, V1, "A", memory_type="requirement"),)
    sent = []
    for history in (shared, (*shared, _row(SHADOW, V2, "K", memory_type="requirement"))):
        ch = RecordedCH(*_setup(*history))
        versions, cut = await upstream_reads.ladder_versions(
            ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=ch
        )
        assert [(v.namespace, v.version) for v in versions[KEY]] == [(NS, V1)] and cut == set()
        sent.append([sql for sql, _, _ in ch.answers])
    assert sent[0] == sent[1] and len(sent[0]) == 2
    for sql in sent[0]:
        assert "LIMIT {per:UInt32} BY namespace, agent, user_id, session_id, memory_key" in sql


def _postgres(monkeypatch: pytest.MonkeyPatch, heads: list[dict[str, Any]]) -> None:
    """The Postgres authority, holding `heads` at `KEY`."""

    async def head_versions_at_keys(org: str, namespace: str, keys: Any, **_: Any) -> Any:
        return [dict(h) for h in heads if h["memory_key"] in keys]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(upstream_reads.pg_memory, "head_versions_at_keys", head_versions_at_keys)


def _head(namespace: str, version: int, label_set: int) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": KEY,
        "memory_id": SHARED_ID,
        "version": version,
        "label_set_id": label_set,
        "reach_removed": [],
        "input_namespaces": [],
    }


# Postgres holds the shared row's delete and the kept version committed after it, which the
# history has not received yet.
_PG_HEADS = [_head(NS, V2, 0), _head(SHADOW, V3, KEPT_SET)]


async def test_under_postgres_a_hidden_kept_head_leaves_the_shared_row_as_it_reads(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the kept head the reader may not read drops the shared row's versions
    and cuts its identity: the shared row, whose delete the history holds, then reads as
    never written and the note on an edge into it unchanged. The hidden head is named with
    the name it is under."""
    _postgres(monkeypatch, _PG_HEADS)
    heads, hidden = await upstream_reads.pg_head_versions(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    assert heads == {SHARED: (SHARED_ID, V2)} and hidden == {(SHADOW, SHARED)}
    ch = _dependent(_row(NS, V1, "A"), _row(NS, V2, "A", deleted=True))
    _on(monkeypatch, ch, _INTO_KEY)
    read = await upstream.read_keys(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    assert [v.version for v in read.versions[KEY]] == [V2, V1] and read.cut == set()
    notes = await upstream.key_notes(ORG, NS, DEP, scope=WHOLE_NAMESPACE, op="memory.set_aside")
    assert _changes(notes) == ("changed", ["retired"])


@pytest.mark.parametrize("flag", sorted(_SHORT))
async def test_under_postgres_a_head_hidden_under_a_label_state_read_short_cuts_both_names(
    reader: None, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    """Fails when a head left out under a label state read short, whichever part of it was
    read short, is taken for missing: it is named under no one name, so the identity's
    versions under both names are dropped and it reads as cut, and the note on an edge
    into its key answers unknown."""
    _read_short(monkeypatch, flag)
    _postgres(monkeypatch, _PG_HEADS)
    _, hidden = await upstream_reads.pg_head_versions(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    assert hidden == {("", SHARED)}
    ch = _dependent(_row(NS, V1, "A"), _row(NS, V2, "A", deleted=True))
    _on(monkeypatch, ch, _INTO_KEY)
    read = await upstream.read_keys(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    assert read.versions[KEY] == [] and read.cut == {SHARED}
    notes = await upstream.key_notes(ORG, NS, DEP, scope=WHOLE_NAMESPACE, op="memory.set_aside")
    assert notes[_DEP_REF].state == "unknown"


async def test_under_postgres_a_target_head_hidden_while_the_removals_are_unread_cuts_it(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shared row's Postgres head carries a removal entry the reader does not hold, and
    the removals could not be read. Fails when the head is named under the target, whose
    versions would then read as missing: it is named under no one name, and the identity
    reads as cut with no version."""
    _read_short(monkeypatch, "summary_unread")
    _postgres(monkeypatch, [_head(NS, V2, 0) | {"reach_removed": [ENTRY]}])
    heads, hidden = await upstream_reads.pg_head_versions(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    assert heads == {} and hidden == {("", SHARED)}
    _on(monkeypatch, _dependent(_row(NS, V1, "A")), _INTO_KEY)
    read = await upstream.read_keys(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    assert read.versions[KEY] == [] and read.cut == {SHARED}


# --- the writes ---------------------------------------------------------------------------

# The key's shared row, live, and another person's newer kept version beside it; and another
# writer's row at the key, superseded by a row at `NEXT`.
NEXT, NEXT_ID = "plan-next", "00000000-0000-0000-0000-00000000000e"
OTHER_ID = "00000000-0000-0000-0000-00000000000b"
_LIVE_BESIDE_KEPT = (
    _row(NS, V0, "B", agent="b", memory_id=OTHER_ID),
    _row(NS, V1, "B", agent="b", memory_id=OTHER_ID, superseded_by=NEXT_ID),
    _row(NS, V2, "A"),
    _row(SHADOW, V3, "K"),
)


async def _short_read_of_a_live_row(
    monkeypatch: pytest.MonkeyPatch, flag: str
) -> upstream.KeysRead:
    """`_LIVE_BESIDE_KEPT` read under a label state read short as `flag` marks it: the
    shared row's identity reads as cut with no version."""
    _read_short(monkeypatch, flag)
    _on(monkeypatch, LocalCH(*_setup(*_LIVE_BESIDE_KEPT)), [])
    read = await upstream.read_keys(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    assert {v.agent for v in read.versions[KEY]} == {"b"}
    assert upstream.unread_ids(read) == {SHARED}
    return read


@pytest.mark.parametrize("flag", sorted(_SHORT))
async def test_a_write_counts_an_identity_read_short_as_holding_a_live_row(
    reader: None, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    """Fails when a write reads the key of a live row whose identity a label state read
    short left unread as written by no live row: `memory.link` would answer
    `upstream_unknown` or `upstream_not_live`, a re-point to the other writer's successor
    would remove every author's edge to the key, and a record op would list the key unknown
    or gone. The write counts the identity live, as it counts a lagging Postgres head."""
    read = await _short_read_of_a_live_row(monkeypatch, flag)
    rows = upstream_settle.key_rows(read, KEY, NOW)
    assert rows == upstream_settle.KeyRows(written=True, live=True, replaced=(NEXT_ID,))
    assert upstream_settle.not_live(KEY, rows, []) is None
    plan = upstream_settle.LinkPlan([])
    await upstream_settle._upstream_state(plan, ORG, NS, KEY, rows, WHOLE_NAMESPACE, NOW)
    assert (plan.upstream_unknown, plan.upstream_not_live) == (False, [])

    async def live_successors(*_: Any, **__: Any) -> list[Successor]:
        return [Successor(NEXT, NEXT_ID, "b", "-", "-", "n" * 64)]

    monkeypatch.setattr(upstream_settle, "live_successors", live_successors)
    edge = {
        "from_key": DEP,
        "to_key": KEY,
        "relation": "depends_on",
        "confidence": 0.9,
        "tombstoned_at": None,
    }
    row = edge | {"org": ORG, "namespace": NS}
    plan = await upstream_settle._repoint(
        row, edge, {(KEY, "depends_on"): edge}, {(KEY, "depends_on"): [edge]}, NEXT, rows, NOW
    )
    assert plan.kept_old_edge is not None and plan.kept_old_edge.reason == "live_rows_remain"
    assert [(w["to_key"], w["tombstoned_at"]) for w in plan.writes] == [(NEXT, None), (KEY, None)]


@pytest.mark.parametrize("flag", sorted(_SHORT))
async def test_a_decision_whose_identity_reads_short_stays_live(
    reader: None, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    """The shared decision row is live and another person's newer kept version of it is
    hidden from the reader. Fails when, under a label state read short, the key's state
    reads as never written or not live: a write resolving a reference to it would call it
    unknown or gone."""
    key = "decision:" + "a" * 16
    history = (
        _row(NS, V1, "A", key=key, memory_type="decision"),
        _row(SHADOW, V2, "K", key=key, memory_type="decision"),
    )
    _read_short(monkeypatch, flag)
    _on(monkeypatch, LocalCH(*_setup(*history)), [])

    async def no_records(*_: Any, **__: Any) -> Any:
        return {}

    async def no_active(*_: Any, **__: Any) -> Any:
        return []

    monkeypatch.setattr(records, "decision_record_history", no_records)
    monkeypatch.setattr(records, "active_decision_records", no_active)
    found = await decision_targets.key_states(ORG, NS, [key], now=NOW)
    state = found[key]
    assert (state.exists, state.live, state.team_live, state.departure) == (
        True,
        True,
        True,
        None,
    )


# --- the worklist's change read -------------------------------------------------------------

# The shared row's text before the edge, its kept version's before it too, and the shared
# row's after it: the shared row changed against its own last version ("own"), changed
# against the kept version that came between ("across"), or changed against neither.
_CHANGED = {
    "own": (("A", V0), ("B", V1), ("B", V2)),
    "across": (("A", V0), ("B", V1), ("A", V2)),
    "unchanged": (("A", V0), ("A", V1), ("A", V2)),
}


_TABLES = ("memory_versions", "memory")


def _kept(tmp_path: Any, *rows: str) -> KeptCH:
    """`rows` in the history and the heads, on a client that answers a time as a datetime."""
    ch = KeptCH(tmp_path, ddl("memory_versions"), ddl("memory"))
    ch.create(*(f"INSERT INTO loom.{t} ({_COLUMNS}) VALUES {', '.join(rows)}" for t in _TABLES))
    return ch


def _version_at(version: int) -> datetime:
    return datetime.fromtimestamp(version // 1_000_000_000, UTC)


@pytest.mark.parametrize("change", sorted(_CHANGED))
async def test_the_change_read_compares_each_name_s_versions_and_both_names_together(
    reader: None, tmp_path: Any, change: str
) -> None:
    """Fails when the change read compares an identity's versions only across both names,
    where the shared row's new text matches the kept version's before it and the key is
    never listed, or only under each name, where the shared row's text after the edge
    matches its own before it though a reader of both names saw the kept version between.
    A key whose versions changed under neither comparison is not listed."""
    (shared, t1), (kept, t2), (after, t3) = _CHANGED[change]
    rows = (_row(NS, t1, shared), _row(SHADOW, t2, kept, label_set=READ_SET), _row(NS, t3, after))
    found = await upstream_reads.changed_upstreams(
        ORG, NS, {KEY: WRITTEN}, scope=WHOLE_NAMESPACE, limit=10, ch=_kept(tmp_path, *rows)
    )
    assert found == ([] if change == "unchanged" else [(KEY, _version_at(t3))])


_REFUTED = ("kind-status:refuted",)


@pytest.mark.parametrize("change", ["own", "across"])
async def test_the_state_read_compares_each_name_s_versions_and_both_names_together(
    reader: None, tmp_path: Any, change: str
) -> None:
    """A hypothesis row stands before the edge, its kept version is refuted before it too,
    and the shared row is refuted after it ("own") or the kept version is not and the
    shared row is after the edge ("across"). Fails when the state read compares only across
    both names, where the shared row's refuted state continues the kept version's run, or
    only under each name, where the shared row's state after the edge continues its own."""
    states = {"own": ((), _REFUTED, _REFUTED), "across": (_REFUTED, (), _REFUTED)}[change]
    rows = tuple(
        _row(name, version, "H", memory_type="hypothesis", tags=tags, label_set=label_set)
        for (name, version, label_set), tags in zip(
            ((NS, V0, None), (SHADOW, V1, READ_SET), (NS, V2, None)), states, strict=True
        )
    )
    found = await upstream_reads.changed_upstreams(
        ORG,
        NS,
        {KEY: WRITTEN},
        scope=WHOLE_NAMESPACE,
        limit=10,
        states=True,
        ch=_kept(tmp_path, *rows),
    )
    assert found == [(KEY, _version_at(V2))]


# --- each name's line ---------------------------------------------------------------------

# The shared row, then its holder's kept version beside it, then a delete under one name:
# the holder deletes the kept version ("kept_deleted"), a reader deletes the shared one
# ("shared_deleted"), or the keyed write that stored the kept version tombstones the shared
# one ("superseded_label"). The rule reads the row's line under the other name as standing.
_LINES = {
    "kept_deleted": (
        _row(NS, V1, "A"),
        _row(SHADOW, V2, "K"),
        _row(SHADOW, V3, "K", deleted=True),
    ),
    "shared_deleted": (
        _row(NS, V1, "A"),
        _row(SHADOW, V2, "K"),
        _row(NS, V3, "A", deleted=True),
    ),
    "superseded_label": (
        _row(NS, V1, "A"),
        _row(SHADOW, V2, "K"),
        _row(NS, V3, "A", deleted=True, trace="superseded:label"),
    ),
}
# What a dependent resting on the row since `WRITTEN`, which read the shared text, hears:
# the shared text again, or the kept text that stands for both names since.
_LINE_NOTES = {
    "kept_deleted": ("unchanged", []),
    "shared_deleted": ("changed", ["revised"]),
    "superseded_label": ("changed", ["revised"]),
}
BOTH = replace(READER, shadows={SHADOW: (READ_SET, KEPT_SET)})


@pytest.mark.parametrize("line", sorted(_LINES))
async def test_a_delete_under_one_name_ends_only_that_name_s_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, line: str
) -> None:
    """A reader of both names reads the row's versions under the target and the shadow as
    one history, since they hold one memory id. Fails when a delete under one name ends
    the row while its line under the other stands: the identity reads as holding no live
    row, a write reads the key as gone, and the note on an edge into it reads `retired`."""
    monkeypatch.setattr(label_scope, "_loader", _loader(BOTH))
    monkeypatch.setattr(pg, "enabled", lambda: False)
    dep = _row(NS, V0, "D", key=DEP, agent="d", memory_id=DEP_ID)
    _on(monkeypatch, _kept(tmp_path, dep, *_LINES[line]), _INTO_KEY)
    read = await upstream.read_keys(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    assert len(read.versions[KEY]) == 3 and read.cut == set()
    assert upstream.live_identities(read, KEY, NOW) == {SHARED}
    rows = upstream_settle.key_rows(read, KEY, NOW)
    assert (rows.written, rows.live) == (True, True)
    notes = await upstream.key_notes(ORG, NS, DEP, scope=WHOLE_NAMESPACE, op="memory.set_aside")
    assert _changes(notes) == _LINE_NOTES[line]


async def test_a_row_every_line_of_which_a_delete_ended_reads_retired(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Both the shared version and the kept one beside it are deleted. Fails when the
    lines are read so that one of them stands: the row is gone under both names."""
    monkeypatch.setattr(label_scope, "_loader", _loader(BOTH))
    monkeypatch.setattr(pg, "enabled", lambda: False)
    dep = _row(NS, V0, "D", key=DEP, agent="d", memory_id=DEP_ID)
    history = (*_LINES["kept_deleted"], _row(NS, V3 + 1, "A", deleted=True))
    _on(monkeypatch, _kept(tmp_path, dep, *history), _INTO_KEY)
    read = await upstream.read_keys(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    assert upstream.live_identities(read, KEY, NOW) == set()
    notes = await upstream.key_notes(ORG, NS, DEP, scope=WHOLE_NAMESPACE, op="memory.set_aside")
    assert _changes(notes) == ("changed", ["retired"])
