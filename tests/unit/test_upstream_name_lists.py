"""The upstream rule reads a key's versions under its namespace and the derived shadow, and
judges each name's list of an identity apart, on clickhouse-local against the production
table (docs/architecture/labels.md).

A person's kept version sits beside the shared row in the shadow, under the shared row's
identity and memory id. A reader who may not read the kept version is answered over the
shared row's own versions: the kept version answers as missing, so it neither hides the
shared row, nor cuts its list, nor changes what the reader's statements are. Under a label
state the request read short, a version it leaves out may be one it reads, so it is never
taken for missing: it cuts the identity under both names, and an edge into its key answers
unknown. Under the Postgres authority a head the request may not read is judged by the name
it is under in the same way.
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
from server.memory.app import upstream
from server.memory.domain.upstream import Edge
from server.memory.store import operator_edges, upstream_reads
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, RecordedCH, ddl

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
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value,"
    " content_sha256, version, created_at, status, label_set_id"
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
) -> str:
    """A version of `key`, in the shadow under the kept set unless `label_set` says, and a
    delete when `deleted`: its status, since clickhouse-local answers a time as its text,
    which the ladder reads as no time."""
    if label_set is None:
        label_set = KEPT_SET if namespace == SHADOW else 0
    at = datetime.fromtimestamp(version // 1_000_000_000, UTC).strftime("%Y-%m-%d %H:%M:%S")
    status = "tombstoned" if deleted else "active"
    return (
        f"('{ORG}', '{namespace}', '{agent}', '-', '-', '{key}', '{memory_id}',"
        f" '{memory_type}', '{value}', '{value.lower() * 64}', {version}, '{at}',"
        f" '{status}', {label_set})"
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


def _read_short(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reader's scope, its shadow's label sets read short."""
    monkeypatch.setattr(label_scope, "_loader", _loader(replace(READER, shadows_unread=True)))


def _on(monkeypatch: pytest.MonkeyPatch, ch: LocalCH, edges: list[Edge]) -> None:
    """Every upstream read on `ch`, and `edges` as the counted edges out of each key."""
    monkeypatch.setattr(upstream_reads, "_default_client", lambda: ch)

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


@pytest.mark.parametrize("kept_at", sorted(_KEPT_AT))
async def test_under_a_label_state_read_short_a_hidden_version_answers_unknown(
    reader: None, monkeypatch: pytest.MonkeyPatch, kept_at: str
) -> None:
    """Fails when a version left out under a label state read short is taken for missing,
    or ends the shared row's list unnoticed: the request may read it, so the identity reads
    as cut under both names at its version, and the note on an edge into its key answers
    unknown, never unchanged."""
    _read_short(monkeypatch)
    ch = _dependent(*_KEPT_AT[kept_at])
    versions, cut = await upstream_reads.ladder_versions(
        ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=ch
    )
    assert [v.version for v in versions[KEY]] == {"newer": [], "between": [V3]}[kept_at]
    assert cut == {SHARED}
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


async def test_under_postgres_a_head_hidden_under_a_label_state_read_short_cuts_both_names(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a head left out under a label state read short is taken for missing:
    it is named under no one name, so the identity's versions under both names are dropped
    and it reads as cut, and the note on an edge into its key answers unknown."""
    _read_short(monkeypatch)
    _postgres(monkeypatch, _PG_HEADS)
    _, hidden = await upstream_reads.pg_head_versions(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    assert hidden == {("", SHARED)}
    ch = _dependent(_row(NS, V1, "A"), _row(NS, V2, "A", deleted=True))
    _on(monkeypatch, ch, _INTO_KEY)
    read = await upstream.read_keys(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    assert read.versions[KEY] == [] and read.cut == {SHARED}
    notes = await upstream.key_notes(ORG, NS, DEP, scope=WHOLE_NAMESPACE, op="memory.set_aside")
    assert notes[_DEP_REF].state == "unknown"
