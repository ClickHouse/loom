"""The generic readers at exact identity keys (`reads.memory_rows_by_identity_keys`,
`live_ids_by_identity_keys`, `clickhouse_head_versions`) and at a session's identity
(`session_writers`) read every row there whatever any label scope admits, and their callers
decide what they serve. Each key names its own namespace, a derived shadow's too, so the
rows and bytes a read takes grow with a row at an asked key that its caller is not served,
and `Server-Timing` and the request's ledger row would tell that row from no row. So each
holds the request's store figures back in an org that may hold a labelled row
(`request_work.withhold_store_parts_in`), and a caller that judges the rows by the
request's scope hands that scope to the decision (`judged_under`, `reads.hold_figures_at`):
one that can leave a row out holds them back whatever this replica knows yet of the org's
labels (`reads._hold_figures_under`).

A defect these fail on: a reader whose `Server-Timing` differs between two worlds that
differ by one row at an asked key that the caller is not served, under either memory
authority; a reader that holds the figures back in an org that holds no labelled row; a
caller that judges the rows by a scope that reads a label set and keeps its figures where
the org's check has not seen one; and `heads_by_ids` under the plain filter, which judges
its heads by its own scope, holding them back because the org may hold a labelled row.
"""

from __future__ import annotations

import dataclasses
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.memory.app import instructions_plan, older_notes
from server.memory.app import namespace_rollback as memory_rollback
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.summary_provenance import render_summary
from server.memory.store import pg_memory, reads, summary_sources
from server.transport.http import server_timing_header
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read
from tests.unit.memory_rows import memory_head, projection_row

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
MID = "00000000-0000-0000-0000-000000000001"
# A key of the shadow, whose head in the world beside a hidden row is of label set 2.
KEY = (ORG, SHADOW, "a", "-", "-", "k")
SESSION = KEY[:5]

_DELETED_AT = datetime(2026, 1, 5)

READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))


def _hidden_row() -> dict[str, Any]:
    """The shadow's head of KEY, of a label set the caller does not read, as each reader's
    statement answers it."""
    row = projection_row(
        org=ORG,
        namespace=SHADOW,
        agent="a",
        memory_key="k",
        memory_id=MID,
        version=2,
        label_set_id=2,
        input_namespaces=[NS],
        value="hidden " + "h" * 400,
        actor="human:ana",
    )
    return row | {"mid": MID, "writer": "human:ana"}


class _KeysCH:
    """A ClickHouse client over the rows at the asked keys: none, or the hidden head of KEY.
    Each statement's summary is folded into the request as the client folds it, its rows
    and bytes read growing with the rows it answers."""

    def __init__(self, hidden: bool) -> None:
        self.rows = [_hidden_row()] if hidden else []
        self.statements = 0

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.statements += 1
        read = len(self.rows) + 1
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 4096 * read, "elapsed_ns": 1_000_000}
        )
        return [dict(r) for r in self.rows]


Read = Callable[[Any], Awaitable[Any]]

# Each generic reader, asked KEY (or its session).
READERS: dict[str, Read] = {
    "memory_rows_by_identity_keys": lambda ch: reads.memory_rows_by_identity_keys([KEY], ch=ch),
    "memory_rows_by_identity_keys, tombstones too": lambda ch: reads.memory_rows_by_identity_keys(
        [KEY], ch=ch, include_tombstoned=True
    ),
    "live_ids_by_identity_keys": lambda ch: reads.live_ids_by_identity_keys([KEY], ch=ch),
    "clickhouse_head_versions": lambda ch: reads.clickhouse_head_versions([KEY], ch=ch),
    "session_writers": lambda ch: reads.session_writers([SESSION], ch=ch),
}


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


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope of NS is the one given, on the targets asked."""

    def install(found: LabelScope) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(found, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)

    return install


@pytest.fixture
def clickhouse_authority(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


async def _timing(read: Read, *, hidden: bool) -> tuple[str, bool]:
    """`Server-Timing` of a request that ran `read` in the world with or without the hidden
    row at the asked key, and whether the statement ran."""
    ch = _KeysCH(hidden)
    with _request():
        await read(ch)
        timing = server_timing_header(1, narrowed=False)
    return timing, ch.statements > 0 or pg.enabled()


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("name", sorted(READERS))
async def test_a_hidden_row_at_an_asked_key_leaves_the_figures_as_no_row(
    name: str, org_labels: Callable[[bool], list[str]]
) -> None:
    """In an org that may hold a labelled row, the request's `Server-Timing` is the same
    with and without the shadow's row of another label set at the key."""
    asked = org_labels(True)
    alone = await _timing(READERS[name], hidden=False)
    beside = await _timing(READERS[name], hidden=True)
    assert alone == beside == ("app;dur=1", True)
    assert set(asked) == {ORG}


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("name", sorted(READERS))
async def test_in_an_org_that_holds_no_labelled_row_the_figures_are_kept(
    name: str, org_labels: Callable[[bool], list[str]]
) -> None:
    """No row is hidden from any reader there, so the answer keeps its `ch` part."""
    org_labels(False)
    timing, ran = await _timing(READERS[name], hidden=False)
    assert ran and "ch;" in timing


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize(
    ("judged_under", "withheld"),
    [(READS_A_SET, True), (PLAIN, False), (None, False)],
    ids=["a scope that reads a set", "the plain filter", "no scope"],
)
async def test_the_scope_a_caller_judges_by_decides_what_the_org_check_has_not_seen(
    judged_under: LabelScope | None,
    withheld: bool,
    org_labels: Callable[[bool], list[str]],
) -> None:
    """A scope that reads a label set can leave a row at the key out wherever this
    replica's check of the org stands; a scope that hides nothing keeps the figures."""
    org_labels(False)
    work = request_work.RequestWork()
    with request_work.bind(work):
        await reads.memory_rows_by_identity_keys([KEY], ch=_KeysCH(True), judged_under=judged_under)
    assert work.store_parts_withheld is withheld


# Other keys of the namespace and its shadow, another agent's, a part each, as a namespace
# written over time holds them, and the shadow's head of KEY of label set 2.
_OTHER_KEYS = [
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
    "memory_id, value, version, label_set_id, status, actor) SELECT "
    f"'{ORG}', if(number % 2 = 0, '{NS}', '{SHADOW}'), 'b', '-', '-', "
    f"concat('f', toString(number * 4 + {part})), generateUUIDv4(), repeat('x', 300), 1, "
    "number % 2, 'active', 'human:bo' FROM numbers(2000)"
    for part in range(4)
]
_HIDDEN = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
    "memory_id, value, version, label_set_id, input_namespaces, status, actor) VALUES "
    f"('{ORG}', '{SHADOW}', 'a', '-', '-', 'k', '{MID}', '{'h' * 4000}', 2, 2, ['{NS}'], "
    "'active', 'human:ana')"
)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("name", sorted(READERS))
async def test_a_hidden_row_at_an_asked_key_grows_the_rows_the_statement_reads(
    name: str,
) -> None:
    """Why the figures are held back: each reader's statement, run on clickhouse-local over
    the production table, reads more rows with the shadow's row of another label set at the
    asked key, a part of its own, than with no row there."""
    ch = RecordingCH(strict=False)
    await READERS[name](ch)
    (call,) = ch.calls
    read = {}
    for case, rows in {"no row": [], "a hidden row": [_HIDDEN]}.items():
        with tempfile.TemporaryDirectory() as path:
            setup = [ddl("memory"), *_OTHER_KEYS, *rows]
            answer, read[case] = rows_read(call.sql, call.params, path=Path(path), setup=setup)
        assert bool(answer) is bool(rows), case
    assert read["a hidden row"] > read["no row"], read


async def test_the_postgres_authority_holds_them_back_as_clickhouse_does(
    org_labels: Callable[[bool], list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def heads(keys: Any, **_: Any) -> dict[Any, Any]:
        request_work.note_pg_statement(1.0)
        return {}

    async def ids(keys: Any) -> dict[Any, str]:
        request_work.note_pg_statement(1.0)
        return {}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "heads_by_keys", heads)
    monkeypatch.setattr(pg_memory, "live_ids_by_keys", ids)
    for possible in (True, False):
        org_labels(possible)
        for name in ("memory_rows_by_identity_keys", "live_ids_by_identity_keys"):
            work = request_work.RequestWork()
            with request_work.bind(work):
                await READERS[name](None)
            assert work.store_parts_withheld is possible, name
            assert work.pg_statements == 1, name


@pytest.mark.usefixtures("clickhouse_authority")
async def test_heads_by_ids_under_the_plain_filter_keeps_its_figures_where_labels_may_be(
    org_labels: Callable[[bool], list[str]], scope_of: Callable[[LabelScope], None]
) -> None:
    """`heads_by_ids` reads the heads of the ids it locates in the namespace it names and
    judges them by that namespace's scope (`reads._hold_figures_under`), which under the
    plain filter leaves no row of the target out, so its key read decides nothing more."""
    org_labels(True)
    scope_of(PLAIN)
    work = request_work.RequestWork()
    with request_work.bind(work):
        await reads.heads_by_ids(ORG, NS, [MID], ch=_KeysCH(False))
    assert not work.store_parts_withheld


@pytest.mark.usefixtures("clickhouse_authority")
async def test_outside_a_request_and_in_private_work_nothing_is_held_or_asked(
    org_labels: Callable[[bool], list[str]],
) -> None:
    from server.core.diagnostics import private_work

    asked = org_labels(True)
    for name in sorted(READERS):
        await READERS[name](_KeysCH(True))
    work = request_work.RequestWork()
    with request_work.bind(work), private_work():
        for name in sorted(READERS):
            await READERS[name](_KeysCH(True))
    assert not work.store_parts_withheld
    assert asked == []


async def _older_notes(ch: _KeysCH, monkeypatch: pytest.MonkeyPatch) -> Any:
    """memory.set's earlier notes near a new one, KEY among the candidates its verdict read."""

    async def uncalibrated(*_: Any) -> None:
        return None

    monkeypatch.setattr(older_notes, "resolve_calibration", uncalibrated)
    monkeypatch.setattr(older_notes, "effective_abstain_threshold", lambda scalar, _: 0.6)
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)
    asked = SimpleNamespace(org=ORG, namespace=NS)
    new = {"namespace": NS, "user_id": "-", "session_id": "-", "memory_type": "semantic"}
    new |= {"tags": [], "valid_at": None, "valid_to": None}
    return await older_notes._read(asked, new, [(KEY[1:], 0.9)])  # type: ignore[arg-type]


async def _plan_heads(ch: _KeysCH, monkeypatch: pytest.MonkeyPatch) -> Any:
    """An instructions plan's read of the heads of the memories it ranks, KEY among them."""
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)
    plan = SimpleNamespace(
        named=[], pool=[SimpleNamespace(identity=KEY)], cited=[], heads={}, org=ORG, namespaces=[NS]
    )
    return await instructions_plan._Planner.read_heads(plan)  # type: ignore[arg-type]


async def _plan_moved(ch: _KeysCH, monkeypatch: pytest.MonkeyPatch) -> Any:
    """An instructions plan following a cited memory a labelled revision moved to KEY."""
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)
    cited = (ORG, NS, *KEY[2:])
    left = memory_head(
        org=ORG, namespace=NS, agent="a", tombstoned_at=_DELETED_AT, source_trace=SUPERSEDED_TRACE
    )
    plan = SimpleNamespace(
        cited=[SimpleNamespace(memory=SimpleNamespace(identity=cited, namespace=NS))],
        heads={cited: left},
        org=ORG,
        namespaces=[NS],
        moved=set(),
    )
    return await instructions_plan._Planner.read_moved(plan)  # type: ignore[arg-type]


async def _rollback(ch: _KeysCH, monkeypatch: pytest.MonkeyPatch) -> Any:
    """namespace.rollback's judgement of a move of the shadow that removes KEY."""
    removes = SimpleNamespace(
        action="remove", agent="a", user_id="-", session_id="-", memory_key="k"
    )
    return await memory_rollback.readable(ORG, SHADOW, [removes], ch=ch)  # type: ignore[list-item]


async def _summaries(ch: _KeysCH, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A read's check of a session digest of the shadow whose one fact KEY holds."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    digest = {
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "derived_from": ["k"],
        "key_facts": ["a fact"],
        "summary_text": render_summary(["a fact"]),
    }
    scope = await label_scope.scope(ORG, [NS])
    return await summary_sources.current_summary_sources(
        ch,
        [digest],
        org=ORG,
        namespace=SHADOW,
        scope=scope,  # type: ignore[arg-type]
    )


# Each caller that judges the rows it reads at keys by the request's scope before it serves
# them.
JUDGING: dict[str, Callable[[_KeysCH, pytest.MonkeyPatch], Awaitable[Any]]] = {
    "older_notes._read": _older_notes,
    "instructions_plan.read_heads": _plan_heads,
    "instructions_plan.read_moved": _plan_moved,
    "namespace_rollback.readable": _rollback,
    "summary_sources.current_summary_sources": _summaries,
}


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("name", sorted(JUDGING))
@pytest.mark.parametrize(
    ("scope", "withheld"),
    [(READS_A_SET, True), (PLAIN, False)],
    ids=["a scope that reads a set", "the plain filter"],
)
async def test_a_caller_that_judges_by_the_scope_decides_the_figures_by_it(
    name: str,
    scope: LabelScope,
    withheld: bool,
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Where this replica's check of the org has seen no labelled row: a scope that reads a
    label set leaves the hidden head at KEY out, and holds the figures back; the plain
    filter, which hides nothing there, keeps them."""
    org_labels(False)
    scope_of(scope)
    work = request_work.RequestWork()
    with request_work.bind(work):
        await JUDGING[name](_KeysCH(True), monkeypatch)
    assert work.store_parts_withheld is withheld
