"""`namespace.worklist` reads a namespace's rows by its names, with no key or id to find:
the ranking statement (`worklist.ranked`), the curator's citing rows, the open-conflict
count and the listers' reads of the other tables. Capture expiry, which a
`memory.set_from_messages` extracted in its request runs before the capture writes, reads
the writer's waiting captures by the namespace's name and the writer
(`proposals.capture_queue`), and the extraction's recall-echo check looks its keys up
without their writer (`pipeline._existing_keys_named`): neither is a prefix of the sort key
past the namespace. Once parts merge, the granule that holds a namespace's last rows can
hold its derived shadow's first rows, so the rows and bytes such a read takes, and the `ch`
part of `Server-Timing` and the ledger's store figures with them, grow with a row the
caller is not served. Each request holds its store figures back before its first such
statement: by its scope where that reads a label column, and by the org where the org may
hold a labelled row. In an org that holds none, a read under the plain filter keeps them.
The recall-echo check takes the request's label condition too, so a row the caller is not
served makes no fact an echo.

A defect these fail on: a worklist, a capture expiry or a recall-echo check whose figures
differ with a hidden row read beside the namespace's rows; one that sends a statement
before the request holds its figures where the org may hold a labelled row, or under a
scope that reads a label set; one that holds them in an org with no labelled row under the
plain filter; a recall-echo check that drops a fact for a key only a row the caller is
not served holds; and a recall-echo check, or a worklist call that reads nothing, whose
scope load notes the shadow's readable sets as admitted, so a bot run's record takes them.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

import server.core.ch as ch_mod
from server.auth import namespace_labels
from server.core import diagnostics, label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.core.ttl_cache import clear_all
from server.identity.api.models_worklist import NamespaceWorklistInput
from server.identity.app import namespace_worklist
from server.memory.api.models_bulk import MemorySetFromMessagesOutput
from server.memory.app import capture_review, pipeline, run_reads, worklist
from server.memory.app.pipeline_state import WorkflowState
from server.memory.domain.worklist import Caller
from server.memory.store import proposals
from server.memory.store.reads import _KIND_STATE_COLUMNS
from server.observability.event_args import request_work_columns
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport.http import server_timing_header
from tests.unit._run_reads_gate import install_gate_key
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.test_run_reads_record import SETS, _bot, _recorded, recording_store

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
WRITER = "human:ann"
AT = datetime(2026, 1, 2, 3, 4, 5)
# A key the recall-echo check looks up, and a fact that names it.
KEY = "where_i_live"
ECHO = {"key": "home_city", "value": f"Lives in Pune, saved as {KEY}"}

# The scopes a reader of NS may hold: the plain filter, and one that reads label set 1 of
# the shadow.
PLAIN = LabelScope(targets=(NS,))
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)

# The rows each statement reads: the namespace's own, and with a hidden row of the shadow
# in the granule at their edge, one more.
SHOWN, WITH_HIDDEN = 3, 4

# The ranking statement, and the rows it answers: a conflicted requirement and a
# conflicted decision, so the conflict count, the usage, served and run reads, the kind
# states and the page's trust fields read too.
RANKING = "LIMIT {lim:UInt32} BY kind"


def _ranked(n: int, memory_type: str) -> dict[str, Any]:
    return {
        "kind": "conflict",
        "id": f"00000000-0000-0000-0000-{n:012d}",
        "memory_key": f"k{n}",
        "namespace": NS,
        "agent": "bot",
        "user_id": "-",
        "session_id": "-",
        "version": 7,
        "redacted_at": None,
        "memory_type": memory_type,
        "source_class": "agent",
        "sensitivity": "normal",
        "updated_at": AT,
        "verified_by": "",
        "verified_at": None,
        "confirmed_at": None,
        "served_count": 1,
        "served_agents": 1,
        "last_served_at": AT,
        "total": 2,
    }


RANKED = [_ranked(1, "requirement"), _ranked(2, "decision")]


class Statements:
    """A ClickHouse client that answers the ranking statement with `RANKED` and every other
    statement with no row, and keeps, for each statement, its text and whether its figures
    were kept from the request when it was sent: the request held its store figures back,
    the statement ran as private work, or it ran outside the request. Each statement reads
    `rows` rows of 100 bytes, folded into the request as the client folds a statement's
    summary."""

    def __init__(self, rows: int) -> None:
        self.rows = rows
        self.held: list[bool] = []
        self.sql: list[str] = []

    def _sent(self, sql: str) -> None:
        kept = request_work.store_parts_withheld() or diagnostics.codes_only()
        self.held.append(kept or not request_work.in_request())
        self.sql.append(sql)
        request_work.note_ch_summary(
            {"read_rows": self.rows, "read_bytes": 100 * self.rows, "elapsed_ns": 4_000_000}
        )

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self._sent(sql)
        return [dict(r) for r in RANKED] if RANKING in sql else []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self._sent(sql)
        return None

    async def query_columns(self, sql: str, params: Any = None, **_: Any) -> dict[str, list[Any]]:
        self._sent(sql)
        return {}


Read = Callable[[], Awaitable[Any]]


def _worklist(**kw: Any) -> Read:
    return lambda: namespace_worklist.handle_namespace_worklist(
        NamespaceWorklistInput(org=ORG, namespace=NS, **kw)
    )


def _echo_step() -> Awaitable[WorkflowState]:
    """The extraction's recall-echo step over one fact that names `KEY`, with no fetched
    neighbour, so its lookup reads."""
    state = WorkflowState(org=ORG, namespace=NS, extracted_facts=[dict(ECHO)])
    return pipeline._step_drop_recall_echoes(state, {})


# The reads under the request's label scope of NS.
SCOPED: dict[str, Read] = {
    # every kind the caller may list, counted and listed, over two conflicted rows
    "namespace.worklist": _worklist(),
    # a badge's call: the memory-row kinds alone, counted
    "namespace.worklist, count only": _worklist(
        count_only=True, kinds=["conflict", "evidence_changed"]
    ),
    # a count asked right after a decision, read sequentially
    "namespace.worklist, fresh": _worklist(fresh=True, kinds=["conflict"]),
    # what every extraction runs before it writes
    "pipeline recall-echo step": _echo_step,
}

# The reads that take the rows whatever their caller reads, under no label scope: they hold
# by the org alone.
UNSCOPED: dict[str, Read] = {
    # what `memory.set_from_messages` runs before a capture writes
    "capture_review.expire": lambda: capture_review.expire(ORG, NS, None, n_new=1),
    "proposals.capture_queue": lambda: proposals.capture_queue(
        ch_mod.get_client(), ORG, NS, WRITER, limit=5
    ),
}

READERS = {**SCOPED, **UNSCOPED}

# What the whole worklist call sends beside the ranking statement, by a piece of each
# statement's text.
WORKLIST_READS = {
    "the curator's citing rows": "grounding",
    "the ranking": RANKING,
    "the open-conflict count": "uniqExactArrayIf(sources, is_conflicted)",
    "the listed rows' usage": "FROM loom.memory_usage_totals",
    "the served sum": "FROM loom.memory_served_daily",
    "the runs the keys were served to": "FROM loom.read_receipts",
    # the heads read by their whole identity, `reads.kind_state_heads`, by the columns it selects
    "the kind states": ", ".join(_KIND_STATE_COLUMNS),
    "the discussion decisions' queue": "has_flags",
    "the page's trust fields": "LIMIT {per_decision_plus_one:UInt32} BY namespace, mid",
}


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope of NS is the one given, on the targets asked, under
    the ClickHouse memory authority, with a writer the capture expiry runs for and a fleet
    that reads decision reviews, so the discussion-decision kind reads its queue."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(capture_review, "writer_actor", lambda fallback="": WRITER)

    async def ready() -> bool:
        return True

    monkeypatch.setattr(worklist, "review_fleet_ready", ready)
    monkeypatch.setattr(settings, "read_receipts_enabled", True)

    def install(found: LabelScope) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            scope = dataclasses.replace(found, targets=targets)
            # What the request's loader notes for each read that takes the scope.
            namespace_labels._note_admitted(scope)
            return scope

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
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


@dataclasses.dataclass
class Figures:
    """What one request reported: whether it held its store figures back, whether each
    statement was sent held, its `Server-Timing` and its ledger row's work columns, and the
    statements it sent."""

    held: bool
    sent_held: list[bool]
    header: str
    columns: dict[str, str]
    sql: list[str]


async def _run(read: Read, monkeypatch: pytest.MonkeyPatch, rows: int = SHOWN) -> Figures:
    """`read` in a request of its own, each statement reading `rows` rows."""
    clear_all()
    client = Statements(rows)
    monkeypatch.setattr(ch_mod, "_ch", client)
    with _request() as work:
        await read()
        header = server_timing_header(1, narrowed=False)
    return Figures(
        work.store_parts_withheld, client.held, header, request_work_columns(work), client.sql
    )


@pytest.mark.parametrize("name", sorted(READERS))
async def test_a_hidden_row_beside_the_scan_moves_no_figure_where_labels_may_be(
    name: str, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the plain filter, in an org that may hold a labelled row: the request's
    `Server-Timing` and ledger row are the same whether the scan's granules hold a hidden
    row of the shadow or not, and each statement goes out after the request held its
    figures back."""
    scope_of(PLAIN)
    _labels(monkeypatch, True)
    without = await _run(READERS[name], monkeypatch, rows=SHOWN)
    beside = await _run(READERS[name], monkeypatch, rows=WITH_HIDDEN)
    assert beside.sent_held, "the read sent no statement"
    assert (beside.header, beside.columns) == (without.header, without.columns)
    assert without.held and beside.held
    assert beside.sent_held == [True] * len(beside.sent_held), beside.sent_held
    assert "ch;dur=" not in beside.header, beside.header
    assert "out_ch_statements" not in beside.columns, beside.columns


@pytest.mark.parametrize("name", sorted(READERS))
async def test_a_scan_under_the_plain_filter_keeps_its_figures_in_an_org_with_no_labelled_row(
    name: str, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An org that holds no labelled row holds no shadow row: a scan under the plain filter
    reads the same rows whatever the caller is served, and the request reports them."""
    scope_of(PLAIN)
    _labels(monkeypatch, False)
    ran = await _run(READERS[name], monkeypatch)
    assert not ran.held
    # A statement a check runs as private work counts in no request, held or not.
    counted = ran.sent_held.count(False)
    assert counted, ran.sent_held
    assert "ch;dur=" in ran.header, ran.header
    assert int(ran.columns["out_ch_statements"]) == counted, ran.columns
    assert int(ran.columns["out_ch_read_rows"]) == SHOWN * counted, ran.columns


@pytest.mark.parametrize("name", sorted(SCOPED))
async def test_a_scope_that_reads_a_label_set_holds_the_figures_of_its_scan(
    name: str, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scope that reads a label set of the shadow reads that set's rows beside every
    other set's: the worklist holds its figures back by the scope alone, whatever the org
    check answers. Capture expiry reads under no scope: an org whose reader holds such a
    scope holds a label set, and the org check holds it."""
    scope_of(READS_A_SET)
    _labels(monkeypatch, False)
    ran = await _run(SCOPED[name], monkeypatch)
    assert ran.sent_held, "the read sent no statement"
    assert ran.held
    assert ran.sent_held == [True] * len(ran.sent_held), ran.sent_held


@pytest.mark.parametrize("possible", [True, False])
async def test_the_whole_worklist_call_reads_beside_its_ranking_after_the_hold(
    possible: bool, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over two conflicted rows, a requirement and a decision, the call reads past its
    ranking statement: the citing rows, the conflict count, the listed rows' usage, the
    served sum, the run read, the kind states, the page's trust fields and the discussion
    decisions' queue. Where the org may hold a labelled row each goes out held; where it
    holds none each counts."""
    scope_of(PLAIN)
    _labels(monkeypatch, possible)
    ran = await _run(SCOPED["namespace.worklist"], monkeypatch)
    for what, piece in WORKLIST_READS.items():
        sent = [held for held, sql in zip(ran.sent_held, ran.sql, strict=True) if piece in sql]
        assert sent, f"the call did not read {what}"
        assert sent == [possible] * len(sent), (what, sent)


REMOVAL = f"{NS}:r1"
# A scope whose condition leaves out the rows of NS that carry `REMOVAL`.
UNHELD = LabelScope(targets=(NS,), unheld={NS: (REMOVAL,)})


def _row_at_key(namespace: str, *, label_set: int = 0, removed: tuple[str, ...] = ()) -> str:
    """An insert of one live row at `KEY` stored under `namespace`."""
    entries = f"['{NS}#0']" if label_set else "[]"
    removals = "[" + ", ".join(f"'{e}'" for e in removed) + "]"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, label_set_id, input_namespaces, reach_removed, status, "
        f"memory_type) VALUES ('{ORG}', '{namespace}', 'a', '-', '-', '{KEY}', "
        f"'00000000-0000-0000-0000-000000000009', 'Pune', 1, {label_set}, {entries}, "
        f"{removals}, 'active', 'fact')"
    )


# Each world of the recall-echo check: the reader's scope, the rows at `KEY`, and whether
# the fact that names `KEY` is dropped as an echo.
ECHO_WORLDS: dict[str, tuple[LabelScope, list[str], bool]] = {
    "no row at the key": (PLAIN, [], False),
    "a row the caller is served": (PLAIN, [_row_at_key(NS)], True),
    "a row that carries a removal the caller does not hold": (
        UNHELD,
        [_row_at_key(NS, removed=(REMOVAL,))],
        False,
    ),
    "a shadow row of a set the caller reads": (
        READS_A_SET,
        [_row_at_key(SHADOW, label_set=1)],
        True,
    ),
    "a shadow row of a set the caller does not read": (
        READS_A_SET,
        [_row_at_key(SHADOW, label_set=2)],
        False,
    ),
}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("world", sorted(ECHO_WORLDS))
async def test_a_recall_echo_names_a_key_the_caller_is_served(
    world: str, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recall-echo check's lookup, run on clickhouse-local over the production table:
    a fact is dropped for naming a key only where the caller is served a row at it. A row
    the caller is not served, a target row that carries a removal they do not hold or a
    shadow row of a set they do not read, keeps the fact, as no row at the key does."""
    found, rows, echo = ECHO_WORLDS[world]
    scope_of(found)
    _labels(monkeypatch, True)
    monkeypatch.setattr(ch_mod, "_ch", LocalCH(ddl("memory"), *rows))
    with _request():
        state = await _echo_step()
    assert state.skipped_recall_echo == int(echo)
    assert state.extracted_facts == ([] if echo else [ECHO])


class _KeyFound:
    """The run record's store, but for the recall-echo lookup, which finds a live row at
    every key it asks."""

    def __init__(self, store: Any) -> None:
        self.store = store

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        if "SELECT DISTINCT memory_key" in sql:
            return [{"memory_key": k} for k in params["keys"]]
        rows: list[dict[str, Any]] = await self.store.query_all(sql, params, **kw)
        return rows

    async def insert(self, *args: Any, **kw: Any) -> None:
        await self.store.insert(*args, **kw)


@pytest.fixture
def run_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """The run record's store with its gates open, as `test_run_reads_record` sets it up."""
    install_gate_key(monkeypatch)
    yield from recording_store(monkeypatch)


async def test_a_bot_run_records_no_set_the_recall_echo_lookup_s_scope_lets_in(
    run_store: Any, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bot's `memory.set_from_messages` whose every fact is dropped as a recall echo
    serves no row, under a scope that reads set 1 of the shadow, whose entry names `hr`.
    The transport records the call's reads for the bot's run around the handler, as
    `gates` does. Fails when the lookup's scope load notes the shadow's readable sets for
    that record: a reply that served no row then falls back on every set its label scopes
    let in, the run records `hr`, and the run's next write is labelled for it. The lookup
    still holds the request's store figures back."""
    monkeypatch.setitem(SETS, SHADOW, ((1, ("hr#0",)),))
    monkeypatch.setattr(ch_mod, "get_client", lambda: _KeyFound(run_store))
    scope_of(READS_A_SET)
    _labels(monkeypatch, True)
    op = OPERATIONS_BY_NAME["memory.set_from_messages"]
    with _request() as work, request_work.collect_served() as served:
        rec = await run_reads.recording(op, _bot(), ORG, SimpleNamespace(org=ORG), NS)
        assert rec is not None
        state = await _echo_step()
        assert state.skipped_recall_echo == 1 and state.extracted_facts == []
        await run_reads.record_reply(rec, op, NS, served, MemorySetFromMessagesOutput())
    assert _recorded(run_store) == [(NS, 0)]
    assert served.admitted == {}, served.admitted
    assert work.store_parts_withheld


async def _viewer(org: str, namespace: str) -> Caller:
    return Caller("viewer", "")


# Count-only calls that count no kind: one names no kind the server knows, the other a kind
# whose listing role is above the caller's.
NOTHING_COUNTED = {
    "an unknown kind": (["no_such_kind"], None),
    "a kind above the caller's role": (["duplicate"], _viewer),
}


@pytest.mark.parametrize("call", sorted(NOTHING_COUNTED))
async def test_a_bot_run_records_no_set_a_worklist_call_that_reads_nothing_lets_in(
    call: str,
    run_store: Any,
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bot's count-only `namespace.worklist` that counts no kind sends no read that takes
    the namespace's scope, so the handler's load to decide the hold is the only one, under
    a scope that reads set 1 of the shadow, whose entry names `hr`. Fails when that load
    notes the shadow's readable sets for the run's record: a reply that noted no row then
    falls back on every set its label scopes let in, and the run records `hr`. The call
    still holds the request's store figures back."""
    kinds, caller = NOTHING_COUNTED[call]
    if caller is not None:
        monkeypatch.setattr(namespace_worklist, "caller_on", caller)
    monkeypatch.setitem(SETS, SHADOW, ((1, ("hr#0",)),))
    monkeypatch.setattr(ch_mod, "get_client", lambda: run_store)
    scope_of(READS_A_SET)
    _labels(monkeypatch, True)
    op = OPERATIONS_BY_NAME["namespace.worklist"]
    with _request() as work, request_work.collect_served() as served:
        rec = await run_reads.recording(op, _bot(), ORG, SimpleNamespace(org=ORG), NS)
        assert rec is not None
        out = await namespace_worklist.handle_namespace_worklist(
            NamespaceWorklistInput(org=ORG, namespace=NS, count_only=True, kinds=kinds)
        )
        assert out.kinds == [] and out.items == []
        await run_reads.record_reply(rec, op, NS, served, out)
    assert _recorded(run_store) == [(NS, 0)]
    assert served.admitted == {}, served.admitted
    assert work.store_parts_withheld
