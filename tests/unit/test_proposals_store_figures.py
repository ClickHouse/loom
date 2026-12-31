"""`memory.proposals` scans its namespace. A proposal's status is no part of the sort key, so
the listing, its counts and its comparison of equal text read the rows under the names of the
caller's label scope (`proposals._pending`) and apply the label condition to them after. The
rows and bytes each statement reads grow with a proposal the caller is not served: a shadow's
row of a label set it does not read, or, under the plain filter, a shadow's row in the granule
at the edge of the namespace's rows once the parts merge. So `Server-Timing` and the request's
ledger row would tell such a row from no row if the request kept its store figures. The handler
decides them by the scope those reads render, before its first statement, the Postgres
authority's wait for the queue's rows included (`request_work.decided_scope`): a scope whose
condition reads a label column holds them back, and the plain filter holds them back where the
org may hold a labelled row.

A defect these fail on: a listing or a count whose `Server-Timing` or ledger figures differ
between two worlds that differ by one proposal the caller is not served; a statement sent
before the request decided; a read that fails and leaves its figures on the answer; a plain
filter that keeps them in an org that may hold a labelled row, or holds them back in one that
holds none; and a hold or an org check outside a request or in private work.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from server.core import label_scope, pg, request_work
from server.core.diagnostics import private_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.memory.api.models_proposals import MemoryProposalsInput
from server.memory.app import proposals, proposals_ops
from server.memory.app.search import pg_validation
from server.memory.domain.proposal_policy import ProposalPolicy
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, summarized

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)

# A scope that reads the shadow's label set 1, beside a row of set 2 it does not read.
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
# A scope that leaves out the namespace's rows carrying a removal the caller does not hold.
LEAVES_REMOVED_OUT = LabelScope(targets=(NS,), unheld={NS: ("other",)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))

LISTING = MemoryProposalsInput(org=ORG, namespace=NS)
COUNT = MemoryProposalsInput(org=ORG, namespace=NS, count_only=True)
# A writer's own captures: the waiting and expiring count, and the corrected one beside it.
MINE = MemoryProposalsInput(org=ORG, namespace=NS, mine=True, count_only=True, corrected=True)
ASKED = {"listing": LISTING, "count": COUNT, "mine": MINE}


class _FiguresCH:
    """A ClickHouse client whose every statement reads one row more in the world with the
    proposal the caller is not served, and answers no row: the label condition leaves that
    row out after reading it. Each statement's summary is folded into the request as the
    client folds it, and whether the request held its figures back when it was sent is
    noted. With `fails`, each statement raises once it has read."""

    def __init__(self, hidden: bool, *, fails: bool = False) -> None:
        self.hidden, self.fails = hidden, fails
        self.held: list[bool] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.held.append(request_work.store_parts_withheld())
        read = 1 + int(self.hidden)
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 4096 * read, "elapsed_ns": 1_000_000}
        )
        if self.fails:
            raise RuntimeError("the statement failed")
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        await self.query_all(sql, params)
        return None


@pytest.fixture(autouse=True)
def manual_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """The namespace's policy, read beside the listing, answered as the default, for a
    caller that writes as an actor, whose captures a `mine` listing holds."""

    async def policy(*_: Any, **__: Any) -> ProposalPolicy:
        return ProposalPolicy()

    monkeypatch.setattr(proposals, "policy_for", policy)
    monkeypatch.setattr(proposals_ops, "deciding_actor", lambda: "human:ana")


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
    """Install a loader whose scope is the one given, on the targets asked."""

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


@dataclasses.dataclass
class _Request:
    """What one request of `memory.proposals` left: its answer, or the error it raised,
    its `Server-Timing`, its ledger row's work columns, and whether it had held its figures
    back when each statement was sent."""

    answer: Any
    timing: str
    ledger: dict[str, str]
    held: list[bool]


async def _ask(asked: MemoryProposalsInput, ch: Any, monkeypatch: pytest.MonkeyPatch) -> _Request:
    monkeypatch.setattr(proposals_ops, "get_client", lambda: ch)
    with _request() as bag:
        try:
            answer: Any = (await proposals_ops.handle_memory_proposals(asked)).model_dump()
        except RuntimeError as e:
            answer = repr(e)
        timing = server_timing_header(1, narrowed=False)
    return _Request(answer, timing, request_work_columns(bag), list(getattr(ch, "held", [])))


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("asked", list(ASKED.values()), ids=list(ASKED))
@pytest.mark.parametrize(
    "scope", [READS_A_SET, LEAVES_REMOVED_OUT], ids=["reads a set", "leaves removed rows out"]
)
async def test_a_proposal_the_scope_leaves_out_leaves_the_figures_as_no_proposal(
    asked: MemoryProposalsInput,
    scope: LabelScope,
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under a scope whose condition reads a label column, every statement is sent with the
    figures held back, and the answer, `Server-Timing` and the ledger row's figures are the
    same with and without the proposal the scope leaves out, even where this replica's check
    of the org has seen no labelled row yet."""
    asked_orgs = org_labels(False)
    scope_of(scope)
    alone = await _ask(asked, _FiguresCH(False), monkeypatch)
    beside = await _ask(asked, _FiguresCH(True), monkeypatch)
    assert alone.answer == beside.answer
    assert alone.ledger == beside.ledger
    assert alone.timing == beside.timing == "app;dur=1"
    assert alone.held and all(alone.held + beside.held), (alone.held, beside.held)
    assert asked_orgs == []


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("asked", list(ASKED.values()), ids=list(ASKED))
@pytest.mark.parametrize(
    "possible", [True, False], ids=["org may hold a labelled row", "org holds none"]
)
async def test_the_plain_filter_decides_by_the_org_check(
    asked: MemoryProposalsInput,
    possible: bool,
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plain filter names no shadow, but a granule at the edge of the namespace's rows
    can hold rows of a derived shadow sorted beside it: the figures are held back before the
    first statement where the org may hold a labelled row, and kept where it holds none, in
    which no row is hidden from any reader."""
    asked_orgs = org_labels(possible)
    scope_of(PLAIN)
    done = await _ask(asked, _FiguresCH(True), monkeypatch)
    assert done.held and set(done.held) == {possible}, done.held
    if possible:
        assert done.timing == "app;dur=1"
        assert "out_ch_statements" not in done.ledger
    else:
        assert done.timing.startswith("app;dur=1, ch;")
        assert done.ledger["out_ch_statements"] == str(len(done.held))
    assert set(asked_orgs) == {ORG}


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("asked", list(ASKED.values()), ids=list(ASKED))
async def test_a_read_that_fails_leaves_no_figures_on_the_error(
    asked: MemoryProposalsInput,
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scope decides before the first statement, so a statement that read and then
    failed answers an error that carries no figures either, with or without the proposal
    the scope leaves out."""
    org_labels(False)
    scope_of(READS_A_SET)
    alone = await _ask(asked, _FiguresCH(False, fails=True), monkeypatch)
    beside = await _ask(asked, _FiguresCH(True, fails=True), monkeypatch)
    assert alone.answer == beside.answer == repr(RuntimeError("the statement failed"))
    assert alone.held == beside.held and alone.held and all(alone.held), alone.held
    assert alone.ledger == beside.ledger
    assert alone.timing == beside.timing == "app;dur=1"


@pytest.mark.parametrize("asked", list(ASKED.values()), ids=list(ASKED))
@pytest.mark.parametrize(
    ("scope", "possible"),
    [(READS_A_SET, False), (PLAIN, True), (PLAIN, False)],
    ids=["reads a set", "plain, org may hold a labelled row", "plain, org holds none"],
)
async def test_under_postgres_the_scope_decides_before_the_wait_for_the_queue(
    asked: MemoryProposalsInput,
    scope: LabelScope,
    possible: bool,
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the listing first waits for the queue's memory rows
    under every name the scope reads, a shadow's among them (`pg_validation.admit_review_rows`):
    the scope has decided before that wait, by the same rule as on ClickHouse."""
    waited: list[tuple[list[str], bool]] = []

    async def admit(org: str, names: list[str], **_: Any) -> bool:
        waited.append((list(names), request_work.store_parts_withheld()))
        request_work.note_pg_statement(1.0)
        return False

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_validation, "admit_review_rows", admit)
    org_labels(possible)
    scope_of(scope)
    withheld = scope is not PLAIN or possible
    done = await _ask(asked, _FiguresCH(True), monkeypatch)
    assert [held for _, held in waited] == [withheld]
    assert set(done.held) == {withheld}
    assert ("pg;" in done.timing) is not withheld


@pytest.mark.usefixtures("clickhouse_authority")
async def test_outside_a_request_and_in_private_work_nothing_is_held_or_asked(
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked_orgs = org_labels(True)
    scope_of(PLAIN)
    monkeypatch.setattr(proposals_ops, "get_client", lambda: _FiguresCH(True))
    for asked in ASKED.values():
        await proposals_ops.handle_memory_proposals(asked)
    work = request_work.RequestWork()
    with request_work.bind(work), private_work():
        for asked in ASKED.values():
            await proposals_ops.handle_memory_proposals(asked)
    assert not work.store_parts_withheld
    assert asked_orgs == []


HIDDEN = "hidden " + "h" * 4000


def _proposal(namespace: str, label_set: int, key: str, mid: str, value: str) -> str:
    """One pending proposal's values, written at a fixed time so both worlds answer it
    alike."""
    entries = f"['{NS}#0']" if label_set else "[]"
    return (
        f"('{ORG}', '{namespace}', 'a', '-', '-', '{key}', '{mid}', '{value}', 1, "
        f"{label_set}, {entries}, 'proposed', 'semantic', '2026-01-02 03:04:05', "
        "'2026-01-02 03:04:05')"
    )


def _proposals(*rows: str) -> str:
    """The proposals as one insert, so their rows share one part and one granule."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, label_set_id, input_namespaces, status, memory_type, "
        "created_at, updated_at) VALUES " + ", ".join(rows)
    )


SERVED = _proposal(NS, 0, "served", "00000000-0000-0000-0000-000000000001", "a proposal")
HIDDEN_ROW = _proposal(SHADOW, 2, "hidden", "00000000-0000-0000-0000-000000000002", HIDDEN)


class _SummedCH:
    """A ClickHouse client over clickhouse-local that runs `setup` before each read and
    folds each statement's read rows and bytes into the request, as the server's client
    folds a statement's response summary. Its time is fixed, so two worlds that read the
    same rows report alike."""

    def __init__(self, *setup: str) -> None:
        self.setup = list(setup)
        self.read_rows: list[int] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        rows, summary = summarized(self.setup, sql, params)
        self.read_rows.append(summary["read_rows"])
        request_work.note_ch_summary({**summary, "elapsed_ns": 1_000_000})
        return rows

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("asked", [LISTING, COUNT], ids=["listing", "count"])
@pytest.mark.parametrize(
    ("scope", "possible"),
    [(READS_A_SET, False), (PLAIN, True)],
    ids=["reads a set", "plain, org may hold a labelled row"],
)
async def test_a_hidden_proposal_grows_the_rows_read_and_leaves_the_answer_and_headers_alike(
    asked: MemoryProposalsInput,
    scope: LabelScope,
    possible: bool,
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two worlds on clickhouse-local over the production tables: the namespace's one
    served proposal alone, and the same beside a shadow's proposal of a label set the
    caller does not read, written in the same insert. The scan reads that row in both
    scopes: under the one that reads set 1 it names the shadow and tests the set after,
    and under the plain filter the row shares the granule of the namespace's row. The
    answer is the same, and so are `Server-Timing` and the ledger row's figures."""

    async def no_usage(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(proposals_ops, "_usage_counts", no_usage)
    org_labels(possible)
    scope_of(scope)
    tables = (ddl("memory"), ddl("memory_versions"), ddl("agent_runs"), ddl("knowledge_suites"))
    worlds = {"alone": [SERVED], "beside a hidden proposal": [SERVED, HIDDEN_ROW]}
    done: dict[str, _Request] = {}
    read_rows: dict[str, int] = {}
    for world, rows in worlds.items():
        ch = _SummedCH(*tables, _proposals(*rows))
        done[world] = await _ask(asked, ch, monkeypatch)
        read_rows[world] = sum(ch.read_rows)
    alone, beside = done["alone"], done["beside a hidden proposal"]
    # Why the figures are held back: the hidden proposal is read.
    assert read_rows["beside a hidden proposal"] > read_rows["alone"], read_rows
    assert alone.answer == beside.answer
    if asked.count_only:
        assert alone.answer["total"] == 1
    else:
        assert [p["memory_key"] for p in alone.answer["proposals"]] == ["served"]
    assert alone.ledger == beside.ledger
    assert alone.timing == beside.timing == "app;dur=1"
