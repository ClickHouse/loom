"""`namespace.worklist` reads a namespace's rows by its names, with no key or id to find:
the ranking statement (`worklist.ranked`), the curator's citing rows, the open-conflict
count and the listers' reads of the other tables. Capture expiry, which a
`memory.set_from_messages` extracted in its request runs before the capture writes, reads
the writer's waiting captures by the namespace's name and the writer
(`proposals.capture_queue`), no prefix of the sort key past the namespace. Once parts merge,
the granule that holds a namespace's last rows can hold its derived shadow's first rows, so
the rows and bytes such a read takes, and the `ch` part of `Server-Timing` and the ledger's
store figures with them, grow with a row the caller is not served. Each request holds its
store figures back before its first such statement: by its scope where that reads a label
column, and by the org where the org may hold a labelled row. In an org that holds none, a
read under the plain filter keeps them.

A defect these fail on: a worklist or a capture expiry whose figures differ with a hidden
row read beside the namespace's rows; one that sends a statement before the request holds
its figures where the org may hold a labelled row, or under a scope that reads a label set;
and one that holds them in an org with no labelled row under the plain filter.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest

import server.core.ch as ch_mod
from server.core import diagnostics, label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.core.ttl_cache import clear_all
from server.identity.api.models_worklist import NamespaceWorklistInput
from server.identity.app import namespace_worklist
from server.memory.app import capture_review
from server.memory.store import proposals
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
WRITER = "human:ann"

# The scopes a reader of NS may hold: the plain filter, and one that reads label set 1 of
# the shadow.
PLAIN = LabelScope(targets=(NS,))
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)

# The rows each statement reads: the namespace's own, and with a hidden row of the shadow
# in the granule at their edge, one more.
SHOWN, WITH_HIDDEN = 3, 4


class Statements:
    """A ClickHouse client that answers no row and keeps, for each statement, whether its
    figures were kept from the request when it was sent: the request held its store
    figures back, the statement ran as private work, or it ran outside the request. Each
    statement reads `rows` rows of 100 bytes, folded into the request as the client folds a
    statement's summary."""

    def __init__(self, rows: int) -> None:
        self.rows = rows
        self.held: list[bool] = []

    def _sent(self) -> None:
        kept = request_work.store_parts_withheld() or diagnostics.codes_only()
        self.held.append(kept or not request_work.in_request())
        request_work.note_ch_summary(
            {"read_rows": self.rows, "read_bytes": 100 * self.rows, "elapsed_ns": 4_000_000}
        )

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self._sent()
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self._sent()
        return None

    async def query_columns(self, sql: str, params: Any = None, **_: Any) -> dict[str, list[Any]]:
        self._sent()
        return {}


Read = Callable[[], Awaitable[Any]]


def _worklist(**kw: Any) -> Read:
    return lambda: namespace_worklist.handle_namespace_worklist(
        NamespaceWorklistInput(org=ORG, namespace=NS, **kw)
    )


# The reads under the request's label scope of NS.
SCOPED: dict[str, Read] = {
    # every kind the caller may list, each counted and listed
    "namespace.worklist": _worklist(),
    # a badge's call: the memory-row kinds alone, counted
    "namespace.worklist, count only": _worklist(
        count_only=True, kinds=["conflict", "evidence_changed"]
    ),
    # a count asked right after a decision, read sequentially
    "namespace.worklist, fresh": _worklist(fresh=True, kinds=["conflict"]),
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


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope of NS is the one given, on the targets asked, under
    the ClickHouse memory authority, with a writer the capture expiry runs for."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(capture_review, "writer_actor", lambda fallback="": WRITER)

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
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


@dataclasses.dataclass
class Figures:
    """What one request reported: whether it held its store figures back, whether each
    statement was sent held, its `Server-Timing` and its ledger row's work columns."""

    held: bool
    sent_held: list[bool]
    header: str
    columns: dict[str, str]


async def _run(read: Read, monkeypatch: pytest.MonkeyPatch, rows: int = SHOWN) -> Figures:
    """`read` in a request of its own, each statement reading `rows` rows."""
    clear_all()
    client = Statements(rows)
    monkeypatch.setattr(ch_mod, "_ch", client)
    with _request() as work:
        await read()
        header = server_timing_header(1, narrowed=False)
    return Figures(work.store_parts_withheld, client.held, header, request_work_columns(work))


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
