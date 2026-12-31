"""The `loom.memory` reads behind `conflicts.list`, `conflicts.propose_revision`,
`memory.proposals`, `memory.dedup_list` and `memory.dedup_collapse`, and a few reads of
other tables that hold labelled rows (`loom.working_memory`, `loom.memory_embeddings`),
locate their rows by the namespace's names, with no key or with a key or id that is no
prefix of the sort key past the namespace. Once parts merge, the granule that holds a
namespace's last rows can hold its derived shadow's first rows, so what such a read reads,
and the `ch` part of `Server-Timing` and the ledger's store figures with it, grows with a
row the caller is not served. Each holds the request's store figures back before its first
statement, or before it builds the condition a statement takes
(`request_work.withhold_store_parts_under`): by its scope where that reads a label column,
and by the org where the org may hold a labelled row. In an org that holds none, a read
under the plain filter keeps them.

A defect these fail on: a reader whose figures differ with a hidden row read beside the
namespace's rows; a reader that sends a statement before the request holds its figures
where the org may hold a labelled row, or under a scope that reads a label set; and a
reader that holds them in an org with no labelled row under the plain filter.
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
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_conflicts import ConflictsListInput, ConflictsProposeRevisionInput
from server.memory.api.models_graph import MemoryDedupCollapseInput, MemoryDedupListInput
from server.memory.api.models_proposals import MemoryProposalsInput
from server.memory.app import conflicts_ops, procedure, proposals_ops, scratchpad
from server.memory.app import dedup as dedup_ops
from server.memory.store import conflicts, dedup, entities, proposals, usage
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
MEMORY_ID = "00000000-0000-0000-0000-000000000001"

# The scopes a reader of NS may hold: the plain filter, and one that reads label set 1 of
# the shadow.
PLAIN = LabelScope(targets=(NS,))
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)

# The rows each statement reads: the namespace's own, and with a hidden row of the shadow
# in the granule at their edge, one more.
SHOWN, WITH_HIDDEN = 3, 4


class Statements:
    """A ClickHouse client that answers no row (a count of 0) and keeps, for each statement,
    whether its figures were kept from the request when it was sent: the request held its
    store figures back, the statement ran as private work, or it ran outside the request.
    Each statement reads `rows` rows of 100 bytes, folded into the request as the client
    folds a statement's summary."""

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


# A read, given the client it reads through; the client is also the process's.
Read = Callable[[Any], Awaitable[Any]]


READERS: dict[str, Read] = {
    # conflicts.list: the chips' keys, the counts, the listing and the backlog split
    "conflicts.list, keys only": lambda ch: conflicts_ops.handle_conflicts_list(
        ConflictsListInput(org=ORG, namespace=NS, keys_only=True)
    ),
    "conflicts.list": lambda ch: conflicts_ops.handle_conflicts_list(
        ConflictsListInput(org=ORG, namespace=NS)
    ),
    "conflicts.list, count only": lambda ch: conflicts_ops.handle_conflicts_list(
        ConflictsListInput(org=ORG, namespace=NS, count_only=True)
    ),
    "conflicts.conflicted_keys": lambda ch: conflicts.conflicted_keys(
        ORG, NS, scope=WHOLE_NAMESPACE, ch=ch
    ),
    "conflicts.count_review": lambda ch: conflicts.count_review(
        ORG, NS, scope=WHOLE_NAMESPACE, ch=ch
    ),
    "conflicts.list_conflicted": lambda ch: conflicts.list_conflicted(
        ORG, NS, scope=WHOLE_NAMESPACE, ch=ch
    ),
    "conflicts.count_conflict_backlog": lambda ch: conflicts.count_conflict_backlog(
        ORG, NS, scope=WHOLE_NAMESPACE, ch=ch
    ),
    "conflicts.ids_in_scope": lambda ch: conflicts.ids_in_scope(
        ch, ORG, NS, [MEMORY_ID], WHOLE_NAMESPACE
    ),
    # conflicts.propose_revision: the target by id, then its peers
    "conflicts.propose_revision": lambda ch: conflicts_ops.handle_conflicts_propose_revision(
        ConflictsProposeRevisionInput(org=ORG, namespace=NS, memory_id=MEMORY_ID)
    ),
    "conflicts.lookup_target": lambda ch: conflicts.lookup_target(
        ORG, NS, MEMORY_ID, scope=WHOLE_NAMESPACE, ch=ch
    ),
    # memory.proposals: the listing, the count, and the condition every read of the pending
    # proposals takes
    "memory.proposals": lambda ch: proposals_ops.handle_memory_proposals(
        MemoryProposalsInput(org=ORG, namespace=NS)
    ),
    "memory.proposals, count only": lambda ch: proposals_ops.handle_memory_proposals(
        MemoryProposalsInput(org=ORG, namespace=NS, count_only=True)
    ),
    "proposals._pending": lambda ch: proposals._pending(
        ORG, NS, prefix="", tags=[], keys=[], scope=WHOLE_NAMESPACE
    ),
    "proposals.locate_pending": lambda ch: proposals.locate_pending(
        ch, ORG, NS, prefix="", tags=[], keys=[], scope=WHOLE_NAMESPACE, cap=5
    ),
    "proposals.count_deleted_captures": lambda ch: proposals.count_deleted_captures(
        ch, ORG, NS, scope=WHOLE_NAMESPACE, captures_of="", since=0
    ),
    # memory.dedup_list and memory.dedup_collapse
    "memory.dedup_list": lambda ch: dedup_ops.handle_memory_dedup_list(
        MemoryDedupListInput(org=ORG, namespace=NS)
    ),
    "dedup.find_duplicate_clusters": lambda ch: dedup.find_duplicate_clusters(ORG, NS, ch=ch),
    "memory.dedup_collapse": lambda ch: dedup_ops.handle_memory_dedup_collapse(
        MemoryDedupCollapseInput(org=ORG, namespace=NS)
    ),
    "dedup.find_duplicate_pairs": lambda ch: dedup.find_duplicate_pairs(ORG, NS, ch=ch),
    # run.complete's report: the keys it names, by key across the namespace's writers
    "usage.live_memories_by_key": lambda ch: usage.live_memories_by_key(
        ch, ORG, NS, ["k"], scope=WHOLE_NAMESPACE
    ),
    # a search's and memory.ask's scratchpad: a run's blocks, then the session's
    "scratchpad.load": lambda ch: scratchpad.load(
        ORG, NS, "a", "-", "s1", "r1", max_chars=1000, ch=ch
    ),
    # procedure.match's goal axis and a search's entities, by key across the writers
    "procedure._load_key_embeddings": lambda ch: procedure._load_key_embeddings(
        ORG, {NS: ["procedure_k"]}
    ),
    "entities.row_entities": lambda ch: entities.row_entities(
        ch, org=ORG, namespaces=[NS], keys=["k"], scope=WHOLE_NAMESPACE
    ),
}


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope of NS is the one given, on the targets asked, under
    the ClickHouse memory authority."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    conflicts_ops.reset_conflicts_count_cache()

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
    conflicts_ops.reset_conflicts_count_cache()
    client = Statements(rows)
    monkeypatch.setattr(ch_mod, "_ch", client)
    with _request() as work:
        await read(client)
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
    if not all(ran.sent_held):
        assert "ch;dur=" in ran.header, ran.header
        assert int(ran.columns["out_ch_statements"]) > 0, ran.columns


@pytest.mark.parametrize("name", sorted(READERS))
async def test_a_scope_that_reads_a_label_set_holds_the_figures_of_its_scan(
    name: str, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scope that reads a label set of the shadow reads that set's rows beside every
    other set's: the request holds its figures back by the scope alone, whatever the org
    check answers."""
    scope_of(READS_A_SET)
    _labels(monkeypatch, False)
    ran = await _run(READERS[name], monkeypatch)
    assert ran.held
    assert ran.sent_held == [True] * len(ran.sent_held), ran.sent_held
