"""The Review queue's conflict reads scan a namespace: `conflicts.list`'s page
(`conflicts.list_conflicted`), its keys (`conflicted_keys`), its counts (`count_review`,
which `memory.health`, a resolve's counts and `namespace.worklist` read too) and its backlog
split (`count_conflict_backlog`, which `mentor.brief` reads under its own scope). Each
prunes by the namespace names alone and applies the label condition after the merge, and
`status = 'conflicted'` is not in the sort key, so the rows and bytes each reads grow with a
row the caller is not served: a row of another label set in the derived shadow, a person's
kept version, or a row of the namespace carrying a removal the caller does not hold. Those
figures reach the caller in the `ch` part of `Server-Timing` and the request's ledger row.
So each holds the request's store figures back by the scope it reads under before its first
statement (`request_work.withhold_store_parts_under`): always under a scope whose condition
reads a label column, and under the plain filter in an org that may hold a labelled row,
since a granule at the edge of a namespace's rows can hold rows of a derived shadow sorted
beside it. In an org that holds no labelled row each keeps its figures.

A defect these fail on: a conflict read whose `Server-Timing` or ledger row differs between
two worlds that differ only by rows the caller cannot read; one that keeps its figures under
a scope that reads a label set or leaves removed rows out, or under the plain filter in an
org that may hold a labelled row; one that decides after its first statement; and one that
holds them back in an org that holds none.
"""

from __future__ import annotations

import dataclasses
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

import server.core.ch as ch_mod
from server.core import label_scope, request_work
from server.core.diagnostics import private_work
from server.core.event_source import STORE_PARTS_WITHHELD
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_conflicts import ConflictsListInput
from server.memory.app import capture_review, conflicts_ops
from server.memory.store import conflicts
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, ddl, rows_read

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
LEAVES_REMOVED_OUT = LabelScope(targets=(NS,), unheld={NS: ("other",)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))
SCOPES = {"reads a set": READS_A_SET, "leaves removed rows out": LEAVES_REMOVED_OUT}

Read = Callable[[Any], Awaitable[Any]]


async def _op(ch: Any, **asked: Any) -> Any:
    """`conflicts.list` with `asked`, every statement sent to `ch`, as a caller whose
    namespace is its own, with no count kept from an earlier call."""

    async def own(org: str, namespace: str) -> str | None:
        return None

    conflicts_ops.reset_conflicts_count_cache()
    with (
        mock.patch.object(ch_mod, "_ch", ch),
        mock.patch.object(capture_review, "visible_to", own),
    ):
        return await conflicts_ops.handle_conflicts_list(
            ConflictsListInput(org=ORG, namespace=NS, **asked)
        )


async def _mentor_backlog(ch: Any) -> Any:
    """`mentor.brief`'s backlog split, read under the scope it resolved and passes in."""
    label = await label_scope.scope(ORG, [NS])
    return await conflicts.count_conflict_backlog(
        ORG, NS, scope=WHOLE_NAMESPACE, label=label, ch=ch
    )


# Each conflict read of NS, given the client its statements go to.
READS: dict[str, Read] = {
    "list_conflicted": lambda ch: conflicts.list_conflicted(ORG, NS, scope=WHOLE_NAMESPACE, ch=ch),
    "conflicted_keys": lambda ch: conflicts.conflicted_keys(ORG, NS, scope=WHOLE_NAMESPACE, ch=ch),
    "count_review": lambda ch: conflicts.count_review(ORG, NS, scope=WHOLE_NAMESPACE, ch=ch),
    "count_conflict_backlog": lambda ch: conflicts.count_conflict_backlog(
        ORG, NS, scope=WHOLE_NAMESPACE, ch=ch
    ),
    "count_conflict_backlog, under a given scope": _mentor_backlog,
    "conflicts.list": lambda ch: _op(ch),
    "conflicts.list, keys_only": lambda ch: _op(ch, keys_only=True),
    "conflicts.list, count_only": lambda ch: _op(ch, count_only=True),
}


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope of NS is the one given, on the targets asked."""

    def install(found: LabelScope) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(found, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)

    return install


@pytest.fixture
def org_labels(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], list[str]]:
    """Install the check of whether an org may hold a labelled row, answering `possible`;
    the orgs it was asked about."""
    asked: list[str] = []

    def install(possible: bool) -> list[str]:
        async def check(org: str) -> bool:
            asked.append(org)
            return possible

        monkeypatch.setattr(label_scope, "_labels_possible", check)
        return asked

    return install


class _RangeCH:
    """A ClickHouse client over a namespace's range that answers no row. Each statement's
    summary is folded into the request as the server's client folds it, its rows and bytes
    read growing with the `hidden` rows its granules hold, and it notes whether the request
    held its figures back when the statement ran."""

    def __init__(self, hidden: int = 0) -> None:
        self.hidden = hidden
        self.held: list[bool] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.held.append(request_work.store_parts_withheld())
        read = 1000 + self.hidden
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 64 * read, "elapsed_ns": 1_000_000}
        )
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


async def _figures(read: Read, ch: Any) -> tuple[str, dict[str, str]]:
    """The `Server-Timing` and the ledger row's statement columns of a request of its own
    that ran `read`."""
    with _request() as work:
        await read(ch)
        timing = server_timing_header(1, narrowed=False)
        columns = request_work_columns(work)
    return timing, columns


@pytest.mark.parametrize("name", sorted(READS))
@pytest.mark.parametrize("scope", sorted(SCOPES))
async def test_rows_the_caller_cannot_read_leave_the_figures_as_without_them(
    name: str, scope: str, scope_of: Callable[[LabelScope], None]
) -> None:
    """The same request in a world whose range holds rows the reader cannot read and in
    one that holds none answers the same `Server-Timing` and ledger row: neither carries a
    statement count, rows or bytes read, and the row says it held them back."""
    scope_of(SCOPES[scope])
    alone = await _figures(READS[name], _RangeCH())
    beside = await _figures(READS[name], _RangeCH(hidden=4000))
    assert alone == beside
    timing, columns = alone
    assert timing == "app;dur=1"
    assert columns == {STORE_PARTS_WITHHELD: "true"}


@pytest.mark.parametrize("name", sorted(READS))
@pytest.mark.parametrize("scope", sorted(SCOPES))
async def test_a_scope_that_leaves_rows_out_holds_the_figures_before_the_first_statement(
    name: str,
    scope: str,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """Decided by the scope before the read, whatever it finds, and with no check of the
    org: every statement runs in a request that already holds its figures back, so a call
    that ends during or after one counts nothing."""
    scope_of(SCOPES[scope])
    asked = org_labels(False)
    ch = _RangeCH()
    work = request_work.RequestWork()
    with request_work.bind(work):
        await READS[name](ch)
    assert work.store_parts_withheld
    assert ch.held and all(ch.held)
    assert asked == []


@pytest.mark.parametrize("name", sorted(READS))
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_the_plain_filter_holds_them_where_the_org_may_hold_a_labelled_row(
    name: str,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """The plain filter names no shadow, but a granule at the edge of the namespace's rows
    can hold rows of a derived shadow sorted beside it: the org decides. An org that holds
    no labelled row keeps the figures."""
    scope_of(PLAIN)
    asked = org_labels(possible)
    ch = _RangeCH()
    work = request_work.RequestWork()
    with request_work.bind(work):
        await READS[name](ch)
    assert work.store_parts_withheld is possible
    assert ch.held and ch.held == [possible] * len(ch.held)
    assert set(asked) == {ORG}


async def test_outside_a_request_and_in_private_work_nothing_is_held_or_asked(
    scope_of: Callable[[LabelScope], None], org_labels: Callable[[bool], list[str]]
) -> None:
    scope_of(PLAIN)
    asked = org_labels(True)
    for name in sorted(READS):
        await READS[name](_RangeCH())
    work = request_work.RequestWork()
    with request_work.bind(work), private_work():
        for name in sorted(READS):
            await READS[name](_RangeCH())
    assert not work.store_parts_withheld
    assert asked == []


class _Statements:
    """A client that keeps each statement and its parameters and answers no row."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {})))
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self.calls.append((sql, dict(params or {})))
        return None


def _conflicted(*rows: tuple[str, int, str, int]) -> str:
    """Conflicted rows of `(namespace, label set, key, version)` in one part, so in one
    granule, written at a fixed time."""
    values = [
        f"('{ORG}', '{namespace}', 'a', '-', '-', '{key}', "
        f"toUUID('00000000-0000-0000-0000-00000000000{version}'), 'v', {version}, "
        f"{label_set}, 'conflicted', '2025-01-01 00:00:00', '2025-01-01 00:00:00')"
        for namespace, label_set, key, version in rows
    ]
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, label_set_id, status, created_at, updated_at) "
        f"VALUES {', '.join(values)}"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    "name", ["list_conflicted", "conflicted_keys", "count_review", "count_conflict_backlog"]
)
async def test_a_hidden_conflicted_row_grows_the_rows_each_read_reads(
    name: str, scope_of: Callable[[LabelScope], None]
) -> None:
    """Why the figures are held back: the read's first statement, run on clickhouse-local
    over the production tables, answers alike with and without a conflicted row of another
    label set of the shadow in the granule of a conflicted row of the set it reads, and
    reads more rows with it there. No skip index can leave that granule out: it holds a row
    the read serves."""
    scope_of(READS_A_SET)
    recorded = _Statements()
    await READS[name](recorded)
    (sql, params), *_ = recorded.calls
    served, readable = (NS, 0, "served", 1), (SHADOW, 1, "readable", 2)
    worlds = {
        "alone": [_conflicted(served), _conflicted(readable)],
        "beside a hidden row": [
            _conflicted(served),
            _conflicted(readable, (SHADOW, 2, "hidden", 3)),
        ],
    }
    read = {}
    for case, rows in worlds.items():
        with tempfile.TemporaryDirectory() as path:
            setup = [ddl("memory"), *EMBEDDINGS, *rows]
            read[case] = rows_read(sql, params, path=Path(path), setup=setup)
    (alone, n_alone), (beside, n_beside) = read["alone"], read["beside a hidden row"]
    assert alone == beside != []
    assert n_beside > n_alone, read
