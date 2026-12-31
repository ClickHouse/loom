"""None of `namespace.snapshot`'s store figures (the `ch` and `pg` parts of `Server-Timing`,
the ledger row's `out_ch_*` and `out_pg_*` columns) follows a row its caller is not served:
a memory head of another label set in the derived shadow, a head of the namespace that
carries a removal the caller does not hold, another person's head of a set the caller reads
on their own rows alone, another person's kept head, or an audit row whose label the
caller's scope does not admit. Its `app` and `handler` time still grows with those rows, as
a lookup's does; the cases here hold the clock still. Each statement of the op is of one of
four kinds:

- it reads only what the scope and the rows served name: the scope's own load, the grants,
  the items of the sets the caller reads;
- it reads rows by the namespace names, whatever the condition leaves out, and the request
  holds its store figures back by the scope and the org, decided before the read
  (`request_work.withhold_store_parts_under`), under either authority: the ClickHouse scan
  reads the names whole and applies the condition after the merge, and a Postgres page
  takes the next heads by key and tests the condition on them alone
  (`pg_memory.served_heads_page`), so a hidden head adds rows read or a page;
- the count of the shadow's kept heads, which the answer reports in `kept_left_out`
  whoever may read them, by design, reads every head of the shadow and counts in none of
  the request's figures (`ch.uncounted_in_request`);
- the audit tail's reads and its label filter run as private work (`audit_pages.filled`).

A defect these fail on: a snapshot that keeps its figures under a scope that can leave a
row out, under either authority, or under the plain filter in an org that may hold a
labelled row; one that holds them back in an org that holds none; a Postgres page that
tests the condition in its scan by key, so it reads past its limit of heads to fill a page,
or that stops at a page whose heads the condition all leaves out; a page that drops the
condition, or renders it for a table without its writer column, which serves none of the
reader's own heads of a set read on their own rows alone; a kept count counted in the
request's figures; and an audit tail that counts a read past a row it leaves out.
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
ME, BO = "human:ana", "human:bo"
# The heads one page statement reads at most.
PAGE: int = inspect.signature(pg_memory.served_heads_page).parameters["limit"].default
OTHER = "finance#0:default_label"
# The label set of the shadow that holds another person's kept entry, and one the reader
# reads on their own rows alone.
KEPT_SET, OWN_SET = 3, 4

# The scopes a reader of NS may hold: its shadow's label set 1, or the namespace's rows less
# those that carry the removal OTHER, which the reader does not hold; and the plain filter.
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
LEAVES_REMOVED_OUT = LabelScope(targets=(NS,), unheld={NS: (OTHER,)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))
SCOPES = {"reads a set": READS_A_SET, "leaves removed rows out": LEAVES_REMOVED_OUT}
READS_OWN_ROWS = dataclasses.replace(
    READS_A_SET, own_only={SHADOW: frozenset({OWN_SET})}, own_actor=ME
)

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
# Heads of OWN_SET, the reader's own and another person's (a key that starts `theirs`).
OWN: Head = (SHADOW, "s-own", OWN_SET, ())
THEIRS: Head = (SHADOW, "theirs-own-set", OWN_SET, ())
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
        actor=BO if key.startswith("theirs") else ME,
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


# The columns of a page's answer that name the key it ends at.
NEXT = ("next_agent", "next_user_id", "next_session_id", "next_memory_key")


def _kept_heads(heads: list[Head]) -> int:
    """The shadow's heads that hold a person's kept entry, whoever may read them."""
    return sum(
        1 for h in heads if h[0] == SHADOW and label_scope.holds_kept(_head(h)["input_namespaces"])
    )


class WorldPG:
    """Postgres holding `heads` in `loom.memory_current`, read as the snapshot's statements
    read it. A page statement takes the live heads of the namespace it binds in key order,
    after the key it binds, at most its limit, and answers those its label condition admits,
    each beside the key the page ends at, or that key alone when it admits none; an empty
    page answers nothing. The condition is the one `label_scope.pg_namespaces` renders of
    the request's scope, `scope`, on the page, past its limit, and `label_scope.admits`
    judges it as Postgres would. `pages` records each page's namespace, the key it starts
    after and the heads it takes. The kept count answers the shadow's kept heads, and the
    grants read none. Each statement counts as a pooled one."""

    def __init__(self, heads: list[Head], scope: LabelScope) -> None:
        self.heads = heads
        self.scope = scope
        self.pages: list[tuple[str, tuple[str, ...] | None, int]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        request_work.note_pg_statement(1.0)
        assert "FROM loom.memory_current" in sql, sql
        org, namespace, limit = args[:3]
        bound = 3
        after: tuple[str, ...] | None = None
        if "> ($4, $5, $6, $7)" in sql:
            after, bound = tuple(args[3:7]), 7
        probe = list(args[:bound])
        condition = label_scope.pg_namespaces(
            self.scope, label_scope.binder(probe), alias="c", table="loom.memory"
        )
        assert condition in sql and probe == list(args), sql
        assert sql.index(condition) > sql.index("LIMIT $3"), sql
        assert org == ORG
        found = sorted((h for h in self.heads if h[0] == namespace), key=lambda h: _order(_head(h)))
        page = [h for h in found if after is None or _order(_head(h)) > after][:limit]
        self.pages.append((namespace, after, len(page)))
        if not page:
            return []
        end = dict(zip(NEXT, _order(_head(page[-1])), strict=True))
        served = [h for h in page if label_scope.admits(_head(h), self.scope, table="loom.memory")]
        return [end | _record(h) for h in served] or [end | dict.fromkeys(_record(page[-1]))]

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
        self.postgres: WorldPG | None = None  # the memory authority's store, under Postgres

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
        ch.postgres = world = WorldPG(heads, dataclasses.replace(scope, targets=(NS,)))
        monkeypatch.setattr(pg, "fetch", world.fetch)
        monkeypatch.setattr(pg, "fetchval", world.fetchval)
        monkeypatch.setattr(pg, "fetch_rows", world.fetch_rows)
    return ch


AUTHORITIES = ["postgres", "clickhouse"]


def _held(header: str, columns: dict[str, str]) -> bool:
    """Whether the request held its store figures back: no store part in `Server-Timing`
    and no store column on the ledger row."""
    return (
        "ch;dur=" not in header
        and "pg;dur=" not in header
        and not any(k.startswith(("out_ch_", "out_pg_")) for k in columns)
    )


@pytest.mark.parametrize("authority", AUTHORITIES)
@pytest.mark.parametrize("scope", sorted(SCOPES))
async def test_a_hidden_head_changes_nothing_a_snapshot_answers_or_reports(
    authority: str,
    scope: str,
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scope that can leave a row out holds the figures back under either authority,
    decided before the read: a ClickHouse scan reads the hidden head, and a Postgres page
    takes it by key, so the rows read, the time and the pages can follow it."""
    scope_of(SCOPES[scope])
    _labels(monkeypatch, True)
    alone = await _read(_world(authority, SERVED, SCOPES[scope], monkeypatch))
    hidden = [*SERVED, HIDDEN[scope]]
    assert alone == await _read(_world(authority, hidden, SCOPES[scope], monkeypatch))
    rows, _labelled, _kept, header, columns = alone
    assert _held(header, columns), (header, columns)
    if authority == "postgres":
        names = 2 if scope == "reads a set" else 1
        assert len(rows) == names * PAGE and HIDDEN[scope][1] not in rows


async def test_a_postgres_page_reads_at_most_its_limit_and_moves_past_a_page_it_serves_none_of(
    scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full page of heads the condition leaves out, sorted before three served ones: the
    first page takes them and answers the key it ends at alone, the second starts after it
    and serves the three, and the empty page after them ends the read. A page that took
    its heads under the condition would read past them to fill itself, and a read that
    stopped at a page with no head served would serve none."""
    scope_of(LEAVES_REMOVED_OUT)
    _labels(monkeypatch, True)
    removed: list[Head] = [(NS, f"a{i:04d}", 0, (OTHER,)) for i in range(PAGE)]
    served: list[Head] = [(NS, f"k{i:04d}", 0, ()) for i in range(3)]
    ch = _world("postgres", [*removed, *served], LEAVES_REMOVED_OUT, monkeypatch)
    rows, _labelled, _kept, header, columns = await _read(ch)
    assert rows == ["k0000", "k0001", "k0002"]
    assert ch.postgres is not None and ch.postgres.pages == [
        (NS, None, PAGE),
        (NS, _order(_head(removed[-1])), 3),
        (NS, _order(_head(served[-1])), 0),
    ]
    assert _held(header, columns), (header, columns)


async def test_a_postgres_page_serves_the_readers_own_heads_of_a_set_read_on_their_own_rows(
    scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A set read on the reader's own rows alone (`LabelScope.own_only`): the page renders
    the condition for `loom.memory`, whose writer column its own-row term tests, so it
    serves the reader's head of the set and leaves another person's out, and the figures
    stay held back with or without that head."""
    scope_of(READS_OWN_ROWS)
    _labels(monkeypatch, True)
    alone = await _read(_world("postgres", [*SERVED, OWN], READS_OWN_ROWS, monkeypatch))
    beside = await _read(_world("postgres", [*SERVED, OWN, THEIRS], READS_OWN_ROWS, monkeypatch))
    assert alone == beside
    rows, _labelled, _kept, header, columns = alone
    assert OWN[1] in rows and THEIRS[1] not in rows and len(rows) == 2 * PAGE + 1
    assert _held(header, columns), (header, columns)


# The scopes of the kept-head case: those that hold the figures back, and the plain filter
# in an org whose label check answers that it holds no labelled row, which keeps them.
KEPT_SCOPES = {**SCOPES, "plain, org check answers none": PLAIN}


@pytest.mark.parametrize("authority", AUTHORITIES)
@pytest.mark.parametrize("scope", sorted(KEPT_SCOPES))
async def test_a_kept_head_the_caller_is_not_served_is_counted_and_moves_no_figure(
    authority: str,
    scope: str,
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The answer counts another person's kept head in `kept_left_out` whoever may read it,
    by design; nothing else moves. The count reads every head of the shadow, so it counts
    in none of the request's figures, even where the request keeps them because the org's
    label check, a cached answer, says the org holds no labelled row: a count counted in
    the figures, or a kept head read by the pages, fails here."""
    found = KEPT_SCOPES[scope]
    scope_of(found)
    _labels(monkeypatch, found is not PLAIN)
    alone = await _read(_world(authority, SERVED, found, monkeypatch))
    beside = await _read(_world(authority, [*SERVED, KEPT], found, monkeypatch))
    assert (alone[2], beside[2]) == (0, 1)
    assert (*alone[:2], *alone[3:]) == (*beside[:2], *beside[3:])
    assert _held(*alone[3:]) == (found is not PLAIN), alone[3:]


@pytest.mark.parametrize("authority", AUTHORITIES)
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_snapshot_under_the_plain_filter_holds_its_figures_where_labels_may_be(
    authority: str,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the plain filter a ClickHouse scan reads the namespace by its name, and the
    granule that holds its last rows holds its shadow's first rows once their parts merge;
    the decision is the scope's and the org's, under either authority. In an org that may
    hold a labelled row the request holds its figures back. An org that holds none holds
    no shadow row, and the request keeps them: under Postgres a full page and the empty
    one after it."""
    scope_of(PLAIN)
    _labels(monkeypatch, possible)
    heads = [*SERVED, HIDDEN["plain"]] if possible else [h for h in SERVED if h[0] == NS]
    _rows, _labelled, _kept, header, columns = await _read(
        _world(authority, heads, PLAIN, monkeypatch)
    )
    if possible:
        assert _held(header, columns), (header, columns)
    elif authority == "postgres":
        assert 'pg;dur=2.0;desc="2 statements"' in header, header
        assert columns["out_pg_statements"] == "2", columns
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
    answer and the same figures, which the request holds back under either authority."""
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
    assert _held(header, columns), (header, columns)
