"""The `loom.memory` reads behind `conflicts.list`, `conflicts.propose_revision`,
`memory.proposals`, `memory.dedup_list`, `memory.dedup_collapse` and `memory.health`, and a
few reads of other tables that hold labelled rows or a shadow's events
(`loom.working_memory`, `loom.memory_embeddings`, `loom.memory_usage_events`), locate their
rows by the namespace's names, with no key or with a key or id that is no prefix of the sort
key past the namespace. Once parts merge, the granule that holds a namespace's last rows can
hold its derived shadow's first rows, so what such a read reads, and the `ch` part of
`Server-Timing` and the ledger's store figures with it, grows with a row the caller is not
served. Each holds the request's store figures back before its first statement, or before
it builds the condition a statement takes (`request_work.withhold_store_parts_under`): by
its scope where that reads a label column, and by the org where the org may hold a
labelled row. A read that takes the rows whatever its caller reads holds by the org alone
(`request_work.withhold_store_parts_in`). In an org that holds none, a read under the plain
filter keeps them. Under the Postgres authority, the reads that come before a scan, or
stand in for it, hold first too.

`conflicts_ops._review_counts_cached` keeps the conflict counts per scope, caller and
audience, and a decision anywhere in the namespace drops them, a decision on a row the
caller cannot read among them, so whether a call reads the counts or is answered from the
cache follows such rows. The hold is decided before the cache is looked in: a count the
cache answers holds the figures back as the read that filled it did. `memory.health` decides
once, before any of its parts starts, so no part reads before the hold is decided, and a
label scope that cannot be loaded refuses the call before its first statement.

A defect these fail on: a reader whose figures differ with a hidden row read beside the
namespace's rows; a reader that sends a statement on such a table, or calls the Postgres
read, before the request holds its figures where the org may hold a labelled row, or under a
scope that reads a label set; a reader that holds them in an org with no labelled row under
the plain filter; a `memory.health` one of whose statements returns and whose next step
fails, leaving the statement's figures on the request, or whose label scope cannot be loaded
and which still sends a statement or answers; a `conflicts.list` `count_only` call or
`memory.health` call answered from the count cache whose figures differ from those of the
call that read the counts; and a `count_only` call the cache answers although the label
scope cannot be loaded.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, suppress
from types import SimpleNamespace
from typing import Any

import pytest

import server.core.ch as ch_mod
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import diagnostics, label_scope, pg, request_work
from server.core.event_source import STORE_PARTS_WITHHELD
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.core.ttl_cache import clear_all
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_admin import MemoryHealthInput
from server.memory.api.models_conflicts import ConflictsListInput, ConflictsProposeRevisionInput
from server.memory.api.models_graph import MemoryDedupCollapseInput, MemoryDedupListInput
from server.memory.api.models_proposals import MemoryProposalsInput
from server.memory.app import (
    capture_review,
    conflicts_ops,
    health,
    procedure,
    proposals_ops,
    scratchpad,
)
from server.memory.app import dedup as dedup_ops
from server.memory.app.search import pg_validation
from server.memory.store import (
    conflicts,
    dedup,
    entities,
    pg_memory,
    pg_working_memory,
    proposals,
    usage,
)
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
MEMORY_ID = "00000000-0000-0000-0000-000000000001"
PEER_ID = "00000000-0000-0000-0000-000000000002"

# The scopes a reader of NS may hold: the plain filter, and one that reads label set 1 of
# the shadow.
PLAIN = LabelScope(targets=(NS,))
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)

# The rows each statement reads: the namespace's own, and with a hidden row of the shadow
# in the granule at their edge, one more.
SHOWN, WITH_HIDDEN = 3, 4

# The tables a hidden row sorts in: `loom.memory`, the tables that copy its rows or record
# events under the name a row is stored in (`loom.memory_embeddings`,
# `loom.memory_usage_events`), and `loom.working_memory`. A read of another table, such as
# the namespace directory a handler reads to learn whose captures its caller sees, takes no
# such row.
LABELLED = ("loom.memory", "loom.working_memory")


class Statements:
    """A ClickHouse client that answers no row (a count of 0) and keeps, for each statement,
    whether its figures were kept from the request when it was sent: the request held its
    store figures back, the statement ran as private work, or it ran outside the request.
    Each statement reads `rows` rows of 100 bytes, folded into the request as the client
    folds a statement's summary."""

    def __init__(self, rows: int) -> None:
        self.rows = rows
        self.sent: list[tuple[str, bool]] = []

    def _sent(self, sql: str) -> None:
        kept = request_work.store_parts_withheld() or diagnostics.codes_only()
        self.sent.append((sql, kept or not request_work.in_request()))
        request_work.note_ch_summary(
            {"read_rows": self.rows, "read_bytes": 100 * self.rows, "elapsed_ns": 4_000_000}
        )

    @property
    def held(self) -> list[bool]:
        """For each statement that reads a table a hidden row sorts in, whether it went out
        held."""
        return [held for sql, held in self.sent if any(t in sql for t in LABELLED)]

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self._sent(sql)
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self._sent(sql)
        return None


# A read, given the client it reads through; the client is also the process's.
Read = Callable[[Any], Awaitable[Any]]


async def _peers(ch: Any) -> Any:
    """`conflicts.revision_rows` past its target, found with one peer: the read of the
    target and its peers, which no hold of `lookup_target` comes before."""

    async def found(*_: Any, **__: Any) -> conflicts.ConflictTarget:
        return conflicts.ConflictTarget(
            memory_id=MEMORY_ID, conflict_with=(PEER_ID,), status="conflicted"
        )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(conflicts, "lookup_target", found)
        return await conflicts.revision_rows(
            ORG, NS, MEMORY_ID, peer_id=None, scope=WHOLE_NAMESPACE, ch=ch
        )


async def _newest(ch: Any) -> Any:
    """The pick of the served-reads and credit steps, under the reader's label."""
    label = await label_scope.scope(ORG, [NS])
    return await usage.newest_key_ids(
        ORG,
        {NS: ["k"]},
        scope=WHOLE_NAMESPACE,
        agent=None,
        user_id=None,
        session_id=None,
        session_ids=[],
        run_id=None,
        label=label,
        ch=ch,
    )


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
    "conflicts.revision_rows, the peers": _peers,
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
    # the served-reads and credit steps' pick, and the reads of a row's usage events by
    # the name it is stored under and its id
    "usage.newest_key_ids": _newest,
    "usage.rejection_count": lambda ch: usage.rejection_count(ORG, NS, MEMORY_ID, ch=ch),
    "usage.evidence_recorded_by": lambda ch: usage.evidence_recorded_by(
        ORG, [(NS, MEMORY_ID)], "a", ch=ch
    ),
    "usage.session_signals": lambda ch: usage.session_signals(
        ORG, [NS], [MEMORY_ID], ["r1"], ch=ch
    ),
    # a search's and memory.ask's scratchpad: a run's blocks, then the session's; and the
    # session's alone, for a call that names no run
    "scratchpad.load": lambda ch: scratchpad.load(
        ORG, NS, "a", "-", "s1", "r1", max_chars=1000, ch=ch
    ),
    "scratchpad.load, a session's blocks": lambda ch: scratchpad.load(
        ORG, NS, "a", "-", "s1", None, max_chars=1000, ch=ch
    ),
    # procedure.match's goal axis and a search's entities, by key across the writers
    "procedure._load_key_embeddings": lambda ch: procedure._load_key_embeddings(
        ORG, {NS: ["procedure_k"]}
    ),
    "entities.row_entities": lambda ch: entities.row_entities(
        ch, org=ORG, namespaces=[NS], keys=["k"], scope=WHOLE_NAMESPACE
    ),
    # memory.health: the live rows, the event refs, the upstream edges and the conflicted
    # count beside them
    "memory.health": lambda ch: health.handle_memory_health(
        MemoryHealthInput(org=ORG, namespace=NS)
    ),
}

# The readers that take the rows whatever their caller reads: they hold by the org alone.
ORG_ONLY = {"usage.rejection_count", "usage.evidence_recorded_by", "usage.session_signals"}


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


@pytest.mark.parametrize("name", sorted(set(READERS) - ORG_ONLY))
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


class _FailsAfter(Statements):
    """A `Statements` whose every statement returns, folding its figures into the request,
    and whose next step fails."""

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self._sent(sql)
        raise RuntimeError("the step after the statement failed")


@pytest.mark.parametrize(
    ("scope", "possible"), [(PLAIN, True), (READS_A_SET, False)], ids=["labels_may_be", "a_set"]
)
async def test_memory_health_that_fails_after_a_statement_leaves_no_figure(
    scope: LabelScope,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`memory.health` decides its hold before any of its parts starts, not through the
    conflicted count, here unread with no statement: the live rows' statement, which read a
    hidden row, returns and the step after it fails, as does every other part's, and the
    failed request's ledger row and `Server-Timing` carry the figures of none of the
    statements it sent."""

    async def unread(org: str, namespace: str) -> None:
        return None

    scope_of(scope)
    _labels(monkeypatch, possible)
    monkeypatch.setattr(health, "conflicted_count", unread)
    clear_all()
    client = _FailsAfter(WITH_HIDDEN)
    monkeypatch.setattr(ch_mod, "_ch", client)
    with _request() as work:
        with pytest.raises(RuntimeError):
            await health.handle_memory_health(MemoryHealthInput(org=ORG, namespace=NS))
        header = server_timing_header(1, narrowed=False)
        columns = request_work_columns(work)
    assert client.held, "the live rows sent no statement"
    assert "ch;dur=" not in header, header
    assert "out_ch_statements" not in columns, columns


async def _unreadable(org: str, targets: tuple[str, ...] | None) -> LabelScope:
    """A label scope loader whose org's label state cannot be read: like the store's, it
    yields to the loop before the read fails, so a task scheduled before it runs first."""
    await asyncio.sleep(0)
    raise LabelStateUnavailable


@pytest.mark.parametrize("events_only", [False, True], ids=["memory.health", "events_only"])
async def test_memory_health_whose_label_scope_cannot_be_loaded_refuses_before_any_statement(
    events_only: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A label state that cannot be read leaves the hold undecided: `memory.health` refuses
    before any of its parts starts, the identity pass among them, so the refusal carries no
    figure. A part that read first would leave its figures on the refusal, or on an answer
    where the parts that load the scope catch the failure."""
    started: list[str] = []
    identity = health._identity

    async def noted(org: str, namespace: str) -> Any:
        started.append(namespace)
        return await identity(org, namespace)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", _unreadable)
    monkeypatch.setattr(health, "_identity", noted)
    clear_all()
    conflicts_ops.reset_conflicts_count_cache()
    client = Statements(WITH_HIDDEN)
    monkeypatch.setattr(ch_mod, "_ch", client)
    with _request() as work:
        with pytest.raises(LabelStateUnavailable):
            await health.handle_memory_health(
                MemoryHealthInput(org=ORG, namespace=NS, events_only=events_only)
            )
        header = server_timing_header(1, narrowed=False)
        columns = request_work_columns(work)
    assert started == [], "the identity pass started before the hold was decided"
    assert client.sent == []
    assert "ch;dur=" not in header, header
    assert "out_ch_statements" not in columns, columns


# The one statement `kept_counts` lets `memory.health`'s event fields send.
EVENT_REFS = "SELECT count() FROM loom.memory_event_refs"


@pytest.fixture
def kept_counts(monkeypatch: pytest.MonkeyPatch) -> Statements:
    """One client for every request, an empty count cache kept from here on, and a caller
    whose namespace is its own. Of `memory.health`'s parts beside the conflicted count, the
    event fields send one statement of their own on each call (`EVENT_REFS`), on a table
    whose rows follow hidden memories too, which only the request's hold keeps out of its
    figures; the others answer empty with no read."""
    client = Statements(WITH_HIDDEN)

    async def own(org: str, namespace: str) -> str | None:
        return None

    async def no_events(org: str, namespace: str) -> dict[str, Any]:
        await client.query_all(EVENT_REFS)
        return {}

    async def no_upstream(*_: Any, **__: Any) -> Any:
        return SimpleNamespace(flagged=0, lower_bound=False, edges=0)

    async def no_identity(org: str, namespace: str) -> None:
        return None

    monkeypatch.setattr(ch_mod, "_ch", client)
    monkeypatch.setattr(capture_review, "visible_to", own)
    monkeypatch.setattr(health, "_event_fields", no_events)
    monkeypatch.setattr(health, "count_upstream_flagged", no_upstream)
    monkeypatch.setattr(health, "_identity", no_identity)
    clear_all()
    conflicts_ops.reset_conflicts_count_cache()
    return client


async def _badge() -> Any:
    """A badge's `conflicts.list` with `count_only`."""
    return await conflicts_ops.handle_conflicts_list(
        ConflictsListInput(org=ORG, namespace=NS, count_only=True)
    )


async def _events_health() -> Any:
    """`memory.health` with `events_only`, which reads no live row: the conflicted count,
    and the event fields' statement on each call."""
    return await health.handle_memory_health(
        MemoryHealthInput(org=ORG, namespace=NS, events_only=True)
    )


async def _held(*calls: Callable[[], Awaitable[Any]]) -> tuple[bool, str, dict[str, str]]:
    """Whether one request that makes `calls` in turn held its store figures back, its
    `Server-Timing` and its ledger row's work columns."""
    with _request() as work:
        for call in calls:
            await call()
        header = server_timing_header(1, narrowed=False)
    return work.store_parts_withheld, header, request_work_columns(work)


@pytest.mark.parametrize("call", [_badge, _events_health], ids=["count_only", "memory.health"])
@pytest.mark.parametrize(
    ("scope", "possible"), [(PLAIN, True), (READS_A_SET, False)], ids=["labels_may_be", "a_set"]
)
async def test_a_count_the_cache_answers_holds_its_figures_as_the_read_that_filled_it(
    call: Callable[[], Awaitable[Any]],
    scope: LabelScope,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    kept_counts: Statements,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first request reads the counts and fills the cache; a second makes the same call
    twice, each answered from the cache with no count statement. Both requests hold their
    store figures back, so they answer the same `Server-Timing` and ledger row, with no
    figure of the counts or of any other statement they sent."""
    scope_of(scope)
    _labels(monkeypatch, possible)

    def counts() -> list[str]:
        return [sql for sql, _ in kept_counts.sent if sql != EVENT_REFS]

    read = await _held(call)
    counted = counts()
    cached = await _held(call, call)
    assert counted, "the first call read no count"
    assert counts() == counted, "a call after the first read the counts"
    assert read == cached == (True, "app;dur=1", {STORE_PARTS_WITHHELD: "true"})


async def test_a_count_in_the_cache_refuses_when_the_label_scope_cannot_be_loaded(
    scope_of: Callable[[LabelScope], None],
    kept_counts: Statements,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A badge's counts in the cache, then a label state that cannot be read: the next
    `count_only` call refuses as a miss does, rather than answer from the cache with its
    hold undecided."""
    scope_of(PLAIN)
    _labels(monkeypatch, True)
    await _held(_badge)
    monkeypatch.setattr(label_scope, "_loader", _unreadable)
    with _request(), pytest.raises(LabelStateUnavailable):
        await _badge()


class _Refused(Exception):
    """The wait for owed deliveries refusing, which ends the request before its scan."""


@pytest.fixture
def under_postgres(
    scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> list[bool]:
    """The Postgres memory authority, its reads stubbed: each notes whether the request
    held its store figures back when it was called. The wait for owed deliveries refuses,
    so a request that reaches it answers the refusal, whose figures are the wait's."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    seen: list[bool] = []

    async def wait(*_: Any, **__: Any) -> bool:
        seen.append(request_work.store_parts_withheld())
        raise _Refused

    async def no_rows(*_: Any, **__: Any) -> list[Any]:
        seen.append(request_work.store_parts_withheld())
        return []

    monkeypatch.setattr(pg_validation, "admit_review_rows", wait)
    monkeypatch.setattr(pg_memory, "revision_heads", no_rows)
    monkeypatch.setattr(pg_memory, "newest_live_ids", no_rows)
    monkeypatch.setattr(pg_working_memory, "run_blocks", no_rows)
    monkeypatch.setattr(pg_working_memory, "session_blocks", no_rows)
    return seen


# Each read under Postgres whose first statement is the authority's: the wait before a
# listing's scan, the target's and its peers' heads, a run's and a session's blocks, and
# the served-reads and credit steps' pick.
PG_READERS: dict[str, Callable[[], Awaitable[Any]]] = {
    "memory.dedup_list": lambda: dedup_ops.handle_memory_dedup_list(
        MemoryDedupListInput(org=ORG, namespace=NS)
    ),
    "memory.proposals": lambda: proposals_ops.handle_memory_proposals(
        MemoryProposalsInput(org=ORG, namespace=NS)
    ),
    "conflicts.propose_revision": lambda: conflicts_ops.handle_conflicts_propose_revision(
        ConflictsProposeRevisionInput(org=ORG, namespace=NS, memory_id=MEMORY_ID)
    ),
    "scratchpad.load": lambda: scratchpad.load(ORG, NS, "a", "-", "s1", "r1", max_chars=1000),
    "scratchpad.load, a session's blocks": lambda: scratchpad.load(
        ORG, NS, "a", "-", "s1", None, max_chars=1000
    ),
    "usage.newest_key_ids": lambda: _newest(None),
}


async def _run_pg(read: Callable[[], Awaitable[Any]]) -> bool:
    """`read` in a request of its own, a refusal of the wait answered: whether the request
    held its store figures back."""
    clear_all()
    with _request() as work, suppress(_Refused):
        await read()
    return work.store_parts_withheld


@pytest.mark.parametrize("name", sorted(PG_READERS))
@pytest.mark.parametrize(
    ("scope", "possible"), [(PLAIN, True), (READS_A_SET, False)], ids=["labels_may_be", "a_set"]
)
async def test_under_postgres_the_first_read_goes_out_held_where_a_hidden_row_may_move_it(
    name: str,
    scope: LabelScope,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    under_postgres: list[bool],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In an org that may hold a labelled row, or under a scope that reads a label set,
    each Postgres read goes out after the request held its figures back, since each can
    take a hidden row's version: the heads, the blocks and the pick read every name the
    scope reads, a shadow's included, and so does the wait for owed deliveries, whose
    refusal is the answer."""
    scope_of(scope)
    _labels(monkeypatch, possible)
    assert await _run_pg(PG_READERS[name])
    assert under_postgres and all(under_postgres), under_postgres


@pytest.mark.parametrize("name", sorted(PG_READERS))
async def test_under_postgres_a_read_keeps_its_figures_in_an_org_with_no_labelled_row(
    name: str,
    scope_of: Callable[[LabelScope], None],
    under_postgres: list[bool],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In an org that holds no labelled row, under the plain filter, no Postgres read is
    held and the request keeps its figures."""
    scope_of(PLAIN)
    _labels(monkeypatch, False)
    assert not await _run_pg(PG_READERS[name])
    assert under_postgres and not any(under_postgres), under_postgres
