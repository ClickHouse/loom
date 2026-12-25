"""A search sent `include_superseded` also serves what the facts it found replaced
(`search.replaced`): the stored link brings a fact no leg found, and it ranks directly
behind the fact that replaced it.

A defect these fail on: a search that did not ask reads the link, an earlier fact is ranked
by its own low similarity or pushes out more than half a page, a fact comes back that a
filter, the caller's `exclude_keys` or the reader's label leaves out, one user's fact is
served behind another's, a link the successor read did not confirm is followed, or a failed
read fails the search."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.memory import store as memory_repo
from server.memory.api.models_ask import MemoryAskInput
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app.ask.handler import _ask_search_input
from server.memory.app.search import replaced
from server.memory.app.search.assemble import _drop_excluded_and_duplicates
from server.memory.app.search.context import SearchContext
from server.memory.domain.search_types import RowKey
from server.memory.store.dedup import SupersededSuccessor
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, VECTOR, RecordedCH, ddl
from tests.unit.test_memory_audience_count import _ctx as _search_ctx

HOME = "home"


def _ctx(*hits: _MemorySearchHit, follow: bool = True, **fields: Any) -> SearchContext:
    asked = {"org": "o", "namespace": HOME, "agent": "*", "query": "q", "top_k": 6}
    input = MemorySearchInput(**{**asked, "include_superseded": True, **fields})
    input._follow_replaced = follow
    return replace(_search_ctx(), input=input, namespaces=[HOME], all_hits=list(hits))


def _hit(key: str, rank: float, by: str = "", **fields: Any) -> _MemorySearchHit:
    """A pooled fact, replaced by the fact `by` when it names one."""
    user, session = fields.pop("user", "-"), fields.pop("session", "-")
    hit = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=f"about {key}",
        distance=0.5,
        similarity=0.5,
        rank_score=rank,
        status="superseded" if by else "active",
        **{"namespace": HOME, **fields},
    )
    hit._row_identity = ("a", user, session)
    return hit


class _Links:
    """The store: each replaced row and the row that replaced it."""

    def __init__(self) -> None:
        self.by: dict[RowKey, RowKey] = {}
        self.reads: list[dict[str, Any]] = []
        self.confirmed = True

    def add(self, old: str, new: str, *, user: str = "-", new_user: str = "-") -> None:
        self.by[RowKey(HOME, "a", user, "-", old)] = RowKey(HOME, "a", new_user, "-", new)

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.reads.append(params)
        return [
            {**old._asdict(), "status": "superseded", "content_excerpt": f"about {old.memory_key}"}
            for old, new in self.by.items()
            if new in params["page"]
        ]

    async def no_duplicates(self, *_: Any, **__: Any) -> list[Any]:
        return []

    async def superseded_successors(
        self, _org: str, rows: list[RowKey], *, scope: Any
    ) -> list[SupersededSuccessor]:
        named = {r: self.by[r].memory_key if self.confirmed else "" for r in rows if r in self.by}
        return [
            SupersededSuccessor.from_row(
                r._asdict()
                | {"superseded_by": "an-id", "successor_key": key, "superseded_at": "2026-09-10"}
            )
            for r, key in named.items()
        ]


@pytest.fixture
def links(monkeypatch: pytest.MonkeyPatch) -> _Links:
    store = _Links()
    monkeypatch.setattr(replaced, "get_client", lambda: store)
    monkeypatch.setattr(memory_repo, "superseded_successors", store.superseded_successors)
    monkeypatch.setattr(memory_repo, "status_by_rows", store.no_duplicates)
    return store


async def _ranked(ctx: SearchContext) -> list[tuple[str, float]]:
    """The pool the block is cut from: the keys in order, each with its score."""
    await _drop_excluded_and_duplicates(ctx)
    return [(h.memory_key, h.rank_score) for h in ctx.all_hits]


@pytest.mark.parametrize(("follow", "asked"), [(True, False), (False, True)])
async def test_only_an_op_that_follows_the_link_reads_it_and_only_when_asked(
    links: _Links, follow: bool, asked: bool
) -> None:
    links.add("old", "new")
    ctx = _ctx(_hit("x", 0.1), _hit("new", 0.9), follow=follow, include_superseded=asked)
    assert await _ranked(ctx) == [("x", 0.1), ("new", 0.9)]
    assert links.reads == [] and "replaced_followed" not in ctx.actual_work


def test_an_ask_sent_the_field_does_not_follow_the_link() -> None:
    ask = MemoryAskInput(org="o", namespace=HOME, agent="a", query="q", include_superseded=True)
    search = _ask_search_input(ask, "q", uid=None, rid=None, sid=None)
    assert search.include_superseded and not search._follow_replaced


@pytest.mark.parametrize("rank", [0.9, -0.5])
async def test_a_fact_no_leg_found_ranks_directly_behind_the_one_that_replaced_it(
    links: _Links, rank: float
) -> None:
    links.add("old", "new")
    ctx = _ctx(_hit("x", rank - 0.1), _hit("new", rank))
    assert await _ranked(ctx) == [("new", rank), ("old", rank), ("x", rank - 0.1)]
    old = ctx.all_hits[1]
    assert (old.source, old.status, old.superseded_by) == ("fact", "superseded", "new")
    assert old.superseded_at == "2026-09-10"
    assert old.score_components == {"replaced_lift": rank, "rank_score": rank}
    assert ctx.actual_work["replaced_followed"] == 1


async def test_a_replaced_fact_the_search_found_keeps_a_better_place_and_leaves_a_worse_one(
    links: _Links,
) -> None:
    links.add("old", "new")
    better = _ctx(_hit("new", 0.8), _hit("old", 0.9, "new"))
    assert await _ranked(better) == [("old", 0.9), ("new", 0.8)]
    assert better.all_hits[0].score_components == {}
    worse = _ctx(_hit("new", 0.8), _hit("x", 0.7), _hit("old", 0.2, "new"))
    assert await _ranked(worse) == [("new", 0.8), ("old", 0.8), ("x", 0.7)]
    assert worse.all_hits[1].score_components["replaced_lift"] == pytest.approx(0.6)


async def test_a_replaced_fact_an_additive_arm_found_is_told_its_successor_too(
    links: _Links,
) -> None:
    """The key match found it by a word of its key: such a hit stays an anchor, which the read
    that names the successor leaves out."""
    links.add("old", "new")
    ctx = _ctx(_hit("new", 0.8), _hit("x", 0.7), _hit("old", 0.1, "new", source="anchor"))
    assert await _ranked(ctx) == [("new", 0.8), ("old", 0.8), ("x", 0.7)]
    assert ctx.actual_work["replaced_followed"] == 0


async def test_what_a_moved_fact_replaced_moves_with_it_on_one_read(links: _Links) -> None:
    links.add("a", "b")
    links.add("b", "c")
    ctx = _ctx(_hit("c", 0.9), _hit("x", 0.8), _hit("b", 0.3, "c"))
    assert await _ranked(ctx) == [("c", 0.9), ("b", 0.9), ("a", 0.9), ("x", 0.8)]
    assert len(links.reads) == 1


async def test_only_the_first_facts_of_the_ranking_are_followed(links: _Links) -> None:
    links.add("old", "third")
    ctx = _ctx(_hit("third", 0.7), _hit("first", 0.9), _hit("second", 0.8), top_k=2)
    assert [key for key, _ in await _ranked(ctx)] == ["first", "second", "third"]
    assert [r.memory_key for r in links.reads[0]["page"]] == ["first", "second"]


@pytest.mark.parametrize(
    ("top_k", "page"), [(1, ["new", "x", "found"]), (5, ["new", "found", "old0", "x"])]
)
async def test_at_most_half_a_page_moves(links: _Links, top_k: int, page: list[str]) -> None:
    """The one the search found itself goes first; one that got no place keeps its own rank
    when the search found it, and is not served when it did not."""
    for old in ("old0", "old1", "found"):
        links.add(old, "new")
    ctx = _ctx(_hit("new", 0.9), _hit("x", 0.8), _hit("found", 0.1, "new"), top_k=top_k)
    assert [key for key, _ in await _ranked(ctx)] == page


@pytest.mark.parametrize(
    ("user", "successors_user", "served"),
    [("-", "u1", True), ("u1", "u1", True), ("u1", "-", False), ("u1", "u2", False)],
)
async def test_one_users_fact_is_served_only_behind_a_fact_of_that_user(
    links: _Links, user: str, successors_user: str, served: bool
) -> None:
    links.add("old", "new", user=user, new_user=successors_user)
    ctx = _ctx(_hit("new", 0.9, user=successors_user))
    assert [key for key, _ in await _ranked(ctx)] == ["new", *["old"][: int(served)]]


async def test_a_link_the_successor_read_does_not_confirm_is_not_followed(links: _Links) -> None:
    links.add("old", "new")
    links.confirmed = False
    assert await _ranked(_ctx(_hit("new", 0.9))) == [("new", 0.9)]


@pytest.mark.parametrize(("excluded", "left"), [("old", ["new", "x"]), ("new", ["x"])])
async def test_an_excluded_key_is_neither_brought_nor_followed(
    links: _Links, excluded: str, left: list[str]
) -> None:
    links.add("old", "new")
    ctx = _ctx(_hit("new", 0.9), _hit("x", 0.8), exclude_keys=[excluded])
    assert [key for key, _ in await _ranked(ctx)] == left


async def test_each_namespace_of_the_found_facts_is_read_once_under_its_own_names(
    links: _Links,
) -> None:
    ctx = _ctx(_hit("k", 0.9), _hit("k2", 0.8), _hit("k", 0.7, namespace="team"))
    await _ranked(ctx)
    assert [(p["ns"], p["lk_n"], [r.namespace for r in p["page"]]) for p in links.reads] == [
        (HOME, [HOME], [HOME, HOME]),
        ("team", ["team"], ["team"]),
    ]


async def test_a_failed_read_leaves_the_pool_and_says_so(
    links: _Links, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(*_: Any) -> list[dict[str, Any]]:
        raise RuntimeError("boom")

    monkeypatch.setattr(links, "query_all", fail)
    degradations.begin()
    assert await _ranked(_ctx(_hit("new", 0.9), _hit("x", 0.8))) == [("new", 0.9), ("x", 0.8)]
    (note,) = degradations.current()
    assert "replaced_unread" in note


# ---------------------------------------------------------------- the statement

_IDS = {"old": f"{1:032x}", "new": f"{2:032x}"}


def _stored(key: str, status: str, *, version: int = 1, by: str = "", **fields: str) -> list[str]:
    """The row of `key` in both tables; `fields` are columns of its search copy."""
    row = {"org": "o", "namespace": HOME, "agent": "a", "user_id": "u1", "session_id": "s"}
    row |= {"memory_key": key, "memory_type": "decision", "status": status}

    def insert(table: str, columns: dict[str, str], literals: dict[str, str]) -> str:
        values = [*(f"'{v}'" for v in columns.values()), *literals.values()]
        names = ", ".join([*columns, *literals])
        return f"INSERT INTO loom.{table} ({names}) VALUES ({', '.join(values)})"

    ids = {"memory_id": f"toUUID('{_IDS[key][:8]}-0000-0000-0000-{_IDS[key][-12:]}')"}
    link = f"toString(toUUID('{_IDS[by][:8]}-0000-0000-0000-{_IDS[by][-12:]}'))" if by else "''"
    vector = {"embedding": VECTOR, "memory_key_embedding": VECTOR, "embedding_dim": "3072"}
    return [
        insert("memory", row, ids | {"superseded_by": link, "version": str(version)}),
        insert(
            "memory_embeddings",
            row | {"scope": "private", "embedding_model": "m"},
            vector | {"version": str(version)} | fields,
        ),
    ]


_TABLES = [*EMBEDDINGS, ddl("memory"), ddl("memory_categories"), ddl("categories")]
_PAIR = [*_stored("new", "active"), *_stored("old", "superseded", by="new")]


async def _brought(monkeypatch: pytest.MonkeyPatch, setup: list[str], **fields: Any) -> list[str]:
    ch = RecordedCH(*_TABLES, *setup)
    monkeypatch.setattr(replaced, "get_client", lambda: ch)
    ctx = replace(_ctx(_hit("new", 0.9, user="u1", session="s"), **fields), query_vec=[0.1] * 3072)
    degradations.begin()
    brought = await replaced.bring_replaced(ctx)
    assert degradations.current() == []
    return [h.memory_key for h in brought]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    "fields",
    [
        {"memory_type": "semantic"},
        {"category": "storage"},
        {"scope": "shared"},
        {"agent": "b"},
        {"user_id": "u2"},
        {"session_id": "s2"},
        {"tags": ["kind:summary"]},
        {"reviewed_only": True},
    ],
    ids=str,
)
async def test_the_read_keeps_the_filters_of_the_fact_leg(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any]
) -> None:
    kept = {"memory_type": "decision", "scope": "private", "agent": "a", "user_id": "u1"}
    assert await _brought(monkeypatch, _PAIR, **kept) == ["old"]
    assert await _brought(monkeypatch, _PAIR, **{**kept, **fields}) == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_read_keeps_the_readers_label_and_the_rows_of_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row under a lapsed removal the reader does not hold is not brought, nor is one whose
    newest version was restored or deleted since the link was stored."""
    lapsed = _stored("old", "superseded", by="new", reach_removed="['r']")
    assert await _brought(monkeypatch, [*_stored("new", "active"), *lapsed]) == ["old"]

    async def loader(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={HOME: ("r",)})

    with monkeypatch.context() as patched:
        patched.setattr(label_scope, "_loader", loader)
        assert await _brought(monkeypatch, [*_stored("new", "active"), *lapsed]) == []
        assert await _brought(monkeypatch, _PAIR) == ["old"]
    restored = _stored("old", "active", version=2)
    deleted = _stored("old", "superseded", version=2, by="new", tombstoned_at="now()")
    assert await _brought(monkeypatch, [*_PAIR, *restored]) == []
    assert await _brought(monkeypatch, [*_PAIR, *deleted]) == []
