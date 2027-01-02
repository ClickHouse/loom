"""The upstream rule reads a key's versions under its namespace and the derived shadow, and
judges each name's list of an identity apart, on clickhouse-local against the production
table (docs/architecture/labels.md).

A person's kept version sits beside the shared row in the shadow, under the shared row's
identity and memory id. A reader who may not read the kept version is answered over the
shared row's own versions: the kept version answers as missing, so it neither hides the
shared row, nor cuts its list, nor changes what the reader's statements are. A version
left out under a label state the request read short is missing in the same way, on a
read and on a write alike: whether it exists changes no answer. Under the Postgres
authority a head the request may not read is judged by the name it is under in the same
way. The worklist's change read finds a change between an identity's versions under one
name and between its versions under both names taken together. Each name's line of a row
is ended under its own name alone, by a delete or a supersession judged where it lands,
or by a stated end passing on its newest version: the other name's alive text takes its
place, and the row leaves when its last line leaves. The worklist's walk takes no edge out
of a row the reader may not read, so its answer is the same with and without one.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import pytest

from server.core import label_scope, naming, pg
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_upstream import UpstreamFlag
from server.memory.app import decision_targets, upstream, upstream_settle, upstream_worklist
from server.memory.app.labels import SUPERSEDED_TRACE
from server.memory.domain.upstream import Edge, Successor, standing_lines
from server.memory.store import operator_edges, past_time, records, upstream_reads
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, RecordedCH, ddl

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
]

ORG, NS, KEY, DEP = "acme", "team", "plan", "rollout"
DECISION = "decision:" + "a" * 16
SHADOW = naming.shadow_of(NS)
# The shadow's label set the reader reads, and the set of the kept version, which it does not.
READ_SET, KEPT_SET = 7, 8
START = datetime(2026, 1, 1, tzinfo=UTC)
V0, V1, V2, V3, V4, V5 = (
    int((START + timedelta(hours=h)).timestamp()) * 1_000_000_000 for h in range(6)
)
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
# The reader's label state read whole, or short in each way.
_READS = ("whole", *sorted(_SHORT))
# A removal entry the reader does not hold: a version carrying it is hidden while the
# removals are unread.
ENTRY = "finance#0:default_label"
NOW = START + timedelta(days=1)
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value,"
    " content_sha256, version, created_at, status, label_set_id, reach_removed, tags,"
    " superseded_by, tombstoned_at, source_trace, actor, valid_to, duplicate_of, expires_at,"
    " on_expire"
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
    actor: str = "",
    valid_to: int | None = None,
    duplicate_of: str = "",
    expires_at: int | None = None,
    on_expire: str = "",
) -> str:
    """A version of `key`, in the shadow under the kept set unless `label_set` says, a
    delete when `deleted`, superseded when `superseded_by` names the row and moved when
    `duplicate_of` does, written by `actor`, ending at the time of the version stamp
    `valid_to` and expiring at that of `expires_at`, which the sweep handles as
    `on_expire` says. A delete carries its status beside its time: `LocalCH` answers a
    time as its text, which the ladder reads as no time, and `KeptCH` as the time."""
    if label_set is None:
        label_set = KEPT_SET if namespace == SHADOW else 0
    at = _text(version)
    status = (
        "tombstoned"
        if deleted
        else "superseded"
        if superseded_by
        else "duplicate"
        if duplicate_of
        else "active"
    )
    gone = f"'{at}'" if deleted else "NULL"
    ends, expires = ("NULL" if t is None else f"'{_text(t)}'" for t in (valid_to, expires_at))
    return (
        f"('{ORG}', '{namespace}', '{agent}', '-', '-', '{key}', '{memory_id}',"
        f" '{memory_type}', '{value}', '{value.lower() * 64}', {version}, '{at}',"
        f" '{status}', {label_set}, {list(removed)}, {list(tags)}, '{superseded_by}',"
        f" {gone}, '{trace}', '{actor}', {ends}, '{duplicate_of}', {expires}, '{on_expire}')"
    )


def _text(version: int) -> str:
    """The time of the version stamp `version`, as a `DateTime` literal."""
    return datetime.fromtimestamp(version // 1_000_000_000, UTC).strftime("%Y-%m-%d %H:%M:%S")


def _setup(*rows: str) -> list[str]:
    values = ", ".join(rows)
    return [
        ddl("memory_versions"),
        ddl("memory"),
        f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {values}",
        f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {values}",
    ]


def _kept_at(order: str, key: str = KEY, kind: str = "semantic") -> tuple[str, ...]:
    """The shared row at `key`, written at V1 and deleted by a reader served it, and the
    person's kept version of the same memory, which that delete leaves live, written after
    the shared row's delete ("newer") or between its write and its delete ("between")."""
    row = partial(_row, key=key, memory_type=kind)
    if order == "newer":
        return (row(NS, V1, "A"), row(NS, V2, "A", deleted=True), row(SHADOW, V3, "K"))
    return (row(NS, V1, "A"), row(SHADOW, V2, "K"), row(NS, V3, "A", deleted=True))


_KEPT_ORDERS = ("between", "newer")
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


def _read_as(monkeypatch: pytest.MonkeyPatch, read: str) -> None:
    """The reader's scope, its label state read whole or short as `_SHORT[read]` marks it."""
    marks = {} if read == "whole" else _SHORT[read]
    monkeypatch.setattr(label_scope, "_loader", _loader(replace(READER, **marks)))


def _on(monkeypatch: pytest.MonkeyPatch, ch: LocalCH | KeptCH, edges: list[Edge]) -> None:
    """Every upstream read on `ch`, a version's text included, and `edges` as the counted
    edges out of each key."""
    monkeypatch.setattr(upstream_reads, "_default_client", lambda: ch)
    monkeypatch.setattr(past_time, "_default_client", lambda: ch)

    async def counted_edges(org: str, namespace: str, keys: Any, **_: Any) -> list[Edge]:
        return [e for e in edges if e.from_key in keys]

    monkeypatch.setattr(operator_edges, "counted_edges", counted_edges)


def _dependent(*history: str) -> LocalCH:
    """`history`, and a live row at `DEP` resting on `KEY` since `WRITTEN`."""
    dep = _row(NS, V0, "D", key=DEP, agent="d", memory_id=DEP_ID)
    return LocalCH(*_setup(dep, *history))


_INTO_KEY = [Edge(DEP, KEY, "depends_on", WRITTEN)]
_DEP_REF = upstream.RowRef(NS, "d", "-", "-", DEP)


def _changes(notes: dict[upstream.RowRef, upstream.RowNotes]) -> tuple[str, list[str]]:
    found = notes[_DEP_REF]
    return found.state, [c.kind for n in found.notes for c in n.changes]


def _no_records(monkeypatch: pytest.MonkeyPatch) -> None:
    """No decision record at any key."""

    async def no_records(*_: Any, **__: Any) -> Any:
        return {}

    async def no_active(*_: Any, **__: Any) -> Any:
        return []

    monkeypatch.setattr(records, "decision_record_history", no_records)
    monkeypatch.setattr(records, "active_decision_records", no_active)


@pytest.mark.parametrize("read", _READS)
@pytest.mark.parametrize("kept_at", _KEPT_ORDERS)
async def test_a_hidden_kept_version_leaves_the_shared_rows_list_as_it_reads_alone(
    reader: None, monkeypatch: pytest.MonkeyPatch, kept_at: str, read: str
) -> None:
    """Fails when the kept version the reader may not read ends the shared row's list
    under the target, on label state read whole or short in any way: read as one list
    with it, or taken for a version the request may read, the identity reads as cut with
    no version when the kept version is the newer, or with the shared delete alone when
    it lies between the shared row's write and its delete."""
    _read_as(monkeypatch, read)
    ch = LocalCH(*_setup(*_kept_at(kept_at)))
    versions, cut, _ = await upstream_reads.ladder_versions(
        ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=ch
    )
    assert [(v.namespace, v.version) for v in versions[KEY]] == [
        (NS, _DELETED_AT[kept_at]),
        (NS, V1),
    ]
    assert cut == set()


@pytest.mark.parametrize("read", _READS)
@pytest.mark.parametrize("kept_at", _KEPT_ORDERS)
async def test_the_shared_rows_delete_reaches_its_dependent_beside_a_hidden_kept_version(
    reader: None, monkeypatch: pytest.MonkeyPatch, kept_at: str, read: str
) -> None:
    """The dependent rests on the shared row, which was deleted after the edge. Fails when
    the hidden kept version decides the reader's note: read as one list with the shared
    row, it hides the shared row and the note reads unchanged, or cuts its list and the
    note reads unknown. Under the summary read short (`summary_unread`) the kept version is
    hidden by its label set, not by a removal the request could not read, and is missing
    all the same."""
    _read_as(monkeypatch, read)
    _on(monkeypatch, _dependent(*_kept_at(kept_at)), _INTO_KEY)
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


async def test_a_target_head_hidden_while_the_removals_are_unread_leaves_no_version_standing(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shared row's head carries a removal entry the reader does not hold, and the
    removals could not be read. Fails when the version below the hidden head stands for
    the key, or when the identity reads as cut: the head answers as missing, as it does
    to a request that read the removals, and the key reads as never written."""
    _read_as(monkeypatch, "summary_unread")
    ch = _dependent(_row(NS, V1, "A"), _row(NS, V2, "B", removed=(ENTRY,)))
    versions, cut, _ = await upstream_reads.ladder_versions(
        ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=ch
    )
    assert versions[KEY] == [] and cut == set()


async def test_a_hidden_version_with_nothing_readable_below_it_cuts_no_list(
    reader: None,
) -> None:
    """The reader reads the newer of two versions in the shadow and not the one below it,
    the oldest there. Fails when the hidden version cuts the identity under both names, so
    the target's older version is left out and the rule answers unknown: from the hidden
    version up to the readable one the shadow held no head the reader may read, so the
    target's version stood for that time, as a read at a past time serves it. The answer
    is the one the history without the hidden version gives."""
    rows = (
        _row(NS, V0, "A"),
        _row(SHADOW, V2, "C", label_set=READ_SET),
        _row(NS, V3, "D"),
    )
    found = []
    for history in (rows, (*rows, _row(SHADOW, V1, "B"))):
        versions, cut, _ = await upstream_reads.ladder_versions(
            ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=LocalCH(*_setup(*history))
        )
        found.append(([(v.namespace, v.version) for v in versions[KEY]], cut))
    assert found[0] == found[1] == ([(NS, V3), (SHADOW, V2), (NS, V0)], set())


async def test_a_list_read_to_its_limit_with_hidden_rows_below_its_end_is_cut(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shadow holds a readable version and hidden ones below it, the oldest there. A
    name's list is limited with the rows the reader may not read counted, as a cap is:
    read to its limit, the run of the shadow below its end is not known, so the identity
    reads as cut there under both names, and the target's version below it is left out.
    One hidden version fewer leaves the list short of its limit, and the identity whole.
    Fails when a list read to its limit at a hidden row reads as whole."""
    monkeypatch.setattr(upstream_reads, "LADDER_VERSIONS", 2)
    rows = (
        _row(NS, V0, "A"),
        _row(SHADOW, V2, "B"),
        _row(SHADOW, V3, "C", label_set=READ_SET),
        _row(NS, V4, "D"),
    )
    found = []
    for history in (rows, (*rows, _row(SHADOW, V1, "E"))):
        versions, cut, _ = await upstream_reads.ladder_versions(
            ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=LocalCH(*_setup(*history))
        )
        found.append(([(v.namespace, v.version) for v in versions[KEY]], cut))
    assert found[0] == ([(NS, V4), (SHADOW, V3), (NS, V0)], set())
    assert found[1] == ([(NS, V4), (SHADOW, V3)], {SHARED})


async def test_a_hidden_version_above_a_readable_one_cuts_the_identity_under_both_names(
    reader: None,
) -> None:
    """The shadow holds a readable version, a hidden one above it, and a readable one
    above that. Fails when the target's versions at or below the hidden one stand for its
    time: the run of the shadow there is not known, so the identity reads as cut there
    under both names."""
    rows = (
        _row(NS, V0, "A"),
        _row(SHADOW, V0 + 1, "E", label_set=READ_SET),
        _row(SHADOW, V1, "B"),
        _row(SHADOW, V2, "C", label_set=READ_SET),
        _row(NS, V3, "D"),
    )
    versions, cut, _ = await upstream_reads.ladder_versions(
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
        versions, cut, _ = await upstream_reads.ladder_versions(
            ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=ch
        )
        assert [(v.namespace, v.version) for v in versions[KEY]] == [(NS, V1)] and cut == set()
        sent.append([sql for sql, _, _ in ch.answers])
    assert sent[0] == sent[1] and len(sent[0]) == 2
    for sql in sent[0]:
        assert "LIMIT {per:UInt32} BY namespace, agent, user_id, session_id, memory_key" in sql


def _postgres(monkeypatch: pytest.MonkeyPatch, heads: list[dict[str, Any]]) -> None:
    """The Postgres authority, holding `heads`, whose history lacks no revision."""

    async def head_versions_at_keys(org: str, namespace: str, keys: Any, **_: Any) -> Any:
        return [dict(h) for h in heads if h["memory_key"] in keys]

    async def kept_heads_at_keys(
        org: str, shadow: str, keys: Any, kept_sets: Any, **_: Any
    ) -> list[dict[str, Any]]:
        # The shadow's heads under a kept set the reader does not read, none owing a revision.
        return [
            {**h, "undelivered": []}
            for h in heads
            if h["memory_key"] in keys
            and h["namespace"] == shadow
            and int(h["label_set_id"] or 0) in kept_sets
        ]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(upstream_reads.pg_memory, "head_versions_at_keys", head_versions_at_keys)
    monkeypatch.setattr(upstream_reads.pg_memory, "kept_heads_at_keys", kept_heads_at_keys)


def _head(
    namespace: str, version: int, label_set: int, *, key: str = KEY, removed: tuple[str, ...] = ()
) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_id": SHARED_ID,
        "version": version,
        "label_set_id": label_set,
        "reach_removed": list(removed),
        "input_namespaces": [],
    }


def _kept_heads(order: str, key: str = KEY) -> list[dict[str, Any]]:
    """The Postgres heads of `_kept_at(order, key)`: the shared row's delete and the kept
    version."""
    deleted, kept = (_DELETED_AT[order], V3 if order == "newer" else V2)
    return [_head(NS, deleted, 0, key=key), _head(SHADOW, kept, KEPT_SET, key=key)]


@pytest.mark.parametrize("read", _READS)
async def test_under_postgres_a_hidden_kept_head_leaves_the_shared_row_as_it_reads(
    reader: None, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """Postgres holds the shared row's delete and the kept version committed after it,
    which the history has not received yet. Fails when the kept head the reader may not
    read, on label state read whole or short, drops the shared row's versions or cuts its
    identity: the shared row, whose delete the history holds, then reads as never written
    or unknown, and the note on an edge into it unchanged or unknown. The hidden head is
    named with the name it is under."""
    _read_as(monkeypatch, read)
    _postgres(monkeypatch, _kept_heads("newer"))
    heads, hidden, _ = await upstream_reads.pg_head_versions(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    assert heads == {(NS, SHARED): (SHARED_ID, V2)} and hidden == {(SHADOW, SHARED)}
    ch = _dependent(_row(NS, V1, "A"), _row(NS, V2, "A", deleted=True))
    _on(monkeypatch, ch, _INTO_KEY)
    found = await upstream.read_keys(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    assert [v.version for v in found.versions[KEY]] == [V2, V1] and found.cut == set()
    notes = await upstream.key_notes(ORG, NS, DEP, scope=WHOLE_NAMESPACE, op="memory.set_aside")
    assert _changes(notes) == ("changed", ["retired"])


async def test_under_postgres_a_target_head_hidden_while_the_removals_are_unread_leaves_it_none(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shared row's Postgres head carries a removal entry the reader does not hold,
    the removals could not be read, and the history holds only the version below it.
    Fails when that version stands for the key, or when the identity reads as cut: the
    head is named under the target, whose list keeps no version."""
    _read_as(monkeypatch, "summary_unread")
    _postgres(monkeypatch, [_head(NS, V2, 0, removed=(ENTRY,))])
    heads, hidden, _ = await upstream_reads.pg_head_versions(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    assert heads == {} and hidden == {(NS, SHARED)}
    _on(monkeypatch, _dependent(_row(NS, V1, "A")), _INTO_KEY)
    found = await upstream.read_keys(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    assert found.versions[KEY] == [] and found.cut == set()


# --- the writes ---------------------------------------------------------------------------

# A key whose only row the reader may not read: another person's kept version in the
# shadow, hidden under any label state, or a shared row carrying a removal entry the reader
# does not hold, hidden while the removals are unread. Each as (name, label set, removals).
_HIDDEN_ONLY: dict[str, tuple[str, int, tuple[str, ...]]] = {
    "kept": (SHADOW, KEPT_SET, ()),
    "removed": (NS, 0, (ENTRY,)),
}
_HIDDEN_CASES = [(read, "kept") for read in sorted(_SHORT)] + [("summary_unread", "removed")]
_AUTHORITIES = ("clickhouse", "postgres")


async def _answers(
    monkeypatch: pytest.MonkeyPatch,
    authority: str,
    history: tuple[str, ...],
    heads: list[dict[str, Any]],
) -> tuple[Any, ...]:
    """What the reader is answered about `DECISION` with `history` and, under Postgres,
    `heads`: the key's rows a write reads, a `memory.link` into it, its state, a reference
    to it a write resolves, and the note on an edge into it."""
    if authority == "postgres":
        _postgres(monkeypatch, heads)
    edges = [Edge(DEP, DECISION, "depends_on", WRITTEN)]
    _on(monkeypatch, _dependent(*history), edges)

    async def watched_edge_rows(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(operator_edges, "watched_edge_rows", watched_edge_rows)
    _no_records(monkeypatch)
    read = await upstream.read_keys(ORG, NS, [DECISION], scope=WHOLE_NAMESPACE)
    link = {
        "org": ORG,
        "namespace": NS,
        "from_key": DEP,
        "to_key": DECISION,
        "relation": "depends_on",
        "author": "d",
        "tombstoned_at": None,
    }
    plan = await upstream_settle.plan_link(link, reaffirm=False, successor_key=None)
    states = await decision_targets.key_states(ORG, NS, [DECISION], now=NOW)
    refs = await decision_targets.resolve_refs(ORG, [(NS, DECISION)], home_ns=NS, may_read_ns=None)
    notes = await upstream.key_notes(ORG, NS, DEP, scope=WHOLE_NAMESPACE, op="memory.set_aside")
    return (
        upstream_settle.key_rows(read, DECISION, NOW),
        (plan.writes, plan.upstream_unknown, plan.upstream_not_live, plan.kept_old_edge),
        states,
        refs,
        _changes(notes),
    )


@pytest.mark.parametrize("authority", _AUTHORITIES)
@pytest.mark.parametrize(("read", "hidden"), _HIDDEN_CASES)
async def test_under_a_label_state_read_short_a_key_whose_only_row_is_hidden_has_no_row(
    reader: None, monkeypatch: pytest.MonkeyPatch, authority: str, read: str, hidden: str
) -> None:
    """Fails when whether a row the reader may not read exists decides any answer, under a
    label state read short in any way and on either authority: a write that counts the
    hidden row as written or live, links into its key without calling it unknown, or
    resolves a reference to it, or a read that notes its key unknown, tells the reader the
    row is there. The key answers as one no row was ever written at."""
    _read_as(monkeypatch, read)
    name, label_set, removed = _HIDDEN_ONLY[hidden]
    row = _row(
        name,
        V1,
        "H",
        key=DECISION,
        memory_type="decision",
        label_set=label_set,
        removed=removed,
    )
    head = _head(name, V1, label_set, key=DECISION, removed=removed)
    held = await _answers(monkeypatch, authority, (row,), [head])
    unwritten = await _answers(monkeypatch, authority, (), [])
    assert held == unwritten
    assert held[0] == upstream_settle.KeyRows(written=False, live=False, replaced=())
    assert held[1][1] and held[3][(NS, DECISION)].code == "unknown"


@pytest.mark.parametrize("authority", _AUTHORITIES)
@pytest.mark.parametrize("read", _READS)
async def test_a_write_reads_a_shared_delete_beside_a_hidden_kept_version_on_both_authorities(
    reader: None, monkeypatch: pytest.MonkeyPatch, authority: str, read: str
) -> None:
    """The kept version lies between the shared row's write and its delete. Fails when a
    write reads the key apart on the two authorities, or reads the hidden kept version, on
    label state read whole or short, as keeping the row live or its key unknown: the key
    holds a row, none live, and its last live row was retired."""
    _read_as(monkeypatch, read)
    if authority == "postgres":
        _postgres(monkeypatch, _kept_heads("between", DECISION))
    _on(monkeypatch, LocalCH(*_setup(*_kept_at("between", DECISION, "decision"))), [])
    _no_records(monkeypatch)
    found = await upstream.read_keys(ORG, NS, [DECISION], scope=WHOLE_NAMESPACE)
    assert [(v.namespace, v.version) for v in found.versions[DECISION]] == [(NS, V3), (NS, V1)]
    assert upstream_settle.key_rows(found, DECISION, NOW) == upstream_settle.KeyRows(
        written=True, live=False, replaced=()
    )
    state = (await decision_targets.key_states(ORG, NS, [DECISION], now=NOW))[DECISION]
    assert (state.exists, state.live, state.departure) == (True, False, "retired")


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


@pytest.mark.parametrize("read", _READS)
async def test_a_write_reads_the_live_shared_row_beside_a_hidden_kept_version(
    reader: None, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """Fails when the hidden kept version, newer than the live shared row, decides what a
    write reads, on label state read whole or short: read as one list with the shared
    row, it hides the shared row, `memory.link` answers `upstream_not_live`, and a
    re-point to the other writer's successor removes every author's edge to a key that
    holds a live row."""
    _read_as(monkeypatch, read)
    _on(monkeypatch, LocalCH(*_setup(*_LIVE_BESIDE_KEPT)), [])
    found = await upstream.read_keys(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    assert {(v.agent, v.namespace) for v in found.versions[KEY]} == {("a", NS), ("b", NS)}
    assert found.cut == set()
    rows = upstream_settle.key_rows(found, KEY, NOW)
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


@pytest.mark.parametrize("read", _READS)
async def test_a_decision_beside_a_hidden_kept_version_stays_live(
    reader: None, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """The shared decision row is live and another person's newer kept version of it is
    hidden from the reader. Fails when, on label state read whole or short, the key's
    state reads as never written or not live: a write resolving a reference to it would
    call it unknown or gone."""
    history = (
        _row(NS, V1, "A", key=DECISION, memory_type="decision"),
        _row(SHADOW, V2, "K", key=DECISION, memory_type="decision"),
    )
    _read_as(monkeypatch, read)
    _on(monkeypatch, LocalCH(*_setup(*history)), [])
    _no_records(monkeypatch)
    state = (await decision_targets.key_states(ORG, NS, [DECISION], now=NOW))[DECISION]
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

# The shared row, then its holder's kept version beside it, then a version that ends one
# name's line: the holder deletes the kept version ("kept_deleted"), a reader deletes the
# shared one ("shared_deleted"), the keyed write that stored the kept version tombstones
# the shared one ("superseded_label"), or a same-key write by another writer supersedes
# the shared one, which leaves the kept version live ("shared_superseded"). The rule reads
# the row's line under the other name as alive.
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
        _row(NS, V3, "A", deleted=True, trace=SUPERSEDED_TRACE),
    ),
    "shared_superseded": (
        _row(NS, V1, "A"),
        _row(SHADOW, V2, "K"),
        _row(NS, V3, "A", superseded_by=NEXT_ID),
    ),
}
# What a dependent resting on the row since `WRITTEN`, which read the shared text, hears:
# the shared text again, or the kept text that stands for both names since.
_LINE_NOTES = {
    "kept_deleted": ("unchanged", []),
    "shared_deleted": ("changed", ["revised"]),
    "superseded_label": ("changed", ["revised"]),
    "shared_superseded": ("changed", ["revised"]),
}
BOTH = replace(READER, shadows={SHADOW: (READ_SET, KEPT_SET)})


def _both(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reader of the namespace and both label sets of its shadow, the kept one too."""
    monkeypatch.setattr(label_scope, "_loader", _loader(BOTH))
    monkeypatch.setattr(pg, "enabled", lambda: False)


@pytest.mark.parametrize("line", sorted(_LINES))
async def test_each_name_s_line_of_a_row_is_ended_under_its_own_name_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, line: str
) -> None:
    """A reader of both names reads the row's versions under the target and the shadow as
    one history, since they hold one memory id. Fails when a delete or a supersession
    under one name ends the row while its line under the other stands: the identity reads
    as holding no live row, a write reads the key as gone, and the note on an edge into it
    reads `retired` or `superseded`."""
    _both(monkeypatch)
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
    _both(monkeypatch)
    dep = _row(NS, V0, "D", key=DEP, agent="d", memory_id=DEP_ID)
    history = (*_LINES["kept_deleted"], _row(NS, V3 + 1, "A", deleted=True))
    _on(monkeypatch, _kept(tmp_path, dep, *history), _INTO_KEY)
    read = await upstream.read_keys(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    assert upstream.live_identities(read, KEY, NOW) == set()
    notes = await upstream.key_notes(ORG, NS, DEP, scope=WHOLE_NAMESPACE, op="memory.set_aside")
    assert _changes(notes) == ("changed", ["retired"])


def _half_past(hour: int) -> datetime:
    return START + timedelta(hours=hour, minutes=30)


# The shared version's writer, the kept version's (its holder) and the writer of a version
# that ends either name's line: each is read apart.
ALICE, BOB, CAROL = "human:alice", "human:bob", "human:carol"


def _shared(version: int, value: str, **kw: Any) -> str:
    return _row(NS, version, value, actor=ALICE, **kw)


def _kept_by_bob(version: int, value: str, **kw: Any) -> str:
    return _row(SHADOW, version, value, actor=BOB, **kw)


def _ended(namespace: str, version: int, value: str, **kw: Any) -> str:
    return _row(namespace, version, value, actor=CAROL, deleted=True, **kw)


# A row's versions under both names in turn; when the dependent's edge into the key was
# written; each version of the row as the rule runs it, by name and version, a copy of
# the alive version put where the other name's line was ended; and what a reader of
# both names resting on the row since the edge hears. Each change is served with its
# time and writer, those of the version that made it, then `version_then` with its stamp
# and writer and `version_now`, the stored versions whose text they serve. The holder's
# kept version, newer than the shared one, is deleted after the edge rested on it
# ("kept_newer_deleted"); the shared version, newer than the kept one beside it, is
# deleted after the edge rested on it ("shared_newer_deleted"); the kept version is
# deleted and then the shared one ("both_deleted"), or the shared row is written again
# with its text ("written_again"); or a label moves the row into the shadow and back,
# each keyed write tombstoning the row under the name it left (`SUPERSEDED_TRACE`,
# "round_trip").
_Served = tuple[str, int, str | None, int, int, str, int]
_TURNS: dict[
    str, tuple[tuple[str, ...], datetime, list[tuple[str, int]], tuple[str, list[_Served]]]
] = {
    "kept_newer_deleted": (
        (_shared(V1, "A"), _kept_by_bob(V2, "K"), _ended(SHADOW, V3, "K")),
        _half_past(2),
        [(NS, V1), (SHADOW, V2), (NS, V3)],
        ("changed", [("revised", V3, CAROL, V2, V2, BOB, V1)]),
    ),
    "shared_newer_deleted": (
        (_shared(V1, "A"), _kept_by_bob(V2, "K"), _shared(V3, "B"), _ended(NS, V4, "B")),
        _half_past(3),
        [(NS, V1), (SHADOW, V2), (NS, V3), (SHADOW, V4)],
        ("changed", [("revised", V4, CAROL, V3, V3, ALICE, V2)]),
    ),
    "both_deleted": (
        (
            _shared(V1, "A"),
            _kept_by_bob(V2, "K"),
            _ended(SHADOW, V3, "K"),
            _ended(NS, V4, "A"),
        ),
        _half_past(3),
        [(NS, V1), (SHADOW, V2), (NS, V3), (NS, V4)],
        ("changed", [("retired", V4, None, V1, V1, ALICE, V4)]),
    ),
    "written_again": (
        (_shared(V1, "A"), _kept_by_bob(V2, "K"), _ended(SHADOW, V3, "K"), _shared(V4, "A")),
        _half_past(3),
        [(NS, V1), (SHADOW, V2), (NS, V3), (NS, V4)],
        ("unchanged", []),
    ),
    "round_trip": (
        (
            _shared(V1, "A"),
            _kept_by_bob(V2, "K"),
            _ended(NS, V3, "A", trace=SUPERSEDED_TRACE),
            _shared(V4, "K"),
            _ended(SHADOW, V5, "K", trace=SUPERSEDED_TRACE),
        ),
        _half_past(3),
        [(NS, V1), (SHADOW, V2), (SHADOW, V3), (NS, V4), (NS, V5)],
        ("unchanged", []),
    ),
}


def _served_changes(found: upstream.RowNotes) -> list[tuple[Any, ...]]:
    """Each change of `found` as the wire serves it: its kind, time and writer, then
    `version_then` with its stamp and writer, and `version_now`."""
    return [
        (
            c.kind,
            entry.changed_at,
            entry.changed_by,
            entry.version_then,
            entry.version_then_at,
            entry.version_then_by,
            entry.version_now,
        )
        for n in found.notes
        for c in n.changes
        if (entry := upstream.change_entry(n, c, {}, None))
    ]


@pytest.mark.parametrize("turn", sorted(_TURNS))
async def test_a_line_s_end_is_judged_against_the_other_line_alive_when_it_lands(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, turn: str
) -> None:
    """Fails when a line's end under one name is judged by each name's final version
    alone, or when the ended line's versions are left out: the row then reads as the other
    name's line alone, and a dependent that stood behind the newer, deleted text hears
    nothing when the row's text goes back to the alive one's. A version that ends its line
    while the other name's line is alive puts that line's text in its place, as a reader
    of both names is served it, and one that lands after the other line ended ends the
    row. A label's round trip leaves none of its tombstones inside the row's history. A
    change is dated and named by the end that made it, and serves the stored version
    whose text a copy stands for, with that version's stamp and writer, never the ending
    version's."""
    _both(monkeypatch)
    history, written, standing, heard = _TURNS[turn]
    dep = _row(NS, V0, "D", key=DEP, agent="d", memory_id=DEP_ID)
    _on(monkeypatch, _kept(tmp_path, dep, *history), [Edge(DEP, KEY, "depends_on", written)])
    read = await upstream.read_keys(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    lines = sorted(standing_lines(read.versions[KEY], NOW), key=lambda v: v.version)
    assert [(v.namespace, v.version) for v in lines] == standing
    assert bool(upstream.live_identities(read, KEY, NOW)) is (turn != "both_deleted")
    notes = await upstream.key_notes(ORG, NS, DEP, scope=WHOLE_NAMESPACE, op="memory.set_aside")
    found = notes[_DEP_REF]
    state, changes = heard
    assert (found.state, _served_changes(found)) == (
        state,
        [
            (kind, _version_at(at), by, str(then), _version_at(then_at), then_by, str(now))
            for kind, at, by, then, then_at, then_by, now in changes
        ],
    )


# The shared version, a kept version beside it that ended at `V2` plus half an hour, and
# then the shared version superseded by a same-key write ("superseded") or moved to
# another key ("moved"): each names where the row went.
MOVED_ID = "00000000-0000-0000-0000-00000000000f"
_PAST_KEPT = {
    "superseded": (NEXT_ID, _row(NS, V3, "A", superseded_by=NEXT_ID)),
    "moved": (MOVED_ID, _row(NS, V3, "A", duplicate_of=MOVED_ID)),
}


@pytest.mark.parametrize("left", sorted(_PAST_KEPT))
async def test_a_kept_line_no_longer_alive_leaves_the_shared_row_s_departure_as_it_is(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, left: str
) -> None:
    """The kept version beside the shared one stands but its stated end passed before the
    shared row left. Fails when that kept version takes the departure's place as a copy:
    the copy is not live and names no successor, so a re-point refuses the row the
    shared one went to and an edge into the key stops following a move. A line whose
    newest version is no longer alive when the other ends leaves that end as it is."""
    _both(monkeypatch)
    successor, departure = _PAST_KEPT[left]
    ended = int((START + timedelta(hours=2, minutes=30)).timestamp()) * 1_000_000_000
    history = (_row(NS, V1, "A"), _row(SHADOW, V2, "K", valid_to=ended), departure)
    _on(monkeypatch, _kept(tmp_path, *history), [])
    read = await upstream.read_keys(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    assert upstream.live_identities(read, KEY, NOW) == set()
    assert upstream_settle.key_rows(read, KEY, NOW) == upstream_settle.KeyRows(
        written=True, live=False, replaced=(successor,)
    )
    (row,) = upstream.key_rows(read, KEY, now=NOW).values()
    assert row[-1].version == V3 and row[-1].text_of is None
    assert upstream.moved_out(row) == (MOVED_ID if left == "moved" else "")


def _stamp(at: datetime) -> int:
    """The version stamp of `at`, a whole second."""
    return int(at.timestamp()) * 1_000_000_000


def _quarter_past(hour: int) -> datetime:
    return START + timedelta(hours=hour, minutes=15)


# Stated ends and expiries, half past the hour of a version's write.
END1, END2, END3 = (_stamp(_half_past(h)) for h in (1, 2, 3))
# A row's versions under both names, a name's newest of which reaches its stated end or
# its expiry, which writes no version; when the dependent's edge into the key was written;
# each version of the row as the rule runs it, a copy of the other name's alive version
# put where the end passed, numbered and stamped at it; whether the row is live now; and
# what a reader of both names resting on the row since the edge hears, served as in
# `_TURNS`. Bob's kept version, newer than Alice's shared one, ends after the edge rested
# on it ("kept_newer_ends"), expires there ("kept_newer_expires"), or reaches an expiry
# the sweep demotes, which serves its text again and ends nothing ("kept_newer_demotes");
# Alice's shared version, newer than the kept one beside it, ends ("shared_newer_ends");
# the kept version ends and Carol deletes the shared one later ("then_shared_deleted"),
# or the shared one ends later ("then_shared_ends"); the shared version ended before the
# kept one does ("shared_ended_first"); or the edge rests on the row after the kept
# version ended and before Carol deletes the shared one ("rested_after_the_end").
_LAPSES: dict[
    str,
    tuple[tuple[str, ...], datetime, list[tuple[str, int]], bool, tuple[str, list[_Served]]],
] = {
    "kept_newer_ends": (
        (_shared(V1, "A"), _kept_by_bob(V2, "K", valid_to=END2)),
        _quarter_past(2),
        [(NS, V1), (SHADOW, V2), (NS, END2)],
        True,
        ("changed", [("revised", END2, None, V2, V2, BOB, V1)]),
    ),
    "kept_newer_expires": (
        (_shared(V1, "A"), _kept_by_bob(V2, "K", expires_at=END2)),
        _quarter_past(2),
        [(NS, V1), (SHADOW, V2), (NS, END2)],
        True,
        ("changed", [("revised", END2, None, V2, V2, BOB, V1)]),
    ),
    "kept_newer_demotes": (
        (_shared(V1, "A"), _kept_by_bob(V2, "K", expires_at=END2, on_expire="demote")),
        _quarter_past(2),
        [(NS, V1), (SHADOW, V2)],
        True,
        ("unchanged", []),
    ),
    "shared_newer_ends": (
        (_shared(V1, "A"), _kept_by_bob(V2, "K"), _shared(V3, "B", valid_to=END3)),
        _quarter_past(3),
        [(NS, V1), (SHADOW, V2), (NS, V3), (SHADOW, END3)],
        True,
        ("changed", [("revised", END3, None, V3, V3, ALICE, V2)]),
    ),
    "then_shared_deleted": (
        (_shared(V1, "A"), _kept_by_bob(V2, "K", valid_to=END2), _ended(NS, V4, "A")),
        _quarter_past(2),
        [(NS, V1), (SHADOW, V2), (NS, END2), (NS, V4)],
        False,
        ("changed", [("retired", V4, None, V2, V2, BOB, V4)]),
    ),
    "then_shared_ends": (
        (_shared(V1, "A", valid_to=END3), _kept_by_bob(V2, "K", valid_to=END2)),
        _quarter_past(2),
        [(NS, V1), (SHADOW, V2), (NS, END2)],
        False,
        ("changed", [("expired", END3, None, V2, V2, BOB, V1)]),
    ),
    "shared_ended_first": (
        (_shared(V1, "A", valid_to=END1), _kept_by_bob(V2, "K", valid_to=END2)),
        _quarter_past(2),
        [(NS, V1), (SHADOW, V2)],
        False,
        ("changed", [("expired", END2, None, V2, V2, BOB, V2)]),
    ),
    "rested_after_the_end": (
        (_shared(V1, "A"), _kept_by_bob(V2, "K", valid_to=END2), _ended(NS, V4, "A")),
        _quarter_past(3),
        [(NS, V1), (SHADOW, V2), (NS, END2), (NS, V4)],
        False,
        ("changed", [("retired", V4, None, V1, V1, ALICE, V4)]),
    ),
}


@pytest.mark.parametrize("lapse", sorted(_LAPSES))
async def test_a_name_s_line_that_reaches_its_stated_end_hands_the_row_to_the_other_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, lapse: str
) -> None:
    """A stated end or expiry writes no version, and once it passes on one name's newest
    version the rule reads the row as the other name's alive version, as search's live
    window drops a version past either (`memory.get` drops one past its expiry alone). An
    expiry the sweep demotes ends nothing. Fails when the end ends the row there: the row
    reads as lapsed while the other line is alive, a dependent that stood behind the ended
    text hears it expire, one whose row is gone later hears the expiry dated at the end of
    a line that did not leave last, and one that rested on the row after the end hears
    nothing of the delete that took it. The row's text goes back to the alive line's where
    the end passed (`revised`, by nobody), and the row leaves when, and as, its last line
    leaves."""
    _both(monkeypatch)
    history, written, standing, live, heard = _LAPSES[lapse]
    dep = _row(NS, V0, "D", key=DEP, agent="d", memory_id=DEP_ID)
    _on(monkeypatch, _kept(tmp_path, dep, *history), [Edge(DEP, KEY, "depends_on", written)])
    read = await upstream.read_keys(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    lines = sorted(standing_lines(read.versions[KEY], NOW), key=lambda v: v.version)
    assert [(v.namespace, v.version) for v in lines] == standing
    assert upstream.live_identities(read, KEY, NOW) == ({SHARED} if live else set())
    assert upstream_settle.key_rows(read, KEY, NOW) == upstream_settle.KeyRows(
        written=True, live=live, replaced=()
    )
    notes = await upstream.key_notes(ORG, NS, DEP, scope=WHOLE_NAMESPACE, op="memory.set_aside")
    found = notes[_DEP_REF]
    state, changes = heard
    assert (found.state, _served_changes(found)) == (
        state,
        [
            (kind, _version_at(at), by, str(then), _version_at(then_at), then_by, str(now))
            for kind, at, by, then, then_at, then_by, now in changes
        ],
    )


def _recorded(
    monkeypatch: pytest.MonkeyPatch, ch: KeptCH, sent: list[Any], *, with_params: bool = False
) -> KeptCH:
    """`ch`, each statement it answers appended to `sent`; with `with_params`, as its text
    with its whitespace collapsed beside its parameters, sorted, as text."""
    answer = ch.query_all

    async def query_all(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        if with_params:
            sent.append((" ".join(sql.split()), repr(sorted((params or {}).items()))))
        else:
            sent.append(sql)
        return await answer(sql, params, **kw)

    monkeypatch.setattr(ch, "query_all", query_all)
    return ch


@pytest.mark.parametrize("lapse", sorted(_LAPSES))
async def test_a_reader_of_the_shared_line_alone_reads_it_whatever_the_kept_line_does(
    reader: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Any, lapse: str
) -> None:
    """The reader does not read Bob's kept version. Fails when its line, its end or the
    copy an end puts in its place changes what the reader hears, which rows it reads live,
    or which statements it sends: the reader is answered as over a key that never held
    the kept version."""
    history, written, _, _, _ = _LAPSES[lapse]
    dep = _row(NS, V0, "D", key=DEP, agent="d", memory_id=DEP_ID)
    edges = [Edge(DEP, KEY, "depends_on", written)]
    answers, sent = [], []
    without = [r for r in history if SHADOW not in r]
    for name, rows in (("with_kept", history), ("without_kept", without)):
        statements: list[str] = []
        (tmp_path / name).mkdir()
        _on(
            monkeypatch,
            _recorded(monkeypatch, _kept(tmp_path / name, dep, *rows), statements),
            edges,
        )
        read = await upstream.read_keys(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
        notes = await upstream.key_notes(ORG, NS, DEP, scope=WHOLE_NAMESPACE, op="memory.set_aside")
        answers.append(
            (
                upstream.live_identities(read, KEY, NOW),
                upstream_settle.key_rows(read, KEY, NOW),
                notes[_DEP_REF].state,
                _served_changes(notes[_DEP_REF]),
            )
        )
        sent.append(statements)
    assert answers[0] == answers[1]
    assert sent[0] == sent[1]


async def test_a_re_point_keeps_every_author_s_edge_while_the_shared_row_outlives_a_kept_end(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Alice's shared row at the key is live, Bob's newer kept version of it reached its
    stated end, and another writer's row there was superseded by a row at `NEXT`. Fails
    when the kept version's end ends the row for a reader of both names: a re-point to
    `NEXT` then reads no live row at the key and tombstones every author's edge to it,
    Carol's too, though the shared row they rest on is live."""
    _both(monkeypatch)
    history = (
        _row(NS, V0, "B", agent="b", memory_id=OTHER_ID),
        _row(NS, V1, "B", agent="b", memory_id=OTHER_ID, superseded_by=NEXT_ID),
        _shared(V2, "A"),
        _kept_by_bob(V3, "K", valid_to=END3),
    )
    _on(monkeypatch, _kept(tmp_path, *history), [])
    read = await upstream.read_keys(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    rows = upstream_settle.key_rows(read, KEY, NOW)
    assert rows == upstream_settle.KeyRows(written=True, live=True, replaced=(NEXT_ID,))

    async def live_successors(*_: Any, **__: Any) -> list[Successor]:
        return [Successor(NEXT, NEXT_ID, "b", "-", "-", "n" * 64)]

    monkeypatch.setattr(upstream_settle, "live_successors", live_successors)
    edges = [
        {
            "from_key": DEP,
            "to_key": KEY,
            "relation": "depends_on",
            "author": author,
            "confidence": 0.9,
            "tombstoned_at": None,
        }
        for author in ("alice", "carol")
    ]
    row = edges[0] | {"org": ORG, "namespace": NS}
    plan = await upstream_settle._repoint(
        row,
        edges[0],
        {(KEY, "depends_on"): edges[0]},
        {(KEY, "depends_on"): edges},
        NEXT,
        rows,
        NOW,
    )
    assert plan.kept_old_edge is not None and plan.kept_old_edge.reason == "live_rows_remain"
    assert [(w["to_key"], w["author"], w["tombstoned_at"]) for w in plan.writes] == [
        (NEXT, "alice", None),
        (KEY, "alice", None),
    ]


async def test_a_decision_whose_kept_version_ended_beside_the_shared_one_stays_live(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Bob's kept version of the shared decision, the newer, reached its stated end. Fails
    when the end ends the row for a reader of both names: the key reads as not live and
    departed `expired`, so a write resolving a reference to it would call it gone while
    the shared decision is served."""
    _both(monkeypatch)
    decision = partial(_row, key=DECISION, memory_type="decision")
    history = (decision(NS, V1, "A", actor=ALICE), decision(SHADOW, V2, "K", valid_to=END2))
    _on(monkeypatch, _kept(tmp_path, *history), [])
    _no_records(monkeypatch)
    state = (await decision_targets.key_states(ORG, NS, [DECISION], now=NOW))[DECISION]
    assert (state.exists, state.live, state.team_live, state.departure) == (
        True,
        True,
        True,
        None,
    )


async def test_a_refuted_upstream_reads_by_the_writer_of_the_dependent_s_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Alice's shared row at `DEP` has Bob's kept version beside it, which Carol deletes
    at V3; Alice then declares the row's edge into `KEY`, whose hypothesis was refuted at
    V0, before the declaration. Fails when the claim's writer is read as whoever made the
    delete: Alice's own edge, declared after the refutation she could read, then raises
    `refuted`."""
    _both(monkeypatch)
    dep = partial(_row, key=DEP, agent="d", memory_id=DEP_ID)
    history = (
        _row(NS, V0, "H", memory_type="hypothesis", tags=_REFUTED, actor=BOB),
        dep(NS, V1, "D", actor=ALICE),
        dep(SHADOW, V2, "E", actor=BOB),
        dep(SHADOW, V3, "E", deleted=True, actor=CAROL),
    )
    at = _half_past(3)
    edge = Edge(DEP, KEY, "depends_on", at.replace(microsecond=0), author="alice", declared=at)
    _on(monkeypatch, _kept(tmp_path, *history), [edge])
    notes = await upstream.key_notes(ORG, NS, DEP, scope=WHOLE_NAMESPACE, op="memory.set_aside")
    assert _changes(notes) == ("unchanged", [])


async def test_another_writer_s_row_is_counted_by_the_writer_of_its_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Carol's row and Alice's rest on `KEY`, which changed after both; Bob's kept version
    of Alice's row, newer, was deleted by Carol. Fails when Alice's row is judged by
    whoever made the delete: Carol is the caller, so Alice's open note is not counted
    among the other writers'."""
    _both(monkeypatch)
    mine = upstream.RowRef(NS, "c", "-", "-", DEP)
    dep = partial(_row, key=DEP, agent="d", memory_id=DEP_ID)
    history = (
        _row(NS, V0, "C", key=DEP, agent="c", memory_id=OTHER_ID, actor=CAROL),
        dep(NS, V0, "D", actor=ALICE),
        dep(SHADOW, V1, "E", actor=BOB),
        dep(SHADOW, V2, "E", deleted=True, actor=CAROL),
        _row(NS, V0, "A"),
        _row(NS, V3, "B"),
    )
    _on(monkeypatch, _kept(tmp_path, *history), [Edge(DEP, KEY, "depends_on", _half_past(0))])
    monkeypatch.setattr(upstream, "others_writer", lambda actor: "" if actor == CAROL else actor)
    # A slice long enough for clickhouse-local's statements.
    found = await upstream.notes_for_rows(
        ORG, [mine], scope=WHOLE_NAMESPACE, slice_s=120.0, with_others=True, op="memory.get"
    )
    assert found[mine].others == {(KEY, "depends_on"): 1}


@pytest.mark.parametrize("changed", [V2, V4])
async def test_a_dependent_whose_newer_kept_line_is_deleted_stands_behind_its_text_from_then(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, changed: int
) -> None:
    """The dependent's shared version says D, its holder's kept version beside it, newer,
    says E, and the holder deletes the kept version at V3, so a reader of both names reads
    the dependent saying D again from V3. Fails when the dependent is read as saying D
    since its first write: an upstream change before V3 would then be noted, though the
    dependent said D again after it. A change after V3 is noted, and a write of the
    dependent restates it only with the text it says again, D: the copy that says it is
    compared by the stored version it carries."""
    _both(monkeypatch)
    dep = partial(_row, key=DEP, agent="d", memory_id=DEP_ID)
    history = (
        dep(NS, V0, "D"),
        dep(SHADOW, V1, "E"),
        dep(SHADOW, V3, "E", deleted=True),
        _row(NS, V0, "A"),
        _row(NS, changed, "B"),
    )
    _on(monkeypatch, _kept(tmp_path, *history), [Edge(DEP, KEY, "depends_on", _half_past(0))])
    notes = await upstream.key_notes(ORG, NS, DEP, scope=WHOLE_NAMESPACE, op="memory.set_aside")
    assert _changes(notes) == ({V2: ("unchanged", []), V4: ("changed", ["revised"])}[changed])
    if changed == V4:
        restated = [await upstream_settle._restates(ORG, NS, notes[_DEP_REF], s) for s in "DE"]
        assert restated == [True, False]


# The dependent's shared version and its holder's kept version beside it, the newer, whose
# stated end passes after `KEY` changed: the two say different texts ("text"), or one text,
# of which the shared version alone is refuted ("state"); and since when the row stood
# behind its claim, its kept version's write or its first.
_DEP_ENDS = {
    "text": (("D", ()), ("E", ()), V1),
    "state": (("D", _REFUTED), ("D", ()), V0),
}
# How the kept version ends: its stated end passes ("valid_to"), or its expiry passes and
# the expiry sweep stores its tombstone at V3, after the end ("expires_at_swept").
_KEPT_ENDINGS = ("valid_to", "expires_at_swept")


async def _heard_by_dependent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, held: str, ends: dict[str, Any], *after: str
) -> tuple[Any, ...]:
    """What a reader of both names hears of the dependent, whose kept version, ending as
    `ends` says, is followed by the versions `after`: its notes, its search hit's flag,
    Carol's count of other writers' open notes at its key, and a still-changed check's
    reference time and change."""
    _both(monkeypatch)
    (shared, shared_tags), (kept, kept_tags), _ = _DEP_ENDS[held]
    dep = partial(_row, key=DEP, agent="d", memory_id=DEP_ID, memory_type="hypothesis")
    history = (
        dep(NS, V0, shared, tags=shared_tags, actor=ALICE),
        dep(SHADOW, V1, kept, tags=kept_tags, actor=BOB, **ends),
        *after,
        _row(NS, V0, "C", key=DEP, agent="c", memory_id=OTHER_ID, actor=CAROL),
        _row(NS, V0, "A"),
        _row(NS, V2, "B"),
    )
    _on(monkeypatch, _kept(tmp_path, *history), [Edge(DEP, KEY, "depends_on", _half_past(0))])
    notes = await upstream.key_notes(ORG, NS, DEP, scope=WHOLE_NAMESPACE, op="memory.set_aside")
    # A slice long enough for clickhouse-local's statements.
    monkeypatch.setattr(upstream, "notes_for_rows", partial(upstream.notes_for_rows, slice_s=120.0))
    hit = {"namespace": NS, "agent": "d", "user_id": "-", "session_id": "-", "memory_key": DEP}
    flags = await upstream.row_flags(ORG, [hit], op="memory.search")
    carol = upstream.RowRef(NS, "c", "-", "-", DEP)
    monkeypatch.setattr(upstream, "others_writer", lambda actor: "" if actor == CAROL else actor)
    counted = await upstream.notes_for_rows(
        ORG, [carol], scope=WHOLE_NAMESPACE, with_others=True, op="memory.get"
    )
    ask = upstream.Ask(
        _DEP_REF, upstream.RowRef(NS, "a", "-", "-", KEY), SHARED_ID, V0, _half_past(0)
    )
    answer = (await upstream.still_changed(ORG, [ask], scope=WHOLE_NAMESPACE)).get(ask)
    checked = answer and (answer.stood, answer.change and answer.change.kind)
    return (_changes(notes), flags, counted[carol].others, checked)


def _kept_tombstone(held: str) -> str:
    """The kept version's tombstone at V3, as the expiry sweep or its holder stores it."""
    _, (kept, kept_tags), _ = _DEP_ENDS[held]
    return _row(
        SHADOW,
        V3,
        kept,
        key=DEP,
        agent="d",
        memory_id=DEP_ID,
        memory_type="hypothesis",
        tags=kept_tags,
        actor=BOB,
        deleted=True,
    )


@pytest.mark.parametrize("ending", _KEPT_ENDINGS)
@pytest.mark.parametrize("held", sorted(_DEP_ENDS))
async def test_a_dependent_whose_kept_version_reaches_its_end_stands_where_its_writers_left_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, held: str, ending: str
) -> None:
    """Alice's shared version of the dependent and Bob's kept version beside it, the newer,
    rest on `KEY`, which changed at V2; the kept version's stated end passes later, while
    the shared one is alive, so the row stays live. Carol's row at the dependent's key
    rests on `KEY` too. Fails when the end restarts the dependent's claim, which then reads
    as saying the shared text, or holding the shared version's refuted state, from the end
    on: nobody wrote or attested anything there, yet the change at V2 reads as settled for
    a write, a search hit, Carol's count of other writers' open notes and a still-changed
    check. Fails too when the row is read as gone where its claim's newest version ended:
    its notes are then left out of Carol's count and the check answers nothing. The
    sweep's tombstone of a version whose expiry passed is no one's act either: it restarts
    nothing. The passing of an end revises no belief, so the dependent's claim and its
    state run are dated by its stored versions alone, and the row is live while its line
    serves an alive version."""
    stood = _DEP_ENDS[held][2]
    swept = ending == "expires_at_swept"
    ends = {"expires_at": END2} if swept else {"valid_to": END2}
    after = (_kept_tombstone(held),) if swept else ()
    assert await _heard_by_dependent(monkeypatch, tmp_path, held, ends, *after) == (
        ("changed", ["revised"]),
        [("changed", UpstreamFlag(key=KEY, change="revised", changed_at=_version_at(V2)))],
        {(KEY, "depends_on"): 1},
        (_version_at(stood), "revised"),
    )


@pytest.mark.parametrize("held", sorted(_DEP_ENDS))
async def test_a_holder_s_delete_after_the_kept_version_s_stated_end_restarts_the_claim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, held: str
) -> None:
    """Bob's kept version of the dependent reaches its stated end, and Bob deletes it at V3,
    after the end: the sweep never acts on a stated end, so the delete is Bob's act. Fails
    when it is read as a lapse: the change at V2 then stays open though the dependent stood
    behind the shared text again from V3. From the delete the dependent says the shared
    text, or holds the shared version's refuted state, as a person's delete of their kept
    version leaves them: the change at V2 reads as settled, and a still-changed check is
    dated at the delete, or reads the row as refuted."""
    ends = {"valid_to": END2}
    checked = (_version_at(V3), "revised") if held == "text" else None
    assert await _heard_by_dependent(monkeypatch, tmp_path, held, ends, _kept_tombstone(held)) == (
        ("unchanged", []),
        [("unchanged", None)],
        {},
        checked,
    )


# A dependent the reader may not read: a record of the kept label set, stored in the
# shadow, its edge under the namespace's own name; and the key it rests on.
SECRET, SECRET_ID = "secret", "00000000-0000-0000-0000-00000000000e"
OTHER, OTHER_ID = "other", "00000000-0000-0000-0000-00000000000f"


def _edge_into(from_key: str, to_key: str) -> str:
    """A `depends_on` edge of the namespace, written at `WRITTEN`."""
    return (
        "INSERT INTO loom.operator_edges (org, namespace, from_key, to_key, relation, author, "
        f"created_at) VALUES ('{ORG}', '{NS}', '{from_key}', '{to_key}', 'depends_on', "
        f"'human:a', '{WRITTEN:%Y-%m-%d %H:%M:%S}')"
    )


# What each read answers over the reader's rows: the notes and whether the walk was capped,
# or `memory.health`'s count, its floor and whether the namespace holds a counted edge.
_WALK_ANSWERS: dict[str, Any] = {
    "list": ([(DEP, KEY)], False),
    "count": ([(DEP, KEY)], False),
    "health": (1, False, True),
}


@pytest.mark.upstream_edges
@pytest.mark.parametrize("read", sorted(_WALK_ANSWERS))
async def test_the_walk_answers_and_reads_alike_with_and_without_an_edge_out_of_a_row_hidden_from_it(
    reader: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Any, read: str
) -> None:
    """The dependent rests on `KEY`, and a row the reader may not read on `OTHER`; both
    changed after their edges. Fails when the walk takes the hidden row's edge into its
    prefilter, or into where a window ends: with a prefilter of two keys, `OTHER` fills it
    and the walk answers capped, where without that row and its edge it answers whole; and
    with windows of one edge row, the hidden edge row ends a window the reader's edge does
    not, so the walk sends one statement more. The worklist's list and count and
    `memory.health`'s count, with its floor, answer the same either way, after the same
    statements with the same parameters."""

    async def labelled(org: str) -> bool:
        return True

    monkeypatch.setattr(label_scope, "_labels_possible", labelled)
    monkeypatch.setattr(upstream_worklist, "SCAN_UPSTREAMS", 2)
    monkeypatch.setattr(upstream_worklist, "SCAN_ROWS", 1)
    # Statements on clickhouse-local take longer than the count's slice.
    monkeypatch.setattr(upstream_worklist, "HEALTH_SLICE_S", 60.0)
    _no_records(monkeypatch)

    async def walk(hidden: bool) -> tuple[Any, list[tuple[str, str]]]:
        rows = [
            _row(NS, V0, "D", key=DEP, agent="d", memory_id=DEP_ID),
            _row(NS, V1, "A"),
            _row(NS, V3, "B"),
            _row(NS, V1, "X", key=OTHER, memory_id=OTHER_ID),
            _row(NS, V3, "Y", key=OTHER, memory_id=OTHER_ID),
        ]
        edges = [_edge_into(DEP, KEY)]
        if hidden:
            rows.append(_row(SHADOW, V0, "S", key=SECRET, agent="s", memory_id=SECRET_ID))
            edges.append(_edge_into(SECRET, OTHER))
        kept = _kept(tmp_path / str(hidden), *rows)
        kept.create(ddl("operator_edges"), *edges)
        sent: list[tuple[str, str]] = []
        ch = _recorded(monkeypatch, kept, sent, with_params=True)
        for module in (upstream_reads, past_time, operator_edges):
            monkeypatch.setattr(module, "_default_client", lambda: ch)
        if read == "health":
            count = await upstream_worklist.count_upstream_flagged(ORG, NS, scope=WHOLE_NAMESPACE)
            return (count.flagged, count.lower_bound, count.edges), sent
        found = await upstream_worklist.evaluate(
            ORG, NS, scope=WHOLE_NAMESPACE, slice_s=60.0, mode=read, op="namespace.worklist"
        )
        notes = [(f.row.memory_key, f.note.edge.to_key) for f in found.flagged]
        return (notes, found.capped), sent

    (with_hidden, sent_hidden), (alone, sent_alone) = await walk(hidden=True), await walk(False)
    assert with_hidden == alone == _WALK_ANSWERS[read]
    assert sent_hidden == sent_alone
