"""A default search whose query uses a name only a replaced fact mentions serves the live
fact that replaced it (`search.promoted`).

A defect these fail on: the replaced row is served, a query whose names the pool mentions
costs a read, a search that asked for the replaced rows is changed, a successor outside the
caller's scope, filters or user is served, a chain is dropped at its first link or followed
without end, a promoted fact takes a better place than the last ones, a failed read fails
the search, the verdict still says the name is absent, or says it is present when no fact
wrote it, a later page names the replaced key to a reader who may not read that row, a link
is read outside the memory authority, a replaced row outside the window or the review rule
leads to its successor, or a row that a trim drops keeps the live fact off the page."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, row_in_read_scope
from server.memory import store as memory_repo
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput, _MemorySearchHit
from server.memory.app import memory_readers, search_pages
from server.memory.app import search as search_app
from server.memory.app.search import (
    date_window,
    guidance,
    output,
    promoted,
    review_filter,
    type_check,
)
from server.memory.app.search.assemble import _drop_excluded_and_duplicates
from server.memory.app.search.context import SearchContext
from server.memory.app.search.verdict import _finalize_abstain, _flag_below_threshold
from server.memory.domain.context_block import assemble_context_block, seat_promoted
from server.memory.domain.replaced_names import names, written
from server.memory.domain.search_types import RowKey, SupersededMatch, hit_sort_key
from server.memory.store.dedup import CanonicalRow, SupersededSuccessor
from server.memory.store.rows import IdentityKey
from server.observability import degradations
from server.settings import settings
from tests.unit._memory_search_pkg import patch_handler_name
from tests.unit._search_pages_fakes import BlobClient
from tests.unit.clickhouse_local import CLICKHOUSE, RecordedCH
from tests.unit.test_search_replaced_follow import _TABLES, HOME, _ctx, _hit, _stored

QUERY = "where does REDIS_URL point"


class _Store:
    """Rows by key: each one's text, state, successor and user."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.probes: list[dict[str, Any]] = []
        self.hops = 0
        self.scopes: list[Any] = []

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
                "version": 1,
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
        self.scopes.append(scope)
        out = []
        for r in rows:
            if not row_in_read_scope(scope, r.user_id, r.session_id):
                continue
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
                    "version": 1,
                    "value": r["text"],
                    "sensitivity": r.get("sensitivity", ""),
                    "expires_at": r.get("expires_at"),
                    "valid_to": r.get("valid_to"),
                }
            )
            for key, r in self.rows.items()
            if key in ids and r["status"] == "active"
        ]

    async def successor_ids(
        self, _org: str, namespaces: list[str], ids: list[str], *, scope: Any
    ) -> dict[tuple[str, str], str]:
        self.hops += 1
        return {
            (namespaces[0], i): self.rows[i]["by"]
            for i in ids
            if i in self.rows and self.rows[i]["status"] == "superseded"
        }

    async def no_duplicates(self, *_: Any, **__: Any) -> list[Any]:
        return []


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    s = _Store()
    monkeypatch.setattr(promoted, "get_client", lambda: s)
    monkeypatch.setattr(memory_repo, "superseded_successors", s.superseded_successors)
    monkeypatch.setattr(memory_repo, "canonical_rows_by_ids", s.canonical_rows_by_ids)
    monkeypatch.setattr(memory_repo, "status_by_rows", s.no_duplicates)
    monkeypatch.setattr(memory_repo, "successor_ids", s.successor_ids)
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


@pytest.mark.parametrize("limit", [1, 2])
async def test_promoted_facts_stay_behind_chunks_under_the_quality_filter(
    store: _Store, limit: int
) -> None:
    pool = [_hit(f"chunk:s:{n}", 1.0 - n / 10, source="chunk", similarity=0.65) for n in range(3)]
    ctx = _search(*pool, top_k=limit, quality_filter=True)
    assert await _served(ctx) == ["chunk:s:0", "new"][:limit]


async def test_an_existing_fact_is_lifted_only_once(store: _Store) -> None:
    fact = _hit("x", 0.1, similarity=0.63)
    chunk = _hit("chunk:s:0", 0.9, source="chunk", similarity=0.65)
    ctx = _search(fact, chunk, top_k=3, quality_filter=True)
    assert await _served(ctx) == ["x", "chunk:s:0", "new"]
    assert ctx.actual_work["quality_dropped"]["fact_first_lift"] == 1


async def test_a_discarded_session_hint_cannot_answer_for_the_name(store: _Store) -> None:
    best = _hit("hint:best", 0.8, similarity=0.8)
    other = _hit("hint:other", 0.65, similarity=0.65).model_copy(
        update={"content_excerpt": "export REDIS_URL from profile"}
    )
    ctx = _search(best, other, top_k=3, quality_filter=True)
    assert await _served(ctx) == ["hint:best", "new"]
    assert ctx.actual_work["quality_dropped"]["hint"] == 1


async def test_a_promoted_fact_cannot_restate_a_pooled_fact(store: _Store) -> None:
    fact = _hit("other", 0.8).model_copy(update={"content_excerpt": "Sessions live in Valkey"})
    ctx = _search(fact, top_k=3, quality_filter=True)
    assert await _served(ctx) == ["other"]
    assert ctx.actual_work["quality_dropped"]["restatement"] == 1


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


async def test_only_what_the_replaced_text_writes_grounds_the_verdict(store: _Store) -> None:
    query = "docs/113594/src/config.py"
    store.add("old", "Settings live in src/config.py", by="new")
    ctx = _search(_hit("x", 0.9), query=query)
    assert await _served(ctx) == ["x", "new"]
    assert ctx.all_hits[-1]._superseded_names == ("src/config.py",)
    verdict = _finalize_abstain(
        ctx.all_hits, calibration=None, abstain_threshold=0.1, query_text=query
    )
    assert "entity_absent:113594" in verdict[2]


@pytest.mark.parametrize(
    ("text", "ways"),
    [
        ("Settings live in src/config.py", ["src/config.py"]),
        ("See docs/113594/src/config.py", ["docs/113594/src/config.py"]),
        ("See lib@2/src/config.py", []),
    ],
)
def test_a_name_is_written_as_the_text_has_it(text: str, ways: list[str]) -> None:
    query = "docs/113594/lib@2/src/config.py" if "@" in text else "docs/113594/src/config.py"
    (name,) = names(query)
    assert written(text, name) == ways


@pytest.mark.parametrize("dropped", ["excluded", "short"])
async def test_a_row_that_leaves_the_pool_does_not_answer_for_the_name(
    store: _Store, dropped: str
) -> None:
    hit = _hit("REDIS_URL", 0.9).model_copy(update={"content_excerpt": "REDIS_URL"})
    fields = {"exclude_keys": ["REDIS_URL"]} if dropped == "excluded" else {"min_body_chars": 20}
    ctx = _search(hit, **fields)
    assert await _served(ctx) == ["new"]
    if dropped == "excluded":
        assert ctx.actual_work["excluded_keys_dropped"] == 1


async def test_a_fact_outside_the_window_cannot_answer_for_the_name(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def dates(keys: list[IdentityKey]) -> dict[IdentityKey, Any]:
        return {k: (None, datetime(2026, 3, 20 if k[5] == "x" else 2)) for k in keys}

    monkeypatch.setattr(date_window, "row_dates", dates)
    hit = _hit("x", 0.9).model_copy(update={"content_excerpt": "REDIS_URL"})
    ctx = _search(hit, until="2026-03-10T00:00:00Z")
    assert await _served(ctx) == ["new"]
    assert ctx.actual_work["date_window_dropped"] == 1


async def test_a_successor_a_trim_drops_gives_its_place_to_the_next(store: _Store) -> None:
    for n in range(3):
        store.add(f"old{n}", "REDIS_URL", by=f"short{n}", similarity=0.9 - n / 10)
        store.add(f"short{n}", "x")
    assert await _served(_search(min_body_chars=20)) == ["new"]
    for n in range(3):
        store.add(f"short{n}", "Sessions live in Valkey now")
    assert await _served(_search(min_body_chars=20)) == ["short0", "short1", "short2"]


@pytest.mark.parametrize("old_day", [1, 20])
async def test_the_replaced_row_is_dated_inside_the_window_too(
    store: _Store, monkeypatch: pytest.MonkeyPatch, old_day: int
) -> None:
    async def dates(keys: list[IdentityKey]) -> dict[IdentityKey, Any]:
        return {k: (None, datetime(2026, 3, old_day if k[5] == "old" else 2)) for k in keys}

    monkeypatch.setattr(date_window, "row_dates", dates)
    ctx = _search(_hit("x", 0.9), until="2026-03-10T00:00:00Z")
    assert await _served(ctx) == ["x", *["new"][: int(old_day == 1)]]
    assert ctx.actual_work["date_window_dropped"] == 0


@pytest.mark.parametrize(
    ("reviewer", "sha", "served"),
    [
        ("human:ann", "a" * 64, True),
        ("human:writer", "a" * 64, False),
        ("human:ann", "b" * 64, False),
        ("", "", False),
    ],
    ids=["another person", "its writer", "an earlier text", "nobody"],
)
async def test_the_replaced_row_passes_the_review_rule_too(
    store: _Store, monkeypatch: pytest.MonkeyPatch, reviewer: str, sha: str, served: bool
) -> None:
    async def heads(keys: list[IdentityKey]) -> dict[IdentityKey, dict[str, Any]]:
        good = {"actor": "human:writer", "verified_by": "human:ann", "verified_sha256": "a" * 64}
        old = good | {"verified_by": reviewer, "verified_sha256": sha, "status": "superseded"}
        row = {"status": "active", "content_sha256": "a" * 64, "version": 1}
        return {k: row | (old if k[5] == "old" else good) for k in keys}

    monkeypatch.setattr(review_filter, "guidance_heads", heads)
    ctx = _search(_hit("x", 0.9, version=1), reviewed_only=True)
    assert await _served(ctx) == ["x", *["new"][: int(served)]]


async def test_the_replaced_row_passes_the_entity_type_check_too(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def typed(ctx: SearchContext, hits: list[_MemorySearchHit]) -> list[_MemorySearchHit]:
        return [h for h in hits if h.memory_key != "old"]

    monkeypatch.setattr(type_check, "enforce_entity_type", typed)
    assert await _served(_search(_hit("x", 0.9), entity_type="service")) == ["x"]


# ---------------------------------------------------------------- a later page


async def _resumed(
    monkeypatch: pytest.MonkeyPatch, tail: list[_MemorySearchHit], scope: ReadFilters
) -> _MemorySearchHit:
    """The one hit of the page that parks `tail`, as a reader under `scope` reads it."""
    (hit,) = (await _resumed_page(monkeypatch, tail, scope)).results
    return hit


async def _resumed_page(
    monkeypatch: pytest.MonkeyPatch,
    tail: list[_MemorySearchHit],
    scope: ReadFilters,
    **parked_as: Any,
) -> MemorySearchOutput:
    """The page that parks `tail`, as the op answers a reader under `scope`."""
    for parked in tail:
        parked.version = 1
    content = search_pages.encode_page(
        query=QUERY,
        top_k=1,
        candidates_total=2,
        tail=tail,
        namespaces_searched=[HOME],
        namespaces_skipped=[],
        **parked_as,
    )

    async def heads(keys: list[IdentityKey]) -> dict[IdentityKey, dict[str, Any]]:
        return {k: {"version": 1, "status": "active"} for k in keys}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    monkeypatch.setattr(guidance, "judged_heads", heads)
    for module in (output, guidance, promoted):
        monkeypatch.setattr(module, "request_scope", lambda: scope)
    patch_handler_name(monkeypatch, "get_client", lambda: BlobClient(content))
    handle = search_pages.make_handle(search_pages.page_blob_key(content), 0)
    page = MemorySearchInput(
        org="o", namespace=HOME, agent="*", query=QUERY, top_k=1, page=handle, explain=True
    )
    return await search_app.handle_memory_search_op(page)


OWN_U1 = ReadFilters("own_user", "u1", None)


@pytest.mark.parametrize("held", [False, True])
async def test_a_later_page_names_the_replaced_key_only_to_a_reader_of_its_row(
    store: _Store, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    store.add("new", "Sessions live in Valkey", user="u1")
    pool = [_hit("x", 0.9), *([_hit("new", 0.1, user="u1", similarity=0.2)] if held else [])]
    ctx = _search(*pool, top_k=1, paging=True)
    assert await _served(ctx) == ["x"]
    tail = ctx.all_hits[1:]

    whole = await _resumed(monkeypatch, tail, WHOLE_NAMESPACE)
    assert (whole.matched_via_superseded, whole.similarity) == ("old", 0.6)

    narrow = await _resumed(monkeypatch, tail, OWN_U1)
    assert narrow.memory_key == "new" and store.scopes[-1] == OWN_U1
    assert "old" not in narrow.model_dump_json()
    assert narrow.matched_via_superseded is None
    assert narrow.similarity == pytest.approx(0.2 if held else 0.0)
    assert narrow.distance == pytest.approx(1 - narrow.similarity)


@pytest.mark.parametrize("cause", ["failed read", "no parked row"])
async def test_a_match_a_later_page_cannot_verify_is_withheld(
    store: _Store, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    ctx = _search(_hit("x", 0.9), top_k=1)
    await _served(ctx)
    if cause == "failed read":

        async def fail(*_: Any, **__: Any) -> list[Any]:
            raise RuntimeError("boom")

        monkeypatch.setattr(memory_repo, "superseded_successors", fail)
    else:
        ctx.all_hits[1]._superseded_match = None
    hit = await _resumed(monkeypatch, ctx.all_hits[1:], WHOLE_NAMESPACE)
    assert (hit.memory_key, hit.matched_via_superseded, hit.similarity) == ("new", None, 0.0)


@pytest.mark.parametrize(
    ("default", "parked_as"),
    [(True, {}), (False, {"omit_below_threshold": True})],
    ids=["record-without-a-choice", "first-call-omitted"],
)
async def test_a_later_page_omits_a_row_flagged_as_it_is_read(
    store: _Store, monkeypatch: pytest.MonkeyPatch, default: bool, parked_as: dict[str, Any]
) -> None:
    """A match that can no longer be read leaves the hit its own weak similarity."""
    ctx = _search(_hit("x", 0.9), _hit("new", 0.1, similarity=0.2), top_k=1, paging=True)
    assert await _served(ctx) == ["x"]
    tail = ctx.all_hits[1:]
    _flag_below_threshold(tail, 0.4)
    assert tail[0].below_threshold is None

    async def fail(*_: Any, **__: Any) -> list[Any]:
        raise RuntimeError("boom")

    monkeypatch.setattr(memory_repo, "superseded_successors", fail)
    monkeypatch.setattr(settings, "memory_search_omit_below_threshold", default)

    async def unrestricted(*_: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(memory_readers, "_reader_table", unrestricted)
    page = await _resumed_page(monkeypatch, tail, WHOLE_NAMESPACE, **parked_as)
    assert (page.results, page.below_threshold_dropped) == ([], 1)


def test_a_withheld_match_keeps_the_warning_of_the_hits_own_similarity() -> None:
    hit = _hit("new", 0.1, similarity=0.6)
    hit._superseded_match = SupersededMatch(RowKey(HOME, "a", "-", "-", "old"), 0.2)
    _flag_below_threshold([hit], 0.4)
    assert hit.below_threshold is None and hit._superseded_match.weak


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
