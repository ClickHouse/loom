"""Nothing `namespace.snapshot` counts follows a row its caller is not served: a memory head
of another label set in the derived shadow, a head of the namespace that carries a removal
the caller does not hold, another person's kept head, or an audit row whose label the
caller's scope does not admit. Every statement of the op either reads under the caller's
label condition or counts in none of the request's figures, or the request holds them back:

- under the Postgres memory authority each page of heads takes the condition in its
  statement (`pg_memory.live_heads_in` with `label`), so the number of pages, which
  `Server-Timing` and the ledger row count, follows the heads the snapshot serves;
- under ClickHouse the scan reads the names whole and applies the condition after the
  merge, so the request holds its store figures back by its scope, decided before the scan
  (`request_work.withhold_store_parts_under`), and under the plain filter in an org that
  may hold a labelled row;
- the count of the shadow's kept heads, which the answer reports whoever may read them,
  reads every head of the shadow, and runs apart from the request under either authority
  (`ch.uncounted_in_request`);
- the audit tail's reads and its label filter run as private work
  (`audit_pages.filled`).

A defect these fail on: a Postgres snapshot that pages each name's heads whatever its caller
reads and judges them after, so a hidden head adds a page statement; a page statement that
drops the condition; a kept count counted in the request's figures; a ClickHouse snapshot
whose rows and bytes read reach `Server-Timing` and the ledger row under a scope that can
leave a row out, or under the plain filter in an org that may hold a labelled row; one that
holds them back in an org that holds none; and an audit tail that counts a read past a row
it leaves out.
"""

from __future__ import annotations

import dataclasses
import functools
import inspect
import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.core.ch as ch_mod
from server.core import label_scope, per_item_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.core.ttl_cache import clear_all
from server.insights.store.audit import AuditRow
from server.memory.app import labels, snapshot_rows
from server.memory.domain.head_row import TYPED_HEAD_FIELDS
from server.memory.store import pg_memory
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.memory_rows import CONTENT_KEY, projection_row, sealed

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
ME = "human:ana"
# The heads one page statement answers at most.
PAGE: int = inspect.signature(pg_memory.live_heads_in).parameters["limit"].default
OTHER = "finance#0:default_label"
# The label set of the shadow that holds another person's kept entry.
KEPT_SET = 3

# The scopes a reader of NS may hold: its shadow's label set 1, or the namespace's rows less
# those that carry the removal OTHER, which the reader does not hold; and the plain filter.
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
LEAVES_REMOVED_OUT = LabelScope(targets=(NS,), unheld={NS: (OTHER,)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))
SCOPES = {"reads a set": READS_A_SET, "leaves removed rows out": LEAVES_REMOVED_OUT}

# A stored head: its namespace, its key, its label set and its removal entries.
Head = tuple[str, str, int, tuple[str, ...]]

# A full page of the namespace's heads and of the shadow's heads of set 1, so one hidden head
# more under either name would take a page statement more if the pages read it.
SERVED: list[Head] = [
    *((NS, f"k{i:04d}", 0, ()) for i in range(PAGE)),
    *((SHADOW, f"s{i:04d}", 1, ()) for i in range(PAGE)),
]
HIDDEN: dict[str, Head] = {
    "reads a set": (SHADOW, "s-other-set", 2, ()),
    "leaves removed rows out": (NS, "k-removed", 0, (OTHER,)),
    "plain": (SHADOW, "s-other-set", 2, ()),
}
# Another person's kept head, which no scope here reads and the kept count counts.
KEPT: Head = (SHADOW, "s-kept-by-bo", KEPT_SET, ())
EPOCH = datetime(2026, 1, 1)


@functools.cache
def _head(head: Head) -> dict[str, Any]:
    """The `loom.memory` row of `head`, as the snapshot reads it."""
    namespace, key, set_id, removed = head
    entries = [label_scope.kept_entry("bo")] if set_id == KEPT_SET else ["ops#5"] if set_id else []
    return projection_row(
        org=ORG,
        namespace=namespace,
        memory_key=key,
        memory_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{namespace}/{key}")),
        value=f"value of {key}",
        actor=ME,
        label_set_id=set_id,
        input_namespaces=entries,
        reach_removed=list(removed),
        # The served heads in key order, oldest first; a hidden one before them.
        created_at=EPOCH + timedelta(seconds=int(key[1:]) if key[1:].isdigit() else -1),
    )


@functools.cache
def _record(head: Head) -> dict[str, Any]:
    """`head` as a page statement returns it (`pg_memory.HEAD_COLUMNS` and the usage
    counters, of which it has none)."""
    row = _head(head)
    typed = {col: row[col] for col in TYPED_HEAD_FIELDS}
    stored = {"row": sealed(pg_memory.encode_row(row)), "content_key": CONTENT_KEY}
    return (
        typed | stored | dict.fromkeys(("folded_evidence", "folded_recall", "folded_recalled_at"))
    )


def _order(row: dict[str, Any]) -> tuple[str, str, str, str]:
    return (row["agent"], row["user_id"], row["session_id"], row["memory_key"])


def _kept_heads(heads: list[Head]) -> int:
    """The shadow's heads that hold a person's kept entry, whoever may read them."""
    return sum(
        1 for h in heads if h[0] == SHADOW and label_scope.holds_kept(_head(h)["input_namespaces"])
    )


class WorldPG:
    """Postgres holding `heads` in `loom.memory_current`, read as the snapshot's statements
    read it. A page statement answers the live heads of the namespace it binds in key order,
    after the key it binds, at most its limit, less those its label condition leaves out:
    the condition, where the statement carries one, is the one `label_scope.pg_namespaces`
    renders of the request's scope, `scope`, which `label_scope.admits` judges as Postgres
    would. The kept count answers the shadow's kept heads, and the grants read none. Each
    statement counts as a pooled one."""

    def __init__(self, heads: list[Head], scope: LabelScope) -> None:
        self.heads = heads
        self.scope = scope

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        request_work.note_pg_statement(1.0)
        assert "FROM loom.memory_current" in sql, sql
        org, namespace, limit = args[:3]
        bound = 3
        after: tuple[str, ...] | None = None
        if "(agent, user_id, session_id, memory_key) >" in sql:
            after, bound = tuple(args[3:7]), 7
        judged = len(args) > bound
        if judged:
            probe = list(args[:bound])
            condition = label_scope.pg_namespaces(
                self.scope, label_scope.binder(probe), table="loom.memory"
            )
            assert condition in sql and probe == list(args), sql
        assert org == ORG
        found = sorted(
            (
                h
                for h in self.heads
                if h[0] == namespace
                and (not judged or label_scope.admits(_head(h), self.scope, table="loom.memory"))
            ),
            key=lambda h: _order(_head(h)),
        )
        page = [h for h in found if after is None or _order(_head(h)) > after][:limit]
        return [_record(h) for h in page]

    async def fetchval(self, sql: str, *args: Any) -> int:
        request_work.note_pg_statement(1.0)
        assert "count(*)" in sql and args[1] == SHADOW, sql
        return _kept_heads(self.heads)

    async def fetch_rows(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        request_work.note_pg_statement(1.0)
        assert "FROM loom.namespace_grants" in sql, sql
        return []


def _bound(value: Any) -> Iterator[str]:
    """Every text a statement parameter binds, inside lists and tuples too."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list | tuple | set | frozenset):
        for v in value:
            yield from _bound(v)


class WorldCH:
    """A ClickHouse client over `heads` that reads `loom.memory` as a scan by the namespace
    names does: each statement reads every head whose namespace it binds, whatever the label
    condition then keeps, and answers none but the kept count. Any other statement reads no
    row. Each statement's summary is folded into the request as the client folds it."""

    def __init__(self, heads: list[Head]) -> None:
        self.heads = heads

    def _read(self, sql: str, params: dict[str, Any] | None) -> None:
        names = {t for v in (params or {}).values() for t in _bound(v)}
        n = sum(1 for h in self.heads if h[0] in names) if "loom.memory " in sql else 0
        request_work.note_ch_summary(
            {"read_rows": n, "read_bytes": 100 * n, "elapsed_ns": 1_000_000 * (n + 1)}
        )

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self._read(sql, params)
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self._read(sql, params)
        return {"n": _kept_heads(self.heads)} if "count() AS n" in sql else None

    async def insert(self, table: str, rows: Any, **_: Any) -> None:
        request_work.note_ch_summary({"written_rows": len(rows), "elapsed_ns": 1_000_000})


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope of NS is the one given, on the targets asked; every
    build restores labels."""
    monkeypatch.setattr(labels, "derivation_gated", AsyncMock(return_value=True))

    def install(found: LabelScope) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(found, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)

    return install


def _labels(monkeypatch: pytest.MonkeyPatch, possible: bool) -> None:
    """Whether the org may hold a labelled row, as `label_scope.may_hold_labelled_rows`
    answers it."""

    async def labels_possible(org: str) -> bool:
        return possible

    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them, under the bulk
    default of a snapshot: its caller's own per-item rows, counted."""
    scope = PerItemScope(Items.NONE, Rows.OWN, own_actor=ME, counts=True)
    with request_work.http_owner({}), per_item_scope.bound(scope):
        yield request_work.begin()


# What a snapshot read answers and reports: the keys of its rows and of its per-item rows,
# the kept rows it leaves out, its `Server-Timing` and its ledger row's work columns.
Seen = tuple[list[str], list[str], int, str, dict[str, str]]


async def _read(ch: Any) -> Seen:
    clear_all()
    with _request() as work:
        read = await snapshot_rows.read_namespace(ch, org=ORG, namespace=NS)
        header = server_timing_header(1, narrowed=False)
    return (
        [r["memory_key"] for r in read.rows],
        [r["memory_key"] for r, _ in read.labelled],
        read.kept_left_out,
        header,
        request_work_columns(work),
    )


def _world(
    authority: str, heads: list[Head], scope: LabelScope, monkeypatch: pytest.MonkeyPatch
) -> WorldCH:
    """Install the stores of `authority` over `heads`: the ClickHouse client every
    statement of the other authority reads through too."""
    ch = WorldCH(heads)
    monkeypatch.setattr(ch_mod, "_ch", ch)
    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    if authority == "postgres":
        world = WorldPG(heads, dataclasses.replace(scope, targets=(NS,)))
        monkeypatch.setattr(pg, "fetch", world.fetch)
        monkeypatch.setattr(pg, "fetchval", world.fetchval)
        monkeypatch.setattr(pg, "fetch_rows", world.fetch_rows)
    return ch


AUTHORITIES = ["postgres", "clickhouse"]


@pytest.mark.parametrize("scope", sorted(SCOPES))
async def test_a_hidden_head_changes_nothing_a_postgres_snapshot_answers_or_counts(
    scope: str, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    scope_of(SCOPES[scope])
    _labels(monkeypatch, True)
    alone = await _read(_world("postgres", SERVED, SCOPES[scope], monkeypatch))
    hidden = [*SERVED, HIDDEN[scope]]
    assert alone == await _read(_world("postgres", hidden, SCOPES[scope], monkeypatch))
    rows, _labelled, _kept, header, columns = alone
    names = 2 if scope == "reads a set" else 1
    assert len(rows) == names * PAGE and HIDDEN[scope][1] not in rows
    # Two page statements for each name read, its full page and the empty one after it; the
    # kept count runs apart. The request keeps its figures in an org that may hold a
    # labelled row, since none of them follows a head it is not served.
    statements = 2 * names
    assert f'pg;dur={statements:.1f};desc="{statements} statements"' in header, header
    assert columns["out_pg_statements"] == str(statements), columns


@pytest.mark.parametrize("scope", sorted(SCOPES))
async def test_a_hidden_head_changes_nothing_a_clickhouse_snapshot_reports(
    scope: str, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    scope_of(SCOPES[scope])
    _labels(monkeypatch, True)
    alone = await _read(_world("clickhouse", SERVED, SCOPES[scope], monkeypatch))
    hidden = [*SERVED, HIDDEN[scope]]
    assert alone == await _read(_world("clickhouse", hidden, SCOPES[scope], monkeypatch))
    header, columns = alone[3:]
    assert "ch;dur=" not in header and "out_ch_statements" not in columns, (header, columns)


@pytest.mark.parametrize("authority", AUTHORITIES)
@pytest.mark.parametrize("scope", sorted(SCOPES))
async def test_a_kept_head_the_caller_is_not_served_is_counted_and_moves_no_figure(
    authority: str,
    scope: str,
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The answer counts another person's kept head in `kept_left_out` whoever may read it,
    by design; nothing else moves. The count reads every head of the shadow, so a count
    counted in the request's figures, or a kept head read by the pages, fails here."""
    scope_of(SCOPES[scope])
    _labels(monkeypatch, True)
    alone = await _read(_world(authority, SERVED, SCOPES[scope], monkeypatch))
    beside = await _read(_world(authority, [*SERVED, KEPT], SCOPES[scope], monkeypatch))
    assert (alone[2], beside[2]) == (0, 1)
    assert (*alone[:2], *alone[3:]) == (*beside[:2], *beside[3:])


@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_clickhouse_snapshot_under_the_plain_filter_holds_its_figures_where_labels_may_be(
    possible: bool, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the plain filter the scan reads the namespace by its name, and the granule that
    holds its last rows holds its shadow's first rows once their parts merge: in an org that
    may hold a labelled row the request holds its figures back. An org that holds none holds
    no shadow row, and the request keeps them."""
    scope_of(PLAIN)
    _labels(monkeypatch, possible)
    heads = [*SERVED, HIDDEN["plain"]] if possible else [h for h in SERVED if h[0] == NS]
    _rows, _labelled, _kept, header, columns = await _read(
        _world("clickhouse", heads, PLAIN, monkeypatch)
    )
    if possible:
        assert "ch;dur=" not in header and "out_ch_statements" not in columns, columns
    else:
        assert "ch;dur=" in header and int(columns["out_ch_statements"]) > 0, columns


# The audit rows of NS, newest first in the log: three the caller is served, and two newer
# ones whose label, of a set of the shadow no scope here reads, the caller is not.
T0 = datetime(2030, 1, 1, tzinfo=UTC)


def _audit_row(n: int, *, hidden: bool) -> AuditRow:
    subject: dict[str, Any] = {"memory_key": f"k{n}"}
    if hidden:
        label = {"namespace": SHADOW, "input_namespaces": ["r1#0"], "label_set_id": 7}
        subject["row_labels"] = [{**label, "reach_removed": []}]
    return AuditRow(
        ts=T0 + timedelta(seconds=n),
        event_type="memory.set",
        org=ORG,
        namespace=NS,
        actor=ME,
        subject=json.dumps(subject, sort_keys=True),
        request_id=f"{'hidden' if hidden else 'shown'}-{n:04d}",
    )


TAIL = [_audit_row(n, hidden=False) for n in (3, 2, 1)]
HIDDEN_TAIL = [_audit_row(n, hidden=True) for n in (5, 4)]


def _audit_log(monkeypatch: pytest.MonkeyPatch, rows: list[AuditRow]) -> None:
    """`audit_repo.list_page` over `rows`, newest first, by the keyset and the limit: each
    read a statement of 100 bytes a row."""
    from server.insights.app import audit as audit_handler

    log = sorted(rows, key=lambda r: (r.ts, r.request_id), reverse=True)

    async def list_page(
        org: str,
        *,
        limit: int,
        before: tuple[datetime, str] | None = None,
        write: tuple[datetime, str] | None = None,
        **_: Any,
    ) -> list[AuditRow]:
        found = [
            r
            for r in log
            if (before is None or (r.ts, r.request_id) < before)
            and (write is None or (r.ts, r.request_id) == write)
        ][:limit]
        n = len(found)
        request_work.note_ch_summary({"read_rows": n, "read_bytes": 100 * n, "elapsed_ns": 1})
        return found

    monkeypatch.setattr(audit_handler.audit_repo, "list_page", list_page)


async def _op(ch: WorldCH, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, str, dict[str, str]]:
    """`namespace.snapshot` of NS with an audit tail of two rows, read through `ch`: its
    answer, its `Server-Timing` and its ledger row's work columns."""
    import server.identity.app.namespace as registry
    import server.identity.app.namespace_snapshot as handler
    import server.memory.app.namespace_types as types
    from server.identity.api.models import NamespaceSnapshotInput

    monkeypatch.setattr(handler, "get_client", lambda: ch)
    monkeypatch.setattr(types, "list_type_configs", AsyncMock(return_value=[]))
    monkeypatch.setattr(registry, "resolve_subject", lambda *a: ME)
    clear_all()
    with _request() as work:
        out = await handler.handle_namespace_snapshot(
            NamespaceSnapshotInput(org=ORG, namespace=NS, include_audit_tail_n=2)
        )
        header = server_timing_header(1, narrowed=False)
    return out, header, request_work_columns(work)


def _answer(out: Any) -> tuple[Any, ...]:
    return (
        [m.memory_key for m in out.memories],
        [m.memory_key for m in out.labelled_memories],
        out.kept_left_out,
        [json.loads(a.subject_json) for a in out.audit_tail],
    )


@pytest.mark.parametrize("authority", AUTHORITIES)
@pytest.mark.parametrize("scope", sorted(SCOPES))
async def test_every_figure_of_the_op_is_the_same_with_or_without_rows_its_caller_is_not_served(
    authority: str,
    scope: str,
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The whole op, its memory pages, kept count, grants, audit tail and its own row, in a
    world with a hidden memory head and hidden audit rows and in one without: the same
    answer and the same figures. Under Postgres the request keeps them, counted for the
    pages and the grants alone; under ClickHouse it holds them back."""
    scope_of(SCOPES[scope])
    _labels(monkeypatch, True)
    seen = []
    for heads, audit_rows in ((SERVED, TAIL), ([*SERVED, HIDDEN[scope]], [*HIDDEN_TAIL, *TAIL])):
        ch = _world(authority, heads, SCOPES[scope], monkeypatch)
        _audit_log(monkeypatch, audit_rows)
        out, header, columns = await _op(ch, monkeypatch)
        seen.append((_answer(out), header, columns))
    assert seen[0] == seen[1]
    answer, header, columns = seen[0]
    assert answer[3] == [{"memory_key": "k3"}, {"memory_key": "k2"}]
    if authority == "clickhouse":
        assert "ch;dur=" not in header and "pg;dur=" not in header, header
        assert not any(k.startswith(("out_ch_", "out_pg_")) for k in columns), columns
    else:
        statements = 2 * (2 if scope == "reads a set" else 1) + 1
        assert f'desc="{statements} statements"' in header, header
