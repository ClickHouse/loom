"""A read that scans a namespace, with no key or id to locate (`memory.list`'s page and its
counts, a past-time list's naming and heads statements, a search's candidate legs, a count
of a namespace's rows, the worklist's citing read, ranking and served sum, the review
queue's key pages, the summaries' served sums, a startup pack's count of the caller's ended
session and branch rows, the profile sections, a pack's runs manifest), prunes by the
namespace names alone and applies the label condition after it reads, so the rows and bytes
it reads grow with a row the caller is not served: another label set's row in the derived
shadow, or a row of the namespace carrying a removal the caller does not hold. Those figures
reach the caller in the `ch` and `pg` parts of `Server-Timing` and the request's ledger row.
So a request whose label scope can leave such a row out holds its store figures back
(`request_work.withhold_store_parts_under`), decided by the scope and the org before the
read. The plain filter holds them back too where the org may hold a labelled row: once their
parts merge, a namespace's last granule can hold its shadow's first rows, and a scan of the
namespace then reads more rows with a hidden one there, though not while each part holds one
namespace. In an org that holds none, a scan under the plain filter keeps them.

A defect these fail on: a scan under a scope that reads a label set of the shadow, or that
leaves rows of the namespace out by their removals, whose figures differ between a world
with a hidden row and one without; an audience's read of user rows whose figures differ so
under a scope whose audience withholds a set of the shadow; a scan under the plain filter
that holds its figures back in an org with no labelled row, or keeps them in one that may
hold one; and the overlay's gap read under the Postgres authority or the read of an entity
type's sets, each of which takes the search's namespaces by name with no label condition,
that keeps its figures in an org that may hold a labelled row; the ended count, under
either memory authority, that keeps its figures where such a scan holds them; and the
profile render's read of the shadow's label sets, before its scope loads, that keeps its
figures in an org that may hold a labelled row. A scan that holds its figures back only
after its statement, and a worklist call that holds them only at its ranking, fail on a
request that ends after a read: its ledger row is written all the same. One that holds
them only after its citing read fails on a call cancelled during it.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import server.core.ch as ch_mod
from server.core import label_scope, per_item_scope, pg, request_work, unconfirmed
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.core.past_time import Instants
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.core.ttl_cache import clear_all
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.api.models_context import ContextPackInput
from server.memory.api.models_crud import MemoryListInput
from server.memory.api.models_lifecycle import MemoryStackInput
from server.memory.api.models_profile import ProfileRenderInput
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import (
    context_pack,
    profile,
    query,
    recent_seeds,
    retrieval,
    scope_ended,
    type_filter,
    worklist,
)
from server.memory.app.past_time import SharedCopy, SharedSet
from server.memory.app.retrieval import derived, summaries
from server.memory.app.review_queue import default_view
from server.memory.app.search import (
    audience_count,
    overlay,
    past_time,
    pg_validation,
    query_spelling,
    type_check,
    vector_legs,
)
from server.memory.app.search.anchor_pool import _run_anchor_pool
from server.memory.app.search.digest_descent import _run_digest_descent
from server.memory.app.search.key_match import _key_match_rows
from server.memory.app.stack import handle_memory_stack
from server.memory.domain.past_time import list_served_statuses
from server.memory.domain.provenance import pipeline_session_owner_var
from server.memory.domain.search_types import Looked, SearchQuery
from server.memory.domain.worklist import EVIDENCE_CHANGED, Caller
from server.memory.store import past_time as past_store
from server.memory.store import pg_memory, reads, served
from server.memory.store import review_queue as review_queue_store
from server.memory.store import scope_ended as scoped_rows
from server.memory.store import worklist as worklist_store
from server.memory.store.entities import held_entity_spellings
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
ANY_AGENT = memory_repo.Identity(org=ORG, namespace=NS, agent="*")
VECTOR = [0.1] * 4
# The worklist's served reads are those of the days after this one.
SINCE = date(2025, 1, 1)

# The scopes a reader of NS may hold: its shadow's label set 1, the namespace's rows less
# those that carry the removal `other` the reader does not hold, and neither.
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
LEAVES_REMOVED_OUT = LabelScope(targets=(NS,), unheld={NS: ("other",)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))
# A caller whose audience withholds their set 3 of the shadow: the scope reads no shadow,
# and the read of what the audience withheld takes the shadow by its name.
WITHHOLDS_A_SET = LabelScope(targets=(NS,), withhold={SHADOW: (3,)}, org=ORG)
SCOPES = {
    "reads a set": READS_A_SET,
    "leaves removed rows out": LEAVES_REMOVED_OUT,
    "withholds a set": WITHHOLDS_A_SET,
    "plain": PLAIN,
}

# A stored row: its namespace, label set and removal entries.
Row = tuple[str, int, tuple[str, ...]]

# The rows every reader of NS reads, and the row each scope leaves out: under the plain
# filter, a row of another label set in the shadow, which it names nowhere.
SERVED: list[Row] = [(NS, 0, ()), (NS, 0, ()), (SHADOW, 1, ())]
HIDDEN: dict[str, Row] = {
    "reads a set": (SHADOW, 2, ()),
    "leaves removed rows out": (NS, 0, ("other",)),
    "withholds a set": (SHADOW, 2, ()),
    "plain": (SHADOW, 2, ()),
}


def _bound(value: Any) -> Iterator[str]:
    """Every text a statement parameter binds, inside lists and tuples too."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list | tuple | set | frozenset):
        for v in value:
            yield from _bound(v)


class WorldCH:
    """A ClickHouse client over `rows`, which reads as a scan by the namespace names does:
    each statement reads every row whose namespace it binds, whatever the label condition
    then keeps, and answers no row (a count of 0), but `version` to a read of the newest
    version (0: none). Each statement's summary is folded into the request as the client
    folds it, once the statement returns, and whether the request held its figures back
    when the statement was sent is kept in `held`. With `fails`, each statement returns and
    folds its summary, and the step after it fails. With `stall_at`, that statement (counted
    from 1) never returns and folds nothing: `stalled` is set once it is sent."""

    def __init__(self, rows: list[Row], *, fails: bool = False, stall_at: int = 0) -> None:
        self.rows = rows
        self.version = 0
        self.held: list[bool] = []
        self.fails = fails
        self.stall_at = stall_at
        self.sent = 0
        self.stalled = asyncio.Event()

    async def _send(self) -> None:
        self.held.append(request_work.store_parts_withheld())
        self.sent += 1
        if self.sent == self.stall_at:
            self.stalled.set()
            await asyncio.Event().wait()

    def _answer(self, sql: str) -> dict[str, Any] | None:
        return {"v": self.version} if self.version and "max(version)" in sql else None

    def _read(self, params: dict[str, Any] | None) -> None:
        names = {t for v in (params or {}).values() for t in _bound(v)}
        n = sum(1 for ns, _set, _removed in self.rows if ns in names)
        request_work.note_ch_summary(
            {"read_rows": n, "read_bytes": 100 * n, "elapsed_ns": 1_000_000 * (n + 1)}
        )
        if self.fails:
            raise RuntimeError("the step after the statement failed")

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        await self._send()
        self._read(params)
        answer = self._answer(sql)
        return [answer] if answer else []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        await self._send()
        self._read(params)
        return self._answer(sql)


# A read, given the client it reads through (a `WorldCH` or a client that keeps statements).
Read = Callable[[Any], Awaitable[Any]]


def _search_input(**extra: Any) -> MemorySearchInput:
    fields: dict[str, Any] = {"query": "the user's current employer", **extra}
    return MemorySearchInput(org=ORG, namespace=NS, agent="a", **fields)


def _ctx(**extra: Any) -> Any:
    """What a search's legs read of its context."""
    fields: dict[str, Any] = {
        "input": _search_input(),
        "embedder": SimpleNamespace(model_name="m"),
        "namespaces": [NS],
        "namespace_order": "directory",
        "query_vec": VECTOR,
        "entity_filter_by_ns": {},
        "effective_entity_filter": ["employer"],
        "resolved_dates": [],
        "all_hits": [],
        "actual_work": {},
        "type_scope": None,
        "looked": Looked(),
        "query_shape": "",
        **extra,
    }
    return SimpleNamespace(**fields)


# A session digest in the pool, which the digest descent reads the facts of.
DIGEST = SimpleNamespace(
    namespace=NS,
    memory_key="summary:s1",
    source="summary",
    rank_score=0.9,
    score_components={"summary_cosine": 0.9},
)


async def _spelling(ch: WorldCH) -> Any:
    lookup = await query_spelling._lookup_for(_search_input(query="employr"), "m")
    assert lookup is not None
    return await lookup[1]()


def _instants() -> Instants:
    return Instants(clock="record", record_ns=time.time_ns())


async def _past_legs(ch: WorldCH) -> Any:
    input, instants = _search_input(), _instants()
    search, _rule = past_time._search_set(input, instants)
    return await past_time._legs(input, instants, search, VECTOR, "m", int(time.time()), 10)


async def _past_shared_legs(ch: WorldCH) -> Any:
    input, instants = _search_input(), _instants()
    search, _rule = past_time._search_set(input, instants)
    copy = SharedCopy(memory_key="k", version=1, since="current", superseded_at=None)
    shared = SharedSet(copies={"k": copy})
    return await past_time._shared_legs(input, search, shared, VECTOR, "m", 10)


def _past_scope() -> past_store.ScopeQuery:
    """A past-time list of the whole of NS about the record alone."""
    return past_store.ScopeQuery(
        ORG, NS, "*", "*", "*", head=past_store.HeadFilters(list_served_statuses())
    )


async def _past_named(ch: WorldCH) -> Any:
    """A past-time list's statement that names its keys, which a page that names none
    sends alone."""
    return await past_store.keys_at(
        _past_scope(),
        time.time_ns(),
        scope=WHOLE_NAMESPACE,
        after=None,
        limit=10,
        since_s=int(time.time()),
        margin_s=60,
        world=None,
        ch=ch,
    )


async def _past_heads(ch: WorldCH, *, listed: bool) -> Any:
    """The statement that reads the heads the history lacks, a list's (`listed`) or a
    search's."""
    served = list_served_statuses()
    asked = (
        past_store.Listed(None, None, datetime.now(UTC), served, stated_dates_only=False)
        if listed
        else None
    )
    return await past_store.heads_behind(
        _past_scope(),
        time.time_ns(),
        scope=WHOLE_NAMESPACE,
        after=None,
        up_to=None,
        since_s=int(time.time()),
        margin_s=60,
        listed=asked,
        ch=ch,
    )


async def _ended_count(ch: Any) -> Any:
    """A startup pack's count of the caller's session and branch rows that ended since a
    time (`scope_ended.scoped_ended`), whose rows are read by their writer
    (`own_scoped_rows`). It notes a failed read and answers None, which fails here."""
    owner = pipeline_session_owner_var.set("human:ana")
    try:
        out = await scope_ended.scoped_ended(ORG, NS, datetime(2025, 1, 1))
    finally:
        pipeline_session_owner_var.reset(owner)
    assert out is not None
    return out


async def _pack(**fields: Any) -> Any:
    """A `context.pack` of the sections `fields` asks for, none of which searches."""
    input = ContextPackInput(org=ORG, namespace=NS, agent="a", **fields)
    return await context_pack.handle_context_pack(input)


# Each scan of NS under the request's label scope, run with the client it reads through.
READERS: dict[str, Read] = {
    # memory.list's page and counts, and the counts of a namespace's rows
    "list_by_namespace": lambda ch: memory_repo.list_by_namespace(
        ANY_AGENT, scope=WHOLE_NAMESPACE, ch=ch
    ),
    "list_by_namespace, preview": lambda ch: memory_repo.list_by_namespace(
        ANY_AGENT, scope=WHOLE_NAMESPACE, preview=True, ch=ch
    ),
    "count_by_namespace": lambda ch: memory_repo.count_by_namespace(
        ANY_AGENT, scope=WHOLE_NAMESPACE, ch=ch
    ),
    "readable_shadow_version": lambda ch: _readable_shadow_version(ch),
    "live_tally": lambda ch: memory_repo.live_tally(ORG, NS, scope=WHOLE_NAMESPACE, ch=ch),
    "identity_tally": lambda ch: memory_repo.identity_tally(
        ORG, NS, "agent", scope=WHOLE_NAMESPACE, limit=5, ch=ch
    ),
    "live_row_count": lambda ch: memory_repo.live_row_count(ORG, NS, ch=ch),
    "live_row_counts_by_writer": lambda ch: memory_repo.live_row_counts_by_writer(
        ORG, NS, not_by=["human:ana"], ch=ch
    ),
    "memory.list": lambda ch: query.handle_memory_list_op(_list_input()),
    "memory.list, count_only": lambda ch: query.handle_memory_list_op(_list_input(count_only=True)),
    "memory.list, by score": lambda ch: query.handle_memory_list_op(_list_input(sort_by="score")),
    "memory.list, by score, applies ended": lambda ch: query.handle_memory_list_op(
        _list_input(sort_by="score", applies="ended")
    ),
    "memory.list, a poll nothing moved for": lambda ch: _poll(ch),
    # namespace.worklist's ranking and its served sum
    "worklist ranking": lambda ch: worklist_store.ranked(
        ORG, NS, SINCE, 5, scope=WHOLE_NAMESPACE, ch=ch
    ),
    "worklist served sum": lambda ch: served.read_sum(ORG, NS, SINCE, ch=ch),
    # namespace.summary's and the sharing summary's served figures
    "summaries' served sums": lambda ch: served.read_sums(ORG, [NS], SINCE, ch=ch),
    "namespace.worklist, count_only": lambda ch: _worklist_count(),
    # memory.search's legs
    "vector legs": lambda ch: retrieval.vector_search(
        SearchQuery(
            org=ORG,
            namespace=NS,
            agent="a",
            scope="private",
            embedding_model="m",
            query_vec=VECTOR,
            top_k=5,
            query_text="current employer",
        ),
        ch=ch,
    ),
    "anchor pool": lambda ch: _run_anchor_pool(_ctx()),
    "key match": lambda ch: _key_match_rows(_ctx(), ["employer", "current"], None),
    "digest descent": lambda ch: _run_digest_descent(_ctx(all_hits=[DIGEST])),
    "query spelling": _spelling,
    "session summaries": lambda ch: summaries.fetch_session_summaries(
        ch,
        org=ORG,
        namespace=NS,
        agent="a",
        user_id=None,
        query_vec=VECTOR,
        embedding_model="m",
        session_id=None,
        session_ids=[],
    ),
    "summary entities": lambda ch: summaries.summary_entities_present(ch, ORG, [NS]),
    "entity summaries": lambda ch: summaries.fetch_entity_summaries(
        ch,
        org=ORG,
        namespace=NS,
        agent="a",
        user_id=None,
        query_vec=VECTOR,
        embedding_model="m",
        entity_filter=["employer"],
    ),
    "current-state observation": lambda ch: derived.fetch_current_state_observation(
        ch,
        org=ORG,
        namespace=NS,
        agent="a",
        user_id=None,
        session_id=None,
        session_ids=[],
        query_vec=VECTOR,
        embedding_model="m",
        entity_filter=["employer"],
        run_id=None,
    ),
    "date difference operand": lambda ch: derived._resolve_operand_event_date(
        ch,
        org=ORG,
        namespace=NS,
        agent="a",
        user_id=None,
        session_id=None,
        session_ids=[],
        operand_vec=VECTOR,
        embedding_model="m",
    ),
    "derived aggregate": lambda ch: derived.fetch_derived_aggregate(
        ch,
        org=ORG,
        namespace=NS,
        predicate="spent",
        session_id=None,
        session_ids=[],
        run_id=None,
        agent="*",
        user_id=None,
    ),
    "recent graph seeds": lambda ch: recent_seeds.recent_seed_entities(
        org=ORG, namespace=NS, ch=ch
    ),
    "past-time legs": _past_legs,
    # a past-time list's statements, of a page that names no key too
    "past-time list naming": _past_named,
    "past-time list heads": lambda ch: _past_heads(ch, listed=True),
    "past-time search heads": lambda ch: _past_heads(ch, listed=False),
    "entity spellings": lambda ch: held_entity_spellings(
        ch, org=ORG, namespaces=[NS], spellings=["employer"]
    ),
    "past-time shared vector leg": _past_shared_legs,
    "audience user rows, a namespace the legs never reached": lambda ch: _audience_user_rows(
        _ctx(), [NS]
    ),
    # context.pack's count of the caller's ended session and branch rows
    "ended count": _ended_count,
    # the profile sections, read alone and as a pack's only section, and a pack's runs
    "profile.render": lambda ch: profile.handle_profile_render(
        ProfileRenderInput(org=ORG, namespace=NS, agent="a")
    ),
    "context.pack, profile without memories": lambda ch: _pack(only_sections=["profile"]),
    "context.pack, runs": lambda ch: _pack(only_sections=["runs"], include_runs=True),
    # decision.review_queue's key pages; the worklist's decision kind reads the waiting one
    "review queue waiting page": lambda ch: review_queue_store.queue_keys(
        ORG, NS, default_view(since=None), aliases=(), after=None, limit=10, ch=ch
    ),
    "review queue marked page": lambda ch: review_queue_store.marked_keys(
        ORG, NS, memory_key="", after=None, limit=10, ch=ch
    ),
}


async def _audience_user_rows(ctx: Any, namespaces: list[str]) -> Any:
    """An audience's read of whether `namespaces` hold a row of one user, with no namespace
    the audience cut, after the scopes `launch` loads once for it: it takes each namespace
    by its name, reached by the legs or not."""
    loaded = asyncio.create_task(audience_count._loaded(ctx.input.org, namespaces))
    nested: Any = SimpleNamespace(**{**vars(ctx), "search_plan": SimpleNamespace(planes=["fact"])})
    return await audience_count._reads(nested, namespaces, (), loaded)


async def _readable_shadow_version(ch: Any) -> int:
    label = await label_scope.scope(ORG, [NS])
    return await memory_repo.readable_shadow_version(ORG, label, scope=WHOLE_NAMESPACE, ch=ch)


def _list_input(**extra: Any) -> MemoryListInput:
    return MemoryListInput(org=ORG, namespace=NS, agent="*", **extra)


async def _worklist_count() -> Any:
    """A badge's call of `namespace.worklist`: the changed-evidence kind counted alone,
    which reads the curator's citing rows, then the ranking."""
    return await worklist.waiting(
        ORG,
        NS,
        30,
        5,
        WHOLE_NAMESPACE,
        caller=Caller("admin", "ann"),
        kinds=[EVIDENCE_CHANGED],
        count_only=True,
    )


# The newest version a poll of NS has, which the namespace still holds in both worlds.
POLLED = 7


async def _poll(ch: WorldCH) -> Any:
    """A poll that sends the change watermark it has, answered "nothing moved" from the
    watermark's own reads: under a scope that reads no shadow, `namespace_version` alone,
    which reads every row of the namespace."""
    ch.version = POLLED
    out = await query.handle_memory_list_op(_list_input(known_version=str(POLLED)))
    assert out.unchanged
    return out


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope of NS is the one given, on the targets asked, under
    the ClickHouse memory authority."""
    monkeypatch.setattr(pg, "enabled", lambda: False)

    def install(found: LabelScope) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(found, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)

    return install


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


async def _figures(
    read: Read,
    rows: list[Row],
    monkeypatch: pytest.MonkeyPatch,
    *,
    fails: bool = False,
    statements_fail: bool = False,
) -> tuple[str, dict[str, str]]:
    """The store figures a request that ran `read` over `rows` answers with: its
    `Server-Timing` and its ledger row's work columns. Every client the read takes reads
    `rows`; no cached answer of an earlier run is read. With `fails`, what the read raises
    is the request's failure, whose ledger row is written all the same; with
    `statements_fail`, each statement returns and the step after it fails (`WorldCH`)."""
    clear_all()
    world = WorldCH(rows, fails=statements_fail)
    monkeypatch.setattr(ch_mod, "_ch", world)
    with _request() as work:
        with (
            contextlib.suppress(Exception) if fails or statements_fail else contextlib.nullcontext()
        ):
            await read(world)
        header = server_timing_header(1, narrowed=False)
    return header, request_work_columns(work)


@pytest.mark.parametrize("name", sorted(READERS))
@pytest.mark.parametrize("scope", ["reads a set", "leaves removed rows out"])
async def test_a_hidden_row_changes_no_figure_of_a_scan(
    name: str, scope: str, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    scope_of(SCOPES[scope])
    alone = await _figures(READERS[name], SERVED, monkeypatch)
    beside = await _figures(READERS[name], [*SERVED, HIDDEN[scope]], monkeypatch)
    assert alone == beside


@pytest.mark.parametrize("name", sorted(READERS))
@pytest.mark.parametrize("scope", ["reads a set", "leaves removed rows out"])
async def test_a_scan_whose_statement_fails_after_it_read_leaves_no_figure(
    name: str, scope: str, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The figures are held back before the read, not after it: a statement that read the
    hidden row returns, and the step after it fails, which ends the read before anything
    after it runs; the failed request's ledger row still carries the request's work
    columns."""
    scope_of(SCOPES[scope])
    _header, columns = await _figures(
        READERS[name], [*SERVED, HIDDEN[scope]], monkeypatch, statements_fail=True
    )
    assert "out_ch_statements" not in columns, columns


async def test_a_worklist_call_that_fails_after_its_citing_read_leaves_no_figure(
    scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worklist reads the curator's citing rows before the ranking: a call that fails
    after that read and before the ranking, here at whose captures it shows, holds back
    what the citing read counted."""
    scope_of(READS_A_SET)
    sent: list[int] = []

    async def visible_to(org: str, namespace: str) -> str | None:
        work = request_work.current()
        sent.append(work.ch_statements if work else 0)
        raise RuntimeError("the namespace directory is away")

    monkeypatch.setattr(worklist.capture_review, "visible_to", visible_to)
    _header, columns = await _figures(
        lambda ch: _worklist_count(), [*SERVED, HIDDEN["reads a set"]], monkeypatch, fails=True
    )
    assert sent and sent[0] > 0, "the citing read sent no statement before the failure"
    assert "out_ch_statements" not in columns, columns


async def test_a_worklist_call_cancelled_during_its_citing_read_leaves_no_figure(
    scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call cancelled while its second citing statement runs, after the first one
    counted the hidden row: the cancellation passes the citing read's failure handling, and
    the request's work still carries no figure. It pins the hold before the citing read's
    first statement, whichever path ends the call."""
    scope_of(READS_A_SET)
    clear_all()
    world = WorldCH([*SERVED, HIDDEN["reads a set"]], stall_at=2)
    monkeypatch.setattr(ch_mod, "_ch", world)
    with _request() as work:
        call = asyncio.create_task(_worklist_count())
        await asyncio.wait_for(world.stalled.wait(), 10)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
    assert work.ch_statements == 1, "the first citing statement did not count"
    assert "out_ch_statements" not in request_work_columns(work)


def _labels(monkeypatch: pytest.MonkeyPatch, possible: bool) -> None:
    """Whether the org may hold a labelled row, as `label_scope.may_hold_labelled_rows`
    answers it."""

    async def labels_possible(org: str) -> bool:
        return possible

    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)


async def test_an_audience_read_of_user_rows_holds_its_figures_under_a_withheld_set(
    scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scope that reads no shadow, whose audience withholds a set of it: the scope's own
    condition reads no label column, but an audience's read of user rows reads the withheld
    set's rows too, by the shadow's name, so a row of another set there grows what it
    reads. With the org check answering no, the withheld scope alone holds the figures."""
    scope_of(SCOPES["withholds a set"])
    _labels(monkeypatch, False)
    read = READERS["audience user rows, a namespace the legs never reached"]
    alone = await _figures(read, SERVED, monkeypatch)
    beside = await _figures(read, [*SERVED, HIDDEN["withholds a set"]], monkeypatch)
    assert alone == beside


@pytest.mark.parametrize("name", sorted(READERS))
async def test_a_scan_under_the_plain_filter_keeps_its_figures_in_an_org_with_no_labelled_row(
    name: str, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An org that holds no labelled row holds no shadow row: every reader of the namespace
    reads the same rows under the plain filter, and the request reports its figures."""
    scope_of(PLAIN)
    _labels(monkeypatch, False)
    # A first run fills what the process keeps between requests (index settings).
    await _figures(READERS[name], SERVED, monkeypatch)
    header, columns = await _figures(READERS[name], SERVED, monkeypatch)
    assert "ch;dur=" in header, header
    assert int(columns["out_ch_statements"]) > 0, columns


@pytest.mark.parametrize("name", sorted(READERS))
async def test_a_scan_under_the_plain_filter_holds_its_figures_where_labels_may_be(
    name: str, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once a namespace's parts merge, the granule that holds its last rows can hold its
    derived shadow's first rows, which the plain filter's scan reads too: in an org that may
    hold a labelled row, the request holds its figures back."""
    scope_of(PLAIN)
    _labels(monkeypatch, True)
    header, columns = await _figures(READERS[name], [*SERVED, HIDDEN["plain"]], monkeypatch)
    assert "ch;dur=" not in header, header
    assert "out_ch_statements" not in columns, columns


@pytest.mark.parametrize(
    ("scope", "possible", "held"),
    [
        # The org check answers no: the scope's label column alone holds them back.
        ("reads a set", False, True),
        ("leaves removed rows out", False, True),
        ("plain", True, True),
        ("plain", False, False),
    ],
)
async def test_the_ended_count_holds_its_figures_under_the_postgres_authority_too(
    scope: str,
    possible: bool,
    held: bool,
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres memory authority the ended count still scans `loom.memory` in
    ClickHouse, so it decides as under the ClickHouse authority: held back by a scope that
    reads a label column whatever the org check answers, and under the plain filter in an
    org that may hold a labelled row; kept in an org that holds none."""
    scope_of(SCOPES[scope])
    monkeypatch.setattr(pg, "enabled", lambda: True)
    _labels(monkeypatch, possible)
    header, columns = await _figures(_ended_count, [*SERVED, HIDDEN[scope]], monkeypatch)
    assert ("ch;dur=" not in header) is held, header
    assert ("out_ch_statements" not in columns) is held, columns


async def test_the_profile_sets_read_holds_its_figures_before_the_scope_loads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A render that serves no per-item document and counts what it leaves out, of a
    namespace whose shadow holds a set that carries items, reads the label sets of the
    shadow's profile rows, every set whatever the caller reads, before its scope loads
    (`profile._section_sets`). Where the org may hold a labelled row it holds the figures
    back before that read, so a load that then fails reports none of them."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    _labels(monkeypatch, True)

    async def carries(org: str, namespace: str) -> bool:
        return True

    async def unreadable(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        raise RuntimeError("label state unreadable")

    monkeypatch.setattr(profile, "_shadow_carries_items", carries)
    monkeypatch.setattr(label_scope, "_loader", unreadable)
    world = WorldCH([*SERVED, HIDDEN["plain"]])
    monkeypatch.setattr(ch_mod, "_ch", world)
    counted = PerItemScope(Items.NONE, Rows.OWN, counts=True)
    render = ProfileRenderInput(org=ORG, namespace=NS, agent="a")
    with _request() as work, per_item_scope.bound(counted):
        with pytest.raises(RuntimeError):
            await profile.handle_profile_render(render)
    # The sets' read, the render's one statement, was sent once the figures were held.
    assert world.held == [True]
    assert work.store_parts_withheld


@pytest.mark.parametrize(
    ("scope", "possible", "held"),
    [
        ("reads a set", False, True),
        ("leaves removed rows out", False, True),
        ("plain", True, True),
        ("plain", False, False),
    ],
)
async def test_memory_stack_holds_its_figures_when_its_profile_render_fails(
    scope: str,
    possible: bool,
    held: bool,
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`memory.stack` renders the profile first, whose hold covers the request once the
    render loads its scope. A render whose scope load fails reads nothing and holds nothing,
    and the stack goes on: its pinned and recent scans decide for themselves, by the scope
    whatever the org check answers, and under the plain filter by the org. Each statement
    is sent once that is decided, and the figures read alike with and without a hidden
    row."""
    scope_of(SCOPES[scope])
    _labels(monkeypatch, possible)
    failed: list[str] = []

    async def unreadable(*_: Any) -> LabelScope:
        failed.append("profile")
        raise RuntimeError("label state unreadable")

    monkeypatch.setattr(profile, "_checked_scope", unreadable)
    stack = MemoryStackInput(org=ORG, namespace=NS, agent="a")
    worlds: list[WorldCH] = []

    async def read(ch: WorldCH) -> Any:
        worlds.append(ch)
        return await handle_memory_stack(stack)

    alone = await _figures(read, SERVED, monkeypatch)
    beside = await _figures(read, [*SERVED, HIDDEN[scope]], monkeypatch)
    assert failed == ["profile", "profile"]
    assert alone == beside
    assert ("ch;dur=" not in beside[0]) is held, beside
    assert all(world.held == [held] * len(world.held) != [] for world in worlds), worlds


async def test_a_kept_count_holds_its_figures_back(
    scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kept count reads the shadows of the person's sets by set, so the rows of every
    other set there grow what it reads."""
    scope_of(READS_A_SET)

    async def count(ch: Any) -> Any:
        label = await label_scope.scope(ORG, [NS])
        return await reads.set_row_counts(ORG, {SHADOW: [1]}, label=label, cap=10, ch=ch)

    alone = await _figures(count, SERVED, monkeypatch)
    assert alone == await _figures(count, [*SERVED, HIDDEN["reads a set"]], monkeypatch)


async def _type_sets(ch: Any) -> Any:
    """An `entity_type` search's read of the entity names of its type in NS
    (`type_check._read_sets`), sent before the embed (`settle`), after which a search whose
    embed fails ends without a leg; `widen` sends it for the namespaces read beside it."""
    account = type_filter.TypeFilter("account", frozenset({"account"}), "")
    resolved = type_filter.SearchTypeFilter({NS: account}, {}, ())
    return await type_check.settle(_search_input(entity_type="account"), resolved)


@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_the_type_set_read_holds_its_figures_where_labels_may_be(
    possible: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The type-set read takes each namespace's type rows by its name, with no label
    condition and no scope: in an org that may hold a labelled row the request holds its
    figures back, in one that holds none it keeps them."""
    _labels(monkeypatch, possible)
    header, columns = await _figures(_type_sets, [*SERVED, HIDDEN["plain"]], monkeypatch)
    if possible:
        assert "ch;dur=" not in header and "out_ch_statements" not in columns, columns
    else:
        assert "ch;dur=" in header and int(columns["out_ch_statements"]) > 0, columns


@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_the_overlay_gap_read_holds_its_figures_where_labels_may_be(
    possible: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres memory authority the overlay's gap read takes every namespace of
    the search by its name, before the legs and with no label condition: in an org that may
    hold a labelled row the request holds its figures back, in one that holds none it keeps
    them."""
    gaps: list[list[str]] = []

    async def listing() -> None:
        return None

    async def gap(org: str, namespaces: Any, cap: int, listing: Any, read: Any) -> pg_memory.Gap:
        gaps.append(list(namespaces))
        return pg_memory.Gap(rows={}, over={}, parked=[])

    async def admit_seen(*_: Any, **__: Any) -> bool:
        return False

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(unconfirmed, "listing", listing)
    monkeypatch.setattr(pg_memory, "gap", gap)
    monkeypatch.setattr(pg_validation, "admit_seen", admit_seen)
    _labels(monkeypatch, possible)
    with _request() as work:
        assert await overlay.admit(ORG, [NS, "other"], None) == ({}, False)
    assert gaps == [[NS, "other"]]
    assert work.store_parts_withheld is possible


async def test_an_audience_search_that_leaves_a_namespace_unreached_keeps_no_figure_of_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_run_vector_legs` under ClickHouse with no type, over a fan-out that stops before
    `other`, whose rows the caller's scope leaves out by a removal, then an audience's read
    of user rows over every namespace of the fan-out (`audience_count._reads`): the fan-out
    holds nothing itself, and the ledger figures read the same with `other`'s hidden row and
    without it."""
    monkeypatch.setattr(pg, "enabled", lambda: False)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        unheld = {t: ("x",) for t in targets or () if t == "other"}
        return LabelScope(targets=targets, unheld=unheld, org=ORG)

    async def search_one(ctx: Any, ns: str) -> tuple[str, list[Any]]:
        return ns, []

    monkeypatch.setattr(label_scope, "_loader", load)
    # Only `other`'s removal can hold: the org check would hold `team`'s plain read too.
    _labels(monkeypatch, False)
    monkeypatch.setattr(vector_legs, "_search_one", search_one)
    monkeypatch.setattr(vector_legs, "best_similarity", lambda _tier: 1.0)

    async def search(ch: Any) -> None:
        ctx = _ctx(
            input=_search_input(namespace_scope="all_mine"),
            namespaces=[NS, "other"],
            namespace_order="token",
            entity_boost_by_key={},
        )
        await vector_legs._run_vector_legs(ctx, None)
        assert ctx.looked.unreached == ("other",)
        await _audience_user_rows(ctx, ctx.namespaces)

    alone = await _figures(search, SERVED, monkeypatch)
    beside = await _figures(search, [*SERVED, ("other", 0, ("x",))], monkeypatch)
    assert alone[1] == beside[1]


def _insert(*rows: tuple[str, int, str, int]) -> str:
    """Rows of `(namespace, label set, key, version)` in one part, so in one granule,
    written at a fixed time: each a session row that `human:ana` wrote, which the ended
    count reads too."""
    values = []
    for namespace, label_set, key, version in rows:
        entries = "['team']" if label_set else "[]"
        values.append(
            f"('{ORG}', '{namespace}', 'a', '-', '-', '{key}', "
            f"toUUID('00000000-0000-0000-0000-00000000000{version}'), 'v', {version}, "
            f"{label_set}, {entries}, 'active', ['scope:session'], 'human:ana', "
            "'2025-01-01 00:00:00', '2025-01-01 00:00:00')"
        )
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, label_set_id, input_namespaces, status, tags, actor, "
        f"created_at, updated_at) VALUES {', '.join(values)}"
    )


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


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("name", ["list_by_namespace", "count_by_namespace"])
async def test_a_hidden_row_grows_the_rows_a_scan_reads(
    name: str, scope_of: Callable[[LabelScope], None]
) -> None:
    """Why the figures are held back: the scan's statement, run on clickhouse-local over the
    production table, answers alike with and without the shadow's row of another label set
    in the granule of a row of the set it reads, and reads one more row with it there. No
    skip index can leave that granule out: it holds a row the scan serves."""
    scope_of(READS_A_SET)
    recorded = _Statements()
    await READERS[name](recorded)
    (sql, params), *_ = recorded.calls
    served, readable = (NS, 0, "served", 1), (SHADOW, 1, "readable", 2)
    worlds = {
        "alone": [_insert(served), _insert(readable)],
        "beside a hidden row": [_insert(served), _insert(readable, (SHADOW, 2, "hidden", 3))],
    }
    read = {}
    for case, rows in worlds.items():
        with tempfile.TemporaryDirectory() as path:
            setup = [ddl("memory"), *rows]
            read[case] = rows_read(sql, params, path=Path(path), setup=setup)
    (alone, n_alone), (beside, n_beside) = read["alone"], read["beside a hidden row"]
    assert alone == beside != []
    assert n_beside > n_alone, read


# The scans under the plain filter of NS, as their statements are sent.
PLAIN_SCANS: dict[str, Read] = {
    "list_by_namespace": READERS["list_by_namespace"],
    "count_by_namespace": READERS["count_by_namespace"],
    "own_scoped_rows": lambda ch: scoped_rows.own_scoped_rows(
        ORG, NS, ["human:ana"], "", WHOLE_NAMESPACE, ch=ch
    ),
}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("name", sorted(PLAIN_SCANS))
@pytest.mark.parametrize("merged", [False, True], ids=["parts apart", "parts merged"])
async def test_a_merged_granule_grows_the_rows_a_plain_scan_reads(
    name: str, merged: bool, scope_of: Callable[[LabelScope], None]
) -> None:
    """Why the plain filter holds the figures back where labels may be: its statement names
    the target alone and answers alike with and without a shadow row of another label set.
    While each part holds one namespace it reads the same rows in both worlds; once the
    parts merge, the granule that holds the target's last rows holds the shadow's first,
    and the scan reads more rows with the hidden row there."""
    scope_of(PLAIN)
    recorded = _Statements()
    await PLAIN_SCANS[name](recorded)
    (sql, params), *_ = recorded.calls
    served = [
        _insert((NS, 0, "a", 1)),
        _insert((NS, 0, "b", 2)),
        _insert((SHADOW, 1, "readable", 3)),
    ]
    hidden = _insert((SHADOW, 2, "hidden", 4))
    # One merge puts every row in one part, or merges stop before the first part.
    merge = "OPTIMIZE TABLE loom.memory FINAL"
    read = {}
    for case, rows in {"alone": served, "beside a hidden row": [*served, hidden]}.items():
        with tempfile.TemporaryDirectory() as path:
            if merged:
                setup = [ddl("memory"), *rows, merge]
            else:
                setup = [ddl("memory"), "SYSTEM STOP MERGES loom.memory", *rows]
            read[case] = rows_read(sql, params, path=Path(path), setup=setup)
    (alone, n_alone), (beside, n_beside) = read["alone"], read["beside a hidden row"]
    assert alone == beside != []
    assert n_beside > n_alone if merged else n_beside == n_alone, read
