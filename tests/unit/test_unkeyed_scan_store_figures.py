"""A read that scans a namespace, with no key or id to locate (`memory.list`'s page and its
counts, a search's candidate legs, a count of a namespace's rows), prunes by the namespace
names alone and applies the label condition after it reads, so the rows and bytes it reads
grow with a row the caller is not served: another label set's row in the derived shadow,
or a row of the namespace carrying a removal the caller does not hold. Those figures reach
the caller in the `ch` and `pg` parts of `Server-Timing` and the request's ledger row. So a
request whose label scope can leave such a row out holds its store figures back
(`reads.hold_figures_under`), decided by the scope and the org before the read. The plain
filter holds them back too where the org may hold a labelled row: a namespace's merged
granule holds its shadow's first rows beside its own last. In an org that holds none, a
scan under the plain filter keeps them.

A defect these fail on: a scan under a scope that reads a label set of the shadow, or that
leaves rows of the namespace out by their removals, whose figures differ between a world
with a hidden row and one without; a scan under the plain filter that holds its figures
back in an org with no labelled row, or keeps them in one that may hold one; and a search
under the Postgres authority or an entity type that leaves a namespace of its fan-out
unreached, whose gap or type read took that namespace with no label condition, that keeps
its figures in an org that may hold a labelled row.
"""

from __future__ import annotations

import asyncio
import dataclasses
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import server.core.ch as ch_mod
from server.core import label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.core.past_time import Instants
from server.core.ttl_cache import clear_all
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryListInput
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import query, recent_seeds, retrieval
from server.memory.app.past_time import SharedCopy, SharedSet
from server.memory.app.retrieval import derived, summaries
from server.memory.app.search import audience_count, past_time, query_spelling, vector_legs
from server.memory.app.search.anchor_pool import _run_anchor_pool
from server.memory.app.search.digest_descent import _run_digest_descent
from server.memory.app.search.key_match import _key_match_rows
from server.memory.domain.search_types import Looked, SearchQuery
from server.memory.store import reads
from server.memory.store.entities import held_entity_spellings
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
ANY_AGENT = memory_repo.Identity(org=ORG, namespace=NS, agent="*")
VECTOR = [0.1] * 4

# The scopes a reader of NS may hold: its shadow's label set 1, the namespace's rows less
# those that carry the removal `other` the reader does not hold, and neither.
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
LEAVES_REMOVED_OUT = LabelScope(targets=(NS,), unheld={NS: ("other",)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))
SCOPES = {
    "reads a set": READS_A_SET,
    "leaves removed rows out": LEAVES_REMOVED_OUT,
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
    folds it."""

    def __init__(self, rows: list[Row]) -> None:
        self.rows = rows
        self.version = 0

    def _answer(self, sql: str) -> dict[str, Any] | None:
        return {"v": self.version} if self.version and "max(version)" in sql else None

    def _read(self, params: dict[str, Any] | None) -> None:
        names = {t for v in (params or {}).values() for t in _bound(v)}
        n = sum(1 for ns, _set, _removed in self.rows if ns in names)
        request_work.note_ch_summary(
            {"read_rows": n, "read_bytes": 100 * n, "elapsed_ns": 1_000_000 * (n + 1)}
        )

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self._read(params)
        answer = self._answer(sql)
        return [answer] if answer else []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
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
        ch, org=ORG, namespace=NS, predicate="spent", session_id=None, session_ids=[]
    ),
    "recent graph seeds": lambda ch: recent_seeds.recent_seed_entities(
        org=ORG, namespace=NS, ch=ch
    ),
    "past-time legs": _past_legs,
    "entity spellings": lambda ch: held_entity_spellings(
        ch, org=ORG, namespaces=[NS], spellings=["employer"]
    ),
    "past-time shared vector leg": _past_shared_legs,
    "audience user rows, a namespace the legs never reached": lambda ch: _audience_user_rows(
        _ctx(), [NS]
    ),
}


async def _audience_user_rows(ctx: Any, namespaces: list[str]) -> Any:
    """An audience's read of whether `namespaces` hold a row of one user, with no namespace
    the audience cut, after the scopes `launch` loads once for it: it takes each namespace
    by its name, reached by the legs or not."""
    loaded = asyncio.create_task(audience_count._scopes(ctx.input.org, namespaces))
    return await audience_count._reads(ctx, namespaces, (), loaded)


async def _readable_shadow_version(ch: Any) -> int:
    label = await label_scope.scope(ORG, [NS])
    return await memory_repo.readable_shadow_version(ORG, label, ch=ch)


def _list_input(**extra: Any) -> MemoryListInput:
    return MemoryListInput(org=ORG, namespace=NS, agent="*", **extra)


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
    read: Read, rows: list[Row], monkeypatch: pytest.MonkeyPatch
) -> tuple[str, dict[str, str]]:
    """The store figures a request that ran `read` over `rows` answers with: its
    `Server-Timing` and its ledger row's work columns. Every client the read takes reads
    `rows`; no cached answer of an earlier run is read."""
    clear_all()
    world = WorldCH(rows)
    monkeypatch.setattr(ch_mod, "_ch", world)
    with _request() as work:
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


def _labels(monkeypatch: pytest.MonkeyPatch, possible: bool) -> None:
    """Whether the org may hold a labelled row, as `label_scope.may_hold_labelled_rows`
    answers it."""

    async def labels_possible(org: str) -> bool:
        return possible

    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)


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
    """Once a namespace's parts merge, the granule that holds its last rows holds its
    derived shadow's first rows, which the plain filter's scan reads too: in an org that may
    hold a labelled row, the request holds its figures back."""
    scope_of(PLAIN)
    _labels(monkeypatch, True)
    header, columns = await _figures(READERS[name], [*SERVED, HIDDEN["plain"]], monkeypatch)
    assert "ch;dur=" not in header, header
    assert "out_ch_statements" not in columns, columns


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


@pytest.mark.parametrize(
    ("postgres", "typed", "reached", "possible", "held"),
    [
        (True, False, False, True, True),
        (False, True, False, True, True),
        (True, False, False, False, False),
        (False, False, False, True, False),
        (True, True, True, True, False),
    ],
    ids=[
        "postgres, unreached, org may hold labels",
        "entity type, unreached, org may hold labels",
        "postgres, unreached, org holds none",
        "clickhouse, unreached, no type",
        "every one reached",
    ],
)
async def test_a_fan_out_that_leaves_a_namespace_unreached_holds_its_figures_where_labels_may_be(
    postgres: bool,
    typed: bool,
    reached: bool,
    possible: bool,
    held: bool,
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The overlay's gap read under the Postgres authority and the read of each namespace's
    entity names of a type take every namespace of the search by its name, before the legs
    and with no label condition. A leg decides for a namespace it reaches; for one the
    waterfall never reached, the org decides. Under ClickHouse with no type, no read takes
    an unreached namespace without its scope: the entity-vector boost, the graph stages
    and the identity maps skip one whose rows the scope leaves out, and the spelling read
    and an audience's read of user rows decide under each namespace's scope themselves."""
    scope_of(PLAIN)

    async def labels_possible(org: str) -> bool:
        return possible

    async def search_one(ctx: Any, ns: str) -> tuple[str, list[Any]]:
        return ns, []

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)
    monkeypatch.setattr(vector_legs, "_search_one", search_one)
    # The first tier's hits clear the floor unless every tier is to be read.
    monkeypatch.setattr(vector_legs, "best_similarity", lambda _tier: 0.0 if reached else 1.0)
    ctx = _ctx(
        input=_search_input(namespace_scope="all_mine"),
        namespaces=[NS, "other"],
        namespace_order="token",
        entity_boost_by_key={},
        type_scope=SimpleNamespace() if typed else None,
    )
    with _request() as work:
        await vector_legs._run_vector_legs(ctx, None)
    assert ctx.looked.unreached == (() if reached else ("other",))
    assert work.store_parts_withheld is held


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

    async def labels_possible(org: str) -> bool:
        return True

    async def search_one(ctx: Any, ns: str) -> tuple[str, list[Any]]:
        return ns, []

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)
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


async def test_the_shadow_version_a_list_count_is_kept_under_holds_its_figures_back(
    scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newest version of the namespace's whole shadow, which a list's counts are kept
    under (`query._shadow_version`), reads the versions of every set there."""
    scope_of(READS_A_SET)

    async def version(ch: Any) -> int:
        label = await label_scope.scope(ORG, [NS])
        return await query._shadow_version(_list_input(), label)

    alone = await _figures(version, SERVED, monkeypatch)
    assert alone == await _figures(version, [*SERVED, HIDDEN["reads a set"]], monkeypatch)


def _insert(namespace: str, label_set: int, key: str, version: int) -> str:
    """One row of `key`, a part of its own, written at a fixed time."""
    entries = "['team']" if label_set else "[]"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, label_set_id, input_namespaces, status, created_at, "
        f"updated_at) VALUES ('{ORG}', '{namespace}', 'a', '-', '-', '{key}', "
        f"toUUID('00000000-0000-0000-0000-00000000000{version}'), 'v', {version}, "
        f"{label_set}, {entries}, 'active', '2025-01-01 00:00:00', '2025-01-01 00:00:00')"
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
    production table, answers alike with and without the shadow's row of another label set,
    a part of its own, and reads one more row with it there."""
    scope_of(READS_A_SET)
    recorded = _Statements()
    await READERS[name](recorded)
    (sql, params), *_ = recorded.calls
    served = [_insert(NS, 0, "served", 1), _insert(SHADOW, 1, "readable", 2)]
    hidden = _insert(SHADOW, 2, "hidden", 3)
    read = {}
    for case, rows in {"alone": served, "beside a hidden row": [*served, hidden]}.items():
        with tempfile.TemporaryDirectory() as path:
            setup = [ddl("memory"), *rows]
            read[case] = rows_read(sql, params, path=Path(path), setup=setup)
    (alone, n_alone), (beside, n_beside) = read["alone"], read["beside a hidden row"]
    assert alone == beside != []
    assert n_beside > n_alone, read
