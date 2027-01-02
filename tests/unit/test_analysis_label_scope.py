"""insights.query reads a table whose rows a label can hide only under its caller's scope.

A report over `memory` or `documents`, whose own rows carry the label columns, reads the
namespace's own rows under the caller's condition (`label_scope.namespaces_sql`) after
`FINAL`, so a row a removal hides from the caller counts and names nothing: the answer is
the one of a world where the row was never written, and a key whose newest version is
hidden is absent, as on every read of the heads. A table whose rows are judged by another
table's heads (`memory_usage_totals` by the memory of its id, `memory_record_conflicts` by
the record at its key) is refused to a caller whose scope leaves rows of the namespace out,
before any statement. The request's store figures are decided by that scope and the org
before the statement runs (`request_work.withhold_store_parts_under`).

A defect these fail on: a report that counts or names a row the caller is not served, a
judged table read under a scope that leaves rows out, and figures that follow a hidden row.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from server.auth.namespace_labels import LabelStateUnavailable
from server.core import label_scope, request_work
from server.core.errors import BackendUnavailableError, ValidationError
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.insights.api.models_analysis import InsightsQueryInput
from server.insights.app import analysis as app
from server.insights.domain import analysis as boundary
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

ORG, NS = "acme", "team"
# The removal entry a row of NS carries, lapsed, which the caller does not hold.
REMOVED = "other#1:everyone"

LEAVES_REMOVED_OUT = LabelScope(targets=(NS,), unheld={NS: (REMOVED,)}, org=ORG)
REMOVALS_UNREAD = LabelScope(targets=(NS,), summary_unread=True, org=ORG)
READS_A_SET = LabelScope(targets=(NS,), shadows={shadow_of(NS): (1,)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))

# The tables whose own rows carry the label columns, and those whose rows are judged by a
# head of another table (`Table.labels`, pinned in tests/unit/test_analysis_boundary.py).
HEADS = ["memory", "documents"]
JUDGED = ["memory_record_conflicts", "memory_usage_totals"]


@pytest.fixture(autouse=True)
def ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """A replica whose analyst user passed its probe, and a caller allowed every field."""

    async def no_refusal(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(app.settings, "ch_analysis_enabled", True)
    monkeypatch.setattr(app, "_ready", True)
    monkeypatch.setattr(app, "_running", {})
    monkeypatch.setattr(app, "_scope_extra", lambda *_, **__: {})
    monkeypatch.setattr(app, "_password", lambda: "pw")
    monkeypatch.setattr(app.store, "target_database", lambda: "loom")
    monkeypatch.setattr(app.field_masking, "refuse_hidden", no_refusal)


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], list[Any]]:
    """Install a loader whose scope is the one given, on the targets asked; the targets of
    each load."""

    def install(found: LabelScope) -> list[Any]:
        asked: list[Any] = []

        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            asked.append(targets)
            return dataclasses.replace(found, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)
        return asked

    return install


@pytest.fixture
def org_labels(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], None]:
    """Install the check of whether an org may hold a labelled row, answering `possible`."""

    def install(possible: bool) -> None:
        async def check(org: str) -> bool:
            return possible

        monkeypatch.setattr(label_scope, "_labels_possible", check)

    return install


def _query(sql: str) -> InsightsQueryInput:
    return InsightsQueryInput(org=ORG, namespace=NS, sql=sql)


# --- The answers, on clickhouse-local ----------------------------------------------------

_MEMORY = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
    "memory_id, value, memory_type, version, status, actor, created_at, reach_removed) VALUES "
)


def _memory(key: str, version: int, actor: str, removed: str = "") -> str:
    entries = f"['{removed}']" if removed else "[]"
    return (
        _MEMORY + f"('{ORG}', '{NS}', 'a', '-', '-', '{key}', generateUUIDv4(), '\"v\"', "
        f"'semantic', {version}, 'active', '{actor}', '2026-01-0{version} 00:00:00', {entries})"
    )


def _document(uri: str, version: int, removed: str = "") -> str:
    entries = f"['{removed}']" if removed else "[]"
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, "
        f"reach_removed) VALUES ('{ORG}', '{NS}', '{uri}', 'text', {version}, {entries})"
    )


# Two rows every reader of NS reads, in each table.
_SEEN = (
    _memory("k1", 1, "human:bo"),
    _memory("k2", 2, "human:bo"),
    _document("notes/a", 1),
    _document("notes/b", 2),
)
# The rows a removal hides from the caller: a key and a document of their own.
_HIDDEN = (_memory("hidden", 3, "human:ana", REMOVED), _document("notes/hidden", 3, REMOVED))


def _world(path: Path, *rows: str) -> KeptCH:
    ch = KeptCH(path, ddl("memory"), ddl("documents"))
    for row in rows:
        ch.create(row)
    return ch


def _on(ch: KeptCH, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Run each analyst statement on `ch` under the analyst profile's `FINAL`; the
    statements run."""
    sent: list[str] = []

    async def run_statement(
        sql: str, *, password: str, extra: dict[str, Any], params: Any = None, **_: Any
    ) -> tuple[list[str], list[str], list[tuple[Any, ...]]]:
        sent.append(sql)
        rows = await ch.query_all(sql, params, settings={"final": 1})
        names = list(rows[0]) if rows else []
        return names, ["String"] * len(names), [tuple(r.values()) for r in rows]

    monkeypatch.setattr(app.store, "run_statement", run_statement)
    return sent


_REPORTS = [
    "SELECT count() AS n FROM memory",
    "SELECT memory_key FROM memory ORDER BY memory_key",
    "SELECT actor, count() AS n FROM memory GROUP BY actor ORDER BY actor",
    "SELECT max(version) AS v FROM memory",
    "SELECT count() AS n FROM documents",
    "SELECT source_uri FROM documents ORDER BY source_uri",
]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize("scope", [LEAVES_REMOVED_OUT, REMOVALS_UNREAD], ids=["lapsed", "unread"])
@pytest.mark.parametrize("sql", _REPORTS)
async def test_a_hidden_row_answers_as_one_never_written(
    sql: str,
    scope: LabelScope,
    scope_of: Callable[[LabelScope], list[Any]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope_of(scope)
    _on(_world(tmp_path / "without", *_SEEN), monkeypatch)
    without = await app.handle_insights_query(_query(sql))
    _on(_world(tmp_path / "beside", *_SEEN, *_HIDDEN), monkeypatch)
    beside = await app.handle_insights_query(_query(sql))
    assert beside.rows == without.rows
    assert beside.row_count == without.row_count and not beside.truncated


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_key_whose_newest_version_is_hidden_is_absent(
    scope_of: Callable[[LabelScope], list[Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`FINAL` takes each key's newest version before the condition reads it, as every read
    of the heads does: the key is absent, not answered by the version before it."""
    scope_of(LEAVES_REMOVED_OUT)
    newer = _memory("k1", 3, "human:ana", REMOVED)
    _on(_world(tmp_path, *_SEEN, newer), monkeypatch)
    out = await app.handle_insights_query(_query("SELECT memory_key FROM memory"))
    assert out.rows == [["k2"]]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize("scope", [PLAIN, READS_A_SET], ids=["plain", "a set"])
async def test_a_caller_who_reads_every_row_of_the_namespace_counts_them_all(
    scope: LabelScope,
    scope_of: Callable[[LabelScope], list[Any]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller who holds the removal, or reads a set of the shadow, reads every row of the
    namespace itself; the report reads no shadow row."""
    asked = scope_of(scope)
    _on(_world(tmp_path, *_SEEN, *_HIDDEN), monkeypatch)
    out = await app.handle_insights_query(_query("SELECT count() AS n FROM memory"))
    assert out.rows == [[3]]
    assert asked == [(NS,)]


@pytest.mark.parametrize("scope", [LEAVES_REMOVED_OUT, REMOVALS_UNREAD], ids=["lapsed", "unread"])
@pytest.mark.parametrize("table", JUDGED)
async def test_a_judged_table_is_refused_where_the_scope_leaves_rows_out(
    table: str,
    scope: LabelScope,
    scope_of: Callable[[LabelScope], list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope_of(scope)
    sent: list[str] = []

    async def run_statement(sql: str, **_: Any) -> Any:
        sent.append(sql)
        return ["_r0"], ["UInt64"], [(0,)]

    monkeypatch.setattr(app.store, "run_statement", run_statement)
    with pytest.raises(ValidationError, match=f"{table} .*labels leave out rows") as refused:
        await app.handle_insights_query(_query(f"SELECT count() AS n FROM {table}"))
    assert refused.value.extra == {"reason": "labels_leave_rows_out", "table": table}
    assert sent == []


@pytest.mark.parametrize("table", [*HEADS, *JUDGED])
async def test_a_scope_that_cannot_be_loaded_refuses_before_any_statement(
    table: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a report whose rows a label can hide runs on the plain filter after the
    caller's label state could not be read."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        raise LabelStateUnavailable()

    monkeypatch.setattr(label_scope, "_loader", load)
    sent: list[str] = []

    async def run_statement(sql: str, **_: Any) -> Any:
        sent.append(sql)
        return ["_r0"], ["UInt64"], [(0,)]

    monkeypatch.setattr(app.store, "run_statement", run_statement)
    with pytest.raises(BackendUnavailableError) as refused:
        await app.handle_insights_query(_query(f"SELECT count() AS n FROM {table}"))
    assert refused.value.status_code == 503
    assert refused.value.extra["reason"] == "label_state_unavailable"
    assert sent == []


@pytest.mark.parametrize("scope", [PLAIN, READS_A_SET], ids=["plain", "a set"])
@pytest.mark.parametrize("table", JUDGED)
async def test_a_judged_table_is_read_by_a_caller_who_reads_every_row(
    table: str,
    scope: LabelScope,
    scope_of: Callable[[LabelScope], list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope_of(scope)
    sent: list[str] = []

    async def run_statement(sql: str, **_: Any) -> Any:
        sent.append(sql)
        return ["_r0"], ["UInt64"], [(0,)]

    monkeypatch.setattr(app.store, "run_statement", run_statement)
    out = await app.handle_insights_query(_query(f"SELECT count() AS n FROM {table}"))
    assert out.rows == [[0]]
    assert len(sent) == 1 and f"loom.{table} " in sent[0]


# --- The store figures -------------------------------------------------------------------


@contextmanager
def _request() -> Iterator[None]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        request_work.begin()
        yield


async def _timing(sql: str, monkeypatch: pytest.MonkeyPatch, *, hidden: bool) -> tuple[str, bool]:
    """`Server-Timing` of a request that ran `sql` in the world with or without a row the
    caller is not served, whose statement reads one row more beside it, and whether the
    figures were held back when the statement was sent."""
    held: list[bool] = []

    async def run_statement(sql: str, **_: Any) -> Any:
        held.append(request_work.store_parts_withheld())
        read = 1 + int(hidden)
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 4096 * read, "elapsed_ns": 1_000_000}
        )
        return ["_r0"], ["UInt64"], [(1,)]

    monkeypatch.setattr(app.store, "run_statement", run_statement)
    with _request():
        await app.handle_insights_query(_query(sql))
        timing = server_timing_header(1, narrowed=False)
    assert len(held) == 1
    return timing, held[0]


@pytest.mark.parametrize("table", HEADS)
async def test_a_scope_that_leaves_rows_out_leaves_the_figures_as_no_row(
    table: str,
    scope_of: Callable[[LabelScope], list[Any]],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org_labels(False)
    scope_of(LEAVES_REMOVED_OUT)
    sql = f"SELECT count() AS n FROM {table}"
    alone, alone_held = await _timing(sql, monkeypatch, hidden=False)
    beside, beside_held = await _timing(sql, monkeypatch, hidden=True)
    assert alone == beside == "app;dur=1"
    assert alone_held and beside_held


@pytest.mark.parametrize("table", [*HEADS, *JUDGED])
@pytest.mark.parametrize("possible", [True, False], ids=["labels possible", "no label"])
async def test_the_plain_filter_decides_by_the_org_check(
    table: str,
    possible: bool,
    scope_of: Callable[[LabelScope], list[Any]],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A granule at the edge of the namespace's rows can hold rows of its derived shadow
    sorted beside them: the figures are held back where the org may hold a labelled row."""
    org_labels(possible)
    scope_of(PLAIN)
    timing, held = await _timing(f"SELECT count() AS n FROM {table}", monkeypatch, hidden=True)
    assert held is possible
    assert ("ch;" in timing) is not possible


@pytest.mark.parametrize("table", boundary.EVENT_VIEWS)
async def test_a_ledger_report_loads_no_label_scope_and_holds_its_figures(
    table: str,
    scope_of: Callable[[LabelScope], list[Any]],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The request ledger keeps no payload of a request that touched a labelled row and
    holds no row of a derived shadow, so a report over it loads no label scope. Its view
    tests each row of the window for labels and leaves out those that carry them, so the
    rows it reads grow with a call the caller is not served: the report holds its store
    figures back, decided by the table, in an org that holds no labelled row too."""
    org_labels(False)
    asked = scope_of(LEAVES_REMOVED_OUT)
    sql = f"SELECT count() AS n FROM {table}"
    shown = [await _timing(sql, monkeypatch, hidden=hidden) for hidden in (False, True)]
    assert shown[0] == shown[1]
    assert shown[0][1] and "ch;" not in shown[0][0]
    assert asked == []
