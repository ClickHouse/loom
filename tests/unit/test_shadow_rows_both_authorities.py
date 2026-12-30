"""Today's row of a key (`past_time.rows_today`), the rows at a kind's keys
(`reads.kind_heads`) and the head the past-time check judges a key by
(`past_time.bounds_and_heads`) are read in every name the request's label scope reads, a
target's derived shadow among them, and each row is judged by that scope: the same rows
under the ClickHouse statements and under the Postgres memory authority's reads of its
heads (`pg_memory.first_live_heads`, `pg_memory.readable_key_heads`,
`pg_memory.served_key_heads`).

A labelled row is stored in its target's derived shadow (`naming.shadow_of`), and a
person's kept version there shares the identity and memory id of the shared row in the
target. Each case runs one set of rows through both authorities and expects one answer of
both: the ClickHouse statements on clickhouse-local (skipped without the binary), and the
Postgres reads over the authority's heads as their statements answer (`_Authority`), whose
statements `test_each_postgres_read_binds_the_condition_in_one_statement` pins.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

import pytest

from server.auth.namespace_labels import LabelStateUnavailable
from server.core import label_scope, pg
from server.core.label_scope import LabelScope, RequestedRow
from server.core.naming import shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, row_in_read_scope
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

# The rows a read of the live heads lets in and a read that names no table does not: the
# reader's own row of a set it reads on its own rows alone (`LabelScope.own_only`), and a
# version an open publication request lets it read (`LabelScope.requested`).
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
    """The Postgres authority's heads of `loom.memory`, as its reads of them under a label
    scope answer (`first_live_heads`, `readable_key_heads`, `served_key_heads`): their
    statements render the condition on no table for the first two and on the table its
    caller names for the third (`label_scope.pg_namespaces`), which keeps a row as
    `label_scope.admits` keeps a fetched one on that table. Each read is one statement,
    counted."""

    def __init__(self, rows: tuple[_Row, ...]) -> None:
        self.heads = [_head(r) for r in rows]
        self.statements = 0

    def _live(self, org: str, scope: ReadFilters, deleted: bool = False) -> list[dict[str, Any]]:
        self.statements += 1
        return [
            h
            for h in self.heads
            if h["org"] == org
            and (deleted or h["tombstoned_at"] is None)
            and row_in_read_scope(scope, h["user_id"], h["session_id"])
        ]

    def _first(
        self, org: str, ids: Any, label: LabelScope, scope: ReadFilters, deleted: bool, table: str
    ) -> dict[Any, dict[str, Any]]:
        wanted = set(ids)
        held = [
            h
            for h in self._live(org, scope, deleted)
            if key_in_namespace(h) in wanted and label_scope.admits(h, label, table=table)
        ]
        # `WILDCARD_KEY_ORDER`: a served head first, then the newest
        held.sort(
            key=lambda h: (
                h["tombstoned_at"] is None,
                h["status"] in SERVED_STATUSES,
                h["version"],
            ),
            reverse=True,
        )
        out: dict[Any, dict[str, Any]] = {}
        for h in held:
            out.setdefault(key_in_namespace(h), h)
        return out

    async def first_live_heads(
        self, org: str, ids: Any, *, label: LabelScope, scope: ReadFilters
    ) -> dict[Any, dict[str, Any]]:
        return self._first(org, ids, label, scope, deleted=False, table="")

    async def served_key_heads(
        self,
        org: str,
        ids: Any,
        *,
        label: LabelScope,
        scope: ReadFilters,
        include_tombstoned: bool,
        table: str,
        include_expired: bool = True,
    ) -> dict[Any, dict[str, Any]]:
        assert include_expired  # no head here expires
        return self._first(org, ids, label, scope, deleted=include_tombstoned, table=table)

    async def readable_key_heads(
        self, org: str, keys: Any, *, label: LabelScope, scope: ReadFilters
    ) -> list[dict[str, Any]]:
        return [
            h
            for h in self._live(org, scope)
            if h["memory_key"] in keys and label_scope.admits(h, label)
        ]


async def _answers(
    authority: str, rows: tuple[_Row, ...], monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[tuple[str, str], tuple[str, int, str]], list[tuple[Any, ...]], int]:
    """Today's rows of `IDS` and the rows at `KEYS` under `authority`, holding `rows`,
    each as (namespace, version, value), and the statements the two reads sent."""
    ch: Any = None
    heads = _Authority(rows)
    if authority == "clickhouse":
        monkeypatch.setattr(pg, "enabled", lambda: False)
        ch = RecordedCH(ddl("memory"), *map(_insert, rows))
    else:
        monkeypatch.setattr(pg, "enabled", lambda: True)
        for read in ("first_live_heads", "readable_key_heads"):
            monkeypatch.setattr(pg_memory, read, getattr(heads, read))
    today = await past_time.rows_today(ORG, NS, IDS, scope=WHOLE_NAMESPACE, ch=ch)
    kinds = await reads.kind_heads(ORG, NS, KEYS, scope=WHOLE_NAMESPACE, ch=ch)
    sent = heads.statements if ch is None else len(ch.answers)
    return (
        {(k[1], k[3]): (r.namespace, int(r.version), r.value) for k, r in today.items()},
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
    did. A Postgres read of the namespace alone leaves out every shadow row and fails on
    each case but `label sets unread`."""
    scope, today, kinds = CASES[case]
    _loads(monkeypatch, scope)
    assert await _answers(authority, ROWS, monkeypatch) == (today, kinds, 2)


@pytest.mark.parametrize("authority", AUTHORITIES)
async def test_a_hidden_row_changes_neither_answer_nor_the_statements_sent(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """Ben reads neither Ana's kept version nor the other label's rows: both reads answer
    him and send him the same statements whether those rows are stored or not."""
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


async def test_each_postgres_read_binds_the_condition_in_one_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each Postgres read sends one statement: the scope's condition as `pg_namespaces`
    renders it with no table, as the ClickHouse statement's names no table, and beside it
    at the top level the names alone (`pg_key`), the target's and the readable shadow's,
    which bound each key to an index lookup per name; every value bound, and no namespace
    term of its own, which would leave out the shadow rows the condition reads. A read of
    the namespace alone fails on the first assertion."""
    sent: list[tuple[str, list[Any]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, list(args)))
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    own = ReadFilters(scope="own_user", user_id="u-1", session_id=None)
    key = ("a", "u-1", "-", "k")
    await pg_memory.first_live_heads(ORG, [key], label=ANA, scope=own)
    await pg_memory.readable_key_heads(ORG, ["k"], label=ANA, scope=own)
    for (sql, args), bound in zip(sent, (["o", *([p] for p in key)], ["o", ["k"]]), strict=True):
        where = label_scope.pg_namespaces(ANA, label_scope.binder(bound))
        names = label_scope.pg_key(ANA, label_scope.binder(bound))
        assert f"org = $1 AND {names} AND {where}" in sql and [NS, SHADOW] in args
        rest = sql.replace(where, "").replace(names, "")
        assert not re.search(r"\bnamespace\s*=\s*(?:\$|ANY)", rest)
        assert args == [*bound, "u-1"]
        assert {int(n) for n in re.findall(r"\$(\d+)", sql)} == set(range(1, len(args) + 1))
    assert len(sent) == 2


async def _today_and_heads(
    authority: str, rows: tuple[_Row, ...], monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[tuple[str, str], tuple[str, int, str]], dict[tuple[str, str], int]]:
    """Today's row of each identity and key of `rows` under `authority`, as (namespace,
    version, value), and the version of the head the past-time check judges each by
    (`bounds_and_heads`). The history is ClickHouse's under either authority and holds
    nothing here, so the Postgres case reads no ClickHouse statement."""
    ids = sorted({("a", r.user_id, "-", r.key) for r in rows})
    ch: Any = RecordingCH()  # strict: a statement fails the test
    if authority == "clickhouse":
        monkeypatch.setattr(pg, "enabled", lambda: False)
        tables = ("memory", "memory_versions", "namespaces", "org_retention")
        ch = RecordedCH(*map(ddl, tables), *map(_insert, rows))
    else:
        heads = _Authority(rows)

        async def no_history(*_: Any, **__: Any) -> dict[Any, Any]:
            return {}

        monkeypatch.setattr(pg, "enabled", lambda: True)
        for read in ("first_live_heads", "served_key_heads"):
            monkeypatch.setattr(pg_memory, read, getattr(heads, read))
        monkeypatch.setattr(past_time, "_bounds", no_history)
    today = await past_time.rows_today(ORG, NS, ids, scope=WHOLE_NAMESPACE, ch=ch)
    _, judged, _ = await past_time.bounds_and_heads(ORG, NS, ids, 100, scope=WHOLE_NAMESPACE, ch=ch)
    return (
        {(k[1], k[3]): (r.namespace, int(r.version), r.value) for k, r in today.items()},
        {(k[1], k[3]): h.version for k, h in judged.items()},
    )


@pytest.mark.parametrize("authority", AUTHORITIES)
async def test_the_past_time_head_check_judges_a_key_by_the_row_today_s_read_serves(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """The reader holds its own row of a set it reads on its own rows alone, and a version
    an open publication request lets it read, each newer than a shared row at its identity
    and alone at another key. Neither today's row of a key nor the head the past-time check
    judges a key by reads either, as their ClickHouse statements, which name no table, do
    not: today's row and the head are the shared one, and a key holding no other row has
    neither. `run.reliance` reports a version from the head and serves its text from
    today's row, so a head today's row lacks leaves the reply a version with no text. A
    Postgres head read on `loom.memory`'s rules judges by the newer row and fails here."""
    _loads(monkeypatch, LIVE_ONLY)
    shared = {("u-5", "k"): (NS, 6, "shared"), ("u-6", "k"): (NS, 7, "shared")}
    assert await _today_and_heads(authority, LIVE_ONLY_ROWS, monkeypatch) == (
        shared,
        {key: version for key, (_, version, _) in shared.items()},
    )


async def test_the_postgres_head_check_binds_the_condition_with_no_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Postgres head read of the past-time check sends one statement whose condition is
    the one `pg_namespaces` renders with no table, the names alone beside it, as the
    ClickHouse heads leg renders its condition. Under a scope with an own-only set and a
    requested version that differs from the condition on `loom.memory`, which a read on
    that table's rules sends."""
    sent: list[tuple[str, list[Any]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, list(args)))
        return []

    _loads(monkeypatch, LIVE_ONLY)
    monkeypatch.setattr(pg, "fetch", fetch)
    key = ("a", "u-5", "-", "k")
    assert await past_time._authority_heads(ORG, NS, [key], WHOLE_NAMESPACE) == {}
    ((sql, args),) = sent
    bound: list[Any] = [ORG, *([p] for p in key)]
    where = label_scope.pg_namespaces(LIVE_ONLY, label_scope.binder(bound))
    names = label_scope.pg_key(LIVE_ONLY, label_scope.binder(bound))
    assert f"c.org = $1 AND {names} AND {where}" in sql and args == bound
    on_heads = label_scope.pg_namespaces(
        LIVE_ONLY, label_scope.binder([ORG, *([p] for p in key)]), table="loom.memory"
    )
    assert on_heads != where
