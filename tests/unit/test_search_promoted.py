"""A default search whose query uses a name only a replaced fact mentions serves the live
fact that replaced it (`search.promoted`).

A defect these fail on: the replaced row is served, a query whose names the pool mentions
costs a read, a search that asked for the replaced rows is changed, a successor outside the
caller's scope, filters or user is served, a chain is dropped at its first link or followed
without end, a promoted fact takes a better place than the last ones, a failed read fails
the search, or the verdict still says the name is absent."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.memory import store as memory_repo
from server.memory.api.models_search import _MemorySearchHit
from server.memory.app.search import promoted
from server.memory.app.search.assemble import _drop_excluded_and_duplicates
from server.memory.app.search.context import SearchContext
from server.memory.app.search.verdict import _finalize_abstain
from server.memory.domain.context_block import assemble_context_block, seat_promoted
from server.memory.domain.replaced_names import names
from server.memory.domain.search_types import RowKey, hit_sort_key
from server.memory.store import reads
from server.memory.store.dedup import CanonicalRow, SupersededSuccessor
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, RecordedCH
from tests.unit.test_search_replaced_follow import _TABLES, HOME, _ctx, _hit, _stored

QUERY = "where does REDIS_URL point"


class _Store:
    """Rows by key: each one's text, state, successor and user."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.probes: list[dict[str, Any]] = []
        self.hops = 0

    def add(self, key: str, text: str, *, by: str = "", user: str = "-", **fields: Any) -> None:
        self.rows[key] = {
            "text": text,
            "by": by,
            "user": user,
            "similarity": 0.6,
            "status": "superseded" if by else "active",
            **fields,
        }

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.probes.append(params)
        # Each status test of the statement must admit the rows it is for.
        for admitted in re.findall(r"e\.status (?:IN|=) (\([^)]*\)|'\w+')", sql):
            if "'superseded'" not in admitted:
                return []
        return [
            {
                **RowKey(params["ns"], "a", r["user"], "-", key)._asdict(),
                "memory_type": "decision",
                "status": "superseded",
                "content_excerpt": r["text"],
                "similarity": r["similarity"],
            }
            for key, r in self.rows.items()
            if r["status"] == "superseded"
        ]

    async def superseded_successors(
        self, _org: str, rows: list[RowKey], *, scope: Any
    ) -> list[SupersededSuccessor]:
        out = []
        for r in rows:
            by = self.rows[r.memory_key]["by"]
            link = {"superseded_by": by, "successor_key": by if by in self.rows else ""}
            out.append(SupersededSuccessor.from_row(r._asdict() | link))
        return out

    async def canonical_rows_by_ids(
        self, _org: str, namespaces: list[str], ids: list[str], *, scope: Any
    ) -> list[CanonicalRow]:
        return [
            CanonicalRow.from_row(
                {
                    **RowKey(namespaces[0], "a", r["user"], "-", key)._asdict(),
                    "canonical_id": key,
                    "memory_type": "decision",
                    "value": r["text"],
                    "sensitivity": r.get("sensitivity", ""),
                    "expires_at": r.get("expires_at"),
                    "valid_to": r.get("valid_to"),
                }
            )
            for key, r in self.rows.items()
            if key in ids and r["status"] == "active"
        ]

    async def statuses_by_ids(
        self, _org: str, _ns: str, ids: list[str], *, scope: Any
    ) -> list[dict[str, Any]]:
        self.hops += 1
        return [
            {"memory_id": i, "status": self.rows[i]["status"], "superseded_by": self.rows[i]["by"]}
            for i in ids
            if i in self.rows
        ]

    async def no_duplicates(self, *_: Any, **__: Any) -> list[Any]:
        return []


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    s = _Store()
    monkeypatch.setattr(promoted, "get_client", lambda: s)
    monkeypatch.setattr(memory_repo, "superseded_successors", s.superseded_successors)
    monkeypatch.setattr(memory_repo, "canonical_rows_by_ids", s.canonical_rows_by_ids)
    monkeypatch.setattr(memory_repo, "status_by_rows", s.no_duplicates)
    monkeypatch.setattr(reads, "statuses_by_ids", s.statuses_by_ids)
    s.add("old", "Sessions use REDIS_URL", by="new")
    s.add("new", "Sessions live in Valkey")
    return s


def _search(*hits: _MemorySearchHit, **fields: Any) -> SearchContext:
    return _ctx(*hits, **{"query": QUERY, "include_superseded": False, **fields})


async def _served(ctx: SearchContext) -> list[str]:
    await _drop_excluded_and_duplicates(ctx)
    return [h.memory_key for h in assemble_context_block(ctx.all_hits, top_k=ctx.input.top_k)]


async def test_the_live_fact_is_served_and_names_the_replaced_key(store: _Store) -> None:
    ctx = _search(_hit("x", 0.9))
    assert await _served(ctx) == ["x", "new"]
    hit = ctx.all_hits[-1]
    assert (hit.matched_via_superseded, hit.status, hit.resolved_from) == ("old", "active", None)
    assert hit.similarity == 0.6 and "Valkey" in hit.content_excerpt
    assert hit.model_dump()["matched_via_superseded"] == "old"
    assert "matched_via_superseded" not in ctx.all_hits[0].model_dump()


async def test_an_empty_pool_is_answered_by_the_live_fact(store: _Store) -> None:
    assert await _served(_search(top_k=1)) == ["new"]


@pytest.mark.parametrize(
    "fields",
    [
        {"query": "where do sessions live"},
        {"include_superseded": True},
        {"recipe": "fast"},
        {"scope": "shared"},
        {"follow": False},
    ],
    ids=str,
)
async def test_a_search_the_step_is_not_for_reads_nothing(
    store: _Store, monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any]
) -> None:
    ctx = _search(_hit("x", 0.9), **fields)
    await promoted.promote_successors(ctx)
    assert store.probes == [] and [h.memory_key for h in ctx.all_hits] == ["x"]


async def test_a_current_fact_that_mentions_the_name_spares_the_read(store: _Store) -> None:
    mentions = _hit("x", 0.1).model_copy(update={"content_excerpt": "Export REDIS_URL first"})
    assert await _served(_search(mentions)) == ["x"]
    assert store.probes == []


async def test_a_row_that_only_shares_a_token_with_the_name_is_not_followed(store: _Store) -> None:
    store.add("old", "The redis url is long", by="new")
    assert await _served(_search(_hit("x", 0.9))) == ["x"]


async def test_promoted_facts_take_the_last_places_and_at_most_half_the_page(
    store: _Store,
) -> None:
    for n in range(5):
        store.add(f"old{n}", "REDIS_URL", by=f"new{n}", similarity=0.9 - n / 100)
        store.add(f"new{n}", "Valkey")
    pool = [_hit(f"x{n}", 0.9 - n / 10) for n in range(6)]
    assert await _served(_search(*pool, top_k=4)) == ["x0", "x1", "new0", "new1"]
    assert await _served(_search(*pool, top_k=1)) == ["x0"]


@pytest.mark.parametrize("quality", [False, True])
@pytest.mark.parametrize("held", [False, True])
async def test_no_other_row_pushes_a_promoted_fact_off_the_page(
    store: _Store, held: bool, quality: bool
) -> None:
    """Passages, digests, ties and the lift the quality filter gives facts."""

    async def page(*pool: _MemorySearchHit, top_k: int) -> list[str]:
        rest = [_hit("new", 0.1)] if held else []
        return await _served(_search(*pool, *rest, top_k=top_k, quality_filter=quality))

    facts = [_hit(f"x{n}", 0.9 - n / 10) for n in range(4)]
    for source in ("chunk", "summary"):
        others = [_hit(f"{source}:s:{n}", 1.0 - n / 100, source=source) for n in range(2)]
        served = await page(*facts, *others, top_k=4)
        assert len(served) == 4 and served[-1] == "new", served
        assert (await page(*facts[:2], others[0], top_k=2))[-1] == "new"
    assert await page(_hit("x1", 0.8), _hit("x2", 0.8), top_k=2) == ["x1", "new"]


@pytest.mark.parametrize("source", ["fact", "chunk"])
@pytest.mark.parametrize("ranks", [(0.1, 0.2), (0.2, 0.1)], ids=str)
async def test_a_live_fact_pooled_twice_keeps_its_place(
    store: _Store, ranks: tuple[float, float], source: str
) -> None:
    """Two legs can each bring the row; the copy that is kept carries the mark."""
    copies = [_hit("new", ranks[0]), _hit("new", ranks[1], source=source)]
    ctx = _search(_hit("x", 0.9), _hit("y", 0.8), *copies, top_k=2)
    assert await _served(ctx) == ["x", "new"]
    assert [h.matched_via_superseded for h in ctx.all_hits if h.memory_key == "new"] == ["old"]


async def test_a_named_answer_keeps_its_place(store: _Store) -> None:
    named = [_hit("x", 0.9), _hit("y", 0.8)]
    for h in named:
        h.score_components["named_match"] = 1.0
    assert await _served(_search(*named, top_k=2)) == ["x", "y"]
    assert await _served(_search(*named, _hit("z", 0.7), top_k=3)) == ["x", "y", "new"]


def test_a_later_sort_and_cut_keep_the_seat() -> None:
    new = _hit("new", 0.1)
    new.matched_via_superseded = "old"
    first = seat_promoted([_hit("x", 0.9), _hit("y", 0.8), new], 2)
    assert [h.memory_key for h in first] == ["x", "new", "y"]
    again = sorted([*first[:2], _hit("z", 0.95)], key=hit_sort_key)
    assert [h.memory_key for h in seat_promoted(again, 2)[:2]] == ["z", "new"]


async def test_a_live_fact_on_the_page_keeps_its_place_and_one_past_it_moves_up(
    store: _Store,
) -> None:
    on_page = _search(_hit("new", 0.9), _hit("x", 0.8), top_k=2)
    assert await _served(on_page) == ["new", "x"]
    assert on_page.all_hits[0].matched_via_superseded == "old"
    past = _search(_hit("x", 0.9), _hit("y", 0.8), _hit("new", 0.1), top_k=2)
    assert await _served(past) == ["x", "new"]
    assert len(past.all_hits) == 3


async def test_a_chain_is_followed_to_its_live_end_and_no_further_than_the_bound(
    store: _Store,
) -> None:
    store.add("new", "Sessions live in Valkey", by="newest")
    store.add("newest", "Sessions live in Postgres")
    assert await _served(_search(_hit("x", 0.9))) == ["x", "newest"]
    store.add("newest", "Sessions live in Postgres", by="new")  # a loop
    store.hops = 0
    assert await _served(_search(_hit("x", 0.9))) == ["x"]
    assert store.hops == promoted.HOPS_MAX - 1


@pytest.mark.parametrize(
    ("new", "fields"),
    [
        ({"status": "tombstoned"}, {}),
        ({"sensitivity": "high"}, {}),
        ({"expires_at": datetime(2020, 1, 1)}, {}),
        ({"valid_to": datetime(2020, 1, 1)}, {}),
        ({}, {"exclude_keys": ["new"]}),
        ({}, {"memory_type": "semantic"}),
        ({}, {"min_similarity": 0.7}),
    ],
    ids=str,
)
async def test_a_live_fact_the_request_may_not_be_served_is_not_promoted(
    store: _Store, new: dict[str, Any], fields: dict[str, Any]
) -> None:
    store.add("new", "Sessions live in Valkey", **new)
    assert await _served(_search(_hit("x", 0.9), **fields)) == ["x"]


async def test_a_successor_outside_the_read_scope_ends_the_chain(store: _Store) -> None:
    del store.rows["new"]
    assert await _served(_search(_hit("x", 0.9))) == ["x"]


@pytest.mark.parametrize(("user", "served"), [("u1", True), ("-", False), ("u2", False)])
async def test_one_users_replaced_fact_leads_only_to_a_fact_of_that_user(
    store: _Store, user: str, served: bool
) -> None:
    store.add("old", "Sessions use REDIS_URL", by="new", user="u1")
    store.add("new", "Sessions live in Valkey", user=user)
    assert await _served(_search(_hit("x", 0.9))) == ["x", *["new"][: int(served)]]


async def test_a_failed_read_leaves_the_pool_and_says_so(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(*_: Any) -> list[dict[str, Any]]:
        raise RuntimeError("boom")

    monkeypatch.setattr(store, "query_all", fail)
    degradations.begin()
    assert await _served(_search(_hit("x", 0.9))) == ["x"]
    (note,) = degradations.current()
    assert "successors_unread" in note


def test_the_verdict_counts_the_names_of_the_replaced_fact_as_present() -> None:
    query = "fix status of PR 113594"
    hit = _hit("new", 0.9, similarity=0.9)

    def code() -> str:
        verdict = _finalize_abstain(
            [hit], calibration=None, abstain_threshold=0.1, query_text=query
        )
        return verdict[2]

    assert "entity_absent" in code()
    hit._superseded_names = ("PR 113594",)
    assert "entity_absent" not in code()


# ---------------------------------------------------------------- the statement


async def _read(
    monkeypatch: pytest.MonkeyPatch, setup: list[str], query: str = QUERY, **fields: Any
) -> list[str]:
    ch = RecordedCH(*_TABLES, *setup)
    monkeypatch.setattr(promoted, "get_client", lambda: ch)
    ctx = _search(query=query, **fields)
    ctx.query_vec = [0.1] * 3072
    return [m.hit.memory_key for m in await promoted._matches(ctx, names(query))]


def _old(text: str = "Sessions use REDIS_URL", **fields: Any) -> list[str]:
    return _stored("old", "superseded", by="new", content_excerpt=f"'{text}'", **fields)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("query", "text", "found"),
    [
        (QUERY, "Sessions use REDIS_URL", True),
        (QUERY, "The redis url is long", False),
        ("redis setup", "Sessions live in Redis", True),
        ("what does --legacy-auth do", "Pass --legacy-auth to log in", True),
    ],
)
async def test_the_read_finds_the_replaced_rows_that_use_a_name(
    monkeypatch: pytest.MonkeyPatch, query: str, text: str, found: bool
) -> None:
    assert await _read(monkeypatch, _old(text), query) == ["old"][: int(found)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_read_keeps_the_callers_filters_label_and_the_rows_of_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert await _read(monkeypatch, _old(), user_id="u1", agent="a") == ["old"]
    for fields in ({"user_id": "u2"}, {"agent": "b"}, {"memory_type": "semantic"}):
        assert await _read(monkeypatch, _old(), **fields) == []
    restored = _stored("old", "active", version=2, content_excerpt="'REDIS_URL'")
    assert await _read(monkeypatch, [*_old(), *restored]) == []

    async def loader(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={HOME: ("r",)})

    monkeypatch.setattr(label_scope, "_loader", loader)
    assert await _read(monkeypatch, _old()) == ["old"]
    assert await _read(monkeypatch, _old(reach_removed="['r']")) == []
