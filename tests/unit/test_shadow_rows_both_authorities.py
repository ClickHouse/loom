"""Today's row of a key (`past_time.rows_today`, of its rows under each name the one a read
by key serves), the rows at a kind's keys (`reads.kind_heads`) and the head the past-time
check judges a key by (`past_time.bounds_and_heads`) are read in every name the request's
label scope reads, a target's derived shadow among them, and each row is judged by that
scope: the same rows under the ClickHouse statements and under the Postgres memory
authority's reads of its heads (`pg_memory.heads_by_keys`, which the store judges after,
`pg_memory.readable_key_heads`, `pg_memory.key_heads_by_name`).

A labelled row is stored in its target's derived shadow (`naming.shadow_of`), and a
person's kept version there shares the identity and memory id of the shared row in the
target. Each case runs one set of rows through both authorities and expects one answer of
both: the ClickHouse statements on clickhouse-local (skipped without the binary), and under
Postgres the store's reads over a fake of the authority's reads (`_Authority`), which
answers the heads at the keys asked, or the rows each read's condition keeps on
`loom.memory`. The Postgres half tests the store's choice of read and its use of the
answer, not the SQL: the last test here pins each statement's text and the table it renders
its condition for, and `tests/integration/test_past_time_heads_pg.py` runs them on a
Postgres.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth.namespace_labels import LabelStateUnavailable
from server.core import label_scope, pg
from server.core.label_scope import LabelScope, RequestedRow
from server.core.naming import shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, row_in_read_scope
from server.memory.app.past_time import served_head
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.store import past_time, pg_memory, reads
from server.memory.store.rows import key_in_namespace
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, RecordedCH, ddl
from tests.unit.memory_rows import projection_row

ORG, NS = "o", "n"
SHADOW = shadow_of(NS)
# The shadow's label sets: Ana's kept set, the caller's own set, and another label's.
KEPT, OWN, OTHER = 5, 7, 9
# A removal entry a target row carries.
REMOVED = "e1#4:everyone"
CREATED = datetime(2030, 1, 1)
# The time a read by key picks a key's row at: no row here expires.
NOW = datetime(2030, 1, 2, tzinfo=UTC)
SHARED_ID = "00000000-0000-4000-8000-000000000001"


@dataclass(frozen=True)
class _Row:
    namespace: str
    user_id: str
    key: str
    version: int
    value: str
    label_set: int = 0
    removed: tuple[str, ...] = ()
    memory_id: str = ""
    actor: str = ""
    sha: str = ""

    @property
    def id(self) -> str:
        return self.memory_id or f"00000000-0000-4000-8000-{self.version:012d}"


ROWS = (
    # the shared row of `k`, and Ana's newer kept version of it in the shadow
    _Row(NS, "u-1", "k", 10, "shared", memory_id=SHARED_ID),
    _Row(SHADOW, "u-1", "k", 12, "kept", KEPT, memory_id=SHARED_ID),
    # the caller's own labelled row, stored in the shadow alone
    _Row(SHADOW, "u-1", "k2", 11, "own", OWN),
    # another label's rows: alone at their key, and newer beside a target row
    _Row(SHADOW, "u-2", "k3", 13, "other", OTHER),
    _Row(NS, "u-3", "k", 8, "target"),
    _Row(SHADOW, "u-3", "k", 14, "other", OTHER),
    # a target row that carries a removal entry
    _Row(NS, "u-4", "k", 9, "removed", removed=(REMOVED,)),
)
IDS = sorted({("a", r.user_id, "-", r.key) for r in ROWS})
KEYS = sorted({r.key for r in ROWS})

# Ana reads her kept set and the own set; Ben reads the own set alone.
ANA = LabelScope(targets=(NS,), shadows={SHADOW: (KEPT, OWN)})
BEN = LabelScope(targets=(NS,), shadows={SHADOW: (OWN,)})
# The loader could not read the shadow's label sets, or the org's removals.
SETS_UNREAD = LabelScope(targets=(NS,), shadows_unread=True)
REMOVALS_UNREAD = replace(ANA, summary_unread=True, removals_unverified=True)

_SHARED, _KEPT, _OWN = (NS, 10, "shared"), (SHADOW, 12, "kept"), (SHADOW, 11, "own")
_TARGET, _REMOVED = (NS, 8, "target"), (NS, 9, "removed")

# What each scope reads: today's row of each identity and key, and the rows at each key.
CASES = {
    "kept person": (
        ANA,
        {("u-1", "k"): _KEPT, ("u-1", "k2"): _OWN, ("u-3", "k"): _TARGET, ("u-4", "k"): _REMOVED},
        [("k", "u-1", *_SHARED), ("k", "u-1", *_KEPT), ("k", "u-3", *_TARGET)]
        + [("k", "u-4", *_REMOVED), ("k2", "u-1", *_OWN)],
    ),
    "another reader": (
        BEN,
        {("u-1", "k"): _SHARED, ("u-1", "k2"): _OWN, ("u-3", "k"): _TARGET, ("u-4", "k"): _REMOVED},
        [("k", "u-1", *_SHARED), ("k", "u-3", *_TARGET), ("k", "u-4", *_REMOVED)]
        + [("k2", "u-1", *_OWN)],
    ),
    "label sets unread": (
        SETS_UNREAD,
        {("u-1", "k"): _SHARED, ("u-3", "k"): _TARGET, ("u-4", "k"): _REMOVED},
        [("k", "u-1", *_SHARED), ("k", "u-3", *_TARGET), ("k", "u-4", *_REMOVED)],
    ),
    "removals unread": (
        REMOVALS_UNREAD,
        {("u-1", "k"): _KEPT, ("u-1", "k2"): _OWN, ("u-3", "k"): _TARGET},
        [("k", "u-1", *_SHARED), ("k", "u-1", *_KEPT), ("k", "u-3", *_TARGET)]
        + [("k2", "u-1", *_OWN)],
    ),
}

# The rows only some reads let in: the reader's own row of a set it reads on its own rows
# alone (`LabelScope.own_only`), which a read on `loom.memory` lets in, and a version an open
# publication request lets it read (`LabelScope.requested`), which a read of the heads with
# no requested version leaves out.
OWN_ONLY_SET, REQUESTED_SET = 11, 13
READER = "human:ana"
ASKED_SHA = "c" * 64
LIVE_ONLY_ROWS = (
    # a shared row and the reader's newer own row at its identity, and that row alone at a key
    _Row(NS, "u-5", "k", 6, "shared"),
    _Row(SHADOW, "u-5", "k", 15, "own only", OWN_ONLY_SET, actor=READER),
    _Row(SHADOW, "u-5", "k4", 16, "own only", OWN_ONLY_SET, actor=READER),
    # a shared row and a newer requested version at its identity, and one alone at a key
    _Row(NS, "u-6", "k", 7, "shared"),
    _Row(SHADOW, "u-6", "k", 17, "requested", REQUESTED_SET, sha=ASKED_SHA),
    _Row(SHADOW, "u-6", "k4", 18, "requested", REQUESTED_SET, sha=ASKED_SHA),
)
LIVE_ONLY = replace(
    ANA,
    own_only={SHADOW: frozenset({OWN_ONLY_SET})},
    own_actor=READER,
    requested={
        SHADOW: tuple(
            RequestedRow(r.id, REQUESTED_SET, ASKED_SHA, NS)
            for r in LIVE_ONLY_ROWS
            if r.label_set == REQUESTED_SET
        )
    },
)

AUTHORITIES = [
    pytest.param(
        "clickhouse",
        marks=pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
    ),
    "postgres",
]


def _loads(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> None:
    """A loader whose scope of the namespace is `scope`."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(scope, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)


def _insert(r: _Row) -> str:
    """`r` as a `loom.memory` row."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, memory_type, value, version, status, created_at, label_set_id,"
        f" reach_removed, actor, content_sha256) VALUES ('{ORG}', '{r.namespace}', 'a',"
        f" '{r.user_id}', '-', '{r.key}', '{r.id}', 'semantic', '{r.value}', {r.version},"
        f" 'active', '{CREATED:%Y-%m-%d %H:%M:%S}', {r.label_set}, {list(r.removed)!r},"
        f" '{r.actor}', '{r.sha}')"
    )


def _head(r: _Row) -> dict[str, Any]:
    """`r` as the Postgres authority's head, decoded as its reads return it."""
    return projection_row(
        org=ORG,
        namespace=r.namespace,
        agent="a",
        user_id=r.user_id,
        memory_key=r.key,
        memory_id=r.id,
        memory_type="semantic",
        value=r.value,
        version=r.version,
        status="active",
        created_at=CREATED,
        label_set_id=r.label_set,
        reach_removed=list(r.removed),
        actor=r.actor,
        content_sha256=r.sha,
    )


class _Authority:
    """A fake of the Postgres authority's reads of its heads of `loom.memory`: the heads
    at exact identity keys, whatever their label (`heads_by_keys`, which the store judges
    after), and the heads a label scope's condition keeps on `loom.memory`, every live one
    at some keys (`readable_key_heads`) or the first under each name at exact keys
    (`key_heads_by_name`), as `label_scope.admits` keeps a fetched one on that table
    (`test_each_postgres_read_binds_the_condition_for_its_table_in_one_statement` pins
    their statements)."""

    def __init__(self, rows: tuple[_Row, ...]) -> None:
        self.heads = [_head(r) for r in rows]

    def _live(self, org: str, scope: ReadFilters, deleted: bool = False) -> list[dict[str, Any]]:
        return [
            h
            for h in self.heads
            if h["org"] == org
            and (deleted or h["tombstoned_at"] is None)
            and row_in_read_scope(scope, h["user_id"], h["session_id"])
        ]

    async def heads_by_keys(
        self, keys: Any, *, include_tombstoned: bool = False, **_: Any
    ) -> dict[Any, dict[str, Any]]:
        wanted = set(keys)
        return {
            k: h
            for h in self.heads
            if (k := (h["org"], h["namespace"], *key_in_namespace(h))) in wanted
            and (include_tombstoned or h["tombstoned_at"] is None)
        }

    async def key_heads_by_name(
        self, org: str, ids: Any, *, label: LabelScope, scope: ReadFilters
    ) -> dict[Any, dict[str, Any]]:
        wanted = set(ids)
        held = [
            h
            for h in self._live(org, scope, deleted=True)
            if key_in_namespace(h) in wanted and label_scope.admits(h, label, table="loom.memory")
        ]
        # `WILDCARD_KEY_ORDER`: a served head first, then the newest
        held.sort(
            key=lambda h: (
                h["tombstoned_at"] is None and h["status"] in SERVED_STATUSES,
                h["version"],
            ),
            reverse=True,
        )
        out: dict[Any, dict[str, Any]] = {}
        for h in held:
            out.setdefault((h["namespace"], key_in_namespace(h)), h)
        return out

    async def readable_key_heads(
        self, org: str, keys: Any, *, label: LabelScope, scope: ReadFilters
    ) -> list[dict[str, Any]]:
        return [
            h
            for h in self._live(org, scope)
            if h["memory_key"] in keys and label_scope.admits(h, label, table="loom.memory")
        ]


def _fakes(monkeypatch: pytest.MonkeyPatch, rows: tuple[_Row, ...]) -> None:
    """The authority's reads of its heads answer over `rows` (`_Authority`)."""
    heads = _Authority(rows)
    for read in ("heads_by_keys", "key_heads_by_name", "readable_key_heads"):
        monkeypatch.setattr(pg_memory, read, getattr(heads, read))


def _served(by_name: past_time.ByName[Any]) -> Any:
    """Of a key's rows or heads under each name, the one a read by key serves
    (`served_head`, as `app.past_time.rows_today` picks today's row)."""
    heads = {
        name: past_time.Head(
            int(r.version), r.tombstoned_at, r.expires_at, r.created_at, str(r.status)
        )
        for name, r in by_name.items()
    }
    picked = served_head(heads, NOW)
    assert picked is not None
    return by_name[picked[0]]


async def _answers(
    authority: str, rows: tuple[_Row, ...], monkeypatch: pytest.MonkeyPatch
) -> tuple[
    dict[tuple[str, str], tuple[str, int, str]],
    list[tuple[Any, ...]],
    list[tuple[str, dict[str, Any]]],
]:
    """Today's rows of `IDS` and the rows at `KEYS` under `authority`, holding `rows`,
    each as (namespace, version, value), and the ClickHouse statements the two reads sent,
    each with its parameters. Under Postgres a ClickHouse statement fails the test (a
    strict `RecordingCH`)."""
    ch: Any
    if authority == "clickhouse":
        monkeypatch.setattr(pg, "enabled", lambda: False)
        ch = RecordedCH(ddl("memory"), *map(_insert, rows))
    else:
        monkeypatch.setattr(pg, "enabled", lambda: True)
        _fakes(monkeypatch, rows)
        ch = RecordingCH()
    today = await past_time.rows_today(ORG, NS, IDS, scope=WHOLE_NAMESPACE, ch=ch)
    kinds = await reads.kind_heads(ORG, NS, KEYS, scope=WHOLE_NAMESPACE, ch=ch)
    if authority == "clickhouse":
        sent = [(sql, params) for sql, params, _ in ch.answers]
    else:
        sent = [(c.sql, c.params) for c in ch.calls]
    picked = {k: _served(by_name) for k, by_name in today.items()}
    return (
        {(k[1], k[3]): (r.namespace, int(r.version), r.value) for k, r in picked.items()},
        sorted((h.memory_key, h.user_id, h.namespace, h.version, h.text) for h in kinds),
        sent,
    )


@pytest.mark.parametrize("authority", AUTHORITIES)
@pytest.mark.parametrize("case", sorted(CASES))
async def test_both_reads_serve_the_rows_the_scope_reads_under_either_authority(
    monkeypatch: pytest.MonkeyPatch, authority: str, case: str
) -> None:
    """The caller's own labelled row in the shadow is served; a row of a label set it does
    not read is not, alone at its key or newer beside a target row it reads; Ana is served
    her kept version as today's row of its key and both versions at the key, and another
    reader the shared one alone. Label state that could not be read serves fewer rows: no
    shadow row when the sets went unread, no row that carries a removal when the removals
    did. Each ClickHouse read is one statement; under Postgres neither sends one to
    ClickHouse. The Postgres fake answers by the scope whatever a read's statement holds,
    so a statement that reads the namespace alone is caught by
    `test_each_postgres_read_binds_the_condition_for_its_table_in_one_statement`."""
    scope, today, kinds = CASES[case]
    _loads(monkeypatch, scope)
    got_today, got_kinds, sent = await _answers(authority, ROWS, monkeypatch)
    assert (got_today, got_kinds, len(sent)) == (
        today,
        kinds,
        2 if authority == "clickhouse" else 0,
    )


@pytest.mark.parametrize("authority", AUTHORITIES)
async def test_a_hidden_row_changes_neither_answer_nor_the_statements_sent(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """Ben reads neither Ana's kept version nor the other label's rows: both reads answer
    him the same whether those rows are stored or not, and on ClickHouse send him the same
    statements. The Postgres reads' statements are their text alone, which no row changes
    (`test_each_postgres_read_binds_the_condition_for_its_table_in_one_statement`)."""
    _loads(monkeypatch, BEN)
    hidden = {KEPT, OTHER}
    shown = tuple(r for r in ROWS if r.label_set not in hidden)
    assert len(shown) < len(ROWS)
    assert await _answers(authority, ROWS, monkeypatch) == await _answers(
        authority, shown, monkeypatch
    )


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_label_state_that_cannot_be_read_refuses_both_reads_before_any_statement(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """A loader that cannot read the label state refuses: neither read serves a row of the
    namespace without its condition, nor sends a statement."""

    async def unread(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        raise LabelStateUnavailable()

    async def no_statement(*_: Any, **__: Any) -> Any:
        raise AssertionError("a statement was sent")

    monkeypatch.setattr(label_scope, "_loader", unread)
    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(pg, "fetch", no_statement)
    ch: Any = RecordingCH()  # strict: a statement fails the test
    with pytest.raises(LabelStateUnavailable):
        await past_time.rows_today(ORG, NS, IDS, scope=WHOLE_NAMESPACE, ch=ch)
    with pytest.raises(LabelStateUnavailable):
        await reads.kind_heads(ORG, NS, KEYS, scope=WHOLE_NAMESPACE, ch=ch)
    assert ch.calls == []


async def _today_and_heads(
    authority: str, rows: tuple[_Row, ...], monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[tuple[str, str], tuple[str, int, str]], dict[tuple[str, str], int]]:
    """Today's row of each identity and key of `rows` under `authority`, as (namespace,
    version, value), and the version of the head the past-time check judges each by
    (`bounds_and_heads`). The history is ClickHouse's under either authority and holds
    nothing here, so the Postgres case sends no ClickHouse statement."""
    ids = sorted({("a", r.user_id, "-", r.key) for r in rows})
    ch: Any = RecordingCH()  # strict: a statement fails the test
    if authority == "clickhouse":
        monkeypatch.setattr(pg, "enabled", lambda: False)
        tables = ("memory", "memory_versions", "namespaces", "org_retention")
        ch = RecordedCH(*map(ddl, tables), *map(_insert, rows))
    else:

        async def no_history(*_: Any, **__: Any) -> dict[Any, Any]:
            return {}

        monkeypatch.setattr(pg, "enabled", lambda: True)
        _fakes(monkeypatch, rows)
        monkeypatch.setattr(past_time, "_bounds", no_history)
    today = await past_time.rows_today(ORG, NS, ids, scope=WHOLE_NAMESPACE, ch=ch)
    _, judged, _ = await past_time.bounds_and_heads(ORG, NS, ids, 100, scope=WHOLE_NAMESPACE, ch=ch)
    picked = {k: _served(by_name) for k, by_name in today.items()}
    return (
        {(k[1], k[3]): (r.namespace, int(r.version), r.value) for k, r in picked.items()},
        {(k[1], k[3]): _served(by_name).version for k, by_name in judged.items()},
    )


@pytest.mark.parametrize("authority", AUTHORITIES)
async def test_the_past_time_head_check_judges_a_key_by_the_row_today_s_read_serves(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """The reader holds its own row of a set it reads on its own rows alone, and a version
    an open publication request lets it read, each newer than a shared row at its identity
    and alone at another key. Today's row of a key and the head the past-time check judges
    a key by both read the reader's own rows and no requested version, as their ClickHouse
    statements do: each is the reader's newer own row where it holds one and the shared row
    where the newer one is a requested version, and a key holding only a requested version
    has neither. `run.reliance` reports a version from the head and serves its text from
    today's row, so a head today's row lacks leaves the reply a version with no text."""
    _loads(monkeypatch, LIVE_ONLY)
    today = {
        ("u-5", "k"): (SHADOW, 15, "own only"),
        ("u-5", "k4"): (SHADOW, 16, "own only"),
        ("u-6", "k"): (NS, 7, "shared"),
    }
    assert await _today_and_heads(authority, LIVE_ONLY_ROWS, monkeypatch) == (
        today,
        {key: version for key, (_, version, _) in today.items()},
    )


async def test_each_postgres_read_binds_the_condition_for_its_table_in_one_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each Postgres read of the heads under a label scope sends one statement holding the
    scope's condition as `pg_namespaces_with_key` renders it on `loom.memory`, as the
    ClickHouse statements of the head check and of a kind's rows render theirs: the head
    check's heads under each name (`key_heads_by_name`), the first live head of each key
    (`served_key_heads`) and the rows at a kind's keys (`readable_key_heads`). The
    condition ANDs the names alone (`pg_key`), the target's and the readable shadow's, at
    the top level beside the label condition (`pg_namespaces`), so each key is an index
    lookup per name. Every value is bound, and no namespace term of the read's own leaves
    out the shadow rows the condition reads. The scope reads a set on the reader's own rows
    alone, so the render differs by table: each statement tests the writer
    (`row->>'actor'`), and a read that renders with no table fails here. The head check's
    read keeps a deleted head, as the ClickHouse heads leg does, and the others leave one
    out. A read of the namespace alone fails on the first assertion."""
    sent: list[tuple[str, list[Any]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, list(args)))
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    label = label_scope.without_requested(LIVE_ONLY)
    own = ReadFilters(scope="own_user", user_id="u-5", session_id=None)
    key = ("a", "u-5", "-", "k")
    by_key: list[Any] = [ORG, *([p] for p in key)]
    await pg_memory.key_heads_by_name(ORG, [key], label=label, scope=own)
    await pg_memory.served_key_heads(ORG, [key], label=label, scope=own)
    await pg_memory.readable_key_heads(ORG, ["k"], label=label, scope=own)
    # the values bound ahead of the condition, and whether a deleted head is read
    expected = ((by_key, True), (by_key, False), ([ORG, ["k"]], False))
    for (sql, args), (start, deleted) in zip(sent, expected, strict=True):
        assert ("AND row->>'tombstoned_at' IS NULL" not in sql) == deleted
        bound, again, swapped = list(start), list(start), list(start)
        bind = label_scope.binder(bound)
        condition = label_scope.pg_namespaces_with_key(label, bind, table="loom.memory")
        assert f"org = $1 AND {condition}" in sql and [NS, SHADOW] in args
        assert "row->>'actor'" in sql
        assert label_scope.pg_namespaces_with_key(label, label_scope.binder(swapped)) != condition
        where = label_scope.pg_namespaces(label, label_scope.binder(again), table="loom.memory")
        names = label_scope.pg_key(label, label_scope.binder(again), table="loom.memory")
        assert condition == f"({names} AND {where})" and again == bound
        rest = sql.replace(condition, "")
        assert not re.search(r"\bnamespace\s*=\s*(?:\$|ANY)", rest)
        assert args == [*bound, "u-5"]
        assert {int(n) for n in re.findall(r"\$(\d+)", sql)} == set(range(1, len(args) + 1))
    assert len(sent) == 3
